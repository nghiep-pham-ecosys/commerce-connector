"""Write the state of a platform into the common model: newer state only (ADR 0002, section 3).

Call `store` inside `db.tenant_transaction`. Two rules decide, for every table:

  * A state wins if (source_updated_at, read_number) is higher than the stored pair. A variant follows its
    product; if another product holds it, the later read wins.
  * A row that is gone only comes back through a read that started later. An empty read has no source
    time, so the source time of a slow older read must not bring the row back.

Only the comparison may go against the first rule, for one read at a time (`Read.time_went_back`).
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from commerce_connector.reader import Order, Product, Resource, State, Stock

APPLIED = "applied"
APPLIED_PARTLY = "applied_partly"  # the list of children was not complete, so nothing was removed
OLDER = "older"
GONE = "gone"
NOT_VISIBLE = "not_visible"

# The first number of the two-number advisory locks for stock. Locks with one big number, as in
# migrate.py, live in another space of Postgres.
STOCK_LOCK = 7_301_003
# An order can leave the visible window during a read, so its last day does not count (ADR 0002, section 4).
WINDOW_MARGIN_DAYS = 1

IS_NEWER = """
    (excluded.source_updated_at, excluded.read_number) > (stored.source_updated_at, stored.read_number)
    and (stored.gone_at is null or excluded.read_number > stored.read_number)
