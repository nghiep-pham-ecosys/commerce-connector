"""The WooCommerce client against a real Postgres and a fake WooCommerce over TLS."""

import base64
import json
import signal
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest import TestCase, mock
from uuid import UUID
from zoneinfo import ZoneInfo

from commerce_connector import db, woocommerce_client
from commerce_connector.platform_http import Answer
from commerce_connector.reader import (
    AccessError,
    NotLoadedError,
    PermanentError,
    ReadError,
    ReadRequest,
    Resource,
    SetupError,
    ShopNotActiveError,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.request_pace import RequestPace
from commerce_connector.request_pace import Settings as PaceSettings
from commerce_connector.woocommerce_client import (
    LISTINGS,
    ORDERS_BY_CREATION,
    ORDERS_BY_UPDATE,
    PRODUCTS_BY_CREATION,
    PRODUCTS_BY_UPDATE,
    Settings,
    TooManyObjects,
    UnstableList,
    WooCommerceClient,
)
from commerce_connector.worker import Settings as WorkerSettings
from commerce_connector.worker import Worker
from fake_reader import order as model_order
from fake_woocommerce import JSON, FakeWooCommerce
from leaks import MARK, error_of
from token_support import TokenTest
from woocommerce_data import PERSON, TITLE, line, order, product, variation, when

ACME = "acme.example.com"
ORDER, PRODUCT, STOCK = Resource.ORDER, Resource.PRODUCT, Resource.STOCK
CURRENCY = "data/currencies/current"
HTML = b"<!DOCTYPE html><html><body>MARKER Briefly unavailable</body></html>"


def as_json(status: int, content: object, **headers: str) -> tuple[int, bytes, dict]:
    return status, json.dumps(content).encode(), JSON | headers


def error(status: int, code: object, **headers: str) -> tuple[int, bytes, dict]:
    return as_json(status, {"code": code, "message": f"{MARK} {PERSON}", "data": {"status": status}}, **headers)


class ClientTest(TokenTest):
    """Every test also fails if a key, a title or a personal field reaches a log or an address."""

    def setUp(self) -> None:
        super().setUp()
        self.woo = FakeWooCommerce()
        self.addCleanup(self.woo.close)
        self.addCleanup(self.check_secrets)
        self.packed: list[str] = []  # the keys as they go into the header
        self.store = self.woo.shop(ACME)
        self.store.orders, self.store.products = [order()], [product()]
        self.shop = self.connected("acme")
        self.client = self.new_client()

    def connected(self, name: str) -> UUID:
        shop = self.add_shop(self.acme, name)
        self.new_key(shop, name)
        return shop

    def new_key(self, shop: UUID, name: str = "acme", permission: str = "read") -> None:
        pair = self.woo.new_key(f"{name}.example.com", permission)
        self.packed.append(base64.b64encode(":".join(part.reveal() for part in pair).encode()).decode())
        self.provider.authorize_woocommerce(self.acme, shop, *pair)

    def check_secrets(self) -> None:
        for text in (TITLE, PERSON, *self.packed):
            self.assertNotIn(text, self.log.getvalue())
        for asked in self.woo.asked:
            self.assertNotIn(MARK, asked.line)
            self.assertNotIn("consumer", asked.line)

    def fails(self, kind: type[Exception], act: Callable[[], object], text: str = "") -> Exception:
        """As in TokenTest, and the traceback shows no packed key and no personal field either."""
        error, shown = error_of(act)
        for hidden in (MARK, PERSON, *self.packed):
            self.assertNotIn(hidden, shown)
        self.assertIs(type(error), kind, shown)
        if text:
            self.assertRegex(str(error), text)
        return error

    def new_client(self, gap: float = 0.0001, **settings) -> WooCommerceClient:
        pace = RequestPace(PaceSettings(gap=gap), self.dbname)
        return WooCommerceClient(self.provider, pace, self.woo.http(), Settings(**settings))

    def request(self, resource: Resource = ORDER, number: int | str = 1001, shop: UUID | None = None) -> ReadRequest:
        return ReadRequest(self.acme, shop or self.shop, "woocommerce", resource, str(number))

    def read(self, resource: Resource = ORDER, number: int | str = 1001, shop: UUID | None = None, timeout: float = 30):
        return self.client.read(self.request(resource, number, shop), timeout)

    def forget_pause(self) -> None:
        self.as_tenant(self.acme, "update request_pace set next_at = now()")

    def status(self) -> str:
        return self.as_tenant(self.acme, "select status from shop where id = %s", (self.shop,))[0][0]

    def worker(self) -> Worker:
        client = self.client

        class Reader:
            """Without the mapper. `test_readers.py` has the real way."""

            def read(self, request, timeout_seconds):
                return None if client.read(request, timeout_seconds) is None else model_order(request.source_id)

        return Worker(Reader(), WorkerSettings(backoff_base=0.001), self.dbname)

    def events(self, columns: str = "status, attempts, waits, outcome, error_class") -> list[tuple]:
        return self.as_tenant(self.acme, f"select {columns} from raw_event order by id")


class ReadTest(ClientTest):
    def test_order(self) -> None:
        found = self.read()
        self.assertEqual((found.complete, found.currency), (True, None))
        self.assertEqual(
            found.fields,
            {
                "id": 1001,
                "number": "1001",
                "status": "processing",
                "currency": "USD",
                "total": "16.453333",
                "date_created_gmt": when(1),
                "date_modified_gmt": when(0),
                "refunds": [{"id": 9001, "total": "-1.500000"}],
            },
        )
        self.assertEqual(len(found.children), 2)
        self.assertEqual(
            found.children[0],
            {
                "id": 1_001_000,
                "name": TITLE,
                "product_id": 501,
                "variation_id": 0,
                "sku": "SKU-7788",
                "quantity": 2,
                "price": Decimal("4.113333333333333"),
                "subtotal": "8.226667",
                "total": "8.226667",
            },
        )
        self.assertNotIn(TITLE, repr(found))
        self.assertEqual(self.woo.paths(), ["orders/1001"])

    def test_simple_product_with_the_currency_of_the_shop(self) -> None:
        self.store.currency = "VND"
        found = self.read(PRODUCT, 501)
        self.assertEqual((found.children, found.complete, found.currency), ((), True, "VND"))
        self.assertEqual((found.fields["price"], found.fields["type"]), ("12.34", "simple"))
        self.assertEqual(self.woo.paths(), ["products/501", CURRENCY])
        self.store.currency = "EUR"
        self.assertEqual(self.read(PRODUCT, 501).currency, "EUR")

    def test_stock_of_a_product_and_of_a_variation(self) -> None:
        self.store.products.append(variation(601, manage_stock="parent"))
        found = self.read(STOCK, 501)
        self.assertEqual((found.fields["stock_quantity"], found.fields["manage_stock"]), (7, True))
        found = self.read(STOCK, 601)
        self.assertEqual(
            [found.fields[name] for name in ("id", "parent_id", "manage_stock", "type")],
            [601, 501, "parent", "variation"],
        )
        self.assertEqual(self.woo.paths(), ["products/501", "products/601"])

    def test_resource_in_the_trash_is_found(self) -> None:
        self.store.orders[0]["status"] = self.store.products[0]["status"] = "trash"
        self.assertEqual(
            [self.read(resource, number).fields["status"] for resource, number in ((ORDER, 1001), (PRODUCT, 501))],
            ["trash", "trash"],
        )

    def test_id_that_wordpress_cannot_have_is_never_sent(self) -> None:
        for number in ("", "0", "007", "-1", "1001/refunds", "1?x=1", "１", "1\n", "9" * 19):
            with self.subTest(number=number):
                self.fails(PermanentError, lambda number=number: self.read(number=number))
        wrong = ReadRequest(self.acme, self.shop, "shopify", ORDER, "1001")
        self.fails(SetupError, lambda: self.client.read(wrong, 30))
        self.assertEqual(self.woo.asked, [])

    def test_shop_of_another_platform_is_refused_before_a_request(self) -> None:
        shop = self.add_shopify("example-co")
        self.fails(SetupError, lambda: self.read(shop=shop), "not a WooCommerce shop")
        self.assertEqual(self.woo.asked, [])

    def test_read_ends_in_time(self) -> None:
        self.woo.hold = lambda _: time.sleep(8)
        self.client = self.new_client(save=3, least=3)
        started = time.monotonic()
        self.fails(TemporaryError, lambda: self.read(timeout=7), "no answer")
        self.assertLess(time.monotonic() - started, 7)
        self.fails(TemporaryError, lambda: self.read(timeout=5), "no time is left")
        self.assertEqual(len(self.woo.asked), 1)

    def test_settings_that_cannot_work_are_refused(self) -> None:
        for wrong in ({"request": 0}, {"patience": -1}, {"pause": 0}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                Settings(**wrong)
        with self.assertRaisesRegex(ValueError, "deadline of the pace"):
            self.new_client(save=1)


class VariationTest(ClientTest):
    @staticmethod
    def forget(content: list[dict], headers: dict, number: int) -> list[dict]:
        """A list, from a cache for example, that does not know about one of its rows."""
        headers["X_WP_Total"] = "100"
        return [row for row in content if row["id"] != number]

    def setUp(self) -> None:
        super().setUp()
        self.store.products = [product(kind="variable")] + [variation(number) for number in range(1000, 1250)]
        self.store.products.append(variation(5000, parent=502))

    def test_variation_leads_to_its_parent_with_all_variations(self) -> None:
        for number in (501, 1000, 1249):
            with self.subTest(number=number):
                self.woo.asked.clear()
                found = self.read(PRODUCT, number)
                self.assertEqual((found.fields["id"], found.fields["type"]), (501, "variable"))
                self.assertEqual([child["id"] for child in found.children], list(range(1000, 1250)))
                self.assertTrue(found.complete)
                self.assertNotIn(PERSON, str(found.children))
                first = ["products/501"] if number == 501 else [f"products/{number}", "products/501"]
                self.assertEqual(self.woo.paths(), first + ["products/501/variations"] * 3 + [CURRENCY])

    def test_type_of_a_plugin_is_asked_for_its_variations(self) -> None:
        self.store.products[0]["type"] = "variable-subscription"
        self.assertEqual(len(self.read(PRODUCT, 501).children), 250)

    def test_variations_that_change_during_the_read(self) -> None:
        def remove() -> None:
            del self.store.products[1:6]  # five of the first page
            self.store.products.append(variation(1250))

        self.woo.then = [None, remove]
        found = self.read(PRODUCT, 501)
        # The five were there when the read began. All that stayed, and the new one, are in the list.
        self.assertEqual([child["id"] for child in found.children], list(range(1000, 1251)))

    def test_too_many_changes_end_the_read_with_an_error(self) -> None:
        def remove() -> None:
            del self.store.products[1:51]

        self.woo.then = [None, remove]
        self.fails(TemporaryError, lambda: self.read(PRODUCT, 501), "rows went away")
        self.assertEqual(len(self.read(PRODUCT, 501).children), 200)

    def test_failure_on_any_page_is_never_half_a_list(self) -> None:
        for page in (1, 2, 3):
            for fault, kind in ((503, TemporaryError), ("lost", TemporaryError), (as_json(200, []), TemporaryError)):
                with self.subTest(page=page, fault=fault):
                    self.woo.faults = [None] * page + [fault]
                    self.fails(kind, lambda: self.read(PRODUCT, 501))

    def test_variation_that_the_shop_cannot_load(self) -> None:
        self.store.unloadable = {1100}
        found = self.read(PRODUCT, 501)
        self.assertEqual((len(found.children), found.complete), (249, False))
        self.assertIn("counts more objects than it shows", self.log.getvalue())

    def test_variation_that_was_asked_for_is_in_a_list_that_hides_it(self) -> None:
        self.store.unlisted = {1100, 1101}
        found = self.read(PRODUCT, 1100)
        self.assertEqual((found.fields["id"], len(found.children), found.complete), (501, 249, False))
        self.assertEqual(set(found.children[-1]), set(found.children[0]))
        self.assertEqual(found.children[-1]["id"], 1100)
        self.assertEqual(len(self.read(PRODUCT, 1000).children), 248)
        self.assertEqual(len(self.read(PRODUCT, 501).children), 248)
        # Not even counted: then the list looks whole, and the worker would mark the variation as gone.
        self.woo.faults = [None, None, lambda content, headers: self.forget(content, headers, 1100)]
        self.fails(TemporaryError, lambda: self.read(PRODUCT, 1100), "exists, but it is not in the list")
        # One in the trash must not come back to life.
        self.store.products[101]["status"] = "trash"
        self.assertEqual(len(self.read(PRODUCT, 1100).children), 248)

    def test_variation_that_the_shop_cannot_load_does_not_double_the_asked_one(self) -> None:
        self.store.unlisted = {1100}
        found = self.read(PRODUCT, 1000)
        self.assertEqual((len(found.children), found.complete), (249, False))

    def test_variation_without_a_usable_parent(self) -> None:
        self.fails(TemporaryError, lambda: self.read(PRODUCT, 5000), "parent of a variation is no product")
        self.store.products[-1]["parent_id"] = 1000
        self.fails(TemporaryError, lambda: self.read(PRODUCT, 5000), "parent of a variation is no product")
        self.store.products[-1]["parent_id"] = 0
        self.fails(TemporaryError, lambda: self.read(PRODUCT, 5000), "names no parent")

    def test_variation_in_the_trash_is_not_in_the_list(self) -> None:
        self.store.products[1]["status"] = "trash"
        found = self.read(PRODUCT, 1000)
        self.assertEqual((found.fields["id"], len(found.children), found.complete), (501, 249, True))


class NotFoundTest(ClientTest):
    """None can mark a row as gone, so only a proof gives it."""

    def test_id_that_does_not_exist(self) -> None:
        for resource, path in ((ORDER, "orders"), (PRODUCT, "products"), (STOCK, "products")):
            with self.subTest(resource=resource):
                self.woo.asked.clear()
                self.assertIsNone(self.read(resource, 999))
                self.assertEqual(self.woo.paths(), [f"{path}/999", path])
                self.assertEqual(self.woo.asked[1].query["include"], "999")

    def test_id_of_another_kind(self) -> None:
        self.assertIsNone(self.read(ORDER, 501))
        self.assertIsNone(self.read(PRODUCT, 1001))

    def test_object_that_the_shop_cannot_load_exists(self) -> None:
        self.store.unloadable = {1001, 501}
        for resource, number in ((ORDER, 1001), (PRODUCT, 501), (STOCK, 501)):
            with self.subTest(resource=resource):
                self.fails(NotLoadedError, lambda r=resource, n=number: self.read(r, n), "its list does not agree")

    def test_object_that_comes_back_between_the_two_questions(self) -> None:
        self.woo.then = [lambda: self.store.orders.append(order(999))]
        self.fails(NotLoadedError, lambda: self.read(number=999), "its list does not agree")

    def test_answers_that_prove_nothing(self) -> None:
        missing = "woocommerce_rest_shop_order_invalid_id"
        cases = {
            "wrong address, no route": error(404, "rest_no_route"),
            "page of WordPress": (404, HTML, {}),
            "proxy": (404, b"", {}),
            "code in a list": as_json(404, [{"code": missing}]),
            "code of another kind": error(404, "woocommerce_rest_product_invalid_id"),
            "code that is no text": error(404, [missing]),
            "right code, wrong status": error(500, missing),
            "right code, status 400": error(400, missing),
            "right code, status 200": error(200, missing),
            "right code, status 410": error(410, missing),
            "security plugin": error(403, "some_plugin_forbidden"),
            "plugin that hides the API": error(401, "rest_not_logged_in"),
            "HTML with status 200": (200, HTML, {}),
            "nothing with status 200": (200, b"", {}),
            "null": (200, b"null", JSON),
            "empty list": (200, b"[]", JSON),
            "empty object": (200, b"{}", JSON),
            "notice of PHP in front": (200, b"<b>Notice</b>: x in y.php\n" + json.dumps(order()).encode(), JSON),
            "cut off": (200, json.dumps(order()).encode()[:-20], JSON),
            "redirect": (301, b"", {"Location": "https://elsewhere.example.net/"}),
        }
        for name, fault in cases.items():
            with self.subTest(name):
                self.woo.faults = [fault]
                sent = len(self.woo.asked)
                kind = SetupError if "status 400" in name else TemporaryError
                self.fails(kind, lambda: self.read(number=999))
                self.assertEqual(len(self.woo.asked), sent + 1)
        self.assertEqual(self.status(), "active")

    def test_second_question_must_be_answered_well_too(self) -> None:
        cases = {
            "HTML": ((200, HTML, {}), TemporaryError),
            "no total": (as_json(200, []), TemporaryError),
            "strange total": (as_json(200, [], X_WP_Total="none"), TemporaryError),
            "object": (as_json(200, {}, X_WP_Total="0"), TemporaryError),
            "total says one": (as_json(200, [], X_WP_Total="1"), NotLoadedError),
            "a row, total says none": (as_json(200, [{"id": 999}], X_WP_Total="0"), NotLoadedError),
            "status": (503, TemporaryError),
            "no answer": ("lost", TemporaryError),
            "throttle": (429, ThrottledError),
        }
        for name, (fault, kind) in cases.items():
            with self.subTest(name):
                self.woo.faults = [None, fault]
                self.fails(kind, lambda: self.read(number=999))
                self.forget_pause()

    def test_product_that_does_not_exist_without_a_valid_key(self) -> None:
        """WooCommerce says "invalid ID" even to somebody without a key."""
        self.store.keys.clear()
        self.fails(AccessError, lambda: self.read(PRODUCT, 999))
        self.assertEqual((self.status(), self.woo.paths()), ("authorize_again", ["products/999", "products"]))

    def test_delete_event_marks_an_order_only_with_a_proof(self) -> None:
        self.add_order(self.acme, self.shop, "999")
        event = self.add_event(self.acme, self.shop, "D1")
        self.as_tenant(
            self.acme, "update raw_event set topic = 'order.deleted', source_id = '999' where id = %s", (event,)
        )
        gone = "select gone_at is not null from shop_order"
        self.woo.faults = [(404, HTML, {})]
        self.worker().step()
        self.assertEqual(self.events(), [("pending", 1, 0, None, "temporary")])
        self.assertEqual(self.as_tenant(self.acme, gone), [(False,)])
        self.as_tenant(self.acme, "update raw_event set next_attempt_at = now() - interval '1 minute'")
        self.worker().step()
        self.assertEqual(self.events("status, outcome"), [("done", "gone")])
        self.assertEqual(self.as_tenant(self.acme, gone), [(True,)])


class AccessTest(ClientTest):
    def test_wrong_keys_stop_the_shop(self) -> None:
        ((key, (secret, _)),) = self.store.keys.items()
        cases = {
            "deleted key": lambda: self.store.keys.clear(),
            "wrong secret": lambda: self.store.keys.update({key: ("another", "read")}),
            "key may only write": lambda: self.store.keys.update({key: (secret, "write")}),
            "user lost the right": lambda: setattr(self.store, "user_may_read", False),
        }
        for name, change in cases.items():
            for resource, number in ((ORDER, 1001), (ORDER, 999), (PRODUCT, 501), (PRODUCT, 999), (STOCK, 501)):
                with self.subTest(name, resource=resource, number=number):
                    self.store.keys, self.store.user_may_read = {key: (secret, "read")}, True
                    self.as_tenant(self.acme, "update shop set status = 'active'")
                    change()
                    self.fails(AccessError, lambda r=resource, n=number: self.read(r, n))
                    self.assertEqual(self.status(), "authorize_again")
                    sent = len(self.woo.asked)
                    self.fails(AccessError, lambda r=resource, n=number: self.read(r, n))
                    self.assertEqual(len(self.woo.asked), sent)

    def test_refusal_in_a_list_and_for_the_currency(self) -> None:
        refusal = error(403, "woocommerce_rest_cannot_view")
        self.woo.faults = [refusal]
        self.fails(AccessError, lambda: next(self.client.listing(self.acme, self.shop, ORDERS_BY_UPDATE)))
        self.new_key(self.shop)
        self.woo.faults = [None, refusal]
        self.fails(AccessError, lambda: self.read(PRODUCT, 501))

    def test_event_waits_for_the_new_key(self) -> None:
        self.store.keys.clear()
        self.add_event(self.acme, self.shop, "D1")
        worker = self.worker()
        self.assertEqual([worker.step(), worker.step()], [True, False])
        self.assertEqual(self.events(), [("pending", 0, 0, None, "access")])
        self.assertEqual(len(self.woo.asked), 1)
        self.new_key(self.shop)
        self.as_tenant(
            self.acme, "update raw_event set next_attempt_at = now() - interval '1 minute', source_id = '1001'"
        )
        worker.step()
        self.assertEqual(self.events("status"), [("done",)])

    def test_key_that_was_changed_during_the_request_is_used(self) -> None:
        self.woo.hold = lambda asked: self.new_key(self.shop) if len(self.woo.asked) == 1 else None
        # The first answer is about the old key: the fake server looked for it before.
        self.woo.faults = [error(401, "woocommerce_rest_cannot_view")]
        self.assertIsNotNone(self.read())
        self.assertEqual((len(self.woo.asked), self.status()), (2, "active"))
        self.assertNotEqual(self.woo.asked[0].authorization, self.woo.asked[1].authorization)

    def test_refusals_have_an_end_even_if_every_key_is_new(self) -> None:
        self.woo.hold = lambda asked: self.new_key(self.shop)
        self.woo.faults = [error(401, "woocommerce_rest_cannot_view")] * 20
        self.fails(TemporaryError, self.read, "several new credentials")
        self.assertEqual(len(self.woo.asked), 4)

    def test_paused_shop_gets_no_request(self) -> None:
        self.store.orders = [order(number) for number in range(1, 151)]
        listing = self.client.listing(self.acme, self.shop, ORDERS_BY_CREATION)
        next(listing)
        self.as_tenant(self.acme, "update shop set status = 'paused'")
        self.fails(ShopNotActiveError, lambda: next(listing))
        self.assertEqual(len(self.woo.asked), 1)

    def test_key_goes_into_the_header_and_nowhere_else(self) -> None:
        self.store.products.append(variation(601))
        self.store.products[0]["type"] = "variable"
        self.read(), self.read(PRODUCT, 601), self.read(STOCK, 601), self.read(number=999)
        for query in LISTINGS:
            list(self.client.listing(self.acme, self.shop, query))
        self.assertEqual({asked.authorization for asked in self.woo.asked}, {f"Basic {self.packed[0]}"})
        # `check_secrets` looks for the key in every address and in the log, also in this one of a code.
        self.woo.faults = [error(500, "ck_0123456789abcdef"), error(500, "rest_ck_0123456789abcdef")]
        for _ in range(2):
            self.fails(TemporaryError, self.read, r"\Astatus 500, code none\Z")

    def test_redirect_is_not_followed(self) -> None:
        self.connected("example-co")
        for status in (301, 302, 307, 308):
            with self.subTest(status=status):
                self.woo.asked.clear()
                address = "https://example-co.example.com/wp-json/wc/v3/orders/1001"
                self.woo.faults = [(status, b"", {"Location": address})]
                self.fails(TemporaryError, self.read, f"status {status}")
                self.assertEqual([asked.shop for asked in self.woo.asked], [ACME])


class ErrorTest(ClientTest):
    def test_kinds_of_errors(self) -> None:
        cases = [
            *((status, TemporaryError) for status in (403, 404, 406, 408, 418, 500, 502, 503, 504, 520)),
            ("lost", TemporaryError),
            (400, SetupError.__base__),  # a code that is not of WooCommerce says nothing about our request
            (error(400, "rest_invalid_param"), SetupError),
            (429, ThrottledError),
            (error(401, "woocommerce_rest_authentication_error"), AccessError),
        ]
        for fault, kind in cases:
            with self.subTest(fault=fault):
                self.woo.faults = [fault]
                self.fails(kind, self.read)
                self.forget_pause()

    def test_pause_that_the_shop_asks_for(self) -> None:
        later = {"Date": "Mon, 28 Dec 2026 10:00:00 GMT", "Retry_After": "Mon, 28 Dec 2026 10:05:00 GMT"}
        cases = [
            ((429, b"", {"Retry_After": "120"}), 120),
            ((503, HTML, {"Retry_After": "600"}), 600),  # the maintenance mode of WordPress
            ((502, b"", {"Retry_After": "60"}), 60),
            ((429, b"", later), 300),
            ((429, b"", {}), 10),
            ((429, b"", {"Retry_After": "soon"}), 10),
            ((429, b"", {"Retry_After": "-5"}), 10),
            ((429, b"", {"Retry_After": "Mon, 01 Jan 99999999999999999999 00:00:00 GMT"}), 10),
            ((429, b"", {"Retry_After": "60", "Date": "Mon, 01 Jan 99999999999999999999 00:00:00 GMT"}), 60),
        ]
        for fault, seconds in cases:
            with self.subTest(seconds=seconds, fault=fault[2]):
                self.forget_pause()
                self.woo.faults = [fault]
                self.assertEqual(self.fails(ThrottledError, self.read).wait_seconds, seconds)
                # Another client knows about it, and sends nothing.
                sent = len(self.woo.asked)
                wait = self.fails(ThrottledError, lambda: self.new_client().read(self.request(), 30)).wait_seconds
                self.assertAlmostEqual(wait, seconds, delta=3)
                self.assertEqual(len(self.woo.asked), sent)

    def test_short_pause_is_kept_within_the_read(self) -> None:
        self.woo.faults = [(429, b"", {"Retry_After": "2"})]
        times = []
        self.woo.hold = lambda _: times.append(time.monotonic())
        self.assertIsNotNone(self.read())
        self.assertGreaterEqual(times[1] - times[0], 2)

    def test_throttle_is_never_answered_at_once_and_patience_has_an_end(self) -> None:
        self.woo.faults = [(429, b"", {"Retry_After": "0"})] * 20
        self.client = self.new_client(patience=2.5)
        with mock.patch.object(woocommerce_client.time, "sleep", lambda _: self.forget_pause()):
            self.assertEqual(self.fails(ThrottledError, self.read).wait_seconds, 1)
        self.assertEqual(len(self.woo.asked), 3)

    def test_wait_must_fit_the_time_that_is_left(self) -> None:
        self.woo.faults = [(429, b"", {"Retry_After": "15"})]
        self.client = self.new_client(patience=1000)
        with mock.patch.object(woocommerce_client.time, "sleep") as sleep:
            self.assertEqual(self.fails(ThrottledError, lambda: self.read(timeout=20)).wait_seconds, 15)
        sleep.assert_not_called()

    def test_throttle_gives_the_try_back(self) -> None:
        self.add_event(self.acme, self.shop, "D1")
        self.woo.faults = [(503, HTML, {"Retry_After": "600"})]
        self.worker().step()
        self.assertEqual(self.events(), [("pending", 0, 1, None, "throttled")])
        ((wait,),) = self.events("extract(epoch from next_attempt_at - now())::int")
        self.assertGreater(wait, 590)

    def test_numbers_are_never_floats(self) -> None:
        self.store.orders[0]["line_items"] = [line(1, quantity=0.1)]
        self.store.products[0]["stock_quantity"] = 1.25
        found = self.read()
        self.assertEqual(found.children[0]["quantity"], Decimal("0.1"))
        self.assertEqual(self.read(STOCK, 501).fields["stock_quantity"], Decimal("1.25"))
        (page,) = self.client.listing(self.acme, self.shop, PRODUCTS_BY_UPDATE)

        def look(value: object) -> None:
            self.assertNotIsInstance(value, float)
            if isinstance(value, dict | list | tuple):
                for inner in value.values() if isinstance(value, dict) else value:
                    look(inner)

        for record in (found, self.read(PRODUCT, 501), *page.records):
            look([record.fields, record.children])

    def test_amounts_keep_the_decimals_that_were_asked_for(self) -> None:
        """Without `dp` the shop would cut 16.453333 to 16.45."""
        (page,) = self.client.listing(self.acme, self.shop, ORDERS_BY_UPDATE)
        self.assertEqual({self.read().fields["total"], page.records[0].fields["total"]}, {"16.453333"})

    def test_body_that_is_no_json_or_too_strange(self) -> None:
        shown = []
        for body in (b"", b"{", b"\xff", b"[" * 100_000, b'{"a": NaN}', b'{"a": 1e99999999999999999999}', b"1", b'"x"'):
            with self.subTest(body=body[:20]):
                outcome = woocommerce_client._examine(Answer(200, {}, body), shown.append, None)
                self.assertIs(outcome.kind, woocommerce_client._Kind.PLATFORM)
        self.assertEqual(shown, [])

    def test_field_that_is_missing_or_strange_is_an_error(self) -> None:
        changes = {
            "lines": lambda content, _: content.pop("line_items"),
            "lines are null": lambda content, _: content.update(line_items=None),
            "line is no object": lambda content, _: content["line_items"].append(PERSON),
            "field of a line": lambda content, _: content["line_items"][1].pop("quantity"),
            "status": lambda content, _: content.pop("status"),
            "status is an object": lambda content, _: content.update(status={"name": PERSON}),
            "id": lambda content, _: content.update(id=1002),
            "id is a text": lambda content, _: content.update(id="1001"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.woo.faults = [lambda content, headers, change=change: change(content, headers) and None]
                self.fails(TemporaryError, self.read, "does not have what was asked for")
        for code in (None, "", "usd", 5, "MARKER TEXT"):
            with self.subTest(code=code):
                self.woo.faults = [None, lambda content, _, code=code: content.update(code=code)]
                self.fails(TemporaryError, lambda: self.read(PRODUCT, 501), "does not have what was asked for")

    def test_nothing_personal_comes_out(self) -> None:
        self.store.products += [product(502, kind="variable"), variation(601, parent=502)]
        found = [self.read(), self.read(PRODUCT, 502), self.read(STOCK, 601)]
        for query in LISTINGS:
            for page in self.client.listing(self.acme, self.shop, query):
                found += page.records
        shown = str([(record.fields, record.children) for record in found])
        for text in (PERSON, "_links", "customer", "meta_data", "reason", "billing"):
            self.assertNotIn(text, shown)
        self.assertNotIn("'date_modified'", shown)  # the time without its zone is only for the client
        # And the shop is not even asked for them.
        names = {name for asked in self.woo.asked for name in asked.query["_fields"].split(",")}
        known = set(woocommerce_client.ORDER) | set(woocommerce_client.PRODUCT)
        self.assertEqual(names - known, {"code", "date_modified"})

    def test_answer_comes_from_no_cache(self) -> None:
        self.read(), self.read(PRODUCT, 501)
        self.assertEqual({asked.query["_skip_cache"] for asked in self.woo.asked}, {"1"})


class PaceTest(ClientTest):
    def start_reads(self, reads: int, gap: float, patience: float):
        where = (str(self.woo.port), self.woo.authority, str(self.acme), str(self.shop))
        return self.start_script("woocommerce_process.py", *where, str(reads), str(gap), str(patience))

    def finished(self, process) -> tuple[int, int]:
        return tuple(int(part) for part in self.read_line(process, "finished", 60).split()[1:])

    def test_processes_share_one_pace(self) -> None:
        processes = [self.start_reads(1, gap=1000, patience=0) for _ in range(4)]
        self.go(*processes)
        found = [self.finished(process) for process in processes]
        self.assertEqual(sorted(done for done, _ in found), [0, 0, 0, 1])
        self.assertTrue(all(wait > 900 for done, wait in found if not done), found)
        self.assertEqual(len(self.woo.asked), 1)

    def test_processes_that_wait_for_their_turn(self) -> None:
        """Nobody is refused, and each turn is `gap` later than the one before."""
        processes = [self.start_reads(3, gap=0.2, patience=30) for _ in range(3)]
        started = time.monotonic()
        self.go(*processes)
        self.assertEqual([self.finished(process) for process in processes], [(3, 0)] * 3)
        self.assertGreaterEqual(time.monotonic() - started, 8 * 0.2)
        self.assertEqual(len(self.woo.asked), 9)

    def test_pause_reaches_the_other_processes(self) -> None:
        first, second = (self.start_reads(1, gap=0.001, patience=1) for _ in range(2))
        self.woo.faults = [(429, b"", {"Retry_After": "900"})]
        self.go(first)
        self.assertEqual(self.finished(first), (0, 900))
        self.go(second)
        done, wait = self.finished(second)
        self.assertEqual((done, len(self.woo.asked)), (0, 1))
        self.assertGreater(wait, 850)

    def test_process_that_is_killed_leaves_nothing_behind(self) -> None:
        running, release = [], []
        self.addCleanup(release.append, 1)

        def hold(_asked) -> None:
            if not running:
                running.append(1)
                self.wait_for(lambda: release, 20)

        self.woo.hold = hold
        process = self.start_reads(1, gap=0.001, patience=1)
        self.go(process)
        self.wait_for(lambda: running)
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        self.assertIsNotNone(self.read())

    def test_read_of_many_pages_is_not_ended_by_our_own_gap(self) -> None:
        self.store.products = [product(kind="variable")] + [variation(number) for number in range(1000, 1500)]
        self.client = self.new_client(gap=2, patience=3)
        with mock.patch.object(woocommerce_client.time, "sleep", lambda _: self.forget_pause()):
            self.assertEqual(len(self.read(PRODUCT, 501).children), 500)
        self.assertEqual(len(self.woo.asked), 8)

    def test_busy_shop_does_not_stop_another_one(self) -> None:
        other = self.connected("example-co")
        self.woo.shop("example-co.example.com").orders = [order()]
        self.client = self.new_client(gap=1000)
        self.assertIsNotNone(self.read())
        self.assertGreater(self.fails(ThrottledError, self.read).wait_seconds, 900)
        self.assertIsNotNone(self.read(shop=other))

    def test_wait_holds_no_transaction_and_no_lock(self) -> None:
        seen = []

        def look(_seconds: float) -> None:
            with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
                query = """
                    select count(*) from pg_stat_activity
                    where datname = %s and xact_start is not null and pid <> pg_backend_pid()
                """
                seen.append(admin.execute(query, (self.dbname,)).fetchone()[0])
            self.forget_pause()

        self.woo.faults = [(429, b"", {"Retry_After": "1"})]
        with mock.patch.object(woocommerce_client.time, "sleep", look):
            self.assertIsNotNone(self.read())
        self.assertEqual(seen, [0])


class ListingTest(ClientTest):
    """Pages of 100 rows, each one with the last ten of the page before."""

    def setUp(self) -> None:
        super().setUp()
        # The order of the ids and the order of the last changes are not the same.
        self.store.orders = [order(number, seconds=2000 - number) for number in range(1, 251)]
        self.store.products = [product(number, seconds=2000 - number) for number in range(1, 251)]

    def listing(self, query=ORDERS_BY_CREATION, **more):
        return self.client.listing(self.acme, self.shop, query, **more)

    @staticmethod
    def ids(records) -> list[int]:
        return [record.fields["id"] for record in records]

    def collect(self, listing, errors: tuple = (TemporaryError, ThrottledError), limit: int = 100):
        """Go through the whole list and ask again after an error."""
        found, seen, hidden = [], [], False
        for _ in range(limit):
            try:
                page = next(listing)
            except StopIteration:
                return self.ids(found), seen, hidden
            except errors as problem:
                # The text of a ThrottledError is empty, and the reason of any error may only be in the log.
                wait = getattr(problem, "wait_seconds", None)
                seen.append(f"{type(problem).__name__} {problem} wait={wait} log={self.log.getvalue()[-300:]!r}")
                self.forget_pause()
                continue
            found += page.records
            hidden |= page.hidden
        self.fail("the list did not end")

    def test_all_pages_oldest_first(self) -> None:
        for query in LISTINGS:
            with self.subTest(query=query.name):
                self.woo.asked.clear()
                pages = list(self.listing(query))
                self.assertEqual(
                    [(len(page.records), page.last, page.hidden) for page in pages],
                    [(100, False, False), (90, False, False), (60, True, False)],
                )
                found = [number for page in pages for number in self.ids(page.records)]
                self.assertEqual(found, list(range(1, 251)) if query.by_id else list(range(250, 0, -1)))
                self.assertEqual([asked.query["offset"] for asked in self.woo.asked], ["0", "90", "180"])
                self.assertEqual({asked.query["per_page"] for asked in self.woo.asked}, {"100"})
                self.assertNotIn(TITLE, repr(pages))

    def test_what_a_record_of_a_list_says_about_its_children(self) -> None:
        self.store.products = [product(1), product(2, kind="variable"), product(3, kind="external")]
        (page,) = self.listing(PRODUCTS_BY_CREATION)
        self.assertEqual([record.complete for record in page.records], [True, False, True])
        self.store.orders = [order(1)]
        (page,) = self.listing()
        self.assertEqual([record.complete for record in page.records], [False])
        self.assertNotIn("line_items", page.records[0].fields)

    def test_empty_list_and_exact_lengths(self) -> None:
        for count, pages in ((0, 1), (1, 1), (100, 1), (101, 2), (190, 2), (191, 3)):
            with self.subTest(count=count):
                self.store.orders = [order(number) for number in range(1, count + 1)]
                listing = self.listing()
                found = list(listing)
                self.assertEqual((sum(len(page.records) for page in found), len(found)), (count, pages))
                self.assertEqual([page.last for page in found], [False] * (pages - 1) + [True])
                self.assertRaises(StopIteration, lambda listing=listing: next(listing))

    def test_span_of_time(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 10)]
        start, end = (datetime(2026, 12, 1, 0, 0, second, tzinfo=UTC) for second in (3, 6))
        for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
            with self.subTest(query=query.name):
                (page,) = self.listing(query, start=start, end=end)
                self.assertEqual(self.ids(page.records), [3, 4, 5])
                (page,) = self.listing(query, start=start)
                self.assertEqual(self.ids(page.records), [3, 4, 5, 6, 7, 8, 9])
                (page,) = self.listing(query, end=end)
                self.assertEqual(self.ids(page.records), [1, 2, 3, 4, 5])

    def test_span_of_time_in_the_request(self) -> None:
        start = datetime(2026, 12, 28, 17, 0, 0, 900_000, timezone(timedelta(hours=7)))
        end = datetime(2026, 12, 28, 11, 0, 0, 1, UTC)
        next(self.listing(ORDERS_BY_UPDATE, start=start, end=end))
        query = self.woo.asked[0].query
        # The time of the shop would be used without `dates_are_gmt`, and a zone would shift it in old releases.
        self.assertEqual(
            (query["modified_after"], query["modified_before"], query["dates_are_gmt"]),
            ("2026-12-28T09:59:59", "2026-12-28T11:00:01", "true"),
        )
        next(self.listing())
        self.assertNotIn("dates_are_gmt", self.woo.asked[1].query)
        with self.assertRaisesRegex(ValueError, "time zone"):
            self.listing(start=datetime(2026, 12, 28))
        with self.assertRaisesRegex(ValueError, "not a listing"):
            self.listing("orders")

    def test_request_is_sent_only_when_the_page_is_asked_for(self) -> None:
        """The comparison takes a read number before each request."""
        listing = self.listing()
        for sent in range(3):
            self.assertEqual(len(self.woo.asked), sent)
            next(listing)
        self.assertRaises(StopIteration, lambda: next(listing))
        self.assertEqual(len(self.woo.asked), 3)

    def test_no_page_is_lost_after_any_error(self) -> None:
        """The whole list is the same as without the error, whatever was wrong, on the first, middle and last page."""

        def inner(position: int, change: Callable[[dict], object]):
            return lambda content, _: change(content[position]) and None

        faults = {
            "status": 503,
            "throttle": 429,
            "pause": (503, HTML, {"Retry_After": "600"}),
            "no answer": "lost",
            "HTML": (200, HTML, {}),
            "object": as_json(200, {"code": "maintenance"}, X_WP_Total="250"),
            "empty list, no total": as_json(200, []),
            "no total": lambda _, headers: headers.pop("X_WP_Total") and None,
            "strange total": lambda _, headers: headers.update(X_WP_Total="-1"),
            "total too small": lambda content, headers: headers.update(X_WP_Total="1") or content,
            "row without an id": inner(3, lambda row: row.pop("id")),
            "id is zero": inner(3, lambda row: row.update(id=0)),
            "last row without a field": inner(-1, lambda row: row.pop("status")),
            "inner list": inner(3, lambda row: row.update(refunds=None)),
            "inner row": inner(-1, lambda row: row["refunds"].append(5)),
            "row that is no object": lambda content, _: content.__setitem__(5, None),
            "more rows than allowed": lambda content, _: content + [order(number) for number in range(900, 1001)],
            "setup": error(400, "rest_invalid_param"),
        }
        faults["other order"] = lambda content, _: content[::-1]
        for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
            whole, problems, _ = self.collect(self.listing(query))
            self.assertEqual((len(whole), problems), (250, []))
            for name, fault in faults.items():
                for bad_page in (1, 2, 3):
                    with self.subTest(query=query.name, fault=name, bad_page=bad_page):
                        self.woo.faults = [None] * (bad_page - 1) + [fault]
                        found, problems, hidden = self.collect(self.listing(query))
                        self.assertEqual((found, len(problems), hidden), (whole, 1, False), problems)

    def test_several_errors_on_one_page(self) -> None:
        self.woo.faults = [None, 503, 429, "lost", (200, HTML, {})]
        found, problems, _ = self.collect(self.listing())
        self.assertEqual((found, len(problems)), (list(range(1, 251)), 4))

    # --- a list that changes while it is read ---

    def change_after(self, page: int, change: Callable[[], object]) -> None:
        self.woo.then = [None] * (page - 1) + [change]

    def test_objects_that_go_away_hide_no_other_one(self) -> None:
        for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
            orders = self.store.orders
            rows = sorted(orders, key=lambda row: row["id" if query.by_id else "date_modified_gmt"])
            for after in (1, 2):
                # Up to ten are covered by the overlap. More need steps back, over several pages at the end.
                for count, steps in ((1, 0), (9, 0), (10, 1), (11, 1), (89, 1), (100, 2), (180, 2)):
                    for way in ("deleted", "trash"):
                        if count > after * 90:
                            continue
                        with self.subTest(query=query.name, after=after, count=count, way=way):
                            gone = {row["id"] for row in rows[:count]}
                            self.store.orders = [dict(row) for row in orders]

                            def change(gone=gone, way=way) -> None:
                                if way == "deleted":
                                    self.store.orders = [row for row in self.store.orders if row["id"] not in gone]
                                for row in self.store.orders:
                                    row["status"] = "trash" if row["id"] in gone else row["status"]

                            self.change_after(after, change)
                            found, problems, hidden = self.collect(self.listing(query))
                            # What was there at the beginning is in the list, and nothing twice.
                            self.assertEqual(found, [row["id"] for row in rows])
                            self.assertFalse(hidden)
                            self.assertEqual(len(problems) > 0, steps > 0, problems)
                            self.assertTrue(all("rows went away" in text for text in problems), problems)
            self.store.orders = orders

    def test_all_that_is_left_is_known_after_a_step_back(self) -> None:
        """The last page then brings nothing new, and the list ends all the same."""
        self.store.orders = [order(number) for number in range(1, 192)]

        def change() -> None:
            self.store.orders = [row for row in self.store.orders if 20 < row["id"] < 191]

        self.change_after(2, change)
        found, problems, _ = self.collect(self.listing())
        self.assertEqual((found, len(problems)), (list(range(1, 191)), 1))

    def test_new_objects_come_at_the_end(self) -> None:
        for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
            with self.subTest(query=query.name):
                self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
                more = [order(number, seconds=number) for number in range(251, 451)]
                self.change_after(1, lambda more=more: self.store.orders.extend(more))
                found, problems, _ = self.collect(self.listing(query))
                self.assertEqual((found, problems), (list(range(1, 451)), []))

    def test_object_that_changes_is_read_in_its_new_state(self) -> None:
        """In a list by update it moves to the end, whether it was read before or not."""

        def change() -> None:
            for row in self.store.orders:
                if row["id"] in (5, 240):
                    row.update(status="completed", date_modified_gmt=when(5000 + row["id"]))

        for query, twice in ((ORDERS_BY_CREATION, [240]), (ORDERS_BY_UPDATE, [5, 240])):
            with self.subTest(query=query.name):
                self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
                self.change_after(1, change)
                records = [record for page in self.listing(query) for record in page.records]
                states = {record.fields["id"]: record.fields["status"] for record in records}
                self.assertEqual(set(states), set(range(1, 251)))
                self.assertEqual({number for number, state in states.items() if state == "completed"}, set(twice))

    def test_shop_that_does_not_obey_the_order_of_updates_loses_nothing_quietly(self) -> None:
        """Newest first: the change moves a row of page 2 behind the reader."""

        def change() -> None:
            self.store.orders[49].update(status="completed", date_modified_gmt=when(5000))

        self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
        self.store.ignores = {"order"}
        self.woo.then = [change]
        with self.assertRaisesRegex(UnstableList, "not in the order"):
            self.collect(self.listing(ORDERS_BY_UPDATE))
        # Also if only a later page is in another order.
        self.store.ignores = set()
        self.woo.faults = [None, lambda content, _: content[:10] + content[:9:-1]]
        self.assertEqual(len(self.collect(self.listing(ORDERS_BY_UPDATE))[1]), 1)

    def test_hour_when_the_clock_goes_back(self) -> None:
        """The posts table is sorted by local time. There the GMT times of this hour are mixed."""
        self.store.zone = ZoneInfo("Europe/Berlin")
        start = datetime(2026, 10, 25, 0, 0, tzinfo=UTC)  # 02:00 for the first time, one hour later for the second
        self.store.orders = [
            order(number) | {"date_modified_gmt": f"{start + timedelta(minutes=number):%Y-%m-%dT%H:%M:%S}"}
            for number in range(1, 151)
        ]
        found, problems, hidden = self.collect(self.listing(ORDERS_BY_UPDATE))
        self.assertEqual((sorted(found), problems, hidden), (list(range(1, 151)), [], False))
        self.assertNotEqual(found, sorted(found))

    def test_times_that_differ_by_seconds_are_no_wrong_order(self) -> None:
        def shift(content: list[dict], _headers: dict) -> None:
            for name, position in (("date_modified_gmt", 5), ("date_modified", 6)):
                content[position][name] = content[position - 3][name]

        self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
        self.woo.faults = [shift]
        found, problems, _ = self.collect(self.listing(ORDERS_BY_UPDATE))
        self.assertEqual((set(found), problems), (set(range(1, 251)), []))

    def test_draft_without_a_creation_time_is_not_left_out(self) -> None:
        zero = "0000-00-00T00:00:00"
        self.store.products = [product(1), product(2, status="draft") | {"date_created_gmt": zero}, product(3)]
        (page,) = self.listing(PRODUCTS_BY_CREATION)
        self.assertEqual((self.ids(page.records), page.records[1].fields["date_created_gmt"]), ([1, 2, 3], None))
        (page,) = self.listing(PRODUCTS_BY_UPDATE, start=datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual(self.ids(page.records), [1, 2, 3])

    def test_span_of_products_goes_by_the_local_time_and_leaves_out_no_draft(self) -> None:
        """The digits of the limits are the ones of the clock on the wall of the shop."""
        self.store.zone = ZoneInfo("Asia/Ho_Chi_Minh")
        zero = "0000-00-00T00:00:00"
        draft = product(2, status="draft") | {"date_created_gmt": zero, "date_created": "2026-12-01T07:30:00"}
        self.store.products = [product(1), draft, product(3)]
        middle = datetime(2026, 12, 1, 7, 10, tzinfo=UTC)
        (page,) = self.listing(PRODUCTS_BY_CREATION, end=middle)
        self.assertEqual(self.ids(page.records), [1, 3])  # created in the first minute after 00:00 GMT
        (page,) = self.listing(PRODUCTS_BY_CREATION, start=middle)
        self.assertEqual(self.ids(page.records), [2])
        self.assertNotIn("dates_are_gmt", self.woo.asked[-1].query)
        self.assertEqual(self.woo.asked[-1].query["after"], "2026-12-01T07:09:59")

    def test_webhooks_are_read_and_their_address_is_masked(self) -> None:
        address = "https://connector.example.com/webhooks/woocommerce/PRIVATE-KEY"
        row = {"id": 1, "status": "paused", "topic": "order.updated", "delivery_url": address, "secret": "S"}
        self.store.webhooks = [row]
        (found,) = self.client.webhooks(self.acme, self.shop, 30)
        self.assertEqual((found.topic, found.status, found.address.reveal()), ("order.updated", "paused", address))
        self.assertNotIn("PRIVATE-KEY", repr(found))
        self.store.webhooks = [row | {"status": None}]
        with self.assertRaises(TemporaryError):
            self.client.webhooks(self.acme, self.shop, 30)

    def test_page_names_the_length_of_the_whole_list(self) -> None:
        self.assertEqual([page.total for page in self.listing()], [250] * 3)

    def test_long_run_of_hidden_objects_is_named(self) -> None:
        self.store.unloadable = set(range(5, 110))
        with self.assertRaisesRegex(UnstableList, "does not show several rows in a run"):
            self.collect(self.listing())

    def test_many_objects_change_during_the_read(self) -> None:
        """Half of the first page moves to the end, so the second page starts too far back in the old order."""

        def change() -> None:
            for row in self.store.orders[:50]:
                row["date_modified_gmt"] = when(5000 + row["id"])

        self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
        self.change_after(1, change)
        found, problems, _ = self.collect(self.listing(ORDERS_BY_UPDATE))
        self.assertEqual(set(found), set(range(1, 251)))
        self.assertEqual((len(found), len(problems)), (300, 1))

    def test_known_row_that_has_moved_is_no_anchor(self) -> None:
        """All rows of the first page change. The next page then starts with known ids, but at another place."""

        def change() -> None:
            for row in self.store.orders:
                if row["id"] <= 100:
                    row["date_modified_gmt"] = when(5000 + row["id"])

        # 190 rows: after the change, offset 90 shows the first page again, and 101 to 190 are in front of it.
        self.store.orders = [order(number, seconds=number) for number in range(1, 191)]
        self.change_after(1, change)
        found, problems, _ = self.collect(self.listing(ORDERS_BY_UPDATE))
        self.assertEqual(set(found), set(range(1, 191)))
        self.assertEqual(len(problems), 1)

    def test_objects_that_the_shop_cannot_show_are_reported(self) -> None:
        for number, pages in ((5, [True, False, False]), (150, [False, True, False]), (250, [False, False, True])):
            with self.subTest(number=number):
                self.store.unloadable = {number}
                pages_found = list(self.listing())
                self.assertEqual([page.hidden for page in pages_found], pages)
                found = [one for page in pages_found for one in self.ids(page.records)]
                self.assertEqual(found, [one for one in range(1, 251) if one != number])
                self.assertIn("orders: the shop counts more objects than it shows", self.log.getvalue())

    def test_many_hidden_objects_do_not_stop_the_list(self) -> None:
        """All rows of the usual overlap are hidden, so the next page has to start further back."""
        self.store.unloadable = set(range(88, 105))
        found, problems, hidden = self.collect(self.listing())
        self.assertEqual((found, hidden), ([n for n in range(1, 251) if n not in self.store.unloadable], True))
        self.assertEqual(problems, [])

    # --- lists that would never end ---

    def test_shop_that_does_not_obey_the_offset(self) -> None:
        for count in (150, 190, 191, 250, 290):
            for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
                with self.subTest(count=count, query=query.name):
                    self.store.orders = [order(number, seconds=number) for number in range(1, count + 1)]
                    self.store.ignores = {"offset"}
                    listing = self.listing(query)
                    next(listing)
                    for _ in range(11):
                        self.fails(TemporaryError, lambda listing=listing: next(listing))
                    sent = len(self.woo.asked)
                    for _ in range(2):  # and asking again does not end the list quietly
                        self.fails(UnstableList, lambda listing=listing: next(listing))
                    self.assertEqual(len(self.woo.asked), sent)

    def test_shop_that_does_not_obey_the_order(self) -> None:
        self.store.ignores = {"orderby", "order"}
        self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
        for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
            self.fails(TemporaryError, lambda query=query: next(self.listing(query)), "not in the order")

    def test_list_that_always_loses_its_beginning(self) -> None:
        """Every second answer can be used, so only a count of the troubles ends it."""
        self.store.orders = [order(number) for number in range(1, 5001)]

        def change() -> None:
            del self.store.orders[:40]

        self.woo.then = [change] * 200
        listing = self.listing()
        with self.assertRaises(UnstableList), mock.patch.object(woocommerce_client, "MAX_TROUBLES", 3):
            self.collect(listing)
        self.assertLess(len(self.woo.asked), 20)

    def test_list_that_grows_for_ever(self) -> None:
        def grow() -> None:
            last = self.store.orders[-1]["id"]
            self.store.orders += [order(last + step, seconds=last + step) for step in range(1, 201)]

        for query in (ORDERS_BY_CREATION, ORDERS_BY_UPDATE):
            with self.subTest(query=query.name), mock.patch.object(woocommerce_client, "MAX_OBJECTS", 500):
                self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
                self.woo.then = [grow] * 50
                self.fails(TooManyObjects, lambda query=query: self.collect(self.listing(query)), "500 objects or more")

    def test_same_objects_that_change_for_ever(self) -> None:
        """The number of objects stays the same, so the limit counts what was handed out."""
        clock = [10_000]

        def change() -> None:
            for row in sorted(self.store.orders, key=lambda row: row["date_modified_gmt"])[:9]:
                clock[0] += 1
                row["date_modified_gmt"] = when(clock[0])

        self.store.orders = [order(number, seconds=number) for number in range(1, 111)]
        self.woo.hold = lambda _: change()
        with mock.patch.multiple(woocommerce_client, MAX_OBJECTS=150, PER_PAGE=20):
            self.fails(TooManyObjects, lambda: self.collect(self.listing(ORDERS_BY_UPDATE)))

    def test_list_that_ends_at_the_limit_does_not_count_as_whole(self) -> None:
        self.store.orders = self.store.orders[:190]
        with mock.patch.object(woocommerce_client, "MAX_OBJECTS", 190):
            listing = self.listing()
            self.assertFalse(next(listing).last)
            for _ in range(2):
                self.fails(TooManyObjects, lambda: next(listing))
        with mock.patch.object(woocommerce_client, "MAX_OBJECTS", 191):
            self.assertEqual([page.last for page in self.listing()], [False, True])
        self.assertEqual(woocommerce_client.MAX_OBJECTS, 25_000)


class FieldTest(TestCase):
    """The names themselves, without a server."""

    # A new name here needs a look at docs/data-model.md, "What is not stored". `name` is the title of a product.
    ALLOWED = set(
        """
        id number status currency total date_created_gmt date_modified_gmt refunds line_items
        name product_id variation_id sku quantity price subtotal topic delivery_url
        type parent_id manage_stock stock_quantity stock_status date_modified
        """.split()
    )

    def test_no_personal_field_and_nothing_unknown(self) -> None:
        for fields in (woocommerce_client.ORDER, woocommerce_client.STOCK, woocommerce_client.PRODUCT):
            self.check(fields)
        self.check(woocommerce_client.VARIATION)
        self.check(woocommerce_client.WEBHOOK)
        for query in LISTINGS:
            self.check(query.fields)

    def check(self, fields) -> None:
        names = set(fields) | {name for inner in fields.values() for name in inner or ()}
        self.assertEqual(names - self.ALLOWED, set())

    def test_client_only_reads(self) -> None:
        source = Path(woocommerce_client.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("http.request("), 1)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertNotIn(f'"{method}"', source)
