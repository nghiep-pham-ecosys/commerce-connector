"""The event worker against a real Postgres, as connector_app, with a fake reader."""

import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import TestCase, mock
from uuid import UUID, uuid4

from commerce_connector import dead_events, db, intake
from commerce_connector import worker as worker_module
from commerce_connector.reader import (
    AccessError,
    NoReaderError,
    PermanentError,
    Resource,
    SetupError,
    StockLevel,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.secret_box import KEYS_VARIABLE
from commerce_connector.worker import Claim, LeaseLost, Settings, Worker, parse_topic
from fake_reader import PRICE, SKU, TEN, TITLE, FakeReader, at, order, product, stock
from support import MigratedDatabaseTest, SilentProxy

ORDER, PRODUCT, STOCK = Resource.ORDER, Resource.PRODUCT, Resource.STOCK


class WorkerTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        # Expected warnings must not fill the output of the tests.
        logger = logging.getLogger("commerce_connector")
        handler = logging.NullHandler()
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.acme = self.add_tenant("acme")
        self.shop = self.add_shop(self.acme, "acme")
        self.reader = FakeReader()
        self.worker = self.new_worker()

    def new_worker(self, reader: FakeReader | None = None, **settings) -> Worker:
        # No backoff, so that a test can go on at once. The tests of the backoff set their own values.
        return Worker(reader or self.reader, Settings(**{"backoff_base": 0.001} | settings), self.dbname)

    def add(
        self,
        topic: str = "order.updated",
        source_id: str = "1001",
        minutes: float | None = None,
        location: str | None = None,
        shop: UUID | None = None,
        tenant: UUID | None = None,
    ) -> UUID:
        # Due since a minute: with "now" the event is not due if the clock of this machine steps back.
        tenant = tenant or self.acme
        return self.as_tenant(
            tenant,
            """
            insert into raw_event
                (tenant_id, shop_id, delivery_key, topic, source_id, source_location_id, source_updated_at,
                 next_attempt_at)
            values (%s, %s, %s, %s, %s, %s, %s, now() - interval '1 minute') returning id
            """,
            (
                tenant,
                shop or self.shop,
                uuid4().hex,
                topic,
                source_id,
                location,
                None if minutes is None else at(minutes),
            ),
        )[0][0]

    def event(self, event_id: UUID, columns: str = "status, outcome", tenant: UUID | None = None) -> tuple:
        return self.as_tenant(tenant or self.acme, f"select {columns} from raw_event where id = %s", (event_id,))[0]

    def rows(self, query: str, *params) -> list[tuple]:
        return self.as_tenant(self.acme, query, params)

    def end_lease(self, event_id: UUID) -> None:
        self.rows(
            "update raw_event set lease_until = now() - interval '1 minute' where id = %s and status = 'claimed'",
            event_id,
        )

    def make_due(self) -> None:
        self.rows("update raw_event set next_attempt_at = now() - interval '1 minute' where status = 'pending'")

    def live(self, table: str = "shop_order", source_id: str = "1001") -> bool | None:
        """None if there is no row."""
        rows = self.rows(f"select gone_at is null from {table} where source_id = %s", source_id)
        return rows[0][0] if rows else None

    def order_minutes(self, source_id: str = "1001") -> float:
        return (self.rows("select source_updated_at from shop_order where source_id = %s", source_id)[0][0] - TEN) / (
            timedelta(minutes=1)
        )

    def lines(self) -> list[str]:
        return [name for (name,) in self.rows("select source_id from order_line order by 1")]

    def run_event(self, *steps, topic="order.updated", source_id="1001", minutes=None, location=None, shop=None):
        """Store one event, work on it once and return its status and outcome."""
        self.reader.set(parse_topic(topic)[0], source_id, *steps)
        # An event that waits for another try must not come first.
        self.rows("update raw_event set next_attempt_at = now() + interval '1 day' where status = 'pending'")
        event = self.add(topic, source_id, minutes, location, shop)
        self.assertTrue(self.worker.step())
        return self.event(event)

    def start_read(self, state, worker: Worker | None = None, **event) -> tuple[Claim, object]:
        """Claim now, so that this read started now. Its answer is applied later with `finish`."""
        self.add(**event)
        return (worker or self.worker).claim(), state

    def finish(self, started: tuple[Claim, object], worker: Worker | None = None) -> tuple:
        """What step() does after the read."""
        worker, (claim, state) = worker or self.worker, started
        try:
            worker.apply(claim, state)
        except LeaseLost:
            raise
        except Exception as error:
            worker.fail(claim, error)
        return self.event(claim.event_id)

    @contextmanager
    def held_before_commit(self):
        """A worker that stops between its last statement and the commit."""
        holder, written, go_on = self.new_worker(), threading.Event(), threading.Event()
        original = holder._let_go

        def let_go(*arguments) -> None:
            original(*arguments)
            written.set()
            go_on.wait(10)

        holder._let_go = let_go
        try:
            yield holder, written, go_on
        finally:
            go_on.set()

    def wait_until_blocked(self) -> None:
        admin, deadline = self.connect(db.ADMIN_ROLE), time.monotonic() + 8
        query = "select 1 from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
        while not admin.execute(query).fetchone():
            self.assertLess(time.monotonic(), deadline, "the second worker never waited for the first")
            time.sleep(0.01)


class ApplyTest(WorkerTest):
    def test_order_with_lines(self) -> None:
        self.assertEqual(self.run_event(order(minutes=5), minutes=5), ("done", "applied"))
        row = self.rows(
            """
            select shop_id, order_number, status, source_status, total, currency, source_created_at,
                   source_updated_at, gone_at from shop_order
            """
        )
        self.assertEqual(row, [(self.shop, "1001", "paid", "processing", Decimal("24.68"), "USD", TEN, at(5), None)])
        self.assertEqual(
            self.rows(
                "select source_id, sku, title, quantity, unit_price, source_updated_at from order_line order by 1"
            ),
            [(line, SKU, TITLE, Decimal(2), PRICE, at(5)) for line in ("L1", "L2")],
        )
        # The clock can step, so this is only roughly now.
        near = "select fetched_at between now() - interval '1 minute' and now() + interval '1 minute' from shop_order"
        self.assertEqual(self.rows(near), [(True,)])
        self.assertEqual(
            self.rows("select attempts, lease_until, claim_token, error_class from raw_event"), [(1, None, None, None)]
        )

    def test_product_with_variants_and_stock(self) -> None:
        self.assertEqual(self.run_event(product(), topic="product.updated", source_id="501"), ("done", "applied"))
        self.assertEqual(
            self.rows(
                """
                select v.source_id, source_item_id, price, p.source_id
                from variant v join product p on p.id = product_id order by 1
                """
            ),
            [("V1", "I-V1", PRICE, "501"), ("V2", "I-V2", PRICE, "501")],
        )
        levels = stock({"A": (3, 0), "B": (None, 0)})
        self.assertEqual(
            self.run_event(levels, topic="inventory_levels/update", source_id="701", location="A"), ("done", "applied")
        )
        self.assertEqual(
            self.rows("select source_location_id, available from inventory_level order by 1"),
            [("A", Decimal(3)), ("B", None)],
        )

    def test_reader_is_asked_for_the_resource_of_the_event_without_an_open_transaction(self) -> None:
        open_transactions = []

        def look():
            open_transactions.append(
                self.connect(db.ADMIN_ROLE)
                .execute(
                    """
                    select count(*) from pg_stat_activity
                    where datname = current_database() and usename = 'connector_app' and xact_start is not null
                    """
                )
                .fetchone()[0]
            )
            self.assertEqual(self.rows("select status from raw_event"), [("claimed",)], "the claim is committed")
            return order()

        self.assertEqual(self.run_event(look), ("done", "applied"))
        self.assertEqual(open_transactions, [0])
        request = self.reader.requests[0]
        self.assertEqual(
            (request.tenant_id, request.shop_id, request.platform, request.resource, request.source_id),
            (self.acme, self.shop, "woocommerce", ORDER, "1001"),
        )

    def test_number_is_taken_and_visible_before_the_read(self) -> None:
        during = []

        def look():
            during.append(self.rows("select read_number from raw_event")[0][0])
            during.append(self.app.execute("select nextval('read_number_seq')").fetchone()[0])
            return order()

        self.run_event(look)
        self.assertEqual(self.rows("select read_number from shop_order"), [(during[0],)])
        self.assertLess(during[0], during[1])

    def test_wrong_resource_from_the_reader_is_not_stored(self) -> None:
        for wrong in (order("1002"), product("1001")):
            with self.subTest(type(wrong).__name__):
                self.assertEqual(self.run_event(wrong), ("pending", None))
                self.assertEqual(self.rows("select 1 from shop_order union all select 1 from product"), [])
                self.rows("update raw_event set status = 'dead'")


class NewerStateTest(WorkerTest):
    """F16: only a newer state is applied, whatever the order of arrival."""

    def test_older_update_after_a_newer_one_changes_nothing(self) -> None:
        self.run_event(order(minutes=9, lines=("L1",), total=Decimal(9)))
        before = self.rows("select * from shop_order"), self.rows("select * from order_line")
        old = order(minutes=3, lines=("L2", "L3"), total=Decimal(3))
        self.assertEqual(self.run_event(old), ("done", "older"))
        self.assertEqual((self.rows("select * from shop_order"), self.rows("select * from order_line")), before)

    def test_older_product_and_level_change_nothing(self) -> None:
        self.run_event(product(minutes=9, variants=("V1",)), topic="product.updated", source_id="501")
        self.run_event(product(minutes=3, variants=("V2",)), topic="product.updated", source_id="501")
        self.assertEqual(self.rows("select source_id, gone_at from variant"), [("V1", None)])
        update = {"topic": "inventory_levels/update", "source_id": "701", "location": "A"}
        self.run_event(stock({"A": (9, 9)}), **update)
        self.assertEqual(self.run_event(stock({"A": (3, 3)}), **update), ("done", "older"))
        self.assertEqual(self.rows("select available from inventory_level"), [(Decimal(9),)])

    def test_same_source_time_the_later_read_wins(self) -> None:
        for order_of_arrival in ("early first", "late first"):
            with self.subTest(order_of_arrival):
                source_id = str(len(order_of_arrival))
                early = self.start_read(order(source_id, total=Decimal(1)), source_id=source_id)
                late = self.start_read(order(source_id, total=Decimal(2)), source_id=source_id)
                for read in (early, late) if order_of_arrival == "early first" else (late, early):
                    self.finish(read)
                self.assertEqual(self.rows("select total from shop_order where source_id = %s", source_id), [(2,)])

    def test_same_source_time_and_same_number_keeps_the_first(self) -> None:
        # Equal is not newer. Two reads cannot be told apart then, so nothing moves.
        first = self.start_read(order(total=Decimal(1)))
        self.finish(first)
        second, _ = self.start_read(None)
        self.rows("update shop_order set read_number = %s", second.read.read_number)
        self.assertEqual(self.finish((second, order(total=Decimal(2)))), ("done", "older"))
        self.assertEqual(self.rows("select total from shop_order"), [(1,)])

    def test_two_inserts_of_one_new_order_at_once(self) -> None:
        for newer_first in (True, False):
            with self.subTest(newer_first=newer_first):
                source_id = "2001" if newer_first else "2002"
                old = self.start_read(order(source_id, minutes=1, lines=("OLD",)), source_id=source_id)
                new = self.start_read(order(source_id, minutes=2, lines=("NEW",)), source_id=source_id)
                first, second = (new, old) if newer_first else (old, new)
                results = {}
                with self.held_before_commit() as (holder, written, go_on):
                    a = threading.Thread(target=lambda: results.update(first=holder.apply(*first)))
                    a.start()
                    self.assertTrue(written.wait(10))
                    b = threading.Thread(target=lambda: results.update(second=self.worker.apply(*second)))
                    b.start()
                    self.wait_until_blocked()
                    go_on.set()
                    a.join(10), b.join(10)
                self.assertEqual(results["first"].outcome, "applied")
                self.assertEqual(results["second"].outcome, "older" if newer_first else "applied")
                self.assertEqual(self.order_minutes(source_id), 2)
                self.assertEqual(
                    self.rows(
                        """
                        select l.source_id from order_line l join shop_order o on o.id = order_id
                        where o.source_id = %s
                        """,
                        source_id,
                    ),
                    [("NEW",)],
                )

    def test_two_reads_of_one_new_stock_item_at_once(self) -> None:
        update = {"topic": "inventory_levels/update", "source_id": "701", "location": "A"}
        old = self.start_read(stock({"A": (1, 1), "B": (1, 1)}), **update)
        new = self.start_read(stock({"A": (2, 2)}), **update)
        results = {}
        with self.held_before_commit() as (holder, written, go_on):
            a = threading.Thread(target=lambda: results.update(new=holder.apply(*new)))
            a.start()
            self.assertTrue(written.wait(10))
            b = threading.Thread(target=lambda: results.update(old=self.finish(old)))
            b.start()
            self.wait_until_blocked()
            go_on.set()
            a.join(10), b.join(10)
        # The older read lists a location that the newer one did not have. It must not come alive.
        self.assertEqual(results["old"], ("pending", None))
        self.assertEqual(self.event(old[0].event_id, "error_class"), ("overlapping_read",))
        self.assertEqual(self.rows("select source_location_id, available from inventory_level"), [("A", 2)])

    def test_clock_that_steps_back_changes_nothing(self) -> None:
        """The first read of each case happened while the clock was 2 s ahead."""

        def clock_was_ahead(table: str) -> None:
            self.rows(f"update {table} set fetched_at = fetched_at + interval '2 seconds'")

        with self.subTest("deleted order"):
            self.run_event(order(minutes=1))
            clock_was_ahead("shop_order")
            self.assertEqual(self.run_event(None, topic="order.deleted"), ("done", "gone"))
        with self.subTest("restored order"):
            clock_was_ahead("shop_order")
            self.assertEqual(self.run_event(order(minutes=1), topic="order.restored"), ("done", "applied"))
        with self.subTest("change without a new source time"):
            clock_was_ahead("shop_order")
            self.assertEqual(self.run_event(order(minutes=1, total=Decimal(7)))[1], "applied")
        with self.subTest("deleted product"):
            self.run_event(product(minutes=1), topic="product.updated", source_id="501")
            clock_was_ahead("product")
            clock_was_ahead("variant")
            self.assertEqual(self.run_event(None, topic="product.deleted", source_id="501")[1], "gone")
            self.assertEqual(self.rows("select 1 from variant where gone_at is null"), [])
        with self.subTest("removed and new location"):
            update = {"topic": "inventory_levels/update", "source_id": "701", "location": "A"}
            self.run_event(stock({"A": (1, 1), "B": (1, 1)}), **update)
            clock_was_ahead("inventory_level")
            self.assertEqual(self.run_event(stock({"A": (1, 1), "C": (1, 1)}), **update), ("done", "applied"))
            live = self.rows("select source_location_id from inventory_level where gone_at is null order by 1")
            self.assertEqual(live, [("A",), ("C",)])

    def test_any_order_of_arrival_gives_the_same_state(self) -> None:
        seed = random.randrange(10**6)
        print(f"\n  seed {seed}", file=sys.stderr)
        rng = random.Random(seed)
        for number in range(25):
            with self.subTest(seed=seed, number=number):
                self.check_random_history(rng, str(3000 + number))

    def check_random_history(self, rng: random.Random, source_id: str) -> None:
        resource = rng.choice((ORDER, PRODUCT, STOCK))
        topics = {
            ORDER: ("orders/updated", "orders/delete"),
            PRODUCT: ("products/update", "products/delete"),
            STOCK: ("inventory_levels/update", "inventory_levels/disconnect"),
        }[resource]
        deleted = rng.random() < 0.5
        minutes, reads = 0, []
        for step in range(count := rng.randint(3, 6)):
            minutes += rng.choice((0, 1))  # 0: a change that does not move the source time
            children = rng.sample(("A", "B", "C"), rng.randint(0, 3))
            if deleted and step == count - 1:
                state = stock({}, source_id) if resource is STOCK else None
            elif resource is ORDER:
                state = order(source_id, minutes, children, total=Decimal(step))
            elif resource is PRODUCT:
                state = product(source_id, minutes, [f"{source_id}-{child}" for child in children], title=f"T{step}")
            else:
                state = stock({child: (step, minutes) for child in children}, source_id)
            topic = topics[deleted and step == count - 1]
            claim, _ = self.start_read(
                None, topic=topic, source_id=source_id, location="A" if resource is STOCK else None
            )
            # The clock of the server may step back and forth. Only the order of the reads counts.
            wrong = claim.read.fetched_at + timedelta(seconds=rng.uniform(-2, 2))
            reads.append((replace(claim, read=replace(claim.read, fetched_at=wrong)), state))
        last = reads[-1][1]
        rng.shuffle(reads)
        for read in reads:
            self.finish(read)
        # A read that could not be put in order is retried, and now sees the last state.
        self.reader.set(resource, source_id, last)
        for _ in range(20):
            self.make_due()
            if not self.worker.step():
                break
        self.assertEqual(self.rows("select 1 from raw_event where status <> 'done'"), [])
        if resource is ORDER:
            live = self.rows("select id, total from shop_order where source_id = %s and gone_at is null", source_id)
            self.assertEqual([total for _, total in live], [] if deleted else [last.total])
            if live:
                lines = self.rows("select source_id from order_line where order_id = %s order by 1", live[0][0])
                self.assertEqual([name for (name,) in lines], sorted(line.source_id for line in last.lines))
        elif resource is PRODUCT:
            live = self.rows("select title from product where source_id = %s and gone_at is null", source_id)
            self.assertEqual(live, [] if deleted else [(last.title,)])
            query = "select source_id from variant where source_id like %s and gone_at is null"
            variants = self.rows(query, f"{source_id}-%")
            self.assertCountEqual(
                [name for (name,) in variants], [] if deleted else [variant.source_id for variant in last.variants]
            )
        else:
            live = self.rows(
                """
                select source_location_id, available from inventory_level
                where source_item_id = %s and gone_at is null
                """,
                source_id,
            )
            self.assertCountEqual(live, [(level.source_location_id, level.available) for level in last.levels])


class ChildrenTest(WorkerTest):
    """F39: children that are missing from a complete list do not stay live."""

    def variants(self) -> dict[str, bool]:
        return dict(self.rows("select source_id, gone_at is null from variant"))

    def levels(self) -> dict[str, bool]:
        return dict(self.rows("select source_location_id, gone_at is null from inventory_level"))

    def test_removed_order_line(self) -> None:
        self.run_event(order(minutes=1, lines=("L1", "L2")))
        self.assertEqual(self.run_event(order(minutes=2, lines=("L2", "L3"))), ("done", "applied"))
        self.assertEqual(self.lines(), ["L2", "L3"])
        self.run_event(order(minutes=3, lines=()))
        self.assertEqual(self.lines(), [])

    def test_incomplete_order_removes_no_line(self) -> None:
        self.run_event(order(minutes=1, lines=("L1", "L2")))
        self.assertEqual(self.run_event(order(minutes=2, lines=("L3",), complete=False)), ("done", "applied_partly"))
        self.assertEqual(self.lines(), ["L1", "L2", "L3"])

    def test_removed_variant_and_incomplete_product(self) -> None:
        event = {"topic": "product.updated", "source_id": "501"}
        self.run_event(product("502", variants=("OTHER",)), topic="product.updated", source_id="502")
        self.run_event(product(minutes=1, variants=("V1", "V2")), **event)
        self.assertEqual(self.run_event(product(minutes=2, variants=(), complete=False), **event)[1], "applied_partly")
        self.assertEqual(self.variants(), {"OTHER": True, "V1": True, "V2": True})
        self.run_event(product(minutes=3, variants=("V2",)), **event)
        self.assertEqual(self.variants(), {"OTHER": True, "V1": False, "V2": True})
        self.run_event(product(minutes=4, variants=("V1",)), **event)
        self.assertEqual(self.variants(), {"OTHER": True, "V1": True, "V2": False})

    def move_event(self, product_id: str) -> dict:
        return {"topic": "product.updated", "source_id": product_id}

    def holder_of(self, variant: str) -> tuple[str, bool]:
        return self.rows(
            """
            select p.source_id, v.gone_at is null from variant v join product p on p.id = v.product_id
            where v.source_id = %s
            """,
            variant,
        )[0]

    def test_slow_older_read_does_not_take_a_moved_variant_back(self) -> None:
        self.run_event(product("A", variants=("V9",)), **self.move_event("A"))
        # The slow read of A is an edit with a newer time, so A itself wins. Its variant V9 does not.
        slow = self.start_read(product("A", minutes=5, variants=("V8", "V9")), **self.move_event("A"))
        self.finish(self.start_read(product("B", minutes=2, variants=("V9",)), **self.move_event("B")))
        self.assertEqual(self.finish(slow), ("done", "applied"))
        self.assertEqual((self.holder_of("V9"), self.holder_of("V8")), (("B", True), ("A", True)))
        self.assertEqual(self.rows("select source_updated_at from variant where source_id = 'V9'"), [(at(2),)])
        self.finish(self.start_read(product("A", minutes=6, variants=("V8",)), **self.move_event("A")))
        self.assertEqual(self.holder_of("V9"), ("B", True))

    def test_variants_follow_their_product_when_its_source_time_wins(self) -> None:
        early = self.start_read(product("A", minutes=5, variants=("V9",)), **self.move_event("A"))
        late_but_stale = self.start_read(product("A", minutes=1, variants=("V9",)), **self.move_event("A"))
        self.finish(late_but_stale)
        self.assertEqual(self.finish(early), ("done", "applied"))
        self.assertEqual(self.rows("select source_updated_at from variant"), [(at(5),)])

    def test_moved_variant_goes_to_the_later_read(self) -> None:
        self.run_event(product("A", minutes=9, variants=("V9",)), **self.move_event("A"))
        self.assertEqual(self.run_event(product("B", minutes=1, variants=("V9",)), **self.move_event("B"))[0], "done")
        self.assertEqual(self.holder_of("V9"), ("B", True))

    def test_variant_that_another_product_found_gone_is_read_again(self) -> None:
        for name, now_listed in (("it moved to us", True), ("it was removed", False)):
            with self.subTest(name):
                self.run_event(product("A", variants=("V9",)), **self.move_event("A"))
                slow = self.start_read(product("B", minutes=1, variants=("V9",)), **self.move_event("B"))
                self.run_event(product("A", variants=()), **self.move_event("A"))
                self.assertEqual(self.finish(slow), ("pending", None))
                self.assertEqual(self.event(slow[0].event_id, "error_class"), ("overlapping_read",))
                self.assertEqual(self.holder_of("V9"), ("A", False))
                self.reader.set(PRODUCT, "B", product("B", minutes=1, variants=("V9",) if now_listed else ()))
                self.make_due()
                self.worker.step()
                self.assertEqual(self.event(slow[0].event_id), ("done", "applied"))
                self.assertEqual(self.holder_of("V9"), ("B", True) if now_listed else ("A", False))

    def test_partial_stock_without_the_location_of_the_event_is_retried(self) -> None:
        self.run_event(stock({"A": (1, 1)}), topic="inventory_levels/update", source_id="701", location="A")
        partial = stock({"B": (2, 2)}, complete=False)
        for action in ("update", "disconnect"):
            with self.subTest(action):
                event = {"topic": f"inventory_levels/{action}", "source_id": "701", "location": "A"}
                self.assertEqual(self.run_event(partial, **event), ("pending", None))
                waiting = self.rows("select error_class from raw_event where status = 'pending'")
                self.assertEqual(waiting, [("partial_read",)])
                self.assertEqual(self.levels(), {"A": True, "B": True}, "what it lists is stored")
                self.assertEqual(self.reader.requests[-1].source_location_id, "A")
                self.reader.set(STOCK, "701", stock({"B": (2, 2)}))
                self.make_due()
                self.worker.step()
                self.assertEqual(self.levels(), {"A": False, "B": True})
                self.run_event(stock({"A": (1, 1)}), **event | {"topic": "inventory_levels/connect"})

    def test_removed_stock_location_and_incomplete_list(self) -> None:
        event = {"topic": "inventory_levels/update", "source_id": "701", "location": "A"}
        self.run_event(stock({"A": (1, 1)}, "702"), **event | {"source_id": "702"})
        self.rows("update inventory_level set source_location_id = 'OTHER'")
        self.run_event(stock({"A": (1, 1), "B": (1, 1)}), **event)
        self.assertEqual(self.run_event(stock({"A": (2, 2)}, complete=False), **event), ("done", "applied_partly"))
        self.assertEqual(self.levels(), {"OTHER": True, "A": True, "B": True})
        self.run_event(stock({"A": (3, 3)}), **event)
        self.assertEqual(self.levels(), {"OTHER": True, "A": True, "B": False})
        self.run_event(stock({"A": (3, 3), "B": (3, 3)}), **event)
        self.assertEqual(self.levels(), {"OTHER": True, "A": True, "B": True})

    def test_older_read_does_not_bring_a_removed_location_back(self) -> None:
        event = {"topic": "inventory_levels/update", "source_id": "701", "location": "A"}
        self.run_event(stock({"A": (1, 1), "B": (1, 1)}), **event)
        # Its source time is newer than the stored one, but the read started before B was found missing.
        slow = self.start_read(stock({"A": (1, 1), "B": (5, 5)}), **event)
        removed = self.start_read(stock({"A": (1, 1)}), **event)
        still_removed = self.start_read(stock({"A": (1, 1)}), **event)
        self.finish(removed)
        self.finish(still_removed)
        self.assertEqual(self.finish(slow), ("done", "older"))
        self.assertEqual(self.levels(), {"A": True, "B": False})

    def test_older_read_does_not_remove_a_newer_location(self) -> None:
        event = {"topic": "inventory_levels/update", "source_id": "701", "location": "A"}
        slow = self.start_read(stock({"A": (1, 1)}), **event)
        self.finish(self.start_read(stock({"A": (1, 1), "B": (1, 1)}), **event))
        self.assertEqual(self.finish(slow), ("done", "older"))
        self.assertEqual(self.levels(), {"A": True, "B": True})

    def test_failure_in_a_child_leaves_the_parent_unchanged(self) -> None:
        self.run_event(order(minutes=1))
        bad = order(minutes=2)
        object.__setattr__(bad.lines[1], "currency", "not a currency")
        self.assertEqual(self.run_event(bad), ("pending", None))
        self.assertEqual(self.order_minutes(), 1)
        self.assertEqual(
            self.rows("select error_class from raw_event where status = 'pending'"), [("unexpected:CheckViolation",)]
        )


class GoneTest(WorkerTest):
    """F11 and F40: what marks a row as gone, and what brings it back."""

    def test_trashed_order_is_gone_and_a_restored_one_is_live(self) -> None:
        self.run_event(order(minutes=1))
        trashed = self.run_event(order(minutes=2, source_status="trash"), topic="order.deleted")
        self.assertEqual((trashed, self.live()), (("done", "gone"), False))
        restored = self.run_event(order(minutes=3), topic="order.restored")
        self.assertEqual((restored, self.live()), (("done", "applied"), True))

    def test_restore_that_does_not_move_the_source_time(self) -> None:
        self.run_event(order(minutes=2, source_status="trash"), topic="order.deleted")
        self.assertIs(self.live(), False)
        self.run_event(order(minutes=2), topic="order.restored")
        self.assertIs(self.live(), True)

    def test_trash_is_a_status_of_woocommerce_only(self) -> None:
        shopify = self.add_shop(self.acme, "acme-shopify", platform="shopify")
        self.assertEqual(
            self.run_event(order(source_status="trash"), topic="orders/updated", shop=shopify)[1], "applied"
        )
        self.assertIs(self.live(), True)

    def test_delete_event_and_an_empty_read(self) -> None:
        self.run_event(order(minutes=1))
        self.assertEqual(self.run_event(None, topic="order.deleted"), ("done", "gone"))
        self.assertIs(self.live(), False)
        # Then a restore.
        self.run_event(order(minutes=1), topic="order.restored")
        self.assertIs(self.live(), True)

    def test_product_and_its_variants_go_and_come_back(self) -> None:
        trash = product(minutes=1, source_status="trash")
        # Even if the read of a trashed product does not list all variants.
        unlisted = product(minutes=1, source_status="trash", variants=("V1",), complete=False)
        for name, gone in (("empty", None), ("trash", trash), ("trash, one listed", unlisted)):
            with self.subTest(name):
                self.run_event(product(minutes=1), topic="product.updated", source_id="501")
                self.assertEqual(self.rows("select count(*) from variant where gone_at is null"), [(2,)])
                self.assertEqual(self.run_event(gone, topic="product.deleted", source_id="501"), ("done", "gone"))
                self.assertIs(self.live("product", "501"), False)
                self.assertEqual(self.rows("select count(*) from variant where gone_at is null"), [(0,)])

    def test_disconnect_with_an_unknown_item_marks_one_level_only(self) -> None:
        self.run_event(
            stock({"A": (1, 1), "B": (1, 1)}), topic="inventory_levels/update", source_id="701", location="A"
        )
        event = {"topic": "inventory_levels/disconnect", "source_id": "701", "location": "A"}
        self.assertEqual(self.run_event(None, **event), ("done", "gone"))
        self.assertEqual(self.rows("select source_location_id from inventory_level where gone_at is null"), [("B",)])

    def test_forged_delete_of_an_existing_order(self) -> None:
        self.run_event(order(minutes=1))
        self.assertEqual(self.run_event(order(minutes=1), topic="order.deleted"), ("done", "applied"))
        self.assertIs(self.live(), True)

    def test_forged_delete_outside_the_visible_window(self) -> None:
        shopify = self.add_shop(self.acme, "acme-shopify", platform="shopify")
        self.rows("update shop set order_window_days = 60 where id = %s", shopify)
        now = self.app.execute("select now()").fetchone()[0]
        # The last day of the window counts as outside, because an order can leave during the read.
        for source_id, days, expected in (("1", 90, "not_visible"), ("2", 59.5, "not_visible"), ("3", 58, "gone")):
            with self.subTest(days=days):
                old = order(source_id, source_created_at=now - timedelta(days=days))
                self.run_event(old, topic="orders/updated", source_id=source_id, shop=shopify)
                result = self.run_event(None, topic="orders/delete", source_id=source_id, shop=shopify)
                self.assertEqual(result, ("done", expected))
                self.assertIs(self.live(source_id=source_id), expected != "gone")

    def test_old_order_of_a_shop_without_a_window_is_gone(self) -> None:
        self.run_event(order(source_created_at=TEN - timedelta(days=900)))
        self.assertEqual(self.run_event(None, topic="order.deleted"), ("done", "gone"))

    def test_empty_read_without_a_delete_event_is_not_visible(self) -> None:
        self.run_event(order(minutes=1))
        self.assertEqual(self.run_event(None, topic="order.updated", minutes=2), ("done", "not_visible"))
        self.assertIs(self.live(), True)

    def test_delete_of_an_order_that_is_not_stored(self) -> None:
        self.assertEqual(self.run_event(None, topic="order.deleted"), ("done", "not_visible"))
        self.assertIsNone(self.live())

    def test_slow_older_read_does_not_bring_a_deleted_order_back(self) -> None:
        self.run_event(order(minutes=1))
        slow = self.start_read(order(minutes=5))  # an edit that the copy has not seen
        deleted = self.start_read(None, topic="order.deleted")
        self.assertEqual(self.finish(deleted), ("done", "gone"))
        self.assertEqual(self.finish(slow), ("done", "older"))
        self.assertIs(self.live(), False)

    def test_slow_empty_read_does_not_remove_a_newer_row(self) -> None:
        self.run_event(order(minutes=1))
        empty = self.start_read(None, topic="order.deleted")
        self.finish(self.start_read(order(minutes=1), topic="order.restored"))
        self.assertEqual(self.finish(empty), ("done", "older"))
        self.assertIs(self.live(), True)

    def test_delete_of_a_new_order_waits_for_a_read_that_started_before(self) -> None:
        slow = self.start_read(order(minutes=1), topic="order.created")
        deleted = self.start_read(None, topic="order.deleted")
        # No row can remember this empty read, so closing the event now would let the slow read win.
        self.assertEqual(self.finish(deleted), ("pending", None))
        self.assertEqual(self.finish(slow), ("done", "applied"))
        self.make_due()
        self.worker.step()
        self.assertEqual(self.event(deleted[0].event_id), ("done", "gone"))
        self.assertIs(self.live(), False)

    def test_read_that_started_later_is_no_overlap(self) -> None:
        deleted = self.start_read(None, topic="order.deleted")
        self.start_read(None, topic="order.updated")
        self.assertEqual(self.finish(deleted), ("done", "not_visible"))

    def test_claim_without_a_visible_number_counts_as_overlap(self) -> None:
        # Its number may be lower than ours and not committed yet.
        deleted = self.start_read(None, topic="order.deleted")
        other = self.start_read(None, topic="order.updated")
        self.rows("update raw_event set read_number = null where id = %s", other[0].event_id)
        self.assertEqual(self.finish(deleted), ("pending", None))

    def test_disconnect_waits_for_the_writer_of_the_item(self) -> None:
        event = {"source_id": "701", "location": "A"}
        slow = self.start_read(stock({"A": (1, 1)}), topic="inventory_levels/update", **event)
        gone = self.start_read(None, topic="inventory_levels/disconnect", **event)
        results = {}
        with self.held_before_commit() as (holder, written, go_on):
            a = threading.Thread(target=lambda: holder.apply(*slow))
            a.start()
            self.assertTrue(written.wait(10))
            b = threading.Thread(target=lambda: results.update(gone=self.finish(gone)))
            b.start()
            self.wait_until_blocked()
            go_on.set()
            a.join(10), b.join(10)
        # With the lock it sees the new row at once and needs no second read.
        self.assertEqual(results["gone"], ("done", "gone"))
        self.assertEqual(self.rows("select gone_at is null from inventory_level"), [(False,)])

    def test_empty_stock_waits_for_a_read_that_started_before(self) -> None:
        event = {"source_id": "701", "location": "A"}
        slow = self.start_read(stock({"A": (1, 1)}), topic="inventory_levels/update", **event)
        empty = self.start_read(stock({}), topic="inventory_levels/disconnect", **event)
        self.assertEqual(self.finish(empty), ("pending", None))
        self.finish(slow)
        self.reader.set(STOCK, "701", stock({}))
        self.make_due()
        self.worker.step()
        self.assertEqual(self.rows("select gone_at is null from inventory_level"), [(False,)])

    def test_read_of_another_resource_with_the_same_id_is_no_overlap(self) -> None:
        self.start_read(None, topic="product.updated")
        self.assertEqual(self.run_event(None, topic="order.deleted"), ("done", "not_visible"))

    def test_error_is_never_an_empty_read(self) -> None:
        self.run_event(order(minutes=1))
        for error in (AccessError(), TemporaryError(), PermanentError(), ThrottledError(0), KeyError()):
            with self.subTest(type(error).__name__):
                self.run_event(error, topic="order.deleted")
                self.assertIs(self.live(), True)
                self.rows("update raw_event set status = 'dead', outcome = null")
                self.rows("update shop set status = 'active'")


class StaleReadTest(WorkerTest):
    """F41: the platform answers with an older state than the event had."""

    def test_stale_read_is_retried(self) -> None:
        self.run_event(order(minutes=1))
        event = self.add(minutes=5)
        self.reader.set(ORDER, "1001", order(minutes=4), order(minutes=5))
        self.worker.step()
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("pending", 1, "stale_read"))
        self.make_due()
        self.worker.step()
        self.assertEqual(self.event(event, "status, outcome, error_class"), ("done", "applied", None))
        self.assertEqual(self.order_minutes(), 5)

    def test_always_stale_ends_dead_with_the_best_known_state(self) -> None:
        self.worker = self.new_worker(max_attempts=2)
        event = self.add(minutes=5)
        self.reader.set(ORDER, "1001", order(minutes=4))
        for _ in range(2):
            self.make_due()
            self.worker.step()
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("dead", 2, "stale_read"))
        self.assertEqual(self.order_minutes(), 4)

    def test_old_answer_for_a_change_that_is_stored_is_older(self) -> None:
        self.run_event(order(minutes=5))
        self.assertEqual(self.run_event(order(minutes=4), minutes=5 + 0.5 / 60), ("done", "older"))
        self.assertEqual(self.run_event(order(minutes=4), minutes=6), ("pending", None))
        event = {"topic": "inventory_levels/update", "source_id": "701", "location": "B"}
        self.run_event(stock({"A": (1, 1), "B": (1, 5)}), **event)
        self.assertEqual(self.run_event(stock({"A": (1, 1), "B": (1, 4)}), minutes=5, **event)[0], "done")
        # The new time of another location says nothing about this one.
        self.run_event(stock({"A": (1, 9), "B": (1, 5)}), **event)
        self.assertEqual(self.run_event(stock({"A": (1, 9), "B": (1, 4)}), minutes=6, **event), ("pending", None))

    def test_old_answer_is_retried_if_the_stored_row_does_not_know_the_change(self) -> None:
        # Restored without a new source time: the copy has the time of the event, but the row is gone.
        self.run_event(order(minutes=5, source_status="trash"), topic="order.deleted")
        self.assertEqual(self.run_event(order(minutes=4), topic="order.restored", minutes=5), ("pending", None))
        # Deleted: the copy has the time of the event, but the row is live.
        event = {"source_id": "701", "location": "A"}
        self.run_event(stock({"A": (1, 5)}), topic="inventory_levels/update", **event)
        result = self.run_event(stock({"A": (1, 4)}), topic="inventory_levels/disconnect", minutes=5, **event)
        self.assertEqual(result, ("pending", None))

    def test_stock_compares_the_location_of_the_event(self) -> None:
        event = {"topic": "inventory_levels/update", "source_id": "701", "location": "B"}
        self.assertEqual(self.run_event(stock({"A": (1, 9), "B": (1, 1)}), minutes=5, **event), ("pending", None))
        self.assertEqual(self.run_event(stock({"A": (1, 1), "B": (1, 6)}), minutes=5, **event)[0], "done")
        self.assertEqual(self.run_event(stock({"A": (1, 1)}), minutes=5, **event)[0], "done")

    def test_fraction_of_a_second_is_not_stale(self) -> None:
        self.assertEqual(self.run_event(order(minutes=5), minutes=5 + 0.5 / 60), ("done", "applied"))
        self.assertEqual(self.run_event(order(minutes=5), minutes=5 + 1 / 60), ("pending", None))


