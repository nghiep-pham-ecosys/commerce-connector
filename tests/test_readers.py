"""From an event to the common model: the worker, the clients and the mappers, with a real Postgres and fake shops. For
Shopify it starts with the signed webhook."""

import base64
import hashlib
import hmac
import json
import os
import signal
from decimal import Decimal
from unittest import mock
from uuid import UUID

from commerce_connector import db, intake, readers, woocommerce_mapper
from commerce_connector.credentials import SHOPIFY_PREVIOUS_SECRET_VARIABLE, SHOPIFY_SECRET_VARIABLE
from commerce_connector.mapping import MappingError
from commerce_connector.reader import NoReaderError, ReadRequest, Resource
from commerce_connector.readers import MappedReader, PlatformReaders
from commerce_connector.secret_box import KEYS_VARIABLE, SecretBoxError
from commerce_connector.shopify_client import Record
from commerce_connector.shopify_oauth import CLIENT_ID_VARIABLE
from commerce_connector.worker import Settings, Worker
from leaks import MARK
from platform_orders import PERSONAL, shopify_order, woocommerce_product, woocommerce_variation
from shopify_data import TITLE, item
from shopify_data import product as shopify_product
from test_woocommerce_client import ClientTest
from token_support import TokenTest
from woocommerce_data import PERSON, product, variation
from woocommerce_data import TITLE as MUG

ACME = "acme.myshopify.com"


