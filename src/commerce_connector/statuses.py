"""The status values of the common model, and what each value of a platform means.

A value that is not in a table becomes UNKNOWN. The platform's own value stays in `source_status`, and the worker
logs a warning. Meanings were read on 2026-12-28:
https://shopify.dev/docs/api/admin-graphql/2026-10/enums/OrderDisplayFinancialStatus
https://shopify.dev/docs/api/admin-graphql/2026-10/enums/OrderDisplayFulfillmentStatus
https://shopify.dev/docs/api/admin-graphql/2026-10/enums/ProductStatus
https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/src/Enums/OrderStatus.php
https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/src/Enums/ProductStatus.php
"""

UNKNOWN = "unknown"

# Orders
PENDING = "pending"  # the shop does not have the whole payment yet
PAID = "paid"  # paid, and something is still to be delivered
COMPLETED = "completed"  # paid, and nothing is left to deliver
CANCELLED = "cancelled"
REFUNDED = "refunded"  # all of the money went back; after a part of it the order keeps its status
FAILED = "failed"  # the payment did not work, or its authorization ended
# Orders and products
DRAFT = "draft"
TRASHED = "trashed"
# Products
ACTIVE = "active"
UNLISTED = "unlisted"  # on sale, but only with a direct link
PRIVATE = "private"  # only people who run the shop see it
ARCHIVED = "archived"

ORDER_VALUES = {PENDING, PAID, COMPLETED, CANCELLED, REFUNDED, FAILED, DRAFT, TRASHED, UNKNOWN}
PRODUCT_VALUES = {ACTIVE, UNLISTED, PRIVATE, ARCHIVED, DRAFT, TRASHED, UNKNOWN}

# Shopify has two values for one order. PAID here means "look at the delivery".
SHOPIFY_PAYMENT = {
    "PENDING": PENDING,
    "AUTHORIZED": PENDING,
    "PARTIALLY_PAID": PENDING,
    "PAID": PAID,
    "PARTIALLY_REFUNDED": PAID,
    "REFUNDED": REFUNDED,
    "VOIDED": FAILED,
    "EXPIRED": FAILED,
}
SHOPIFY_DELIVERY_DONE = {
    "FULFILLED": True,
    "FULFILLMENT_NOT_REQUIRED": True,
    "IN_PROGRESS": False,
    "ON_HOLD": False,
    "OPEN": False,
    "PARTIALLY_FULFILLED": False,
    "PENDING_FULFILLMENT": False,
    "REQUEST_DECLINED": False,
    "RESTOCKED": False,
    "SCHEDULED": False,
    "UNFULFILLED": False,
}
SHOPIFY_PRODUCT = {"ACTIVE": ACTIVE, "ARCHIVED": ARCHIVED, "DRAFT": DRAFT, "UNLISTED": UNLISTED}

WOOCOMMERCE_ORDER = {
    "pending": PENDING,
    "on-hold": PENDING,
    "processing": PAID,
    "completed": COMPLETED,
    "cancelled": CANCELLED,
    "refunded": REFUNDED,
    "failed": FAILED,
    "trash": TRASHED,
    "new": DRAFT,
    "auto-draft": DRAFT,
    "draft": DRAFT,
    "checkout-draft": DRAFT,
}
WOOCOMMERCE_PRODUCT = {
    "publish": ACTIVE,
    "private": PRIVATE,
    "auto-draft": DRAFT,
    "draft": DRAFT,
    "pending": DRAFT,  # it waits for a review
    "future": DRAFT,  # it is published later
    "trash": TRASHED,
}


def shopify_order(payment: str | None, delivery: str, cancelled: bool) -> tuple[str, str]:
    """The common status and the source status, for example "PAID/UNFULFILLED"."""
    source = f"{payment or 'null'}/{delivery}" + ("/CANCELLED" if cancelled else "")
    if cancelled:
        return CANCELLED, source  # a fact of its own, whatever the two values say
    if payment not in SHOPIFY_PAYMENT or delivery not in SHOPIFY_DELIVERY_DONE:
        return UNKNOWN, source
    status = SHOPIFY_PAYMENT[payment]
    return (COMPLETED if status == PAID and SHOPIFY_DELIVERY_DONE[delivery] else status), source