class LeaseTest(WorkerTest):
    """F17 and F18: a lost lease and a stopped process."""

    def lose(self, claim: Claim) -> Worker:
        """Another worker takes the event over and holds it."""
        self.end_lease(claim.event_id)
        other = self.new_worker()
        self.other_claim = other.claim()
        self.assertEqual(self.other_claim.event_id, claim.event_id)
        return other

    def test_lease_lost_during_a_slow_read_keeps_the_result_of_the_other_worker(self) -> None:
        event = self.add()

        def slow():
            self.end_lease(event)
            self.assertTrue(self.new_worker(fast).step())
            return order(minutes=9, lines=("SLOW",))

        fast = FakeReader()
        fast.set(ORDER, "1001", order(minutes=2, lines=("FAST",)))
        self.reader.set(ORDER, "1001", slow)
        with self.assertLogs("commerce_connector.worker", "WARNING") as log:
            self.assertTrue(self.worker.step())
        self.assertIn("no longer valid", log.output[-1])
        # The slow state is newer by its source time, so only the token keeps it out.
        self.assertEqual((self.order_minutes(), self.lines()), (2, ["FAST"]))
        self.assertEqual(self.event(event, "status, outcome, attempts"), ("done", "applied", 2))

    def test_no_way_to_let_go_works_without_the_token(self) -> None:
        for step in (order(), None, TemporaryError(), ThrottledError(1), AccessError(), PermanentError(), KeyError()):
            with self.subTest(type(step).__name__):
                self.add()
                claim = self.worker.claim()
                self.lose(claim)
                before = self.rows("select * from raw_event"), self.rows("select status from shop")
                with self.assertRaises(LeaseLost):
                    if not isinstance(step, Exception):
                        self.worker.apply(claim, step)
                    try:
                        raise step
                    except type(step) as error:
                        self.worker.fail(claim, error)
                self.assertEqual((self.rows("select * from raw_event"), self.rows("select status from shop")), before)
                self.assertIsNone(self.live())
                self.new_worker().fail(self.other_claim, PermanentError())

    def test_right_token_with_a_closed_event_changes_nothing(self) -> None:
        self.add()
        claim = self.worker.claim()
        self.worker.apply(claim, order(minutes=1))
        with self.assertRaises(LeaseLost):
            self.worker.apply(claim, order(minutes=2))
        self.assertEqual(self.order_minutes(), 1)

    def test_step_of_one_tenant_cannot_touch_another(self) -> None:
        example = self.add_tenant("example-co")
        example_shop = self.add_shop(example, "example-co")
        event = self.add(shop=example_shop, tenant=example)
        real = self.worker.claim()
        # A fault in the worker: the right event and token, but the wrong tenant.
        for changes in ({"tenant_id": self.acme, "shop_id": self.shop}, {"tenant_id": self.acme}):
            wrong = Claim(**vars(real) | {"read": type(real.read)(**vars(real.read) | changes)})
            for act in (lambda: self.worker.apply(wrong, order()), lambda: self.worker.fail(wrong, AccessError())):
                with self.assertRaises((LeaseLost, TypeError)):
                    act()
        self.assertEqual(self.event(event, "status, claim_token", example), ("claimed", real.token))
        self.assertEqual(self.rows("select 1 from shop_order"), [])
        self.assertEqual(self.as_tenant(example, "select status from shop"), [("active",)])

    def test_same_order_id_in_two_tenants(self) -> None:
        example = self.add_tenant("example-co")
        example_shop = self.add_shop(example, "example-co")
        self.add(), self.add(shop=example_shop, tenant=example)
        self.reader.set(ORDER, "1001", order())
        self.assertTrue(self.worker.step() and self.worker.step())
        for tenant, shop in ((self.acme, self.shop), (example, example_shop)):
            self.assertEqual(self.as_tenant(tenant, "select tenant_id, shop_id from shop_order"), [(tenant, shop)])

    def test_parallel_workers_apply_every_event_once(self) -> None:
        events = [self.add(source_id=str(number)) for number in range(60)]
        for number in range(60):
            self.reader.set(ORDER, str(number), order(str(number)))
        applied, lock, errors = [], threading.Lock(), []
        deadline = time.monotonic() + 45

        def work() -> None:
            worker = self.new_worker()
            original = worker._let_go

            def let_go(conn, claim, ending) -> None:
                original(conn, claim, ending)
                with lock:
                    applied.append(claim.event_id)

            worker._let_go = let_go
            try:
                # The limit ends the threads if a fault keeps the events open.
                while self.rows_left() and time.monotonic() < deadline:
                    worker.step()
            except Exception as error:  # a thread would swallow it
                errors.append(error)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(errors, [])
        self.assertCountEqual(applied, events)
        self.assertCountEqual([request.source_id for request in self.reader.requests], map(str, range(60)))
        self.assertEqual(
            self.rows("select count(*), min(attempts), max(attempts) from raw_event where status = 'done'"),
            [(60, 1, 1)],
        )

    def rows_left(self) -> bool:
        with db.connect(dbname=self.dbname) as conn, db.tenant_transaction(conn, self.acme):
            return conn.execute("select exists (select from raw_event where status <> 'done')").fetchone()[0]


