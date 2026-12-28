"""The pace of the requests to a WooCommerce shop, shared by all processes through Postgres (ADR 0004).

WooCommerce documents no limit, and the server of a shop can be small. So there is one fixed rule: a request to a
shop starts at the earliest `gap` seconds after the start of the last one, whichever process sent that. If the shop
asks for a longer pause, all processes keep it.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

import psycopg

from commerce_connector import db
from commerce_connector.reader import TemporaryError

logger = logging.getLogger("commerce_connector.request_pace")


@dataclass(frozen=True)
class Settings:
    """Starting values, not measured results. Times are in seconds."""

    gap: float = 0.5  # so at most two requests a second for each shop
    longest_pause: float = 24 * 60 * 60  # a shop that asks for more is asked again after this
    deadline: float = 3  # for each of the two transactions, from connecting to the commit

    def __post_init__(self) -> None:
        if min(self.gap, self.deadline) <= 0 or self.longest_pause < self.gap:
            raise ValueError("gap and deadline must be above zero, longest_pause not shorter than gap")


class RequestPace:
    def __init__(self, settings: Settings | None = None, dbname: str | None = None) -> None:
        self.settings, self.dbname = settings or Settings(), dbname

    def take(self, tenant_id: UUID, shop_id: UUID) -> float:
        """Zero: send one request now. Otherwise the seconds until it is worth to ask again. Never waits itself."""
        try:
            with self._connect() as conn, db.tenant_transaction(conn, tenant_id):
                # One statement, so of two callers only one gets the turn. The time is taken again after the wait for
                # the row, or the gap would be too short. Nothing writes a time beyond the longest pause, so such a
                # time means that the clock of the database went back.
                granted = conn.execute(
                    """
                    insert into request_pace as stored (tenant_id, shop_id, next_at)
                    values (%(tenant)s, %(shop)s, clock_timestamp() + make_interval(secs => %(gap)s))
                    on conflict (tenant_id, shop_id) do update
                    set next_at = clock_timestamp() + make_interval(secs => %(gap)s)
                    where stored.next_at <= clock_timestamp()
                       or stored.next_at > clock_timestamp() + make_interval(secs => %(longest)s)
                    returning id
                    """,
                    {
                        "tenant": tenant_id,
                        "shop": shop_id,
                        "gap": self.settings.gap,
                        "longest": self.settings.longest_pause,
                    },
                ).fetchone()
                if granted:
                    return 0.0
                (wait,) = conn.execute(
                    """
                    select extract(epoch from next_at - clock_timestamp())::float8 from request_pace
                    where tenant_id = %s and shop_id = %s
                    """,
                    (tenant_id, shop_id),
                ).fetchone()
        except psycopg.Error as error:
            logger.warning("shop %s: database error %s (%s)", shop_id, type(error).__name__, error.sqlstate)
            raise TemporaryError("the pace of the shop could not be read") from None
        return max(wait, 0.001)

    def pause(self, tenant_id: UUID, shop_id: UUID, seconds: float) -> None:
        """The shop asked for a pause. It never ends earlier than one that was asked for before.

        If the database fails, only the caller knows about the pause. The next request of another process then gets
        the same answer from the shop.
        """
        try:
            with self._connect() as conn, db.tenant_transaction(conn, tenant_id):
                conn.execute(
                    """
                    insert into request_pace as stored (tenant_id, shop_id, next_at)
                    values (%s, %s, clock_timestamp() + make_interval(secs => %s))
                    on conflict (tenant_id, shop_id) do update set next_at = greatest(stored.next_at, excluded.next_at)
                    """,
                    (tenant_id, shop_id, min(seconds, self.settings.longest_pause)),
                )
        except psycopg.Error as error:
            logger.warning(
                "shop %s: a pause was not stored, database error %s (%s)", shop_id, type(error).__name__, error.sqlstate
            )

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
