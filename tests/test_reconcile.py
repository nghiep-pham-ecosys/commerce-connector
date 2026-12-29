"""The comparison of whole shops: the job, the clients and the mappers with a real Postgres and fake shops over TLS."""

import os
import signal
import threading
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest import TestCase, mock
from uuid import UUID

import psycopg

from commerce_connector import db, lists, reconcile, shopify_client, woocommerce_client, woocommerce_mapper
from commerce_connector.reader import Resource, TemporaryError
from commerce_connector.readers import MappedReader, PlatformReaders
from commerce_connector.reconcile import CHANGES, FULL, RUN_LOCK, Job, Settings
from commerce_connector.shopify_client import Record, ShopifyClient
from commerce_connector.shopify_mapper import to_model as shopify_to_model
from commerce_connector.worker import Settings as WorkerSettings
from commerce_connector.worker import Worker
from fake_shopify import Bucket
from shopify_data import item, money
from shopify_data import order as shopify_order
from shopify_data import product as shopify_product
from shopify_data import when as shopify_when
from test_woocommerce_client import ClientTest
from woocommerce_data import order, product, variation, when

MODEL = ("shop_order", "order_line", "product", "variant", "inventory_level")
DAY = 24 * 60 * 60


class ReconcileTest(ClientTest):
    """One WooCommerce shop (`self.shop`) and one Shopify shop (`self.other`), both of the tenant acme."""

    def setUp(self) -> None:
        super().setUp()
        self.other = self.connect_shopify()
        self.shopify = self.fake.store("acme.myshopify.com")
        self.shopify.bucket = Bucket(1_000_000, 100_000)
        # The connector notes a window of 60 days. The synthetic orders have fixed dates, so the tests that are not
        # about the window do without one.
        self.as_tenant(self.acme, "update shop set order_window_days = null")
        self.job = self.new_job()
        self.worker = Worker(self.readers, WorkerSettings(backoff_base=0.001), self.dbname)
        self.deliveries = 0
        self.paths_of_webhooks()

    def connect_shopify(self) -> UUID:
        shop = self.add_shopify("acme", None)
        self.provider.authorize_with_code(self.acme, shop, self.fake.new_code("acme.myshopify.com"))
        return shop

    def new_job(self, **settings) -> Job:
        shopify = ShopifyClient(self.provider)
        self.readers = PlatformReaders(
            {
                "woocommerce": MappedReader(self.client, woocommerce_mapper.to_model),
                "shopify": MappedReader(shopify, shopify_to_model),
            }
        )
        values = {"backoff_base": 0.001, "poll": 0.01} | settings
        return Job(lists.from_readers(self.readers.readers), Settings(**values), self.dbname)

    def paths_of_webhooks(self) -> None:
        address = f"https://connector.example.com/webhooks/woocommerce/{self.woo_key}"
        self.store.webhooks = [
            {"id": number, "status": "active", "topic": topic, "delivery_url": address, "name": "x"}
            for number, topic in enumerate(lists.WOOCOMMERCE_TOPICS, start=1)
        ]

    @property
    def woo_key(self) -> str:
        return self.as_tenant(self.acme, "select shop_key from shop where id = %s", (self.shop,))[0][0]

    def read_without_http(self) -> None:
        """For tests of long Shopify lists: hundreds of reads by id over TLS take most of the time, and they are tested
        in the other tests. The lists still go over TLS."""

        def read(request, _timeout) -> Record | None:
            root, parts = {"order": ("orders", "lineItems"), "stock": ("inventoryItems", "inventoryLevels")}[
                request.resource
            ]
            for node in self.shopify.objects[root]:
                if node["id"].endswith(f"/{request.source_id}"):
                    return Record(node, tuple(node[parts]))
            return None

        client = self.job.sources["shopify"].client
        patch = mock.patch.object(client, "read", side_effect=read)
        patch.start()
        self.addCleanup(patch.stop)

    # --- actions ---

    def run_job(self, kind: str = CHANGES, shop: UUID | None = None, job: Job | None = None, **more) -> str | None:
        ran, problem = (job or self.job).compare(self.acme, shop or self.shop, kind, **more)
        self.assertTrue(ran, problem)
        return problem

    def complete(self, kind: str = CHANGES, shop: UUID | None = None, **more) -> dict[str, int]:
        self.assertIsNone(self.run_job(kind, shop, **more), self.log.getvalue()[-1500:])
        return self.counts()

    def event(self, topic: str, number: int, shop: UUID | None = None, changed: str | None = None) -> None:
        self.deliveries += 1
        self.as_tenant(
            self.acme,
            """
            insert into raw_event (tenant_id, shop_id, delivery_key, topic, source_id, source_updated_at,
                                   next_attempt_at)
            values (%s, %s, %s, %s, %s, %s, now() - interval '1 minute')
            """,
            (self.acme, shop or self.shop, f"D{self.deliveries}", topic, str(number), changed),
        )

    def work(self) -> None:
        while self.worker.step():
            pass

    # --- results ---

    def counts(self) -> dict[str, int]:
        """Of the last run, without the zeros."""
        names = [name for name in vars(reconcile.Counts())]
        row = self.as_tenant(
            self.acme, f"select {', '.join(names)} from reconciliation_run order by started_at desc limit 1"
        )[0]
        return {name: value for name, value in zip(names, row, strict=True) if value}

    def findings(self, columns: str = "resource, source_id, difference_class, action") -> list[tuple]:
        """Of the last run."""
        return self.as_tenant(
            self.acme,
            f"""
            select {columns} from reconciliation_finding
            where run_id = (select id from reconciliation_run order by started_at desc limit 1)
            order by resource, source_id nulls first
            """,
        )

    def cursor(self, columns: str = "newest_source_time", resource: str = "order", shop: UUID | None = None):
        rows = self.as_tenant(
            self.acme,
            f"select {columns} from sync_cursor where shop_id = %s and resource = %s",
            (shop or self.shop, resource),
        )
        return rows[0] if rows else None

    def live(self, table: str = "shop_order", column: str = "source_id", shop: UUID | None = None) -> set[int]:
        rows = self.as_tenant(
            self.acme, f"select {column} from {table} where shop_id = %s and gone_at is null", (shop or self.shop,)
        )
        return {int(number) for (number,) in rows}

    def differences(self, shop: UUID | None = None) -> list:
        """The orders of the fake shop against the copy, without any code of the job: id, total, time."""
        if shop == self.other:
            theirs = {
                (row["id"].rpartition("/")[2], Decimal(row["totalPriceSet"]["shopMoney"]["amount"]), row["updatedAt"])
                for row in self.shopify.objects["orders"]
            }
        else:
            theirs = {
                (str(row["id"]), Decimal(str(row["total"])), f"{row['date_modified_gmt']}Z")
                for row in self.store.orders
                if row["status"] != "trash"
            }
        ours = self.as_tenant(
            self.acme,
            "select source_id, total, source_updated_at from shop_order where shop_id = %s and gone_at is null",
            (shop or self.shop,),
        )
        return sorted(
            {(one, total, datetime.fromisoformat(changed)) for one, total, changed in theirs}.symmetric_difference(ours)
        )

    def everything(self) -> list:
        """Every row of the model with the transaction that wrote it last."""
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            return [
                admin.execute(f"select xmin::text, t::text from {table} t order by 2").fetchall() for table in MODEL
            ]


