"""The client for Shopify's GraphQL Admin API: one version, one cost budget per shop, and no error as "no data".

Two ways to read:

    client.read(request, timeout)       one resource with all its children, or None if it does not exist
    client.listing(tenant, shop, ...)   an iterator over pages, for the comparison of a whole shop

Both return the data as Shopify sent it (`Record`). `shopify_mapper` makes the common model from it.

Rules, read on 2026-12-28:
https://shopify.dev/docs/api/usage/response-codes (a throttle and a refused access come as HTTP 200)
https://shopify.dev/docs/api/admin-graphql/latest#status-and-error-codes (the codes)
https://shopify.dev/docs/api/usage/versioning (the header with the version)
https://shopify.dev/docs/api/usage/pagination-graphql (pages and their limit)

Titles, prices and the messages of Shopify never reach a log or an error: only ids of ours, names of queries,
codes and numbers.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum, auto
from uuid import UUID

from commerce_connector.budget import Bucket, CostBudget, Report
from commerce_connector.platform_http import Answer, NoAnswer, PlatformHttp
from commerce_connector.reader import PermanentError, ReadRequest, SetupError, TemporaryError, ThrottledError
from commerce_connector.shopify_oauth import wait_seconds
from commerce_connector.shopify_queries import BY_ID, LISTINGS, Query
from commerce_connector.tokens import Credential, TokenProvider

# The only place that names the version. It is accessible until 2027-10-16.
API_VERSION = "2026-10"
# Shopify pages no further than this in one list. No page says what the last answer looks like there, so a list that
# gets this far never counts as whole.
MAX_OBJECTS = 25_000
MAX_REFUSALS = 3  # credentials for one request; the provider normally ends this earlier

VERSION = re.compile(r"[A-Za-z0-9.-]{1,20}")
CODE = re.compile(r"[A-Za-z0-9_]{1,64}", re.ASCII)
SOURCE_ID = re.compile(r"[0-9]{1,20}", re.ASCII)

logger = logging.getLogger("commerce_connector.shopify_client")


@dataclass(frozen=True)
class Settings:
    """Starting values, not measured results. Times are in seconds."""

    request: float = 20  # one request; Shopify itself stops after about 10
    save: float = 4  # kept free after each request, to correct the budget
    least: float = 3  # no step starts with less time than this
    linger: float = 15  # after our deadline a request can still use points at the platform for so long
    patience: float = 5  # how long one read may wait for points in all, and only after its first answer
    pause: float = 1  # the least wait after a throttle; Shopify recommends one second

    def __post_init__(self) -> None:
        if min(self.request, self.save, self.least, self.linger, self.pause) <= 0 or self.patience < 0:
            raise ValueError("every time must be above zero, patience zero or more")


# No repr: the default one would carry titles and prices into an error or a log line.
@dataclass(frozen=True, repr=False)
class Record:
    """One resource as Shopify sent it. Money stays text, as Shopify sends it, and never becomes a float."""

    fields: dict  # without the connection of the children
    children: tuple[dict, ...] = ()
    complete: bool = True  # False: `children` is only the first page, so read the resource by id
    currency: str | None = None  # of the shop, for products only


@dataclass(frozen=True, repr=False)
class Page:
    records: tuple[Record, ...]
    last: bool


class TooManyObjects(PermanentError):
    """The list is as long as Shopify lets us read, so its end may be missing. Ask for shorter spans of time."""


class _Kind(Enum):
    DATA = auto()
    REFUSED = auto()  # the credential or its scopes
    THROTTLED = auto()
    TOO_EXPENSIVE = auto()
    PLATFORM = auto()  # may be better later
    OURS = auto()  # our query or our settings


@dataclass(frozen=True, repr=False)
class _Outcome:
    kind: _Kind
    report: Report
    data: dict | None = None
    reason: str = ""  # safe for a log
    wait: float = 0


class ShopifyClient:
    def __init__(
        self,
        tokens: TokenProvider,
        budget: CostBudget | None = None,
        http: PlatformHttp | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.tokens = tokens
        self.budget = budget or CostBudget(dbname=tokens.dbname)
        self.http = http or tokens.http
        self.settings = settings or Settings()
        if min(self.settings.save, self.settings.least) < self.budget.settings.deadline:
            raise ValueError("save and least must cover the deadline of the budget")
        self._alerted: set[tuple[UUID, str]] = set()

    def read(self, request: ReadRequest, timeout_seconds: float) -> Record | None:
        """Everything `reader.Reader.read` promises, but with a Record in place of the common model.

        The children are always complete: a list that cannot be read to its end is an error.
        """
        if request.platform != "shopify":
            raise SetupError("this is not a Shopify shop")
        if not SOURCE_ID.fullmatch(request.source_id):
            raise PermanentError("the source id is not a number")
        query = BY_ID[request.resource]
        address = f"gid://shopify/{query.kind}/{request.source_id}"
        reading = _Reading(self, request.tenant_id, request.shop_id, timeout_seconds)
        pages, fields, children, currency = _Pages(), None, {}, None
        while not pages.finished:
            data = reading.ask(query, {"id": address, "after": pages.after})
            found = _member(data, query.root)
            if found is None and fields is None:
                return None
            if not isinstance(found, dict) or found.get("id") != address:
                raise TemporaryError("the answer is not the resource that was asked for")
            connection = found.pop(query.children, None)
            if fields is not None and found != fields:
                # Its pages belong to two states. Together they could hide a child, and that child would count
                # as removed.
                raise TemporaryError("the resource changed during the read")
            fields = found
            children |= {child["id"]: child for child in pages.take(connection)}
            if isinstance(data.get("shop"), dict):
                currency = data["shop"].get("currencyCode")
        return Record(fields, tuple(children.values()), currency=currency)

    def listing(
        self,
        tenant_id: UUID,
        shop_id: UUID,
        query: Query,
        start: datetime | None = None,
        end: datetime | None = None,
        page_timeout_seconds: float = 60,
    ) -> "Listing":
        """All objects from `start` up to, but not including, `end`; the newest first.

        `query` is one of `shopify_queries.LISTINGS` and decides which time counts: created or updated.
        """
        if query not in LISTINGS:
            raise ValueError("this query is not a listing")
        return Listing(self, tenant_id, shop_id, query, _time_filter(query, start, end), page_timeout_seconds)

    def check_version(self, shop_id: UUID, answer: Answer) -> None:
        """An alert is one log line with the level ERROR, once per shop and version in each process.

        The answer is still used: Shopify falls forward to its oldest version, and a field that is gone there is
        an error of its own.
        """
        version = answer.headers.get("X-Shopify-API-Version")
        if version == API_VERSION or (version is None and answer.status != 200):
            return  # an error page of a gateway names no version
        shown = "no version" if version is None else version if VERSION.fullmatch(version) else "an unreadable version"
        if (shop_id, shown) not in self._alerted:
            self._alerted.add((shop_id, shown))
            logger.error(
                "ALERT shop %s: Shopify answered with %s instead of %s; fields may have changed",
                shop_id,
                shown,
                API_VERSION,
            )


class Listing:
    """An iterator over the pages of one list. Each step sends its request only when it is asked for.

    So a caller can take a read number before each `next()`. After a ThrottledError or a TemporaryError, `next()`
    asks for the same page again: wait first, no page is lost. A listing never waits for points itself.
    """

    def __init__(
        self,
        client: ShopifyClient,
        tenant_id: UUID,
        shop_id: UUID,
        query: Query,
        time_filter: str | None,
        timeout: float,
    ) -> None:
        self._client, self._shop, self._query = client, (tenant_id, shop_id), query
        self._filter, self._timeout, self._pages = time_filter, timeout, _Pages()

    def __iter__(self) -> Iterator[Page]:
        return self

    def __next__(self) -> Page:
        if self._pages.finished:
            raise StopIteration
        # A new reading for each page: a shop that was paused meanwhile gets no more requests, and the token is
        # the stored one, however long the list takes.
        reading = _Reading(self._client, *self._shop, self._timeout)
        data = reading.ask(self._query, {"after": self._pages.after, "filter": self._filter})
        records = self._pages.take(_member(data, self._query.root), self._record)
        return Page(tuple(records), self._pages.finished)

    def _record(self, node: dict) -> Record:
        if self._query.children is None:
            return Record(node)
        first = _Pages()
        children = first.take(node.pop(self._query.children, None))
        return Record(node, tuple(children), complete=first.finished)


class _Reading:
    """The requests of one read: one deadline, one credential, one amount of patience."""

    def __init__(self, client: ShopifyClient, tenant_id: UUID, shop_id: UUID, timeout_seconds: float) -> None:
        self._client, self._tenant_id, self._shop_id = client, tenant_id, shop_id
        self._deadline = time.monotonic() + timeout_seconds
        # A read that has nothing yet gives up at once: the worker takes an event of another shop meanwhile.
        # After the first answer a short wait is cheaper than to start again.
        self._patience: float | None = None
        self._credential: Credential | None = None

    def ask(self, query: Query, variables: dict) -> dict:
        """Send the query until there is data. Everything else is a ReadError."""
        client, settings, refusals = self._client, self._client.settings, 0
        while True:
            if self._credential is None:
                self._credential = client.tokens.get(self._tenant_id, self._shop_id, self._time_left())
            seconds = min(settings.request, self._time_left())
            until = time.monotonic() + seconds
            reservation = client.budget.reserve(self._tenant_id, self._shop_id, query.key, seconds + settings.linger)
            if isinstance(reservation, float):
                self._wait(reservation)
                continue
            try:
                answer = client.http.request(
                    "POST",
                    f"{self._credential.address}/admin/api/{API_VERSION}/graphql.json",
                    until,
                    headers={"X-Shopify-Access-Token": self._credential.secret},
                    json={"query": query.text, "operationName": query.name, "variables": variables},
                )
            except NoAnswer as error:
                # The platform may still be working on it, so the reservation stays until it ends by itself.
                raise TemporaryError(f"the query got no answer ({error})") from None
            client.check_version(self._shop_id, answer)
            outcome = _examine(answer)
            fits_in = client.budget.settle(reservation, outcome.report)

            if outcome.kind is _Kind.DATA:
                if self._patience is None:
                    self._patience = settings.patience
                return outcome.data
            level = logging.ERROR if outcome.kind in (_Kind.TOO_EXPENSIVE, _Kind.OURS) else logging.WARNING
            logger.log(level, "shop %s: query %s: %s", self._shop_id, query.name, outcome.reason)
            if outcome.kind is _Kind.THROTTLED:
                self._wait(max(settings.pause, outcome.wait, fits_in))
            elif outcome.kind is _Kind.REFUSED:
                refusals += 1
                if refusals > MAX_REFUSALS:
                    raise TemporaryError("the shop refused several new credentials")
                # Raises AccessError if the refusal is final.
                self._credential = client.tokens.replace(self._credential, self._time_left())
            elif outcome.kind is _Kind.TOO_EXPENSIVE:
                raise PermanentError(f"query {query.name}: {outcome.reason}")
            elif outcome.kind is _Kind.OURS:
                raise SetupError(f"query {query.name}: {outcome.reason}")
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
        if self._patience is None or seconds > min(self._patience, left):
            raise ThrottledError(seconds)
        self._patience -= seconds
        time.sleep(seconds)


class _Pages:
    """The place in one connection. Every page must bring us further, so no list goes on for ever."""

    def __init__(self) -> None:
        self.after: str | None = None
        self.finished = False
        self._cursors: set[str] = set()
        self._ids: set[str] = set()
        self._count = 0

    def take[T](self, connection: object, build: Callable[[dict], T] = lambda node: node) -> list[T]:
        """The objects of the next page, each one passed through `build`.

        After an error the place is still the old one, also after an error of `build`. So the same page can be asked
        for again, and none is lost.
        """
        page = connection if isinstance(connection, dict) else {}
        nodes, info = page.get("nodes"), page.get("pageInfo")
        if not (
            isinstance(nodes, list)
            and all(isinstance(node, dict) and isinstance(node.get("id"), str) for node in nodes)
            and isinstance(info, dict)
            and isinstance(info.get("hasNextPage"), bool)
        ):
            raise TemporaryError("a page of the answer cannot be used")
        ids, cursor = {node["id"] for node in nodes}, info.get("endCursor")
        if info["hasNextPage"]:
            # One object can come twice, if it moved during the read. A page with nothing new is a loop, whatever
            # its cursor says.
            if ids <= self._ids or not isinstance(cursor, str) or not cursor or cursor in self._cursors:
                raise TemporaryError("a page does not lead to the next one")
        if self._count + len(nodes) >= MAX_OBJECTS:
            raise TooManyObjects(f"the list has {MAX_OBJECTS} objects or more; split it by time")
        built = [build(node) for node in nodes]
        # Nothing below can fail.
        if info["hasNextPage"]:
            self._cursors.add(cursor)
            self.after = cursor
        self._ids |= ids
        self._count += len(nodes)
        self.finished = not info["hasNextPage"]
        return built


def _member(data: dict, name: str) -> object:
    """A field that is missing is not the same as one that is null."""
    if name not in data:
        raise TemporaryError("the answer does not have the field that was asked for")
    return data[name]


def _time_filter(query: Query, start: datetime | None, end: datetime | None) -> str | None:
    """https://shopify.dev/docs/api/usage/search-syntax"""
    field = "updated_at" if query.name.endswith("ByUpdate") else "created_at"
    parts = []
    # Whole seconds, and never a shorter span than asked for.
    if start:
        parts.append(f"{field}:>='{_second(start)}'")
    if end:
        parts.append(f"{field}:<'{_second(end + timedelta(microseconds=999_999))}'")
    return " AND ".join(parts) or None


