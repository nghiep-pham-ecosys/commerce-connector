"""Write the state of a platform into the common model: newer state only (ADR 0002, section 3).

Call `store` inside `db.tenant_transaction`. Two rules decide, for every table:

  * A state wins if (source_updated_at, fetched_at) is higher than the stored pair.
  * A row that is gone only comes back through a read that started later. An empty read has no source
    time, so the source time of a slow older read must not bring the row back.
"""

from dataclasses import dataclass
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
    (excluded.source_updated_at, excluded.fetched_at) > (stored.source_updated_at, stored.fetched_at)
    and (stored.gone_at is null or excluded.fetched_at > stored.fetched_at)
"""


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
    after_delete: bool  # the event said that the resource was deleted
    fetched_at: datetime  # the clock of the database, before the read started


def store(
    conn: psycopg.Connection, read: Read, state: State | None, *, others_reading: bool, order_window_days: int | None
) -> str:
    """Write one state with its children and return what happened.

    `others_reading` says if another event of the same resource is claimed. It must be asked in the same
    transaction BEFORE this call: a worker that claims later also reads later than we did, and one that
    has finished by then has left a row that we find.
    """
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


def _store_order(conn: psycopg.Connection, read: Read, order: Order, gone_at: datetime | None) -> bool:
    # One statement checks and writes. If two workers insert the same new order, the second one waits here
    # for the first and then compares with its row. The row stays locked while the lines are written.
    row = conn.execute(
        f"""
        insert into shop_order as stored
            (tenant_id, shop_id, source_id, order_number, status, source_status, total, currency,
             source_created_at, source_updated_at, fetched_at, gone_at)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (tenant_id, shop_id, source_id) do update
        set order_number = excluded.order_number, status = excluded.status,
            source_status = excluded.source_status, total = excluded.total, currency = excluded.currency,
            source_created_at = excluded.source_created_at, source_updated_at = excluded.source_updated_at,
            fetched_at = excluded.fetched_at, gone_at = excluded.gone_at
        where {IS_NEWER}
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
            read.fetched_at,
            gone_at,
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
                 source_updated_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, order_id, source_id) do update
            set source_variant_id = excluded.source_variant_id, sku = excluded.sku, title = excluded.title,
                quantity = excluded.quantity, unit_price = excluded.unit_price, currency = excluded.currency,
                source_updated_at = excluded.source_updated_at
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
                )
                for line in order.lines
            ],
        )
    return True