class LostWebhookTest(ReconcileTest):
    def test_one_webhook_in_ten_is_lost_woocommerce(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 81)]
        self.complete()
        # 20 new orders and 20 changes. The connector is not told about every tenth.
        self.store.orders += [order(number, seconds=5000 + number) for number in range(81, 101)]
        for row in self.store.orders[:20]:
            row |= {"date_modified_gmt": when(6000 + row["id"]), "total": 99.5, "status": "completed"}
        changed = [*range(1, 21), *range(81, 101)]
        for position, number in enumerate(changed):
            if position % 10 != 9:
                self.event("order.updated", number)
        self.work()
        lost = {10, 20, 90, 100}
        self.assertEqual({int(row[0]) for row in self.differences()}, lost)
        counts = self.complete()
        self.assertEqual((counts["repaired"], counts.get("remaining", 0)), (4, 0))
        self.assertEqual(self.differences(), [])
        self.assertEqual(
            {(int(number), kind, action) for _, number, kind, action in self.findings()},
            {(10, "stale_here", "replaced"), (20, "stale_here", "replaced")}
            | {(90, "missing_here", "added"), (100, "missing_here", "added")},
        )
        self.assertEqual({seen for (seen,) in self.findings("event_seen")}, {False})
        self.assertEqual(self.complete(FULL), {"compared": 102})
        self.assertEqual(self.findings(), [])

    def test_one_webhook_in_ten_is_lost_shopify(self) -> None:
        orders = self.shopify.objects["orders"] = [shopify_order(number) for number in range(1, 81)]
        self.complete(shop=self.other)
        orders += [shopify_order(number, minutes=60) for number in range(81, 101)]
        for row in orders[:20]:
            row |= {"updatedAt": shopify_when(70), "totalPriceSet": money("99.50")}
        for position, number in enumerate([*range(1, 21), *range(81, 101)]):
            if position % 10 != 9:
                self.event("orders/updated", number, self.other)
        self.work()
        self.assertEqual({int(row[0]) for row in self.differences(self.other)}, {10, 20, 90, 100})
        counts = self.complete(shop=self.other)
        self.assertEqual((counts["repaired"], counts.get("remaining", 0)), (4, 0))
        self.assertEqual(self.differences(self.other), [])
        self.complete(FULL, self.other)
        self.assertEqual(self.findings(), [])

    def test_lost_event_of_a_change_that_was_delivered_before(self) -> None:
        """An event for the same order is only a witness for the change that it is about."""
        self.complete()
        self.event("order.updated", 1001, changed=when(0) + "Z")
        self.work()
        self.store.orders[0] |= {"date_modified_gmt": when(100), "total": 1}
        self.complete()
        self.assertEqual(self.findings("event_seen"), [(False,)])
        self.store.orders[0] |= {"date_modified_gmt": when(200), "total": 2}
        self.event("order.updated", 1001, changed=when(200) + "Z")  # it came, but no worker took it yet
        self.complete()
        self.assertEqual(self.findings("event_seen"), [(True,)])

    def test_second_run_changes_nothing(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 31)]
        self.store.products = [product(501), product(502, kind="variable"), variation(601, 502), variation(602, 502)]
        self.shopify.objects = {
            "orders": [shopify_order(number) for number in range(1, 31)],
            "products": [shopify_product()],
            "inventoryItems": [item(50100000), item(701, levels=11)],
        }
        for shop in (self.shop, self.other):
            self.complete(CHANGES, shop)
            self.complete(FULL, shop)
        before = self.everything()
        self.assertTrue(all(before))
        for shop in (self.shop, self.other):
            for kind in (CHANGES, FULL, CHANGES):
                with self.subTest(shop=shop, kind=kind):
                    counts = self.complete(kind, shop)
                    self.assertEqual((set(counts), self.findings()), ({"compared"}, []))
        self.assertEqual(self.everything(), before)

    def test_first_load_counts_and_reports_no_finding(self) -> None:
        self.store.orders = [order(number) for number in range(1, 6)]
        # And a product with its stock. The change read right after the load sees all of them again.
        self.assertEqual(self.complete(), {"compared": 14, "loaded": 7})
        self.assertEqual(self.findings(), [])
        self.assertEqual(self.live(), {1, 2, 3, 4, 5})


class FullTest(ReconcileTest):
    def setUp(self) -> None:
        super().setUp()
        self.store.orders = [order(number, seconds=number) for number in range(1, 21)]
        self.complete()

    def load_shopify(self) -> None:
        """Only for the tests that need it, because it takes time."""
        self.shopify.objects["orders"] = [shopify_order(number) for number in range(1, 21)]
        self.complete(shop=self.other)

    def test_deleted_orders_without_an_event(self) -> None:
        self.load_shopify()
        del self.store.orders[3], self.shopify.objects["orders"][3]
        self.store.orders[0]["status"] = "trash"
        for shop, gone in ((self.shop, {1, 4}), (self.other, {4})):
            self.assertEqual(self.complete(CHANGES, shop).get("repaired", 0), 0)  # no list of changes shows a delete
            self.assertEqual(len(self.live(shop=shop)), 20)
            counts = self.complete(FULL, shop)
            self.assertEqual((counts["repaired"], counts["marked_gone"]), (len(gone), len(gone)))
            self.assertEqual(self.live(shop=shop), set(range(1, 21)) - gone)
            self.assertEqual({(row[2], row[3]) for row in self.findings()}, {("gone_at_source", "marked_gone")})

    def test_missing_id_is_confirmed_by_its_own_read(self) -> None:
        """`status=any` leaves out some statuses, so a whole list proves nothing."""

        def leave_out(content: object, headers: dict) -> object:
            if isinstance(content, list):
                headers["X_WP_Total"] = str(len(content) - 1)
                return [row for row in content if row["id"] != 7]
            return content

        self.woo.faults = [leave_out]
        self.assertEqual(self.complete(FULL).get("repaired", 0), 0)
        self.assertIn("orders/7", self.woo.paths())
        self.assertIn(7, self.live())

    def test_missing_id_whose_read_fails_stays(self) -> None:
        del self.store.orders[3]
        real = self.client.read

        def read(request, timeout):
            if request.source_id == "4":
                raise TemporaryError
            return real(request, timeout)

        with mock.patch.object(self.client, "read", side_effect=read):
            self.assertEqual(self.run_job(FULL), "temporary")
        self.assertIn(4, self.live())
        self.assertEqual(self.findings(), [("order", "4", "not_repaired", "none")])

    def test_object_that_the_shop_cannot_show_is_reported_and_stays(self) -> None:
        self.store.unlisted = {5}
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", None, "list_not_whole", "none")])
        self.assertIn(5, self.live())
        # Found by nobody, but counted: the second question of the client is not answered with zero.
        self.store.unlisted, self.store.unloadable = set(), {5}
        self.assertEqual(self.run_job(FULL), "temporary")
        self.assertEqual({row[2] for row in self.findings()}, {"list_not_whole", "not_repaired"})
        self.assertIn(5, self.live())

    def test_order_with_the_same_time_and_another_total(self) -> None:
        self.store.orders[4]["total"] = 77
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "5", "different_at_same_time", "replaced")])
        self.assertEqual(self.differences(), [])

    def test_order_that_the_change_read_missed(self) -> None:
        self.store.orders[4] |= {"date_modified_gmt": when(6), "total": 77}
        self.as_tenant(self.acme, "update sync_cursor set newest_source_time = '2026-12-05'")
        self.assertEqual(self.complete().get("repaired", 0), 0)
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "5", "stale_here", "replaced")])

    def test_source_times_that_went_back(self) -> None:
        self.load_shopify()
        self.store.orders[4] |= {"date_modified_gmt": when(9000), "total": 77}
        self.shopify.objects["orders"][4] |= {"updatedAt": shopify_when(90), "totalPriceSet": money("77.00")}
        for shop in (self.shop, self.other):
            self.complete(CHANGES, shop)
        # The shops are restored from a backup.
        self.store.orders[4] |= {"date_modified_gmt": when(5), "total": 16.453333}
        self.shopify.objects["orders"][4] = shopify_order(5)
        for shop in (self.shop, self.other):
            self.assertTrue(self.differences(shop))
            self.complete(FULL, shop)
            self.assertEqual(self.findings(), [("order", "5", "time_went_back", "replaced")])
            self.assertEqual(self.differences(shop), [])
            self.complete(FULL, shop)
            self.assertEqual(self.findings(), [])

    def test_time_that_went_back_in_one_answer_only_changes_nothing(self) -> None:
        """A list from a server of the platform that is behind. The read by id does not confirm it."""
        self.store.orders[4] |= {"date_modified_gmt": when(9000), "total": 77}
        self.complete()

        def old(content: list, _headers: dict) -> None:
            content[4] |= {"date_modified_gmt": when(5), "total": "16.453333"}

        self.woo.faults = [old]
        before = self.everything()
        self.complete(FULL)
        self.assertEqual((self.findings(), self.everything()), ([], before))
        # Now the list is right and the read by id is behind. It is asked again.
        self.store.orders[4] |= {"date_modified_gmt": when(9500), "total": 78}
        late = {"date_modified_gmt": when(5), "total": "16.453333"}
        self.woo.faults = [None, lambda content, _headers: content.update(late)]
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "5", "stale_here", "replaced")])
        self.assertEqual(self.differences(), [])

    def test_later_read_of_the_worker_is_not_overwritten(self) -> None:
        """The page is old news: a worker stored a newer state after it was asked for."""

        def change_and_work(asked) -> None:
            if asked.path == "orders" and "modified_after" not in asked.query and not done:
                done.append(1)
                # The answer of this request is made after this, so the old state is put into it below.
                self.store.orders[4] |= {"date_modified_gmt": when(9000), "total": 77}
                self.event("order.updated", 5)
                self.work()

        def old(content: list, _headers: dict) -> None:
            content[4] |= {"date_modified_gmt": when(5), "total": "16.453333"}

        done: list[int] = []
        self.woo.hold = change_and_work
        self.woo.faults = [old]
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "5", "newer_here", "none")])
        self.assertEqual(self.differences(), [])

    def test_row_that_was_gone_comes_back_with_an_older_time(self) -> None:
        """The shop restored a backup after a delete. The copy keeps the later time of the row that is gone."""
        self.store.orders[4] |= {"date_modified_gmt": when(9000), "total": 77}
        self.complete()
        self.store.orders.pop(4)
        self.complete(FULL)
        self.assertNotIn(5, self.live())
        self.store.orders.append(order(5, seconds=5))
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "5", "time_went_back", "added")])
        self.assertEqual(self.differences(), [])
        self.assertEqual(self.complete(FULL), {"compared": 22})

    def test_level_that_was_gone_comes_back_with_an_older_time(self) -> None:
        one = item(701)
        self.shopify.objects["inventoryItems"] = [one, item(702)]
        self.complete(shop=self.other)
        for level in one["inventoryLevels"]:
            level["updatedAt"] = shopify_when(9)
        self.complete(FULL, self.other)
        for levels in (one["inventoryLevels"][:1], []):  # one level is gone, then the whole item
            one["inventoryLevels"] = levels
            self.complete(FULL, self.other)
            one["inventoryLevels"] = item(701)["inventoryLevels"]
            self.complete(FULL, self.other)
            self.assertEqual({row[1:3] for row in self.findings()}, {("701", "time_went_back")})
            query = "select count(*) from inventory_level where source_item_id = '701' and gone_at is null"
            self.assertEqual(self.as_tenant(self.acme, query), [(2,)])
            self.complete(FULL, self.other)
            self.assertEqual(self.findings(), [])
            for level in one["inventoryLevels"]:
                level["updatedAt"] = shopify_when(9)
            self.complete(FULL, self.other)

    def test_write_that_loses_is_no_success(self) -> None:
        """`older` can hide a difference, so the row is loaded again."""
        self.store.orders[4]["total"] = 77
        with mock.patch.object(reconcile.model, "store", return_value="older"):
            self.assertEqual(self.run_job(FULL), "overlapping_read")
        self.assertEqual(self.findings(), [("order", "5", "not_repaired", "none")])

    # --- the safety stop ---

    def test_too_many_rows_that_look_gone(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 101)]
        self.complete()
        kept = self.store.orders[:89]
        self.store.orders = kept
        self.assertEqual(self.complete(FULL).get("marked_gone", 0), 0)
        self.assertEqual(self.findings(), [("order", None, "safety_stop", "none")])
        self.assertEqual(self.counts()["remaining"], 11)
        self.assertEqual(len(self.live()), 100)
        self.assertIn("look gone; none is marked", self.log.getvalue())
        # A person looked, and the orders were really deleted.
        self.assertEqual(self.complete(FULL, accept_gone=True)["marked_gone"], 11)
        self.assertEqual(self.live(), set(range(1, 90)))

    def test_limits_of_the_safety_stop(self) -> None:
        """More than 10 rows and more than 10 %: one of the two alone does not stop."""
        for rows, gone, stopped in ((20, 10, False), (20, 11, True), (110, 11, False), (110, 12, True)):
            with self.subTest(rows=rows, gone=gone):
                self.as_tenant(self.acme, "delete from order_line")
                with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
                    admin.execute("truncate shop_order cascade")
                self.store.orders = [order(number, seconds=number) for number in range(1, rows + 1)]
                self.complete(FULL)
                del self.store.orders[:gone]
                counts = self.complete(FULL)
                self.assertEqual(counts.get("marked_gone", 0), 0 if stopped else gone)
                self.assertEqual(len(self.live()), rows if stopped else rows - gone)

    # --- the visible window ---

    def test_orders_outside_the_window_are_not_visible(self) -> None:
        """Shopify shows no order that is older than the window. That says nothing about the order."""
        self.load_shopify()
        now = datetime.now(UTC)

        def created(days: float) -> str:
            return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # So many are outside, and in the last day, that they would cause the safety stop if they counted as missing.
        ages = dict.fromkeys(range(1, 13), 61) | dict.fromkeys(range(13, 25), 59.5) | {25: 58.5, 26: 10}
        orders = self.shopify.objects["orders"] = [
            shopify_order(number) | {"createdAt": created(days)} for number, days in ages.items()
        ]
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute("truncate shop_order cascade")
        self.complete(FULL, self.other)
        self.as_tenant(self.acme, "update shop set order_window_days = 60 where id = %s", (self.other,))
        self.shopify.objects["orders"] = orders[-1:]
        counts = self.complete(FULL, self.other)
        # An order in the last day of the window can leave it during a run. Number 25 was deleted.
        self.assertEqual((counts["not_visible"], counts.get("marked_gone"), counts.get("remaining", 0)), (24, 1, 0))
        self.assertEqual(self.findings(), [("order", "25", "gone_at_source", "marked_gone")])
        self.assertEqual(self.live(shop=self.other), {*range(1, 25), 26})