class FailureTest(WorkerTest):
    """F19: tries, waits and the dead-letter list."""

    def test_temporary_error_waits_longer_each_time(self) -> None:
        settings = {"backoff_base": 10, "backoff_cap": 60, "max_attempts": 6}
        self.worker = self.new_worker(**settings)
        event = self.add()
        self.reader.set(ORDER, "1001", TemporaryError())
        with mock.patch.object(worker_module.random, "uniform", side_effect=lambda low, high: high) as uniform:
            waits = []
            for _ in range(5):
                self.make_due()
                self.worker.step()
                waits.append(self.event(event, "extract(epoch from next_attempt_at - clock_timestamp())")[0])
        for wait, expected in zip(waits, (10, 20, 40, 60, 60), strict=True):
            self.assertTrue(expected - 5 < wait <= expected + 5, waits)
        # Full jitter: from zero.
        self.assertEqual({call.args[0] for call in uniform.call_args_list}, {0})
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("pending", 5, "temporary"))
        self.make_due()
        self.worker.step()
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("dead", 6, "temporary"))

    def test_outage_of_a_few_hours_is_survived(self) -> None:
        worker, rng = Worker(self.reader), random.Random(1)  # the real settings

        def hours_until_dead() -> float:
            seconds, attempts = 0.0, 1
            with mock.patch.object(worker_module.random, "uniform", rng.uniform):
                while (ending := worker._retry(mock.Mock(attempts=attempts), "temporary")).status == "pending":
                    seconds, attempts = seconds + ending.delay, attempts + 1
            return seconds / 3600

        hours = sorted(hours_until_dead() for _ in range(2000))
        shortest, median = hours[20], hours[1000]
        with mock.patch.object(worker_module.random, "uniform", lambda low, high: high):
            longest = sum(worker._retry(mock.Mock(attempts=n), "temporary").delay for n in range(1, 20)) / 3600
        print(f"\n  dead after {shortest:.1f} h (1 of 100), {median:.1f} h (median), {longest:.1f} h", file=sys.stderr)
        # The numbers of ADR 0002, section 3.
        self.assertGreater(shortest, 3.4)
        self.assertAlmostEqual(median, 5.7, delta=0.1)
        self.assertAlmostEqual(longest, 11.4, delta=0.05)

    def test_dead_event_is_logged_once(self) -> None:
        # The worker that gives up writes the line itself. After a replay the event counts again.
        with self.assertLogs("commerce_connector.worker", "ERROR") as log:
            self.run_event(PermanentError())
            self.worker.step()
        self.assertEqual(len(log.output), 1)
        dead_events.replay(self.app, self.acme)
        self.assertEqual(self.rows("select dead_logged from raw_event"), [(False,)])

    def test_permanent_error_is_dead_at_once(self) -> None:
        self.run_event(PermanentError())
        self.assertEqual(self.rows("select status, attempts, error_class from raw_event"), [("dead", 1, "permanent")])

    def test_unknown_topic_does_not_stop_the_worker(self) -> None:
        event = self.add("refund.created")
        self.assertTrue(self.worker.step())
        self.assertEqual(self.event(event, "status, error_class"), ("dead", "permanent"))
        self.assertEqual(self.reader.requests, [])

    def test_unexpected_error_ends_dead_without_its_text(self) -> None:
        self.worker = self.new_worker(max_attempts=2)
        # A class name can be made at runtime, so its form is checked too.
        strange = type("Bad name: Example Buyer", (Exception,), {})
        for error, name in ((KeyError(TITLE), "KeyError"), (strange(TITLE), "Exception")):
            with self.subTest(name), self.assertLogs(level="DEBUG") as log:
                event = self.add()
                self.reader.set(ORDER, "1001", error)
                for expected in ("pending", "dead"):
                    self.make_due()
                    self.worker.step()
                    self.assertEqual(self.event(event, "status, error_class"), (expected, f"unexpected:{name}"))
                self.assertNotIn(TITLE, "\n".join(log.output))
                self.assertNotIn("Example Buyer", "\n".join(log.output))

    def test_logs_hold_no_data_of_the_shop(self) -> None:
        bad = order()
        object.__setattr__(bad.lines[0], "title", TITLE + "\0")
        with self.assertLogs(level="DEBUG") as log:
            self.run_event(order())
            self.run_event(product(), topic="product.updated", source_id="501")
            self.run_event(bad)
            self.run_event(TemporaryError(TITLE))
        self.assertGreaterEqual(len(log.output), 4)
        for value in (TITLE, SKU, str(PRICE), "24.68"):
            self.assertNotIn(value, "\n".join(log.output))
            self.assertNotIn(value, repr((order(), order().lines, product(), product().variants)))

    def test_throttled_event_gets_its_try_back_but_not_for_ever(self) -> None:
        self.worker = self.new_worker(max_attempts=2, free_waits=3)
        event = self.add()
        self.reader.set(ORDER, "1001", ThrottledError(20))
        for number in range(1, 4):
            self.make_due()
            self.worker.step()
            self.assertEqual(
                self.event(event, "status, attempts, waits, error_class"), ("pending", 0, number, "throttled")
            )
            wait = self.event(event, "extract(epoch from next_attempt_at - clock_timestamp())")[0]
            self.assertTrue(15 < wait <= 30, wait)
        self.make_due()
        self.worker.step()
        self.assertEqual(self.event(event, "status, attempts, waits"), ("pending", 1, 3))
        self.assertGreater(self.event(event, "extract(epoch from next_attempt_at - clock_timestamp())")[0], 15)
        self.make_due()
        self.worker.step()
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("dead", 2, "throttled"))

    def test_very_long_throttle_is_capped(self) -> None:
        self.worker = self.new_worker(throttle_cap=100)
        self.run_event(ThrottledError(10**9))
        wait = self.rows("select extract(epoch from next_attempt_at - clock_timestamp()) from raw_event")[0][0]
        self.assertTrue(90 < wait <= 130, wait)

    def test_access_error_stops_the_shop_and_costs_no_try(self) -> None:
        healthy = self.add_shop(self.acme, "acme-two")
        self.run_event(AccessError())
        waiting = self.add()
        self.assertEqual(self.rows("select status, attempts from raw_event order by id"), [("pending", 0)] * 2)
        self.assertEqual(
            self.rows("select status from shop order by id"), [("authorize_again",), ("active",)], "one shop only"
        )
        self.assertFalse(self.worker.step())
        self.assertEqual(self.run_event(order("7"), source_id="7", shop=healthy), ("done", "applied"))
        self.rows("update shop set status = 'active'")
        self.reader.set(ORDER, "1001", order())
        self.make_due()
        self.assertTrue(self.worker.step() and self.worker.step())
        self.assertEqual(self.event(waiting), ("done", "applied"))

    def authorise_again(self, status: str = "active") -> None:
        """What a new authorisation does to the shop (tokens._activate)."""
        self.rows(
            "update shop set status = %s, authorization_number = authorization_number + 1 where id = %s",
            status,
            self.shop,
        )

    def test_slow_refusal_of_the_old_token_after_a_new_authorization(self) -> None:
        def refused_late():
            self.authorise_again()
            raise AccessError

        event = self.add()
        self.reader.set(ORDER, "1001", refused_late, order())
        self.worker.step()
        self.assertEqual(self.rows("select status from shop where id = %s", self.shop), [("active",)])
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("pending", 0, "access"))
        self.make_due()
        self.worker.step()
        self.assertEqual(self.event(event), ("done", "applied"))

    def test_refusal_of_the_new_token_stops_the_shop(self) -> None:
        """The other side of the rule: a claim that already knows the new authorisation counts."""
        self.authorise_again()
        self.run_event(AccessError())
        self.assertEqual(self.rows("select status from shop where id = %s", self.shop), [("authorize_again",)])

    def test_refusal_and_new_authorization_at_the_same_moment(self) -> None:
        """The worker waits for the row of the shop and must then see the new number."""
        self.add()
        claim = self.worker.claim()
        with self.connect() as other, ThreadPoolExecutor(1) as pool:
            with db.tenant_transaction(other, self.acme):
                other.execute("update shop set authorization_number = authorization_number + 1")
                failing = pool.submit(self.worker.fail, claim, AccessError())
                deadline = time.monotonic() + 10
                while not self.waiting() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(self.waiting(), 1)
            failing.result(10)
        self.assertEqual(self.rows("select status from shop where id = %s", self.shop), [("active",)])

    def waiting(self) -> int:
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            return admin.execute(
                "select count(*) from pg_stat_activity where datname = %s and wait_event_type = 'Lock'", (self.dbname,)
            ).fetchone()[0]

    def test_fault_of_our_own_setup_does_not_stop_the_shop(self) -> None:
        event = self.add()
        self.reader.set(ORDER, "1001", SetupError("text"))
        self.worker.step()
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("pending", 1, "setup"))
        self.assertEqual(self.rows("select status from shop where id = %s", self.shop), [("active",)])

    def test_pause_during_a_read(self) -> None:
        # F38: whatever the read brings, the event waits, loses no try, and nothing is written.
        def paused(then):
            def step():
                self.rows("update shop set status = 'paused'")
                if isinstance(then, Exception):
                    raise then
                return then

            return step

        for then in (order(), TemporaryError(), PermanentError(), AccessError(), ThrottledError(1), KeyError()):
            with self.subTest(type(then).__name__):
                event = self.add()
                self.reader.set(ORDER, "1001", paused(then))
                self.worker.step()
                self.assertEqual(self.event(event, "status, attempts, waits"), ("pending", 0, 0))
                self.assertEqual(self.rows("select status from shop"), [("paused",)])
                self.assertIsNone(self.live())
                self.assertFalse(self.worker.step())
                self.rows("update shop set status = 'active'")
                self.rows("update raw_event set status = 'dead'")

    def test_paused_shop_waits_and_goes_on(self) -> None:
        self.rows("update shop set status = 'paused'")
        event = self.add()
        self.reader.set(ORDER, "1001", order())
        self.assertFalse(self.worker.step())
        self.assertEqual(self.event(event, "status, attempts"), ("pending", 0))
        self.rows("update shop set status = 'active'")
        self.assertTrue(self.worker.step())
        self.assertEqual(self.event(event), ("done", "applied"))


