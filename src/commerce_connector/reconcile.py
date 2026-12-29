"""The comparison of each shop with its copy: find what the webhooks missed, repair it, report it (ADR 0002, section 4).

python -m commerce_connector.reconcile                       compare every shop when it is due, until it is stopped
python -m commerce_connector.reconcile --once                the same, but stop when no shop is due
python -m commerce_connector.reconcile --shop <id> --kind full [--accept-gone]      one shop, now
python -m commerce_connector.reconcile --shop <id> --report  the last runs of a shop and what they found

A run works on one connection. That connection holds the advisory lock of the shop, and every write of the run goes
through it. So a run that lost its lock cannot write, and a process that dies leaves no lock behind.

A repair reads the resource again by its id and writes it through `model.store`, as the worker does. Titles, prices and
the texts of errors are never logged.
"""

import argparse
import logging
import os
import random
import signal
import sys
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

import psycopg

from commerce_connector import comparison, db, lists, model
from commerce_connector.comparison import Row
from commerce_connector.dead_events import find_tenant
from commerce_connector.lists import CREATION, UPDATE, ListPage, Lists
from commerce_connector.reader import (
    NoReaderError,
    NotLoadedError,
    PermanentError,
    Product,
    ReadError,
    ReadRequest,
    Resource,
    SetupError,
    ShopNotActiveError,
    State,
    Stock,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.secret_box import SecretBoxError
from commerce_connector.worker import CLASS_NAME, PACKAGE, parse_topic

CHANGES, FULL = "changes", "full"
WITH_CURSOR = (Resource.ORDER, Resource.PRODUCT)  # stock has no list of changes, it is always compared in full
WEBHOOK = "webhook"
# The first number of the two-number advisory lock of a run. See model.STOCK_LOCK and credentials.CREDENTIAL_LOCK.
RUN_LOCK = 7_301_005

# Classes of findings that are no difference of one object. The others are in comparison.py and lists.py.
UNREADABLE = "unreadable"
NOT_REPAIRED = "not_repaired"
READABLE_AGAIN = "readable_again"
SAFETY_STOP = "safety_stop"
LIST_NOT_WHOLE = "list_not_whole"
WEBHOOKS_SILENT = "webhooks_silent"
WEBHOOKS_NOT_CHECKED = "webhooks_not_checked"

ADDED, REPLACED, MARKED_GONE, NONE = "added", "replaced", "marked_gone", "none"

logger = logging.getLogger("commerce_connector.reconcile")


@dataclass(frozen=True)
class Settings:
    """Starting values, not measured results. Times are in seconds if the name says nothing else."""

    changes_every: float = 15 * 60
    full_every: float = 24 * 60 * 60
    changes_retry: float = 5 * 60  # after a run that failed
    full_retry: float = 60 * 60
    full_grace: float = 60 * 60  # so late may a full comparison be before it goes in front of the change reads
    overlap: float = 10 * 60  # so far before the cursor does a change read start
    first_slice_days: float = 7  # of the first load; each slice is as long as all before it together
    gone_rows: int = 10  # the safety stop: more rows than this, and
    gone_share: float = 0.1  # more than this part of all live rows
    silent_runs: int = 3  # so many runs found changes, and no event came
    silent_days: float = 7  # how far back these runs may lie
    read_timeout: float = 30  # one read by id
    webhook_timeout: float = 60
    tries: int = 5  # for one page or one read by id
    overlap_tries: int = 3  # reads of one object while others change it
    unreadable_after: int = 3  # so many runs could not read an object, while the shop answered: go on without it
    failure_days: float = 7  # how far back these runs may lie
    witnesses: int = 2  # stored objects that are asked for to see if the shop answers
    ahead: int = 3  # if they fail too: so many of the next objects are tried before the list ends
    bad_reads: int = 10  # if nothing is stored yet, so many failed reads in a row end the list
    backoff_base: float = 2
    longest_wait: float = 10 * 60  # all waits for one request together; a longer pause ends the run
    database_deadline: float = 10  # for each step on the database
    connect_timeout: int = 5
    ping: float = 60  # so often a run that waits shows the database that it is alive
    frozen: float = 10 * 60  # Postgres ends a run that shows nothing for so long, and frees its lock
    poll: float = 5
    outage_cap: float = 30

    def __post_init__(self) -> None:
        if min(self.changes_every, self.full_every, self.first_slice_days, self.read_timeout, self.poll) <= 0:
            raise ValueError("every time must be above zero")
        if (
            min(self.tries, self.overlap_tries, self.bad_reads, self.silent_runs, self.unreadable_after, self.witnesses)
            < 1
        ):
            raise ValueError("every number of tries must be at least 1")
        if self.overlap < 0 or not 0 <= self.gone_share <= 1 or self.gone_rows < 0:
            raise ValueError("overlap and gone_rows must be zero or more, gone_share a part of one")
        if self.frozen < 2 * max(self.ping, self.read_timeout, 60, self.webhook_timeout):
            raise ValueError("frozen must be much longer than the longest time between two steps on the database")


class Stopped(Exception):
    """The process was asked to stop. The run has no end, like one that died, and the next one does it again."""


@dataclass
class Counts:
    compared: int = 0
    loaded: int = 0
    repaired: int = 0
    marked_gone: int = 0
    remaining: int = 0
    not_visible: int = 0


@dataclass(frozen=True)
class Number:
    """Taken and committed before the platform is asked (ADR 0002, "The number of a read")."""

    value: int
    at: datetime


@dataclass(frozen=True, repr=False)
class Held:
    """A state that would mark parts of its object as gone. It waits for the end of its list."""

    resource: Resource  # of the state
    state: State
    number: Number
    back_at: Number | None
    losing: int


@dataclass
class Shop:
    tenant_id: UUID
    shop_id: UUID
    platform: str
    shop_key: str = field(repr=False)
    order_window_days: int | None


class Run:
    """One comparison of one shop, under its lock."""

    def __init__(
        self,
        conn: db.DeadlineConnection,
        shop: Shop,
        kind: str,
        source: Lists,
        settings: Settings,
        pause: Callable[[float], None],
        accept_gone: bool = False,
    ) -> None:
        self.conn, self.shop, self.kind, self.source, self.settings = conn, shop, kind, source, settings
        self.pause, self.accept_gone = pause, accept_gone
        self.counts = Counts()
        self.loading = False  # the first load reports no findings: nothing was lost yet
        self.failed: str | None = None  # the first error that ended a list
        self._undone: dict[tuple[str, str], str] = {}  # objects that wait for the next run, with the error
        self._unproven: list[tuple[Resource, str, str]] = []  # failed reads that may be the fault of the shop
        self._history: dict[tuple[str, str], tuple[int, bool]] = {}  # failed runs, given up
        self._answered: dict[Resource, str] = {}  # the last object of each kind that could be read in this run
        self._left: set[tuple[str, str]] = set()  # objects that this run could not finish
        self._ahead: list[str] = []  # the objects that this list will ask for next
        self._held: list[Held] = []
        self._allowed = 0  # so many parts may the next write mark as gone
        self.id: UUID | None = None

    # --- the frame of a run ---

    def execute(self) -> str | None:
        """Returns the class of the error that ended the run early, or None if it is complete."""
        with self._transaction() as conn:
            (self.id,) = conn.execute(
                "insert into reconciliation_run (tenant_id, shop_id, kind) values (%s, %s, %s) returning id",
                (*self._key, self.kind),
            ).fetchone()
        try:
            self._history = self._load_history()
            self._changes() if self.kind == CHANGES else self._full()
            if self._unproven and (self._answered or any(map(self._others_answer, WITH_CURSOR))):
                # A few objects failed, and the copy has no other one of their kind. But the shop answers.
                self._blame_the_objects()
            self.counts.remaining += len(self._unproven)
            error_class = self.failed or next(iter(self._undone.values()), None)
        except (psycopg.Error, Stopped):
            raise  # nothing more can be written, or nothing more should be
        except ReadError as error:
            error_class = error.kind
        except Exception as error:
            error_class = self._unexpected(error)
        with self._transaction() as conn:
            conn.execute(
                """
                update reconciliation_run
                set finished_at = clock_timestamp(), error_class = %s, compared = %s, loaded = %s, repaired = %s,
                    marked_gone = %s, remaining = %s, not_visible = %s
                where tenant_id = %s and id = %s
                """,
                (error_class, *vars(self.counts).values(), self.shop.tenant_id, self.id),
            )
        text = ", ".join(f"{name} {value}" for name, value in vars(self.counts).items())
        level = logging.WARNING if error_class or self.counts.remaining else logging.INFO
        logger.log(level, "shop %s: %s: %s: %s", self.shop.shop_id, self.kind, error_class or "complete", text)
        return error_class

    def _unexpected(self, error: Exception) -> str:
        name = type(error).__name__
        name = name if CLASS_NAME.fullmatch(name) else "Exception"
        places = traceback.extract_tb(error.__traceback__)
        place = next((frame for frame in reversed(places) if frame.filename.startswith(PACKAGE)), places[-1])
        file = os.path.basename(place.filename)
        logger.error("shop %s: %s: unexpected %s at %s:%s", self.shop.shop_id, self.kind, name, file, place.lineno)
        return f"unexpected:{name}"

    @property
    def _key(self) -> tuple[UUID, UUID]:
        return self.shop.tenant_id, self.shop.shop_id

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        self.conn.deadline = time.monotonic() + self.settings.database_deadline
        with db.tenant_transaction(self.conn, self.shop.tenant_id):
            yield self.conn

    def _number(self) -> Number:
        self.conn.deadline = time.monotonic() + self.settings.database_deadline
        return Number(*self.conn.execute("select nextval('read_number_seq'), clock_timestamp()").fetchone())

    def _each(self, steps: Iterable[Callable[[], None]]) -> None:
        """One list that cannot be read must not hold up the others."""
        for step in steps:
            self._held = []
            try:
                step()
            except (ShopNotActiveError, SetupError):
                raise
            except (TemporaryError, PermanentError) as error:
                self.failed = self.failed or error.kind
                logger.warning("shop %s: %s: a list was not read: %s", self.shop.shop_id, self.kind, error.kind)

    def _ask[T](self, request: Callable[[], T], tries: int | None = None) -> tuple[Number, T]:
        """Send one request until it is answered, with a new number for each try."""
        failures, waited, tries = 0, 0.0, tries or self.settings.tries
        while True:
            self.pause(0)
            number = self._number()
            try:
                return number, request()
            except (ShopNotActiveError, SetupError):
                raise  # another try would change nothing before a person does
            except ThrottledError as error:
                wait = error.wait_seconds * random.uniform(1, 1.1) + 0.01
                waited += wait
                if waited > self.settings.longest_wait:
                    raise
            except TemporaryError as error:
                failures += 1
                # Such an answer is no outage, and it seldom changes. The second try is for a change between requests.
                if failures >= (min(tries, 2) if isinstance(error, NotLoadedError) else tries):
                    raise
                wait = self.settings.backoff_base * 2 ** (failures - 1) * random.uniform(0.5, 1)
            self.pause(wait)

    # --- the change read ---

    def _changes(self) -> None:
        def step(resource: Resource) -> None:
            newest, loaded_back_to, completed = self._cursor(resource)
            if not completed:
                self.loading = True
                try:
                    newest = self._first_load(resource, newest, loaded_back_to)
                finally:
                    self.loading = False
            # Also right after the first load: it took its time, and the shop did not stand still.
            self._change_read(resource, newest)

        self._each(partial(step, resource) for resource in WITH_CURSOR)
        self._check_silence()
        self._check_webhooks()

    def _cursor(self, resource: Resource) -> tuple[datetime | None, datetime | None, bool]:
        with self._transaction() as conn:
            row = conn.execute(
                """
                select newest_source_time, loaded_back_to, completed_at is not null from sync_cursor
                where tenant_id = %s and shop_id = %s and resource = %s
                """,
                (*self._key, resource),
            ).fetchone()
        return row or (None, None, False)

    def _save_cursor(
        self, resource: Resource, newest: datetime | None, loaded_back_to: datetime | None = None, done: bool = False
    ) -> None:
        """It never goes back: an empty list, or one whose newest object was deleted, keeps the old time."""
        with self._transaction() as conn:
            conn.execute(
                """
                insert into sync_cursor as stored
                    (tenant_id, shop_id, resource, newest_source_time, loaded_back_to, completed_at)
                values (%s, %s, %s, %s, %s, case when %s then clock_timestamp() end)
                on conflict (tenant_id, shop_id, resource) do update
                set newest_source_time = greatest(stored.newest_source_time, excluded.newest_source_time),
                    loaded_back_to = coalesce(excluded.loaded_back_to, stored.loaded_back_to),
                    completed_at = coalesce(stored.completed_at, excluded.completed_at)
                """,
                (*self._key, resource, newest, loaded_back_to, done),
            )

    def _first_load(self, resource: Resource, newest: datetime | None, loaded_back_to: datetime | None) -> datetime:
        """Everything that the shop shows, the newest slice of creation times first. Returns the cursor.

        The cursor is the newest time on the first page that shows anything. Later pages are read later, and an object
        of the first page can have changed by then.
        """
        now, width = self._number().at, timedelta(days=self.settings.first_slice_days)
        window = self.shop.order_window_days if resource is Resource.ORDER else None
        oldest = lists.BEGINNING if window is None else now - timedelta(days=window)
        end = loaded_back_to
        if newest is None:
            # Every slice so far was empty. An object that was created since then would be in none of the others.
            end = None
        while True:
            start = None
            if self.source.loads_by_time(resource):
                start = (end or now) - max(width, now - (end or now))
                start = None if start <= oldest else start
            for number, page in self._pages(resource, CREATION, start, end):
                self._check(page, number)
                newest = newest or self._newest(page, number)
            self._settle_parts()
            if any(one[0] == resource for one in self._undone):
                raise TemporaryError("a part of this slice could not be loaded")
            # Only now: a slice counts when all of it is stored.
            self._save_cursor(resource, newest, start, done=start is None)
            if start is None:
                return newest
            end = start

    def _change_read(self, resource: Resource, cursor: datetime | None) -> None:
        start = None if cursor is None else cursor - timedelta(seconds=self.settings.overlap)
        newest, first = None, True
        for number, page in self._pages(resource, UPDATE, start):
            self._check(page, number)
            if first or not self.source.newest_first:
                # A list with the newest first shows no object that changes behind the first page. If its cursor came
                # from a later page, the next run could start after such a change.
                newest = max(filter(None, (newest, self._newest(page, number))), default=None)
            first = False
        self._settle_parts()
        if not any(one[0] == resource for one in self._undone):
            self._save_cursor(resource, newest)

    @staticmethod
    def _newest(page: ListPage, number: Number) -> datetime | None:
        """The newest source time of a page. A time from the future, for example from a wrong import, does not count:
        after it the change read would see nothing for years."""
        latest = number.at + timedelta(hours=1)
        times = [row.source_updated_at for row in page.rows if row.source_updated_at]
        return max((time for time in times if time <= latest), default=None)

    # --- the full comparison ---

    def _full(self) -> None:
        def step(group: tuple[Resource, ...]) -> None:
            before, seen = self._number(), {resource: set() for resource in group}
            for number, page in self._pages(group[0], CREATION):
                self._check(page, number, seen)
            for resource in group:
                self._find_gone(resource, seen[resource], before)

        self._each(partial(step, group) for group in self.source.groups)

    def _find_gone(self, resource: Resource, seen: set[str], before: Number) -> None:
        """What the copy has and the whole list does not. Each one is asked for by its id before it is marked."""
        stored = self._live_before(resource, before)
        if resource is Resource.ORDER and self.shop.order_window_days is not None:
            # An order can leave the window during the run, so the last day does not count.
            visible = timedelta(days=self.shop.order_window_days - model.WINDOW_MARGIN_DAYS)
            old = {one for one, created in stored if created < before.at - visible}
            self.counts.not_visible += len(old - seen)
            stored = [row for row in stored if row[0] not in old]
        gone: list[tuple[str, State | None, Number]] = []
        live_parts, gone_parts = self._live_parts(resource), 0

        def too_many() -> bool:
            parts = gone_parts + sum(one.losing for one in self._held if one.resource is resource)
            # An item of stock is no row of its own, only its levels are.
            objects = 0 if resource is Resource.STOCK else len(gone)
            return self._too_many(objects, len(stored)) or self._too_many(parts, live_parts)

        absent = [source_id for source_id, _ in stored if source_id not in seen]
        for position, source_id in enumerate(absent, start=1):
            self._ahead = absent[position : position + self.settings.ahead]
            found = self._read(resource, source_id)
            if found is None:
                continue  # it could not be read, which is reported there
            number, states = found
            state = None if states is None else states[0]
            if not comparison.is_gone(state):
                # The list leaves it out, for example because of its status.
                for one in self._examine(resource, source_id, None, states, number):
                    self._note_success(Resource.STOCK if isinstance(one, Stock) else resource, one.source_id)
                continue
            gone.append((source_id, state, number))
            gone_parts += self._live_parts(resource, source_id)
            if too_many():
                break
        stop, held = too_many(), self._take_held(resource)
        if stop:
            self._stop(resource, len(gone) + len(held))
            return
        for source_id, state, number in gone:
            self._mark_gone(resource, source_id, state, number)
        self._write_held(held)

    # --- the safety stop ---

    def _too_many(self, lost: int, live: int) -> bool:
        limit = max(self.settings.gone_rows, self.settings.gone_share * live)
        return lost > limit and not self.accept_gone

    def _stop(self, resource: Resource, objects: int) -> None:
        """Perhaps the address of the shop is wrong, or the shop was restored. A person has to look."""
        self.counts.remaining += objects
        self._report(resource, None, SAFETY_STOP)
        logger.error(
            "shop %s: too many rows (%s) look gone; none is marked, see the README", self.shop.shop_id, resource
        )

    def _live_parts(self, resource: Resource, source_id: str | None = None) -> int:
        """The live levels or variants, of one object or of the whole shop. An order has no such parts."""
        if resource is Resource.ORDER:
            return 0
        if resource is Resource.STOCK:
            query = """
                select count(*) from inventory_level p where p.tenant_id = %(tenant)s and p.shop_id = %(shop)s
                  and p.gone_at is null and (%(id)s::text is null or p.source_item_id = %(id)s)
            """
        else:
            query = """
                select count(*) from variant v join product p on p.tenant_id = v.tenant_id and p.id = v.product_id
                where v.tenant_id = %(tenant)s and v.shop_id = %(shop)s
                  and v.gone_at is null and (%(id)s::text is null or p.source_id = %(id)s)
            """
        with self._transaction() as conn:
            key = {"tenant": self.shop.tenant_id, "shop": self.shop.shop_id, "id": source_id}
            return conn.execute(query, key).fetchone()[0]

    def _take_held(self, resource: Resource) -> list[Held]:
        taken = [one for one in self._held if one.resource is resource]
        self._held = [one for one in self._held if one.resource is not resource]
        return taken

    def _settle_parts(self) -> None:
        """At the end of a list of changes: write what was held back, unless it is too much."""
        for resource in (Resource.PRODUCT, Resource.STOCK):
            held = self._take_held(resource)
            if held and self._too_many(sum(one.losing for one in held), self._live_parts(resource)):
                self._stop(resource, len(held))
            else:
                self._write_held(held)

    def _write_held(self, held: list[Held]) -> None:
        for one in held:
            self._allowed = one.losing
            try:
                written = self._apply(one.state, one.number, one.back_at)
            finally:
                self._allowed = 0
            if not written or self._take_held(one.resource):
                # It changed since we read it. The next run reads it again, and counts it again.
                self._leave(one.resource, one.state.source_id, "overlapping_read")

    def _live_before(self, resource: Resource, before: Number) -> list[tuple[str, datetime | None]]:
        """The live rows, without those that were read after the list began: they exist, and the list may lack them."""
        with self._transaction() as conn:
            if resource is Resource.STOCK:
                query = """
                    select source_item_id, null from inventory_level where tenant_id = %s and shop_id = %s
                    group by source_item_id having bool_or(gone_at is null) and max(read_number) < %s order by 1
                """
            else:
                table, created = (
                    ("shop_order", "source_created_at") if resource is Resource.ORDER else ("product", "null")
                )
                query = f"""
                    select source_id, {created} from {table}
                    where tenant_id = %s and shop_id = %s and gone_at is null and read_number < %s order by 1
                """
            return conn.execute(query, (*self._key, before.value)).fetchall()

    # --- one page, one object ---

    def _pages(
        self, resource: Resource, by: str, start: datetime | None = None, end: datetime | None = None
    ) -> Iterator[tuple[Number, ListPage]]:
        listing, hidden = self.source.pages(*self._key, resource, by, start, end), False
        while True:
            number, page = self._ask(lambda: next(listing, None))
            if page is None:
                break
            hidden |= page.hidden
            yield number, page
        if hidden:
            # What is missing in a full list is asked for by its id, and an object that the shop counts but cannot
            # show does not count as gone there. So nothing is marked wrongly, but somebody should know.
            self._report(resource, None, LIST_NOT_WHOLE)

    def _check(self, page: ListPage, number: Number, seen: dict[Resource, set[str]] | None = None) -> None:
        """Compare the rows of a page, and repair what differs."""
        stored: dict[Resource, dict] = {}
        with self._transaction() as conn:
            for resource in {row.resource for row in page.rows}:
                ids = [row.source_id for row in page.rows if row.resource is resource]
                stored[resource] = comparison.load(conn, *self._key, resource, ids)
        differ = [
            row
            for row in page.rows
            if row.problem is None
            and comparison.classify(row, stored[row.resource].get(row.source_id), number.value) is not None
        ]
        for row in page.rows:
            self.counts.compared += 1
            if differ and differ[0] is row:
                differ.pop(0)
            self._ahead = [other.source_id for other in differ if other.resource is row.resource]
            if seen is not None:
                seen[row.resource].add(row.source_id)
            if row.problem is not None:
                self._cannot_read(row.resource, row.source_id, row.problem)
                continue
            kind = None
            if not row.look_inside or self.kind == CHANGES:
                if comparison.classify(row, stored[row.resource].get(row.source_id), number.value) is None:
                    if not row.look_inside:
                        self._note_success(row.resource, row.source_id)  # for example, a worker repaired it
                    continue
                # A repair of a row before this one can have settled it: a product comes with its stock.
                with self._transaction() as conn:
                    now = comparison.load(conn, *self._key, row.resource, [row.source_id]).get(row.source_id)
                kind = comparison.classify(row, now, number.value)
                if kind is None:
                    continue
                if kind == comparison.NEWER_HERE:
                    self._report(row.resource, row.source_id, kind)
                    continue
            found = self._read(row.resource, row.source_id)
            if found is None:
                continue
            again, states = found
            if seen is not None and row.resource is not Resource.STOCK and comparison.is_gone(states and states[0]):
                seen[row.resource].discard(row.source_id)  # it went away behind the list, so it is asked for again
            back_at = number if kind == comparison.WENT_BACK else None
            for state in self._examine(row.resource, row.source_id, back_at, states, again):
                self._note_success(Resource.STOCK if isinstance(state, Stock) else row.resource, state.source_id)
                if seen is not None:
                    resource = Resource.STOCK if isinstance(state, Stock) else row.resource
                    if resource in seen:
                        seen[resource].add(state.source_id)

    def _read(self, resource: Resource, source_id: str) -> tuple[Number, list[State] | None] | None:
        """One resource by its id. None if it cannot be read; that is reported, and the run goes on."""
        key = (resource, source_id)
        given_up = self._history.get(key, (0, False))[1]
        try:
            number, states = self._read_once(resource, source_id, tries=1 if given_up else None)
        except PermanentError as error:
            self._undone.pop(key, None)
            self._cannot_read(resource, source_id, str(error))
            return None
        except (ShopNotActiveError, SetupError):
            raise
        except TemporaryError as error:
            if given_up:
                self._leave(resource, source_id, error.kind)
                return None
            self._undone[key] = error.kind
            self._unproven.append((resource, source_id, error.kind))
            if isinstance(error, NotLoadedError) or self._still_answers(resource):
                self._blame_the_objects()
            return None
        self._undone.pop(key, None)
        self._answered[resource] = source_id
        if any(one[0] is resource for one in self._unproven):
            self._blame_the_objects()
        if states is not None and states[0].source_id != source_id:
            self._cannot_read(resource, source_id, "the answer has another id")
            return None
        return number, states

    def _read_once(self, resource: Resource, source_id: str, tries: int | None = None):
        request = ReadRequest(*self._key, self.shop.platform, resource, source_id)
        return self._ask(lambda: self.source.read(request, self.settings.read_timeout), tries)

    def _still_answers(self, resource: Resource) -> bool:
        """After a failed read: is it the object or the shop? Ask for others of this kind.

        Raises an error if they fail too. Then the list ends, and no failure counts.
        """
        answered = self._others_answer(resource)
        if answered is False:
            # Perhaps most of the stored ones are broken. A healthy object behind this one must still get its turn.
            answered = self._any_answers(resource, self._ahead[: self.settings.ahead], tries=2)
        if answered is False or (answered is None and len(self._unproven) >= self.settings.bad_reads):
            self._unproven = []
            raise TemporaryError("no object of this kind can be read")
        return bool(answered)  # None: nobody to ask yet, so the next reads show it

    def _others_answer(self, resource: Resource) -> bool | None:
        """Can objects of this kind be read that could be read before? None: there is none.

        First the one that was read last, in this run or before it. It is the most likely one to work.
        """
        table, column = {
            Resource.ORDER: ("shop_order", "source_id"),
            Resource.PRODUCT: ("product", "source_id"),
            Resource.STOCK: ("inventory_level", "source_item_id"),
        }[resource]
        failed = [source_id for _, source_id, _ in self._unproven] + [source_id for _, source_id in self._history]
        with self._transaction() as conn:
            rows = conn.execute(
                f"""
                with stored as (
                    select {column} as id, max(read_number) as number from {table}
                    where tenant_id = %s and shop_id = %s and gone_at is null and {column} <> all (%s::text[])
                    group by 1
                )
                (select id from stored order by number desc limit 1)
                union all
                (select id from stored order by random() limit %s)
                """,
                (*self._key, failed, self.settings.witnesses),
            ).fetchall()
        last = [source_id for kind, source_id in self._answered.items() if kind is resource and source_id not in failed]
        found = list(dict.fromkeys([*last, *(source_id for (source_id,) in rows)]))[: self.settings.witnesses]
        return self._any_answers(resource, found) if found else None

    def _any_answers(self, resource: Resource, source_ids: list[str], tries: int | None = None) -> bool:
        for source_id in source_ids:
            try:
                self._read_once(resource, source_id, tries)
                return True
            except (ShopNotActiveError, SetupError):
                raise
            except (NotLoadedError, PermanentError):
                return True
            except TemporaryError:
                continue
        return False

    def _note_success(self, resource: Resource, source_id: str) -> None:
        """An object that earlier runs could not read is fine now. Without this, single failures would add up."""
        key = (resource, source_id)
        if key not in self._history or key in self._left:
            return
        if any(one.resource is resource and one.state.source_id == source_id for one in self._held):
            return  # not written yet; if it is, the repair ends the count
        del self._history[key]
        self._report(resource, source_id, READABLE_AGAIN)

    def _blame_the_objects(self) -> None:
        """The shop answers, so the reads that failed are the fault of their objects."""
        unproven, self._unproven = self._unproven, []
        for resource, source_id, kind in unproven:
            self._leave(resource, source_id, kind)

    def _load_history(self) -> dict[tuple[str, str], tuple[int, bool]]:
        """For each object that earlier runs could not read: how many runs, and was it given up? A success ends it."""
        with self._transaction() as conn:
            rows = conn.execute(
                """
                select f.resource, f.source_id, count(distinct f.run_id), bool_or(f.difference_class = %(given_up)s)
                from reconciliation_run r
                join reconciliation_finding f on f.tenant_id = r.tenant_id and f.run_id = r.id
                where r.tenant_id = %(tenant)s and r.shop_id = %(shop)s
                  and r.started_at > clock_timestamp() - make_interval(secs => %(seconds)s)
                  and f.difference_class in (%(failed)s, %(given_up)s) and f.source_id is not null
                  and not exists (
                      select 1 from reconciliation_finding g
                      join reconciliation_run s on s.tenant_id = g.tenant_id and s.id = g.run_id
                      where g.tenant_id = f.tenant_id and g.source_id = f.source_id and g.resource = f.resource
                        and s.shop_id = r.shop_id and (g.action <> 'none' or g.difference_class = %(success)s) and g.id > f.id
                  )
                group by f.resource, f.source_id
                """,
                {
                    "tenant": self.shop.tenant_id,
                    "shop": self.shop.shop_id,
                    "seconds": self.settings.failure_days * 86400,
                    "failed": NOT_REPAIRED,
                    "given_up": UNREADABLE,
                    "success": READABLE_AGAIN,
                },
            ).fetchall()
        return {(resource, source_id): (runs, given_up) for resource, source_id, runs, given_up in rows}

    def _cannot_read(self, resource: Resource, source_id: str, problem: str) -> None:
        """Another try changes nothing. The full comparison reports it every day until somebody repairs it."""
        self.counts.remaining += 1
        self._report(resource, source_id, UNREADABLE)
        logger.error("shop %s: %s %s cannot be read: %s", self.shop.shop_id, resource, source_id, problem)

    def _examine(
        self, resource: Resource, source_id: str, back_at: Number | None, states: list[State] | None, number: Number
    ) -> list[State]:
        """Bring the copy to the state of a read by id. Returns the states that exist in the end.

        `back_at` is the number of an earlier read that showed a source time before the stored one.
        """
        ids = {source_id}
        for _ in range(self.settings.overlap_tries):
            if states is None or (comparison.is_gone(states[0]) and resource is not Resource.STOCK):
                # A delete event together with this read is the same proof as for the worker. Without one, only the
                # full comparison may mark it, after all of its list.
                if self._deleted_since(resource, list(ids), None):
                    self._mark_gone(resource, source_id, states[0] if states else None, number)
                return []
            if isinstance(states[0], Product):
                # A WooCommerce product can go away with the delete events of its variations only.
                ids |= {variant.source_id for variant in states[0].variants}
            results = [self._apply(state, number, back_at) for state in states]
            if all(results):
                return states
            back_at = number
            found = self._read(resource, source_id)
            if found is None:
                return []
            number, states = found
        self._leave(resource, source_id, "overlapping_read")
        return states or []

    def _leave(self, resource: Resource, source_id: str, error_class: str) -> None:
        """This object stays as it is for now. The run is then not complete, so the next one looks at it again.

        After some runs that ends: one object must not hold up the shop for ever. It is reported as unreadable, and
        the full comparison tries it again each time.
        """
        key = (resource, source_id)
        self._left.add(key)
        runs, given_up = self._history.get(key, (0, False))
        if given_up or runs + 1 >= self.settings.unreadable_after:
            self._undone.pop(key, None)
            self._history[key] = (runs, True)
            self._cannot_read(resource, source_id, f"{error_class}, in {runs + 1} runs or more")
            return
        self._undone[key] = error_class
        self.counts.remaining += 1
        self._report(resource, source_id, NOT_REPAIRED)

    def _apply(self, state: State, number: Number, back_at: Number | None) -> bool:
        """Write one state if it differs from the copy. False: it must be read again."""
        row = Row.of(state)
        try:
            with self._transaction() as conn:
                window = self._active(conn)
                stored = comparison.load(conn, *self._key, row.resource, [row.source_id]).get(row.source_id)
                kind = comparison.classify(row, stored, number.value)
                if kind is None:
                    return True
                if kind == comparison.NEWER_HERE:
                    self._report(row.resource, row.source_id, kind, conn=conn)
                    return True
                if kind == comparison.WENT_BACK and (back_at is None or stored.read_number >= back_at.value):
                    return False  # one read alone can come from a server of the platform that is behind
                lost = comparison.losing(row, stored)
                if lost > self._allowed:
                    self._held.append(Held(row.resource, state, number, back_at, lost))
                    return True
                read = self._as_read(row.resource, row.source_id, number, back=kind == comparison.WENT_BACK)
                outcome = model.store(conn, read, state, others_reading=False, order_window_days=window)
                ids = [row.source_id, *(row.children if row.resource is Resource.PRODUCT else ())]
                if outcome == model.OLDER:
                    # A worker was faster. Look again: `older` alone does not say that nothing differs.
                    stored = comparison.load(conn, *self._key, row.resource, [row.source_id]).get(row.source_id)
                    return comparison.classify(row, stored, number.value) in (None, comparison.NEWER_HERE)
                action = ADDED if stored is None or not stored.live else REPLACED
                seen = None if row.resource is Resource.STOCK else self._event_seen(conn, ids, row.source_updated_at)
                self._report(row.resource, row.source_id, kind, action, seen, conn)
        except model.OverlapError:
            return False
        if self.loading:
            self.counts.loaded += 1
        else:
            self.counts.repaired += 1
            self._history.pop((row.resource, row.source_id), None)  # the finding above ends the count
        self.counts.marked_gone += lost
        # A worker can have read a delete after our read and before our commit. It found no row and closed its event.
        # Its number is higher than ours and was committed before it asked, so it is visible now.
        return not self._deleted_since(row.resource, ids, number)

    def _mark_gone(self, resource: Resource, source_id: str, state: State | None, number: Number) -> None:
        with self._transaction() as conn:
            window = self._active(conn)
            stored = comparison.load(conn, *self._key, resource, [source_id]).get(source_id)
            # As for an empty read, only the number of the read counts here.
            read = self._as_read(resource, source_id, number, back=True, proven=True)
            if resource is Resource.STOCK:
                state = Stock(source_id, (), complete=True)
            outcome = model.store(conn, read, state, others_reading=False, order_window_days=window)
            if outcome == model.NOT_VISIBLE:
                self.counts.not_visible += 1
            if outcome not in (model.GONE, model.APPLIED):
                return
            self._report(resource, source_id, comparison.GONE_AT_SOURCE, MARKED_GONE, conn=conn)
        self.counts.repaired += 1
        parts = sum(child.live for child in stored.children.values()) if stored else 0
        self.counts.marked_gone += parts + (resource is not Resource.STOCK)

    def _as_read(
        self, resource: Resource, source_id: str, number: Number, *, back: bool = False, proven: bool = False
    ) -> model.Read:
        return model.Read(
            *self._key,
            self.shop.platform,
            resource,
            source_id,
            source_location_id=None,
            after_delete=proven,
            read_number=number.value,
            fetched_at=number.at,
            time_went_back=back,
        )

    def _active(self, conn: psycopg.Connection) -> int | None:
        """The visible window. A shop that was paused during a read gets nothing written, as in the worker."""
        status, window = conn.execute(
            "select status, order_window_days from shop where tenant_id = %s and id = %s", self._key
        ).fetchone()
        if status != "active":
            raise ShopNotActiveError("the shop was stopped during the run")
        return window

    # --- events ---

    def _deleted_since(self, resource: Resource, source_ids: list[str], number: Number | None) -> bool:
        """Did a delete event come for one of these ids? With a number: one that was read after it."""
        with self._transaction() as conn:
            rows = conn.execute(
                """
                select distinct topic from raw_event
                where tenant_id = %s and shop_id = %s and source_id = any (%s::text[]) and read_number > %s
                """,
                (*self._key, source_ids, number.value if number else 0),
            ).fetchall()
        return any(parse_topic(topic) == (resource, True) for (topic,) in rows)

    def _event_seen(self, conn: psycopg.Connection, source_ids: list[str], changed: datetime) -> bool:
        """Did an event tell about this change? One without a source time counts by the time when it came."""
        return conn.execute(
            """
            select exists (
                select 1 from raw_event
                where tenant_id = %s and shop_id = %s and source_id = any (%s::text[])
                  and coalesce(source_updated_at, received_at) >= %s
            )
            """,
            (*self._key, source_ids, changed.replace(microsecond=0)),
        ).fetchone()[0]

    # --- reports ---

    def _report(
        self,
        resource: str,
        source_id: str | None,
        difference: str,
        action: str = NONE,
        event_seen: bool | None = None,
        conn: psycopg.Connection | None = None,
    ) -> None:
        if self.loading and action in (ADDED, REPLACED):
            return
        if conn is None:
            with self._transaction() as own:
                return self._report(resource, source_id, difference, action, event_seen, own)
        conn.execute(
            """
            insert into reconciliation_finding
                (tenant_id, run_id, resource, source_id, difference_class, action, event_seen)
            values (%s, %s, %s, %s, %s, %s, %s)
            """,
            (self.shop.tenant_id, self.id, resource, source_id, difference, action, event_seen),
        )

    def _check_silence(self) -> None:
        """Several runs found changes, and since the first of them no event of this kind came at all."""
        for resource in WITH_CURSOR:
            with self._transaction() as conn:
                runs, since = conn.execute(
                    """
                    select count(*), min(started_at) from (
                        select r.started_at from reconciliation_run r
                        where r.tenant_id = %s and r.shop_id = %s and r.kind = 'changes'
                          and r.started_at > clock_timestamp() - make_interval(secs => %s)
                          and exists (
                              select 1 from reconciliation_finding f
                              where f.tenant_id = r.tenant_id and f.run_id = r.id and f.resource = %s
                                and not f.event_seen
                          )
                        order by r.started_at desc limit %s
                    ) found_changes
                    """,
                    (*self._key, self.settings.silent_days * 86400, resource, self.settings.silent_runs),
                ).fetchone()
                if runs < self.settings.silent_runs:
                    continue
                topics = conn.execute(
                    """
                    select distinct topic from raw_event where tenant_id = %s and shop_id = %s and received_at >= %s
                    """,
                    (*self._key, since),
                ).fetchall()
                if any(parse_topic(topic)[0] is resource for (topic,) in topics):
                    continue
                self._report(resource, None, WEBHOOKS_SILENT, conn=conn)
            logger.warning("shop %s: webhooks silent: %s changes come without any event", self.shop.shop_id, resource)

    def _check_webhooks(self) -> None:
        shop = self.shop
        try:
            _, problems = self._ask(
                lambda: self.source.webhook_problems(*self._key, shop.shop_key, self.settings.webhook_timeout)
            )
        except (TemporaryError, ThrottledError, PermanentError) as error:
            if isinstance(error, ShopNotActiveError | SetupError):
                raise
            # The comparison itself is done, so the run stays complete.
            self._report(WEBHOOK, None, WEBHOOKS_NOT_CHECKED)
            logger.warning("shop %s: the webhooks could not be checked: %s", shop.shop_id, error.kind)
            return
        for topic, problem in problems or ():
            self._report(WEBHOOK, topic, problem)
            logger.warning("shop %s: %s: %s", shop.shop_id, problem, topic)


class Job:
    """Compares the shops one after the other. Start more processes for more speed; the locks keep them apart."""

    def __init__(self, sources: dict[str, Lists], settings: Settings | None = None, dbname: str | None = None) -> None:
        self.sources, self.settings, self.dbname = sources, settings or Settings(), dbname
        self.stopping = False
        self._last_was_full = False
        self._without_source: set[UUID] = set()  # shops that the log has named already

    def run(self, once: bool = False) -> None:
        failures = 0
        while not self.stopping:
            try:
                worked = self.step()
                failures = 0
            except Stopped:
                return
            except psycopg.Error as error:
                # The database is away, or it ended the run. The lock is free then, and the shop is due again.
                failures += 1
                logger.error("database error %s (%s), trying again", type(error).__name__, error.sqlstate)
                longest = min(self.settings.outage_cap, 2.0 ** min(failures, 10))
                self._sleep(random.uniform(longest / 2, longest))
                continue
            if not worked:
                if once:
                    return
                self._sleep(self.settings.poll * random.uniform(0.5, 1.5))

    def step(self) -> bool:
        """One run of the shop that waits longest. A long full comparison must not hold up the change reads, so the
        list is asked for again after each run, and the change reads come first.

        If there are more change reads than this process can do, that would be for ever. So a full comparison that is
        late goes first, but never two of them in a row.
        """
        settings = self.settings
        turns = [
            (CHANGES, settings.changes_every, settings.changes_retry),
            (FULL, settings.full_every, settings.full_retry),
        ]
        if not self._last_was_full:
            turns.insert(0, (FULL, settings.full_every + settings.full_grace, settings.full_retry))
        for kind, every, retry in turns:
            with self._connect() as conn:
                shops = conn.execute(
                    "select tenant_id, shop_id from shops_due(%s, %s, %s)",
                    (kind, timedelta(seconds=every), timedelta(seconds=retry)),
                ).fetchall()
            for tenant_id, shop_id in shops:
                self._last_was_full = kind == FULL
                if self.compare(tenant_id, shop_id, kind)[0]:
                    return True
        return False

    def compare(
        self, tenant_id: UUID, shop_id: UUID, kind: str, *, accept_gone: bool = False
    ) -> tuple[bool, str | None]:
        """(did it run, the class of the error). It does not run if another process compares this shop."""
        with self._connect() as conn:
            key = (RUN_LOCK, str(shop_id))
            if not conn.execute("select pg_try_advisory_lock(%s, hashtext(%s))", key).fetchone()[0]:
                return False, "another run is active"
            # An error closes the connection, and that frees the lock too.
            result = self._compare(conn, tenant_id, shop_id, kind, accept_gone)
            conn.execute("select pg_advisory_unlock(%s, hashtext(%s))", key)
            return result

    def _compare(
        self, conn: db.DeadlineConnection, tenant_id: UUID, shop_id: UUID, kind: str, accept_gone: bool
    ) -> tuple[bool, str | None]:
        """Only under the lock."""
        shop, ready = self._shop(conn, tenant_id, shop_id)
        source = self.sources.get(shop.platform)
        if source is None:
            if shop_id not in self._without_source:
                logger.warning("shop %s: this process has no settings for %s", shop_id, shop.platform)
                self._without_source.add(shop_id)
            return False, NoReaderError.kind
        if kind == FULL and not ready:
            return False, "the first load is not complete"  # it would report every object as lost
        run = Run(conn, shop, kind, source, self.settings, lambda seconds: self._wait(conn, seconds), accept_gone)
        try:
            return True, run.execute()
        except psycopg.Error:
            self._note_database_error(run)
            raise

    def _note_database_error(self, run: Run) -> None:
        """The first time the shop is due at once, because the database may have been away for a moment. If the run
        before this one also has no end, the error comes again: this run gets an end, and the shop waits."""
        try:
            with self._connect() as conn, db.tenant_transaction(conn, run.shop.tenant_id):
                conn.execute(
                    """
                    update reconciliation_run r set finished_at = clock_timestamp(), error_class = 'database'
                    where r.tenant_id = %s and r.id = %s and r.finished_at is null and (
                        select b.finished_at is null or b.error_class = 'database' from reconciliation_run b
                        where b.tenant_id = r.tenant_id and b.shop_id = r.shop_id and b.kind = r.kind and b.id < r.id
                        order by b.id desc limit 1
                    )
                    """,
                    (run.shop.tenant_id, run.id),
                )
        except psycopg.Error:
            pass  # it is still away, and the caller waits for it

    @staticmethod
    def _shop(conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID) -> tuple[Shop, bool]:
        with db.tenant_transaction(conn, tenant_id):
            *values, loaded = conn.execute(
                """
                select s.platform, s.shop_key, s.order_window_days,
                       (select count(*) from sync_cursor c
                        where c.tenant_id = s.tenant_id and c.shop_id = s.id and c.completed_at is not null)
                from shop s where s.tenant_id = %s and s.id = %s
                """,
                (tenant_id, shop_id),
            ).fetchone()
        return Shop(tenant_id, shop_id, *values), loaded == len(WITH_CURSOR)

    def _connect(self) -> db.DeadlineConnection:
        """A connection for one run. Each step of the run gets a new deadline."""
        settings = self.settings
        conn = db.connect(
            db.APP_ROLE,
            self.dbname,
            connect_timeout=settings.connect_timeout,
            statement_timeout_ms=int(settings.database_deadline * 1000),
            idle_in_transaction_timeout_ms=int(settings.database_deadline * 1000),
            deadline_seconds=settings.database_deadline,
        )
        try:
            # A process that dies closes its connection, and that frees the lock at once. These are for a process that
            # freezes, and for a machine that goes away without a word.
            limits = {
                "idle_session_timeout": int(settings.frozen * 1000),
                "tcp_keepalives_idle": 30,
                "tcp_keepalives_interval": 10,
                "tcp_keepalives_count": 3,
            }
            for name, value in limits.items():
                conn.execute("select set_config(%s, %s, false)", (name, str(value)))
        except BaseException:
            conn.close()
            raise
        return conn

    def _wait(self, conn: db.DeadlineConnection, seconds: float) -> None:
        """Wait inside a run. The lock stays, but no transaction is open."""
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            self._sleep(min(left, self.settings.ping))
            if self.stopping:
                raise Stopped
            if left <= self.settings.ping:
                return
            conn.deadline = time.monotonic() + self.settings.database_deadline
            conn.execute("select 1")

    def _sleep(self, seconds: float) -> None:
        # Short sleeps and a plain flag, as in worker.py.
        end = time.monotonic() + seconds
        while not self.stopping and (left := end - time.monotonic()) > 0:
            time.sleep(min(left, 0.1))


def report(conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, runs: int = 10) -> list[str]:
    """The last runs of a shop, the newest first, and what each one found. Ids and counts only."""
    lines = []
    with db.tenant_transaction(conn, tenant_id):
        found = conn.execute(
            """
            select id, kind, started_at, finished_at, error_class, compared, loaded, repaired, marked_gone, remaining,
                   not_visible
            from reconciliation_run where tenant_id = %s and shop_id = %s order by started_at desc limit %s
            """,
            (tenant_id, shop_id, runs),
        ).fetchall()
        for run_id, kind, started, finished, error_class, *numbers in found:
            end = "without an end" if finished is None else error_class or "complete"
            text = ", ".join(f"{name} {value}" for name, value in zip(vars(Counts()), numbers, strict=True))
            lines.append(f"{started:%Y-%m-%d %H:%M %Z}  {kind}  {end}: {text}")
            rows = conn.execute(
                """
                select resource, difference_class, action, count(*), min(source_id)
                from reconciliation_finding where tenant_id = %s and run_id = %s group by 1, 2, 3 order by 1, 2, 3
                """,
                (tenant_id, run_id),
            )
            for resource, difference, action, count, example in rows:
                lines.append(
                    f"    {resource}: {difference}, {action}: {count}" + (f", e.g. {example}" if example else "")
                )
    return lines


def main(sources: dict[str, Lists] | None = None, arguments: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="reconcile", description="Compare the shops with the copy and repair it.")
    parser.add_argument("--once", action="store_true", help="stop when no shop is due")
    parser.add_argument("--shop", type=UUID, help="only this shop, now")
    parser.add_argument("--kind", choices=(CHANGES, FULL), default=CHANGES, help="with --shop: which comparison")
    parser.add_argument(
        "--accept-gone", action="store_true", help="with --shop and --kind full: mark what is gone, however much it is"
    )
    parser.add_argument("--report", action="store_true", help="with --shop: only show the last runs")
    options = parser.parse_args(arguments)
    if options.shop is None and (options.accept_gone or options.report or options.kind != CHANGES):
        parser.error("--kind, --accept-gone and --report need --shop")
    if options.accept_gone and options.kind != FULL:
        parser.error("--accept-gone needs --kind full")
    try:
        tenant_id = None
        if options.shop is not None:
            with db.connect(deadline_seconds=60) as conn:
                tenant_id = find_tenant(conn, None, options.shop)
                if tenant_id is None:
                    sys.exit("There is no shop with this id.")
                if options.report:
                    print("\n".join(report(conn, tenant_id, options.shop)) or "There was no run yet.")
                    return
        db.host(), db.port(), db.database_name(), db.password(db.APP_ROLE)
        job = Job(lists.from_environment() if sources is None else sources)
    except (db.SettingsError, SecretBoxError) as error:
        sys.exit(f"The job cannot start: {error}")
    except psycopg.Error as error:
        sys.exit(f"Database error {type(error).__name__} ({error.sqlstate}).")

    def stop(signum: int, frame: object) -> None:
        job.stopping = True
        # A second signal ends the process at once. That is safe: the next run does the work again.
        signal.signal(signum, signal.SIG_DFL)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if options.shop is None:
        logger.info("started")
        job.run(options.once)
        logger.info("stopped")
        return
    try:
        ran, problem = job.compare(tenant_id, options.shop, options.kind, accept_gone=options.accept_gone)
    except Stopped:
        sys.exit("Stopped.")
    except psycopg.Error as error:
        sys.exit(f"Database error {type(error).__name__} ({error.sqlstate}).")
    if problem:
        sys.exit(f"The comparison {'is not complete' if ran else 'did not run'}: {problem}")


if __name__ == "__main__":
    main()
