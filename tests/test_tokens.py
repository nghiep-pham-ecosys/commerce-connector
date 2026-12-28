"""The token provider against a real Postgres and a fake Shopify over TLS. All secrets are made at run time."""

import base64
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest import TestCase, mock
from uuid import uuid4

from commerce_connector import credentials, db, platform_http, tokens
from commerce_connector.platform_http import NoAnswer
from commerce_connector.reader import (
    AccessError,
    SetupError,
    ShopNotActiveError,
    TemporaryError,
    ThrottledError,
)
from commerce_connector.secret_box import Secret, SecretBox
from commerce_connector.shopify_oauth import ShopifyApp
from commerce_connector.worker import Settings as WorkerSettings
from commerce_connector.worker import Worker
from fake_reader import order
from fake_shopify import MARK, SCOPES, send
from leaks import error_of
from token_support import TokenTest, new_key

DOMAIN = "acme.myshopify.com"


def together(*calls) -> list:
    """Start all calls at one moment and return the results in order. An error is raised here."""
    barrier = threading.Barrier(len(calls))

    def run(call):
        barrier.wait(5)
        return call()

    with ThreadPoolExecutor(len(calls)) as pool:
        return [future.result(30) for future in [pool.submit(run, call) for call in calls]]


class GetTest(TokenTest):
    def test_client_credentials_first_token_then_the_stored_one(self) -> None:
        shop = self.add_shopify()
        first = self.provider.get(self.acme, shop)
        second = self.new_provider().get(self.acme, shop)
        self.assertEqual(self.fake.grants(), ["client_credentials"])
        self.assertEqual(first.secret.reveal(), self.fake.newest(DOMAIN)["access_token"])
        self.assertEqual(second.secret.reveal(), first.secret.reveal())
        self.assertEqual((first.address, first.platform, first.key), (f"https://{DOMAIN}", "shopify", None))

    def test_client_credentials_are_asked_again_near_the_end(self) -> None:
        shop = self.add_shopify()
        self.provider.get(self.acme, shop)
        for left, requests in (("5 minutes", 1), ("1 minute", 2)):
            self.as_tenant(self.acme, "update shop_credential set expires_at = now() + %s::interval", (left,))
            self.provider.get(self.acme, shop)
            self.assertEqual(len(self.fake.requests), requests, left)

    def test_life_counts_from_before_the_request(self) -> None:
        shop = self.add_shopify()
        self.fake.life, self.fake.delay = 1000, 3
        before = self.app.execute("select clock_timestamp()").fetchone()[0]
        self.provider.get(self.acme, shop)
        ends = self.as_tenant(self.acme, "select expires_at from shop_credential")[0][0]
        # The clock of the server can step by a second or so.
        self.assertAlmostEqual((ends - before).total_seconds(), 1000, delta=2)

    def test_refresh_uses_the_newest_pair_each_time(self) -> None:
        shop = self.connected()
        for _ in range(3):
            newest = self.fake.newest(DOMAIN)
            self.use_up(shop)
            credential = self.provider.get(self.acme, shop)
            self.assertEqual(self.fake.requests[-1][1]["refresh_token"], newest["refresh_token"])
            self.assertEqual(credential.secret.reveal(), self.fake.newest(DOMAIN)["access_token"])
        self.assertEqual(self.fake.grants(), ["refresh_token"] * 3)
        self.assertEqual(len(self.fake.store(DOMAIN).pairs), 4)

    def test_refresh_keeps_the_authorization_number(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        self.provider.get(self.acme, shop)
        self.assertEqual(self.shop(shop, "status, authorization_number"), ("active", 1))

    def test_lost_order_scope_brings_the_window_back(self) -> None:
        self.fake.scopes = f"{SCOPES},read_all_orders"
        shop = self.connected()
        self.assertIsNone(self.shop(shop, "order_window_days"))
        self.use_up(shop)
        self.provider.get(self.acme, shop)
        self.assertIsNone(self.shop(shop, "order_window_days"))
        self.fake.scopes = SCOPES
        self.use_up(shop)
        self.provider.get(self.acme, shop)
        self.assertEqual(self.shop(shop, "order_window_days"), 60)

    def test_shorter_window_set_by_hand_stays(self) -> None:
        shop = self.connected()
        self.as_tenant(self.acme, "update shop set order_window_days = 30")
        self.use_up(shop)
        self.provider.get(self.acme, shop)
        self.assertEqual(self.shop(shop, "order_window_days"), 30)

    def test_no_request_for_a_shop_that_is_not_active(self) -> None:
        shop = self.connected()
        credential = self.provider.get(self.acme, shop)
        for used_up in (False, True):
            for status, error in (("paused", ShopNotActiveError), ("authorize_again", AccessError)):
                self.as_tenant(self.acme, "update shop set status = %s", (status,))
                self.fails(error, lambda: self.provider.get(self.acme, shop))
                self.fails(error, lambda: self.provider.replace(credential))
                self.assertEqual(self.shop(shop), status)
            self.use_up(shop)
        self.assertEqual(self.fake.requests, [])

    def test_shop_that_was_never_connected(self) -> None:
        shop = self.add_shopify(grant=None)
        self.fails(AccessError, lambda: self.provider.get(self.acme, shop), "never connected")
        self.assertEqual(self.shop(shop), "authorize_again")

    def test_shop_of_another_tenant_is_not_found(self) -> None:
        shop = self.connected()
        self.fails(SetupError, lambda: self.provider.get(self.add_tenant("example-co"), shop), "no such shop")

    def test_shop_name_is_checked_before_any_request(self) -> None:
        """Row by row: whatever is in the database, a secret goes to Shopify only."""
        for name in ("acme.myshopify.com.example.com", "example.com", "acme.myshopify.com/x", "a.b.myshopify.com"):
            with self.subTest(name=name):
                shop = self.add_shopify(name.replace(".", "-").replace("/", "-"))
                self.as_tenant(self.acme, "update shop set shop_key = %s where id = %s", (name, shop))
                self.fails(SetupError, lambda shop=shop: self.provider.get(self.acme, shop), "myshopify")
        self.assertEqual(self.fake.requests, [])

    def test_stored_token_is_not_given_for_another_address(self) -> None:
        shop = self.connected()
        self.as_tenant(self.acme, "update shop set shop_key = 'acme.example.com'")
        self.fails(SetupError, lambda: self.provider.get(self.acme, shop), "myshopify")

    def test_the_newest_client_secret_is_used(self) -> None:
        """During a rotation of the client secret there are two; new tokens must hang on the new one."""
        app = self.fake.app
        self.provider.app = ShopifyApp(app.client_id, (*app.secrets, Secret(f"{MARK}-old")))
        self.provider.get(self.acme, self.add_shopify())

    def test_settings_that_cannot_work_are_refused(self) -> None:
        for wrong in ({"total": 5}, {"request": 0}, {"save": 0}, {"margin": -1}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                tokens.Settings(**wrong)


class LockTest(TokenTest):
    """Done when: two parallel callers cause one token request."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.delay = 0.3  # long enough that every caller has to wait

    def test_two_processes_cause_one_refresh(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        self.two_processes(shop, "refresh_token")

    def test_two_processes_cause_one_first_token(self) -> None:
        self.two_processes(self.add_shopify(), "client_credentials")

    def two_processes(self, shop, grant: str) -> None:
        processes = [self.start("get", shop), self.start("get", shop)]
        self.go(*processes)
        lines = {self.read_line(process, "token ") for process in processes}
        self.assertEqual(self.fake.grants(), [grant])
        self.assertEqual(lines, {f"token {self.fake.newest(DOMAIN)['access_token']}"})
        for process in processes:
            _, errors = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0)
            self.assertNotIn(MARK, errors)

    def test_many_callers_cause_one_request(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        found = together(*[lambda: self.provider.get(self.acme, shop)] * 6)
        self.assertEqual(self.fake.grants(), ["refresh_token"])
        self.assertEqual({one.secret.reveal() for one in found}, {self.fake.newest(DOMAIN)["access_token"]})

    def test_callers_during_a_new_authorization_wait_and_use_its_token(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        code = self.fake.new_code(DOMAIN)
        with ThreadPoolExecutor(3) as pool:
            authorization = pool.submit(self.provider.authorize_with_code, self.acme, shop, code)
            self.wait_for(lambda: self.fake.requests)
            callers = [pool.submit(self.provider.get, self.acme, shop) for _ in range(2)]
            found = [caller.result(20) for caller in callers]
            self.assertEqual(authorization.result(20), "active")
        self.assertEqual(self.fake.grants(), ["authorization_code"])
        self.assertEqual({one.secret.reveal() for one in found}, {self.fake.newest(DOMAIN)["access_token"]})

    def test_authorization_during_a_refresh_waits(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        code = self.fake.new_code(DOMAIN)
        with ThreadPoolExecutor(2) as pool:
            refresh = pool.submit(self.provider.get, self.acme, shop)
            self.wait_for(lambda: self.fake.requests)
            authorization = pool.submit(self.provider.authorize_with_code, self.acme, shop, code)
            refresh.result(20), authorization.result(20)
        self.assertEqual(self.fake.grants(), ["refresh_token", "authorization_code"])
        self.assertEqual(self.fake.overlaps, 0)
        self.assertEqual(
            self.provider.get(self.acme, shop).secret.reveal(), self.fake.newest(DOMAIN)["access_token"]
        )

    def test_shops_do_not_wait_for_each_other(self) -> None:
        shops = [self.add_shopify("acme"), self.add_shopify("acme-two")]
        # No request is answered before both have arrived.
        self.fake.hold = threading.Barrier(2, timeout=20).wait
        together(*[lambda shop=shop: self.provider.get(self.acme, shop) for shop in shops])
        self.assertEqual(self.fake.grants(), ["client_credentials"] * 2)

    def test_new_events_do_not_wait_for_a_token_request(self) -> None:
        shop = self.add_shopify()
        written = threading.Event()
        self.fake.hold = lambda: written.wait(20)  # the request is open until both rows are written
        with ThreadPoolExecutor(1) as pool:
            caller = pool.submit(self.provider.get, self.acme, shop)
            try:
                self.wait_for(lambda: self.fake.requests)
                self.add_event(self.acme, shop, "D1")
                self.as_tenant(self.acme, "update shop set currency = 'USD'")
                self.assertFalse(caller.done())
            finally:
                written.set()
            caller.result(30)

    def test_waiting_has_an_end(self) -> None:
        shop = self.add_shopify()
        with self.connect() as holder, db.tenant_transaction(holder, self.acme):
            credentials.lock(holder, shop)
            provider = self.new_provider(total=3.5, request=1, save=0.5, connect_timeout=2)
            started = time.monotonic()
            self.fails(TemporaryError, lambda: provider.get(self.acme, shop), "another process")
            self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(self.fake.requests, [])

    def test_code_is_not_sent_with_too_little_time(self) -> None:
        """It works once: a request that is cut off would use it up. The provider keeps 5 s for it by default."""
        shop, code = self.connected(), self.fake.new_code(DOMAIN)
        own = self.add_shopify("own")
        provider = self.new_provider(total=9, request=6, save=1, connect_timeout=2)
        with ThreadPoolExecutor(2) as pool:
            with self.connect() as holder, db.tenant_transaction(holder, self.acme):
                credentials.lock(holder, shop)
                credentials.lock(holder, own)
                can_be_repeated = pool.submit(provider.authorize_own_store, self.acme, own)
                late = pool.submit(error_of, lambda: provider.authorize_with_code(self.acme, shop, code))
                self.wait_for(self.waiting_for_lock)
                time.sleep(4)  # about 4 of the 9 s are left, 3 of them for the request
            error, shown = late.result(20)
        self.assertIs(type(error), TemporaryError, shown)
        self.assertRegex(str(error), "too little time was left .* try again")
        self.assertEqual((can_be_repeated.result(20), self.shop(shop)), ("active", "active"))
        self.assertEqual(self.fake.grants(), ["client_credentials"], "the code was not sent")
        self.assertEqual(self.provider.authorize_with_code(self.acme, shop, code), "active")

    def test_request_ends_early_enough_to_save_the_answer(self) -> None:
        """Compares the two ends themselves. That a request keeps to its end: `test_platform_http.DeadlineTest`."""
        shop = self.add_shopify()
        ends = {}
        connect = db.connect

        def noted_connect(*arguments, **options):
            conn = connect(*arguments, **options)
            ends["database"] = conn.deadline
            return conn

        def noted_request(_method, _url, deadline, **_):
            ends["request"] = deadline
            raise NoAnswer("nothing came")

        with mock.patch.object(db, "connect", noted_connect), mock.patch.object(
            self.provider.http, "request", noted_request
        ):
            self.fails(TemporaryError, lambda: self.provider.get(self.acme, shop, 12), "no answer")
        self.assertLessEqual(ends["request"], ends["database"] - self.provider.settings.save)

    def test_no_request_if_the_answer_could_not_be_saved(self) -> None:
        shop = self.add_shopify()
        self.fails(TemporaryError, lambda: self.provider.get(self.acme, shop, 2), "no time")
        self.assertEqual(self.fake.requests, [])
        self.provider.get(self.acme, shop)
        self.provider.get(self.acme, shop, 2)  # a stored token needs no such time


class LostAnswerTest(TokenTest):
    """Done when: a lost answer during a refresh does not lock the shop out."""

    def test_answer_lost_after_shopify_made_the_new_pair(self) -> None:
        shop = self.connected()
        old = self.fake.newest(DOMAIN)
        self.use_up(shop)
        self.fake.faults = ["lost", "lost"]
        for _ in range(2):
            self.fails(TemporaryError, lambda: self.provider.get(self.acme, shop), "no answer")
            self.assertEqual(self.shop(shop), "active")
        credential = self.provider.get(self.acme, shop)
        self.assertEqual([form["refresh_token"] for _, form in self.fake.requests], [old["refresh_token"]] * 3)
        self.assertEqual(credential.secret.reveal(), self.fake.newest(DOMAIN)["access_token"])
        self.use_up(shop)
        self.provider.get(self.acme, shop)  # the new pair works too

    def test_every_doubtful_answer_keeps_the_pair(self) -> None:
        shop = self.connected()
        good = {"access_token": "a", "refresh_token": "b", "expires_in": 3600, "scope": SCOPES}
        broken = [
            b"",
            b"<html>",
            b"[]",
            b"[" * 100_000,
            json.dumps(good | {"access_token": ""}).encode(),
            json.dumps(good | {"access_token": "a\nb"}).encode(),
            json.dumps(good | {"access_token": None}).encode(),
            json.dumps(good | {"refresh_token": None}).encode(),
            json.dumps(good | {"expires_in": None}).encode(),
            json.dumps(good | {"expires_in": True}).encode(),
            json.dumps(good | {"expires_in": 0}).encode(),
            json.dumps(good | {"expires_in": 10**12}).encode(),
            json.dumps(good | {"scope": None}).encode(),
        ]
        for fault in ["cut", 500, 502, 503, 504, *((200, f"{MARK}".encode() + body) for body in broken[:1])]:
            self.keeps_the_pair(shop, fault)
        for body in broken:
            self.keeps_the_pair(shop, (200, body))
        self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), self.fake.newest(DOMAIN)["access_token"])

    def keeps_the_pair(self, shop, fault) -> None:
        with self.subTest(fault=str(fault)[:80]):
            self.use_up(shop)
            before = self.rows()
            self.fake.faults = [fault]
            self.fails(TemporaryError, lambda: self.provider.get(self.acme, shop))
            self.assertEqual((self.rows(), self.shop(shop)), (before, "active"))

    def test_throttled(self) -> None:
        shop = self.connected()
        for header, wait in (({"Retry-After": "7"}, 7), ({}, 10), ({"Retry-After": f"{MARK} soon"}, 10)):
            self.use_up(shop)

            def answer(handler, header=header) -> None:
                handler.send_response(429)
                for name, value in header.items():
                    handler.send_header(name, value)
                handler.send_header("Content-Length", "0")
                handler.end_headers()

            self.fake.faults = [answer]
            error = self.fails(ThrottledError, lambda: self.provider.get(self.acme, shop))
            self.assertEqual((error.wait_seconds, self.shop(shop)), (wait, "active"))

    def test_process_killed_between_the_answer_and_the_commit(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        process = self.start("die-before-commit", shop)
        self.go(process)
        self.read_line(process, "written")
        process.wait(10)
        # Waits for the lock for 21 s at most, far less than the idle limit of the dead process.
        credential = self.provider.get(self.acme, shop)
        self.assertEqual(self.fake.grants(), ["refresh_token"] * 2)
        self.assertEqual(credential.secret.reveal(), self.fake.newest(DOMAIN)["access_token"])

    def test_frozen_process_loses_the_lock_and_can_save_nothing(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        process = self.start("freeze-before-commit", shop)
        self.go(process)
        self.read_line(process, "written")
        started = time.monotonic()
        credential = self.provider.get(self.acme, shop)
        # request + save of that process is 3 s; then Postgres ends its transaction.
        self.assertLess(time.monotonic() - started, 12)
        self.assertEqual(credential.secret.reveal(), self.fake.newest(DOMAIN)["access_token"])

    def test_database_failure_while_saving(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        with mock.patch.object(credentials, "store", side_effect=db.psycopg.OperationalError(f"{MARK} row")):
            self.fails(TemporaryError, lambda: self.provider.get(self.acme, shop), "database")
        self.provider.get(self.acme, shop)
        self.assertEqual(self.fake.grants(), ["refresh_token"] * 2)

    def test_database_too_slow_after_the_request(self) -> None:
        """Shopify has made the new pair, but the time ends before it is stored. The old refresh token still works."""
        store = credentials.store

        def time_ends_before(conn, *arguments):
            conn.deadline = time.monotonic()
            store(conn, *arguments)

        def time_ends_after(conn, *arguments):
            store(conn, *arguments)
            conn.deadline = time.monotonic()  # the commit may arrive or not, and nobody can tell

        for name, slow in (("acme", time_ends_before), ("acme-two", time_ends_after)):
            with self.subTest(slow=slow.__name__):
                shop, domain = self.connected(name), f"{name}.myshopify.com"
                old = self.fake.newest(domain)
                self.use_up(shop)
                with mock.patch.object(credentials, "store", slow):
                    self.fails(TemporaryError, lambda shop=shop: self.provider.get(self.acme, shop), "database")
                made = self.fake.newest(domain)
                self.assertNotEqual(made["refresh_token"], old["refresh_token"])
                self.assertEqual(self.shop(shop), "active")
                self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), made["access_token"])
                self.use_up(shop)
                self.provider.get(self.acme, shop)  # the stored refresh token is the new one
                self.assertEqual(self.fake.requests[-1][1]["refresh_token"], made["refresh_token"])

    def test_lost_answer_to_a_code_needs_a_new_authorization(self) -> None:
        """The documented limit: the code works once, and the new pair has retired the old one."""
        shop = self.connected()
        self.fake.faults = ["lost"]
        code = self.fake.new_code(DOMAIN)
        self.fails(TemporaryError, lambda: self.provider.authorize_with_code(self.acme, shop, code))
        self.use_up(shop)
        self.fails(AccessError, lambda: self.provider.get(self.acme, shop))
        self.assertEqual(self.shop(shop), "authorize_again")


class RevokedTest(TokenTest):
    """Done when: a revoked grant is reported as 'authorize again', not retried for ever."""

    def test_revoked_grant_stops_the_shop_after_one_request(self) -> None:
        shop = self.connected()
        self.fake.store(DOMAIN).installed = False
        self.use_up(shop)
        for _ in range(3):
            self.fails(AccessError, lambda: self.provider.get(self.acme, shop))
        self.assertEqual(self.shop(shop), "authorize_again")
        self.assertEqual(self.fake.grants(), ["refresh_token"])
        self.assertIn(f"shop {shop}: the authorization is no longer valid", self.log.getvalue())

    def test_app_that_is_no_longer_installed_in_an_own_store(self) -> None:
        for name, text in (
            ("app_not_installed", b"Oauth error app_not_installed: The application is not installed on this shop."),
            ("shop_not_permitted", b'{"error":"shop_not_permitted"}'),
        ):
            shop = self.add_shopify(name.replace("_", "-"))
            self.fake.faults = [(400, text)]
            self.fails(AccessError, lambda shop=shop: self.provider.get(self.acme, shop))
            self.assertEqual(self.shop(shop), "authorize_again")

    def test_fault_of_the_app_does_not_stop_the_shop(self) -> None:
        """A wrong client secret hits every shop. A person repairs it once, without new authorizations."""
        own, other = self.add_shopify("acme-own"), self.connected()
        self.use_up(other)
        faults = [
            (401, b'{"error":"invalid_client"}'),
            (401, b"no json"),
            (403, b'{"error":"invalid_grant"}'),
            (400, b'{"error":"invalid_grant"}'),
            (400, b"Oauth error application_cannot_be_found: Could not find Shopify API application"),
            (404, b""),
            (302, b""),
        ]
        for shop in (own, other):
            for fault in faults:
                with self.subTest(fault=fault):
                    self.fake.faults = [fault]
                    self.fails(SetupError, lambda shop=shop: self.provider.get(self.acme, shop), str(fault[0]))
                    self.assertEqual(self.shop(shop), "active")

    def test_missing_client_secret_in_the_environment(self) -> None:
        shop = self.add_shopify()
        provider = tokens.TokenProvider(self.box, None, self.fake.http(), dbname=self.dbname)
        self.fails(SetupError, lambda: provider.get(self.acme, shop), "not set")
        self.assertEqual(self.shop(shop), "active")

    def test_new_authorization_is_the_way_back(self) -> None:
        shop = self.connected()
        self.as_tenant(self.acme, "update shop set status = 'authorize_again'")
        status = self.provider.authorize_with_code(self.acme, shop, self.fake.new_code(DOMAIN))
        self.assertEqual((status, self.shop(shop, "status, authorization_number")), ("active", ("active", 2)))
        self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), self.fake.newest(DOMAIN)["access_token"])

    def test_paused_shop_stays_paused(self) -> None:
        woo = self.add_shop(self.acme, "woo")
        shop, own = self.connected(), self.add_shopify("acme-own")
        self.as_tenant(self.acme, "update shop set status = 'paused'")
        code = self.fake.new_code(DOMAIN)
        self.assertEqual(self.provider.authorize_with_code(self.acme, shop, code), "paused")
        self.assertEqual(self.provider.authorize_own_store(self.acme, own), "paused")
        self.assertEqual(self.provider.authorize_woocommerce(self.acme, woo, Secret("k"), Secret("s")), "paused")
        self.as_tenant(self.acme, "update shop set status = 'active'")
        self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), self.fake.newest(DOMAIN)["access_token"])

    def test_shop_that_is_paused_during_a_refused_refresh_stays_paused(self) -> None:
        shop = self.connected()
        self.use_up(shop)

        def pause(handler) -> None:
            with self.connect() as other, db.tenant_transaction(other, self.acme):
                other.execute("update shop set status = 'paused'")
            send(handler, 401, b'{"error":"invalid_grant"}')

        self.fake.faults = [pause]
        self.fails(AccessError, lambda: self.provider.get(self.acme, shop))
        self.assertEqual(self.shop(shop), "paused")

    def test_missing_scope_is_refused(self) -> None:
        """The new token has retired the old pair, so the shop cannot go on with it either."""
        shop, own = self.connected(), self.add_shopify("acme-own")
        before = self.rows()
        self.fake.scopes = "read_orders,read_products"
        code = self.fake.new_code(DOMAIN)
        self.fails(SetupError, lambda: self.provider.authorize_with_code(self.acme, shop, code), "read_inventory")
        self.assertEqual(self.shop(shop, "status, authorization_number"), ("authorize_again", 1))
        self.fails(SetupError, lambda: self.provider.authorize_own_store(self.acme, own), "read_inventory")
        self.assertEqual(self.shop(own), "active")
        self.assertEqual(self.rows(), before)

    def test_wrong_platform_is_refused(self) -> None:
        shop, woo = self.add_shopify(), self.add_shop(self.acme, "woo")
        self.fails(SetupError, lambda: self.provider.authorize_own_store(self.acme, woo), "not a Shopify")
        pair = (Secret("k"), Secret("s"))
        self.fails(SetupError, lambda: self.provider.authorize_woocommerce(self.acme, shop, *pair), "not a Woo")
        self.assertEqual(self.rows(), [])


class RefusedTokenTest(TokenTest):
    def test_refused_token_gives_one_new_token_and_then_the_end(self) -> None:
        for shop, grant in ((self.connected(), "refresh_token"), (self.add_shopify("own"), "client_credentials")):
            with self.subTest(grant=grant):
                first = self.provider.get(self.acme, shop)
                self.fake.requests.clear()
                second = self.provider.replace(first)
                self.assertNotEqual(second.secret.reveal(), first.secret.reveal())
                self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), second.secret.reveal())
                self.fails(AccessError, lambda second=second: self.provider.replace(second), "new token too")
                self.assertEqual(self.fake.grants(), [grant])
                self.assertEqual(self.shop(shop), "authorize_again")

    def test_expired_replacement_is_not_a_final_refusal(self) -> None:
        """A caller that keeps a replacement past its normal life gets a 401 that says nothing about the shop."""
        for shop, grant in ((self.connected(), "refresh_token"), (self.add_shopify("own"), "client_credentials")):
            with self.subTest(grant=grant):
                kept = self.provider.replace(self.provider.get(self.acme, shop))
                self.use_up(shop)
                self.fake.requests.clear()
                new = self.provider.replace(kept)
                self.assertNotEqual(new.secret.reveal(), kept.secret.reveal())
                self.assertEqual((self.fake.grants(), self.shop(shop)), ([grant], "active"))
                self.fails(AccessError, lambda new=new: self.provider.replace(new), "new token too")

    def test_refusal_near_the_end_of_the_life_is_final(self) -> None:
        """The margin is for giving a token out. Until the real end a refusal counts."""
        shop = self.connected()
        kept = self.provider.replace(self.provider.get(self.acme, shop))
        self.as_tenant(self.acme, "update shop_credential set expires_at = now() + interval '1 minute'")
        self.fails(AccessError, lambda: self.provider.replace(kept), "new token too")

    def test_refusal_of_a_token_that_was_already_replaced(self) -> None:
        shop = self.connected()
        old = self.provider.get(self.acme, shop)
        self.use_up(shop)
        new = self.provider.get(self.acme, shop)
        self.fake.requests.clear()
        for late in (old, replace(old, replacement=True)):
            self.assertEqual(self.provider.replace(late).secret.reveal(), new.secret.reveal())
        self.assertEqual((self.fake.requests, self.shop(shop)), ([], "active"))

    def test_final_refusal_of_an_old_token_does_not_count_for_a_used_up_one(self) -> None:
        shop = self.connected()
        old = replace(self.provider.get(self.acme, shop), replacement=True)
        self.provider.replace(replace(old, replacement=False))
        # Too near its end to be given out, but not expired.
        self.as_tenant(self.acme, "update shop_credential set expires_at = now() + interval '1 minute'")
        self.assertEqual(self.provider.replace(old).secret.reveal(), self.fake.newest(DOMAIN)["access_token"])
        self.assertEqual((self.fake.grants(), self.shop(shop)), (["refresh_token"] * 2, "active"))

    def test_two_callers_with_the_same_refused_token(self) -> None:
        shop = self.connected()
        old = self.provider.get(self.acme, shop)
        self.fake.delay = 0.3
        found = together(*[lambda: self.provider.replace(old)] * 3)
        self.assertEqual(self.fake.grants(), ["refresh_token"])
        self.assertEqual({one.secret.reveal() for one in found}, {self.fake.newest(DOMAIN)["access_token"]})

    def test_late_refusal_after_a_new_authorization(self) -> None:
        shop = self.connected()
        old = replace(self.provider.get(self.acme, shop), replacement=True)
        self.provider.authorize_with_code(self.acme, shop, self.fake.new_code(DOMAIN))
        self.assertEqual(self.provider.replace(old).secret.reveal(), self.fake.newest(DOMAIN)["access_token"])
        self.assertEqual(self.shop(shop), "active")


class WorkerTest(TokenTest):
    """The provider behind a reader, as the clients of issue #6 will use it."""

    def test_events_wait_for_the_new_authorization_and_go_on(self) -> None:
        shop, provider = self.connected(), self.provider

        class Reader:
            def read(self, request, timeout_seconds):
                provider.get(request.tenant_id, request.shop_id, timeout_seconds)
                return order()

        worker = Worker(Reader(), WorkerSettings(backoff_base=0.001), self.dbname)
        events = [self.add_event(self.acme, shop, f"D{number}") for number in range(3)]
        self.fake.store(DOMAIN).installed = False
        self.use_up(shop)
        self.assertEqual([worker.step() for _ in range(3)], [True, False, False])
        self.assertEqual((self.fake.grants(), self.shop(shop)), (["refresh_token"], "authorize_again"))
        found = self.as_tenant(self.acme, "select status, sum(attempts) from raw_event group by 1")
        self.assertEqual(found, [("pending", 0)])
        provider.authorize_with_code(self.acme, shop, self.fake.new_code(DOMAIN))
        self.assertEqual([worker.step() for _ in events], [True] * 3)
        self.assertEqual(self.as_tenant(self.acme, "select distinct status from raw_event"), [("done",)])


class WooCommerceTest(TokenTest):
    def setUp(self) -> None:
        super().setUp()
        self.woo = self.add_shop(self.acme, "woo")
        self.pair = Secret(f"ck_{MARK}1"), Secret(f"cs_{MARK}1")

    def test_key_pair_through_the_same_interface(self) -> None:
        self.assertEqual(self.provider.authorize_woocommerce(self.acme, self.woo, *self.pair), "active")
        # It needs no Shopify app.
        found = tokens.TokenProvider(self.box, dbname=self.dbname).get(self.acme, self.woo)
        self.assertEqual((found.key.reveal(), found.secret.reveal()), tuple(part.reveal() for part in self.pair))
        self.assertEqual((found.platform, found.address), ("woocommerce", "https://woo.example.com"))
        self.assertIsNone(self.shop(self.woo, "order_window_days"))
        self.assertNotIn(MARK, repr(found) + str(vars(found)))

    def test_refused_key_stops_the_shop_and_a_new_one_brings_it_back(self) -> None:
        self.provider.authorize_woocommerce(self.acme, self.woo, *self.pair)
        old = self.provider.get(self.acme, self.woo)
        self.fails(AccessError, lambda: self.provider.replace(old), "consumer key")
        self.assertEqual(self.shop(self.woo), "authorize_again")
        self.provider.authorize_woocommerce(self.acme, self.woo, self.pair[0], Secret(f"cs_{MARK}2"))
        self.assertEqual(self.provider.replace(old).secret.reveal(), f"cs_{MARK}2")
        self.assertEqual(self.shop(self.woo), "active")

    def test_address_without_tls_is_refused(self) -> None:
        self.provider.authorize_woocommerce(self.acme, self.woo, *self.pair)
        self.as_tenant(self.acme, "update shop set base_url = 'http://woo.example.com'")
        self.fails(SetupError, lambda: self.provider.get(self.acme, self.woo), "https")

    def test_pair_and_webhook_secret_are_saved_together(self) -> None:
        with mock.patch.object(credentials, "store_webhook_secret", side_effect=db.psycopg.OperationalError):
            self.fails(
                TemporaryError,
                lambda: self.provider.authorize_woocommerce(self.acme, self.woo, *self.pair, Secret("w")),
            )
        self.assertEqual((self.rows(), self.shop(self.woo, "access_grant")), ([], None))
        self.provider.authorize_woocommerce(self.acme, self.woo, *self.pair, Secret("w"))
        self.assertEqual([kind for _, kind, *_ in self.rows()], ["webhook_secret", "woocommerce_key"])


class AtRestTest(TokenTest):
    def test_nothing_is_stored_in_plain_text(self) -> None:
        self.connected()
        ((_, kind, key_id, ciphertext),) = self.rows()
        self.assertEqual((kind, key_id), ("shopify_token", self.box.key_id))
        plain = [ciphertext, base64.urlsafe_b64decode(ciphertext)]
        for value in self.fake.newest(DOMAIN).values():
            for text in plain:
                self.assertNotIn(str(value).encode(), text)

    def test_token_copied_to_another_shop_is_refused(self) -> None:
        """Done when: a token copied to the row of another shop is refused."""
        first, second = self.connected("acme"), self.connected("acme-two")
        example = self.add_tenant("example-co")
        third = self.add_shopify("example", "authorization_code", example)
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute(
                """
                update shop_credential c set ciphertext = o.ciphertext from shop_credential o
                where c.shop_id = %s and o.shop_id = %s
                """,
                (second, first),
            )
            admin.execute(
                """
                insert into shop_credential (tenant_id, shop_id, kind, ciphertext, key_id, expires_at)
                select %s, %s, kind, ciphertext, key_id, expires_at from shop_credential where shop_id = %s
                """,
                (example, third, first),
            )
        for until in ("+ interval '1 hour'", "- interval '1 minute'"):
            with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
                admin.execute(f"update shop_credential set expires_at = now() {until}")
            for tenant, shop in ((self.acme, second), (example, third)):
                with self.subTest(until=until, shop=shop):
                    self.fails(SetupError, lambda tenant=tenant, shop=shop: self.provider.get(tenant, shop), "decrypt")
        self.assertEqual((self.fake.requests, self.shop(second)), ([], "active"))
        self.assertIn(f"shop {second}: the stored credential cannot be used", self.log.getvalue())
        self.provider.authorize_with_code(self.acme, second, self.fake.new_code("acme-two.myshopify.com"))
        self.provider.get(self.acme, second)

    def test_kinds_of_one_shop_cannot_be_swapped(self) -> None:
        woo = self.add_shop(self.acme, "woo")
        self.provider.authorize_woocommerce(self.acme, woo, Secret("k"), Secret("s"), Secret("hook"))
        swap = """
            update shop_credential c set ciphertext = o.ciphertext from shop_credential o
            where c.shop_id = o.shop_id and c.kind <> o.kind
        """
        self.as_tenant(self.acme, swap)
        self.fails(SetupError, lambda: self.provider.get(self.acme, woo), "decrypt")
        with db.tenant_transaction(self.app, self.acme):
            self.assertEqual(credentials.webhook_secrets(self.app, self.box, self.acme, woo), [])
        self.assertEqual(self.log.getvalue().count("encrypted as another kind"), 2)
        self.as_tenant(self.acme, swap)
        self.assertEqual(self.provider.get(self.acme, woo).secret.reveal(), "s")

    def test_wrong_key_list_stops_no_shop(self) -> None:
        shop = self.connected()
        self.fails(SetupError, lambda: self.new_provider(SecretBox([new_key()])).get(self.acme, shop), "decrypt")
        self.assertEqual((self.fake.requests, self.shop(shop)), ([], "active"))

    def test_content_of_another_kind_is_refused(self) -> None:
        shop = self.connected()
        with db.tenant_transaction(self.app, self.acme):
            credentials.store(self.app, self.box, self.acme, shop, credentials.SHOPIFY_TOKEN, Secret(f"{MARK} webhook"))
        self.fails(SetupError, lambda: self.provider.get(self.acme, shop), "expected parts")


class SecrecyTest(TokenTest):
    """Done when: no token or secret appears in a log line or an error. `TokenTest` checks this in every test."""

    def test_text_forms_are_masked(self) -> None:
        shop = self.connected()
        credential = self.provider.get(self.acme, shop)
        self.assertNotIn(MARK, f"{credential} {credential!r} {self.fake.app} {self.provider}")
        self.assertIn(MARK, credential.secret.reveal())

    def test_the_search_finds_a_secret(self) -> None:
        """The check itself: with a value in a log line or a local variable it must fail."""

        def leaks_in_a_local():
            token = f"{MARK}-access"  # noqa: F841
            raise SetupError("fixed text")

        with self.assertRaises(AssertionError):
            self.fails(SetupError, leaks_in_a_local)
        logging.getLogger("commerce_connector.test").debug("token %s", f"{MARK}-access")
        with self.assertRaises(AssertionError):
            self.check_log()
        self.log.truncate(0)

    def test_every_kind_of_failure(self) -> None:
        def unexpected(*_: object) -> None:
            raise RuntimeError(f"{MARK} from a library")

        for fault in ("cut", "lost", 200, 302, 400, 401, 403, 429, 500):
            shop = self.connected(f"acme-{fault}")
            self.use_up(shop)
            self.fake.faults = [fault]
            with self.subTest(fault=fault), self.assertRaises(tokens.ReadError) as caught:
                self.provider.get(self.acme, shop)
            self.assertNotIn(MARK, str(caught.exception) + repr(caught.exception))
        shop = self.connected("acme-dial")
        self.use_up(shop)
        self.provider.http = platform_http.PlatformHttp(dial=unexpected)
        self.fails(TemporaryError, lambda: self.provider.get(self.acme, shop), "RuntimeError")


class CredentialTest(TestCase):
    def test_no_field_of_a_credential_is_plain(self) -> None:
        for name, kind in tokens.Credential.__annotations__.items():
            if re.search("secret|key|token", name):
                self.assertIn(kind, (Secret, Secret | None))
        self.assertIn("Secret(****)", repr(ShopifyApp("id", (Secret("x"),))))
        self.assertIn("Secret(****)", repr(tokens.Credential(uuid4(), uuid4(), "shopify", "https://x", Secret("x"))))
