"""From the data of Shopify to the common model. Pure functions: no network, no database, no log.

Only the fields named here are used, so nothing else can get into the model. Which amounts and quantities are used, and
why: docs/data-model.md, "Which total". Fields and types, read on 2026-12-28:
https://shopify.dev/docs/api/admin-graphql/2026-10/objects/Order (LineItem, Product, ProductVariant, InventoryItem and
InventoryLevel in the same place)
"""

import re
from datetime import datetime
from decimal import Decimal

from commerce_connector import mapping, statuses
from commerce_connector.mapping import Fields, Record
from commerce_connector.reader import Order, OrderLine, Product, Resource, State, Stock, StockLevel, Variant

# https://shopify.dev/docs/api/usage/gids
GLOBAL_ID = re.compile(r"gid://shopify/([A-Za-z]{1,64})/([0-9]{1,20})", re.ASCII)


def to_model(resource: Resource, record: Record) -> State:
    return {Resource.ORDER: order, Resource.PRODUCT: product, Resource.STOCK: stock}[resource](record)


KINDS = {Resource.ORDER: "Order", Resource.PRODUCT: "Product", Resource.STOCK: "InventoryItem"}


def id_of(resource: Resource, record: Record) -> str:
    """Only the id, for an object whose other fields cannot be used."""
    return _id(Fields(record.fields, resource), KINDS[resource])


def time_of(fields: dict, name: str) -> datetime:
    """One time of an object in a list. The comparison needs it to cut a list that is too long."""
    return Fields(fields, "listed").time(name)


def order(record: Record) -> Order:
    fields = Fields(record.fields, "order")
    total, currency = _money(fields, "totalPriceSet")

    def same_currency(holder: Fields, name: str) -> Decimal:
        amount, other = _money(holder, name)
        if other != currency:
            raise holder.wrong(name, "has another currency than the total of the order")
        return amount

    def line(item: Fields) -> OrderLine:
        # The variant is null if it was deleted, and for a line that never had one.
        variant = None if item.is_null("variant") else _id(item.object("variant"), "ProductVariant")
        return OrderLine(
            source_id=_id(item, "LineItem"),
            source_variant_id=variant,
            sku=item.label("sku"),
            title=item.text("title"),
            quantity=item.quantity("quantity"),
            unit_price=same_currency(item, "originalUnitPriceSet"),
            currency=currency,
            quantity_current=item.quantity("currentQuantity"),
        )

    status, source_status = statuses.shopify_order(
        fields.label("displayFinancialStatus"),
        fields.text("displayFulfillmentStatus"),
        cancelled=not fields.is_null("cancelledAt"),
    )
    return Order(
        source_id=_id(fields, "Order"),
        order_number=fields.text("name"),
        status=status,
        source_status=source_status,
        total=total,
        currency=currency,
        source_created_at=fields.time("createdAt"),
        source_updated_at=fields.time("updatedAt"),
        lines=tuple(line(item) for item in mapping.objects(record.children, "order.lineItems")),
        complete=record.complete,
        total_original=same_currency(fields, "originalTotalPriceSet"),
        total_current=same_currency(fields, "currentTotalPriceSet"),
        total_refunded=same_currency(fields, "totalRefundedSet"),
    )


def product(record: Record) -> Product:
    fields = Fields(record.fields, "product")
    # The price of a variant has no currency of its own: it is in the currency of the shop.
    currency = mapping.currency(record.currency, "shop.currencyCode")
    source_status = fields.text("status")
    return Product(
        source_id=_id(fields, "Product"),
        title=fields.text("title"),
        status=statuses.SHOPIFY_PRODUCT.get(source_status, statuses.UNKNOWN),
        source_status=source_status,
        source_updated_at=fields.time("updatedAt"),
        variants=tuple(
            Variant(
                source_id=_id(variant, "ProductVariant"),
                source_item_id=_id(variant.object("inventoryItem"), "InventoryItem"),
                sku=variant.label("sku"),
                price=variant.amount("price"),
                currency=currency,
                source_updated_at=variant.time("updatedAt"),
            )
            for variant in mapping.objects(record.children, "product.variants")
        ),
        complete=record.complete,
    )


def stock(record: Record) -> Stock:
    fields = Fields(record.fields, "inventoryItem")
    tracked = fields.flag("tracked")

    def available(level: Fields) -> Decimal | None:
        found = [entry for entry in level.objects("quantities") if entry.text("name") == "available"]
        if len(found) != 1:
            raise level.wrong("quantities", 'does not have one entry "available"')
        quantity = found[0].quantity("quantity")
        # Shopify may still send a number for an item that it does not track. It means nothing.
        return quantity if tracked else None

    return Stock(
        source_id=_id(fields, "InventoryItem"),
        levels=tuple(
            StockLevel(_id(level.object("location"), "Location"), available(level), level.time("updatedAt"))
            for level in mapping.objects(record.children, "inventoryItem.inventoryLevels")
        ),
        complete=record.complete,
    )


def _id(fields: Fields, kind: str) -> str:
    """The number inside a global id. Webhooks and `source_id` use the number."""
    found = GLOBAL_ID.fullmatch(fields.text("id"))
    if not found or found[1] != kind:
        raise fields.wrong("id", f"is not a global id of the type {kind}")
    return found[2]


def _money(fields: Fields, name: str) -> tuple[Decimal, str]:
    """In the currency of the shop. The currency that the customer saw is not read."""
    money = fields.object(name).object("shopMoney")
    return money.amount("amount"), money.currency("currencyCode")
