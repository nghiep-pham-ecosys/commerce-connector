"""The cost budget against a real Postgres. Where time is not the subject, almost nothing is restored."""

import random
import threading
import time
from unittest import mock

from commerce_connector import budget, db
from commerce_connector.budget import Bucket, CostBudget, Report, Reservation, Settings
from commerce_connector.reader import TemporaryError
from support import MigratedDatabaseTest

SLOW = 0.001  # points per second


class BudgetTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_tenant("acme")
        self.shop = self.add_shop(self.acme, "acme", platform="shopify")
        self.budget = self.new_budget()

    def new_budget(self, **settings) -> CostBudget:
        return CostBudget(Settings(**{"restore_per_second": SLOW} | settings), self.dbname)

    def reserve(self, hold: float = 60, shop=None, key: str = "Q") -> Reservation | float:
        return self.budget.reserve(self.acme, shop or self.shop, key, hold)

    def granted(self, *arguments, **options) -> Reservation:
        found = self.reserve(*arguments, **options)
        self.assertIsInstance(found, Reservation)
        return found

    def refused(self, *arguments, **options) -> float:
        found = self.reserve(*arguments, **options)
        self.assertIsInstance(found, float)
        return found

    @staticmethod
    def report(available: float, used: float = 40, requested: float = 100, maximum: float = 2000) -> Report:
        return Report(requested, used, Bucket(maximum, available, SLOW))

    def learn(self, available: float, requested: float = 100, **more) -> None:
        """After this, the query Q costs 100 points and the bucket has this level."""
        self.budget.settle(self.granted(), self.report(available, requested=requested, **more))

    def available(self) -> float:
        query = "select available::float8 from rate_budget where shop_id = %s"
        return self.as_tenant(self.acme, query, (self.shop,))[0][0]

    def reservations(self) -> int:
        return self.as_tenant(self.acme, "select count(*) from rate_reservation")[0][0]

    def shift(self, seconds: float) -> None:
        """As if the last measuring was so long ago."""
        query = "update rate_budget set measured_at = measured_at - make_interval(secs => %s)"
        self.as_tenant(self.acme, query, (seconds,))


