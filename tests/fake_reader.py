"""A platform for the tests of the worker. Each step can be set: a state, an error, or a function."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from commerce_connector.reader import (
    Order,
    OrderLine,
    Product,
    ReadRequest,
    Resource,
    State,
    Stock,
    StockLevel,
    Variant,
)

TEN = datetime(2026, 12, 28, 10, tzinfo=UTC)
# Stands in for data of a shop that must never reach a log.
TITLE, SKU, PRICE = "Secret blue mug", "SKU-7788", Decimal("12.34")


def at(minutes: float) -> datetime:
    """A source time, in minutes after ten o'clock."""
    return TEN + timedelta(minutes=minutes)


def order(source_id: str = "1001", minutes: float = 0, lines=("L1", "L2"), **changes) -> Order:
    values = {
        "order_number": source_id,
        "status": "paid",
        "source_status": "processing",
        "total": Decimal("24.68"),
        "currency": "USD",
        "source_created_at": TEN,
        "complete": True,
    } | changes
    return Order(
        source_id=source_id,
        source_updated_at=at(minutes),
        lines=tuple(OrderLine(line, "V1", SKU, TITLE, Decimal(2), PRICE, "USD") for line in lines),
        **values,
    )


def product(source_id: str = "501", minutes: float = 0, variants=("V1", "V2"), **changes) -> Product:
    values = {"title": TITLE, "status": "active", "source_status": "publish", "complete": True} | changes
    return Product(
        source_id=source_id,
        source_updated_at=at(minutes),
        variants=tuple(Variant(variant, f"I-{variant}", SKU, PRICE, "USD", at(minutes)) for variant in variants),
        **values,
    )


def stock(levels: dict[str, tuple[int | None, float]], source_id: str = "701", complete: bool = True) -> Stock:
    """`levels` maps a location to the amount and the source time in minutes."""
    return Stock(
        source_id,
        tuple(
            StockLevel(location, None if amount is None else Decimal(amount), at(minutes))
            for location, (amount, minutes) in levels.items()
        ),
        complete,
    )


Step = State | None | Exception | Callable[[], State | None]


class FakeReader:
    """Answers with the steps of a resource in order. The last step stays. An unknown id reads as empty."""

    def __init__(self) -> None:
        self.steps: dict[tuple[Resource, str], list[Step]] = {}
        self.requests: list[ReadRequest] = []
        self.lock = threading.Lock()

    def set(self, resource: Resource, source_id: str, *steps: Step) -> None:
        self.steps[resource, source_id] = list(steps)

    def read(self, request: ReadRequest, timeout_seconds: float) -> State | None:
        with self.lock:
            self.requests.append(request)
            steps = self.steps.get((request.resource, request.source_id), [None])
            step = steps.pop(0) if len(steps) > 1 else steps[0]
        if isinstance(step, Exception):
            raise step
        return step() if callable(step) else step