class ReplayTest(WorkerTest):
    def setUp(self) -> None:
        super().setUp()
        self.second_shop = self.add_shop(self.acme, "acme-two")
        self.example = self.add_tenant("example-co")
        self.example_shop = self.add_shop(self.example, "example-co")
        self.dead = self.add()
        self.dead_second = self.add(shop=self.second_shop)
        self.dead_example = self.add(shop=self.example_shop, tenant=self.example)
        for tenant in (self.acme, self.example):
            self.as_tenant(
                tenant, "update raw_event set status = 'dead', attempts = 8, waits = 50, error_class = 'temporary'"
            )

    def command(self, *arguments: object) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "commerce_connector.dead_events", *map(str, arguments)],
            env=os.environ | {"CONNECTOR_DB_NAME": self.dbname},
            capture_output=True,
            text=True,
            timeout=30,
        )

    def statuses(self) -> tuple:
        return (
            self.event(self.dead, "status")[0],
            self.event(self.dead_second, "status")[0],
            self.event(self.dead_example, "status", self.example)[0],
        )

    def test_failing_event_ends_dead_and_can_be_replayed(self) -> None:
        self.worker = self.new_worker(max_attempts=2)
        event = self.add()
        self.reader.set(ORDER, "1001", TemporaryError())
        for _ in range(2):
            self.make_due()
            self.worker.step()
        self.assertEqual(self.event(event, "status, attempts"), ("dead", 2))
        self.assertFalse(self.worker.step())
        self.assertEqual(dead_events.replay(self.app, self.acme, self.shop), 2)
        self.assertEqual(self.event(event, "status, attempts, waits, error_class"), ("pending", 0, 0, None))
        self.make_due()
        self.reader.set(ORDER, "1001", order())
        self.assertTrue(self.worker.step() and self.worker.step())
        self.assertEqual(self.event(event)[0], "done")
        self.assertIs(self.live(), True)

    def test_replay_of_one_shop(self) -> None:
        result = self.command("replay", "--shop", self.shop)
        self.assertEqual((result.returncode, result.stdout), (0, "1 events will be tried again\n"))
        self.assertEqual(self.statuses(), ("pending", "dead", "dead"))

    def test_replay_of_one_tenant(self) -> None:
        self.assertEqual(self.command("replay", "--tenant", self.acme).returncode, 0)
        self.assertEqual(self.statuses(), ("pending", "pending", "dead"))

    def test_replay_touches_dead_events_only(self) -> None:
        done, claimed = self.add(), self.add()
        self.rows("update raw_event set status = 'done', attempts = 3 where id = %s", done)
        self.rows(
            """
            update raw_event set status = 'claimed', attempts = 3, claim_token = gen_random_uuid(), lease_until = now()
            where id = %s
            """,
            claimed,
        )
        dead_events.replay(self.app, self.acme)
        self.assertEqual(self.event(done, "status, attempts"), ("done", 3))
        self.assertEqual(self.event(claimed, "status, attempts"), ("claimed", 3))

    def test_error_class_selects(self) -> None:
        self.assertEqual(dead_events.replay(self.app, self.acme, None, "permanent"), 0)
        self.assertEqual(dead_events.replay(self.app, self.acme, None, "temporary"), 2)

    def test_list(self) -> None:
        result = self.command("list", "--tenant", self.acme)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("order.updated  temporary  1 events"), 2)
        self.assertNotIn(str(self.example_shop), result.stdout)
        self.assertEqual(self.statuses(), ("dead", "dead", "dead"))

    def test_unknown_or_missing_scope_is_refused(self) -> None:
        for arguments in (
            ("replay",),
            ("replay", "--shop", uuid4()),
            ("replay", "--tenant", uuid4()),
            ("replay", "--shop", "x"),
        ):
            with self.subTest(arguments):
                self.assertNotEqual(self.command(*arguments).returncode, 0)
        self.assertEqual(self.statuses(), ("dead", "dead", "dead"))