class EndToEndTest(TokenTest):
    def setUp(self) -> None:
        super().setUp()
        self.shop = self.connected("acme")
        self.fake.store(ACME).objects = {
            "orders": [shopify_order()],
            "products": [shopify_product()],
            "inventoryItems": [item()],
        }
        environment = {
            KEYS_VARIABLE: self.key.reveal(),
            CLIENT_ID_VARIABLE: self.fake.app.client_id,
            SHOPIFY_SECRET_VARIABLE: self.fake.app.secrets[0].reveal(),
        }
        with mock.patch.dict(os.environ, environment):
            self.reader = readers.from_environment(self.fake.http(), self.dbname)
        self.worker = Worker(self.reader, Settings(backoff_base=0.001), self.dbname)
        self.web = intake.create_app(self.fake.app.secrets, self.box, self.dbname).test_client()
        self.deliveries = 0
        self.addCleanup(lambda: self.assertNotIn(PERSONAL, self.log.getvalue()))
        self.addCleanup(lambda: self.assertNotIn(TITLE, self.log.getvalue()))

    def deliver(self, topic: str, payload: dict) -> None:
        """What Shopify does. The body has the numbers of the ids and personal fields."""
        self.deliveries += 1
        body = json.dumps(payload | {"email": f"{PERSONAL}@example.com"}).encode()
        secret = self.fake.app.secrets[0].reveal().encode()
        headers = {
            "X-Shopify-Hmac-Sha256": base64.b64encode(hmac.digest(secret, body, hashlib.sha256)).decode(),
            "X-Shopify-Shop-Domain": ACME,
            "X-Shopify-Topic": topic,
            "X-Shopify-Webhook-Id": f"delivery-{self.deliveries}",
        }
        self.assertEqual(self.web.post("/webhooks/shopify", data=body, headers=headers).status_code, 200)

    def ends(self, columns: str = "status, outcome, error_class") -> list[tuple]:
        return self.as_tenant(self.acme, f"select {columns} from raw_event order by received_at, id")

    def test_order(self) -> None:
        self.deliver("orders/updated", {"id": 1001, "updated_at": "2026-12-28T11:30:00Z"})
        self.assertTrue(self.worker.step())
        self.assertEqual(self.ends(), [("done", "applied", None)])
        columns = """
            source_id, order_number, status, source_status, total, currency, total_original, total_current,
            total_refunded, gone_at
        """
        amounts = [Decimal(amount) for amount in ("45", "45", "35", "10")]
        self.assertEqual(
            self.as_tenant(self.acme, f"select {columns} from shop_order"),
            [("1001", "#1001", "paid", "PARTIALLY_REFUNDED/UNFULFILLED", amounts[0], "USD", *amounts[1:], None)],
        )
        columns = "source_id, source_variant_id, sku, title, quantity, quantity_current, unit_price, currency"
        self.assertEqual(
            self.as_tenant(self.acme, f"select {columns} from order_line order by source_id"),
            [
                ("9001", "801", "MUG-1", "Blue mug", 2, 1, 10, "USD"),
                ("9002", "802", "PLATE-1", "White plate", 1, 1, 20, "USD"),
            ],
        )

    def test_product_and_stock_meet_at_the_item(self) -> None:
        self.fake.store(ACME).objects["inventoryItems"] = [item(50100000)]
        self.deliver("products/update", {"id": 501, "updated_at": "2026-12-28T10:00:00Z"})
        stock = {"inventory_item_id": 50100000, "location_id": 1, "updated_at": "2026-12-28T10:00:00Z"}
        self.deliver("inventory_levels/update", stock)
        self.assertEqual([self.worker.step(), self.worker.step()], [True, True])
        self.assertEqual(self.ends(), [("done", "applied", None)] * 2)
        query = """
            select v.source_id, v.price, v.currency, l.source_location_id, l.available
            from variant v join inventory_level l on l.source_item_id = v.source_item_id order by 4
        """
        self.assertEqual(
            self.as_tenant(self.acme, query),
            [("50100000", Decimal("12.34"), "USD", location, 7) for location in ("0", "1")],
        )

    def test_deleted_order(self) -> None:
        self.deliver("orders/create", {"id": 1001, "updated_at": "2026-12-28T11:30:00Z"})
        self.worker.step()
        self.as_tenant(self.acme, "update shop set order_window_days = null")
        self.fake.store(ACME).objects["orders"] = []
        self.deliver("orders/delete", {"id": 1001})
        self.worker.step()
        self.assertEqual(self.ends("outcome"), [("applied",), ("gone",)])

    def test_no_personal_field_reaches_any_table(self) -> None:
        self.deliver("orders/updated", {"id": 1001, "updated_at": "2026-12-28T11:30:00Z"})
        self.worker.step()
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            tables = admin.execute("select tablename from pg_tables where schemaname = 'public'").fetchall()
            for (table,) in tables:
                with self.subTest(table=table):
                    self.assertNotIn(PERSONAL, str(admin.execute(f"select t::text from {table} t").fetchall()))
        self.assertEqual(len(self.as_tenant(self.acme, "select 1 from shop_order")), 1)

    def test_answer_that_cannot_be_mapped_changes_nothing(self) -> None:
        def broken(content: dict, _headers: dict) -> None:
            content["data"]["order"]["totalPriceSet"]["shopMoney"]["amount"] = f"{PERSONAL} 1"

        self.fake.query_faults = [broken]
        self.deliver("orders/updated", {"id": 1001})
        self.worker.step()
        self.assertEqual(self.ends("status, error_class, attempts"), [("dead", "permanent", 1)])
        self.assertEqual(self.as_tenant(self.acme, "select 1 from shop_order"), [])
        message = f"shop {self.shop}: order 1001 cannot be mapped: order.totalPriceSet.shopMoney.amount is not an amount"
        self.assertIn(message, self.log.getvalue())

    def test_real_worker_process(self) -> None:
        self.deliver("orders/updated", {"id": 1001, "updated_at": "2026-12-28T11:30:00Z"})
        process = self.start_script("reader_process.py", str(self.fake.port), self.fake.authority)
        self.go(process)
        self.wait_for(lambda: self.ends("status") == [("done",)], 20)
        process.send_signal(signal.SIGTERM)
        _, log = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, log)
        self.assertNotIn(PERSONAL, log)
        self.assertEqual(self.as_tenant(self.acme, "select total from shop_order"), [(Decimal(45),)])


