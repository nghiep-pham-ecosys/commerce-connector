"""Synthetic objects of a shop, in the shape that the fake server hands out.

They also hold fields that nobody may ask for. The fake server returns only what a query names.
"""

TITLE = "Secret blue mug"  # must never reach a log
PERSON = {"email": "person@example.com", "phone": "000", "customer": {"id": "gid://shopify/Customer/1"}, "note": "x"}


def when(minutes: float = 0) -> str:
    return f"2026-12-28T{10 + int(minutes) // 60:02}:{int(minutes) % 60:02}:00Z"


def money(amount: str) -> dict:
    return {"shopMoney": {"amount": amount, "currencyCode": "USD"}}


def order(number: int = 1001, lines: int = 2, minutes: float = 0) -> dict:
    return PERSON | {
        "id": f"gid://shopify/Order/{number}",
        "name": f"#{number}",
        "createdAt": when(),
        "updatedAt": when(minutes),
        "cancelledAt": None,
        "displayFinancialStatus": "PAID",
        "displayFulfillmentStatus": "UNFULFILLED",
        "currencyCode": "USD",
        "originalTotalPriceSet": money("24.68"),
        "totalPriceSet": money("24.68"),
        "currentTotalPriceSet": money("24.68"),
        "totalRefundedSet": money("0.0"),
        "lineItems": [
            {
                "id": f"gid://shopify/LineItem/{number}{line:05}",
                "title": TITLE,
                "sku": "SKU-7788",
                "quantity": 2,
                "currentQuantity": 2,
                "variant": {"id": "gid://shopify/ProductVariant/1"},
                "originalUnitPriceSet": money("12.34"),
                "discountedUnitPriceSet": money("12.34"),
            }
            for line in range(lines)
        ],
    }


def product(number: int = 501, variants: int = 2, minutes: float = 0) -> dict:
    return {
        "id": f"gid://shopify/Product/{number}",
        "title": TITLE,
        "status": "ACTIVE",
        "createdAt": when(),
        "updatedAt": when(minutes),
        "variants": [
            {
                "id": f"gid://shopify/ProductVariant/{number}{variant:05}",
                "sku": "SKU-7788",
                "price": "12.34",
                "updatedAt": when(minutes),
                "inventoryItem": {"id": f"gid://shopify/InventoryItem/{number}{variant:05}"},
            }
            for variant in range(variants)
        ],
    }


def item(number: int = 701, levels: int = 2) -> dict:
    return {
        "id": f"gid://shopify/InventoryItem/{number}",
        "tracked": True,
        "createdAt": when(),
        "updatedAt": when(),
        "inventoryLevels": [
            {
                "id": f"gid://shopify/InventoryLevel/{level}?inventory_item_id={number}",
                "updatedAt": when(),
                "location": {"id": f"gid://shopify/Location/{level}"},
                "quantities": [{"name": "available", "quantity": 7}],
            }
            for level in range(levels)
        ],
    }