class LoopTest(WorkerTest):
    """The database is away or silent, and the loop goes on."""

    def setUp(self) -> None:
        super().setUp()
        self.proxy = SilentProxy(query=b"claim_event", write=b"insert into shop_order")
        self.addCleanup(self.proxy.close)
        self.event_id = self.add()
        self.reader.set(ORDER, "1001", order())
        self.worker = self.new_worker(database_deadline=1, connect_timeout=1, poll=0.05, outage_cap=0.1)

    def start(self, port: int) -> threading.Thread:
        real_connect = db.connect

        def connect(*arguments, **options):
            # Only the thread of the worker goes through the proxy.
            if threading.current_thread() is not thread:
                return real_connect(*arguments, **options)
            with mock.patch.object(db, "port", return_value=port):
                return real_connect(*arguments, **options)

        patch = mock.patch.object(db, "connect", connect)
        patch.start()
        self.addCleanup(patch.stop)
        thread = threading.Thread(target=self.worker.run, daemon=True)
        thread.start()

        def stop() -> None:
            self.worker.stopping = True
            thread.join(10)
            self.assertFalse(thread.is_alive(), "the worker hangs")

        self.addCleanup(stop)
        return thread

    def wait_for(self, check) -> None:
        deadline = time.monotonic() + 20
        while not check():
            self.assertLess(time.monotonic(), deadline, "timeout")
            time.sleep(0.05)

    def test_silent_database(self) -> None:
        thread = None
        for silent_from in ("connect", "query", "commit", "answer to commit"):
            with self.subTest(silent_from):
                event = self.add()
                self.proxy.silent_from, before = silent_from, self.proxy.silent
                with self.assertLogs("commerce_connector.worker", "WARNING"):
                    thread = thread or self.start(self.proxy.port)
                    self.wait_for(lambda before=before: self.proxy.silent > before)
                    # One silent connection at least has to run into its deadline.
                    time.sleep(1.2)
                    self.proxy.silent_from = "never"
                    self.wait_for(lambda event=event: self.end_lease(event) or self.event(event)[0] == "done")
                self.assertTrue(thread.is_alive())

    def test_database_that_is_away(self) -> None:
        with self.assertLogs("commerce_connector.worker", "ERROR") as log:
            thread = self.start(1)  # nothing listens on port 1
            self.wait_for(lambda: len(log.output) >= 3)
        self.assertTrue(thread.is_alive())
        self.assertIn("database error OperationalError", log.output[0])
        self.assertEqual(self.event(self.event_id, "status, attempts"), ("pending", 0))

    def test_empty_claim_does_not_end_the_loop(self) -> None:
        self.rows(
            """
            insert into raw_event (tenant_id, shop_id, delivery_key, topic, source_id, attempts, next_attempt_at)
            select %s, %s, n::text, 'order.updated', '1', %s, now() - interval '1 day' from generate_series(1, 150) n
            """,
            self.acme,
            self.shop,
            Settings().max_attempts,
        )
        self.assertIsNone(self.new_worker().claim(), "one claim closes only a part of the dead events")
        self.start(db.port())
        self.wait_for(lambda: self.event(self.event_id)[0] == "done")