class StockAndProductTest(ReconcileTest):
    def levels(self, shop: UUID | None = None) -> dict:
        rows = self.as_tenant(
            self.acme,
            """
            select source_item_id, source_location_id, available from inventory_level
            where shop_id = %s and gone_at is null order by 1, 2
            """,
            (shop or self.shop,),
        )
        return {(int(one), location): amount for one, location, amount in rows}

    def test_stock_of_woocommerce_belongs_to_the_full_comparison(self) -> None:
        """No event and no new time tells about it: not of a product, of a variation, or of a shared stock."""
        self.store.products = [
            product(501),
            product(502, kind="variable"),
            variation(601, 502, stock_quantity=3),
            variation(602, 502, manage_stock="parent"),
            product(503) | {"manage_stock": False, "stock_quantity": None},
        ]
        self.complete()
        expected = {(501, "default"): 7, (502, "default"): 7, (601, "default"): 3, (503, "default"): None}
        self.assertEqual(self.levels(), expected)
        for position, amount in ((0, 1), (1, 2), (2, 4)):
            self.store.products[position]["stock_quantity"] = amount
        self.complete(FULL)
        self.assertEqual(self.levels(), expected | {(501, "default"): 1, (502, "default"): 2, (601, "default"): 4})
        self.assertEqual(
            self.findings(), [("stock", one, "different_at_same_time", "replaced") for one in ("501", "502", "601")]
        )
        self.assertEqual(self.complete(FULL).get("repaired", 0), 0)

    def test_change_of_a_variation_that_does_not_move_its_product(self) -> None:
        self.store.products = [product(502, kind="variable"), variation(601, 502), variation(602, 502)]
        self.complete()
        self.store.products[1] |= {"price": "15.00", "date_modified_gmt": when(500)}
        self.complete(FULL)
        self.assertEqual(
            self.findings(),
            [("product", "502", "stale_here", "replaced"), ("stock", "601", "stale_here", "replaced")],
        )
        prices = self.as_tenant(self.acme, "select source_id, price from variant order by 1")
        self.assertEqual(prices, [("601", Decimal("15.00")), ("602", Decimal("12.34"))])
        del self.store.products[2]
        self.complete(FULL)
        self.assertIn(("product", "502", "gone_at_source", "replaced"), self.findings())
        self.assertEqual((self.live("variant"), self.live("product")), ({601}, {502}))

    def test_product_that_was_deleted_without_the_trash(self) -> None:
        """A simple product sends no event then, and there is no stored variation that could lead to it."""
        self.store.products = [product(501), product(502)]
        self.complete()
        self.assertEqual((self.live("product"), self.live("variant")), ({501, 502}, {501, 502}))
        del self.store.products[0]
        self.assertEqual(self.complete(FULL)["marked_gone"], 3)  # the product, its variant and its stock
        self.assertEqual((self.live("product"), self.live("variant")), ({502}, {502}))
        self.assertEqual(self.levels(), {(502, "default"): 7})
        self.assertEqual(
            {row[:3] for row in self.findings()}, {(r, "501", "gone_at_source") for r in ("product", "stock")}
        )

    def test_product_in_the_trash_has_no_stock(self) -> None:
        self.store.products = [product(501), product(502)]
        self.complete()
        self.store.products[0]["status"] = "trash"
        self.complete(FULL)
        self.assertEqual((self.live("product"), self.levels()), ({502}, {(502, "default"): 7}))
        self.store.products[0]["status"] = "publish"
        self.complete(FULL)
        self.assertEqual((self.live("product"), len(self.levels())), ({501, 502}, 2))
        self.assertEqual({row[2:] for row in self.findings()}, {("missing_here", "added")})

    def test_draft_that_was_stored_without_a_date(self) -> None:
        """It is in no list of changes. The full list shows it, and a real time wins later."""
        self.complete()
        zero = "0000-00-00T00:00:00"
        self.store.products.append(product(502, status="draft") | {"date_created_gmt": zero, "date_modified_gmt": zero})
        self.store.products[1] |= {"date_created": "2026-12-01T10:00:00", "date_modified": zero}
        self.assertEqual(self.complete().get("repaired", 0), 0)
        self.complete(FULL)
        self.assertEqual(self.live("product"), {501, 502})
        self.assertEqual(self.complete(FULL).get("repaired", 0), 0)
        self.store.products[1] |= {"date_modified_gmt": when(900), "name": "Plate"}
        self.complete()
        titles = self.as_tenant(self.acme, "select title from product where source_id = '502'")
        self.assertEqual(titles, [("Plate",)])

    def test_stock_of_shopify(self) -> None:
        self.shopify.objects["inventoryItems"] = [item(701), item(702, levels=11), item(703), item(704)]
        self.complete(CHANGES, self.other)
        self.assertEqual(self.levels(self.other), {})
        self.complete(FULL, self.other)
        self.assertEqual(len(self.levels(self.other)), 17)
        items = self.shopify.objects["inventoryItems"]
        items[0]["inventoryLevels"][0]["quantities"][0]["quantity"] = 1  # the same time, another amount
        items[1]["inventoryLevels"][10] |= {"updatedAt": shopify_when(9)}  # behind the ten that the list shows
        items[1]["inventoryLevels"][10]["quantities"][0]["quantity"] = 2
        del items[2]["inventoryLevels"][1], items[3]
        self.complete(FULL, self.other)
        self.assertEqual(
            self.findings(),
            [
                ("stock", "701", "different_at_same_time", "replaced"),
                ("stock", "702", "stale_here", "replaced"),
                ("stock", "703", "gone_at_source", "replaced"),
                ("stock", "704", "gone_at_source", "marked_gone"),
            ],
        )
        levels = self.levels(self.other)
        self.assertEqual((levels[701, "0"], levels[702, "10"], len(levels)), (1, 2, 14))