class WooCommerceEndToEndTest(ClientTest):
    """Without any setting of Shopify, as in an installation that has WooCommerce shops only."""

    def setUp(self) -> None:
        super().setUp()
        self.store.products += [
            product(502, kind="variable"),
            variation(601, parent=502),
            variation(602, parent=502, price="15.5"),
        ]
        with self.environment():
            self.reader = readers.from_environment(self.woo.http(), self.dbname)
        self.real = Worker(self.reader, Settings(backoff_base=0.001), self.dbname)
        self.deliveries = 0

    def environment(self, **more: str):
        empty = dict.fromkeys((CLIENT_ID_VARIABLE, SHOPIFY_SECRET_VARIABLE, SHOPIFY_PREVIOUS_SECRET_VARIABLE), "")
        return mock.patch.dict(os.environ, {KEYS_VARIABLE: self.key.reveal()} | empty | more)

    def event(self, topic: str, number: int, shop: UUID | None = None) -> None:
        self.deliveries += 1
        stored = self.add_event(self.acme, shop or self.shop, f"D{self.deliveries}")
        self.as_tenant(
            self.acme,
            "update raw_event set topic = %s, source_id = %s, source_updated_at = null where id = %s",
            (topic, str(number), stored),
        )

    def last(self) -> tuple:
        return self.events("status, outcome, error_class, attempts")[-1]

    def test_order(self) -> None:
        self.event("order.updated", 1001)
        self.assertTrue(self.real.step())
        self.assertEqual(self.last(), ("done", "applied", None, 1))
        columns = "source_id, order_number, source_status, total, currency, total_refunded, gone_at"
        self.assertEqual(
            self.as_tenant(self.acme, f"select {columns} from shop_order"),
            [("1001", "1001", "processing", Decimal("16.453333"), "USD", Decimal("1.5"), None)],
        )
        columns = "source_id, source_variant_id, sku, title, quantity, unit_price, currency"
        self.assertEqual(
            self.as_tenant(self.acme, f"select {columns} from order_line order by source_id"),
            [(str(one), "501", "SKU-7788", MUG, 2, Decimal("4.1133335"), "USD") for one in (1001000, 1001001)],
        )
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            for (table,) in admin.execute("select tablename from pg_tables where schemaname = 'public'").fetchall():
                with self.subTest(table=table):
                    self.assertNotIn(PERSON, str(admin.execute(f"select t::text from {table} t").fetchall()))

    def test_event_of_a_variation_and_the_delete_of_its_product(self) -> None:
        stored = """
            select p.source_id, p.gone_at is null, v.source_id, v.price, v.currency, v.gone_at is null
            from product p join variant v on v.product_id = p.id order by 3
        """
        self.event("product.updated", 602)
        self.real.step()
        self.assertEqual(self.last(), ("done", "applied", None, 1))
        self.assertEqual(
            self.as_tenant(self.acme, stored),
            [("502", True, "601", Decimal("12.34"), "USD", True), ("502", True, "602", Decimal("15.5"), "USD", True)],
        )
        del self.store.products[3]
        self.event("product.deleted", 602)
        self.real.step()
        self.assertEqual([(row[1], row[5]) for row in self.as_tenant(self.acme, stored)], [(True, True), (True, False)])
        # The product goes without the trash, so only its other variation sends an event.
        del self.store.products[1:]
        self.event("product.deleted", 601)
        self.real.step()
        self.assertEqual(self.last()[:2], ("done", "gone"))
        rows = self.as_tenant(self.acme, stored)
        self.assertEqual([(row[1], row[5]) for row in rows], [(False, False), (False, False)])

    def test_variation_that_exists_but_is_not_listed_stays_live(self) -> None:
        live = "select source_id, gone_at is null from variant order by 1"
        self.event("product.updated", 502)
        self.real.step()

        def forget(content: list[dict], headers: dict) -> list[dict]:
            headers["X_WP_Total"] = "1"
            return [row for row in content if row["id"] != 601]

        self.woo.faults = [None, None, forget]
        self.event("product.updated", 601)
        self.real.step()
        self.assertEqual(self.last()[:3], ("pending", None, "temporary"))
        self.assertEqual(self.as_tenant(self.acme, live), [("601", True), ("602", True)])
        # Now it is really deleted, and the next try gets the proof.
        self.store.products = [row for row in self.store.products if row["id"] != 601]
        self.as_tenant(
            self.acme,
            "update raw_event set topic = 'product.deleted', next_attempt_at = now() - interval '1 minute' "
            "where status = 'pending'",
        )
        self.real.step()
        self.assertEqual(self.last()[0], "done")
        self.assertEqual(self.as_tenant(self.acme, live), [("601", False), ("602", True)])

    def test_deleted_order_needs_a_proof(self) -> None:
        live = "select gone_at is null from shop_order"
        self.event("order.updated", 1001)
        self.real.step()
        self.store.orders.clear()
        self.event("order.deleted", 1001)
        for fault in ((404, b"<html>Not found</html>", {}), (200, b"<html>Maintenance</html>", {})):
            self.woo.faults = [fault]
            self.real.step()
            self.assertEqual(self.last()[:3], ("pending", None, "temporary"))
            self.assertEqual(self.as_tenant(self.acme, live), [(True,)])
            self.as_tenant(self.acme, "update raw_event set next_attempt_at = now() - interval '1 minute'")
        self.real.step()
        self.assertEqual(self.last()[:2], ("done", "gone"))
        self.assertEqual(self.as_tenant(self.acme, live), [(False,)])

    def test_real_worker_process_without_shopify(self) -> None:
        shopify = self.add_shopify("example-co")
        self.event("orders/updated", 1001, shopify)
        self.event("order.updated", 1001)
        process = self.start_script("reader_process.py", str(self.woo.port), self.woo.authority, shopify=False)
        self.go(process)
        self.wait_for(lambda: "done" in [status for (status,) in self.events("status")], 30)
        self.wait_for(lambda: "no_reader" in [kind for (kind,) in self.events("error_class")], 30)
        process.send_signal(signal.SIGTERM)
        _, log = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, log)
        self.assertEqual(log.count("Shopify is not set up"), 1, log)
        query = "select status, error_class, attempts from raw_event where shop_id = %s"
        self.assertEqual(self.as_tenant(self.acme, query, (shopify,)), [("pending", "no_reader", 0)])
        self.assertEqual(self.as_tenant(self.acme, "select count(*) from shop_order"), [(1,)])
        for hidden in (MARK, PERSON, MUG, *self.packed):
            self.assertNotIn(hidden, log)

    def test_half_of_the_settings_of_shopify_is_an_error(self) -> None:
        for name, value in (
            (CLIENT_ID_VARIABLE, "client-1"),
            (SHOPIFY_SECRET_VARIABLE, "secret"),
            (SHOPIFY_PREVIOUS_SECRET_VARIABLE, "secret"),
        ):
            with self.subTest(name), self.environment(**{name: value}), self.assertRaises(db.SettingsError):
                readers.from_environment(self.woo.http(), self.dbname)
        with self.environment(**{KEYS_VARIABLE: ""}), self.assertRaises(SecretBoxError):
            readers.from_environment(self.woo.http(), self.dbname)


