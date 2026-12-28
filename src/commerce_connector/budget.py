"""The cost budget of a Shopify shop, shared by all processes through Postgres (ADR 0003).

Shopify gives each pair of app and shop a bucket of points. A request needs its requested cost before it runs
and gets the unused part back after it.
https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits

    reserve   a short transaction: count what is left, note the cost of our request, commit
    ...       the request, without any transaction or lock
    settle    a short transaction: remove the note, take over what the answer says about the bucket

The count is never higher than the real bucket:

  * A request on its way counts in full until its answer is here, although the platform may have counted it
    already.
  * An answer shows the bucket at one moment between our reserve and our settle. What others used in that time
    may be missing in it, so it is subtracted.
  * The restoring that the bucket did since that moment is not added.
  * If a process dies, its note ends by itself and its whole cost counts as used.

The next answer corrects every one of these, so a mistake does not grow. A clock that jumps forward is the one
thing that makes the count too high; `spare` covers a small jump, and the platform's own throttle the rest.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

import psycopg

from commerce_connector import db
from commerce_connector.reader import TemporaryError

# "A single query may not exceed a cost of 1,000 points, regardless of plan limits" (the page above).
QUERY_LIMIT = 1000

logger = logging.getLogger("commerce_connector.budget")


@dataclass(frozen=True)
class Settings:
    """Starting values until the first answer of a shop: the smallest plan, and room for one query of any cost."""

    maximum: float = 2000
    restore_per_second: float = 100
    spare: float = 100  # points that are never used, but at most a tenth of the bucket
    deadline: float = 3  # seconds, for each of the two transactions, from connecting to the commit

    def __post_init__(self) -> None:
        if min(self.maximum, self.restore_per_second, self.deadline) <= 0 or self.spare < 0:
            raise ValueError("maximum, restore_per_second and deadline must be above zero, spare zero or more")


@dataclass(frozen=True)
class Reservation:
    id: UUID
    tenant_id: UUID
    shop_id: UUID
    query_key: str
    cost: float


@dataclass(frozen=True)
class Bucket:
    """What an answer says about the bucket, after its own cost was taken."""

    maximum: float
    available: float
    restore_per_second: float


@dataclass(frozen=True)
class Report:
    """What an answer says about its cost. None means that it says nothing."""

    requested: float | None = None
    used: float | None = None  # None: count the whole reservation
    bucket: Bucket | None = None
    throttled: bool = False


class CostBudget:
    def __init__(self, settings: Settings | None = None, dbname: str | None = None) -> None:
        self.settings, self.dbname = settings or Settings(), dbname

    def reserve(self, tenant_id: UUID, shop_id: UUID, query_key: str, hold_seconds: float) -> Reservation | float:
        """Take the cost of one request, or return the seconds until it could fit. Never waits for points.

        `hold_seconds` must cover the request until the platform has surely finished with it.
        """
        try:
            with self._connect() as conn, db.tenant_transaction(conn, tenant_id):
                self._start(conn, tenant_id, shop_id)
                self._lock(conn, tenant_id, shop_id)
                spent = self._bring_up_to_date(conn, tenant_id, shop_id)
                row = conn.execute(
                    """
                    select requested::float8 from query_cost
                    where tenant_id = %s and shop_id = %s and query_key = %s
                    """,
                    (tenant_id, shop_id, query_key),
                ).fetchone()
                cost = row[0] if row else float(QUERY_LIMIT)
                wait = self._wait(conn, tenant_id, shop_id, cost)
                if wait > 0:
                    return wait
                (number,) = conn.execute(
                    """
                    insert into rate_reservation (tenant_id, shop_id, cost, spent_before, expires_at)
                    values (%s, %s, %s, %s, clock_timestamp() + make_interval(secs => %s)) returning id
                    """,
                    (tenant_id, shop_id, cost, spent, hold_seconds),
                ).fetchone()
        except psycopg.Error as error:
            logger.warning("shop %s: database error %s (%s)", shop_id, type(error).__name__, error.sqlstate)
            raise TemporaryError("the budget could not be read") from None
        return Reservation(number, tenant_id, shop_id, query_key, cost)

    def settle(self, reservation: Reservation, report: Report) -> float:
        """Correct the count with the answer. Returns the seconds until the same query could fit again.

        A failing database does not make the answer worthless. The reservation then ends by itself.
        """
        try:
            with self._connect() as conn, db.tenant_transaction(conn, reservation.tenant_id):
                return self._settle(conn, reservation, report)
        except psycopg.Error as error:
            logger.warning(
                "shop %s: a cost was not corrected, database error %s (%s)",
                reservation.shop_id,
                type(error).__name__,
                error.sqlstate,
            )
            return reservation.cost / self.settings.restore_per_second

    def _settle(self, conn: psycopg.Connection, reservation: Reservation, report: Report) -> float:
        shop = (reservation.tenant_id, reservation.shop_id)
        self._lock(conn, *shop)
        ours = conn.execute(
            "delete from rate_reservation where tenant_id = %s and id = %s returning spent_before",
            (reservation.tenant_id, reservation.id),
        ).fetchone()
        spent = self._bring_up_to_date(conn, *shop)
        # Without our row we were too late: the whole cost was counted as used, and nobody can say any more
        # what the others used since the answer.
        if ours:
            used = reservation.cost if report.used is None else report.used
            if report.bucket:
                available = report.bucket.available - float(spent - ours[0])
                conn.execute(
                    """
                    update rate_budget set available = %s, maximum = %s, restore_per_second = %s, spent = spent + %s
                    where tenant_id = %s and shop_id = %s
                    """,
                    (available, report.bucket.maximum, report.bucket.restore_per_second, used, *shop),
                )
            else:
                # Throttled without numbers: less was there than we thought. Empty is the only safe answer.
                conn.execute(
                    """
                    update rate_budget
                    set available = case when %s then least(available, 0) else available - %s end, spent = spent + %s
                    where tenant_id = %s and shop_id = %s
                    """,
                    (report.throttled, used, used, *shop),
                )
        cost = reservation.cost
        if report.requested is not None:
            cost = report.requested
            conn.execute(
                """
                insert into query_cost as stored (tenant_id, shop_id, query_key, requested) values (%s, %s, %s, %s)
                on conflict (tenant_id, shop_id, query_key) do update set requested = excluded.requested
                where stored.requested <> excluded.requested
                """,
                (*shop, reservation.query_key, cost),
            )
        return self._wait(conn, *shop, cost)

    def _start(self, conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID) -> None:
        start = self.settings
        conn.execute(
            """
            insert into rate_budget (tenant_id, shop_id, available, maximum, restore_per_second)
            values (%s, %s, %s, %s, %s) on conflict (tenant_id, shop_id) do nothing
            """,
            (
                tenant_id,
                shop_id,
                min(start.maximum, QUERY_LIMIT + start.spare),
                start.maximum,
                start.restore_per_second,
            ),
        )

    @staticmethod
    def _lock(conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID) -> None:
        # The row of this shop only, so no other shop waits. It comes before the reservations, so that all
        # callers lock in the same order and cannot block each other for ever.
        conn.execute(
            "select 1 from rate_budget where tenant_id = %s and shop_id = %s for no key update", (tenant_id, shop_id)
        )

    @staticmethod
    def _bring_up_to_date(conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID):
        """Add what was restored, count the reservations that ended as used, and return all points ever used."""
        return conn.execute(
            """
            with ended as (
                delete from rate_reservation
                where tenant_id = %(tenant)s and shop_id = %(shop)s and expires_at <= clock_timestamp()
                returning cost
            ), lost as (select coalesce(sum(cost), 0) as cost from ended)
            update rate_budget b
            set available = least(
                    maximum,
                    available
                        + restore_per_second * greatest(0, extract(epoch from clock_timestamp() - measured_at))
                ) - lost.cost,
                spent = spent + lost.cost, measured_at = clock_timestamp()
            from lost where b.tenant_id = %(tenant)s and b.shop_id = %(shop)s
            returning spent
            """,
            {"tenant": tenant_id, "shop": shop_id},
        ).fetchone()[0]

    def _wait(self, conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, cost: float) -> float:
        """Seconds until a query of this cost fits; zero if it fits now."""
        free, maximum, restore = conn.execute(
            """
            select (b.available - coalesce(
                       (select sum(r.cost) from rate_reservation r
                        where r.tenant_id = b.tenant_id and r.shop_id = b.shop_id), 0))::float8,
                   b.maximum::float8, b.restore_per_second::float8
            from rate_budget b where b.tenant_id = %s and b.shop_id = %s
            """,
            (tenant_id, shop_id),
        ).fetchone()
        spare = min(self.settings.spare, maximum / 10)
        # Shopify can lower a limit for a while. A query that no longer fits is sent with a full bucket: its
        # answer is the only way to learn that the limit went up again.
        wait = (min(cost, maximum - spare) + spare - free) / restore
        return wait if wait > 0.001 else 0.0

    def _connect(self) -> psycopg.Connection:
        seconds = self.settings.deadline
        return db.connect(
            db.APP_ROLE,
            self.dbname,
            connect_timeout=max(1, int(seconds)),
            statement_timeout_ms=int(seconds * 1000),
            idle_in_transaction_timeout_ms=int(seconds * 1000),
            deadline_seconds=seconds,
        )