class SafetyOfPartsTest(ReconcileTest):
    """The parts of an object that the list still shows: levels of an item, variants of a product."""

    def live_count(self, table: str) -> int:
        query = f"select count(*) from {table} where shop_id = %s and gone_at is null"
        return self.as_tenant(self.acme, query, (self.other,))[0][0]

    def test_levels_that_come_back_empty_are_not_marked(self) -> None:
        items = self.shopify.objects["inventoryItems"] = [item(number) for number in range(701, 713)]
        self.complete(shop=self.other)
        self.complete(FULL, self.other)
        self.assertEqual(self.live_count("inventory_level"), 24)
        levels = [one["inventoryLevels"] for one in items]
        for one in items:
            one["inventoryLevels"] = []
        counts = self.complete(FULL, self.other)
        self.assertEqual(self.live_count("inventory_level"), 24)
        self.assertEqual(self.findings(), [("stock", None, "safety_stop", "none")])
        self.assertEqual((counts["remaining"], counts.get("marked_gone", 0)), (12, 0))
        # Ten rows are allowed. Items that are missing and items that lost their levels count together.
        for one, kept in zip(items[5:], levels[5:], strict=True):
            one["inventoryLevels"] = kept
        gone = items.pop(0)
        self.assertEqual(self.complete(FULL, self.other)["marked_gone"], 10)
        self.assertEqual(self.live_count("inventory_level"), 14)
        self.assertEqual(
            {row[1:] for row in self.findings()} & {("701", "gone_at_source", "marked_gone")},
            {(gone["id"].rpartition("/")[2], "gone_at_source", "marked_gone")},
        )
        for one in items:
            one["inventoryLevels"] = []
        self.assertEqual(self.complete(FULL, self.other, accept_gone=True)["marked_gone"], 14)
        self.assertEqual(self.live_count("inventory_level"), 0)

    def test_missing_items_and_lost_levels_count_together(self) -> None:
        items = self.shopify.objects["inventoryItems"] = [item(number) for number in range(701, 713)]
        self.complete(shop=self.other)
        self.complete(FULL, self.other)
        for one in items[:5]:
            one["inventoryLevels"].pop()
        del items[-3:]
        self.complete(FULL, self.other)
        self.assertEqual(self.findings(), [("stock", None, "safety_stop", "none")])
        self.assertEqual(self.live_count("inventory_level"), 24)

    def test_variations_that_are_missing_are_not_marked(self) -> None:
        """Also in a change read. The product keeps its old time here, so that the full comparison finds it again."""
        products = self.shopify.objects["products"] = [shopify_product(number) for number in range(501, 513)]
        self.complete(shop=self.other)
        self.assertEqual((self.live_count("product"), self.live_count("variant")), (12, 24))
        for one in products:
            one["updatedAt"] = shopify_when(5)
            one["variants"].pop()
        for kind in (CHANGES, FULL):
            with self.subTest(kind=kind):
                self.assertEqual(self.complete(kind, self.other)["remaining"], 12)
                self.assertEqual(self.findings(), [("product", None, "safety_stop", "none")])
                self.assertEqual(self.live_count("variant"), 24)
        self.assertEqual(self.complete(FULL, self.other, accept_gone=True)["marked_gone"], 12)
        self.assertEqual((self.live_count("product"), self.live_count("variant")), (12, 12))


class UnreadableTest(ReconcileTest):
    """Reads by id that always end with a temporary error, while the shop answers everything else."""

    def broken(self, *numbers: int, error: type = TemporaryError):
        real = self.client.read

        def read(request, timeout):
            if not numbers or int(request.source_id) in numbers:
                raise error("MARKER")
            return real(request, timeout)

        return mock.patch.object(self.client, "read", side_effect=read)

    def test_one_object_does_not_block_the_first_load(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 6)]
        self.store.webhooks = []
        with self.broken(3):
            self.assertEqual(self.run_job(), "temporary")
            self.assertEqual((self.live(), self.live("product")), ({1, 2, 4, 5}, {501}))
            self.assertIn(("webhook", "order.created", "webhook_missing", "none"), self.findings())
            self.assertIn(("order", "3", "not_repaired", "none"), self.findings())
            self.assertEqual(self.cursor("completed_at"), (None,))
            self.assertEqual(self.run_job(), "temporary")
            self.assertIsNone(self.run_job())  # the third run gives up on it
            self.assertIn(("order", "3", "unreadable", "none"), self.findings())
            self.assertIsNotNone(self.cursor("completed_at")[0])
            self.assertEqual(self.complete(FULL)["remaining"], 1)
            self.assertIn(("order", "3", "unreadable", "none"), self.findings())
            self.assertNotIn("MARKER", self.log.getvalue())
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "3", "missing_here", "added")])
        self.assertEqual(self.live(), {1, 2, 3, 4, 5})
        # It works again, so a new error counts from the start.
        self.store.orders[2] |= {"date_modified_gmt": when(50), "total": 1}
        with self.broken(3):
            self.assertEqual(self.run_job(), "temporary")

    def test_one_object_does_not_hold_the_cursor_for_ever(self) -> None:
        self.complete()
        before = self.cursor()
        self.store.orders += [order(1002, seconds=6000), order(1003, seconds=6001)]
        with self.broken(1002):
            for _ in range(2):
                self.assertEqual(self.run_job(), "temporary")
                self.assertEqual(self.cursor(), before)
            self.complete()
        self.assertGreater(self.cursor(), before)

    def test_many_objects_in_a_row_do_not_block_the_shop(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 11)]
        with self.broken(1, 2, 3, 4, 5, 6, 7):
            for expected in ("temporary", "temporary", None):
                self.assertEqual(self.run_job(), expected)
        self.assertEqual((self.live(), self.live("product")), ({8, 9, 10}, {501}))

    def test_shop_that_is_away_makes_no_object_unreadable(self) -> None:
        """The lists still come, and every read by id fails."""
        self.store.orders = [order(number, seconds=number) for number in range(1, 4)]
        with self.broken():
            for _ in range(4):
                self.assertEqual(self.run_job(), "temporary")
                self.assertNotIn("unreadable", {row[2] for row in self.findings()})
        self.complete()
        self.assertEqual(self.live(), {1, 2, 3})
        self.store.orders += [order(4, seconds=60)]
        with self.broken():
            for _ in range(4):
                self.assertEqual(self.run_job(), "temporary")
                self.assertEqual(self.findings(), [])
        self.complete()
        self.assertEqual(self.live(), {1, 2, 3, 4})

    def test_first_load_ends_after_ten_failures_in_a_row(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 31)]
        with self.broken(*range(1, 31)) as read:
            for _ in range(4):
                read.reset_mock()
                self.assertEqual(self.run_job(), "temporary")
                asked = {call.args[0].source_id for call in read.call_args_list} - {"501"}
                self.assertEqual((len(asked), self.findings()), (10, []))
        self.assertEqual(self.live("product"), {501})

    def test_orders_that_nobody_can_read_are_no_fault_of_the_orders(self) -> None:
        """Products still work, for example because a plugin breaks the orders only."""
        self.store.orders = [order(number, seconds=number) for number in range(1, 4)]
        self.complete()
        self.store.orders += [order(4, seconds=60)]
        self.store.products.append(product(502, 60))
        with self.broken(1, 2, 3, 4):
            for _ in range(4):
                self.assertEqual(self.run_job(), "temporary")
                self.assertNotIn("unreadable", {row[2] for row in self.findings()})
        self.assertEqual(self.live("product"), {501, 502})
        self.complete()
        self.assertEqual(self.live(), {1, 2, 3, 4})

    def test_healthy_order_behind_broken_ones_is_read(self) -> None:
        """Every stored order is broken, so none of them can show that the shop answers."""
        self.store.orders = [order(number, seconds=number) for number in range(1, 21)]
        self.complete()
        self.store.orders[0] |= {"date_modified_gmt": when(9000), "total": 1}
        self.store.orders.append(order(100, seconds=9100))
        with self.broken(*range(1, 21)):
            self.assertEqual(self.run_job(), "temporary")
            self.assertIn(100, self.live())
            self.assertIn(("order", "1", "not_repaired", "none"), self.findings())
            # From now on order 100 has the newest read, so it is asked first.
            self.assertEqual(self.run_job(), "temporary")
            self.complete()
        self.assertEqual(self.findings(), [("order", "1", "unreadable", "none")])

    def test_missing_order_behind_broken_ones_is_marked(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 21)]
        self.complete()
        del self.store.orders[8:10]
        # Order 10 was deleted. Nobody can read number 9, and the list does not have it.
        with self.broken(*range(1, 10), *range(11, 21)):
            self.assertEqual(self.run_job(FULL), "temporary")
        self.assertNotIn(10, self.live())
        self.assertIn(9, self.live())

    def test_success_in_the_first_load_ends_the_count(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 6)]
        with self.broken(3):
            for _ in range(2):
                self.assertEqual(self.run_job(), "temporary")
        self.complete()
        self.store.orders[2] |= {"date_modified_gmt": when(9000), "total": 9}
        with self.broken(3):
            self.assertEqual(self.run_job(), "temporary")
            self.assertEqual(self.findings(), [("order", "3", "not_repaired", "none")])
        self.complete()
        self.assertEqual(self.differences(), [])

    def test_success_without_a_difference_ends_the_count(self) -> None:
        self.store.products = [product(501), product(502, kind="variable"), variation(601, 502)]
        self.complete()
        for _ in range(3):
            with self.broken(502):
                self.assertEqual(self.run_job(FULL), "temporary")
                self.assertEqual({row[1:3] for row in self.findings()}, {("502", "not_repaired")})
            self.complete(FULL)
            # The stock of the product could not be read either.
            self.assertEqual(self.findings(), [(one, "502", "readable_again", "none") for one in ("product", "stock")])
        self.complete(FULL)
        self.assertEqual(self.findings(), [])

    def test_order_that_the_worker_repaired_ends_the_count(self) -> None:
        self.complete()
        self.store.orders[0] |= {"date_modified_gmt": when(60), "total": 9}
        with self.broken(1001):
            for _ in range(2):
                self.assertEqual(self.run_job(), "temporary")
        self.event("order.updated", 1001)
        self.work()
        self.complete()
        self.assertEqual(self.findings(), [("order", "1001", "readable_again", "none")])

    def test_order_that_overlaps_each_time_is_given_up_too(self) -> None:
        """Its reads work, so they must not end the count."""
        self.complete()
        self.store.orders[0] |= {"date_modified_gmt": when(60), "total": 9}
        with mock.patch.object(reconcile.model, "store", side_effect=reconcile.model.OverlapError):
            for expected in ("overlapping_read", "overlapping_read", None, None):
                self.assertEqual(self.run_job(), expected)
        self.assertEqual(self.findings(), [("order", "1001", "unreadable", "none")])

    def test_order_that_the_shop_cannot_load_is_asked_twice_only(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 6)]
        self.complete()
        self.store.unloadable = {1, 2, 3}
        self.woo.asked.clear()
        self.assertEqual(self.run_job(FULL), "temporary")
        for number in (1, 2, 3):
            self.assertEqual(self.woo.paths().count(f"orders/{number}"), 2)

    def test_only_order_of_a_shop_does_not_block_it(self) -> None:
        """No other order can show that orders work, so this is decided at the end of the third run."""
        with self.broken(1001):
            for expected in ("temporary", "temporary", "temporary", None):
                self.assertEqual(self.run_job(), expected)
            self.complete(FULL)

    def test_orders_that_the_shop_cannot_load_do_not_stop_the_other_groups(self) -> None:
        self.store.orders = [order(number, seconds=number) for number in range(1, 21)]
        self.complete()
        self.store.products[0]["stock_quantity"] = 1
        self.store.unloadable = {1, 2, 3, 4, 5, 6}
        self.assertEqual(self.run_job(FULL), "temporary")
        self.assertEqual(self.as_tenant(self.acme, "select available from inventory_level"), [(1,)])
        self.assertEqual(self.run_job(FULL), "temporary")
        self.assertEqual(self.complete(FULL)["remaining"], 6)  # known by now, so the run is complete
        self.assertEqual(self.complete(FULL)["remaining"], 6)
        self.assertEqual(len(self.live()), 20)

    def test_list_that_fails_does_not_block_the_next_one(self) -> None:
        real = self.client.listing

        def listing(tenant, shop, query, *more, **named):
            if query.path == "orders":
                raise TemporaryError
            return real(tenant, shop, query, *more, **named)

        with mock.patch.object(self.client, "listing", side_effect=listing):
            self.assertEqual(self.run_job(), "temporary")
        self.assertEqual((self.live(), self.live("product")), (set(), {501}))


