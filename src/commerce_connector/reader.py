"""The read-by-id interface between the worker and a platform.

The classes below are the common model. `readers.py` builds the reader of the worker: a client gets the data of a
platform, and a mapper (`shopify_mapper`, `woocommerce_mapper`) turns it into these classes.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class Resource(StrEnum):
    ORDER = "order"
    PRODUCT = "product"
    STOCK = "stock"  # all levels of one item; source_id is the id of the item


@dataclass(frozen=True)
class ReadRequest:
    tenant_id: UUID
    shop_id: UUID
    platform: str
    resource: Resource
    source_id: str
    source_location_id: str | None = None  # stock only: the location that the event named


def _check(times: tuple = (), amounts: tuple = ()) -> None:
    # Postgres would read a time without a zone in the zone of the session, and store a float or a NaN
    # as it is. The messages name no value.
    if not all(isinstance(time, datetime) and time.utcoffset() is not None for time in times):
        raise ValueError("a source time needs a time zone")
    if not all(isinstance(amount, Decimal) and amount.is_finite() for amount in amounts if amount is not None):
        raise ValueError("an amount must be a finite Decimal")


# No repr: the default one would carry titles and prices into an error or a log line.
@dataclass(frozen=True, repr=False)
class OrderLine:
    source_id: str
    source_variant_id: str | None
    sku: str | None
    title: str
    quantity: Decimal
    unit_price: Decimal | None  # before discounts; None: the line has no units to divide its amount by
    currency: str
    quantity_current: Decimal | None = None  # units left after edits and returns; None: the platform does not say

    def __post_init__(self) -> None:
        _check(amounts=(self.quantity, self.unit_price, self.quantity_current))


@dataclass(frozen=True, repr=False)
class Order:
    source_id: str
    order_number: str
    status: str
    source_status: str
    total: Decimal
    currency: str
    source_created_at: datetime
    source_updated_at: datetime
    lines: tuple[OrderLine, ...]
    complete: bool  # True only if `lines` is the whole list; a page or a part of it is False
    # The parts behind `total` (docs/data-model.md, "Which total"). None: the platform does not say.
    total_original: Decimal | None = None
    total_current: Decimal | None = None
    total_refunded: Decimal | None = None

    def __post_init__(self) -> None:
        amounts = (self.total, self.total_original, self.total_current, self.total_refunded)
        _check((self.source_created_at, self.source_updated_at), amounts)


@dataclass(frozen=True, repr=False)
class Variant:
    source_id: str
    source_item_id: str
    sku: str | None
    price: Decimal | None
    currency: str
    source_updated_at: datetime

    def __post_init__(self) -> None:
        _check((self.source_updated_at,), (self.price,))


@dataclass(frozen=True, repr=False)
class Product:
    source_id: str
    title: str
    status: str
    source_status: str
    source_updated_at: datetime
    variants: tuple[Variant, ...]
    complete: bool

    def __post_init__(self) -> None:
        _check((self.source_updated_at,))


@dataclass(frozen=True, repr=False)
class StockLevel:
    source_location_id: str
    available: Decimal | None  # None means not tracked
    source_updated_at: datetime

    def __post_init__(self) -> None:
        _check((self.source_updated_at,), (self.available,))


@dataclass(frozen=True, repr=False)
class Stock:
    source_id: str
    levels: tuple[StockLevel, ...]
    complete: bool  # if False, the level at the requested location must be in the list


State = Order | Product | Stock


class ReadError(Exception):
    """The read failed. The worker stores and logs only `kind`, never the text of the error."""

    kind: str


class TemporaryError(ReadError):
    """A timeout, a network error or a 5xx: try again later."""

    kind = "temporary"


class NotLoadedError(TemporaryError):
    """The platform answers, and it counts this resource, but it cannot show it. So the platform is not away."""


class SetupError(TemporaryError):
    """Our own settings or code are at fault, for example the client secret of the app.

    It is tried again like a temporary error, because a person can repair it for all shops at once. It never
    stops a shop: that would make every shop wait for a new authorisation that is not needed.
    """

    kind = "setup"


class ShopNotActiveError(TemporaryError):
    """Somebody paused the shop. Nothing is sent to it."""

    kind = "shop_not_active"


class NoReaderError(ReadError):
    """This version of the connector has no client for the platform. The event waits and loses no try."""

    kind = "no_reader"


class ThrottledError(ReadError):
    """The platform or our own budget asks for a wait."""

    kind = "throttled"

    def __init__(self, wait_seconds: float) -> None:
        super().__init__()
        if not (isinstance(wait_seconds, int | float) and 0 <= wait_seconds < float("inf")):
            raise ValueError("wait_seconds must be a number, zero or more")
        self.wait_seconds = wait_seconds


class AccessError(ReadError):
    """The shop refuses our credentials or scopes. A person has to authorise the shop again.

    A client raises it only after `tokens.TokenProvider.replace` gave a new token and that one was refused too,
    or if `replace` itself raised it.
    """

    kind = "access"


class PermanentError(ReadError):
    """This request can never work. Another try would change nothing."""

    kind = "permanent"


class Reader(Protocol):
    def read(self, request: ReadRequest, timeout_seconds: float) -> State | None:
        """Return the current state, or None if the platform says that the resource does not exist.

        A Stock must be complete or contain the level at `request.source_location_id`. If that level does not
        exist, only a complete list can prove it. The worker retries any other answer and gives up at the end.

        WooCommerce sends product events with the id of a variation. The answer is then the parent product, with
        the id of the parent. In every other case the answer must have the id that was asked for.

        An answer with any error is a ReadError, never None: None can mark a row as gone. A refused permission or
        an outage must not look like None.
        The call must end within `timeout_seconds` in total, retries and token requests included.
        The worker cannot interrupt it.
        """