class InterfaceTest(TokenTest):
    """What a client has to return, shown with a stand-in for it."""

    def request(self, resource: Resource, source_id: str, platform: str = "woocommerce") -> ReadRequest:
        return ReadRequest(self.acme, UUID(int=1), platform, resource, source_id)

    def test_woocommerce_client_with_the_mapper(self) -> None:
        shop = self.add_shop(self.acme, "woo")
        parent = woocommerce_product(type="variable")
        answers = {
            "611": [woocommerce_variation(611), woocommerce_variation(612)],
            "601": [woocommerce_variation(612)],
        }

        class Client:
            def read(self, request: ReadRequest, timeout_seconds: float) -> Record | None:
                variations = answers.get(request.source_id)
                return variations and Record(parent, tuple(variations), currency="USD")

        reader = PlatformReaders({"woocommerce": MappedReader(Client(), woocommerce_mapper.to_model)})
        worker = Worker(reader, Settings(backoff_base=0.001), self.dbname)

        def event(key: str, topic: str) -> None:
            stored = self.add_event(self.acme, shop, key)
            self.as_tenant(
                self.acme, "update raw_event set topic = %s, source_id = '611' where id = %s", (topic, stored)
            )
            self.assertTrue(worker.step())

        event("D1", "product.updated")
        query = "select p.source_id, v.source_id, v.gone_at is null from product p join variant v on true order by 1, 2"
        self.assertEqual(self.as_tenant(self.acme, query), [("601", "611", True), ("601", "612", True)])
        del answers["611"]
        event("D2", "product.deleted")
        self.assertEqual(self.as_tenant(self.acme, query), [("601", "611", False), ("601", "612", True)])
        self.assertEqual(self.as_tenant(self.acme, "select distinct status from raw_event"), [("done",)])

    def test_errors_and_nothing(self) -> None:
        class Client:
            def __init__(self, record: object) -> None:
                self.record = record

            def read(self, request: ReadRequest, timeout_seconds: float) -> object:
                return self.record

        order = self.request(Resource.ORDER, "1")
        self.assertIsNone(MappedReader(Client(None), woocommerce_mapper.to_model).read(order, 1))
        reader = MappedReader(Client(Record({})), woocommerce_mapper.to_model)
        self.fails(MappingError, lambda: reader.read(order, 1), "order.currency is missing")
        self.fails(NoReaderError, lambda: PlatformReaders({}).read(order, 1))
