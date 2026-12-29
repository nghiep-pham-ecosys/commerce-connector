"""The client for WooCommerce's REST API `wc/v3`: careful with a small server, and no error as "no data".

Three ways to read:

    client.read(request, timeout)       one resource with everything that belongs to it, or None if it does not exist
    client.listing(tenant, shop, ...)   an iterator over pages, for the comparison of a whole shop
    client.webhooks(tenant, shop, ...)  the webhooks of the shop, for the check that they still work

Both return the JSON of the shop (`Record`), cut down to the fields named here. `woocommerce_mapper` makes
the common model from it.

Rules, read on 2026-12-28. Where the documentation is silent, the source of release 11.4.1 decides:
https://developer.woocommerce.com/docs/apis/rest-api/ (requests, errors, pages)
https://woocommerce.github.io/woocommerce-rest-api-docs/ (fields and parameters of each resource)
https://github.com/woocommerce/woocommerce/tree/11.4.1/plugins/woocommerce/includes/rest-api/Controllers
https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-rest-authentication.php
Details and reasons: docs/adr/0004-woocommerce-client.md.

Titles, prices and the messages of a shop never reach a log or an error: only ids of ours, names of routes, codes
and numbers.
"""

import base64
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from enum import Enum, auto
from urllib.parse import urlencode
from uuid import UUID

