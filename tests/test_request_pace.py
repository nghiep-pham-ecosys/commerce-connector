"""The pace of the requests to a WooCommerce shop, against a real Postgres. No test waits for a gap to pass."""

import threading

from commerce_connector import db
from commerce_connector.reader import TemporaryError
from commerce_connector.request_pace import RequestPace, Settings
from support import MigratedDatabaseTest

LONG = 1000.0


class RequestPaceTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_tenant("acme")
        self.shop = self.add_shop(self.acme, "acme")
        self.pace = self.new_pace()

    def new_pace(self, **settings) -> RequestPace:
        return RequestPace(Settings(**{"gap": LONG, "deadline": 20} | settings), self.dbname)

    def take(self, pace: RequestPace | None = None) -> float:
        return (pace or self.pace).take(self.acme, self.shop)

    def shift(self, seconds: float) -> None:
        """As if so much time had passed."""
        query = "update request_pace set next_at = next_at - make_interval(secs => %s)"
        self.as_tenant(self.acme, query, (seconds,))

    def test_next_request_waits_for_the_gap(self) -> None:
        self.assertEqual(self.take(), 0)
        self.assertAlmostEqual(self.take(self.new_pace()), LONG, delta=5)
        self.shift(LONG - 50)
        self.assertAlmostEqual(self.take(), 50, delta=5)
        self.shift(51)
        self.assertEqual(self.take(), 0)
        self.assertGreater(self.take(), LONG - 5)

    def test_many_callers_get_one_turn(self) -> None:
        for known in (False, True):  # the row is new, or it is there
            with self.subTest(known=known):
                if known:
                    self.shift(2 * LONG)
                start, found = threading.Barrier(8), []

                def work(start=start, found=found) -> None:
                    pace = self.new_pace()
                    start.wait(10)
                    found.append(self.take(pace))

                threads = [threading.Thread(target=work) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(20)
                self.assertEqual((len(found), found.count(0)), (8, 1))

    def test_time_counts_from_the_turn_and_not_from_the_wait_for_it(self) -> None:
        """A caller that waited for the row must not leave a gap that began before its wait."""
        self.take()
        self.shift(2 * LONG)
        with db.tenant_transaction(self.app, self.acme):
            self.app.execute("select 1 from request_pace for update")
            found = []
            thread = threading.Thread(target=lambda: found.append(self.take()))
            thread.start()
            admin = self.connect(db.ADMIN_ROLE)
            query = "select count(*) from pg_stat_activity where datname = %s and wait_event_type = 'Lock'"
            while not admin.execute(query, (self.dbname,)).fetchone()[0]:
                self.assertTrue(thread.is_alive())
            (released,) = self.app.execute("select clock_timestamp()").fetchone()
        thread.join(10)
        self.assertEqual(found, [0])
        query = "select next_at >= %s + make_interval(secs => %s) from request_pace"
        self.assertEqual(self.as_tenant(self.acme, query, (released, LONG)), [(True,)])

    def test_pause_holds_for_everybody_and_only_grows(self) -> None:
        self.pace.pause(self.acme, self.shop, 5000)
        self.assertAlmostEqual(self.take(self.new_pace(gap=0.001)), 5000, delta=5)
        self.pace.pause(self.acme, self.shop, 10)
        self.assertAlmostEqual(self.take(), 5000, delta=5)
        self.pace.pause(self.acme, self.shop, 7000)
        self.assertAlmostEqual(self.take(), 7000, delta=5)

    def test_pause_has_a_limit(self) -> None:
        self.pace.pause(self.acme, self.shop, 999_999_999)
        self.assertAlmostEqual(self.take(), 24 * 60 * 60, delta=5)

    def test_time_that_nobody_wrote_does_not_stop_the_shop(self) -> None:
        """After the clock of the database went back by days."""
        self.take()
        self.shift(-48 * 60 * 60)
        self.assertEqual(self.take(), 0)
        self.assertAlmostEqual(self.take(), LONG, delta=5)

    def test_shops_do_not_wait_for_each_other(self) -> None:
        other = self.add_shop(self.acme, "other")
        self.take()
        with db.tenant_transaction(self.app, self.acme):
            self.app.execute("select 1 from request_pace where shop_id = %s for update", (self.shop,))
            self.assertEqual(self.pace.take(self.acme, other), 0)
            with self.assertLogs("commerce_connector.request_pace", "WARNING"):
                with self.assertRaisesRegex(TemporaryError, "could not be read"):
                    self.take(self.new_pace(deadline=1))
                self.new_pace(deadline=1).pause(self.acme, self.shop, 5)  # no error: the caller keeps the pause itself

    def test_settings_that_cannot_work_are_refused(self) -> None:
        for wrong in ({"gap": 0}, {"deadline": 0}, {"longest_pause": 0.1}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                Settings(**wrong)
