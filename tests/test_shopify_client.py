"""The Shopify client against a real Postgres and a fake Shopify over TLS that counts its own points."""

import re
import signal
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase, mock
from uuid import UUID

from commerce_connector import db, shopify_client, shopify_queries
from commerce_connector.budget import QUERY_LIMIT, CostBudget
from commerce_connector.platform_http import Answer
from commerce_connector.reader import (
    AccessError,
    PermanentError,
    ReadError,
    ReadRequest,
    Resource,
    SetupError,
    ShopNotActiveError,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.shopify_client import API_VERSION, Settings, ShopifyClient, TooManyObjects
from commerce_connector.shopify_queries import BY_ID, LISTINGS
from commerce_connector.worker import Settings as WorkerSettings
from commerce_connector.worker import Worker
from fake_reader import order as model_order
from fake_shopify import Bucket
from graphql_text import highest_cost, parse
from shopify_data import TITLE, item, order, product
from token_support import TokenTest

ACME, EXAMPLE = "acme.myshopify.com", "example-co.myshopify.com"
ORDER, PRODUCT, STOCK = Resource.ORDER, Resource.PRODUCT, Resource.STOCK
QUERIES = (*BY_ID.values(), *LISTINGS)


def error_with(*codes: str | None, data: object = None) -> Callable[[dict, dict], None]:
    """Change an answer into one with these errors. With `data` it also keeps, or gets, some data."""

    def change(content: dict, _headers: dict) -> None:
        content["errors"] = [
            {"message": "MARKER text"} | ({"extensions": {"code": code}} if code else {}) for code in codes
        ]
        content["data"] = data

    return change


class ClientTest(TokenTest):
    def setUp(self) -> None:
        super().setUp()
        self.shop = self.connected("acme")
        self.client = self.new_client()
        self.addCleanup(lambda: self.assertNotIn(TITLE, self.log.getvalue()))
        self.fake.store(ACME).objects = {"orders": [order()], "products": [product()], "inventoryItems": [item()]}

    def new_client(self, **settings) -> ShopifyClient:
        return ShopifyClient(self.new_provider(), CostBudget(dbname=self.dbname), settings=Settings(**settings))

    def add_example(self) -> UUID:
        shop = self.connected("example-co")
        self.fake.store(EXAMPLE).objects["orders"] = [order()]
        return shop

    def request(self, resource: Resource = ORDER, number: int | str = 1001, shop: UUID | None = None) -> ReadRequest:
        return ReadRequest(self.acme, shop or self.shop, "shopify", resource, str(number))

    def read(self, resource: Resource = ORDER, number: int | str = 1001, shop: UUID | None = None, timeout: float = 30):
        return self.client.read(self.request(resource, number, shop), timeout)

    def many_points(self) -> None:
        """A large plan, for tests where the budget is not the subject."""
        self.fake.store(ACME).bucket = Bucket(100_000, 1000)

    def warm_up(self, shop: UUID | None = None) -> None:
        """One read, so that the cost of the query and the bucket are known."""
        self.read(shop=shop)
        self.fake.queries.clear()

    def drain(self, name: str = ACME, level: float = 0, restore: float = 10) -> None:
        """The platform and our count agree that only `level` points are left."""
        bucket = self.fake.store(name).bucket
        bucket.now()
        bucket.level, bucket.restore = level, restore
        self.as_tenant(
            self.acme,
            """
            update rate_budget set available = %s, restore_per_second = %s, measured_at = clock_timestamp()
            where shop_id = (select id from shop where shop_key = %s)
            """,
            (level, restore, name),
        )

    def worker(self, client: ShopifyClient | None = None) -> Worker:
        client = client or self.client

        class Reader:
            """What issue #7 will do, without a mapper."""

            def read(self, request, timeout_seconds):
                return None if client.read(request, timeout_seconds) is None else model_order(request.source_id)

        return Worker(Reader(), WorkerSettings(backoff_base=0.001), self.dbname)

    def events(self, shop: UUID, columns: str = "status, attempts, waits") -> list[tuple]:
        return self.as_tenant(self.acme, f"select {columns} from raw_event where shop_id = %s order by id", (shop,))


class ReadTest(ClientTest):
    def test_order(self) -> None:
        found = self.read()
        self.assertEqual((found.fields["name"], found.complete, found.currency), ("#1001", True, None))
        self.assertEqual(found.fields["totalPriceSet"]["shopMoney"], {"amount": "24.68", "currencyCode": "USD"})
        self.assertEqual([line["title"] for line in found.children], [TITLE, TITLE])
        self.assertNotIn("lineItems", found.fields)
        self.assertNotIn(TITLE, repr(found))
        (asked,) = self.fake.queries
        self.assertEqual(asked.path, f"/admin/api/{API_VERSION}/graphql.json")

    def test_product_and_stock(self) -> None:
        found = self.read(PRODUCT, 501)
        self.assertEqual((found.currency, len(found.children)), ("USD", 2))
        self.assertEqual(found.children[0]["price"], "12.34")
        found = self.read(STOCK, 701)
        self.assertEqual([level["quantities"][0]["quantity"] for level in found.children], [7, 7])

    def test_what_does_not_exist_is_none(self) -> None:
        for resource in Resource:
            with self.subTest(resource=resource):
                self.assertIsNone(self.read(resource, 999))

    def test_children_on_several_pages(self) -> None:
        self.many_points()
        store = self.fake.store(ACME)
        store.objects = {
            "orders": [order(lines=120)],
            "products": [product(variants=250)],
            "inventoryItems": [item(levels=51)],
        }
        for resource, number, count, pages in ((ORDER, 1001, 120, 3), (PRODUCT, 501, 250, 3), (STOCK, 701, 51, 2)):
            with self.subTest(resource=resource):
                self.fake.queries.clear()
                found = self.read(resource, number)
                self.assertEqual((len(found.children), found.complete), (count, True))
                self.assertEqual(len({child["id"] for child in found.children}), count)
                self.assertEqual(len(self.fake.queries), pages)

    def test_resource_that_changes_between_two_pages(self) -> None:
        store = self.fake.store(ACME)
        store.objects["orders"] = [order(lines=60)]
        changed = lambda *_: store.objects.update(orders=[order(lines=59, minutes=1)])  # noqa: E731
        self.fake.query_faults = [changed]
        self.fails(TemporaryError, self.read, "changed during the read")
        self.fake.query_faults = [lambda *_: store.objects.update(orders=[])]
        self.fails(TemporaryError, self.read, "not the resource")
        self.assertIsNone(self.read())

    def test_id_that_is_no_number_is_never_sent(self) -> None:
        for number in ("", "1001) { x }", "gid://shopify/Order/1", "１", "1\n"):
            with self.subTest(number=number):
                self.fails(PermanentError, lambda number=number: self.read(number=number))
        wrong = ReadRequest(self.acme, self.shop, "woocommerce", ORDER, "1001")
        self.fails(SetupError, lambda: self.client.read(wrong, 30))
        self.assertEqual(self.fake.queries, [])

    def test_answer_for_another_resource_is_refused(self) -> None:
        def other(content, _headers) -> None:
            content["data"]["order"]["id"] = "gid://shopify/Order/1002"

        self.fake.query_faults = [other, lambda content, _: content.update(data={})]
        self.fails(TemporaryError, self.read, "not the resource")
        self.fails(TemporaryError, self.read, "does not have the field")

    def test_read_ends_in_time(self) -> None:
        self.warm_up()
        self.fake.hold_query = lambda _: time.sleep(8)
        started = time.monotonic()
        self.client = self.new_client(save=3, least=3)
        self.fails(TemporaryError, lambda: self.read(timeout=7), "no answer")
        self.assertLess(time.monotonic() - started, 7)
        self.fails(TemporaryError, lambda: self.read(timeout=5), "no time is left")

    def test_settings_that_cannot_work_are_refused(self) -> None:
        for wrong in ({"request": 0}, {"patience": -1}, {"linger": 0}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                Settings(**wrong)
        with self.assertRaisesRegex(ValueError, "deadline of the budget"):
            self.new_client(save=1)


class ErrorTest(ClientTest):
    """An error inside an HTTP 200 is never 'no data', whatever the data next to it looks like."""

    def test_access_error_is_a_connection_fault(self) -> None:
        event = self.add_event(self.acme, self.shop, "D1")
        self.as_tenant(self.acme, "update raw_event set topic = 'orders/delete' where id = %s", (event,))
        self.add_order(self.acme, self.shop, "1001")
        self.fake.store(ACME).denied = {"order"}  # the answer holds "order": null
        self.worker().step()
        self.assertEqual(self.shop_status(), "authorize_again")
        found = self.events(self.shop, "status, attempts, outcome, error_class")
        self.assertEqual(found, [("pending", 0, None, "access")])
        self.assertEqual(self.as_tenant(self.acme, "select gone_at from shop_order"), [(None,)])
        # One new token was tried, because it could have had the scope.
        self.assertEqual((self.fake.grants(), len(self.fake.queries)), (["refresh_token"], 2))

    def shop_status(self) -> str:
        return self.as_tenant(self.acme, "select status from shop where id = %s", (self.shop,))[0][0]

    def test_access_error_is_raised_for_every_resource_and_for_lists(self) -> None:
        self.fake.store(ACME).denied = {"order", "product", "inventoryItem", "orders"}
        for act in (
            *(lambda resource=resource: self.read(resource, 1) for resource in Resource),
            lambda: next(self.client.listing(self.acme, self.shop, shopify_queries.ORDERS_BY_UPDATE)),
        ):
            self.fails(AccessError, act)
            self.provider.authorize_with_code(self.acme, self.shop, self.fake.new_code(ACME))

    def test_new_token_with_the_missing_scope_goes_on(self) -> None:
        self.fake.query_faults = [error_with("ACCESS_DENIED", data={"order": None})]
        self.assertEqual(self.read().fields["name"], "#1001")
        self.assertEqual(self.fake.grants(), ["refresh_token"])

    def test_errors_win_over_data(self) -> None:
        empty = {"order": None}
        cases = [
            (("INTERNAL_SERVER_ERROR",), TemporaryError),
            (("SHOP_INACTIVE",), TemporaryError),
            (("undefinedField",), SetupError),
            ((None,), SetupError),
            (("INTERNAL_SERVER_ERROR", "undefinedField"), SetupError),
            (("THROTTLED",), ThrottledError),
            (("MAX_COST_EXCEEDED",), PermanentError),
        ]
        for codes, kind in cases:
            for data in (None, empty, {"order": {"id": "gid://shopify/Order/1001"}}):
                with self.subTest(codes=codes, data=data):
                    self.fake.query_faults = [error_with(*codes, data=data)]
                    self.fails(kind, self.read)
                    self.as_tenant(self.acme, "update rate_budget set available = maximum")

    def test_answers_that_cannot_be_used(self) -> None:
        def cases():
            yield lambda content, _: content.update(errors="MARKER text", data=None), SetupError
            yield lambda content, _: content.update(errors={"base": "MARKER text"}), SetupError
            yield lambda content, _: content.update(data=None), TemporaryError
            yield lambda content, _: content.pop("data"), TemporaryError
            yield lambda content, _: content["data"]["order"].pop("lineItems"), TemporaryError
            yield lambda content, _: content["data"]["order"]["lineItems"].update(nodes=None), TemporaryError
            yield lambda content, _: content["data"]["order"]["lineItems"].update(pageInfo={}), TemporaryError
            yield "cut", TemporaryError
            yield "lost", TemporaryError
            yield from ((status, TemporaryError) for status in (302, 402, 403, 404, 423, 500, 502, 503, 504))
            yield from ((status, SetupError) for status in (400, 406, 422, 430))
            yield 429, ThrottledError

        for fault, kind in cases():
            with self.subTest(fault=fault):
                self.fake.query_faults = [fault]
                self.fails(kind, self.read)
                self.as_tenant(self.acme, "delete from rate_reservation")
                self.as_tenant(self.acme, "update rate_budget set available = maximum")
        self.assertEqual(self.fake.grants(), [])

    def test_body_that_is_no_json_object(self) -> None:
        for body in (b"", b"[]", b"null", b"{", b"\xff", b"[" * 100_000, b'{"data": 1e99999999999999999999}'):
            answer = Answer(200, {}, body)
            self.assertIs(shopify_client._examine(answer).kind, shopify_client._Kind.PLATFORM)

    def test_empty_list_of_errors_is_no_error(self) -> None:
        self.fake.query_faults = [lambda content, _: content.update(errors=[])]
        self.assertIsNotNone(self.read())

    def test_query_that_is_too_expensive_fails_at_once(self) -> None:
        self.add_event(self.acme, self.shop, "D1")
        self.fake.costs["OrderById"] = (1001, 0)
        self.worker().step()
        self.assertEqual(self.events(self.shop, "status, attempts, error_class"), [("dead", 1, "permanent")])
        self.assertEqual(len(self.fake.queries), 1)
        message = "OrderById: refused with MAX_COST_EXCEEDED: it costs more than one query may"
        self.assertIn(message, self.log.getvalue())

    def test_unknown_code_is_logged_but_no_message(self) -> None:
        self.fake.query_faults = [error_with("argumentLiteralsIncompatible", "not a code: MARKER")]
        self.fails(SetupError, self.read, "argumentLiteralsIncompatible, none")


class TokenRefusalTest(ClientTest):
    def refuse(self) -> None:
        self.fake.store(ACME).refused.add(self.fake.newest(ACME)["access_token"])

    def test_refused_token_is_replaced_once(self) -> None:
        self.refuse()
        self.assertIsNotNone(self.read())
        self.assertEqual((self.fake.grants(), len(self.fake.queries)), (["refresh_token"], 2))

    def test_second_refusal_is_final(self) -> None:
        self.fake.query_faults = [401, 401]
        self.fails(AccessError, self.read)
        self.assertEqual((self.fake.grants(), len(self.fake.queries)), (["refresh_token"], 2))
        self.fails(AccessError, self.read)
        self.assertEqual(len(self.fake.queries), 2)

    def test_long_read_can_ask_for_a_replacement_again(self) -> None:
        """The replacement itself gets old while the read goes on. Its refusal is not the end of the shop."""
        self.fake.store(ACME).objects["orders"] = [order(lines=120)]
        self.refuse()

        def an_hour_later(*_: object) -> None:
            self.use_up(self.shop)
            self.refuse()

        # The first token is refused. The second one reads page 1 and then its hour is over.
        self.fake.query_faults = [None, an_hour_later]
        self.assertEqual(len(self.read().children), 120)
        self.assertEqual(self.fake.grants(), ["refresh_token"] * 2)
        self.assertEqual(len({query.token for query in self.fake.queries}), 3)
        self.assertEqual(self.as_tenant(self.acme, "select status from shop"), [("active",)])

    def test_long_list_goes_on_with_a_new_token(self) -> None:
        self.many_points()
        self.fake.store(ACME).objects["orders"] = [order(number) for number in range(1000, 1250)]
        listing = self.client.listing(self.acme, self.shop, shopify_queries.ORDERS_BY_CREATION)
        count = len(next(listing).records)
        for _ in range(2):
            self.use_up(self.shop)
            self.refuse()
            count += len(next(listing).records)
        self.assertEqual((count, self.fake.grants()), (250, ["refresh_token"] * 2))

    def test_refusals_have_an_end_even_if_every_token_is_new(self) -> None:
        self.fake.query_faults = [401] * 20
        self.fake.life = 1  # each token is old when it comes, so no refusal is final for the provider
        self.fake.hold = lambda: time.sleep(1.2)
        self.fails(TemporaryError, self.read, "several new credentials")
        self.assertEqual(len(self.fake.queries), 4)

    def test_paused_shop_gets_no_request(self) -> None:
        self.many_points()
        self.fake.store(ACME).objects["orders"] = [order(number) for number in range(1000, 1250)]
        listing = self.client.listing(self.acme, self.shop, shopify_queries.ORDERS_BY_CREATION)
        next(listing)
        self.as_tenant(self.acme, "update shop set status = 'paused'")
        self.fails(ShopNotActiveError, lambda: next(listing))
        self.assertEqual(len(self.fake.queries), 1)


class VersionTest(ClientTest):
    def alerts(self) -> list[str]:
        return [line for line in self.log.getvalue().splitlines() if line.startswith("ALERT")]

    def test_other_version_raises_an_alert(self) -> None:
        def fall_forward(_content, headers) -> None:
            headers["X_Shopify_API_Version"] = "2027-01"

        self.read()
        self.assertEqual(self.alerts(), [])
        self.fake.query_faults = [fall_forward] * 3
        self.assertIsNotNone(self.read())  # the data is still used
        (alert,) = self.alerts()
        self.assertIn(f"ALERT shop {self.shop}: Shopify answered with 2027-01 instead of {API_VERSION}", alert)
        # Once per shop and version, or a busy shop would fill the log.
        self.read()
        self.assertEqual(len(self.alerts()), 1)
        self.read(shop=self.add_example())
        self.assertEqual(len(self.alerts()), 2)

    def test_missing_or_strange_version_raises_an_alert(self) -> None:
        self.fake.query_faults = [
            lambda _, headers: headers.pop("X_Shopify_API_Version"),
            lambda _, headers: headers.update(X_Shopify_API_Version="MARKER of somebody, much too long"),
        ]
        self.read(), self.read()
        self.assertRegex("\n".join(self.alerts()), "with no version instead.*\n.*with an unreadable version instead")

    def test_error_page_without_a_version_is_no_alert(self) -> None:
        self.fake.query_faults = [503]
        self.fails(TemporaryError, self.read)
        self.assertEqual(self.alerts(), [])

    def test_version_is_written_in_one_place(self) -> None:
        source = Path(shopify_client.__file__).parent
        lines = [
            line
            for file in source.rglob("*.py")
            for line in file.read_text(encoding="utf-8").splitlines()
            if re.search(r"""=.*["'/]20\d\d-(01|04|07|10)["'/]""", line)
        ]
        self.assertEqual(lines, [f'API_VERSION = "{API_VERSION}"'])


class ThrottleTest(ClientTest):
    def test_throttle_is_retried_after_the_time_that_the_budget_needs(self) -> None:
        self.fake.costs["OrderById"] = (300, 50)
        self.warm_up()
        # Somebody else used the bucket, so our count is far too high.
        bucket = self.fake.store(ACME).bucket
        bucket.level, bucket.restore, bucket.at = 0, 20, time.monotonic()
        self.add_event(self.acme, self.shop, "D1")
        worker = self.worker()
        before = self.app.execute("select clock_timestamp()").fetchone()[0]
        worker.step()
        self.assertEqual((bucket.throttled, self.fake.asked()), (1, ["OrderById"]))
        self.assertEqual(self.events(self.shop), [("pending", 0, 1)])
        ((next_try,),) = self.events(self.shop, "next_attempt_at")
        # 300 points and the spare 100, at 20 points a second. The worker adds up to a quarter.
        self.assertGreater((next_try - before).total_seconds(), 18)
        self.assertLess((next_try - before).total_seconds(), 35)
        # After that time the platform has the points, and the same event succeeds.
        self.drain(level=400, restore=20)
        self.as_tenant(self.acme, "update raw_event set next_attempt_at = now() - interval '1 minute'")
        worker.step()
        self.assertEqual((self.events(self.shop), bucket.throttled), ([("done", 1, 1)], 1))

    def test_throttle_without_numbers_and_429(self) -> None:
        self.fake.costs["OrderById"] = (300, 50)
        self.warm_up()
        self.fake.store(ACME).bucket.silent = True
        self.fake.query_faults = ["throttle"]
        # Nothing is known, so the bucket counts as empty.
        self.assertAlmostEqual(self.fails(ThrottledError, self.read).wait_seconds, 4, delta=0.5)
        self.as_tenant(self.acme, "update rate_budget set available = maximum")
        self.fake.query_faults = [429]
        self.assertEqual(self.fails(ThrottledError, self.read).wait_seconds, 10)

    def test_429_stops_the_other_processes_too(self) -> None:
        self.fake.costs["OrderById"] = (300, 10)
        self.warm_up()
        self.fake.query_faults = [429]
        self.fails(ThrottledError, self.read)
        other = self.new_client()
        self.fails(ThrottledError, lambda: other.read(self.request(), 30))
        self.assertEqual(len(self.fake.queries), 1)

    def test_wait_must_fit_the_time_that_is_left(self) -> None:
        """A long patience does not help if the read must end before the points are there."""
        self.fake.costs["OrderById"] = (300, 10)
        self.fake.store(ACME).objects["orders"] = [order(lines=60)]
        self.warm_up()
        self.client = self.new_client(patience=1000)
        # Enough for the first page. The second one is some points short, and they need about 50 s.
        self.drain(level=405, restore=0.1)
        with mock.patch.object(shopify_client.time, "sleep") as sleep:
            self.assertGreater(self.fails(ThrottledError, self.read).wait_seconds, 30)
        sleep.assert_not_called()
        self.assertEqual(len(self.fake.queries), 1)

    def test_throttle_is_never_answered_at_once(self) -> None:
        """Even if the numbers say that there is enough."""
        self.warm_up()
        self.fake.query_faults = ["throttle"]
        self.assertGreaterEqual(self.fails(ThrottledError, self.read).wait_seconds, 1)
        self.assertEqual(len(self.fake.queries), 1)

    def test_read_that_has_begun_waits_a_little(self) -> None:
        self.fake.store(ACME).objects["orders"] = [order(lines=60)]
        self.warm_up()
        times = []
        self.fake.hold_query = lambda _: times.append(time.monotonic())
        self.fake.query_faults = [None, "throttle"]
        self.assertEqual(len(self.read().children), 60)
        self.assertEqual(len(self.fake.queries), 3)
        self.assertGreaterEqual(times[1] - times[0], 1)

    def test_patience_of_a_read_has_an_end(self) -> None:
        self.fake.store(ACME).objects["orders"] = [order(lines=60)]
        self.warm_up()
        self.client = self.new_client(patience=2.5)
        self.fake.query_faults = [None] + ["throttle"] * 9
        with mock.patch.object(shopify_client.time, "sleep") as sleep:
            self.fails(ThrottledError, self.read)
        self.assertEqual([round(call.args[0]) for call in sleep.call_args_list], [1, 1])

    def test_wait_for_the_budget_gives_the_try_back(self) -> None:
        self.warm_up()
        self.drain(restore=1)
        self.add_event(self.acme, self.shop, "D1")
        self.worker().step()
        # Nothing was sent: our own count was enough to know.
        self.assertEqual((self.fake.queries, self.events(self.shop)), ([], [("pending", 0, 1)]))

    def test_wait_holds_no_transaction_and_no_lock(self) -> None:
        self.fake.store(ACME).objects["orders"] = [order(lines=60)]
        self.warm_up()
        seen = []

        def look(_seconds: float) -> None:
            with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
                query = """
                    select count(*) from pg_stat_activity
                    where datname = %s and xact_start is not null and pid <> pg_backend_pid()
                """
                seen.append(admin.execute(query, (self.dbname,)).fetchone()[0])

        self.fake.query_faults = [None, "throttle"]
        with mock.patch.object(shopify_client.time, "sleep", look):
            self.read()
        self.assertEqual(seen, [0])


class DoubtfulAnswerTest(ClientTest):
    """What the budget counts if an answer is missing or says nothing about its cost."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.costs["OrderById"] = (300, 10)
        self.warm_up()

    def test_request_without_an_answer_stays_reserved(self) -> None:
        for fault in ("lost", "cut"):
            with self.subTest(fault=fault):
                self.as_tenant(self.acme, "delete from rate_reservation")
                self.drain(level=650, restore=0.01)
                self.fake.query_faults, sent = [fault], len(self.fake.queries)
                self.fails(TemporaryError, self.read, "no answer")
                self.assertEqual(self.as_tenant(self.acme, "select cost::int from rate_reservation"), [(300,)])
                # 650 less 300 is not enough for another 300 and the spare.
                self.fails(ThrottledError, lambda: self.new_client().read(self.request(), 30))
                self.assertEqual(len(self.fake.queries), sent + 1)

    def test_reservation_lasts_as_long_as_the_platform_may_work(self) -> None:
        settings = self.client.settings
        hold = timedelta(seconds=settings.request + settings.linger)
        before = self.app.execute("select clock_timestamp()").fetchone()[0]
        self.fake.query_faults = ["cut"]
        self.fails(TemporaryError, lambda: self.read(timeout=300), "no answer")
        after = self.app.execute("select clock_timestamp()").fetchone()[0]
        ((ends,),) = self.as_tenant(self.acme, "select expires_at from rate_reservation")
        self.assertGreaterEqual(ends, before + hold)
        self.assertLessEqual(ends, after + hold)

    def test_error_status_without_numbers_uses_the_whole_cost(self) -> None:
        for status, kind in ((500, TemporaryError), (404, TemporaryError), (400, SetupError)):
            with self.subTest(status=status):
                self.drain(level=1000, restore=0.01)
                self.fake.query_faults = [status]
                self.fails(kind, self.read)
                found = self.as_tenant(self.acme, "select round(available)::int from rate_budget")
                self.assertEqual(found, [(700,)])
                self.assertEqual(self.as_tenant(self.acme, "select count(*) from rate_reservation"), [(0,)])


class TwoShopsTest(ClientTest):
    def test_busy_shop_does_not_slow_another_one_down(self) -> None:
        example = self.add_example()
        self.fake.costs["OrderById"] = (300, 10)
        self.warm_up()
        self.warm_up(example)
        # The points come back within the time of one read, so a worker could wait for them. It must not.
        self.drain(restore=27)
        for number in range(5):
            self.add_event(self.acme, self.shop, f"A{number}")
            self.add_event(self.acme, example, f"E{number}")
        worker = self.worker()
        with mock.patch.object(shopify_client.time, "sleep") as sleep:
            self.assertEqual([worker.step() for _ in range(10)], [True] * 10)
        sleep.assert_not_called()
        self.assertEqual(self.events(example), [("done", 1, 0)] * 5)
        self.assertEqual(self.events(self.shop), [("pending", 0, 1)] * 5)
        self.assertEqual(self.fake.asked(ACME), [])

    def test_frozen_holder_of_one_budget_does_not_stop_the_other_shop(self) -> None:
        example = self.add_example()
        self.warm_up()
        self.warm_up(example)
        with db.tenant_transaction(self.app, self.acme):
            self.app.execute("select 1 from rate_budget where shop_id = %s for update", (self.shop,))
            self.assertIsNotNone(self.read(shop=example))
            self.fails(TemporaryError, self.read, "budget")

    def start_reads(self, shop: UUID, reads: int):
        where = (str(self.fake.port), self.fake.authority, str(self.acme), str(shop))
        return self.start_script("shopify_process.py", *where, str(reads))

    def test_processes_share_one_budget(self) -> None:
        """What another process used and reserved is known here, before anything is sent."""
        self.fake.costs["OrderById"] = (300, 300)
        # Three reads leave 390 points. The next one needs 300, and 100 stay spare.
        self.fake.store(ACME).bucket = Bucket(1290, 0.01)
        process = self.start_reads(self.shop, 3)
        self.go(process)
        self.assertEqual(self.read_line(process, "finished"), "finished 3 0")
        self.assertEqual(len(self.fake.queries), 3)
        wait = self.fails(ThrottledError, self.read).wait_seconds
        self.assertEqual(len(self.fake.queries), 3)
        self.assertGreater(wait, 60)

    def test_request_of_another_process_on_its_way_counts(self) -> None:
        self.fake.costs["OrderById"] = (300, 10)
        self.warm_up()
        self.fake.store(ACME).bucket.maximum = 2000
        self.drain(level=650, restore=0.01)
        running, release = [], []

        def hold(_shop: str) -> None:
            running.append(1)
            self.wait_for(lambda: release, 20)

        self.fake.hold_query = hold
        process = self.start_reads(self.shop, 1)
        self.go(process)
        self.wait_for(lambda: running)
        # 650 are there, 300 are on their way, 300 and the spare do not fit.
        self.fails(ThrottledError, self.read)
        release.append(1)
        self.read_line(process, "finished 1")
        self.assertIsNotNone(self.read())
        self.assertEqual(self.fake.store(ACME).bucket.throttled, 0)

    def test_two_processes_per_shop_never_ask_for_more_than_the_budget(self) -> None:
        example = self.add_example()
        # With such a cost two processes that do not know about each other soon ask for too much.
        self.fake.costs["OrderById"] = (600, 550)
        for name, shop in ((ACME, self.shop), (EXAMPLE, example)):
            self.fake.store(name).bucket = Bucket(2000, 300)
            # Without a known cost the second process would only start after the first one.
            self.warm_up(shop)
        self.fake.hold_query = lambda _: time.sleep(0.3)  # long enough that the requests overlap
        busy = [self.start_reads(self.shop, 4) for _ in range(2)]
        calm = [self.start_reads(example, 1) for _ in range(2)]
        self.go(*busy, *calm)
        for process in calm:
            self.read_line(process, "finished 1 0", 60)
        for process in busy:
            self.read_line(process, "finished 4", 60)
        self.assertEqual([self.fake.store(name).bucket.throttled for name in (ACME, EXAMPLE)], [0, 0])
        self.assertEqual((len(self.fake.asked(ACME)), len(self.fake.asked(EXAMPLE))), (8, 2))

    def test_process_that_is_killed_during_a_request(self) -> None:
        self.fake.costs["OrderById"] = (300, 10)
        self.warm_up()
        self.drain(level=650, restore=0.01)
        running, release = [], []

        def hold(_shop: str) -> None:
            running.append(1)
            self.wait_for(lambda: release, 20)

        self.fake.hold_query = hold
        process = self.start_reads(self.shop, 1)
        self.go(process)
        self.wait_for(lambda: running)
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        self.addCleanup(release.append, 1)
        self.fails(ThrottledError, self.read)
        release.append(1)
        rows = self.as_tenant(self.acme, "select cost::int, expires_at - now() from rate_reservation")
        self.assertEqual([cost for cost, _ in rows], [300])
        self.assertLess(rows[0][1], timedelta(seconds=36))
        # The time passes. The 300 count as used until the next answer shows that it was only 10.
        self.as_tenant(self.acme, "update rate_reservation set expires_at = now() - interval '1 second'")
        self.fails(ThrottledError, self.read)
        self.assertEqual(self.as_tenant(self.acme, "select round(available)::int from rate_budget"), [(350,)])
        self.as_tenant(self.acme, "update rate_budget set available = 400")
        self.assertIsNotNone(self.read())
        self.assertEqual(self.as_tenant(self.acme, "select round(available)::int from rate_budget"), [(630,)])


class ListingTest(ClientTest):
    def listing(self, query=shopify_queries.ORDERS_BY_UPDATE, **more):
        return self.client.listing(self.acme, self.shop, query, **more)

    def test_all_pages_newest_first(self) -> None:
        self.many_points()
        self.fake.store(ACME).objects["orders"] = [order(number) for number in range(1250, 1000, -1)]
        pages = list(self.listing())
        self.assertEqual([(len(page.records), page.last) for page in pages], [(100, False), (100, False), (50, True)])
        names = [record.fields["name"] for page in pages for record in page.records]
        self.assertEqual((names[0], names[-1]), ("#1250", "#1001"))
        self.assertNotIn(TITLE, repr(pages))

    def test_every_list_and_an_empty_one(self) -> None:
        for query in LISTINGS:
            with self.subTest(query=query.name):
                (page,) = self.listing(query)
                self.assertEqual((len(page.records), page.last), (1, True))
        self.fake.store(ACME).objects["orders"] = []
        (page,) = self.listing()
        self.assertEqual((page.records, page.last), ((), True))

    def test_item_with_many_locations_is_not_complete(self) -> None:
        self.fake.store(ACME).objects["inventoryItems"] = [item(1, levels=11), item(2, levels=10)]
        (page,) = self.listing(shopify_queries.STOCK_BY_CREATION)
        self.assertEqual([(len(found.children), found.complete) for found in page.records], [(10, False), (10, True)])

    def test_span_of_time(self) -> None:
        start = datetime(2026, 12, 28, 17, 0, 0, 900_000, timezone(timedelta(hours=7)))
        end = datetime(2026, 12, 28, 11, 0, 0, 1, UTC)
        next(self.listing(start=start, end=end))
        next(self.listing(shopify_queries.STOCK_BY_CREATION, start=start))
        next(self.listing())
        self.assertEqual(
            [query.variables["filter"] for query in self.fake.queries],
            [
                "updated_at:>='2026-12-28T10:00:00Z' AND updated_at:<'2026-12-28T11:00:01Z'",
                "created_at:>='2026-12-28T10:00:00Z'",
                None,
            ],
        )
        with self.assertRaisesRegex(ValueError, "time zone"):
            self.listing(start=datetime(2026, 12, 28))
        with self.assertRaisesRegex(ValueError, "not a listing"):
            self.listing(BY_ID[ORDER])

    def test_same_page_again_after_a_throttle_or_a_failure(self) -> None:
        self.many_points()
        self.fake.store(ACME).objects["orders"] = [order(number) for number in range(1000, 1250)]
        self.fake.query_faults = [None, "throttle", 503, "cut"]
        listing, found = self.listing(), []
        found += next(listing).records
        for kind in (ThrottledError, TemporaryError, TemporaryError):
            self.fails(kind, lambda: next(listing))
        for page in listing:
            found += page.records
        self.assertEqual(len({record.fields["id"] for record in found}), 250)
        self.assertEqual(len(found), 250)

    def test_no_page_is_lost_after_any_error(self) -> None:
        """The retry asks for the same page, whatever was wrong with it, in the middle and at the end."""

        def nodes(content: dict) -> list:
            return content["data"]["inventoryItems"]["nodes"]

        faults = {
            "inner connection": lambda content, _: nodes(content)[3].update(inventoryLevels=None),
            "inner page info": lambda content, _: nodes(content)[-1]["inventoryLevels"].update(pageInfo={}),
            "node without an id": lambda content, _: nodes(content)[3].pop("id"),
            "node that is no object": lambda content, _: nodes(content).append(None),
            "outer page info": lambda content, _: content["data"]["inventoryItems"].update(pageInfo=None),
            "no list": lambda content, _: content["data"].update(inventoryItems=None),
            "no field": lambda content, _: content.update(data={}),
            "no data": lambda content, _: content.update(data=None),
            "error with data": error_with("INTERNAL_SERVER_ERROR", data={"inventoryItems": None}),
            "own fault": error_with("undefinedField"),
            "throttle": "throttle",
            "no answer": "lost",
            "status": 503,
        }
        self.many_points()
        self.fake.store(ACME).objects["inventoryItems"] = [item(number) for number in range(1, 61)]
        query = shopify_queries.STOCK_BY_CREATION
        whole = [record.fields["id"] for page in self.listing(query) for record in page.records]
        self.assertEqual(len(whole), 60)
        for name, fault in faults.items():
            for bad_page in (1, 2, 3):
                with self.subTest(fault=name, bad_page=bad_page):
                    self.fake.query_faults = [None] * (bad_page - 1) + [fault]
                    listing, found, errors = self.listing(query), [], 0
                    while True:
                        try:
                            page = next(listing)
                        except StopIteration:
                            break
                        except ReadError:
                            errors += 1
                            self.assertEqual(errors, 1)
                            continue
                        found += [record.fields["id"] for record in page.records]
                    self.assertEqual((errors, found), (1, whole))

    def test_request_is_sent_only_when_the_page_is_asked_for(self) -> None:
        """The comparison takes a read number before each request."""
        self.many_points()
        self.fake.store(ACME).objects["orders"] = [order(number) for number in range(1000, 1250)]
        listing = self.listing()
        for sent in range(3):
            self.assertEqual(len(self.fake.queries), sent)
            next(listing)
        self.assertRaises(StopIteration, lambda: next(listing))
        self.assertEqual(len(self.fake.queries), 3)

    def test_lists_that_never_end(self) -> None:
        store = self.fake.store(ACME)
        store.objects["orders"] = [order(number, lines=60) for number in range(1001, 1151)]
        store.bucket = Bucket(1_000_000, 100)
        for paging in ("same cursor", "same page"):
            with self.subTest(paging=paging), mock.patch.object(shopify_client, "MAX_OBJECTS", 1000):
                store.paging = paging
                self.fake.queries.clear()
                self.fails(TemporaryError, lambda: list(self.listing()), "does not lead to the next one")
                self.assertEqual(len(self.fake.queries), 2)
                self.fails(TemporaryError, self.read, "does not lead to the next one")

    def test_no_more_than_the_platform_allows(self) -> None:
        store = self.fake.store(ACME)
        store.paging, store.bucket = "endless", Bucket(1_000_000, 100)
        with mock.patch.object(shopify_client, "MAX_OBJECTS", 500):
            self.fails(TooManyObjects, lambda: list(self.listing()), "500 objects or more; split it by time")
        self.assertEqual(len(self.fake.queries), 5)
        self.assertEqual(shopify_client.MAX_OBJECTS, 25_000)

    def test_list_that_ends_at_the_limit_does_not_count_as_whole(self) -> None:
        """The platform may say there that nothing follows, although more exists."""
        self.many_points()
        self.fake.store(ACME).objects["orders"] = [order(number) for number in range(1000, 1200)]
        with mock.patch.object(shopify_client, "MAX_OBJECTS", 200):
            listing = self.listing()
            self.assertFalse(next(listing).last)
            for _ in range(2):  # and asking again does not end the list quietly
                self.fails(TooManyObjects, lambda: next(listing))
        with mock.patch.object(shopify_client, "MAX_OBJECTS", 201):
            self.assertEqual([page.last for page in self.listing()], [False, True])


class QueryTest(TestCase):
    """The queries themselves, without a server."""

    # Every field that is ever asked for. A new name here needs a look at docs/data-model.md, "What is not stored".
    # `name` is the number of an order or the kind of a quantity, never a person.
    ALLOWED = set(
        """
        order orders product products inventoryItem inventoryItems shop
        nodes pageInfo hasNextPage endCursor
        id name title status sku tracked createdAt updatedAt cancelledAt displayFinancialStatus
        displayFulfillmentStatus currencyCode originalTotalPriceSet totalPriceSet currentTotalPriceSet totalRefundedSet shopMoney amount
        lineItems quantity currentQuantity variant originalUnitPriceSet discountedUnitPriceSet
        variants price inventoryLevels location quantities
        """.split()
    )

    def test_no_personal_field_and_nothing_unknown(self) -> None:
        for query in QUERIES:
            with self.subTest(query=query.name):
                name, selection = parse(query.text)
                self.assertEqual(name, query.name)
                self.assertEqual(selection.names() - self.ALLOWED, set())

    def test_only_queries(self) -> None:
        for query in QUERIES:
            self.assertRegex(query.text, r"\Aquery ")
            self.assertNotIn("mutation", query.text)

    def test_pages_and_cost_are_below_the_limits(self) -> None:
        sizes = []

        def collect(selection) -> None:
            for child in selection.fields.values():
                sizes.extend([child.first] if child.first else [])
                collect(child)

        for query in QUERIES:
            with self.subTest(query=query.name):
                selection = parse(query.text)[1]
                self.assertLessEqual(highest_cost(selection), QUERY_LIMIT)
                collect(selection)
        self.assertLessEqual(max(sizes), 250)

    def test_changed_text_gets_another_key(self) -> None:
        query = BY_ID[ORDER]
        other = shopify_queries.Query(query.name, query.text + " ", query.root, query.kind, query.children)
        self.assertNotEqual(query.key, other.key)
        self.assertEqual(len({query.key for query in QUERIES}), len(QUERIES))