def _second(moment: datetime) -> str:
    if moment.utcoffset() is None:
        raise ValueError("a time needs a time zone")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _examine(answer: Answer) -> _Outcome:
    """What the answer means. Errors come first: data next to an error is not used."""
    if answer.status != 200:
        reason = f"status {answer.status}"
        if answer.status == 401:
            return _Outcome(_Kind.REFUSED, Report(used=0), reason=reason)
        if answer.status == 429:
            # Throttled: the count goes to zero, so that the other processes stop too.
            return _Outcome(_Kind.THROTTLED, Report(used=0, throttled=True), reason=reason, wait=wait_seconds(answer))
        # 402, 403, 404 and 423 mean that the platform closed the shop. A new authorisation would not open it.
        # A redirect means that the shop moved to another name.
        later = answer.status >= 500 or answer.status < 400 or answer.status in (402, 403, 404, 423)
        return _Outcome(_Kind.PLATFORM if later else _Kind.OURS, Report(), reason=reason)
    try:
        content = json.loads(answer.body, parse_float=Decimal)
    except (ValueError, ArithmeticError, RecursionError):  # ArithmeticError: a number too large for Decimal
        content = None
    if not isinstance(content, dict):
        return _Outcome(_Kind.PLATFORM, Report(), reason="the answer is not a JSON object")
    report = _report(content.get("extensions"))
    errors, data = content.get("errors"), content.get("data")
    if not errors:
        if not isinstance(data, dict):
            return _Outcome(_Kind.PLATFORM, report, reason="the answer has no data")
        return _Outcome(_Kind.DATA, report, data)
    codes = {_code(error) for error in errors} if isinstance(errors, list) else {"none"}
    reason = f"refused with {', '.join(sorted(codes))}"
    if "ACCESS_DENIED" in codes:
        return _Outcome(_Kind.REFUSED, report, reason=reason)
    if "MAX_COST_EXCEEDED" in codes:
        reason += ": it costs more than one query may, so it needs smaller pages"
        return _Outcome(_Kind.TOO_EXPENSIVE, Report(used=0, bucket=report.bucket), reason=reason)
    if "THROTTLED" in codes:
        # It did not run, so it used nothing.
        report = Report(report.requested, 0, report.bucket, throttled=True)
        return _Outcome(_Kind.THROTTLED, report, reason=reason)
    if codes <= {"INTERNAL_SERVER_ERROR", "SHOP_INACTIVE", "TIMEOUT"}:
        return _Outcome(_Kind.PLATFORM, report, reason=reason)
    return _Outcome(_Kind.OURS, report, reason=reason)


def _code(error: object) -> str:
    extensions = error.get("extensions") if isinstance(error, dict) else None
    code = extensions.get("code") if isinstance(extensions, dict) else None
    return code if isinstance(code, str) and CODE.fullmatch(code) else "none"


def _report(extensions: object) -> Report:
    cost = extensions.get("cost") if isinstance(extensions, dict) else None
    if not isinstance(cost, dict):
        return Report()
    status = cost.get("throttleStatus")
    bucket = None
    if isinstance(status, dict):
        maximum, available, restore = (
            _number(status.get(name)) for name in ("maximumAvailable", "currentlyAvailable", "restoreRate")
        )
        if maximum and restore and available is not None:
            bucket = Bucket(maximum, min(available, maximum), restore)
    return Report(_number(cost.get("requestedQueryCost")), _number(cost.get("actualQueryCost")), bucket)


def _number(value: object) -> float | None:
    good = isinstance(value, int | Decimal) and not isinstance(value, bool) and 0 <= value <= 1_000_000_000
    return float(value) if good else None
