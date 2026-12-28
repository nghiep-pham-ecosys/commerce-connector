"""One synthetic order, written down once, in the form of each platform.

Example Co sold two mugs and a plate for 40.00 and 5.00 of shipping. Nothing is sent yet. 10.00 went back.
Both forms also hold personal fields, each with the marker. None may come out of a mapper.
"""

from decimal import Decimal

PERSONAL = "PERSONAL-FIELD"
LINES = (("Blue mug", "MUG-1", 2, "10.00", "20.00"), ("White plate", "PLATE-1", 1, "20.00", "20.00"))
TOTAL, REFUNDED = "45.00", "10.00"
PERSON = {
    "first_name": f"{PERSONAL} first",
    "last_name": f"{PERSONAL} last",
    "address_1": f"{PERSONAL} street",
    "email": f"{PERSONAL}@example.com",
    "phone": f"{PERSONAL} 000",
}


def _money(amount: str) -> dict:
    money = {"amount": amount, "currencyCode": "USD"}
    return {"shopMoney": money, "presentmentMoney": {"amount": "1.00", "currencyCode": "EUR"}}


def shopify_order(**changes) -> dict:
    """The answer of Shopify with fields that the query does not ask for."""
    return {
        "id": "gid://shopify/Order/1001",
        "name": "#1001",
        "createdAt": "2026-12-28T10:00:00Z",
        "updatedAt": "2026-12-28T13:30:00+02:00",
        "cancelledAt": None,
        "displayFinancialStatus": "PARTIALLY_REFUNDED",
        "displayFulfillmentStatus": "UNFULFILLED",
        "currencyCode": "USD",
        "originalTotalPriceSet": _money(TOTAL),
        "totalPriceSet": _money(TOTAL),
        "currentTotalPriceSet": _money("35.0"),
        "totalRefundedSet": _money("10.0"),
        "lineItems": [
            {
                "id": f"gid://shopify/LineItem/{9001 + place}",
                "title": title,
                "sku": sku,
                "quantity": quantity,
                "currentQuantity": quantity - (place == 0),
                "variant": {"id": f"gid://shopify/ProductVariant/{801 + place}"},
                "originalUnitPriceSet": _money(price),
                "discountedUnitPriceSet": _money(price),
                "customAttributes": [{"key": "engraving", "value": f"{PERSONAL} text"}],
            }
            for place, (title, sku, quantity, price, _) in enumerate(LINES)
        ],
        "email": PERSON["email"],
        "phone": PERSON["phone"],
        "note": f"{PERSONAL} note",
        "customer": {"id": f"gid://shopify/Customer/{PERSONAL}", "displayName": PERSON["last_name"]},
        "shippingAddress": PERSON,
        "clientIp": f"{PERSONAL} ip",
    } | changes


def woocommerce_order(**changes) -> dict:
    """The whole answer of `GET /wc/v3/orders/<id>`, parsed with `parse_float=Decimal`."""
    return {
        "id": 77,
        "number": "77",
        "status": "processing",
        "currency": "USD",
        "date_created": "2026-12-28T17:00:00",  # the clock of the shop, seven hours ahead
        "date_created_gmt": "2026-12-28T10:00:00",
        "date_modified": "2026-12-28T18:30:00",
        "date_modified_gmt": "2026-12-28T11:30:00",
        "total": TOTAL,
        "customer_id": 5,
        "customer_ip_address": f"{PERSONAL} ip",
        "customer_user_agent": f"{PERSONAL} browser",
        "customer_note": f"{PERSONAL} note",
        "billing": PERSON,
        "shipping": PERSON,
        "transaction_id": f"{PERSONAL} payment",
        "meta_data": [{"id": 1, "key": "vat", "value": f"{PERSONAL} number"}],
        "line_items": [
            {
                "id": 31 + place,
                "name": title,
                "product_id": 601 + place,
                "variation_id": 0,
                "quantity": quantity,
                "subtotal": subtotal,
                "total": subtotal,
                "sku": sku,
                "price": Decimal(price),
                "meta_data": [{"id": 2, "key": "engraving", "value": f"{PERSONAL} text"}],
            }
            for place, (title, sku, quantity, price, subtotal) in enumerate(LINES)
        ],
        "shipping_lines": [{"id": 40, "method_title": "Flat rate", "total": "5.00"}],
        "refunds": [
            {"id": 91, "reason": f"{PERSONAL} reason", "total": "-7.50"},
            {"id": 92, "reason": "", "total": "-2.50"},
        ],
    } | changes


def woocommerce_product(**changes) -> dict:
    return {
        "id": 601,
        "name": "Blue mug",
        "type": "simple",
        "status": "publish",
        "sku": "MUG-1",
        "price": "10.00",
        "manage_stock": True,
        "stock_quantity": 7,
        "date_modified_gmt": "2026-12-28T11:30:00",
        "variations": [],
        "purchase_note": f"{PERSONAL} note",
        "meta_data": [{"id": 1, "key": "supplier", "value": PERSON}],
    } | changes


def woocommerce_variation(number: int, **changes) -> dict:
    return {
        "id": number,
        "type": "variation",
        "parent_id": 601,
        "name": "Large",
        "status": "publish",
        "sku": "",
        "price": "12.5",
        "manage_stock": False,
        "stock_quantity": None,
        "date_modified_gmt": "2026-12-28T11:45:00",
        "meta_data": [{"id": 1, "key": "supplier", "value": PERSON}],
    } | changes