class ReserveTest(BudgetTest):
    def test_first_query_may_cost_anything_and_the_second_waits_for_its_answer(self) -> None:
        first = self.granted()
        self.assertEqual(first.cost, 1000)
        self.assertAlmostEqual(self.refused() * SLOW, 1000, delta=1)
        self.assertEqual(self.budget.settle(first, self.report(1960)), 0)
        self.assertEqual(self.granted().cost, 100)

    def test_answer_replaces_the_starting_values(self) -> None:
        self.budget.settle(self.granted(), Report(100, 40, Bucket(4000, 3960, 200)))
        row = self.as_tenant(self.acme, "select available, maximum, restore_per_second from rate_budget")
        self.assertEqual([float(value) for value in row[0]], [3960, 4000, 200])

    def test_requests_on_their_way_count_in_full(self) -> None:
        self.learn(450)
        self.assertEqual([type(self.reserve()) for _ in range(4)], [Reservation, Reservation, Reservation, float])

    def test_unused_points_come_back(self) -> None:
        self.learn(250)
        first = self.granted()
        self.refused()
        self.budget.settle(first, self.report(210))
        self.granted()

    def test_wait_is_the_time_that_the_missing_points_need(self) -> None:
        self.budget.settle(self.granted(), Report(300, 0, Bucket(2000, 50, 100)))
        self.assertAlmostEqual(self.refused(), (300 + 100 - 50) / 100, delta=0.5)
        self.shift(3.6)
        self.granted()

    def test_never_more_than_the_bucket_holds(self) -> None:
        self.learn(1900)
        self.as_tenant(self.acme, "update rate_budget set restore_per_second = 100")
        self.shift(3600)
        self.granted()
        self.assertEqual(self.available(), 2000)

    def test_clock_that_steps_back_adds_and_removes_nothing(self) -> None:
        self.learn(500)
        self.as_tenant(self.acme, "update rate_budget set restore_per_second = 100")
        self.shift(-60)
        self.granted()
        self.assertEqual(self.available(), 500)
        # From here on the time counts again.
        self.shift(1)
        self.granted()
        self.assertGreaterEqual(self.available(), 600)

    def test_each_query_and_each_shop_has_its_own_cost(self) -> None:
        other = self.add_shop(self.acme, "example-co", platform="shopify")
        self.learn(1900)
        costs = [self.granted().cost, self.granted(key="R").cost, self.granted(shop=other).cost]
        self.assertEqual(costs, [100, 1000, 1000])

    def test_cost_that_changed_is_learned_again(self) -> None:
        self.learn(1900)
        self.learn(1900, requested=250)
        self.assertEqual(self.granted().cost, 250)

    def test_lower_limit_does_not_stop_a_query_for_ever(self) -> None:
        self.learn(200, requested=600, maximum=300)
        self.refused()
        self.budget.settle(self.granted_from_full(), self.report(2000, requested=600))
        self.assertEqual(self.granted().cost, 600)

    def granted_from_full(self) -> Reservation:
        self.shift(10_000_000)
        return self.granted()

    def test_settings_that_cannot_work_are_refused(self) -> None:
        for wrong in ({"maximum": 0}, {"restore_per_second": 0}, {"deadline": 0}, {"spare": -1}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                Settings(**wrong)


class SettleTest(BudgetTest):
    def test_answers_in_another_order_than_the_requests(self) -> None:
        self.learn(1000)
        first, second = self.granted(), self.granted()
        # The platform ran the first one, then the second one. The answer of the second one is here first.
        self.budget.settle(second, self.report(920))
        self.budget.settle(first, self.report(960))  # it does not know about the 40 points of the second one
        self.assertAlmostEqual(self.available(), 920, delta=0.1)

    def test_answer_without_numbers_uses_the_whole_reservation(self) -> None:
        self.learn(1000)
        self.budget.settle(self.granted(), Report())
        self.assertAlmostEqual(self.available(), 900, delta=0.1)

    def test_request_that_did_not_run_uses_nothing(self) -> None:
        self.learn(1000)
        self.budget.settle(self.granted(), Report(used=0))
        self.assertAlmostEqual(self.available(), 1000, delta=0.1)

    def test_throttle_without_numbers_empties_the_budget(self) -> None:
        self.learn(1000)
        wait = self.budget.settle(self.granted(), Report(used=0, throttled=True))
        self.assertAlmostEqual(self.available(), 0, delta=0.1)
        self.assertAlmostEqual(wait * SLOW, 200, delta=1)

    def test_reservation_of_a_dead_process_ends_as_used_and_the_next_answer_corrects_it(self) -> None:
        self.learn(1000)
        lost = self.granted(hold=0.001)
        time.sleep(0.05)
        open_one = self.granted()
        self.assertEqual((self.reservations(), round(self.available())), (1, 900))
        # The lost request never reached the platform.
        self.budget.settle(open_one, self.report(960))
        self.assertAlmostEqual(self.available(), 960, delta=0.1)
        # An answer after the end changes nothing: its cost was counted already.
        self.budget.settle(lost, self.report(1999))
        self.assertAlmostEqual(self.available(), 960, delta=0.1)

    def test_lost_request_counts_against_an_answer_from_before(self) -> None:
        self.learn(1000)
        open_one, _ = self.granted(), self.granted(hold=0.001)
        time.sleep(0.05)
        self.granted()  # brings the count up to date
        self.budget.settle(open_one, self.report(960))
        self.assertAlmostEqual(self.available(), 860, delta=0.1)

    def test_database_failure_keeps_the_reservation(self) -> None:
        self.learn(1000)
        reservation = self.granted()
        away = mock.patch.object(budget.db, "connect", side_effect=db.psycopg.OperationalError)
        with away, self.assertLogs() as logs:
            self.assertGreater(self.budget.settle(reservation, self.report(960)), 0)
        self.assertIn("a cost was not corrected", logs.output[0])
        self.assertEqual(self.reservations(), 1)

    def test_no_order_of_events_counts_too_high(self) -> None:
        """A model of the platform. Requests arrive, run and answer in any order, and some processes die."""
        for seed in range(4):
            with self.subTest(seed=seed):
                self.play(random.Random(seed))

    def play(self, chance: random.Random) -> None:
        self.as_tenant(self.acme, "delete from rate_reservation")
        self.as_tenant(self.acme, "update rate_budget set available = maximum")
        self.learn(1000)
        level, restore, short, sent = 1000.0, 0.5, [], 0
        self.as_tenant(self.acme, "update rate_budget set restore_per_second = %s", (restore,))
        travelling: list[Reservation] = []
        answered: list[tuple[Reservation, Report]] = []
        for _ in range(150):
            step = chance.random()
            if step < 0.4:
                found = self.reserve()
                if isinstance(found, Reservation):
                    travelling.append(found)
            elif step < 0.65 and travelling:
                request = travelling.pop(chance.randrange(len(travelling)))
                sent += 1
                if level < request.cost:
                    short.append(level)
                used = chance.uniform(0, request.cost)
                level -= used
                if chance.random() < 0.15:  # its process is dead, so no answer is counted
                    self.end(request)
                else:
                    answered.append((request, Report(100, used, Bucket(2000, level, restore))))
            elif step < 0.95 and answered:
                self.budget.settle(*answered.pop(chance.randrange(len(answered))))
            elif step >= 0.95:
                seconds = chance.uniform(0, 400)
                self.shift(seconds)
                level = min(2000, level + restore * seconds)
        self.assertEqual(short, [])
        self.assertGreater(sent, 15)

    def end(self, reservation: Reservation) -> None:
        self.as_tenant(
            self.acme,
            "update rate_reservation set expires_at = now() - interval '1 second' where id = %s",
            (reservation.id,),
        )


class LockTest(BudgetTest):
    def test_locked_budget_stops_its_own_shop_only(self) -> None:
        other = self.add_shop(self.acme, "example-co", platform="shopify")
        for shop in (self.shop, other):
            self.budget.settle(self.granted(shop=shop), self.report(1000))
        quick = CostBudget(Settings(deadline=1), self.dbname)
        with db.tenant_transaction(self.app, self.acme):
            self.app.execute("select 1 from rate_budget where shop_id = %s for update", (self.shop,))
            self.assertIsInstance(self.reserve(shop=other), Reservation)
            with self.assertRaises(TemporaryError), self.assertLogs():
                quick.reserve(self.acme, self.shop, "Q", 60)
        self.granted()

    def test_no_transaction_is_open_between_reserve_and_settle(self) -> None:
        reservation = self.granted()
        # Nobody holds anything, so this gets the lock at once.
        self.as_tenant(self.acme, "select 1 from rate_budget for update nowait")
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            query = "select count(*) from pg_stat_activity where datname = %s and state like 'idle in transaction%%'"
            self.assertEqual(admin.execute(query, (self.dbname,)).fetchone()[0], 0)
        self.budget.settle(reservation, self.report(1000))

    def test_many_callers_together_get_no_more_than_there_is(self) -> None:
        self.learn(850)
        barrier, results = threading.Barrier(12), []

        def call() -> None:
            barrier.wait(10)
            results.append(self.reserve())

        threads = [threading.Thread(target=call) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sum(isinstance(found, Reservation) for found in results), 7)
        self.assertEqual(len(results), 12)