class ProcessTest(WorkerTest):
    """Real processes: killed between two steps, and stopped with a signal."""

    def start(self, mode: str, wait_for: str | None = None) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("worker_process.py")), mode],
            env=os.environ | {"CONNECTOR_DB_NAME": self.dbname},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        if wait_for:
            self.assertEqual(process.stdout.readline().strip(), wait_for)
        return process

    def next_run(self, event: UUID) -> None:
        self.end_lease(event)
        self.reader.set(ORDER, "1001", order(minutes=5))
        self.assertTrue(self.worker.step())
        self.assertEqual(self.event(event, "status, outcome, attempts"), ("done", "applied", 2))
        self.assertEqual((self.order_minutes(), self.lines()), (5, ["L1", "L2"]))

    def test_killed_between_claim_and_apply(self) -> None:
        event = self.add()
        process = self.start("hang-in-read", wait_for="reading")
        process.kill()
        process.wait(10)
        self.assertEqual(self.event(event, "status, attempts"), ("claimed", 1))
        self.assertFalse(self.worker.step(), "the lease still runs")
        self.next_run(event)

    def test_killed_between_the_model_and_the_commit(self) -> None:
        event = self.add()
        process = self.start("hang-before-commit", wait_for="written")
        process.kill()
        process.wait(10)
        self.assertIsNone(self.live())
        self.assertEqual(self.event(event, "status, attempts"), ("claimed", 1))
        self.next_run(event)

    def test_frozen_worker_does_not_hold_its_locks(self) -> None:
        self.add()
        process = self.start("hang-before-commit", wait_for="written")
        process.send_signal(signal.SIGSTOP)
        # Another event of the same order needs the row that the frozen transaction holds.
        self.assertEqual(self.run_event(order(minutes=6)), ("done", "applied"))
        self.assertEqual(self.order_minutes(), 6)

    def test_event_that_kills_the_worker_ends_dead(self) -> None:
        event = self.add()
        self.worker = self.new_worker(max_attempts=2)
        for attempt in (1, 2):
            process = self.start("kill-self")
            self.assertEqual(process.wait(20), -signal.SIGKILL)
            self.assertEqual(self.event(event, "status, attempts"), ("claimed", attempt))
            self.end_lease(event)
        self.assertFalse(self.worker.step())
        self.assertEqual(self.event(event, "status, error_class"), ("dead", "lease_expired"))
        # The claim closed it without a word, so the next step says it. Once.
        with self.assertLogs("commerce_connector.worker", "ERROR") as log:
            self.worker.step()
        self.assertEqual(len(log.output), 1)
        self.assertIn(f"shop {self.shop}: 1 events ran out of tries", log.output[0])
        with self.assertNoLogs("commerce_connector.worker", "ERROR"):
            self.new_worker().step()

    def test_signal_during_a_read_finishes_the_event(self) -> None:
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum.name):
                first, second = self.add(), self.add()
                process = self.start("slow-read", wait_for="reading")
                process.send_signal(signum)
                output = process.communicate(timeout=20)[1]
                self.assertEqual(process.returncode, 0, output)
                self.assertIn("stopped", output)
                self.assertEqual(self.event(first)[0], "done")
                self.assertEqual(self.event(second, "status, attempts"), ("pending", 0), "no new event is claimed")
                self.rows("update raw_event set status = 'dead', outcome = null")

    def test_signal_while_idle(self) -> None:
        event = self.add()
        process = self.start("idle")
        deadline = time.monotonic() + 20
        while self.event(event)[0] != "done":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        process.terminate()
        output = process.communicate(timeout=10)[1]
        self.assertEqual(process.returncode, 0, output)

    def test_command_without_its_settings_claims_nothing(self) -> None:
        event = self.add()
        result = subprocess.run(
            [sys.executable, "-m", "commerce_connector.worker"],
            env=os.environ | {"CONNECTOR_DB_NAME": self.dbname, KEYS_VARIABLE: ""},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"The worker cannot start: Set {KEYS_VARIABLE}", result.stderr)
        self.assertEqual(self.event(event, "status, attempts"), ("pending", 0))