class WebhookCheckTest(ReconcileTest):
    def test_removed_or_disabled_webhook_is_reported(self) -> None:
        self.complete()
        self.assertEqual(self.findings(), [])
        webhooks = {row["topic"]: row for row in self.store.webhooks}
        webhooks["order.updated"]["status"] = "disabled"
        webhooks["order.deleted"]["status"] = "paused"
        webhooks["product.updated"]["delivery_url"] = "https://connector.example.com/webhooks/woocommerce/another"
        self.store.webhooks.remove(webhooks["order.created"])
        self.complete()
        self.assertEqual(
            self.findings(),
            [
                ("webhook", "order.created", "webhook_missing", "none"),
                ("webhook", "order.deleted", "webhook_not_active", "none"),
                ("webhook", "order.updated", "webhook_not_active", "none"),
                ("webhook", "product.updated", "webhook_missing", "none"),
            ],
        )
        self.assertNotIn(self.woo_key, self.log.getvalue())

    def test_second_webhook_that_works_is_enough_on_any_page(self) -> None:
        good = self.store.webhooks[0]
        others = [good | {"id": 100 + number, "delivery_url": ""} for number in range(120)]
        self.store.webhooks = [good | {"status": "disabled"}, *others, *self.store.webhooks]
        self.complete()
        self.assertEqual(self.findings(), [])

    def test_check_that_fails_does_not_undo_the_comparison(self) -> None:
        self.store.orders.append(order(1002, seconds=60))
        with mock.patch.object(self.client, "webhooks", side_effect=TemporaryError):
            self.complete()
        self.assertEqual(self.findings(), [("webhook", None, "webhooks_not_checked", "none")])
        self.assertEqual(self.live(), {1001, 1002})

    def change(self, minutes: int) -> None:
        self.shopify.objects["orders"][0]["updatedAt"] = shopify_when(minutes)

    def silent(self) -> bool:
        return ("order", None, "webhooks_silent", "none") in self.findings()

    def test_changes_without_any_event_over_several_runs(self) -> None:
        self.shopify.objects["orders"] = [shopify_order()]
        self.complete(shop=self.other)
        results = []
        for minutes in (10, 20, 30, 40):
            self.change(minutes)
            self.complete(shop=self.other)
            results.append(self.silent())
        self.assertEqual(results, [False, False, True, True])
        self.assertIn("webhooks silent", self.log.getvalue())
        # One event of this kind, about any order, and it is not silent any more.
        self.event("orders/create", 4711, self.other)
        self.change(50)
        self.complete(shop=self.other)
        self.assertFalse(self.silent())

    def test_events_of_another_kind_do_not_hide_the_silence(self) -> None:
        self.shopify.objects["orders"] = [shopify_order()]
        self.complete(shop=self.other)
        for minutes in (10, 20, 30):
            self.change(minutes)
            self.complete(shop=self.other)
            self.event("products/update", 501, self.other)
        self.complete(shop=self.other)
        self.assertTrue(self.silent())

    def test_some_lost_events_are_not_silence(self) -> None:
        self.shopify.objects["orders"] = [shopify_order(), shopify_order(1002)]
        self.complete(shop=self.other)
        for minutes in (10, 20, 30, 40):
            self.change(minutes)
            self.shopify.objects["orders"][1]["updatedAt"] = shopify_when(minutes)
            self.event("orders/updated", 1002, self.other)
            self.work()
            self.complete(shop=self.other)
            self.assertEqual(self.findings(), [("order", "1001", "stale_here", "replaced")])


