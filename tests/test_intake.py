"""The webhook intake over real HTTP (Waitress) and a real Postgres, as connector_app.

The bodies are synthetic. Their shape follows the official pages:
  * Shopify headers: https://shopify.dev/docs/apps/build/webhooks/delivery-structure#headers
  * Shopify sample payloads per topic: https://shopify.dev/docs/api/webhooks/latest
  * WooCommerce headers, signature and delete body (deliver, generate_signature, build_payload):
    https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php
"""

import base64
import hashlib
import hmac
import http.client
import logging
import os
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest import mock
from uuid import UUID

import psycopg
from cryptography.fernet import Fernet

from commerce_connector import credentials, db, intake
from commerce_connector.secret_box import KEYS_VARIABLE, Secret, SecretBox
from support import MigratedDatabaseTest

# Spaces and an escape that a JSON library would not write again: only the raw bytes fit the signature.
PERSONAL = ("Example Buyer", "buyer@example.com", "1 Example Street", "555-0100", "leave it at the door")
PERSONAL_FIELDS = (
    b'"email" : "buyer@example.com",  "note": "leave it at the door", "caf\\u00e9": 1.50, '
    b'"billing_address": {"name": "Example Buyer", "address1": "1 Example Street", "phone": "555-0100"}'
)
SHOPIFY_ORDER = b'{ "id": 820000000000000001,  "updated_at": "2026-12-28T05:00:00-05:00", ' + PERSONAL_FIELDS + b"}"
SHOPIFY_STOCK = (
    b'{"inventory_item_id": 271000000000000001, "location_id": 24000001, "available": 10,'
    b' "updated_at": "2026-12-28T05:00:00-05:00"}'
)
TEN_O_CLOCK = datetime(2026, 12, 28, 10, tzinfo=UTC)
DELIVERY_ID = "0123456789abcdef0123456789abcdef"


def woocommerce_order(order_id: int = 1001, modified: str = "2026-12-28T10:00:00") -> bytes:
    text = '{ "id": %d,  "date_modified": "2026-12-28T17:00:00", "date_modified_gmt": "%s", ' % (order_id, modified)
    return text.encode() + PERSONAL_FIELDS + b"}"


