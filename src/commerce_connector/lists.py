"""The lists of a whole shop for the comparison: for each platform its client and its mapper, page by page.

    lists.pages(tenant, shop, resource, by="creation" or "update", start, end)

A list can be longer than the 25,000 objects that a client reads in one go. It is then cut into spans of time here, and
the caller does not see it. How the cuts are made: docs/adr/0002-webhook-intake-and-reconciliation.md, section 4.
"""

import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID

from commerce_connector import readers, shopify_client, shopify_mapper, woocommerce_client, woocommerce_mapper
from commerce_connector import shopify_queries as shopify
from commerce_connector.comparison import Row
from commerce_connector.mapping import MappingError, Record
from commerce_connector.reader import PermanentError, Reader, ReadRequest, Resource, State
from commerce_connector.shopify_client import ShopifyClient
from commerce_connector.woocommerce_client import WooCommerceClient

CREATION, UPDATE = "creation", "update"
# Older than any object of both platforms. Only used to choose the middle of a span that has no start.
BEGINNING = datetime(2005, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)  # both platforms filter by whole seconds
# ISO 4217 for "no currency". Lists of products name none, and their prices are not used.
NO_CURRENCY = "XXX"

# Without `product.published`: the other topics bring the same changes.
WOOCOMMERCE_TOPICS = tuple(
    f"{resource}.{action}"
    for resource in ("order", "product")
    for action in ("created", "updated", "deleted", "restored")
)
WEBHOOK_MISSING, WEBHOOK_NOT_ACTIVE = "webhook_missing", "webhook_not_active"

Span = tuple[datetime | None, datetime | None]
logger = logging.getLogger("commerce_connector.lists")


@dataclass(frozen=True, repr=False)
class ListPage:
    rows: tuple[Row, ...]
    hidden: bool = False  # the shop counts objects here that it does not show