"""
IS_LATER_READ = "excluded.read_number > stored.read_number"


class OverlapError(Exception):
    """Another read of this resource overlaps with ours, and no stored row can say which one is newer.
    Nothing may be written. A new read settles it."""


@dataclass(frozen=True)
class Read:
    """What was asked, and when."""

    tenant_id: UUID
    shop_id: UUID
    platform: str
    resource: Resource | None  # None: the topic of the event is unknown, so nothing is read
    source_id: str
    source_location_id: str | None  # stock only: the location that the event named
    after_delete: bool  # the event said that the resource was deleted, or the full comparison found it missing
    read_number: int  # from read_number_seq, taken and committed before the read started; decides the order
    fetched_at: datetime  # the clock at that moment, for people and for the visible window; it can step back
    variation_id: str | None = None  # the event named this variation; source_id is then its parent product
    variation_gone: bool = False  # a delete event and an empty read prove that the variation does not exist
    # Two reads after the stored one showed an older source time, for example because the shop was restored. Then only
    # the number of the read decides (ADR 0002, section 4).
    time_went_back: bool = False

    @property
    def wins(self) -> str:
        """The condition of the upserts: is our state the newer one?"""
        return IS_LATER_READ if self.time_went_back else IS_NEWER


def store(
    conn: psycopg.Connection, read: Read, state: State | None, *, others_reading: bool, order_window_days: int | None
) -> str:
    """Write one state with its children and return what happened.

    `others_reading` says if a read of the same resource with a lower number is still open. It must be asked
    in the same transaction BEFORE this call: a read that has finished by then has left a row that we find.
    """
    outcome = _store_state(conn, read, state, others_reading, order_window_days)
    if read.variation_gone and _mark_one_variant_gone(conn, read, read.variation_id, others_reading):
        # The list of the parent did not do it: it is not complete, or the copy has a newer one. A variation that
        # the list brought back has our own number now, so it stays.
        return GONE if outcome == OLDER else outcome
    return outcome


def _store_state(
    conn: psycopg.Connection, read: Read, state: State | None, others_reading: bool, order_window_days: int | None
) -> str:
    if state is None:
        return _store_empty(conn, read, others_reading, order_window_days)
    expected = {Resource.ORDER: Order, Resource.PRODUCT: Product, Resource.STOCK: Stock}[read.resource]
    if not isinstance(state, expected) or state.source_id != read.source_id:
        raise ValueError("the reader returned another resource than it was asked for")
    if isinstance(state, Stock):
        return _store_stock(conn, read, state, others_reading)
    # Only WooCommerce has a trash, and a read by id still finds an order in it.
    gone_at = read.fetched_at if read.platform == "woocommerce" and state.source_status == "trash" else None
    write = _store_order if isinstance(state, Order) else _store_product
    if not write(conn, read, state, gone_at):
        return OLDER
    if gone_at:
        return GONE
    return APPLIED if state.complete else APPLIED_PARTLY


def knows_change(conn: psycopg.Connection, read: Read, moment: datetime) -> bool:
    """Does the copy already hold a live state of the source time `moment` or later?

    Not for a delete event: a live row does not know about the delete, whatever its time.
    """
    if read.after_delete:
        return False
    table, where, key = _row_of(read)
    return (
        conn.execute(
            f"""
            select 1 from {table}
            where tenant_id = %s and shop_id = %s and {where} and gone_at is null and source_updated_at >= %s
            """,
            (*key, moment),
        ).fetchone()
        is not None
    )


def _row_of(read: Read) -> tuple[str, str, tuple]:
    """The row that an event names: the table, the condition and its values."""
    if read.variation_id is not None:
        return "variant", "source_id = %s", (read.tenant_id, read.shop_id, read.variation_id)
    key = (read.tenant_id, read.shop_id, read.source_id)
    if read.resource is Resource.STOCK:
        return "inventory_level", "source_item_id = %s and source_location_id = %s", (*key, read.source_location_id)
    return ("shop_order" if read.resource is Resource.ORDER else "product"), "source_id = %s", key


def _store_order(conn: psycopg.Connection, read: Read, order: Order, gone_at: datetime | None) -> bool:
    # One statement checks and writes. If two workers insert the same new order, the second one waits here
    # for the first and then compares with its row. The row stays locked while the lines are written.
    row = conn.execute(
        f"""
        insert into shop_order as stored
            (tenant_id, shop_id, source_id, order_number, status, source_status, total, currency,
             source_created_at, source_updated_at, read_number, fetched_at, gone_at, total_original,
             total_current, total_refunded)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (tenant_id, shop_id, source_id) do update
        set order_number = excluded.order_number, status = excluded.status,
            source_status = excluded.source_status, total = excluded.total, currency = excluded.currency,
            source_created_at = excluded.source_created_at, source_updated_at = excluded.source_updated_at,
            read_number = excluded.read_number, fetched_at = excluded.fetched_at, gone_at = excluded.gone_at,
            total_original = excluded.total_original, total_current = excluded.total_current,
            total_refunded = excluded.total_refunded
        where {read.wins}
        returning id
        """,
        (
            read.tenant_id,
            read.shop_id,
            order.source_id,
            order.order_number,
            order.status,
            order.source_status,
            order.total,
            order.currency,
            order.source_created_at,
            order.source_updated_at,
            read.read_number,
            read.fetched_at,
            gone_at,
            order.total_original,
            order.total_current,
            order.total_refunded,
        ),
    ).fetchone()
    if not row:
        return False
    if order.complete:
        conn.execute(
            "delete from order_line where tenant_id = %s and order_id = %s and source_id <> all (%s::text[])",
            (read.tenant_id, row[0], [line.source_id for line in order.lines]),
        )
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            insert into order_line
                (tenant_id, order_id, source_id, source_variant_id, sku, title, quantity, unit_price, currency,
                 source_updated_at, quantity_current)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, order_id, source_id) do update
            set source_variant_id = excluded.source_variant_id, sku = excluded.sku, title = excluded.title,
                quantity = excluded.quantity, unit_price = excluded.unit_price, currency = excluded.currency,
                source_updated_at = excluded.source_updated_at, quantity_current = excluded.quantity_current
            """,
            [
                (
                    read.tenant_id,
                    row[0],
                    line.source_id,
                    line.source_variant_id,
                    line.sku,
                    line.title,
                    line.quantity,
                    line.unit_price,
                    line.currency,
                    order.source_updated_at,
                    line.quantity_current,
                )
                for line in order.lines
            ],
        )
    return True