class CursorTest(ReconcileTest):
    def test_empty_first_page_keeps_the_cursor(self) -> None:
        self.shopify.objects["orders"] = [shopify_order()]
        shops = (self.shop, self.other)
        for shop in shops:
            self.complete(shop=shop)
        before = [self.cursor(shop=shop) for shop in shops]
        self.assertNotIn((None,), before)
        self.store.orders, self.shopify.objects["orders"] = [], []
        for shop in shops:
            self.complete(shop=shop)
        self.assertEqual([self.cursor(shop=shop) for shop in shops], before)

    def test_cursor_does_not_go_back(self) -> None:
        self.store.orders = [order(1, seconds=100), order(2, seconds=300)]
        self.complete()
        self.complete()
        before = self.cursor()
        del self.store.orders[1]
        self.complete()
        self.assertEqual(self.cursor(), before)
        self.assertEqual(before[0], datetime(2026, 12, 1, 0, 5, tzinfo=UTC))

    def test_change_read_starts_before_the_cursor(self) -> None:
        self.complete()
        self.woo.asked.clear()
        self.complete()
        (asked,) = [one for one in self.woo.asked if one.path == "orders"]
        # Ten minutes, and one second because this limit is exclusive.
        self.assertEqual(asked.query["modified_after"], "2026-11-30T23:49:59")

    def test_time_from_the_future_does_not_blind_the_change_read(self) -> None:
        self.store.orders = [order(1), order(2) | {"date_modified_gmt": "2039-01-01T00:00:00"}]
        self.complete()
        self.complete()
        self.assertEqual(self.cursor()[0].year, 2026)

    def test_shopify_order_that_moves_in_front_of_the_cursor_comes_with_the_next_run(self) -> None:
        """The list never shows it. A cursor from a later page than the first would lose it for the change read."""
        orders = self.shopify.objects["orders"] = [
            shopify_order(number, minutes=number / 40) for number in range(1, 211)
        ]
        self.read_without_http()
        self.complete(shop=self.other)
        before = self.cursor(shop=self.other)
        pages = []

        def move(_shop: str) -> None:
            if self.fake.queries[-1].name == "OrdersByUpdate":
                pages.append(1)
                if len(pages) == 2:
                    orders[0] |= {"updatedAt": shopify_when(200), "totalPriceSet": money("1.00")}

        self.fake.hold_query = move
        self.complete(shop=self.other)
        self.assertEqual([int(row[0]) for row in self.differences(self.other)], [1, 1])
        self.assertEqual((len(pages), self.cursor(shop=self.other)), (3, before))
        self.complete(shop=self.other)
        self.assertEqual(self.differences(self.other), [])

    def test_object_that_could_not_be_repaired_keeps_the_cursor(self) -> None:
        self.complete()
        before = self.cursor()
        self.store.orders += [order(1002, seconds=60), order(1003, seconds=70)]
        real = self.readers.readers["woocommerce"].read

        def fails_once(request, timeout):
            if request.source_id == "1002":
                raise TemporaryError
            return real(request, timeout)

        with mock.patch.object(self.readers.readers["woocommerce"], "read", side_effect=fails_once):
            self.assertEqual(self.run_job(), "temporary")
        self.assertEqual(self.live(), {1001, 1003})
        self.assertIn(("order", "1002", "not_repaired", "none"), self.findings())
        self.assertEqual((self.cursor(), self.counts()["remaining"]), (before, 1))
        self.complete()
        self.assertEqual((self.live(), self.cursor()[0].minute), ({1001, 1002, 1003}, 1))

    def test_shop_that_is_away_ends_the_run_early(self) -> None:
        self.complete()
        self.store.orders += [order(number, seconds=60) for number in range(1, 50)]
        with mock.patch.object(self.readers.readers["woocommerce"], "read", side_effect=TemporaryError) as read:
            self.assertEqual(self.run_job(), "temporary")
        # One new order, the one that is stored, and the next three twice. Nobody asks for the other 45.
        self.assertEqual(read.call_count, 2 * self.job.settings.tries + 3 * 2)
        self.assertEqual(self.findings(), [])

    def test_object_that_cannot_be_read_is_reported_and_stops_nothing(self) -> None:
        self.complete()
        self.store.orders += [order(1002, seconds=60) | {"currency": "dollars"}, order(1003, seconds=70)]
        self.assertEqual(self.complete()["remaining"], 1)
        self.assertEqual(self.live(), {1001, 1003})
        self.assertIn(("order", "1002", "unreadable", "none"), self.findings())
        self.assertIn("order.currency is not a currency code", self.log.getvalue())
        self.assertEqual(self.cursor()[0].minute, 1)
        # It is in the full list, so it is not gone, and it is reported again.
        self.complete(FULL)
        self.assertEqual(self.findings(), [("order", "1002", "unreadable", "none")])


