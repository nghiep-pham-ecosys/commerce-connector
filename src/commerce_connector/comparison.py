"""Compare what a platform shows with the common model (ADR 0002, section 4). Nothing here writes.

A platform shows either a row of a list (`lists.py`), which has no children, or the whole state of one resource. Both
become a `Row`. Call `load` inside `db.tenant_transaction`.
"""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import psycopg

from commerce_connector.reader import Order, Product, Resource, State, Stock

# The classes of a difference.
MISSING_HERE = "missing_here"
STALE_HERE = "stale_here"
DIFFERENT = "different_at_same_time"
GONE_AT_SOURCE = "gone_at_source"
NEWER_HERE = "newer_here"
WENT_BACK = "time_went_back"

# The columns that are compared. Lines are not among them: they change together with the time of their order.
ORDER = (
    "order_number",
    "status",
    "source_status",
    "total",
    "currency",
    "total_original",
    "total_current",
    "total_refunded",
)
PRODUCT = ("title", "status", "source_status")
VARIANT = ("source_item_id", "sku", "price", "currency")


# No repr in this module: the default one would carry titles and prices into an error or a log line.
@dataclass(frozen=True, repr=False)
class Child:
    source_updated_at: datetime
    values: tuple


@dataclass(frozen=True, repr=False)
class Row:
    """What the platform shows about one resource."""

    resource: Resource
    source_id: str
    source_updated_at: datetime | None = None  # None: only the children have times, or `problem` is set
    values: tuple = ()
    children: dict[str, Child] | None = None  # None: not shown, so not compared
    whole: bool = True  # False: there may be more children than these
    look_inside: bool = False  # the list does not show all: the full comparison reads this one by id in any case
    problem: str | None = None  # it cannot be read; the text names a field and no value

    @classmethod
    def of(cls, state: State, *, children: bool = True) -> "Row":
        shown, whole = None, state.complete
        if isinstance(state, Order):
            resource, columns = Resource.ORDER, ORDER
        elif isinstance(state, Product):
            resource, columns = Resource.PRODUCT, PRODUCT
            if children:
                shown = {
                    variant.source_id: Child(
                        variant.source_updated_at, tuple(getattr(variant, name) for name in VARIANT)
                    )
                    for variant in state.variants
                }
        else:
            shown = {
                level.source_location_id: Child(level.source_updated_at, (level.available,)) for level in state.levels
            }
            return cls(Resource.STOCK, state.source_id, children=shown, whole=whole)
        values = tuple(getattr(state, name) for name in columns)
        return cls(resource, state.source_id, state.source_updated_at, values, shown, whole)


@dataclass(frozen=True, repr=False)
class StoredChild:
    source_updated_at: datetime
    read_number: int
    live: bool
    values: tuple


@dataclass(repr=False)
class Stored:
    """The same from the copy. An item of stock has no row of its own, so it is live if one of its levels is."""

    source_updated_at: datetime | None = None
    read_number: int = 0  # the newest one, also of the children
    live: bool = True
    values: tuple = ()
    children: dict[str, StoredChild] = field(default_factory=dict)

    def add(self, source_id: str, child: StoredChild) -> None:
        self.children[source_id] = child
        self.read_number = max(self.read_number, child.read_number)


def load(
    conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, resource: Resource, source_ids: list[str]
) -> dict[str, Stored]:
    """What the copy holds about these ids. An id without a row is missing in the result."""
    key, found = (tenant_id, shop_id, source_ids), {}
    if resource is Resource.STOCK:
        rows = conn.execute(
            """
            select source_item_id, source_location_id, source_updated_at, read_number, gone_at is null, available
            from inventory_level where tenant_id = %s and shop_id = %s and source_item_id = any (%s::text[])
            """,
            key,
        )
        for item, location, *rest, available in rows:
            stored = found.setdefault(item, Stored(live=False))
            stored.add(location, StoredChild(*rest, (available,)))
            stored.live |= stored.children[location].live
        return found
    table, columns = ("shop_order", ORDER) if resource is Resource.ORDER else ("product", PRODUCT)
    rows = conn.execute(
        f"""
        select source_id, source_updated_at, read_number, gone_at is null, {", ".join(columns)}
        from {table} where tenant_id = %s and shop_id = %s and source_id = any (%s::text[])
        """,
        key,
    )
    for source_id, changed, number, live, *values in rows:
        found[source_id] = Stored(changed, number, live, tuple(values))
    if resource is Resource.PRODUCT:
        rows = conn.execute(
            f"""
            select p.source_id, v.source_id, v.source_updated_at, v.read_number, v.gone_at is null,
                   {", ".join(f"v.{name}" for name in VARIANT)}
            from product p
            join variant v on v.tenant_id = p.tenant_id and v.shop_id = p.shop_id and v.product_id = p.id
            where p.tenant_id = %s and p.shop_id = %s and p.source_id = any (%s::text[])
            """,
            key,
        )
        for product, variant, changed, number, live, *values in rows:
            found[product].add(variant, StoredChild(changed, number, live, tuple(values)))
    return found


def classify(row: Row, stored: Stored | None, read_number: int) -> str | None:
    """The class of the difference, or None if there is none. `read_number` is the one of the read that gave `row`."""
    found = _differences(row, stored)
    if not found:
        return None
    if stored is not None and stored.read_number > read_number:
        return NEWER_HERE  # the copy got a later read than this one, so this one is old news
    # A restored shop can differ in every way at once. Its times are the reason, so they come first.
    return next(kind for kind in (WENT_BACK, MISSING_HERE, STALE_HERE, GONE_AT_SOURCE, DIFFERENT) if kind in found)


def _differences(row: Row, stored: Stored | None) -> set[str]:
    if stored is None:
        # An item without any level looks the same on both sides: there is no row.
        return {MISSING_HERE} if row.resource is not Resource.STOCK or row.children else set()
    found = set()
    if row.resource is not Resource.STOCK:
        found |= _pair(row.source_updated_at, row.values, stored)
    for source_id, child in (row.children or {}).items():
        known = stored.children.get(source_id)
        found |= {MISSING_HERE} if known is None else _pair(child.source_updated_at, child.values, known)
    if row.children is not None:
        if losing(row, stored):
            found.add(GONE_AT_SOURCE)
    return found


def _pair(theirs: datetime, values: tuple, ours: "Stored | StoredChild") -> set[str]:
    if theirs < ours.source_updated_at:
        # Also if our row is gone. It keeps its last time, and an older one would not bring it back.
        return {WENT_BACK}
    if not ours.live:
        return {MISSING_HERE}
    if theirs > ours.source_updated_at:
        return {STALE_HERE}
    return set() if values == ours.values else {DIFFERENT}


def losing(row: Row, stored: Stored | None) -> int:
    """How many live parts (variants, levels) would a write of this state mark as gone?"""
    if stored is None or row.children is None or not row.whole:
        return 0
    return sum(child.live for source_id, child in stored.children.items() if source_id not in row.children)


def is_gone(state: State | None) -> bool:
    """Does this read by id say that the resource is not there any more? A stock item without a level has none."""
    if isinstance(state, Stock):
        return state.complete and not state.levels
    # Only WooCommerce has a trash. Shopify's values are in capital letters.
    return state is None or state.source_status == "trash"