def _store_product(conn: psycopg.Connection, read: Read, product: Product, gone_at: datetime | None) -> bool:
    row = conn.execute(
        f"""
        insert into product as stored
            (tenant_id, shop_id, source_id, title, status, source_status, source_updated_at, read_number,
             fetched_at, gone_at)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (tenant_id, shop_id, source_id) do update
        set title = excluded.title, status = excluded.status, source_status = excluded.source_status,
            source_updated_at = excluded.source_updated_at, read_number = excluded.read_number,
            fetched_at = excluded.fetched_at, gone_at = excluded.gone_at
        where {read.wins}
        returning id
        """,
        (
            read.tenant_id,
            read.shop_id,
            product.source_id,
            product.title,
            product.status,
            product.source_status,
            product.source_updated_at,
            read.read_number,
            read.fetched_at,
            gone_at,
        ),
    ).fetchone()
    if not row:
        return False
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            insert into variant as stored
                (tenant_id, shop_id, product_id, source_id, source_item_id, sku, price, currency,
                 source_updated_at, read_number, fetched_at, gone_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, shop_id, source_id) do update
            set product_id = excluded.product_id, source_item_id = excluded.source_item_id, sku = excluded.sku,
                price = excluded.price, currency = excluded.currency,
                source_updated_at = excluded.source_updated_at, read_number = excluded.read_number,
                fetched_at = excluded.fetched_at, gone_at = excluded.gone_at
            -- Our product has won already. A variant that another product holds needs a check of its own. The
            -- source times of two products do not compare, so only the number of the read counts.
            where stored.product_id = excluded.product_id or excluded.read_number > stored.read_number
            """,
            [
                (
                    read.tenant_id,
                    read.shop_id,
                    row[0],
                    variant.source_id,
                    variant.source_item_id,
                    variant.sku,
                    variant.price,
                    variant.currency,
                    variant.source_updated_at,
                    read.read_number,
                    read.fetched_at,
                    gone_at,
                )
                # In a fixed order, so that two products that share a variant by mistake cannot deadlock.
                for variant in sorted(product.variants, key=lambda variant: variant.source_id)
            ],
        )
    listed = [variant.source_id for variant in product.variants]
    if conn.execute(
        """
        select 1 from variant
        where tenant_id = %s and shop_id = %s and source_id = any (%s::text[]) and product_id <> %s
          and gone_at is not null
        """,
        (read.tenant_id, read.shop_id, listed, row[0]),
    ).fetchone():
        # A later read of another product found the variant gone. Either it was removed there, or it has just
        # moved to us. No row can tell.
        raise OverlapError
    if gone_at or product.complete:
        # The listed ones are written above. A product that is gone leaves no variant live, listed or not.
        _mark_variants_gone(conn, read, row[0], listed)
    return True


def _mark_variants_gone(conn: psycopg.Connection, read: Read, product_id: UUID, listed: list[str]) -> None:
    conn.execute(
        """
        update variant set gone_at = %s, fetched_at = %s, read_number = %s
        where tenant_id = %s and shop_id = %s and product_id = %s and gone_at is null
          and source_id <> all (%s::text[])
        """,
        (read.fetched_at, read.fetched_at, read.read_number, read.tenant_id, read.shop_id, product_id, listed),
    )


def _mark_one_variant_gone(conn: psycopg.Connection, read: Read, source_id: str, others_reading: bool) -> bool:
    """WooCommerce only: this id does not exist any more, whichever product the variant is stored under."""
    where = "tenant_id = %s and shop_id = %s and source_id = %s and gone_at is null and read_number < %s"
    key = (read.tenant_id, read.shop_id, source_id, read.read_number)
    if not conn.execute(f"select 1 from variant where {where} for no key update", key).fetchone():
        return False
    if others_reading:
        # The row of its product may not carry our number, so a slower read could bring the variant back.
        raise OverlapError
    conn.execute(
        f"update variant set gone_at = %s, fetched_at = %s, read_number = %s where {where}",
        (read.fetched_at, read.fetched_at, read.read_number, *key),
    )
    return True


def _lock_stock(conn: psycopg.Connection, read: Read) -> None:
    # The levels of an item have no parent row, so the writers of one item take turns on this lock. Two
    # items with the same hash only wait for each other.
    conn.execute("select pg_advisory_xact_lock(%s, hashtext(%s))", (STOCK_LOCK, f"{read.shop_id}/{read.source_id}"))


def _store_stock(conn: psycopg.Connection, read: Read, stock: Stock, others_reading: bool) -> str:
    _lock_stock(conn, read)
    item = (read.tenant_id, read.shop_id, stock.source_id)
    stored = dict(
        conn.execute(
            """
            select source_location_id, read_number from inventory_level
            where tenant_id = %s and shop_id = %s and source_item_id = %s
            """,
            item,
        ).fetchall()
    )
    listed = [level.source_location_id for level in stock.levels]
    if stored and set(listed) - set(stored) and max(stored.values()) > read.read_number:
        # A newer read did not store this location. Perhaps it is gone, and no row can tell.
        raise OverlapError
    if stock.complete and not listed and not stored and others_reading:
        raise OverlapError

    changed = 0
    for level in stock.levels:
        changed += conn.execute(
            f"""
            insert into inventory_level as stored
                (tenant_id, shop_id, source_item_id, source_location_id, available, source_updated_at, read_number,
                 fetched_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, shop_id, source_item_id, source_location_id) do update
            set available = excluded.available, source_updated_at = excluded.source_updated_at,
                read_number = excluded.read_number, fetched_at = excluded.fetched_at, gone_at = null
            where {read.wins}
            """,
            (
                *item,
                level.source_location_id,
                level.available,
                level.source_updated_at,
                read.read_number,
                read.fetched_at,
            ),
        ).rowcount
    if stock.complete:
        # Also a level that is gone already: its new number keeps slow older reads away.
        changed += conn.execute(
            """
            update inventory_level set gone_at = %s, fetched_at = %s, read_number = %s
            where tenant_id = %s and shop_id = %s and source_item_id = %s
              and source_location_id <> all (%s::text[]) and read_number < %s
            """,
            (read.fetched_at, read.fetched_at, read.read_number, *item, listed, read.read_number),
        ).rowcount
    if not changed and (listed or stored):
        return OLDER
    return APPLIED if stock.complete else APPLIED_PARTLY


def _store_empty(conn: psycopg.Connection, read: Read, others_reading: bool, order_window_days: int | None) -> str:
    if not read.after_delete:
        return NOT_VISIBLE
    if read.resource is Resource.STOCK:
        _lock_stock(conn, read)
    # A delete event for stock names one location, so only that level is proven to be gone. After the event of a
    # variation it was the read of its product that was empty; `store` marks the variation itself.
    table, where, key = _row_of(replace(read, variation_id=None))
    created = "source_created_at" if read.resource is Resource.ORDER else "null"
    row = conn.execute(
        f"""
        select id, read_number, {created} from {table}
        where tenant_id = %s and shop_id = %s and {where} for no key update
        """,
        key,
    ).fetchone()
    if not row:
        # Nothing to mark. But a worker that read before us may still be about to insert the row.
        if others_reading:
            raise OverlapError
        return NOT_VISIBLE
    row_id, read_number, created_at = row
    if created_at and order_window_days is not None:
        visible = timedelta(days=order_window_days - WINDOW_MARGIN_DAYS)
        if created_at < read.fetched_at - visible:
            return NOT_VISIBLE
    if read_number >= read.read_number:
        return OLDER
    conn.execute(
        f"update {table} set gone_at = %s, fetched_at = %s, read_number = %s where tenant_id = %s and id = %s",
        (read.fetched_at, read.fetched_at, read.read_number, read.tenant_id, row_id),
    )
    if read.resource is Resource.PRODUCT:
        _mark_variants_gone(conn, read, row_id, [])
        if read.platform == "woocommerce":
            # The id may have been a variation of another product before.
            _mark_one_variant_gone(conn, read, read.source_id, others_reading)
    return GONE