class FirstLoadTest(ReconcileTest):
    def spread(self, days: list[int]) -> None:
        """One order for each age."""
        now = datetime.now(UTC)
        self.store.orders = []
        for number, age in enumerate(days, start=1):
            created = (now - timedelta(days=age)).strftime("%Y-%m-%dT%H:%M:%S")
            self.store.orders.append(order(number) | {"date_created_gmt": created, "date_modified_gmt": created})

    def by_creation(self) -> list[tuple]:
        return [
            (asked.query.get("after"), asked.query.get("before"))
            for asked in self.woo.asked
            if asked.path == "orders" and asked.query["orderby"] == "id"
        ]

    def test_load_that_stops_goes_on_from_the_last_complete_slice(self) -> None:
        self.spread([1, 3, 10, 12, 20, 400])
        real, stop_at = self.readers.readers["woocommerce"].read, "4"

        def fails(request, timeout):
            if request.source_id == stop_at:
                raise TemporaryError
            return real(request, timeout)

        with mock.patch.object(self.readers.readers["woocommerce"], "read", side_effect=fails):
            self.assertEqual(self.run_job(), "temporary")
        self.assertEqual(self.live(), {1, 2, 3})
        newest, back_to, completed = self.cursor("newest_source_time, loaded_back_to, completed_at")
        age = datetime.now(UTC) - back_to
        self.assertEqual((round(age / timedelta(days=1)), completed), (7, None))
        self.assertLess(datetime.now(UTC) - newest, timedelta(days=2))
        self.assertFalse(self.job.compare(self.acme, self.shop, FULL)[0])  # it would report all others as lost
        self.woo.asked.clear()
        self.complete()
        self.assertEqual(self.live(), {1, 2, 3, 4, 5, 6})
        spans = self.by_creation()
        self.assertEqual(spans[0][1][:10], back_to.date().isoformat())  # nothing newer is read again
        self.assertNotIn("orders/1", self.woo.paths())
        self.assertNotIn("orders/3", self.woo.paths())  # stored already, although its slice was not complete
        self.assertIsNone(spans[-1][0])
        self.assertIsNotNone(self.cursor("completed_at")[0])
        self.woo.asked.clear()
        self.complete()
        self.assertEqual(self.by_creation(), [])  # a load that is complete is never done again

    def test_process_that_is_killed_during_the_load(self) -> None:
        self.spread([1, 10])
        reached, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def hold(asked) -> None:
            if asked.path == "orders/2" and not reached.is_set():
                reached.set()
                go.wait(30)

        self.woo.hold = hold
        process = self.start_job("--shop", str(self.shop))
        self.assertTrue(reached.wait(30))
        process.send_signal(signal.SIGKILL)
        process.wait(20)
        go.set()
        self.assertEqual((self.live(), self.cursor("completed_at")), ({1}, (None,)))
        self.assertIsNotNone(self.cursor("loaded_back_to")[0])
        self.wait_for(lambda: self.job.compare(self.acme, self.shop, CHANGES)[0])
        self.assertEqual(self.live(), {1, 2})
        self.assertNotIn("orders/1", self.woo.paths()[self.woo.paths().index("orders/2") + 1 :])

    def start_job(self, *arguments: str):
        process = self.start_script(
            "reconcile_process.py", str(self.woo.port), self.woo.authority, *arguments, shopify=False
        )
        self.go(process)
        return process

    def test_change_during_the_load_is_not_lost(self) -> None:
        """The cursor is the newest time of the first page. An object of that page that changes during the load, before
        a later page shows a newer time, must be read by the change read."""
        self.store.orders = [order(number, seconds=number) for number in range(1, 251)]
        now = datetime.now(UTC)
        for row in self.store.orders:
            row["date_created_gmt"] = now.strftime("%Y-%m-%dT%H:%M:%S")
        done = []

        def change(asked) -> None:
            if asked.path == "orders" and asked.query["offset"] == "180" and not done:
                done.append(1)
                self.store.orders[0] |= {"date_modified_gmt": when(50_000), "total": 5}
                self.store.orders[-1] |= {"date_modified_gmt": when(90_000), "total": 6}

        self.woo.hold = change
        self.complete()
        self.assertEqual((done, self.differences()), ([1], []))

    def test_load_of_an_empty_shop_starts_again_and_ends(self) -> None:
        self.store.orders = []
        self.complete()
        self.assertEqual((self.cursor()[0], self.cursor("completed_at is null")[0]), (None, False))
        self.store.orders = [order(1)]
        self.complete()
        self.assertEqual(self.live(), {1})

    def test_empty_slices_are_read_again_after_a_stop(self) -> None:
        """An order was created since they were read. The change read does not bring it: the cursor comes from an old
        order that was changed after that."""
        self.spread([1, 200])
        self.store.orders[1]["date_modified_gmt"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        self.add_cursor(self.acme, self.shop, "order")
        back_to = datetime.now(UTC) - timedelta(days=100)
        self.as_tenant(self.acme, "update sync_cursor set loaded_back_to = %s", (back_to,))
        self.complete()
        self.assertEqual(self.live(), {1, 2})

    def test_shopify_loads_only_what_the_window_shows(self) -> None:
        self.as_tenant(self.acme, "update shop set order_window_days = 60 where id = %s", (self.other,))
        self.shopify.objects["orders"] = [shopify_order()]
        self.complete(shop=self.other)
        filters = [query.variables["filter"] for query in self.fake.queries if query.name == "OrdersByCreation"]
        self.assertEqual(len(filters), 5)  # up to 7, 14, 28 and 56 days ago, then the rest
        self.assertNotIn(">=", filters[-1])


class LongListTest(ReconcileTest):
    """The limits of the clients are small here, so that a few objects are too many for one list."""

    def small(self, objects: int = 25):
        one = mock.patch.object(woocommerce_client, "MAX_OBJECTS", objects)
        other = mock.patch.object(shopify_client, "MAX_OBJECTS", objects)
        for patch in (one, other):
            patch.start()
            self.addCleanup(patch.stop)

    def test_woocommerce_products_above_the_limit_with_drafts(self) -> None:
        zero = "0000-00-00T00:00:00"
        self.store.products = []
        for number in range(1, 91):
            created = (datetime(2026, 1, 1) + timedelta(days=number * number / 100)).strftime("%Y-%m-%dT%H:%M:%S")
            row = product(number) | {"date_created_gmt": created, "date_modified_gmt": created}
            if number % 3 == 0:  # more drafts than one list may have
                row |= {"date_created_gmt": zero, "date_created": created, "status": "draft"}
            self.store.products.append(row)
        self.small()
        self.complete()
        self.assertEqual(self.live("product"), set(range(1, 91)))
        self.store.products[70]["stock_quantity"] = 1
        del self.store.products[9]
        counts = self.complete(FULL)
        self.assertEqual(
            {row[:3] for row in self.findings()},
            {
                ("product", "10", "gone_at_source"),
                ("stock", "10", "gone_at_source"),
                ("stock", "71", "different_at_same_time"),
            },
        )
        self.assertEqual(counts["repaired"], 3)
        self.assertGreater(len([one for one in self.woo.asked if one.path == "products" and "before" in one.query]), 3)

    def test_woocommerce_changes_above_the_limit(self) -> None:
        self.complete()
        self.store.orders += [order(number, seconds=number * 60) for number in range(1, 91)]
        self.small()
        self.complete()
        self.assertEqual(self.differences(), [])

    def test_shopify_lists_above_the_limit(self) -> None:
        self.shopify.objects = {
            "orders": [shopify_order(n, minutes=n / 2) | {"createdAt": shopify_when(n / 2)} for n in range(1, 251)],
            "products": [],
            # Ids and creation times do not have the same order here, and this list has no sort key.
            "inventoryItems": [item(n, 1) | {"createdAt": shopify_when(n * 7 % 151)} for n in range(1, 151)],
        }
        self.small(130)
        self.read_without_http()
        self.complete(shop=self.other)
        self.assertEqual(self.live(shop=self.other), set(range(1, 251)))
        self.complete(FULL, self.other)
        self.assertEqual(self.live("inventory_level", "source_item_id", self.other), set(range(1, 151)))
        self.assertEqual({row[2] for row in self.findings()}, {"missing_here"})

    def test_objects_with_one_time_end_the_run_with_an_error(self) -> None:
        self.store.products = [product(number) | {"date_created_gmt": when(0)} for number in range(1, 60)]
        self.shopify.objects["orders"] = [shopify_order(number) for number in range(1, 301)]
        self.small()
        for shop in (self.shop, self.other):
            self.assertEqual(self.run_job(CHANGES, shop), "permanent")


class ErrorTest(ReconcileTest):
    def test_throttle_and_failures_in_a_list_lose_nothing(self) -> None:
        """Two pages each. The one order that differs is the last of the second page."""
        self.store.orders = [order(number, seconds=number) for number in range(1, 121)]
        self.shopify.objects["orders"] = [shopify_order(number) for number in range(1, 121)]
        for shop in (self.shop, self.other):
            self.complete(shop=shop)
        self.store.orders[-1]["total"] = 5
        self.shopify.objects["orders"][0]["totalPriceSet"] = money("5.00")
        self.woo.faults = [503, None, (429, b"", {"Retry_After": "1"}), 500, "lost"]
        self.fake.query_faults = ["throttle", None, 503, "cut"]
        for shop in (self.shop, self.other):
            self.complete(shop=shop)
            self.assertEqual((self.counts()["repaired"], self.differences(shop)), (1, []))
        self.assertEqual((self.woo.faults, self.fake.query_faults), ([], []))

    def test_pause_that_is_too_long_ends_the_run(self) -> None:
        self.woo.faults = [(503, b"", {"Retry_After": "3600"})]
        self.assertEqual(self.run_job(), "throttled")
        self.assertEqual(self.as_tenant(self.acme, "select finished_at is null from reconciliation_run"), [(False,)])

    def test_new_number_for_every_try(self) -> None:
        """An answer that comes after a wait must not carry the number from before it."""
        numbers = []
        real = reconcile.Run._number

        def note(run) -> reconcile.Number:
            numbers.append(real(run))
            return numbers[-1]

        self.complete()
        self.store.orders[0]["date_modified_gmt"] = when(60)
        self.woo.faults = [None, 500, 500]
        with mock.patch.object(reconcile.Run, "_number", note):
            self.complete()
        stored = self.as_tenant(self.acme, "select read_number from shop_order")[0][0]
        self.assertEqual([number.value for number in numbers].index(stored), 3)

    def test_refused_access_stops_the_shop(self) -> None:
        self.store.keys.clear()
        self.assertEqual(self.run_job(), "access")
        self.assertEqual(self.status(), "authorize_again")

    def test_shop_that_is_paused_during_the_run_gets_nothing_written(self) -> None:
        def pause(asked) -> None:
            if asked.path.startswith("orders/"):
                self.as_tenant_elsewhere("update shop set status = 'paused' where id = %s", self.shop)

        self.woo.hold = pause
        self.assertEqual(self.run_job(), "shop_not_active")
        self.assertEqual(self.live(), set())

    def as_tenant_elsewhere(self, query: str, *params: object) -> None:
        """From the thread of the fake server."""
        with db.connect(db.APP_ROLE, self.dbname) as conn, db.tenant_transaction(conn, self.acme):
            conn.execute(query, params)

    def test_unexpected_error_is_logged_without_its_text(self) -> None:
        with mock.patch.object(reconcile.Run, "_check", side_effect=KeyError("MARKER")):
            self.assertEqual(self.run_job(), "unexpected:KeyError")
        self.assertIn("unexpected KeyError at reconcile.py:", self.log.getvalue())


class DeleteEventTest(ReconcileTest):
    """A worker reads a delete between the read of the job and its write. No row can remember the empty read."""

    def test_deleted_order_does_not_come_back(self) -> None:
        self.complete()
        for shop, topic in ((self.shop, "order.deleted"), (self.other, "orders/delete")):
            with self.subTest(topic=topic):
                self.complete(shop=shop)
                self.store.orders.append(order(1002, seconds=60))
                self.shopify.objects["orders"] = [shopify_order(1002)]
                sources = self.job.sources["woocommerce" if shop == self.shop else "shopify"]
                real, done = sources.read, []

                def read(request, timeout, real=real, done=done, topic=topic, shop=shop):
                    states = real(request, timeout)
                    if request.source_id == "1002" and not done:
                        done.append(1)
                        self.store.orders = [row for row in self.store.orders if row["id"] != 1002]
                        self.shopify.objects["orders"] = []
                        self.event(topic, 1002, shop)
                        self.work()
                    return states

                with mock.patch.object(sources, "read", read):
                    self.complete(shop=shop)
                self.assertEqual(done, [1])
                self.assertNotIn(1002, self.live(shop=shop))
                self.assertIn(("order", "1002", "gone_at_source", "marked_gone"), self.findings())

    def test_deleted_variations_take_their_product_with_them(self) -> None:
        """The product itself sends no event (docs/data-model.md)."""
        self.complete()
        self.store.products += [product(502, 60, kind="variable"), variation(601, 502)]
        source = self.job.sources["woocommerce"]
        real, done = source.read, []

        def read(request, timeout):
            states = real(request, timeout)
            if request.source_id == "502" and not done:
                done.append(1)
                del self.store.products[1:]
                self.event("product.deleted", 601)
                self.work()
            return states

        with mock.patch.object(source, "read", read):
            self.complete()
        self.assertEqual((done, self.live("product"), self.live("variant")), ([1], {501}, {501}))


class LockTest(ReconcileTest):
    def start_job(self, *arguments: str):
        process = self.start_script(
            "reconcile_process.py", str(self.woo.port), self.woo.authority, *arguments, shopify=False
        )
        self.go(process)
        return process

    def held(self) -> tuple[threading.Event, threading.Event]:
        """The first request for the orders waits until the second event is set."""
        reached, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def hold(asked) -> None:
            if asked.path == "orders" and not reached.is_set():
                reached.set()
                go.wait(30)

        self.woo.hold = hold
        return reached, go

    def runs(self) -> list[tuple]:
        return self.as_tenant(
            self.acme, "select finished_at is not null, error_class from reconciliation_run order by started_at"
        )

    def test_two_runs_of_one_shop_never_overlap(self) -> None:
        reached, go = self.held()
        process = self.start_job("--shop", str(self.shop))
        self.assertTrue(reached.wait(30))
        for kind in (CHANGES, FULL):
            self.assertEqual(self.job.compare(self.acme, self.shop, kind), (False, "another run is active"))
        self.assertIsNone(self.run_job(shop=self.other))  # another shop is not held up
        second = self.start_job("--shop", str(self.shop))
        _, log = second.communicate(timeout=30)
        self.assertEqual(second.returncode, 1)
        self.assertIn("did not run: another run is active", log)
        go.set()
        _, log = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, log)
        self.assertEqual(self.runs(), [(True, None)] * 2)
        self.assertIsNone(self.run_job())

    def test_killed_run_does_not_block_the_next_one(self) -> None:
        reached, go = self.held()
        process = self.start_job("--shop", str(self.shop))
        self.assertTrue(reached.wait(30))
        process.send_signal(signal.SIGKILL)
        process.wait(20)
        go.set()
        self.assertEqual(self.runs(), [(False, None)])
        self.assertIn((self.acme, self.shop), self.due())
        # The server notices the closed connection at once, but not in the same moment.
        self.wait_for(lambda: self.job.compare(self.acme, self.shop, CHANGES)[0])
        self.assertEqual(self.runs(), [(False, None), (True, None)])

    def due(self) -> list[tuple]:
        return self.app.execute("select * from shops_due('changes', '15 minutes', '5 minutes')").fetchall()

    def test_run_that_lost_its_lock_writes_nothing(self) -> None:
        """The database ends the connection of a run, for example because the process was frozen."""
        reached, go = self.held()
        problems = []

        def run() -> None:
            try:
                self.job.compare(self.acme, self.shop, CHANGES)
            except psycopg.Error as error:
                problems.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(reached.wait(30))
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            query = "select pg_terminate_backend(pid) from pg_locks where locktype = 'advisory' and classid = %s"
            self.assertEqual(admin.execute(query, (RUN_LOCK,)).fetchall(), [(True,)])
        second = self.new_job()
        self.wait_for(lambda: second.compare(self.acme, self.shop, CHANGES)[0])
        before = self.everything()
        go.set()
        thread.join(30)
        self.assertEqual((len(problems), self.everything()), (1, before))
        self.assertEqual(self.runs(), [(False, None), (True, None)])

    def test_frozen_run_loses_its_lock(self) -> None:
        with self.job._connect() as conn:
            limits = [
                conn.execute(f"show {name}").fetchone()[0] for name in ("idle_session_timeout", "tcp_keepalives_idle")
            ]
        self.assertEqual(limits, ["10min", "30"])
        with self.assertRaises(ValueError):
            Settings(frozen=100)

    def test_long_wait_keeps_the_lock_and_shows_life(self) -> None:
        job = self.new_job(ping=0.2)
        with job._connect() as conn:
            conn.execute("select set_config('idle_session_timeout', '700', false)")
            job._wait(conn, 1.5)
            self.assertEqual(conn.execute("select 1").fetchone(), (1,))

    def test_stop_signal_ends_a_run_during_a_wait(self) -> None:
        self.woo.faults = [(429, b"", {"Retry_After": "60"})]
        process = self.start_job()
        self.wait_for(lambda: self.woo.asked, 30)
        self.wait_for(lambda: not self.woo.faults and self.runs(), 30)
        process.send_signal(signal.SIGTERM)
        _, log = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, log)
        self.assertEqual(self.runs(), [(False, None)])
        self.assertIn("stopped", log)