class VariationTest(WorkerTest):
    """WooCommerce sends product events with the id of a variation. V1 and V2 belong to product 501."""

    def products(self) -> list[tuple]:
        return self.rows("select source_id, gone_at is null from product order by 1")

    def variants(self) -> list[tuple]:
        return self.rows("select source_id, gone_at is null from variant order by 1")

    def test_event_of_an_unknown_variation_updates_the_parent(self) -> None:
        ended = self.run_event(product(minutes=3), topic="product.updated", source_id="V2", minutes=3)
        self.assertEqual(ended, ("done", "applied"))
        self.assertEqual(self.products(), [("501", True)])
        self.assertEqual(self.variants(), [("V1", True), ("V2", True)])
        self.assertEqual([request.source_id for request in self.reader.requests], ["V2"])

    def test_deleted_variation_leads_to_the_stored_parent(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        self.reader.set(PRODUCT, "501", product(variants=("V1",)))
        self.reader.requests.clear()
        # The time of the parent did not move.
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("done", "applied"))
        self.assertEqual([request.source_id for request in self.reader.requests], ["V2", "501"])
        self.assertEqual(self.products(), [("501", True)])
        self.assertEqual(self.variants(), [("V1", True), ("V2", False)])

    def test_product_deleted_without_the_trash(self) -> None:
        """WooCommerce sends no event for the product itself, only for its variations."""
        self.run_event(product(), topic="product.updated", source_id="501")
        self.reader.set(PRODUCT, "501", None)
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("done", "gone"))
        self.assertEqual((self.products(), self.variants()), ([("501", False)], [("V1", False), ("V2", False)]))
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V1"), ("done", "gone"))
        # A product that is there again comes back.
        self.run_event(product(minutes=1), topic="product.updated", source_id="501")
        self.assertEqual(self.products(), [("501", True)])

    def test_failed_read_of_the_parent_proves_nothing(self) -> None:
        for error, kind in ((TemporaryError(), "temporary"), (AccessError(), "access")):
            with self.subTest(kind=kind):
                self.run_event(product(), topic="product.updated", source_id="501")
                self.reader.set(PRODUCT, "501", error)
                self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("pending", None))
                self.assertEqual((self.products(), self.variants()), ([("501", True)], [("V1", True), ("V2", True)]))
                self.assertEqual(len(self.rows("select 1 from raw_event where error_class = %s", kind)), 1)

    def test_update_of_a_variation_that_is_gone_by_then(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        update = {"topic": "product.updated", "source_id": "V2"}
        # Without a delete event two empty reads prove nothing.
        self.reader.set(PRODUCT, "501", None)
        self.assertEqual(self.run_event(None, **update), ("done", "not_visible"))
        self.assertEqual((self.products(), self.variants()), ([("501", True)], [("V1", True), ("V2", True)]))
        self.reader.set(PRODUCT, "501", product(variants=("V1",)))
        self.assertEqual(self.run_event(None, **update), ("done", "applied"))
        self.assertEqual((self.products(), self.variants()), ([("501", True)], [("V1", True), ("V2", False)]))

    def test_partial_list_of_the_parent(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        partial = product(minutes=1, variants=("V1",), complete=False)
        # The event is about V2, and this answer does not say a word about it.
        self.assertEqual(self.run_event(partial, topic="product.updated", source_id="V2"), ("pending", None))
        self.assertEqual(self.rows("select error_class from raw_event where status = 'pending'"), [("partial_read",)])
        self.assertEqual(self.run_event(partial, topic="product.updated", source_id="V1"), ("done", "applied_partly"))
        self.assertEqual(self.variants(), [("V1", True), ("V2", True)])
        # After its delete event and an empty read, no list is needed.
        self.reader.set(PRODUCT, "501", partial)
        ended = self.run_event(None, topic="product.deleted", source_id="V2")
        self.assertEqual(ended, ("done", "applied_partly"))
        self.assertEqual(self.variants(), [("V1", True), ("V2", False)])

    def test_deleted_variation_with_an_older_answer_of_the_parent(self) -> None:
        self.run_event(product(minutes=9), topic="product.updated", source_id="501")
        self.reader.set(PRODUCT, "501", product(minutes=1))  # so old that it still lists V2
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("done", "gone"))
        self.assertEqual(self.variants(), [("V1", True), ("V2", False)])

    def test_variation_that_is_back_when_its_parent_is_read(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        self.reader.set(PRODUCT, "501", product(minutes=1))  # the later read lists V2 again
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("done", "applied"))
        self.assertEqual(self.variants(), [("V1", True), ("V2", True)])

    def test_deleted_variation_waits_for_an_earlier_read(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        reading = self.start_read(product(minutes=1), topic="product.updated", source_id="501")
        self.reader.set(PRODUCT, "501", product(variants=("V1",), complete=False))
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("pending", None))
        self.assertEqual(self.finish(reading), ("done", "applied"))
        self.settle()
        self.assertEqual(self.variants(), [("V1", True), ("V2", False)])

    def test_later_read_keeps_the_variation(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        claim, _ = self.start_read(None, topic="product.deleted", source_id="V2")
        self.run_event(product(minutes=1), topic="product.updated", source_id="501")
        self.reader.set(PRODUCT, "501", product(variants=("V1",), complete=False))
        self.assertEqual(self.finish(self.worker.read(claim)), ("done", "older"))
        self.assertEqual(self.variants(), [("V1", True), ("V2", True)])

    def test_shopify_event_never_leads_to_a_parent(self) -> None:
        """There a product and a variant can have the same number."""
        shopify = self.add_shop(self.acme, "other", platform="shopify")
        self.run_event(product(variants=("700",)), topic="products/update", source_id="501", shop=shopify)
        self.reader.set(PRODUCT, "501", None)
        self.reader.requests.clear()
        ended = self.run_event(None, topic="products/delete", source_id="700", shop=shopify)
        self.assertEqual((ended, len(self.reader.requests)), (("done", "not_visible"), 1))
        self.assertEqual((self.products(), self.variants()), ([("501", True)], [("700", True)]))
        # The same for the product 700, which is no variant 700.
        self.run_event(product("700", variants=("9",)), topic="products/update", source_id="700", shop=shopify)
        self.assertEqual(self.run_event(None, topic="products/delete", source_id="700", shop=shopify)[1], "gone")
        self.assertEqual(self.variants(), [("700", True), ("9", False)])

    def test_variation_that_became_a_product(self) -> None:
        self.run_event(product(variants=("V1", "700")), topic="product.updated", source_id="501")
        self.run_event(product("700", minutes=1, variants=()), topic="product.updated", source_id="700")
        self.reader.set(PRODUCT, "501", product(variants=("V1",)))
        self.reader.requests.clear()
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="700"), ("done", "gone"))
        self.assertEqual([request.source_id for request in self.reader.requests], ["700"])
        self.assertEqual(self.products(), [("501", True), ("700", False)])
        self.assertEqual(self.variants(), [("700", False), ("V1", True)])

    def settle(self) -> None:
        """Every event that waits gets its next try."""
        self.make_due()
        while self.worker.step():
            self.make_due()

    def test_parent_deleted_while_the_event_of_a_variation_reads(self) -> None:
        reading = self.start_read(product(), topic="product.updated", source_id="V2")
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="501"), ("pending", None))
        waiting = self.rows("select error_class from raw_event where status = 'pending'")
        self.assertEqual(waiting, [("overlapping_read",)])
        self.assertEqual(self.finish(reading), ("done", "applied"))
        self.settle()
        self.assertEqual((self.products(), self.variants()), ([("501", False)], [("V1", False), ("V2", False)]))

    def test_variation_deleted_while_the_first_read_of_its_parent_is_open(self) -> None:
        reading = self.start_read(product(), topic="product.created", source_id="501")
        self.assertEqual(self.run_event(None, topic="product.deleted", source_id="V2"), ("pending", None))
        self.assertEqual(self.finish(reading), ("done", "applied"))
        self.reader.set(PRODUCT, "501", product(variants=("V1",)))
        self.settle()
        self.assertEqual((self.products(), self.variants()), ([("501", True)], [("V1", True), ("V2", False)]))

    def test_variation_stored_between_the_claim_and_the_apply_of_its_delete(self) -> None:
        reading = self.start_read(product(), topic="product.created", source_id="501")
        delete = self.start_read(None, topic="product.deleted", source_id="V2")
        self.assertEqual(self.finish(reading), ("done", "applied"))
        self.assertEqual(self.finish(delete), ("pending", None))
        self.reader.set(PRODUCT, "501", product(variants=("V1",)))
        self.settle()
        self.assertEqual(self.variants(), [("V1", True), ("V2", False)])

    def test_other_reads_do_not_hold_a_delete_back(self) -> None:
        self.start_read(order(), topic="order.updated")  # earlier, but no product
        delete = self.start_read(None, topic="product.deleted", source_id="501")
        self.start_read(product(), topic="product.updated", source_id="V2")  # later
        self.assertEqual(self.finish(delete), ("done", "not_visible"))

    def test_delete_while_the_other_worker_is_about_to_commit(self) -> None:
        """Real workers. The product is written but not committed, so the delete sees no row, only the open claim."""
        for number, (topic, source_id, deleted) in enumerate(
            (("product.updated", "V2", "501"), ("product.created", "501", "V2"))
        ):
            with self.subTest(deleted=deleted):
                self.rows("update raw_event set status = 'done' where status = 'pending'")
                parent, first, second = (f"{name}{number}" for name in ("P", "V1", "V2"))
                names = {"501": parent, "V2": second}
                state = product(parent, variants=(first, second))
                reading = self.start_read(state, topic=topic, source_id=names[source_id])
                results = {}
                with self.held_before_commit() as (holder, written, go_on):
                    thread = threading.Thread(target=lambda: results.update(first=holder.apply(*reading)))
                    thread.start()
                    self.assertTrue(written.wait(10))
                    ended = self.run_event(None, topic="product.deleted", source_id=names[deleted])
                    go_on.set()
                    thread.join(10)
                self.assertEqual((ended, results["first"].outcome), (("pending", None), "applied"))
                self.reader.set(PRODUCT, second, None)
                self.reader.set(PRODUCT, parent, None if deleted == "501" else product(parent, variants=(first,)))
                self.settle()
                query = "select source_id from variant where gone_at is null and source_id like %s"
                live = self.rows(query, f"%{number}")
                self.assertEqual(live, [] if deleted == "501" else [(first,)])

    def test_second_read_gets_only_the_time_that_is_left(self) -> None:
        self.run_event(product(), topic="product.updated", source_id="501")
        times = []

        class Slow(FakeReader):
            def read(inner, request, timeout_seconds):  # noqa: N805
                times.append(timeout_seconds)
                time.sleep(0.2)
                return None if request.source_id == "V2" else product(variants=("V1",))

        self.add("product.deleted", "V2")
        self.new_worker(Slow(), read_timeout=5).step()
        self.assertEqual(times[0], 5)
        self.assertLessEqual(times[1], 4.8)
        self.add("product.deleted", "V2")
        self.new_worker(Slow(), read_timeout=0.1).step()
        self.assertEqual(len(times), 3)

    def test_variation_is_stale_by_its_own_time(self) -> None:
        """The parent is older than the event, and that is no reason to wait. An old variation is one."""
        old_parent = replace(product(minutes=0), variants=product(minutes=5).variants)
        event = {"topic": "product.updated", "source_id": "V2", "minutes": 5}
        self.assertEqual(self.run_event(old_parent, **event), ("done", "applied"))
        self.assertEqual(self.run_event(product(minutes=6, variants=("V1", "V2")), **event), ("done", "applied"))
        # Now the parent is newer than the event, but the variation that the event named is still the old one.
        old_variation = replace(product(minutes=10), variants=product(minutes=5).variants)
        late = {"topic": "product.updated", "source_id": "V2", "minutes": 9}
        self.assertEqual(self.run_event(old_variation, **late), ("pending", None))

    def test_copy_that_knows_the_change_of_a_variation_closes_the_event(self) -> None:
        self.run_event(product(minutes=9), topic="product.updated", source_id="501")
        ended = self.run_event(product(minutes=5), topic="product.updated", source_id="V2", minutes=9)
        self.assertEqual(ended, ("done", "older"))

    def test_only_a_woocommerce_product_may_come_back_with_another_id(self) -> None:
        shopify = self.add_shop(self.acme, "other", platform="shopify")
        self.assertEqual(
            self.run_event(product(), topic="products/update", source_id="V2", shop=shopify), ("pending", None)
        )
        self.assertEqual(self.run_event(order("1002"), source_id="1001"), ("pending", None))
        self.assertEqual((self.products(), self.live()), ([], None))

    def test_order_with_the_id_of_a_variation_is_no_variation(self) -> None:
        self.run_event(product(variants=("1001",)), topic="product.updated", source_id="501")
        self.reader.requests.clear()
        self.assertEqual(self.run_event(None, source_id="1001"), ("done", "not_visible"))
        self.assertEqual(len(self.reader.requests), 1)