def sign(secret: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


class LogRecorder(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        # format() also adds the traceback, so a secret in an exception is found too.
        self.lines.append(self.format(record))


class IntakeTest(MigratedDatabaseTest):
    """Two tenants, each with one shop per platform, and a running server."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.app_secret, cls.old_app_secret = secrets.token_hex(32), secrets.token_hex(32)
        cls.box = SecretBox([Secret(Fernet.generate_key().decode())])
        cls.port = cls.start_server([Secret(cls.app_secret), Secret(cls.old_app_secret)])

    @classmethod
    def start_server(cls, shopify_secrets: list[Secret]) -> int:
        server = intake.create_server(intake.create_app(shopify_secrets, cls.box, cls.dbname), port=0)
        thread = threading.Thread(target=cls.run_server, args=(server,), daemon=True)
        thread.start()

        def stop() -> None:
            server.task_dispatcher.shutdown()
            server.close()
            thread.join(timeout=5)

        cls.addClassCleanup(stop)
        return server.effective_port

    @staticmethod
    def run_server(server) -> None:
        try:
            server.run()
        except OSError:
            pass  # stop() closes the socket under the loop

    # The real limits are short, so a busy test machine could turn them into a 503.
    # Only the test that measures the limits uses the real ones.
    limits = {"DATABASE_DEADLINE_SECONDS": 20, "CONNECT_TIMEOUT_SECONDS": 20, "STATEMENT_TIMEOUT_MS": 20_000}

    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.multiple(intake, **self.limits)
        patch.start()
        self.addCleanup(patch.stop)
        self.acme, self.example = self.add_tenant("acme"), self.add_tenant("example-co")
        self.acme_woo, self.example_woo = self.add_shop(self.acme, "acme"), self.add_shop(self.example, "example-co")
        self.acme_shopify = self.add_shop(self.acme, "acme-shopify", platform="shopify")
        self.example_shopify = self.add_shop(self.example, "example-shopify", platform="shopify")
        self.acme_secret, self.example_secret = secrets.token_hex(24), secrets.token_hex(24)
        self.set_secret(self.acme, self.acme_woo, self.acme_secret)
        self.set_secret(self.example, self.example_woo, self.example_secret)

        self.log = LogRecorder()
        root = logging.getLogger()
        level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, self.log)

    def set_secret(self, tenant: UUID, shop: UUID, secret: str, **options) -> None:
        with db.tenant_transaction(self.app, tenant):
            credentials.store_webhook_secret(self.app, self.box, tenant, shop, Secret(secret), **options)

    def post(self, path: str, body: bytes, headers: dict, port: int | None = None) -> tuple[int, str]:
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=15)
        try:
            conn.request("POST", path, body, {name: value for name, value in headers.items() if value is not None})
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def shopify(self, body: bytes = SHOPIFY_ORDER, secret: str | None = None, port=None, **changes) -> int:
        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Topic": "orders/updated",
            "X-Shopify-Hmac-Sha256": sign(secret or self.app_secret, body),
            "X-Shopify-Shop-Domain": "acme-shopify.example.com",
            "X-Shopify-Webhook-Id": "b0000000-0000-4000-8000-000000000001",
        }
        headers |= {f"X-Shopify-{name.replace('_', '-')}": value for name, value in changes.items()}
        return self.post("/webhooks/shopify", body, headers, port)[0]

    def woocommerce(self, body=None, secret=None, key="key-acme", **changes) -> int:
        return self.woocommerce_answer(body, secret, key, **changes)[0]

    def woocommerce_answer(self, body=None, secret=None, key="key-acme", **changes) -> tuple[int, str]:
        body = woocommerce_order() if body is None else body
        headers = {
            "Content-Type": "application/json",
            "X-WC-Webhook-Topic": "order.updated",
            "X-WC-Webhook-Signature": sign(secret or self.acme_secret, body),
            "X-WC-Webhook-Delivery-ID": DELIVERY_ID,
        }
        headers |= {f"X-WC-Webhook-{name.replace('_', '-')}": value for name, value in changes.items()}
        return self.post(f"/webhooks/woocommerce/{key}", body, headers)

    def events(self, tenant: UUID | None = None) -> list[tuple]:
        return self.as_tenant(
            tenant or self.acme,
            """
            select shop_id, delivery_key, topic, source_id, source_location_id, source_updated_at
            from raw_event order by id
            """,
        )

    def warnings(self) -> list[str]:
        return [line for line in self.log.lines if line.startswith("WARNING commerce_connector.intake")]

    def assert_nothing_stored(self) -> None:
        # As superuser, so that a row of any tenant is found.
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            self.assertEqual(admin.execute("select count(*) from raw_event").fetchone(), (0,))


class StoreTest(IntakeTest):
    def test_shopify_order(self) -> None:
        self.assertEqual(self.shopify(), 200)
        key = "b0000000-0000-4000-8000-000000000001"
        self.assertEqual(
            self.events(), [(self.acme_shopify, key, "orders/updated", "820000000000000001", None, TEN_O_CLOCK)]
        )

    def test_shopify_stock_keeps_item_and_location(self) -> None:
        self.assertEqual(self.shopify(SHOPIFY_STOCK, Topic="inventory_levels/update"), 200)
        # A disconnect event has no time.
        gone = b'{"inventory_item_id": 271000000000000001, "location_id": 24000001}'
        self.assertEqual(self.shopify(gone, Topic="inventory_levels/disconnect", Webhook_Id="second"), 200)
        rows = [row[2:] for row in self.events()]
        ids = ("271000000000000001", "24000001")
        self.assertEqual(
            rows,
            [("inventory_levels/update", *ids, TEN_O_CLOCK), ("inventory_levels/disconnect", *ids, None)],
        )

    def test_woocommerce_order(self) -> None:
        self.assertEqual(self.woocommerce(), 200)
        key = f"{DELIVERY_ID}|1001|2026-12-28T10:00:00+00:00"
        self.assertEqual(self.events(), [(self.acme_woo, key, "order.updated", "1001", None, TEN_O_CLOCK)])

    def test_shop_domain_is_compared_in_lower_case(self) -> None:
        self.assertEqual(self.shopify(Shop_Domain="Acme-Shopify.Example.com"), 200)

    def test_every_supported_topic_is_stored(self) -> None:
        for topic in sorted(intake.SHOPIFY_TOPICS):
            body = SHOPIFY_STOCK if topic.startswith("inventory") else SHOPIFY_ORDER
            self.assertEqual(self.shopify(body, Topic=topic, Webhook_Id=topic), 200)
        for number, topic in enumerate(sorted(intake.WOOCOMMERCE_TOPICS)):
            self.assertEqual(self.woocommerce(woocommerce_order(number + 1), Topic=topic), 200)
        self.assertCountEqual([row[2] for row in self.events()], intake.SHOPIFY_TOPICS | intake.WOOCOMMERCE_TOPICS)

    def test_unsupported_topic_is_answered_and_not_stored(self) -> None:
        self.assertEqual(self.shopify(Topic="customers/update"), 200)
        status, text = self.woocommerce_answer(Topic="customer.updated")
        self.assertEqual((status, text), (200, "ignored: this topic is not supported\n"))
        for malformed in ("order.updated buyer@example.com", "x" * 65, "Order.Updated"):
            self.assertEqual(self.woocommerce(Topic=malformed), 200)
            self.assertNotIn(malformed, "\n".join(self.log.lines))
        self.assert_nothing_stored()
        start, end = "WARNING commerce_connector.intake shop", "was ignored"
        text = "a delivery with the unsupported topic"
        self.assertEqual(
            self.warnings(),
            [f"{start} {self.acme_shopify}: {text} customers/update {end}"]
            + [f"{start} {self.acme_woo}: {text} customer.updated {end}"]
            + [f"{start} {self.acme_woo}: {text} (malformed) {end}"] * 3,
        )

    def test_events_of_a_shop_that_is_not_active_are_stored_and_wait(self) -> None:
        for number, status in enumerate(("paused", "authorize_again"), start=1):
            with self.subTest(status=status):
                self.as_tenant(self.acme, "update shop set status = %s", (status,))
                self.assertEqual(self.shopify(Webhook_Id=status), 200)
                self.assertEqual(self.woocommerce(woocommerce_order(number)), 200)
                self.assertEqual(len(self.events()), 2 * number)
        self.assertIsNone(self.app.execute("select * from claim_event(interval '1 minute', 3)").fetchone())


class SignatureTest(IntakeTest):
    def test_changed_body(self) -> None:
        self.assertEqual(self.shopify(Hmac_Sha256=sign(self.app_secret, SHOPIFY_ORDER + b" ")), 401)
        self.assertEqual(self.woocommerce(Signature=sign(self.acme_secret, woocommerce_order() + b" ")), 401)
        self.assert_nothing_stored()

    def test_wrong_secret(self) -> None:
        stranger = secrets.token_hex(32)
        self.assertEqual(self.shopify(secret=stranger), 401)
        self.assertEqual(self.woocommerce(secret=stranger), 401)
        self.assert_nothing_stored()

    def test_missing_or_malformed_signature_header(self) -> None:
        hexadecimal = hmac.new(self.app_secret.encode(), SHOPIFY_ORDER, hashlib.sha256).hexdigest()
        for value in (None, "", "not base64 at all", "\xe9", hexadecimal):
            with self.subTest(value=value):
                self.assertEqual(self.shopify(Hmac_Sha256=value), 401)
                self.assertEqual(self.woocommerce(Signature=value), 401)
        self.assert_nothing_stored()

    def test_signature_comes_before_everything_else_in_the_request(self) -> None:
        # Not JSON, no topic, no shop: still the 401 of a wrong signature.
        nothing = {"Hmac_Sha256": "wrong", "Topic": None, "Shop_Domain": None, "Webhook_Id": None}
        self.assertEqual(self.shopify(b"not json", **nothing), 401)
        self.assertEqual(self.woocommerce(b"not json", Signature="wrong", Topic=None, Delivery_ID=None), 401)

    def test_woocommerce_ping_without_signature(self) -> None:
        # deliver_ping sends a form body and none of the webhook headers.
        self.assertEqual(self.post("/webhooks/woocommerce/key-acme", b"webhook_id=7", {})[0], 401)
        self.assert_nothing_stored()

    def test_old_and_new_shopify_secret_are_accepted(self) -> None:
        self.assertEqual(self.shopify(secret=self.app_secret, Webhook_Id="new"), 200)
        self.assertEqual(self.shopify(secret=self.old_app_secret, Webhook_Id="old"), 200)
        self.assertEqual(len(self.events()), 2)

    def test_old_and_new_woocommerce_secret_are_accepted_until_the_old_one_expires(self) -> None:
        old, new = self.acme_secret, secrets.token_hex(24)
        previous = {"kind": credentials.WEBHOOK_SECRET_PREVIOUS}
        later = datetime.now(UTC) + timedelta(hours=1)
        self.set_secret(self.acme, self.acme_woo, old, expires_at=later, **previous)
        self.set_secret(self.acme, self.acme_woo, new)
        self.assertEqual(self.woocommerce(woocommerce_order(1), secret=old), 200)
        self.assertEqual(self.woocommerce(woocommerce_order(2), secret=new), 200)
        self.assertEqual([row[3] for row in self.events()], ["1", "2"])

        self.set_secret(self.acme, self.acme_woo, old, expires_at=later - timedelta(hours=2), **previous)
        self.assertEqual(self.woocommerce(woocommerce_order(3), secret=old), 401)
        self.assertEqual(self.woocommerce(woocommerce_order(4), secret=new), 200)

    def test_without_a_shopify_secret_nothing_is_accepted(self) -> None:
        port = self.start_server([])
        self.assertEqual(self.shopify(port=port), 503)
        self.assert_nothing_stored()


class ShopLookupTest(IntakeTest):
    def test_unknown_woocommerce_key_looks_like_a_wrong_signature(self) -> None:
        wrong_signature = self.woocommerce_answer(secret=secrets.token_hex(24))
        self.assertEqual(wrong_signature[0], 401)
        for key in ("key-unknown", "acme-shopify.example.com", "%00", "%ff", "a" * 5000, "key%20acme"):
            with self.subTest(key=key[:30]):
                self.assertEqual(self.woocommerce_answer(key=key), wrong_signature)
        self.assert_nothing_stored()

    def test_unknown_woocommerce_key_takes_the_same_steps_as_a_known_one(self) -> None:
        def steps(key: str) -> tuple[list, int, list]:
            def watch(target, name: str):
                # The real function still runs.
                return mock.patch.object(target, name, autospec=True, side_effect=getattr(target, name))

            with (
                watch(psycopg.Connection, "execute") as execute,
                watch(SecretBox, "decrypt") as decrypt,
                watch(intake, "signature_is_valid") as check,
            ):
                self.assertEqual(self.woocommerce(key=key, secret="wrong"), 401)
            queries = [call.args[1] for call in execute.call_args_list]
            secrets_checked = [len(call.args[2]) for call in check.call_args_list]
            return queries, decrypt.call_count, secrets_checked

        known = steps("key-acme")
        self.assertEqual(known[1:], (1, [1]))
        self.assertEqual(steps("key-unknown"), known)
        self.assertEqual(steps("%00"), known)

    def test_unknown_shopify_shop(self) -> None:
        self.assertEqual(self.shopify(Shop_Domain="unknown.example.com"), 404)
        # A WooCommerce key is not a Shopify shop.
        self.assertEqual(self.shopify(Shop_Domain="key-acme"), 404)
        self.assert_nothing_stored()

    def test_delivery_of_one_tenant_never_reaches_another(self) -> None:
        # Signed by the shop of acme, sent to the address of example-co, and with false headers.
        self.assertEqual(self.woocommerce(key="key-example-co"), 401)
        self.assert_nothing_stored()
        self.assertEqual(self.woocommerce(Source="https://example-co.example.com/", ID="1"), 200)
        self.assertEqual(self.shopify(), 200)
        self.assertEqual({row[0] for row in self.events(self.acme)}, {self.acme_woo, self.acme_shopify})
        self.assertEqual(self.events(self.example), [])

    def test_stored_secret_that_cannot_be_used_looks_like_a_wrong_signature(self) -> None:
        # Encrypted with the right key, but not in the form that this version writes.
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute("update shop_credential set ciphertext = %s", (self.box._fernet.encrypt(b"{}"),))
        self.assertEqual(self.woocommerce(), 401)
        self.assertIn(f"key id {self.box.key_id}", "\n".join(self.log.lines))

    def test_row_names_the_key_that_encrypted_it(self) -> None:
        # The rotation counts these ids before an old key is removed.
        rows = self.as_tenant(self.acme, "select key_id from shop_credential")
        self.assertEqual(rows, [(self.box.key_id,)])

    def test_ciphertext_copied_to_another_shop_is_refused(self) -> None:
        # With row level security in place only a superuser can copy between tenants.
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute(
                """
                update shop_credential set ciphertext = (select ciphertext from shop_credential where shop_id = %s)
                where shop_id = %s
                """,
                (self.acme_woo, self.example_woo),
            )
        self.assertEqual(self.woocommerce(key="key-example-co", secret=self.acme_secret), 401)
        self.assertEqual(self.woocommerce(key="key-example-co", secret=self.example_secret), 401)
        self.assert_nothing_stored()
        self.assertIn("encrypted for another shop", "\n".join(self.log.lines))


class DuplicateTest(IntakeTest):
    def test_same_delivery_twice_stores_one_event(self) -> None:
        for _ in range(2):
            self.assertEqual(self.shopify(), 200)
            self.assertEqual(self.woocommerce(), 200)
        self.assertCountEqual([row[0] for row in self.events()], [self.acme_shopify, self.acme_woo])

    def test_same_delivery_at_the_same_time_stores_one_event(self) -> None:
        senders = 8
        start = threading.Barrier(senders)
        answers: list[int] = []

        def send() -> None:
            start.wait(timeout=20)
            answers.append(self.woocommerce())

        threads = [threading.Thread(target=send) for _ in range(senders)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(answers, [200] * senders, self.log.lines)
        self.assertEqual(len(self.events()), 1)

    def test_same_delivery_while_the_first_is_not_committed_yet(self) -> None:
        key = "b0000000-0000-4000-8000-000000000001"
        other = self.connect()
        answers: list[int] = []
        thread = threading.Thread(target=lambda: answers.append(self.shopify()))
        with db.tenant_transaction(other, self.acme):
            other.execute(
                """
                insert into raw_event (tenant_id, shop_id, delivery_key, topic, source_id)
                values (%s, %s, %s, 'orders/updated', '1')
                """,
                (self.acme, self.acme_shopify, key),
            )
            thread.start()
            thread.join(timeout=0.3)
            self.assertEqual(answers, [], "the outcome of the first insert is still open")
        thread.join(timeout=10)
        self.assertEqual(answers, [200])
        self.assertEqual(len(self.events()), 1)

    def test_two_woocommerce_orders_with_one_delivery_id(self) -> None:
        self.assertEqual(self.woocommerce(woocommerce_order(1001)), 200)
        self.assertEqual(self.woocommerce(woocommerce_order(1002)), 200)
        self.assertEqual([row[3] for row in self.events()], ["1001", "1002"])

    def test_every_part_of_the_woocommerce_key_counts(self) -> None:
        self.assertEqual(self.woocommerce(), 200)
        self.assertEqual(self.woocommerce(woocommerce_order(modified="2026-12-28T10:00:01")), 200)
        self.assertEqual(self.woocommerce(Delivery_ID="another"), 200)
        self.assertEqual(len(self.events()), 3)

    def test_woocommerce_delete_without_a_time(self) -> None:
        for _ in range(2):
            self.assertEqual(self.woocommerce(b'{"id":1001}', Topic="order.deleted"), 200)
        key = f"{DELIVERY_ID}|1001|none"
        self.assertEqual(self.events(), [(self.acme_woo, key, "order.deleted", "1001", None, None)])

    def test_one_shopify_delivery_id_in_two_shops(self) -> None:
        self.assertEqual(self.shopify(), 200)
        self.assertEqual(self.shopify(Shop_Domain="example-shopify.example.com"), 200)
        self.assertEqual([row[0] for row in self.events(self.acme)], [self.acme_shopify])
        self.assertEqual([row[0] for row in self.events(self.example)], [self.example_shopify])


class MalformedRequestTest(IntakeTest):
    def test_signed_body_that_cannot_be_used(self) -> None:
        bodies = [b"", b"not json", b'{"id": 1', b"[1]", b"1", b"null", b'"text"', b"\xff\xfe", b"[" * 200_000, b"{}"]
        bodies += [b'{"id": %s}' % value for value in (b"null", b"true", b"-1", b"1.5", b'""', b'"a b"', b"{}", b"[]")]
        bodies += [b'{"id": %s}' % (b"9" * length) for length in (21, 5000)]
        bodies += [b'{"id": "1\\u0000"}']
        for value in (b"5", b'"soon"', b'"2026-13-01T00:00:00Z"', b'"0001-01-01T00:00:00+23:00"', b"{}"):
            bodies.append(b'{"id": 1, "updated_at": %s, "date_modified_gmt": %s}' % (value, value))
        for body in bodies:
            with self.subTest(body=body[:60]):
                self.assertEqual(self.shopify(body), 400)
                self.assertEqual(self.woocommerce(body), 400)
        self.assert_nothing_stored()

    def test_refused_signed_delivery_leaves_a_warning_with_the_reason(self) -> None:
        # What WooCommerce signs when its own read of the order fails (get_endpoint_data does not check).
        error = b'{"code":"woocommerce_rest_shop_order_invalid_id","message":"Invalid ID.","data":{"status":404}}'
        self.assertEqual(self.woocommerce(error), 400)
        self.assertEqual(self.shopify(b'{"id": "buyer@example.com"}'), 400)
        self.assertEqual(self.shopify(Shop_Domain="two words"), 400)
        self.assertEqual(self.shopify(Shop_Domain="unknown.example.com"), 404)
        refused = "a signed delivery was refused with"
        self.assertEqual(
            [line.removeprefix("WARNING commerce_connector.intake ") for line in self.warnings()],
            [
                f"shop {self.acme_woo}: {refused} 400: The field id is missing or is not an id.",
                f"shop {self.acme_shopify}: {refused} 400: The field id is missing or is not an id.",
                f"shop unknown: {refused} 400: The header X-Shopify-Shop-Domain is missing or malformed.",
                f"shop unknown: {refused} 404: This shop is not connected.",
            ],
        )

    def test_unsigned_request_leaves_no_warning(self) -> None:
        self.assertEqual(self.woocommerce(b"{}", Signature="wrong"), 401)
        self.assertEqual(self.shopify(b"{}", Hmac_Sha256="wrong"), 401)
        self.assertEqual(self.warnings(), [])

    def test_stock_event_needs_item_and_location(self) -> None:
        for body in (b'{"inventory_item_id": 1}', b'{"location_id": 1}', b'{"id": 1, "location_id": 1}'):
            with self.subTest(body=body):
                self.assertEqual(self.shopify(body, Topic="inventory_levels/update"), 400)
        self.assert_nothing_stored()

    def test_missing_or_malformed_headers(self) -> None:
        for value in (None, "", "two words", "x" * 201, "\xe9"):
            with self.subTest(value=value):
                self.assertEqual(self.shopify(Webhook_Id=value), 400)
                self.assertEqual(self.woocommerce(Delivery_ID=value), 400)
        for value in (None, "", "two words", "x" * 300, "\xe9"):
            with self.subTest(domain=value):
                self.assertEqual(self.shopify(Shop_Domain=value), 400)
        self.assertEqual(self.shopify(Topic=None), 400)
        self.assertEqual(self.woocommerce(Topic=None), 400)
        self.assert_nothing_stored()

    def test_other_methods_and_paths(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        self.addCleanup(conn.close)
        cases = {("GET", "/webhooks/shopify"): 405, ("GET", "/webhooks/woocommerce/key-acme"): 405, ("POST", "/"): 404}
        for (method, path), status in cases.items():
            with self.subTest(method=method, path=path):
                conn.request(method, path)
                response = conn.getresponse()
                response.read()
                self.assertEqual(response.status, status)

    def test_body_size_limit(self) -> None:
        fits = SHOPIFY_ORDER.ljust(intake.MAX_BODY_BYTES)
        with mock.patch("tempfile.TemporaryFile", side_effect=AssertionError) as file:
            self.assertEqual(self.shopify(fits), 200)
        file.assert_not_called()  # the body stays in memory and never reaches the disk
        self.assertEqual(self.shopify(fits + b" ", Webhook_Id="too-large"), 413)
        self.assertEqual(len(self.events()), 1)

    def test_body_size_limit_without_content_length(self) -> None:
        def chunked(body: bytes, delivery_id: str) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            self.addCleanup(conn.close)
            headers = {
                "Transfer-Encoding": "chunked",
                "X-Shopify-Topic": "orders/updated",
                "X-Shopify-Hmac-Sha256": sign(self.app_secret, body),
                "X-Shopify-Shop-Domain": "acme-shopify.example.com",
                "X-Shopify-Webhook-Id": delivery_id,
            }
            step = 256 * 1024
            parts = (body[at : at + step] for at in range(0, len(body), step))
            conn.request("POST", "/webhooks/shopify", parts, headers, encode_chunked=True)
            return conn.getresponse().status

        self.assertEqual(chunked(SHOPIFY_ORDER, "small"), 200)
        self.assertEqual(chunked(SHOPIFY_ORDER.ljust(intake.MAX_BODY_BYTES + 1), "too-large"), 413)
        self.assertEqual([row[1] for row in self.events()], ["small"])

    def test_endless_body_is_stopped_while_it_comes_in(self) -> None:
        chunk = b"10000\r\n" + b" " * 0x10000 + b"\r\n"
        with socket.create_connection(("127.0.0.1", self.port), timeout=15) as conn:
            conn.sendall(b"POST /webhooks/shopify HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n")
            with self.assertRaises(ConnectionError):
                for _ in range(10 * intake.MAX_BODY_BYTES // 0x10000):
                    conn.sendall(chunk)


class TimeLimitTest(IntakeTest):
    limits = {name: getattr(intake, name) for name in IntakeTest.limits}

    def test_database_that_does_not_answer_in_time(self) -> None:
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin, admin.transaction():
            admin.execute("lock table raw_event in access exclusive mode")
            started = time.monotonic()
            self.assertEqual(self.shopify(), 503)
            self.assertLess(time.monotonic() - started, 5, "Shopify waits 5 s for the whole request")
        self.assert_nothing_stored()


class SilentDatabaseTest(IntakeTest):
    """The connection to Postgres stays open, but nothing comes back any more.

    The real limits apply while the database is silent. The requests after that use the limits of the
    other tests, so that a busy machine cannot fail them.
    """

    def setUp(self) -> None:
        super().setUp()
        self.proxy = SilentProxy()
        self.addCleanup(self.proxy.close)
        patch = mock.patch.dict(os.environ, {"CONNECTOR_DB_PORT": str(self.proxy.port)})
        patch.start()
        self.addCleanup(patch.stop)

    def assert_503_in_time(self, silent_from: str, send) -> None:
        self.proxy.silent_from = silent_from
        with mock.patch.multiple(intake, **TimeLimitTest.limits):
            started = time.monotonic()
            self.assertEqual(send(), 503)
            seconds = time.monotonic() - started
        self.assertLess(seconds, 4.5, "Shopify waits 5 s for the whole request")
        print(f"\n  silent from {silent_from}: 503 after {seconds:.2f} s", file=sys.stderr)
        self.proxy.silent_from = "never"

    def test_silent_at_connect(self) -> None:
        self.assert_503_in_time("connect", self.shopify)
        self.assert_nothing_stored()

    def test_silent_at_a_query(self) -> None:
        self.assert_503_in_time("query", self.shopify)
        self.assert_503_in_time("query", self.woocommerce)
        self.assert_nothing_stored()

    def test_silent_before_the_commit_arrives(self) -> None:
        self.assert_503_in_time("commit", self.shopify)
        self.assert_nothing_stored()
        self.assertEqual(self.shopify(), 200)
        self.assertEqual(len(self.events()), 1)

    def test_silent_after_the_commit_arrived(self) -> None:
        self.assert_503_in_time("answer to commit", self.woocommerce)
        self.assertEqual(len(self.events()), 1, "the commit happened, only its answer is lost")
        self.assertEqual(self.woocommerce_answer(), (200, "already stored\n"))
        self.assertEqual(len(self.events()), 1)

    def test_more_silent_requests_than_threads(self) -> None:
        self.proxy.silent_from = "commit"
        answers: list[int] = []
        senders = intake.THREADS + 2
        threads = [
            threading.Thread(target=lambda number=number: answers.append(self.shopify(Webhook_Id=f"silent-{number}")))
            for number in range(senders)
        ]
        with mock.patch.multiple(intake, **TimeLimitTest.limits):
            for thread in threads:
                thread.start()
            deadline = time.monotonic() + 10
            while self.proxy.silent < intake.THREADS and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertGreaterEqual(self.proxy.silent, intake.THREADS, "every thread of the server must be waiting")
        self.assertEqual(answers, [], "they must all wait at the same time")
        self.proxy.silent_from = "never"
        started = time.monotonic()
        self.assertEqual(self.shopify(), 200)
        self.assertLess(time.monotonic() - started, 4.5, "Shopify waits 5 s for the whole request")
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(answers), senders)
        self.assertEqual(answers.count(503), intake.THREADS)

    def test_no_connection_and_no_thread_is_left(self) -> None:
        before = threading.active_count()
        self.assert_503_in_time("commit", self.shopify)
        self.assertEqual(self.proxy.open_after(seconds=2), 0)
        # The proxy uses one thread, which was there before.
        self.assertEqual(threading.active_count(), before)


class SilentProxy:
    """A TCP proxy in front of Postgres that can stop to pass data on without closing a connection."""

    # What the client sends when a case begins. Without TLS, SQL is readable on the wire.
    MARKS = {"connect": b"", "query": b"find_shop", "commit": b"COMMIT", "answer to commit": b"COMMIT"}

    def __init__(self) -> None:
        self.target = (db.host(), db.port())
        self.silent_from = "never"
        self.silent = 0  # how many connections went silent so far
        self.pairs: dict[socket.socket, socket.socket] = {}
        self.clients: set[socket.socket] = set()
        self.muted: set[socket.socket] = set()
        self.wrote: set[socket.socket] = set()
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=100)
        self.port = self.listener.getsockname()[1]
        self.stopped = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self) -> None:
        while not self.stopped:
            for ready in select.select([self.listener, *self.pairs], [], [], 0.05)[0]:
                if ready is self.listener:
                    client, server = self.listener.accept()[0], socket.create_connection(self.target)
                    self.pairs |= {client: server, server: client}
                    self.clients.add(client)
                elif ready in self.pairs:
                    self.pass_on(ready)
        for connection in (self.listener, *self.pairs):
            connection.close()

    def pass_on(self, source: socket.socket) -> None:
        other = self.pairs[source]
        try:
            data = source.recv(65536)
            if not data:
                raise ConnectionError
            client = source if source in self.clients else other
            if source is client and client not in self.muted:
                if b"insert into raw_event" in data:
                    self.wrote.add(client)
                mark = self.MARKS.get(self.silent_from)
                # WooCommerce also commits after it has read the secrets. Only the commit of the event counts.
                if mark is not None and mark in data and (mark != b"COMMIT" or client in self.wrote):
                    self.muted.add(client)
                    self.silent += 1
                    if self.silent_from == "answer to commit":
                        other.sendall(data)
            if client not in self.muted:
                other.sendall(data)
        except OSError:
            for connection in (source, other):
                connection.close()
                self.pairs.pop(connection, None)
                self.clients.discard(connection)
                self.muted.discard(connection)
                self.wrote.discard(connection)

    def open_after(self, seconds: float) -> int:
        deadline = time.monotonic() + seconds
        while self.pairs and time.monotonic() < deadline:
            time.sleep(0.02)
        return len(self.pairs)

    def close(self) -> None:
        self.stopped = True
        self.thread.join(timeout=5)


class SlowSenderTest(IntakeTest):
    HEAD = b"POST /webhooks/shopify HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\nabc"

    def slow_sender(self, port: int) -> socket.socket:
        conn = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.addCleanup(conn.close)
        conn.sendall(self.HEAD)
        return conn

    def test_many_slow_senders_do_not_block_a_delivery(self) -> None:
        for _ in range(105):
            self.slow_sender(self.port)
        started = time.monotonic()
        self.assertEqual(self.shopify(), 200)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_sender_that_stops_is_disconnected(self) -> None:
        with mock.patch.multiple(intake, CHANNEL_TIMEOUT_SECONDS=1, CLEANUP_INTERVAL_SECONDS=1):
            port = self.start_server([Secret(self.app_secret)])
        self.assertEqual(self.slow_sender(port).recv(1000), b"", "the server closes the connection")

    def test_a_stopped_sender_is_gone_within_half_a_minute(self) -> None:
        self.assertLessEqual(intake.CHANNEL_TIMEOUT_SECONDS + intake.CLEANUP_INTERVAL_SECONDS, 30)


class DatabaseFailureTest(IntakeTest):
    @contextmanager
    def admin(self):
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            yield admin

    def test_database_down(self) -> None:
        with socket.socket() as unused:
            # Bound but not listening, so a connection is refused.
            unused.bind(("127.0.0.1", 0))
            with mock.patch.dict(os.environ, {"CONNECTOR_DB_PORT": str(unused.getsockname()[1])}):
                self.assertEqual(self.shopify(), 503)
                self.assertEqual(self.woocommerce(), 503)
        self.assert_nothing_stored()
        self.assertEqual(self.shopify(), 200, "the same delivery is accepted when the database is back")

    def test_failed_commit_is_never_a_200(self) -> None:
        with self.admin() as admin:
            admin.execute(
                """
                create function refuse() returns trigger language plpgsql as
                $$ begin raise exception 'refused at commit: %', new.source_id; end $$
                """
            )
            admin.execute(
                """
                create constraint trigger refuse after insert on raw_event
                deferrable initially deferred for each row execute function refuse()
                """
            )
            try:
                self.assertEqual(self.shopify(), 503)
                self.assertEqual(self.woocommerce(), 503)
            finally:
                admin.execute("drop function refuse cascade")
        self.assert_nothing_stored()
        self.assertNotIn("820000000000000001", "\n".join(self.log.lines))


class NoProcessingTest(IntakeTest):
    def test_answer_does_not_wait_for_a_worker(self) -> None:
        waiting = self.add_event(self.acme, self.acme_shopify, "D1")
        worker = self.connect()
        with worker.transaction():
            # A worker in the middle of a claim holds the event and the row of the shop.
            claimed = worker.execute("select event_id from claim_event(interval '1 minute', 3)").fetchone()
            self.assertEqual(claimed, (waiting,))
            self.assertEqual(self.shopify(), 200)
        rows = self.as_tenant(
            self.acme, "select status, attempts, claim_token, lease_until from raw_event where id <> %s", (waiting,)
        )
        self.assertEqual(rows, [("pending", 0, None, None)])
        for table in ("product", "variant", "shop_order", "order_line", "inventory_level"):
            self.assertEqual(self.as_tenant(self.acme, f"select id from {table}"), [])


class PrivacyTest(IntakeTest):
    def everything_in_the_database(self) -> str:
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            tables = admin.execute("select tablename from pg_tables where schemaname = 'public'").fetchall()
            return "\n".join(
                row for (table,) in tables for (row,) in admin.execute(f"select t::text from {table} t").fetchall()
            )

    def test_personal_data_reaches_no_table_and_no_log(self) -> None:
        self.assertEqual(self.shopify(), 200)
        self.assertEqual(self.woocommerce(), 200)
        # Also when the delivery is refused or fails.
        self.assertEqual(self.shopify(b'{"id": "buyer@example.com", ' + PERSONAL_FIELDS + b"}"), 400)
        self.assertEqual(self.shopify(b"{" + PERSONAL_FIELDS), 400)
        self.assertEqual(self.woocommerce(Signature="wrong"), 401)
        with mock.patch.object(intake, "shopify_event", side_effect=RuntimeError(PERSONAL[1])):
            self.assertEqual(self.shopify(Webhook_Id="fails"), 500)
        self.assertEqual(len(self.events()), 2)
        stored, logged = self.everything_in_the_database(), "\n".join(self.log.lines)
        self.assertIn("820000000000000001", stored)
        self.assertIn("event stored", logged)
        for value in PERSONAL:
            self.assertNotIn(value, stored)
            self.assertNotIn(value, logged)

    def test_secrets_signatures_and_shop_keys_are_not_logged(self) -> None:
        self.assertEqual(self.shopify(), 200)
        self.assertEqual(self.woocommerce(), 200)
        self.assertEqual(self.woocommerce(Signature="wrong-signature"), 401)
        self.assertEqual(self.woocommerce(key="key-unknown"), 401)
        with mock.patch.object(intake, "woocommerce_event", side_effect=RuntimeError(self.acme_secret)):
            self.assertEqual(self.woocommerce(), 500)
        logged, stored = "\n".join(self.log.lines), self.everything_in_the_database()
        self.assertIn("unexpected RuntimeError", logged)
        hidden = [self.app_secret, self.acme_secret, "key-acme", "key-unknown", "wrong-signature"]
        hidden += [sign(self.app_secret, SHOPIFY_ORDER), sign(self.acme_secret, woocommerce_order())]
        for value in hidden:
            self.assertNotIn(value, logged)
        for value in (self.app_secret, self.acme_secret):
            self.assertNotIn(value, stored)


    def test_waitress_does_not_log_paths(self) -> None:
        # At INFO it logs the path of a request whose sender went away. The root logger is at DEBUG here.
        self.assertGreater(logging.getLogger("waitress").getEffectiveLevel(), logging.INFO)


class StartCommandTest(IntakeTest):
    def test_command_serves_and_logs_no_secret(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        key = Fernet.generate_key().decode()
        environment = os.environ | {
            KEYS_VARIABLE: key,
            intake.SHOPIFY_SECRET_VARIABLE: self.app_secret,
            intake.SHOPIFY_PREVIOUS_SECRET_VARIABLE: self.old_app_secret,
            "CONNECTOR_INTAKE_PORT": str(port),
            "CONNECTOR_DB_NAME": self.dbname,
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "commerce_connector.intake"], env=environment, stderr=subprocess.PIPE, text=True
        )
        try:
            deadline = time.monotonic() + 20
            while True:
                try:
                    status = self.shopify(port=port, secret=self.old_app_secret)
                    # This process has the real time limits, so a busy machine can cause a 503.
                    if status != 503 or time.monotonic() > deadline:
                        break
                except ConnectionRefusedError:
                    self.assertIsNone(process.poll(), "the server stopped")
                    self.assertLess(time.monotonic(), deadline, "the server did not start")
                    time.sleep(0.1)
        finally:
            process.terminate()
            output = process.communicate(timeout=10)[1]
        self.assertEqual(status, 200)
        self.assertEqual(len(self.events()), 1)
        self.assertIn("event stored", output)
        for value in (key, self.app_secret, self.old_app_secret, *PERSONAL):
            self.assertNotIn(value, output)

    def test_settings_that_make_no_sense_are_refused(self) -> None:
        only_previous = {intake.SHOPIFY_SECRET_VARIABLE: "", intake.SHOPIFY_PREVIOUS_SECRET_VARIABLE: self.app_secret}
        remote = {"CONNECTOR_DB_HOST": "db.example.com"}
        undecodable = os.fsdecode(b"abc\xff")
        cases = [
            (only_previous, "SECRET is not"),
            (remote | {"CONNECTOR_DB_APP_PASSWORD": ""}, "Set CONNECTOR_DB_APP_PASSWORD"),
            (remote | {"CONNECTOR_DB_APP_PASSWORD": undecodable}, "CONNECTOR_DB_APP_PASSWORD holds bytes"),
            ({intake.SHOPIFY_SECRET_VARIABLE: undecodable}, "CLIENT_SECRET holds bytes"),
            ({KEYS_VARIABLE: ""}, f"Set {KEYS_VARIABLE}"),
            ({KEYS_VARIABLE: undecodable}, "encryption key 1 is not"),
        ]
        for value in (" " + self.app_secret, self.app_secret + "\n", self.app_secret + "\t"):
            cases.append(({intake.SHOPIFY_SECRET_VARIABLE: value}, "CLIENT_SECRET starts or ends with"))
        for name in ("CONNECTOR_DB_PORT", "CONNECTOR_INTAKE_PORT"):
            for value in ("http-secret-typo", "0", "65536", "80.5", "-1", " ", "9" * 5000, "\u0661"):
                cases.append(({name: value}, f"{name} must be a port number"))
        valid = {KEYS_VARIABLE: Fernet.generate_key().decode(), intake.SHOPIFY_SECRET_VARIABLE: self.app_secret}
        for changes, message in cases:
            with (
                self.subTest(message=message, variables=[*changes]),
                mock.patch.dict(os.environ, valid | changes),
                mock.patch.object(intake, "create_server", side_effect=AssertionError("it started")),
                self.assertRaises(SystemExit) as caught,
            ):
                intake.main()
            text = str(caught.exception.code)
            self.assertIn(message, text)
            for value in changes.values():
                if len(value.strip()) > 3 and value != "db.example.com":
                    self.assertNotIn(value.strip(), text)