from commerce_connector.platform_http import Answer, NoAnswer, PlatformHttp
from commerce_connector.reader import (
    NotLoadedError,
    PermanentError,
    ReadRequest,
    Resource,
    SetupError,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.request_pace import RequestPace
from commerce_connector.secret_box import Secret
from commerce_connector.tokens import Credential, TokenProvider

API = "/wp-json/wc/v3"
PER_PAGE = 100  # the most that WooCommerce allows
# Each page of a list starts this many rows before the end of the last one. So many rows can go away between two
# requests before we have to go back.
OVERLAP = 10
MAX_OBJECTS = 25_000  # our own limit for one list; the time of a request grows with its offset
# So much earlier than a row before it may a row of a list by update be: WordPress asks for the time twice, once in GMT
# and once in local time.
SLACK = timedelta(seconds=5)
MAX_TROUBLES = 10  # so often one list may change too much under our hands
MAX_REFUSALS = 3  # credentials for one request; the provider normally ends this earlier
# WooCommerce itself rounds to six decimals (WC_ROUNDING_PRECISION). Without `dp` it cuts to the setting of the shop.
DECIMALS = 6
DEFAULT_PAUSE = 10  # seconds after a 429 that names no time

SOURCE_ID = re.compile(r"[1-9][0-9]{0,17}", re.ASCII)  # any more digits do not fit into an id of WordPress
CODE = re.compile(r"(?:woocommerce_rest|rest)_[a-z_]{1,60}", re.ASCII)
CURRENCY = re.compile(r"[A-Z]{3,8}", re.ASCII)
# What a wrong key, a deleted key, a key without the right to read and a user without the right to see get.
# https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-rest-authentication.php
REFUSALS = {
    "woocommerce_rest_authentication_error",
    "woocommerce_rest_authentication_missing_parameter",
    "woocommerce_rest_cannot_view",
}
# Every other type is asked for its variations: plugins add types of their own.
WITHOUT_VARIATIONS = {"simple", "grouped", "external"}

# The fields that leave this module. A new name here needs a look at docs/data-model.md, "What is not stored".
# A name with a tuple is a list of objects. `_fields` cannot look into a list, so the shop sends all of its fields,
# also free text, and `_cut` drops them.
Fields = dict[str, tuple[str, ...] | None]


def _fields(names: str, **lists: str) -> Fields:
    return dict.fromkeys(names.split()) | {name: tuple(inner.split()) for name, inner in lists.items()}


ORDER_IN_A_LIST = _fields("id number status currency total date_created_gmt date_modified_gmt", refunds="id total")
ORDER = ORDER_IN_A_LIST | _fields("", line_items="id name product_id variation_id sku quantity price subtotal total")
STOCK = _fields("id type parent_id status date_modified_gmt manage_stock stock_quantity stock_status")
PRODUCT = STOCK | _fields("name sku price date_created_gmt")
# Older releases do not send `type`, `name` and `parent_id` for a variation.
VARIATION = _fields(
    "id status sku price date_created_gmt date_modified_gmt manage_stock stock_quantity stock_status"
)
WEBHOOK = _fields("id status topic delivery_url")
MAX_WEBHOOK_PAGES = 10

_ABSENT = object()

logger = logging.getLogger("commerce_connector.woocommerce_client")


@dataclass(frozen=True)
class Settings:
    """Starting values, not measured results. Times are in seconds."""

    request: float = 20  # one request
    save: float = 4  # kept free after each request, to store a pause
    least: float = 3  # no step starts with less time than this
    patience: float = 5  # how long one request may wait for its turn, all pauses together
    pause: float = 1  # the least wait after a throttle

    def __post_init__(self) -> None:
        if min(self.request, self.save, self.least, self.pause) <= 0 or self.patience < 0:
            raise ValueError("every time must be above zero, patience zero or more")


# No repr: the default one would carry titles and prices into an error or a log line.
@dataclass(frozen=True, repr=False)
class Record:
    """One resource as the shop sent it, without the fields that nobody asked for.

    Whole numbers are int, all others Decimal. Most amounts are text, as WooCommerce sends them.
    """

    fields: dict  # without the children
    children: tuple[dict, ...] = ()  # the lines of an order, the variations of a product
    complete: bool = True  # False: children are missing, so read the resource by id
    currency: str | None = None  # of the shop, for a product that was read by id


@dataclass(frozen=True, repr=False)
class Page:
    records: tuple[Record, ...]
    last: bool
    # The shop counted objects here that it did not show, for example an order that it cannot load itself. The list
    # is then not whole: what is missing in it may still exist.
    hidden: bool = False
    total: int = 0  # how many objects the whole list has, as the shop counts them


@dataclass(frozen=True)
class Webhook:
    topic: str
    status: str  # "active", "paused" or "disabled"
    address: Secret  # the path of ours holds the key of the shop, and others may hold secrets too


class TooManyObjects(PermanentError):
    """The list has more objects than we read in one go. Ask for shorter spans of time."""


class UnstableList(PermanentError):
    """Too many pages of the list could not be used. The text names the last cause."""


@dataclass(frozen=True)
class Query:
    """A list for the comparison, the oldest object first (see `_Pages`)."""

    name: str
    path: str
    fields: Fields
    by_id: bool  # by id, else by the time of the last change
    dp: bool = False
    # `start` and `end` go by the clock on the wall of the shop, not by UTC: for each limit the digits count, and its
    # zone is ignored. That is good enough to cut a list into parts without a gap, and for nothing else.
    local_span: bool = False


# For a list by update: the time in the zone of the shop. Only `_Pages` uses it.
_LOCAL = _fields("date_modified")
# The time of `start` and `end` is the creation for a list by creation, and the last change for a list by update. A
# list by creation goes by id, which never changes. For products its span goes by the local time: WordPress gives a
# draft that was never published no creation time in GMT, and a span by GMT that has a start leaves it out without a
# word. The local time (`post_date`) is always there.
# https://github.com/WordPress/WordPress/blob/7.0/wp-includes/post.php (`date_floating`)
# https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3/class-wc-rest-crud-controller.php
# (`prepare_objects_query`)
ORDERS_BY_CREATION = Query("OrdersByCreation", "orders", ORDER_IN_A_LIST, by_id=True, dp=True)
ORDERS_BY_UPDATE = Query("OrdersByUpdate", "orders", ORDER_IN_A_LIST | _LOCAL, by_id=False, dp=True)
PRODUCTS_BY_CREATION = Query("ProductsByCreation", "products", PRODUCT, by_id=True, local_span=True)
PRODUCTS_BY_UPDATE = Query("ProductsByUpdate", "products", PRODUCT | _LOCAL, by_id=False)
LISTINGS = (ORDERS_BY_CREATION, ORDERS_BY_UPDATE, PRODUCTS_BY_CREATION, PRODUCTS_BY_UPDATE)


class _Kind(Enum):
    DATA = auto()
    MISSING = auto()  # the shop says that the id does not exist
    REFUSED = auto()  # the key or the rights of its user
    THROTTLED = auto()
    PLATFORM = auto()  # may be better later
    OURS = auto()  # our request


@dataclass(frozen=True, repr=False)
class _Outcome:
    kind: _Kind
    data: object = None  # already cut down
    reason: str = ""  # safe for a log
    wait: float = 0


class WooCommerceClient:
    def __init__(
        self,
        tokens: TokenProvider,
        pace: RequestPace | None = None,
        http: PlatformHttp | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.tokens = tokens
        self.pace = pace or RequestPace(dbname=tokens.dbname)
        self.http = http or tokens.http
        self.settings = settings or Settings()
        if min(self.settings.save, self.settings.least) < self.pace.settings.deadline:
            raise ValueError("save and least must cover the deadline of the pace")

    def read(self, request: ReadRequest, timeout_seconds: float) -> Record | None:
        """Everything `reader.Reader.read` promises, but with a Record in place of the common model.

        The id of a variation gives its parent product, so compare `fields["id"]` with the id that was asked for.
        For stock it gives the variation itself. If `manage_stock` is "parent" there, the quantity is the one of the
        product `parent_id`. A resource in the trash is found, with the status "trash".
        """
        if request.platform != "woocommerce":
            raise SetupError("this is not a WooCommerce shop")
        if not SOURCE_ID.fullmatch(request.source_id):
            raise PermanentError("the source id is not a number of WordPress")
        number = int(request.source_id)
        reading = _Reading(self, request.tenant_id, request.shop_id, timeout_seconds)
        if request.resource is Resource.ORDER:
            order = reading.one("orders", number, ORDER, dp=DECIMALS)
            return None if order is None else Record(order, tuple(order.pop("line_items")))
        if request.resource is Resource.STOCK:
            stock = reading.one("products", number, STOCK)
            return None if stock is None else Record(stock)
        product = reading.one("products", number, PRODUCT)
        if product is None:
            return None
        asked = product
        if product["type"] == "variation":
            parent = product["parent_id"]
            if not _is_id(parent):
                raise TemporaryError("a variation names no parent")
            product = reading.one("products", parent, PRODUCT)
            if product is None or product["type"] == "variation":
                raise TemporaryError("the parent of a variation is no product")
        children, complete = (), True
        if product["type"] not in WITHOUT_VARIATIONS:
            children, complete = self._variations(reading, product["id"])
            # If the list hides something, add the one that we have. Without it the event would be tried again for
            # nothing.
            unseen = asked is not product and number not in [child["id"] for child in children]
            if unseen and asked["status"] != "trash":
                if complete:
                    # A whole list without it would mark it as gone. If it is, the next try gets a proof.
                    raise TemporaryError("the variation that was asked for exists, but it is not in the list")
                children += ({name: asked[name] for name in VARIATION},)
        return Record(product, children, complete, reading.currency())

    @staticmethod
    def _variations(reading: "_Reading", product_id: int) -> tuple[tuple[dict, ...], bool]:
        """All variations. An error ends the whole read, so half a list never counts as whole."""
        pages, found = _Pages(by_id=True), {}
        while not pages.finished:
            rows, total = reading.page(f"products/{product_id}/variations", VARIATION, pages)
            found |= {row["id"]: row for row in pages.take(rows, total)}
        return tuple(found.values()), not pages.hidden

    def listing(
        self,
        tenant_id: UUID,
        shop_id: UUID,
        query: Query,
        start: datetime | None = None,
        end: datetime | None = None,
        page_timeout_seconds: float = 60,
    ) -> "Listing":
        """All objects from `start` up to, but not including, `end`; the oldest first. The trash is not in it.

        `query` is one of `LISTINGS`. An id that is missing in a whole list may still exist, for example an order with
        a status that WooCommerce leaves out (ADR 0004, "Known limits"). Only `read` proves that it does not.
        """
        if query not in LISTINGS:
            raise ValueError("this query is not a listing")
        return Listing(self, tenant_id, shop_id, query, _time_filter(query, start, end), page_timeout_seconds)

    def webhooks(self, tenant_id: UUID, shop_id: UUID, timeout_seconds: float) -> list[Webhook]:
        """All webhooks of the shop, also those of other programs. The user of the key needs `manage_woocommerce`.

        https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version1/class-wc-rest-webhooks-v1-controller.php
        """

        def shape(rows: object) -> list[Webhook] | None:
            kept = [_cut(row, WEBHOOK) for row in rows] if isinstance(rows, list) else [None]
            if not all(row and isinstance(row["topic"], str) and isinstance(row["status"], str) for row in kept):
                return None
            return [Webhook(row["topic"], row["status"], Secret(str(row["delivery_url"] or "-"))) for row in kept]

        reading, found = _Reading(self, tenant_id, shop_id, timeout_seconds), []
        for page in range(MAX_WEBHOOK_PAGES):
            place = {"per_page": PER_PAGE, "offset": page * PER_PAGE, "orderby": "id", "order": "asc"}
            rows, answer = reading._ask("webhooks", place | {"status": "all", "_fields": ",".join(WEBHOOK)}, shape)
            found += rows
            if _total(answer) <= (page + 1) * PER_PAGE:
                return found
        raise PermanentError("the shop has too many webhooks")


class Listing:
    """An iterator over the pages of one list. Each step sends one request, and only when it is asked for.

    So a caller can take a read number before each `next()`. After a ThrottledError or a TemporaryError, `next()`
    goes on where it was: wait first, no object is lost. An object comes a second time only if it was changed in the
    meantime. The list is whole if the last page came and no page was `hidden`.
    """

    def __init__(
        self,
        client: WooCommerceClient,
        tenant_id: UUID,
        shop_id: UUID,
        query: Query,
        time_filter: dict[str, str],
        timeout: float,
    ) -> None:
        self._client, self._shop, self._query = client, (tenant_id, shop_id), query
        self._filter, self._timeout, self._pages = time_filter, timeout, _Pages(query.by_id)

    def __iter__(self) -> Iterator[Page]:
        return self

    def __next__(self) -> Page:
        if self._pages.finished:
            raise StopIteration
        # A new reading for each page: a shop that was paused meanwhile gets no more requests, and the key is the
        # stored one, however long the list takes.
        reading, query = _Reading(self._client, *self._shop, self._timeout), self._query
        more = self._filter | ({"dp": DECIMALS} if query.dp else {})
        rows, total = reading.page(query.path, query.fields, self._pages, **more)
        hidden = _hidden(rows, total, self._pages.offset)
        records = tuple(self._record(row) for row in self._pages.take(rows, total))
        return Page(records, self._pages.finished, hidden, total)

    def _record(self, row: dict) -> Record:
        complete = self._query.path == "products" and row["type"] in WITHOUT_VARIATIONS
        return Record({name: value for name, value in row.items() if name not in _LOCAL}, complete=complete)


class _Reading:
    """The requests of one read: one deadline and one credential."""

    def __init__(self, client: WooCommerceClient, tenant_id: UUID, shop_id: UUID, timeout_seconds: float) -> None:
        self._client, self._tenant_id, self._shop_id = client, tenant_id, shop_id
        self._deadline = time.monotonic() + timeout_seconds
        self._patience = 0.0
        self._credential: Credential | None = None

    def one(self, path: str, number: int, fields: Fields, **more: object) -> dict | None:
        """One order or product by id. None only if the shop proves that it does not exist."""

        def shape(found: object) -> dict | None:
            kept = _cut(found, fields)
            return kept if kept and _is_id(kept["id"]) and kept["id"] == number else None

        found = self._ask(f"{path}/{number}", {"_fields": ",".join(fields)} | more, shape, missing=path)[0]
        if found is None:
            self._check_that_it_is_gone(path, number)
        return found

    def _check_that_it_is_gone(self, path: str, number: int) -> None:
        """The answer "invalid ID" alone proves too little.

        A shop gives it also for an order that it cannot load, and for a product even without a valid key. The list
        needs the key, and its total comes straight from the database. "any" leaves out the trash and some statuses of
        plugins: ADR 0004, "Known limits".
        https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-order-factory.php
        """
        query = {"include": number, "status": "any", "per_page": 1, "_fields": "id"}
        rows, answer = self._ask(path, query, lambda rows: len(rows) if isinstance(rows, list) else None)
        if rows != 0 or _total(answer) != 0:
            raise NotLoadedError("the shop says that an id does not exist, but its list does not agree")

    def page(self, path: str, fields: Fields, pages: "_Pages", **more: object) -> tuple[list[dict], int]:
        """The rows at the place of `pages`, and how many the whole list has. Does not move the place."""

        def shape(rows: object) -> list[dict] | None:
            kept = [_cut(row, fields) for row in rows] if isinstance(rows, list) else [None]
            return kept if all(row and _is_id(row["id"]) for row in kept) else None

        pages.check()
        order = {"orderby": "id" if pages.by_id else "modified", "order": "asc"}
        place = {"per_page": PER_PAGE, "offset": pages.offset, "status": "any", "_fields": ",".join(fields)}
        rows, answer = self._ask(path, order | place | more, shape)
        total = _total(answer)
        if _hidden(rows, total, pages.offset):
            logger.warning("shop %s: %s: the shop counts more objects than it shows", self._shop_id, path)
        return rows, total

    def currency(self) -> str:
        """The prices of products name no currency. It is asked for each time, because a shop can change it."""

        def shape(found: object) -> str | None:
            code = found.get("code") if isinstance(found, dict) else None
            return code if isinstance(code, str) and CURRENCY.fullmatch(code) else None

        return self._ask("data/currencies/current", {"_fields": "code"}, shape)[0]

    def _ask[T](
        self, path: str, query: dict, shape: Callable[[object], T | None], missing: str | None = None
    ) -> tuple[T | None, Answer]:
        """Send the request until there is data. Everything else is a ReadError.

        `shape` cuts the content of the answer down to what was asked for, or returns None if that is not in it. With
        `missing`, the name of a resource, None as the result means that the shop does not know the id.
        """
        client, settings, refusals = self._client, self._client.settings, 0
        # Without the last part WooCommerce may answer from a cache of its own.
        # https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/src/Internal/Traits/RestApiCache.php
        text = urlencode(query | {"_skip_cache": "1"})
        # For each request anew: a product with many pages of variations would use it up with our own gap, and start
        # again for ever. The deadline limits the whole read.
        self._patience = settings.patience
        while True:
            if self._credential is None:
                self._credential = client.tokens.get(self._tenant_id, self._shop_id, self._time_left())
                if self._credential.platform != "woocommerce":
                    raise SetupError("this is not a WooCommerce shop")
            self._time_left()
            turn = client.pace.take(self._tenant_id, self._shop_id)
            if turn > 0:
                self._wait(turn)
                continue
            try:
                answer = client.http.request(
                    "GET",
                    f"{self._credential.address}{API}/{path}?{text}",
                    time.monotonic() + min(settings.request, self._time_left()),
                    headers={"Authorization": _basic(self._credential)},
                )
            except NoAnswer as error:
                raise TemporaryError(f"the request got no answer ({error})") from None
            outcome = _examine(answer, shape, missing)

            if outcome.kind in (_Kind.DATA, _Kind.MISSING):
                return outcome.data, answer
            # The numbers in a path are ids of the shop, which a log may hold.
            level = logging.ERROR if outcome.kind is _Kind.OURS else logging.WARNING
            logger.log(level, "shop %s: %s: %s", self._shop_id, path, outcome.reason)
            if outcome.kind is _Kind.THROTTLED:
                wait = max(settings.pause, outcome.wait)
                client.pace.pause(self._tenant_id, self._shop_id, wait)
                self._wait(wait)
            elif outcome.kind is _Kind.REFUSED:
                refusals += 1
                if refusals > MAX_REFUSALS:
                    raise TemporaryError("the shop refused several new credentials")
                # Raises AccessError and stops the shop, unless somebody stored another key since our request.
                self._credential = client.tokens.replace(self._credential, self._time_left())
            elif outcome.kind is _Kind.OURS:
                raise SetupError(outcome.reason)
            else:
                raise TemporaryError(outcome.reason)

    def _time_left(self) -> float:
        left = self._deadline - self._client.settings.save - time.monotonic()
        if left < self._client.settings.least:
            raise TemporaryError("no time is left for a request")
        return left

    def _wait(self, seconds: float) -> None:
        """No connection, no transaction and no lock is open here."""
        settings = self._client.settings
        left = self._deadline - settings.save - settings.least - time.monotonic()
        if seconds > min(self._patience, left):
            raise ThrottledError(seconds)
        self._patience -= seconds
        time.sleep(seconds)


class _Pages:
    """The place in one list, and the proof that nothing between two pages was skipped.

    WooCommerce knows no cursor, only an offset. If a row in front of us goes away, all others move up, and a plain
    next page would skip one. So each page starts with rows that we had before. If the first row of a page is one of
    them, everything behind it follows without a gap, because rows that do not change keep their order:

      * by id: nothing moves. A new object comes at the end.
      * by the time of the last change: an object that changes moves to the end, so it is still in front of us.

    This holds only if the shop obeys the order, so each page is checked for it. The first row of a page is one that we
    had, so the check also covers the step from one page to the next.

    If the first row is unknown, too many rows went away. Then the place moves back, and the page is asked for again.
    """

    def __init__(self, by_id: bool) -> None:
        self.by_id = by_id
        self.offset = 0
        self.finished = False
        self.hidden = False
        self._seen: dict[int, str | None] = {}  # id -> time of the last change
        self._count = 0
        self._went_back = False
        self._troubles = 0
        self._last_trouble = ""

    def check(self) -> None:
        """Pages that can be used come between the troubles, so the caller alone would not see that there is no end."""
        if self._troubles > MAX_TROUBLES:
            raise UnstableList(f"too many pages could not be used; the last cause: {self._last_trouble}")

    def _trouble(self, text: str) -> TemporaryError:
        self._troubles += 1
        self._last_trouble = text
        return TemporaryError(text)

    def take(self, rows: list[dict], total: int) -> list[dict]:
        """The rows of the page at `offset` that are new or changed.

        After an error the place is the old one, or further back. So no row is lost if the page is asked for again.
        """
        if len(rows) > max(0, min(PER_PAGE, total - self.offset)):
            raise self._trouble("a page has more rows than the shop counted")
        if not self._in_order(rows):
            raise self._trouble("a page is not in the order that was asked for")
        if self.offset > 0 and not (rows and self._known(rows[0])):
            text = "rows went away during the read; the next try starts further back"
            if _hidden(rows, total, self.offset):
                text = "the shop does not show several rows in a run, or rows went away during the read"
            self._went_back = True
            self.offset = max(0, self.offset - PER_PAGE + OVERLAP)
            raise self._trouble(text)
        new = [row for row in rows if not self._had(row)]
        # The overlap alone brings nothing new. A longer page must, or the shop does not obey the offset.
        if self.offset > 0 and not new and len(rows) > OVERLAP and not self._went_back:
            raise self._trouble("a page does not lead to the next one")
        if self._count + len(new) >= MAX_OBJECTS:
            raise TooManyObjects(f"the list has {MAX_OBJECTS} objects or more; split it by time")
        # Nothing below can fail.
        self._seen |= {row["id"]: row["date_modified_gmt"] for row in new}
        self._count += len(new)
        self._went_back = False
        self.hidden |= _hidden(rows, total, self.offset)
        if total <= self.offset + PER_PAGE:
            self.finished = True
        else:
            self.offset += max(1, len(rows) - OVERLAP)
        return new

    def _in_order(self, rows: list[dict]) -> bool:
        """Products, and orders in the older storage, are sorted by the local time of the shop, all others by GMT.

        In the hour when the clock goes back only one of the two rises.
        """
        if self.by_id:
            return all(one["id"] < other["id"] for one, other in zip(rows, rows[1:], strict=False))
        return any(_rises([row[name] for row in rows]) for name in ("date_modified_gmt", "date_modified"))

    def _had(self, row: dict) -> bool:
        return row["id"] in self._seen and self._seen[row["id"]] == row["date_modified_gmt"]

    def _known(self, row: dict) -> bool:
        """A row that we had and that has not moved since."""
        return row["id"] in self._seen if self.by_id else self._had(row)


def _hidden(rows: list[dict], total: int, offset: int) -> bool:
    return len(rows) < min(PER_PAGE, total - offset)


def _rises(times: list[object]) -> bool:
    latest = None
    for text in times:
        try:
            moment = datetime.fromisoformat(text).replace(tzinfo=None)
        except (TypeError, ValueError):
            continue  # null, for a draft without a time
        if latest and moment < latest - SLACK:
            return False
        latest = max(latest or moment, moment)
    return True


def _is_id(value: object) -> bool:
    return type(value) is int and value > 0


def _cut(found: object, fields: Fields) -> dict | None:
    """Only the fields that were asked for. None if one is missing, which is not the same as null."""
    # It raises nothing: this is the last place that sees all that the shop sent, also what is personal.
    if not isinstance(found, dict):
        return None
    kept = {}
    for name, inner in fields.items():
        value = found.get(name, _ABSENT)
        if inner is not None:
            value = [_cut(row, dict.fromkeys(inner)) for row in value] if isinstance(value, list) else [None]
            if None in value:
                return None
        elif value is not None and not isinstance(value, str | int | Decimal):
            return None  # missing, or an object that could hold anything
        kept[name] = value
    return kept


def _total(answer: Answer) -> int:
    total = answer.headers.get("X-WP-Total", "")
    if not re.fullmatch(r"[0-9]{1,12}", total, re.ASCII):
        raise TemporaryError("the answer does not say how long the list is")
    return int(total)


def _basic(credential: Credential) -> Secret:
    """Never the query string, which WooCommerce would accept too: addresses end up in logs."""
    pair = f"{credential.key.reveal()}:{credential.secret.reveal()}"
    return Secret(f"Basic {base64.b64encode(pair.encode(errors='replace')).decode()}")


def _time_filter(query: Query, start: datetime | None, end: datetime | None) -> dict[str, str]:
    """Both limits of WooCommerce are exclusive. Whole seconds, and never a shorter span than asked for."""
    prefix, span = "" if query.by_id else "modified_", {}
    if start:
        span[f"{prefix}after"] = _second(start - timedelta(seconds=1))
    if end:
        span[f"{prefix}before"] = _second(end + timedelta(microseconds=999_999))
    return span | ({"dates_are_gmt": "true"} if span and not query.local_span else {})


def _second(moment: datetime) -> str:
    """Without a zone: older releases shift a time with a zone by the offset of the shop, even with `dates_are_gmt`."""
    if moment.utcoffset() is None:
        raise ValueError("a time needs a time zone")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _examine(answer: Answer, shape: Callable[[object], object], missing: str | None) -> _Outcome:
    """What the answer means. Only a status together with a code of the REST API proves anything about the shop."""
    try:
        content = json.loads(answer.body, parse_float=Decimal, parse_constant=_refuse_constant)
    except (ValueError, ArithmeticError, RecursionError):
        content = None
    if answer.status == 200:
        if not isinstance(content, dict | list):
            # A page of WordPress or of a plugin, or a PHP notice in front of the JSON.
            return _Outcome(_Kind.PLATFORM, reason="status 200, but the answer is no JSON")
        data = shape(content)
        if data is None:
            return _Outcome(_Kind.PLATFORM, reason="status 200, but the answer does not have what was asked for")
        return _Outcome(_Kind.DATA, data)
    code = content.get("code") if isinstance(content, dict) else None
    code = code if isinstance(code, str) and CODE.fullmatch(code) else None
    reason = f"status {answer.status}, code {code or 'none'}"
    pause = _pause(answer)
    if answer.status == 429 or (answer.status in (502, 503, 504) and pause is not None):
        # WordPress asks for ten minutes in its maintenance mode, with a 503.
        return _Outcome(_Kind.THROTTLED, reason=reason, wait=DEFAULT_PAUSE if pause is None else pause)
    if answer.status in (401, 403) and code in REFUSALS:
        return _Outcome(_Kind.REFUSED, reason=reason)
    names = {"orders": "shop_order", "products": "product"}
    if answer.status == 404 and missing and code == f"woocommerce_rest_{names[missing]}_invalid_id":
        return _Outcome(_Kind.MISSING)
    if answer.status == 400 and code:
        return _Outcome(_Kind.OURS, reason=reason)
    # A redirect is never followed, because the key would go with it. The address of the shop may have changed.
    return _Outcome(_Kind.PLATFORM, reason=reason)


def _refuse_constant(_name: str) -> None:
    raise ValueError("NaN and Infinity are no JSON")


def _pause(answer: Answer) -> float | None:
    """Seconds or a date: https://www.rfc-editor.org/rfc/rfc9110#field.retry-after"""
    text = answer.headers.get("Retry-After", "").strip()
    if re.fullmatch(r"[0-9]{1,9}", text, re.ASCII):
        return int(text)
    until = _date(text)
    if until is None:
        return None
    # On the clock of the shop, if it shows one.
    now = _date(answer.headers.get("Date", "")) or datetime.now(UTC)
    return max(0, math.ceil((until - now).total_seconds()))


def _date(text: str) -> datetime | None:
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):  # the last one for a year with twenty digits
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