class Lists(Protocol):
    """What the job needs from a platform."""

    newest_first: bool  # then the first page of a list by update has the newest time
    groups: tuple[tuple[Resource, ...], ...]  # which resources each full list shows; its name is the first one

    def pages(
        self,
        tenant_id: UUID,
        shop_id: UUID,
        resource: Resource,
        by: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Iterator[ListPage]:
        """After a ThrottledError or a TemporaryError, `next()` goes on where it was. No object is lost."""

    def loads_by_time(self, resource: Resource) -> bool:
        """Can the first load read one span of creation times after the other?"""

    def read(self, request: ReadRequest, timeout_seconds: float) -> list[State] | None:
        """The resource by id, and what comes with it at no extra cost. None: it does not exist."""

    def webhook_problems(
        self, tenant_id: UUID, shop_id: UUID, shop_key: str, timeout_seconds: float
    ) -> list[tuple[str, str]] | None:
        """(topic, class) for each webhook that does not work. None: the platform does not show them."""


class _Parts:
    """The pages of one list, however long it is. `split` cuts a span that is too long for one list of the client."""

    def __init__(
        self,
        opened: Callable[[datetime | None, datetime | None], Iterator],
        split: Callable[[Span, list[dict]], list[Span]],
        rows: Callable[[dict], tuple[Row, ...]],
        span: Span,
        limit: int | None = None,
    ) -> None:
        self._opened, self._split, self._rows, self._limit = opened, split, rows, limit
        self._spans = [span]  # what is still to be read, the next one first
        self._listing: Iterator | None = None
        self._records: list[dict] = []  # of the span that is open; only the fields

    def __iter__(self) -> Iterator[ListPage]:
        return self

    def __next__(self) -> ListPage:
        while self._spans:
            if self._listing is None:
                self._listing, self._records = self._opened(*self._spans[0]), []
            try:
                page = next(self._listing)
                if self._limit is not None and not self._records and page.total >= self._limit:
                    # The shop says at once how long the list is, so nothing is read for nothing.
                    raise woocommerce_client.TooManyObjects("the list is too long")
            except (shopify_client.TooManyObjects, woocommerce_client.TooManyObjects):
                self._spans[:1] = self._split(self._spans[0], self._records)
                self._listing = None
                continue
            except StopIteration:
                self._spans.pop(0)
                self._listing = None
                continue
            self._records += [record.fields for record in page.records]
            rows = tuple(row for record in page.records for row in self._rows(record))
            if page.last:
                self._spans.pop(0)
                self._listing = None
            return ListPage(rows, getattr(page, "hidden", False))
        raise StopIteration


def _middle(span: Span) -> datetime:
    """The middle of a span on whole seconds. An open end is the time of now, by our clock: only a place to cut."""
    start, end = span[0] or BEGINNING, span[1] or datetime.now(UTC)
    middle = (start + (end - start) / 2).replace(microsecond=0)
    if not start + SECOND <= middle < end:
        raise PermanentError("too many objects have the same time, so their list cannot be split")
    return middle


def _or_problem(resource: Resource, source_id: Callable[[], str], build: Callable[[], Row]) -> Row:
    """One object that cannot be mapped must not end the list. An object without an id must."""
    try:
        return build()
    except MappingError as error:
        return Row(resource, source_id(), problem=str(error))


class ShopifyLists:
    newest_first = True
    groups = ((Resource.ORDER,), (Resource.PRODUCT,), (Resource.STOCK,))
    QUERIES = {
        (Resource.ORDER, CREATION): shopify.ORDERS_BY_CREATION,
        (Resource.ORDER, UPDATE): shopify.ORDERS_BY_UPDATE,
        (Resource.PRODUCT, CREATION): shopify.PRODUCTS_BY_CREATION,
        (Resource.PRODUCT, UPDATE): shopify.PRODUCTS_BY_UPDATE,
        (Resource.STOCK, CREATION): shopify.STOCK_BY_CREATION,
    }

    def __init__(self, client: ShopifyClient, reader: Reader) -> None:
        self.client, self.reader = client, reader

    def pages(self, tenant_id, shop_id, resource, by, start=None, end=None) -> Iterator[ListPage]:
        query = self.QUERIES[resource, by]
        column = "updatedAt" if by == UPDATE else "createdAt"

        def opened(start: datetime | None, end: datetime | None) -> Iterator:
            return self.client.listing(tenant_id, shop_id, query, start, end)

        def split(span: Span, records: list[dict]) -> list[Span]:
            times = sorted(shopify_mapper.time_of(fields, column) for fields in records)
            if not times:
                raise PermanentError("a list without any object cannot be too long")
            # Items of stock have no sort key, so all that is known about them is where most of them are. For the other
            # lists the newest come first: all down to the last one were received, and the rest is older.
            if resource is Resource.STOCK:
                cuts = [at for at in times if (not span[0] or at > span[0]) and (not span[1] or at < span[1])]
            else:
                cuts = [times[0] + SECOND] if not span[1] or times[0] + SECOND < span[1] else []
            if not cuts:
                raise PermanentError("too many objects have the same time, so their list cannot be split")
            cut = cuts[len(cuts) // 2]
            older = (span[0], cut)
            return [(cut, span[1]), older] if resource is Resource.STOCK else [older]

        return _Parts(opened, split, lambda record: (self._row(resource, record),), (start, end))

    @staticmethod
    def _row(resource: Resource, record: Record) -> Row:
        def build() -> Row:
            if resource is Resource.STOCK and not record.complete:
                return Row(resource, shopify_mapper.id_of(resource, record), look_inside=True)
            state = shopify_mapper.to_model(resource, replace(record, currency=NO_CURRENCY))
            return Row.of(state, children=resource is Resource.STOCK)

        return _or_problem(resource, lambda: shopify_mapper.id_of(resource, record), build)

    def loads_by_time(self, resource: Resource) -> bool:
        return True

    def read(self, request: ReadRequest, timeout_seconds: float) -> list[State] | None:
        state = self.reader.read(request, timeout_seconds)
        return None if state is None else [state]

    def webhook_problems(self, tenant_id, shop_id, shop_key, timeout_seconds) -> None:
        # Subscriptions of the app file are not in the API:
        # https://shopify.dev/docs/api/admin-graphql/latest/queries/webhookSubscriptions
        return None


class WooCommerceLists:
    """A row of a product also has its stock, so both are compared together. The variations are in no list that every
    release has (`/variations` came with 10.3), so a product with variations is read by id."""

    newest_first = False
    groups = ((Resource.ORDER,), (Resource.PRODUCT, Resource.STOCK))
    QUERIES = {
        (Resource.ORDER, CREATION): woocommerce_client.ORDERS_BY_CREATION,
        (Resource.ORDER, UPDATE): woocommerce_client.ORDERS_BY_UPDATE,
        (Resource.PRODUCT, CREATION): woocommerce_client.PRODUCTS_BY_CREATION,
        (Resource.PRODUCT, UPDATE): woocommerce_client.PRODUCTS_BY_UPDATE,
    }

    def __init__(self, client: WooCommerceClient, reader: Reader) -> None:
        self.client, self.reader = client, reader

    def pages(self, tenant_id, shop_id, resource, by, start=None, end=None) -> Iterator[ListPage]:
        query = self.QUERIES[resource, by]

        def opened(start: datetime | None, end: datetime | None) -> Iterator:
            return self.client.listing(tenant_id, shop_id, query, start, end)

        def split(span: Span, _records: list[dict]) -> list[Span]:
            # The rows come by id, and an id says nothing about a time. The older half comes first: an object that
            # changes during a list by update then moves to a part that is still in front of us.
            middle = _middle(span)
            return [(span[0], middle), (middle, span[1])]

        return _Parts(opened, split, lambda record: self._row(resource, record), (start, end), self._limit())

    @staticmethod
    def _limit() -> int:
        return woocommerce_client.MAX_OBJECTS

    @staticmethod
    def _row(resource: Resource, record: Record) -> tuple[Row, ...]:
        def source_id() -> str:
            return str(record.fields["id"])  # the client has checked it

        if resource is Resource.ORDER:
            order = _or_problem(resource, source_id, lambda: Row.of(woocommerce_mapper.order(record)))
            return (order,)
        known = replace(record, currency=NO_CURRENCY)
        product = _or_problem(resource, source_id, lambda: Row.of(woocommerce_mapper.product(known), children=False))
        if not record.complete:
            return (replace(product, look_inside=True),)
        return product, _or_problem(Resource.STOCK, source_id, lambda: Row.of(woocommerce_mapper.stock(known)))

    def loads_by_time(self, resource: Resource) -> bool:
        # The local time of a draft moves with each save, so a slice that was loaded says nothing about it.
        return resource is Resource.ORDER

    def read(self, request: ReadRequest, timeout_seconds: float) -> list[State] | None:
        if request.resource is not Resource.PRODUCT:
            state = self.reader.read(request, timeout_seconds)
            return None if state is None else [state]
        record = self.client.read(request, timeout_seconds)
        return None if record is None else [woocommerce_mapper.product(record), *woocommerce_mapper.stocks(record)]

    def webhook_problems(self, tenant_id, shop_id, shop_key, timeout_seconds) -> list[tuple[str, str]]:
        def is_ours(address: str) -> bool:
            try:
                parts = urlsplit(address)
            except ValueError:
                return False
            # The connector does not know its own public name, so only the path is compared.
            return parts.scheme == "https" and parts.path.endswith(f"/webhooks/woocommerce/{shop_key}")

        found = self.client.webhooks(tenant_id, shop_id, timeout_seconds)
        ours = [(webhook.topic, webhook.status) for webhook in found if is_ours(webhook.address.reveal())]
        problems = []
        for topic in WOOCOMMERCE_TOPICS:
            states = [status for name, status in ours if name == topic]
            if "active" not in states:
                problems.append((topic, WEBHOOK_NOT_ACTIVE if states else WEBHOOK_MISSING))
        return problems


def from_readers(found: Mapping[str, Reader]) -> dict[str, Lists]:
    """The same clients as the worker uses (`readers.from_environment`)."""
    kinds = {"shopify": ShopifyLists, "woocommerce": WooCommerceLists}
    return {name: kinds[name](reader.client, reader) for name, reader in found.items()}


def from_environment(http=None, dbname: str | None = None) -> dict[str, Lists]:
    return from_readers(readers.from_environment(http, dbname).readers)