def _store_product(conn: psycopg.Connection, read: Read, product: Product, gone_at: datetime | None) -> bool:
    row = conn.execute(
        f"""
        insert into product as stored
            (tenant_id, shop_id, source_id, title, status, source_status, source_updated_at, fetched_at, gone_at)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (tenant_id, shop_id, source_id) do update
        set title = excluded.title, status = excluded.status, source_status = excluded.source_status,
            source_updated_at = excluded.source_updated_at, fetched_at = excluded.fetched_at,
            gone_at = excluded.gone_at
        where {IS_NEWER}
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
            read.fetched_at,
            gone_at,
        ),
    ).fetchone()
    if not row:
        return False
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            insert into variant
                (tenant_id, shop_id, product_id, source_id, source_item_id, sku, price, currency,
                 source_updated_at, fetched_at, gone_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, shop_id, source_id) do update
            set product_id = excluded.product_id, source_item_id = excluded.source_item_id, sku = excluded.sku,
                price = excluded.price, currency = excluded.currency,
                source_updated_at = excluded.source_updated_at, fetched_at = excluded.fetched_at,
                gone_at = excluded.gone_at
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
                    read.fetched_at,
                    gone_at,
                )
                # In a fixed order, so that two products that share a variant by mistake cannot deadlock.
                for variant in sorted(product.variants, key=lambda variant: variant.source_id)
            ],
        )
    if gone_at or product.complete:
        # The listed ones are written above. A product that is gone leaves no variant live, listed or not.
        _mark_variants_gone(conn, read, row[0], [variant.source_id for variant in product.variants])
    return True


def _mark_variants_gone(conn: psycopg.Connection, read: Read, product_id: UUID, listed: list[str]) -> None:
    conn.execute(
        """
        update variant set gone_at = %s, fetched_at = %s
        where tenant_id = %s and shop_id = %s and product_id = %s and gone_at is null
          and source_id <> all (%s::text[])
        """,
        (read.fetched_at, read.fetched_at, read.tenant_id, read.shop_id, product_id, listed),
    )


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
            select source_location_id, fetched_at from inventory_level
            where tenant_id = %s and shop_id = %s and source_item_id = %s
            """,
            item,
        ).fetchall()
    )
    listed = [level.source_location_id for level in stock.levels]
    if stored and set(listed) - set(stored) and max(stored.values()) > read.fetched_at:
        # A newer read did not store this location. Perhaps it is gone, and no row can tell.
        raise OverlapError
    if stock.complete and not listed and not stored and others_reading:
        raise OverlapError

    changed = 0
    for level in stock.levels:
        changed += conn.execute(
            f"""
            insert into inventory_level as stored
                (tenant_id, shop_id, source_item_id, source_location_id, available, source_updated_at, fetched_at)
            values (%s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, shop_id, source_item_id, source_location_id) do update
            set available = excluded.available, source_updated_at = excluded.source_updated_at,
                fetched_at = excluded.fetched_at, gone_at = null
            where {IS_NEWER}
            """,
            (*item, level.source_location_id, level.available, level.source_updated_at, read.fetched_at),
        ).rowcount
    if stock.complete:
        # Also a level that is gone already: its new fetched_at keeps slow older reads away.
        changed += conn.execute(
            """
            update inventory_level set gone_at = %s, fetched_at = %s
            where tenant_id = %s and shop_id = %s and source_item_id = %s
              and source_location_id <> all (%s::text[]) and fetched_at < %s
            """,
            (read.fetched_at, read.fetched_at, *item, listed, read.fetched_at),
        ).rowcount
    if not changed and (listed or stored):
        return OLDER
    return APPLIED if stock.complete else APPLIED_PARTLY


def _store_empty(conn: psycopg.Connection, read: Read, others_reading: bool, order_window_days: int | None) -> str:
    if not read.after_delete:
        return NOT_VISIBLE
    key = [read.tenant_id, read.shop_id, read.source_id]
    if read.resource is Resource.STOCK:
        # A delete event for stock names one location, so only that level is proven to be gone.
        _lock_stock(conn, read)
        table, where = "inventory_level", "source_item_id = %s and source_location_id = %s"
        key.append(read.source_location_id)
    else:
        table, where = ("shop_order" if read.resource is Resource.ORDER else "product"), "source_id = %s"
    created = "source_created_at" if read.resource is Resource.ORDER else "null"
    row = conn.execute(
        f"""
        select id, fetched_at, {created} from {table}
        where tenant_id = %s and shop_id = %s and {where} for no key update
        """,
        key,
    ).fetchone()
    if not row:
        # Nothing to mark. But a worker that read before us may still be about to insert the row.
        if others_reading:
            raise OverlapError
        return NOT_VISIBLE
    row_id, fetched_at, created_at = row
    if created_at and order_window_days is not None:
        visible = timedelta(days=order_window_days - WINDOW_MARGIN_DAYS)
        if created_at < read.fetched_at - visible:
            return NOT_VISIBLE
    if fetched_at >= read.fetched_at:
        return OLDER
    conn.execute(
        f"update {table} set gone_at = %s, fetched_at = %s where tenant_id = %s and id = %s",
        (read.fetched_at, read.fetched_at, read.tenant_id, row_id),
    )
    if read.resource is Resource.PRODUCT:
        _mark_variants_gone(conn, read, row_id, [])
    return GONE
