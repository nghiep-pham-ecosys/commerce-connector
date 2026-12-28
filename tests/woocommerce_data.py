"""Synthetic objects of a WooCommerce shop, with every kind of field that nobody asks for."""

TITLE = "Secret blue mug"  # must never reach a log
PERSON = "Private Person"  # must never reach the caller


def when(seconds: int = 0) -> str:
    """WooCommerce writes GMT without a zone."""
    minutes, second = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"2026-12-{1 + hours // 24:02}T{hours % 24:02}:{minute:02}:{second:02}"


def line(number: int, quantity: int | float = 2) -> dict:
    return {
        "id": number,
        "name": TITLE,
        "product_id": 501,
        "variation_id": 0,
        "sku": "SKU-7788",
        "quantity": quantity,
        "price": 4.113333333333333,
        "subtotal": 8.226667,
        "total": 8.226667,
        "meta_data": [{"id": 1, "key": "engraving", "value": PERSON}],
    }


def order(number: int = 1001, lines: int = 2, seconds: int = 0, status: str = "processing") -> dict:
    return {
        "id": number,
        "number": str(number),
        "status": status,
        "currency": "USD",
        "total": 16.453333,
        "date_created_gmt": when(number % 1000),
        "date_modified_gmt": when(seconds),
        "customer_id": 77,
        "customer_note": PERSON,
        "customer_ip_address": PERSON,
        "billing": {"first_name": PERSON, "email": PERSON},
        "shipping": {"first_name": PERSON},
        "transaction_id": PERSON,
        "meta_data": [{"id": 1, "key": "note", "value": PERSON}],
        "refunds": [{"id": 9001, "reason": PERSON, "total": -1.5}],
        "line_items": [line(number * 1000 + position) for position in range(lines)],
    }


def product(number: int = 501, seconds: int = 0, kind: str = "simple", status: str = "publish") -> dict:
    return {
        "id": number,
        "type": kind,
        "parent_id": 0,
        "name": TITLE,
        "status": status,
        "sku": "SKU-7788",
        "price": "12.34",
        "date_created_gmt": when(number % 1000),
        "date_modified_gmt": when(seconds),
        "manage_stock": True,
        "stock_quantity": 7,
        "stock_status": "instock",
        "purchase_note": PERSON,
        "meta_data": [{"id": 1, "key": "supplier", "value": PERSON}],
    }


def variation(number: int, parent: int = 501, **more: object) -> dict:
    return product(number, kind="variation") | {"parent_id": parent} | more
