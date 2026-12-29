"""The functions that run before the tenant is known."""

import threading
from datetime import timedelta
from uuid import UUID

from psycopg import errors

from commerce_connector import db
from support import MigratedDatabaseTest

LEASE = timedelta(minutes=2)
MAX_ATTEMPTS = 3
MAX_CLOSED = 100  # c_max_closed in claim_event

CALLS = {
    "find_shop": "select * from find_shop('woocommerce', 'key-acme')",
    "list_all_shops": "select * from list_all_shops()",
    "claim_event": "select * from claim_event(interval '1 minute', 3)",
    "take_unlogged_dead": "select * from take_unlogged_dead()",
    "shops_due": "select * from shops_due('changes', interval '15 minutes', interval '5 minutes')",
}


class RouterRightsTest(MigratedDatabaseTest):
    def test_functions_return_ids_only(self) -> None:
        rows = self.connect(db.ADMIN_ROLE).execute(
            """
            select p.proname, array_agg(a.name order by a.position), array_agg(distinct a.type::regtype::text)
            from pg_proc p
            cross join lateral unnest(p.proargnames, p.proargmodes, p.proallargtypes)
                with ordinality a(name, mode, type, position)
            where p.pronamespace = 'public'::regnamespace and a.mode = 't'
            group by p.proname
            """
        ).fetchall()
        shop = ["tenant_id", "shop_id"]
        self.assertEqual(
            {name: (columns, types) for name, columns, types in rows},
            {
                "find_shop": (shop, ["uuid"]),
                "list_all_shops": (shop, ["uuid"]),
                "claim_event": (["event_id", *shop, "claim_token"], ["uuid"]),
                "take_unlogged_dead": (["event_id", *shop], ["uuid"]),
                "shops_due": (shop, ["uuid"]),
            },
        )

    def test_every_function_is_closed_to_public_and_has_a_fixed_search_path(self) -> None:
        # All functions of the schema, so a later one is checked too.
        rows = self.connect(db.ADMIN_ROLE).execute(
            """
            select proname, prosecdef, proconfig, has_function_privilege('public', oid, 'execute'),
                   has_function_privilege('connector_app', oid, 'execute')
            from pg_proc where pronamespace = 'public'::regnamespace
            """
        ).fetchall()
        self.assertEqual({row[0] for row in rows}, set(CALLS))
        for name, *rest in rows:
            with self.subTest(name=name):
                self.assertEqual(rest, [True, ["search_path=pg_catalog, public, pg_temp"], False, True])

    def test_another_role_cannot_call_them(self) -> None:
        admin = self.connect(db.ADMIN_ROLE)
        for name, call in CALLS.items():
            with self.subTest(name=name), admin.transaction(force_rollback=True):
                # The role exists only inside this transaction. It may use the schema, so only EXECUTE is missing.
                admin.execute("create role connector_test_stranger")
                admin.execute("grant usage on schema public to connector_test_stranger")
                admin.execute("set local role connector_test_stranger")
                with self.assertRaisesRegex(errors.InsufficientPrivilege, f"function {name}"):
                    with admin.transaction():
                        admin.execute(call)

    def test_application_can_call_them(self) -> None:
        for name, call in CALLS.items():
            with self.subTest(name=name):
                self.assertEqual(self.app.execute(call).fetchall(), [])


class ShopLookupTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_tenant("acme")
        self.example = self.add_tenant("example-co")
        self.acme_shop = self.add_shop(self.acme, "acme")
        self.example_shop = self.add_shop(self.example, "example-co", status="paused")

    def find(self, platform: str, key: str) -> list[tuple]:
        return self.app.execute("select * from find_shop(%s, %s)", (platform, key)).fetchall()

    def test_find_shop_by_platform_and_key(self) -> None:
        self.assertEqual(self.find("woocommerce", "key-acme"), [(self.acme, self.acme_shop)])
        self.assertEqual(self.find("shopify", "key-acme"), [])
        self.assertEqual(self.find("woocommerce", "unknown"), [])

    def test_find_shop_also_finds_a_paused_shop(self) -> None:
        self.assertEqual(self.find("woocommerce", "key-example-co"), [(self.example, self.example_shop)])

    def test_list_all_shops_covers_every_tenant(self) -> None:
        rows = self.app.execute("select * from list_all_shops()").fetchall()
        self.assertCountEqual(rows, [(self.acme, self.acme_shop), (self.example, self.example_shop)])


class ClaimEventTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_tenant("acme")
        self.example = self.add_tenant("example-co")
        self.acme_shop = self.add_shop(self.acme, "acme")
        self.example_shop = self.add_shop(self.example, "example-co")

    def claim(self, conn=None) -> tuple[UUID, UUID, UUID, UUID] | None:
        query = "select * from claim_event(%s, %s)"
        return (conn or self.app).execute(query, (LEASE, MAX_ATTEMPTS)).fetchone()

    def event(self, event_id: UUID, columns: str, tenant_id: UUID | None = None) -> tuple:
        return self.as_tenant(tenant_id or self.acme, f"select {columns} from raw_event where id = %s", (event_id,))[0]

    def end_lease(self, event_id: UUID) -> None:
        # Well in the past, because the clock of this machine can step back.
        query = "update raw_event set lease_until = now() - interval '1 minute' where id = %s"
        self.as_tenant(self.acme, query, (event_id,))

    def test_claim_writes_lease_token_and_attempt(self) -> None:
        event = self.add_event(self.acme, self.acme_shop, "D1")
        event_id, tenant_id, shop_id, token = self.claim()
        self.assertEqual((event_id, tenant_id, shop_id), (event, self.acme, self.acme_shop))
        status, attempts, stored_token, lease = self.event(
            event, "status, attempts, claim_token, lease_until - clock_timestamp()"
        )
        self.assertEqual((status, attempts, stored_token), ("claimed", 1, token))
        self.assertTrue(timedelta(0) < lease <= LEASE)
        self.assertIsNone(self.claim(), "a claimed event must not be given out again")

    def test_oldest_event_of_a_shop_comes_first(self) -> None:
        events = [self.add_event(self.acme, self.acme_shop, f"D{number}") for number in range(3)]
        self.assertEqual([self.claim()[0] for _ in events], events)

    def test_event_with_a_later_next_attempt_waits(self) -> None:
        event = self.add_event(self.acme, self.acme_shop, "D1")
        self.as_tenant(self.acme, "update raw_event set next_attempt_at = now() + interval '1 hour'")
        self.assertIsNone(self.claim())
        self.as_tenant(self.acme, "update raw_event set next_attempt_at = now()")
        self.assertEqual(self.claim()[0], event)

    def test_closed_events_are_not_claimed(self) -> None:
        self.add_event(self.acme, self.acme_shop, "D1")
        for status in ("done", "dead"):
            with self.subTest(status=status):
                self.as_tenant(self.acme, "update raw_event set status = %s", (status,))
                self.assertIsNone(self.claim())

    def test_open_claim_is_skipped_without_waiting(self) -> None:
        # Both events belong to one shop, so the second worker also meets the locked shop row.
        events = {self.add_event(self.acme, self.acme_shop, f"D{number}") for number in range(2)}
        other = self.connect()
        with self.app.transaction():
            first = self.claim()[0]
            other.execute("set lock_timeout = '200ms'")
            second = self.claim(other)[0]
            self.assertIsNone(self.claim(other))
        self.assertEqual({first, second}, events)

    def test_parallel_workers_never_get_the_same_event(self) -> None:
        events = [self.add_event(self.acme, self.acme_shop, f"A{number}") for number in range(40)]
        events += [self.add_event(self.example, self.example_shop, f"E{number}") for number in range(40)]
        workers = 4
        start = threading.Barrier(workers)
        claimed: list[list[UUID]] = [[] for _ in range(workers)]
        connections = [self.connect() for _ in range(workers)]

        def work(number: int) -> None:
            start.wait(timeout=5)
            while row := self.claim(connections[number]):
                claimed[number].append(row[0])

        threads = [threading.Thread(target=work, args=(number,)) for number in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        # Every event exactly once: none twice, none lost.
        self.assertCountEqual([event for part in claimed for event in part], events)

    def test_event_is_claimed_again_after_the_lease(self) -> None:
        event = self.add_event(self.acme, self.acme_shop, "D1")
        first_token = self.claim()[3]
        self.end_lease(event)
        again = self.claim()
        self.assertEqual(again[0], event)
        self.assertNotEqual(again[3], first_token)
        self.assertEqual(self.event(event, "attempts, claim_token"), (2, again[3]))

    def test_event_becomes_dead_after_the_last_try(self) -> None:
        event = self.add_event(self.acme, self.acme_shop, "D1")
        for _ in range(MAX_ATTEMPTS):
            self.assertEqual(self.claim()[0], event)
            self.end_lease(event)
        healthy = self.add_event(self.acme, self.acme_shop, "D2")
        self.assertEqual(self.claim()[0], healthy, "a dead event must not stop the queue")
        self.assertEqual(
            self.event(event, "status, attempts, claim_token, lease_until, error_class"),
            ("dead", MAX_ATTEMPTS, None, None, "lease_expired"),
        )

    def test_waiting_event_without_tries_becomes_dead_and_keeps_its_error(self) -> None:
        # Happens when the number of tries is lowered.
        event = self.add_event(self.acme, self.acme_shop, "D1")
        self.as_tenant(self.acme, "update raw_event set attempts = 5, error_class = 'timeout'")
        self.assertIsNone(self.claim())
        self.assertEqual(self.event(event, "status, attempts, error_class"), ("dead", 5, "timeout"))

    def add_exhausted_events(self, count: int) -> None:
        self.as_tenant(
            self.acme,
            """
            insert into raw_event (tenant_id, shop_id, delivery_key, topic, source_id, attempts, next_attempt_at)
            select %s, %s, 'X' || n, 'order.updated', '1001', %s, now() - interval '1 hour'
            from generate_series(1, %s) n
            """,
            (self.acme, self.acme_shop, MAX_ATTEMPTS, count),
        )

    def dead(self) -> int:
        return self.as_tenant(self.acme, "select count(*) from raw_event where status = 'dead'")[0][0]

    def test_one_call_closes_a_limited_number_and_the_next_goes_on(self) -> None:
        self.add_exhausted_events(2 * MAX_CLOSED + 1)
        healthy = self.add_event(self.acme, self.acme_shop, "D1")
        for expected in (MAX_CLOSED, 2 * MAX_CLOSED):
            self.assertIsNone(self.claim())
            self.assertEqual(self.dead(), expected)
        self.assertEqual(self.claim()[0], healthy)
        self.assertEqual(self.dead(), 2 * MAX_CLOSED + 1)

    def test_exhausted_events_of_one_shop_do_not_stop_another(self) -> None:
        self.add_exhausted_events(MAX_CLOSED + 1)
        event = self.add_event(self.example, self.example_shop, "D1")
        # The shop with the exhausted events is asked first.
        self.as_tenant(self.example, "update shop set last_claimed_at = now()")
        self.assertEqual(self.claim()[0], event)
        self.assertEqual(self.dead(), MAX_CLOSED)

    def test_events_of_a_paused_shop_wait_and_lose_no_try(self) -> None:
        event = self.add_event(self.acme, self.acme_shop, "D1")
        for status in ("paused", "authorize_again"):
            with self.subTest(status=status):
                self.as_tenant(self.acme, "update shop set status = %s", (status,))
                self.assertIsNone(self.claim())
                self.assertEqual(self.event(event, "status, attempts"), ("pending", 0))
        self.as_tenant(self.acme, "update shop set status = 'active'")
        self.assertEqual(self.claim()[0], event)

    def test_busy_shop_does_not_block_another_shop(self) -> None:
        for number in range(5):
            self.add_event(self.acme, self.acme_shop, f"A{number}")
        for number in range(2):
            self.add_event(self.example, self.example_shop, f"E{number}")
        order = [self.claim()[2] for _ in range(7)]
        # The first shops take turns, although the events of the busy shop are older.
        self.assertEqual({*order[0:2]}, {self.acme_shop, self.example_shop})
        self.assertEqual({*order[2:4]}, {self.acme_shop, self.example_shop})
        self.assertEqual(order[4:], [self.acme_shop] * 3)

    def test_wrong_settings_are_refused(self) -> None:
        self.add_event(self.acme, self.acme_shop, "D1")
        for lease, attempts in ((timedelta(0), 3), (None, 3), (LEASE, 0), (LEASE, None)):
            with self.subTest(lease=lease, attempts=attempts):
                with self.assertRaises(errors.InvalidParameterValue):
                    self.app.execute("select * from claim_event(%s::interval, %s::integer)", (lease, attempts))


class ShopsDueTest(MigratedDatabaseTest):
    EVERY, RETRY = timedelta(minutes=15), timedelta(minutes=5)

    def setUp(self) -> None:
        super().setUp()
        self.acme, self.example = self.add_tenant("acme"), self.add_tenant("example-co")
        self.first = self.add_shop(self.acme, "acme")
        self.second = self.add_shop(self.example, "example-co")

    def due(self, kind: str = "changes") -> list[UUID]:
        rows = self.app.execute("select * from shops_due(%s, %s, %s)", (kind, self.EVERY, self.RETRY)).fetchall()
        tenants = {self.first: self.acme, self.second: self.example}
        self.assertEqual([tenant for tenant, _ in rows], [tenants[shop] for _, shop in rows])
        return [shop for _, shop in rows]

    def test_shops_of_every_tenant_the_one_that_waits_longest_first(self) -> None:
        self.add_run(self.acme, self.first, 30, 29)
        self.assertEqual(self.due(), [self.second, self.first])
        self.add_run(self.example, self.second, 40, 39)
        self.assertEqual(self.due(), [self.second, self.first])

    def test_shop_is_due_when_its_last_complete_run_is_old_enough(self) -> None:
        self.add_run(self.example, self.second, 1, 0)
        self.add_run(self.acme, self.first, 14, 13)
        self.assertEqual(self.due(), [])
        self.assertEqual(self.due("full"), [self.first, self.second])  # each kind counts for itself
        self.as_tenant(self.acme, "update reconciliation_run set started_at = now() - interval '16 minutes'")
        self.assertEqual(self.due(), [self.first])

    def test_failed_run_waits_and_does_not_count_as_complete(self) -> None:
        self.add_run(self.example, self.second, 1, 0)
        self.add_run(self.acme, self.first, 60, 59)
        self.add_run(self.acme, self.first, 8, 4, "temporary")
        self.assertEqual(self.due(), [])
        self.as_tenant(self.acme, "update reconciliation_run set finished_at = now() - interval '6 minutes'")
        self.assertEqual(self.due(), [self.first])

    def test_run_without_an_end_delays_nothing(self) -> None:
        self.add_run(self.example, self.second, 1, 0)
        self.add_run(self.acme, self.first, 60, 59)
        self.add_run(self.acme, self.first, 1)
        self.assertEqual(self.due(), [self.first])

    def test_shop_that_is_not_active_is_not_due(self) -> None:
        for status in ("paused", "authorize_again"):
            self.as_tenant(self.acme, "update shop set status = %s", (status,))
            self.assertEqual(self.due(), [self.second])

    def test_wrong_arguments_are_refused(self) -> None:
        for arguments in (
            ("other", self.EVERY, self.RETRY),
            (None, self.EVERY, self.RETRY),
            ("full", None, self.RETRY),
            ("full", timedelta(0), self.RETRY),
            ("full", self.EVERY, None),
            ("full", self.EVERY, timedelta(seconds=-1)),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(errors.InvalidParameterValue):
                self.app.execute("select * from shops_due(%s, %s, %s)", arguments)