class JobTest(ReconcileTest):
    def kinds(self) -> list[tuple]:
        return self.as_tenant(self.acme, "select shop_id, kind from reconciliation_run order by started_at")

    def test_every_due_shop_once_and_the_change_reads_first(self) -> None:
        self.job.run(once=True)
        kinds = self.kinds()
        # A full comparison that is due goes first, but never two of them in a row.
        self.assertEqual([kind for _, kind in kinds], [CHANGES, FULL, CHANGES, FULL])
        self.assertEqual({shop for shop, _ in kinds}, {self.shop, self.other})
        self.job.run(once=True)
        self.assertEqual(len(self.kinds()), 4)  # nobody is due

    def test_change_read_that_gets_due_does_not_wait_for_all_full_ones(self) -> None:
        """Both full comparisons are late. After the first one, the change read has its turn."""
        self.job.run(once=True)
        self.as_tenant(self.acme, "update reconciliation_run set started_at = started_at - interval '2 days'")
        self.assertTrue(self.job.step())
        self.assertTrue(self.job.step())
        self.assertTrue(self.job.step())
        self.as_tenant(
            self.acme,
            "update reconciliation_run set started_at = now() - interval '1 day' where shop_id = %s "
            "and kind = 'changes'",
            (self.shop,),
        )
        self.assertTrue(self.job.step())
        self.assertTrue(self.job.step())
        self.assertEqual(self.kinds()[-2][1], FULL)
        self.assertEqual(self.kinds()[-1], (self.shop, CHANGES))

    def test_overdue_full_comparison_does_not_starve(self) -> None:
        """More change reads are due than one process can do."""
        job = self.new_job(changes_every=0.000001)
        for _ in range(6):
            self.assertTrue(job.step())
        kinds = [kind for _, kind in self.kinds()]
        self.assertEqual(sorted(kinds), [CHANGES] * 4 + [FULL] * 2)
        self.assertNotIn((FULL, FULL), list(zip(kinds, kinds[1:], strict=False)))
        # Not overdue yet: the change reads go first.
        self.as_tenant(
            self.acme,
            "update reconciliation_run set started_at = now() - interval '24 hours 30 minutes' where kind = 'full'",
        )
        for _ in range(4):
            self.assertTrue(job.step())
        self.assertEqual({kind for _, kind in self.kinds()[-4:]}, {CHANGES})

    def test_database_error_that_comes_again_waits_like_any_other(self) -> None:
        due = "select shop_id from shops_due('changes', '15 minutes', '5 minutes')"
        self.add_run(self.acme, self.shop, 60, 59)
        with mock.patch.object(reconcile.Run, "_check", side_effect=psycopg.errors.QueryCanceled("MARKER")):
            for expected in (True, False):
                with self.assertRaises(psycopg.errors.QueryCanceled):
                    self.job.compare(self.acme, self.shop, CHANGES)
                self.assertEqual((self.shop,) in self.app.execute(due).fetchall(), expected)
        errors = self.as_tenant(self.acme, "select error_class from reconciliation_run order by started_at")
        self.assertEqual(errors, [(None,), (None,), ("database",)])

    def test_platform_without_settings_is_skipped_with_one_warning(self) -> None:
        del self.job.sources["shopify"]
        self.job.run(once=True)
        self.job.run(once=True)
        self.assertEqual({shop for shop, _ in self.kinds()}, {self.shop})
        self.assertEqual(self.log.getvalue().count("this process has no settings for shopify"), 1)

    def test_failed_run_is_not_tried_again_at_once(self) -> None:
        self.store.webhooks = []
        with mock.patch.object(self.client, "listing", side_effect=TemporaryError):
            self.job.run(once=True)
        self.assertEqual([kind for shop, kind in self.kinds() if shop == self.shop], [CHANGES])

    def test_database_that_is_away_does_not_end_the_job(self) -> None:
        steps = [psycopg.OperationalError("MARKER"), True, False]
        with mock.patch.object(Job, "step", side_effect=steps), mock.patch.object(Job, "_sleep") as sleep:
            self.job.run(once=True)
        self.assertEqual(sleep.call_count, 1)

    def test_command_with_a_report(self) -> None:
        self.complete()
        self.store.orders[0] |= {"date_modified_gmt": when(60), "total": 5}
        self.store.webhooks.pop(0)
        self.complete()
        out = StringIO()
        with mock.patch.dict(os.environ, {"CONNECTOR_DB_NAME": self.dbname}), redirect_stdout(out):
            reconcile.main({}, ["--shop", str(self.shop), "--report"])
        lines = out.getvalue().splitlines()
        self.assertRegex(lines[0], r"changes  complete: compared 3, loaded 0, repaired 1, .*remaining 0")
        self.assertEqual(
            lines[1:3],
            [
                "    order: stale_here, replaced: 1, e.g. 1001",
                "    webhook: webhook_missing, none: 1, e.g. order.created",
            ],
        )
        self.assertEqual(len(lines), 4)

    def test_wrong_commands(self) -> None:
        shop = str(self.shop)
        for arguments in (["--accept-gone"], ["--report"], ["--kind", "full"], ["--shop", shop, "--accept-gone"]):
            with self.subTest(arguments=arguments), mock.patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
                reconcile.main({}, arguments)
        with mock.patch.dict(os.environ, {"CONNECTOR_DB_NAME": self.dbname}):
            with self.assertRaisesRegex(SystemExit, "no shop with this id"):
                reconcile.main({}, ["--shop", str(UUID(int=1)), "--report"])

    def test_no_personal_data_and_no_key_in_the_reports(self) -> None:
        self.store.orders += [order(1002, seconds=60)]
        self.complete()
        self.complete(FULL)
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            for table in ("sync_cursor", "reconciliation_run", "reconciliation_finding"):
                text = str(admin.execute(f"select t::text from {table} t").fetchall())
                for hidden in ("Private Person", "Secret blue mug", self.woo_key):
                    self.assertNotIn(hidden, text)


class SettingsTest(TestCase):
    def test_settings_that_cannot_work_are_refused(self) -> None:
        for wrong in ({"changes_every": 0}, {"tries": 0}, {"overlap": -1}, {"gone_share": 2}, {"ping": 400}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                Settings(**wrong)

    def test_group_of_every_resource(self) -> None:
        for source in (lists.ShopifyLists, lists.WooCommerceLists):
            self.assertEqual({one for group in source.groups for one in group}, set(Resource))