class MapperErrorsTest(WorkerTest):
    def test_platform_without_a_reader_waits_and_loses_no_try(self) -> None:
        event = self.add()
        self.reader.set(ORDER, "1001", NoReaderError())
        self.worker.step()
        columns = "status, error_class, attempts, waits, next_attempt_at > now() + interval '29 minutes'"
        found = self.event(event, columns)
        self.assertEqual(found, ("pending", "no_reader", 0, 0, True))

    def test_platform_without_a_reader_is_logged_once_for_each_shop(self) -> None:
        other = self.add_shop(self.acme, "other")
        with self.assertLogs("commerce_connector.worker", "INFO") as logs:
            for shop in (self.shop, self.shop, other, self.shop, other):
                self.run_event(NoReaderError(), shop=shop)
        self.assertEqual(len(logs.output), 2, logs.output)
        self.assertIn(f"of shop {self.shop}: order.updated, try 1: pending, no_reader", logs.output[0])
        self.assertIn(f"of shop {other}:", logs.output[1])
        with self.assertLogs("commerce_connector.worker", "WARNING"):  # other errors of the shop still show
            self.run_event(TemporaryError())

    def test_line_without_a_unit_price_is_stored(self) -> None:
        first, second = order().lines
        lines = (replace(first, quantity=Decimal(0), unit_price=None), second)
        self.assertEqual(self.run_event(replace(order(), lines=lines)), ("done", "applied"))
        self.assertEqual(self.rows("select quantity, unit_price from order_line order by 1"), [(0, None), (2, PRICE)])

    def test_unknown_status_is_stored_and_reported(self) -> None:
        steps = [
            order(status="unknown", source_status="wc-lay-away"),
            order(minutes=1, status="unknown", source_status="x y: a@b"),
        ]
        with self.assertLogs("commerce_connector.worker", "WARNING") as logs:
            for step in steps:
                self.run_event(step)
        self.assertIn(f"shop {self.shop}: order 1001 has the status wc-lay-away, which is not", logs.output[0])
        self.assertIn("has the status (not shown), which", logs.output[1])
        self.assertEqual(self.rows("select status, source_status from shop_order"), [("unknown", "x y: a@b")])
        with self.assertNoLogs("commerce_connector.worker", "WARNING"):
            self.run_event(order(minutes=2))

    def test_parts_of_the_total_are_stored_and_replaced(self) -> None:
        query = "select total_original, total_current, total_refunded from shop_order"
        self.run_event(order(total_original=Decimal(30), total_current=Decimal(20), total_refunded=Decimal("4.68")))
        self.assertEqual(self.rows(query), [(Decimal(30), Decimal(20), Decimal("4.68"))])
        self.run_event(order(minutes=1, total_refunded=Decimal(0)))
        self.assertEqual(self.rows(query), [(None, None, Decimal(0))])
        lines = tuple(replace(line, quantity_current=Decimal(1)) for line in order().lines)
        self.run_event(replace(order(minutes=2), lines=lines))
        self.assertEqual(self.rows("select distinct quantity, quantity_current from order_line"), [(2, 1)])


class SettingsTest(TestCase):
    def test_lease_covers_the_claim_the_read_and_the_apply(self) -> None:
        Settings(lease=50.1, read_timeout=30, database_deadline=10)
        with self.assertRaisesRegex(ValueError, "lease"):
            Settings(lease=50, read_timeout=30, database_deadline=10)

    def test_values_that_make_no_sense_are_refused(self) -> None:
        for name in ("read_timeout", "database_deadline", "poll", "backoff_base", "max_attempts"):
            with self.subTest(name), self.assertRaises(ValueError):
                Settings(**{name: 0})
        with self.assertRaises(ValueError):
            Settings(connect_timeout=11)

    def test_every_topic_of_the_intake_has_a_resource(self) -> None:
        for topic in intake.SHOPIFY_TOPICS | intake.WOOCOMMERCE_TOPICS:
            with self.subTest(topic):
                resource, deleted = parse_topic(topic)
                self.assertIsNotNone(resource)
                self.assertEqual(deleted, topic.endswith(("delete", "deleted", "disconnect")))

    def test_reader_values_are_checked(self) -> None:
        naive = datetime(2026, 12, 28, 10)
        for build in (
            lambda: StockLevel("A", Decimal(1), naive),
            lambda: StockLevel("A", 1.5, TEN),
            lambda: StockLevel("A", Decimal("NaN"), TEN),
            lambda: order(source_created_at=naive),
            lambda: order(total=24.68),
            lambda: ThrottledError(float("nan")),
            lambda: ThrottledError(-1),
        ):
            with self.assertRaises(ValueError):
                build()
