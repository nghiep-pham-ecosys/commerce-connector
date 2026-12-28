"""The event worker: claim, read, apply (ADR 0002, section 3).

One process works on one event at a time. Start more processes for more speed; the claim keeps them
apart. Payloads, titles, prices and the texts of errors are never logged: only ids, topics, counts and
the classes of errors.
"""

import logging
import os
import random
import re
import signal
import sys
import time
import traceback
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from commerce_connector import db, model, readers, statuses
from commerce_connector.reader import (
    AccessError,
    NoReaderError,
    PermanentError,
    Product,
    Reader,
    ReadRequest,
    Resource,
    State,
    Stock,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.secret_box import SecretBoxError

# The first part of a topic. Shopify writes "orders/delete", WooCommerce "order.deleted".
RESOURCES = {
    "orders": Resource.ORDER,
    "order": Resource.ORDER,
    "products": Resource.PRODUCT,
    "product": Resource.PRODUCT,
    "inventory_levels": Resource.STOCK,
}
DELETE_ACTIONS = {"delete", "deleted", "disconnect"}
PACKAGE = os.path.dirname(os.path.abspath(__file__)) + os.sep
CLASS_NAME = re.compile(r"[A-Za-z0-9_]{1,64}", re.ASCII)
# A plugin can add a status to a shop. Anything that does not look like one stays out of the log.
STATUS_IN_LOG = re.compile(r"[A-Za-z0-9_/-]{1,100}", re.ASCII)

logger = logging.getLogger("commerce_connector.worker")


@dataclass(frozen=True)
class Settings:
    """Starting values, not measured results. Times are in seconds."""

    lease: float = 120
    read_timeout: float = 30  # for the whole read; the reader must keep it
    database_deadline: float = 10  # for each connection, from connecting to the commit
    connect_timeout: int = 5
    # Together they decide how long an outage of a shop may last: 5.7 h in the middle, 11.4 h at most.
    max_attempts: int = 20
    backoff_base: float = 10
    backoff_cap: float = 60 * 60
    throttle_cap: float = 60 * 60
    free_waits: int = 50  # so often a throttled event gets its try back
    poll: float = 1  # the pause when nothing is due, on average
    outage_cap: float = 30  # the longest pause while the database is away

    def __post_init__(self) -> None:
        if min(self.read_timeout, self.database_deadline, self.connect_timeout, self.poll, self.backoff_base) <= 0:
            raise ValueError("every time must be above zero")
        if self.max_attempts < 1 or self.free_waits < 0:
            raise ValueError("max_attempts must be at least 1, free_waits at least 0")
        if self.connect_timeout > self.database_deadline:
            raise ValueError("connect_timeout must not be longer than database_deadline")
        # The lease starts with the claim. A healthy worker must be able to finish inside it.
        if self.lease <= self.database_deadline + self.read_timeout + self.database_deadline:
            raise ValueError("the lease must be longer than claim deadline + read_timeout + apply deadline")


class LeaseLost(Exception):
    """The event is no longer ours. The transaction is rolled back, with all changes to the model."""


@dataclass(frozen=True)
class Claim:
    event_id: UUID
    token: UUID
    topic: str
    attempts: int
    waits: int
    source_updated_at: datetime | None
    authorization_number: int  # of the shop, before the read
    parent_id: str | None  # WooCommerce: the event names a stored variation, and this is its product
    read: model.Read


@dataclass(frozen=True)
class Ending:
    """How a worker lets go of an event."""

    status: str
    outcome: str | None = None
    error_class: str | None = None
    delay: float = 0
    try_back: bool = False
    waited: bool = False


def parse_topic(topic: str) -> tuple[Resource | None, bool]:
    """The resource (None if the topic is unknown), and if the event says that it was deleted."""
    name, _, action = topic.replace("/", ".").partition(".")
    return RESOURCES.get(name), action in DELETE_ACTIONS


def is_stale(claim: Claim, state: State | None) -> bool:
    """Did the platform answer with an older state than the event had?"""
    if state is None or claim.source_updated_at is None:
        return False
    if isinstance(state, Stock):
        # The event was about one location. If that level is no longer listed, there is nothing to compare.
        times = [
            level.source_updated_at
            for level in state.levels
            if level.source_location_id == claim.read.source_location_id
        ]
        source_time = times[0] if times else None
    elif claim.read.variation_id is not None:
        # The event was about one variation. The time of its parent does not have to move with it.
        times = [
            variant.source_updated_at for variant in state.variants if variant.source_id == claim.read.variation_id
        ]
        source_time = times[0] if times else None
    else:
        source_time = state.source_updated_at
    # Whole seconds: the two APIs of a platform may not send the same number of digits.
    return source_time is not None and source_time < claim.source_updated_at.replace(microsecond=0)


def for_parent(claim: Claim, state: State | None) -> Claim:
    """An event with the id of a WooCommerce variation is applied to its parent product (docs/data-model.md)."""
    read = claim.read
    if read.platform != "woocommerce" or read.variation_id is not None:
        return claim
    if not isinstance(state, Product) or state.source_id == read.source_id:
        return claim
    return replace(claim, read=replace(read, source_id=state.source_id, variation_id=read.source_id))


def misses_location(claim: Claim, state: State | None) -> bool:
    """A partial list of stock without the location of the event says nothing about the event."""
    return (
        isinstance(state, Stock)
        and not state.complete
        and claim.read.source_location_id not in [level.source_location_id for level in state.levels]
    )


def misses_variation(claim: Claim, state: State | None) -> bool:
    """The same for a partial list of variations, unless the variation is proven to be gone."""
    read = claim.read
    return (
        isinstance(state, Product)
        and not state.complete
        and read.variation_id is not None
        and not read.variation_gone
        and read.variation_id not in [variant.source_id for variant in state.variants]
    )


def names_a_variation(read: model.Read) -> bool:
    """Can the id of this event be the id of a variation? Only WooCommerce sends such events."""
    return read.platform == "woocommerce" and read.resource is Resource.PRODUCT


class Worker:
    def __init__(self, reader: Reader, settings: Settings | None = None, dbname: str | None = None) -> None:
        self.reader = reader
        self.settings = settings or Settings()
        self.dbname = dbname
        self.stopping = False
        self._without_reader: set[UUID] = set()  # shops that the log has named already

    def run(self) -> None:
        """Work until `stopping` is set. The event in hand is finished first."""
        failures = 0
        while not self.stopping:
            try:
                worked = self.step()
                failures = 0
            except psycopg.Error as error:
                # The database is away or silent. An event in hand comes back when its lease ends.
                failures += 1
                logger.error("database error %s (%s), trying again", type(error).__name__, error.sqlstate)
                longest = min(self.settings.outage_cap, 2.0 ** min(failures, 10))
                self._pause(random.uniform(longest / 2, longest))
                continue
            if not worked:
                # This does not mean that the queue is empty: one claim closes a limited number of dead
                # events. So the only answer is to ask again soon.
                self._pause(self.settings.poll * random.uniform(0.5, 1.5))

    def step(self) -> bool:
        """Work on one event. False means that the claim gave none."""
        claim = self.claim()
        if claim is None:
            return False
        try:
            try:
                claim, state = self.read(claim)
                self._report_unknown_status(claim, state)
                ending = self.apply(claim, state)
            except LeaseLost:
                raise
            except Exception as error:
                ending = self.fail(claim, error)
        except LeaseLost:
            logger.warning(
                "event %s of shop %s: the claim is no longer valid, this result was dropped",
                claim.event_id,
                claim.read.shop_id,
            )
            return True
        result = ending.outcome or ending.error_class
        level = logging.ERROR if ending.status == "dead" else logging.WARNING if ending.error_class else logging.INFO
        if ending.error_class == NoReaderError.kind:
            # Every event of the shop comes back again and again. One line for each shop is enough.
            level = logging.DEBUG if claim.read.shop_id in self._without_reader else logging.WARNING
            self._without_reader.add(claim.read.shop_id)
        logger.log(
            level,
            "event %s of shop %s: %s, try %s: %s, %s",
            claim.event_id,
            claim.read.shop_id,
            claim.topic,
            claim.attempts,
            ending.status,
            result,
        )
        return True

    def claim(self) -> Claim | None:
        """Take one event. When this returns, the claim is committed and no connection is open."""
        with self._connect() as conn:
            self._log_dead(conn)
            row = conn.execute(
                "select event_id, tenant_id, shop_id, claim_token from claim_event(%s, %s)",
                (timedelta(seconds=self.settings.lease), self.settings.max_attempts),
            ).fetchone()
            if row is None:
                return None
            event_id, tenant_id, shop_id, token = row
            with db.tenant_transaction(conn, tenant_id):
                # The number and the clock are taken here, before the platform is asked. The number is stored
                # with the event, so that other workers can see which reads are open.
                event = conn.execute(
                    """
                    update raw_event e set read_number = nextval('read_number_seq')
                    from shop s
                    where s.tenant_id = e.tenant_id and s.id = e.shop_id
                      and e.tenant_id = %s and e.id = %s and e.status = 'claimed' and e.claim_token = %s
                    returning e.topic, e.attempts, e.waits, e.source_updated_at, e.source_id,
                              e.source_location_id, s.platform, s.authorization_number, e.read_number, clock_timestamp()
                    """,
                    (tenant_id, event_id, token),
                ).fetchone()
                if event is None:
                    return None  # the lease ended before we could start
                topic, attempts, waits, source_updated_at, source_id, location_id, *shop, number, fetched_at = event
                platform, authorization_number = shop
                resource, after_delete = parse_topic(topic)
                read = model.Read(
                    tenant_id, shop_id, platform, resource, source_id, location_id, after_delete, number, fetched_at
                )
                parent_id = self._parent_of(conn, read)
        return Claim(
            event_id, token, topic, attempts, waits, source_updated_at, authorization_number, parent_id, read
        )

    def read(self, claim: Claim) -> tuple[Claim, State | None]:
        """The state, and the claim. The claim changes if the parent of a variation was read in its place."""
        read = claim.read
        if read.resource is None:
            # Stored by another version of the intake. It must not stop the worker.
            raise PermanentError
        request = ReadRequest(
            read.tenant_id, read.shop_id, read.platform, read.resource, read.source_id, read.source_location_id
        )
        started = time.monotonic()
        try:
            state = self.reader.read(request, self.settings.read_timeout)
            if state is None and claim.parent_id is not None:
                # The variation does not exist. The list of its parent says what is left.
                left = self.settings.read_timeout - (time.monotonic() - started)
                if left <= 0:
                    raise TemporaryError("no time is left to read the parent product")
                state = self.reader.read(replace(request, source_id=claim.parent_id), left)
                # A product that is deleted without the trash sends no event of its own, only its variations do.
                # So after the delete of a variation, an empty read of the parent counts as its delete
                # (ADR 0002, section 3). After any other event it proves nothing.
                if state is not None or read.after_delete:
                    read = replace(
                        read, source_id=claim.parent_id, variation_id=read.source_id, variation_gone=read.after_delete
                    )
                    claim = replace(claim, read=read)
            return claim, state
        finally:
            seconds = time.monotonic() - started
            if seconds > self.settings.read_timeout:
                logger.warning(
                    "event %s of shop %s: the read took %.0f s, longer than allowed",
                    claim.event_id,
                    read.shop_id,
                    seconds,
                )

    def apply(self, claim: Claim, state: State | None) -> Ending:
        """Write the model and close the event in one transaction."""
        claim = for_parent(claim, state)
        read = claim.read
        with self._connect() as conn, db.tenant_transaction(conn, read.tenant_id):
            status, window = self._shop(conn, read)
            if status != "active":
                # Somebody paused the shop during the read, perhaps because its address is wrong. So this
                # answer is not used. The event waits and is read again later.
                ending = self._wait_for_shop()
            else:
                others = self._others_reading(conn, claim)
                if state is None and read.after_delete and claim.parent_id is None and self._parent_of(conn, read):
                    # Another read stored the variation after our claim. The next try finds its parent.
                    raise model.OverlapError
                outcome = model.store(conn, read, state, others_reading=others, order_window_days=window)
                # What a stale or partial read says is still true, so it stays stored if it is newer than the
                # copy. But the event is not done.
                if misses_location(claim, state) or misses_variation(claim, state):
                    ending = self._retry(claim, "partial_read")
                elif is_stale(claim, state) and not model.knows_change(
                    conn, read, claim.source_updated_at.replace(microsecond=0)
                ):
                    ending = self._retry(claim, "stale_read")
                else:
                    ending = Ending("done", outcome)
            self._let_go(conn, claim, ending)
        return ending

    def fail(self, claim: Claim, error: Exception) -> Ending:
        """Record that the read or the apply failed. The text of the error is not used: it can hold data."""
        read = claim.read
        ending = self._ending_after(claim, error)
        stopped = False
        with self._connect() as conn, db.tenant_transaction(conn, read.tenant_id):
            if isinstance(error, AccessError):
                # The claim skips the shop from now on. A shop that was paused by hand stays paused. If the shop
                # was authorised again since the claim, this refusal may be about the old token. The event then
                # just waits for its next try, which notes the new number.
                stopped = (
                    conn.execute(
                        """
                        update shop set status = 'authorize_again'
                        where tenant_id = %s and id = %s and status = 'active' and authorization_number = %s
                        """,
                        (read.tenant_id, read.shop_id, claim.authorization_number),
                    ).rowcount
                    == 1
                )
            elif self._shop(conn, read)[0] != "active":
                ending = self._wait_for_shop()
            self._let_go(conn, claim, ending)
        if stopped:
            logger.error("shop %s: access refused, the shop must be authorised again", read.shop_id)
        elif isinstance(error, AccessError):
            logger.warning("shop %s: access refused, but the shop was stopped or authorised meanwhile", read.shop_id)
        return ending

    def _ending_after(self, claim: Claim, error: Exception) -> Ending:
        if isinstance(error, AccessError):
            return Ending("pending", error_class=error.kind, try_back=True)
        if isinstance(error, PermanentError):
            return Ending("dead", error_class=error.kind)
        if isinstance(error, NoReaderError):
            # Another version of the worker can read it. Until then a try would only be lost.
            wait = self.settings.backoff_cap * random.uniform(0.5, 1)
            return Ending("pending", error_class=error.kind, delay=wait, try_back=True)
        if isinstance(error, ThrottledError):
            wait = min(error.wait_seconds, self.settings.throttle_cap)
            # Never earlier than asked, and not all events at the same moment.
            wait += random.uniform(0, max(1.0, wait / 4))
            if claim.waits < self.settings.free_waits:
                return Ending("pending", error_class=error.kind, delay=wait, try_back=True, waited=True)
            return self._retry(claim, error.kind, at_least=wait)
        if isinstance(error, TemporaryError):
            return self._retry(claim, error.kind)
        if isinstance(error, model.OverlapError):
            return self._retry(claim, "overlapping_read")
        name = type(error).__name__
        name = name if CLASS_NAME.fullmatch(name) else "Exception"
        # The last place in this package says more than a line inside the database driver.
        places = traceback.extract_tb(error.__traceback__)
        place = next((frame for frame in reversed(places) if frame.filename.startswith(PACKAGE)), places[-1])
        logger.error(
            "event %s of shop %s: unexpected %s at %s:%s",
            claim.event_id,
            claim.read.shop_id,
            name,
            os.path.basename(place.filename),
            place.lineno,
        )
        return self._retry(claim, f"unexpected:{name}")

    def _retry(self, claim: Claim, error_class: str, at_least: float = 0) -> Ending:
        if claim.attempts >= self.settings.max_attempts:
            return Ending("dead", error_class=error_class)
        longest = min(self.settings.backoff_cap, self.settings.backoff_base * 2.0 ** min(claim.attempts - 1, 30))
        return Ending("pending", error_class=error_class, delay=max(at_least, random.uniform(0, longest)))

    @staticmethod
    def _report_unknown_status(claim: Claim, state: State | None) -> None:
        if state is None or isinstance(state, Stock) or state.status != statuses.UNKNOWN:
            return
        shown = state.source_status if STATUS_IN_LOG.fullmatch(state.source_status) else "(not shown)"
        logger.warning(
            "shop %s: %s %s has the status %s, which is not in our list; it is stored as unknown",
            claim.read.shop_id,
            claim.read.resource,
            state.source_id,
            shown,
        )

    @staticmethod
    def _wait_for_shop() -> Ending:
        return Ending("pending", error_class="shop_not_active", try_back=True)

    @staticmethod
    def _shop(conn: psycopg.Connection, read: model.Read) -> tuple[str, int | None]:
        return conn.execute(
            "select status, order_window_days from shop where tenant_id = %s and id = %s",
            (read.tenant_id, read.shop_id),
        ).fetchone()

    @staticmethod
    def _parent_of(conn: psycopg.Connection, read: model.Read) -> str | None:
        """The product of a stored variation with the id of this event. An id that is a stored product has none."""
        if not names_a_variation(read):
            return None
        row = conn.execute(
            """
            select p.source_id from variant v
            join product p on p.tenant_id = v.tenant_id and p.shop_id = v.shop_id and p.id = v.product_id
            where v.tenant_id = %(tenant)s and v.shop_id = %(shop)s and v.source_id = %(id)s
              and not exists (select 1 from product own
                              where own.tenant_id = %(tenant)s and own.shop_id = %(shop)s and own.source_id = %(id)s)
            """,
            {"tenant": read.tenant_id, "shop": read.shop_id, "id": read.source_id},
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def _log_dead(conn: psycopg.Connection) -> None:
        """Events that the claim closed itself: their last worker never reported back."""
        rows = conn.execute("select shop_id, count(*) from take_unlogged_dead() group by shop_id").fetchall()
        for shop_id, count in rows:
            logger.error("shop %s: %s events ran out of tries without a result, see dead_events", shop_id, count)

    @staticmethod
    def _others_reading(conn: psycopg.Connection, claim: Claim) -> bool:
        """Is a read of this resource open that started before ours? A later one cannot bring old news.

        In WooCommerce the event of a variation reads its product, and nobody knows yet which one. So there every
        open read of a product counts. Another worker may hold a lower number that is not committed yet. Its event
        then shows no number, or the lower one of an earlier try, so both count.
        """
        rows = conn.execute(
            """
            select topic from raw_event
            where tenant_id = %s and shop_id = %s and (source_id = %s or %s) and status = 'claimed' and id <> %s
              and (read_number is null or read_number < %s)
            """,
            (
                claim.read.tenant_id,
                claim.read.shop_id,
                claim.read.source_id,
                names_a_variation(claim.read),
                claim.event_id,
                claim.read.read_number,
            ),
        ).fetchall()
        return any(parse_topic(topic)[0] is claim.read.resource for (topic,) in rows)

    @staticmethod
    def _let_go(conn: psycopg.Connection, claim: Claim, ending: Ending) -> None:
        """The only place where a worker changes the status of an event."""
        changed = conn.execute(
            """
            update raw_event
            set status = %s, outcome = %s, error_class = %s, lease_until = null, claim_token = null,
                attempts = attempts - %s, waits = waits + %s, dead_logged = %s,
                next_attempt_at = clock_timestamp() + make_interval(secs => %s)
            where tenant_id = %s and id = %s and status = 'claimed' and claim_token = %s
            """,
            (
                ending.status,
                ending.outcome,
                ending.error_class,
                int(ending.try_back),
                int(ending.waited),
                ending.status == "dead",
                ending.delay,
                claim.read.tenant_id,
                claim.event_id,
                claim.token,
            ),
        ).rowcount
        if changed != 1:
            raise LeaseLost

    def _connect(self) -> psycopg.Connection:
        seconds = self.settings.database_deadline
        conn = db.connect(
            db.APP_ROLE,
            self.dbname,
            connect_timeout=self.settings.connect_timeout,
            statement_timeout_ms=int(seconds * 1000),
            deadline_seconds=seconds,
        )
        try:
            # If this process freezes inside a transaction, the server ends it and frees the locks.
            conn.execute(
                "select set_config('idle_in_transaction_session_timeout', %s, false)", (str(int(seconds * 1000)),)
            )
        except BaseException:
            conn.close()
            raise
        return conn

    def _pause(self, seconds: float) -> None:
        # Short sleeps and a plain flag. A signal handler that sets a threading.Event can block for ever
        # if the main thread is inside wait() at that moment.
        end = time.monotonic() + seconds
        while not self.stopping and (left := end - time.monotonic()) > 0:
            time.sleep(min(left, 0.1))


def main(reader: Reader | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        # Read here only to find a mistake now and not in the loop.
        db.host(), db.port(), db.database_name(), db.password(db.APP_ROLE)
        # Without its settings no event could be read, and claiming would only use up the tries.
        reader = reader or readers.from_environment()
    except (db.SettingsError, SecretBoxError) as error:
        sys.exit(f"The worker cannot start: {error}")
    worker = Worker(reader)

    def stop(signum: int, frame: object) -> None:
        worker.stopping = True
        # A second signal ends the process at once. That is safe: the event comes back after its lease.
        signal.signal(signum, signal.SIG_DFL)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logger.info("started")
    worker.run()
    logger.info("stopped")


if __name__ == "__main__":
    main()
