"""From the JSON of the WooCommerce REST API (`wc/v3`) to the common model. Pure functions: no network, no log.

The client (issue #16) hands over a `mapping.Record`: an order with `line_items` as its children, a product (never a
variation) with its variations, or for stock the product or variation that was asked for. It must parse the JSON with
`parse_float=Decimal`, or a stock quantity has passed through a float. Only the fields named in ORDER_FIELDS,
LINE_FIELDS, PRODUCT_FIELDS and VARIATION_FIELDS are used, so nothing else can get into the model.

Fields and types were read on 2026-12-28 in the source of release 11.4.1:
https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version2/class-wc-rest-orders-v2-controller.php
https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version2/class-wc-rest-products-v2-controller.php
https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3/class-wc-rest-product-variations-controller.php
"""

from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact

from commerce_connector import mapping, statuses
from commerce_connector.mapping import NUMBER_ID, TYPED_PRICE, Fields, MappingError, Record
from commerce_connector.reader import Order, OrderLine, Product, Resource, State, Stock, StockLevel, Variant

# What the client must ask for at least. Of each refund it is `total`.
ORDER_FIELDS = (
    "id",
    "number",
    "status",
    "currency",
    "total",
    "date_created_gmt",
    "date_modified_gmt",
    "refunds",
)
LINE_FIELDS = ("id", "name", "product_id", "variation_id", "sku", "quantity", "subtotal")
_SHARED = ("id", "sku", "price", "manage_stock", "stock_quantity", "date_modified_gmt")
PRODUCT_FIELDS = (*_SHARED, "type", "status", "name")
VARIATION_FIELDS = _SHARED
# For stock also `status`: what is in the trash has no stock.

# A draft that another program stored without a date and that nobody saved since has no time of its last change. It
# counts as older than every change, so the first real time wins.
NEVER_SAVED = datetime(1970, 1, 1, tzinfo=UTC)

LOCATION = "default"  # WooCommerce has one quantity for each item and no locations
# A unit price is a quotient, and 10 / 3 has no end. Its digits do not depend on the settings of the caller.
DIVISION = Context(prec=28, rounding=ROUND_HALF_EVEN)
EXACT = Context(prec=200, traps=[Inexact])  # for sums, which never need rounding


def to_model(resource: Resource, record: Record) -> State:
    return {Resource.ORDER: order, Resource.PRODUCT: product, Resource.STOCK: stock}[resource](record)


def order(record: Record) -> Order:
    fields = Fields(record.fields, "order")
    currency = fields.currency("currency")
    source_status = fields.text("status")

    def line(item: Fields) -> OrderLine:
        quantity, subtotal = item.quantity("quantity"), item.amount("subtotal")
        return OrderLine(
            source_id=_id(item, "id"),
            # 0 means "none". For a deleted product both are 0. For a deleted variation the id of its parent stays,
            # which is the id of no variant.
            source_variant_id=_id_or_none(item, "variation_id") or _id_or_none(item, "product_id"),
            sku=item.label("sku"),
            title=item.text("name"),
            quantity=quantity,
            # Not the field `price`: that one is a float, and it is the price after discounts.
            # The order form can leave a line with an amount and no units. It has no unit price:
            # https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/admin/wc-admin-functions.php
            unit_price=DIVISION.divide(subtotal, quantity) if quantity else None,
            currency=currency,
        )

    refunded = Decimal(0)
    for refund in fields.objects("refunds"):
        refunded = EXACT.subtract(refunded, refund.amount("total"))  # each one is negative

    return Order(
        source_id=_id(fields, "id"),
        order_number=fields.text("number"),
        status=statuses.WOOCOMMERCE_ORDER.get(source_status, statuses.UNKNOWN),
        source_status=source_status,
        total=fields.amount("total"),
        currency=currency,
        source_created_at=fields.time("date_created_gmt", gmt=True),
        source_updated_at=fields.time("date_modified_gmt", gmt=True),
        lines=tuple(line(item) for item in mapping.objects(record.children, "order.line_items")),
        complete=record.complete,
        total_refunded=refunded,
    )


def product(record: Record) -> Product:
    fields = Fields(record.fields, "product")
    kind, source_status = fields.text("type"), fields.text("status")
    if kind == "variation":
        raise MappingError("product.type is variation: the parent product must be read")
    currency = mapping.currency(record.currency, "currency of the shop")
    changed = _changed(fields, NEVER_SAVED)
    source_id = _id(fields, "id")

    def variant(item: Fields) -> Variant:
        # An empty price means that the shop has set none.
        no_price = item.is_null("price") or item.value("price") == ""
        return Variant(
            source_id=_id(item, "id"),
            source_item_id=source_id if item.value("manage_stock") == "parent" else _id(item, "id"),
            sku=item.label("sku"),
            price=None if no_price else item.amount("price", TYPED_PRICE),
            currency=currency,
            source_updated_at=_changed(item, changed),
        )

    if record.children or kind.startswith("variable"):  # plugins add kinds such as "variable-subscription"
        sold = mapping.objects(record.children, "product.variations")
    else:
        # A grouped product is only a page that shows other products. Nobody can order it.
        sold = [] if kind == "grouped" else [fields]
    return Product(
        source_id=source_id,
        title=fields.text("name"),
        status=statuses.WOOCOMMERCE_PRODUCT.get(source_status, statuses.UNKNOWN),
        source_status=source_status,
        source_updated_at=changed,
        variants=tuple(variant(item) for item in sold),
        complete=record.complete,
    )


def stock(record: Record) -> Stock:
    """The stock of one product or variation. It has no level of its own if its parent holds the stock, or if it is
    in the trash."""
    return _stock(Fields(record.fields, "stock"), NEVER_SAVED)


def stocks(record: Record) -> tuple[Stock, ...]:
    """The stock of a product that was read by id, and of each of its variations."""
    fields = Fields(record.fields, "stock")
    changed = _changed(fields, NEVER_SAVED)
    variations = mapping.objects(record.children, "stock.variations")
    return (_stock(fields, NEVER_SAVED), *(_stock(item, changed) for item in variations))


def _stock(fields: Fields, never_saved: datetime) -> Stock:
    levels = ()
    if fields.value("manage_stock") != "parent" and fields.text("status") != "trash":
        available = fields.quantity("stock_quantity") if fields.flag("manage_stock") else None
        levels = (StockLevel(LOCATION, available, _changed(fields, never_saved)),)
    return Stock(_id(fields, "id"), levels, complete=True)


def _changed(fields: Fields, never_saved: datetime) -> datetime:
    """WordPress sends null for an object without a time."""
    return never_saved if fields.is_null("date_modified_gmt") else fields.time("date_modified_gmt", gmt=True)


def _id(fields: Fields, name: str) -> str:
    found = _id_or_none(fields, name)
    if found is None:
        raise fields.wrong(name, "is not an id")
    return found


def _id_or_none(fields: Fields, name: str) -> str | None:
    """None for 0, which WooCommerce sends for "no such object"."""
    value = fields.value(name)
    text = str(value) if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**20 else value
    if not isinstance(text, str) or not NUMBER_ID.fullmatch(text):
        raise fields.wrong(name, "is not an id")
    return text.lstrip("0") or None
