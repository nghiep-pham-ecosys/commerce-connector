"""The command that connects a shop, against a real Postgres and the fake Shopify."""

import io
import os
import select
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from commerce_connector import connect, credentials, db, intake, tokens
from commerce_connector.connect import (
    CONSUMER_KEY_VARIABLE,
    CONSUMER_SECRET_VARIABLE,
    WEBHOOK_SECRET_VARIABLE,
    ConnectError,
)
from commerce_connector.credentials import SHOPIFY_SECRET_VARIABLE
from commerce_connector.reader import AccessError, SetupError
from commerce_connector.secret_box import KEYS_VARIABLE
from commerce_connector.shopify_oauth import CLIENT_ID_VARIABLE, CallbackError
from fake_shopify import MARK, SCOPES
from test_shopify_oauth import sign
from token_support import TokenTest

DOMAIN = "acme.myshopify.com"
REDIRECT = "https://connector.example.com/callback"
SHOP = "platform, base_url, shop_key, status, access_grant, authorization_number, order_window_days"


def never(prompt: str) -> str:
    raise AssertionError(f"asked for {prompt}")


class OwnStoreTest(TokenTest):
    def test_new_tenant_and_new_shop(self) -> None:
        tenant, shop, status = connect.connect_own_store(self.provider, "ACME.myshopify.com", new_tenant="example-co")
        self.assertEqual(status, "active")
        found = self.as_tenant(tenant, f"select {SHOP} from shop where id = %s", (shop,))
        address = f"https://{DOMAIN}"
        self.assertEqual(found, [("shopify", address, DOMAIN, "active", "client_credentials", 1, 60)])
        self.assertEqual(self.as_tenant(tenant, "select label from tenant"), [("example-co",)])
        self.provider.get(tenant, shop)
        self.assertEqual(self.fake.grants(), ["client_credentials"])

    def test_window_is_open_with_the_order_history_scope(self) -> None:
        self.fake.scopes = f"{SCOPES},read_all_orders"
        _, shop, _ = connect.connect_own_store(self.provider, DOMAIN, tenant_id=self.acme)
        self.assertIsNone(self.shop(shop, "order_window_days"))
        self.fake.scopes = SCOPES
        connect.connect_own_store(self.provider, DOMAIN, tenant_id=self.acme)
        self.assertEqual(self.shop(shop, "order_window_days"), 60)
        self.fake.scopes = f"{SCOPES},read_all_orders"
        connect.connect_own_store(self.provider, DOMAIN, tenant_id=self.acme)
        self.assertIsNone(self.shop(shop, "order_window_days"))

    def test_failure_leaves_a_shop_that_waits_and_can_be_connected_later(self) -> None:
        self.fake.store(DOMAIN).installed = False
        self.fails(AccessError, lambda: connect.connect_own_store(self.provider, DOMAIN, tenant_id=self.acme))
        ((shop, status),) = self.as_tenant(self.acme, "select id, status from shop")
        self.assertEqual(status, "authorize_again")
        self.assertIn(f"tenant {self.acme}, shop {shop}", self.log.getvalue())
        self.fake.store(DOMAIN).installed = True
        again = connect.connect_own_store(self.provider, DOMAIN, tenant_id=self.acme)
        self.assertEqual(again, (self.acme, shop, "active"))

    def test_wrong_name_and_wrong_tenant(self) -> None:
        def connect_shop(name: str = DOMAIN, **owner):
            return connect.connect_own_store(self.provider, name, **owner)

        self.fails(SetupError, lambda: connect_shop("example.com", tenant_id=self.acme))
        self.fails(ConnectError, lambda: connect_shop(tenant_id=uuid4()), "no tenant")
        connect_shop(tenant_id=self.acme)
        self.fake.requests.clear()
        self.fails(ConnectError, lambda: connect_shop(new_tenant="second"), "another tenant")
        self.assertEqual(self.fake.requests, [])
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            self.assertEqual(admin.execute("select label from tenant").fetchall(), [("acme",)])


class AuthorizeTest(TokenTest):
    def answer(self, **changes: str):
        """A person in a browser: opens the printed address, approves, and pastes the address of the callback."""
        shown = []

        def ask(_: str) -> str:
            query = parse_qs(urlsplit(shown[-1].split("\n")[-1]).query)
            values = {
                "code": self.fake.new_code(DOMAIN).reveal(),
                "shop": DOMAIN,
                "state": query["state"][0],
                "timestamp": "1767225600",
            } | changes
            values["hmac"] = sign(values, self.fake.app.secrets[0].reveal())
            return f"{query['redirect_uri'][0]}?{urlencode(values)}"

        return ask, shown.append

    def connect(self, ask=None, say=None):
        if ask is None:
            return super().connect()
        return connect.connect_with_code(
            self.provider, self.fake.app, DOMAIN, REDIRECT, ask, say, tenant_id=self.acme, new_tenant=None
        )

    def test_connect_and_again(self) -> None:
        tenant, shop, status = self.connect(*self.answer())
        self.assertEqual((tenant, status), (self.acme, "active"))
        self.assertEqual(self.shop(shop, "access_grant, order_window_days"), ("authorization_code", 60))
        self.assertEqual(self.fake.requests[0][1]["expiring"], "1")
        self.as_tenant(self.acme, "update shop set status = 'authorize_again'")
        self.assertEqual(self.connect(*self.answer()), (self.acme, shop, "active"))
        self.assertEqual(self.shop(shop, "authorization_number"), 2)
        self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), self.fake.newest(DOMAIN)["access_token"])

    def test_bad_callback_sends_nothing_and_stores_nothing(self) -> None:
        for changes in ({"state": "old"}, {"shop": "example-co.myshopify.com"}, {"code": ""}):
            self.fails(CallbackError, lambda changes=changes: self.connect(*self.answer(**changes)))
        self.fails(CallbackError, lambda: self.connect(lambda _: "", lambda _: None))
        self.assertEqual((self.fake.requests, self.as_tenant(self.acme, "select id from shop")), ([], []))

    def test_every_run_has_its_own_state(self) -> None:
        shown: list[str] = []
        for _ in range(2):
            self.fails(CallbackError, lambda: self.connect(lambda _: "", shown.append))
        states = {parse_qs(urlsplit(text.split("\n")[-1]).query)["state"][0] for text in shown}
        self.assertEqual(len(states), 2)
        self.assertGreaterEqual(min(map(len, states)), 32)


class WooCommerceTest(TokenTest):
    URL = "https://Shop.Example.com:443/store/"

    def connect_woo(self, *answers: str, url: str = URL, **owner):
        ask = mock.Mock(side_effect=answers)
        return connect.connect_woocommerce(self.provider, url, ask, **(owner or {"tenant_id": self.acme}))

    def test_connect_then_new_keys(self) -> None:
        tenant, shop, status, key = self.connect_woo(f"ck_{MARK}1", f" cs_{MARK}1 ", f"{MARK}hook")
        self.assertEqual((tenant, status), (self.acme, "active"))
        self.assertRegex(key, f"^{intake.WOOCOMMERCE_KEY.pattern}$")
        self.assertGreaterEqual(len(key), 40)
        address = "https://shop.example.com/store"
        self.assertEqual(self.shop(shop, SHOP), ("woocommerce", address, key, "active", "key_pair", 1, None))
        self.assertEqual(self.connect_woo(f"ck_{MARK}2", f"cs_{MARK}2", ""), (tenant, shop, "active", key))
        found = self.provider.get(self.acme, shop)
        self.assertEqual((found.key.reveal(), found.secret.reveal()), (f"ck_{MARK}2", f"cs_{MARK}2"))
        with db.tenant_transaction(self.app, self.acme):
            (hook,) = credentials.webhook_secrets(self.app, self.box, self.acme, shop)
        self.assertEqual(hook.reveal(), f"{MARK}hook", "an empty answer keeps the stored webhook secret")

    def test_secrets_from_the_environment(self) -> None:
        values = {
            CONSUMER_KEY_VARIABLE: f"ck_{MARK}",
            CONSUMER_SECRET_VARIABLE: f"cs_{MARK}",
            WEBHOOK_SECRET_VARIABLE: f"{MARK}",
        }
        with mock.patch.dict(os.environ, values):
            _, shop, *_ = connect.connect_woocommerce(self.provider, self.URL, never, tenant_id=self.acme)
        self.assertEqual(self.provider.get(self.acme, shop).key.reveal(), f"ck_{MARK}")

    def test_swapped_or_missing_keys_are_refused(self) -> None:
        for answers in ((f"cs_{MARK}", f"ck_{MARK}"), ("", ""), (f"ck_{MARK}", ""), (f"ck_{MARK}", f"cs_{MARK} x")):
            with self.assertRaisesRegex(ConnectError, "must start with") as caught:
                self.connect_woo(*answers, "")
            self.assertNotIn(MARK, str(caught.exception))
        self.assertEqual(self.as_tenant(self.acme, "select id from shop"), [])

    def test_addresses(self) -> None:
        good = {
            "https://shop.example.com": "https://shop.example.com",
            "HTTPS://SHOP.example.com/": "https://shop.example.com",
            "https://shop.example.com:8443/a/b//": "https://shop.example.com:8443/a/b",
        }
        for url, address in good.items():
            self.assertEqual(connect.woocommerce_address(url), address)
        for url in (
            "http://shop.example.com",
            "shop.example.com",
            f"https://{MARK}:{MARK}@shop.example.com",
            f"https://shop.example.com?consumer_key={MARK}",
            "https://shop.example.com#x",
            "https://",
            "https://shop.example.com/a b",
            "https://shop.example.com:99999",
            "https://[x",
            "https://söhne.example.com",
        ):
            with self.subTest(url=url), self.assertRaises(ConnectError) as caught:
                connect.woocommerce_address(url)
            self.assertNotIn(MARK, str(caught.exception))


class CommandTest(TokenTest):
    def environment(self) -> dict[str, str]:
        return {
            KEYS_VARIABLE: self.key.reveal(),
            CLIENT_ID_VARIABLE: self.fake.app.client_id,
            SHOPIFY_SECRET_VARIABLE: self.fake.app.secrets[0].reveal(),
            "CONNECTOR_DB_NAME": self.dbname,
        }

    def run_command(self, *arguments: str, **changes: str) -> tuple[str, object]:
        output, code = io.StringIO(), None
        real = tokens.TokenProvider

        def provider(box, app=None):
            return real(box, app, self.fake.http())

        with (
            mock.patch.dict(os.environ, self.environment() | changes),
            mock.patch.object(sys, "argv", ["connect", *arguments]),
            mock.patch.object(connect, "TokenProvider", provider),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            try:
                connect.main()
            except SystemExit as end:
                code = end.code
        self.assertNotIn(MARK, f"{output.getvalue()} {code}")
        return output.getvalue(), code

    def test_own_store(self) -> None:
        output, code = self.run_command("own-store", "--new-tenant", "example-co", "--shop", DOMAIN)
        self.assertRegex(output, r"tenant [0-9a-f-]{36}\nshop [0-9a-f-]{36}: active")
        self.assertIsNone(code)

    def test_paused_shop_is_named(self) -> None:
        self.add_shopify()
        self.as_tenant(self.acme, "update shop set status = 'paused'")
        output, _ = self.run_command("own-store", "--tenant", str(self.acme), "--shop", DOMAIN)
        self.assertRegex(output, "stays paused")

    def test_refusals_say_why(self) -> None:
        tenant = ("--tenant", str(self.acme))
        own = ("own-store", *tenant, "--shop", DOMAIN)
        cases = [
            (own, {SHOPIFY_SECRET_VARIABLE: ""}, SHOPIFY_SECRET_VARIABLE),
            (own, {SHOPIFY_SECRET_VARIABLE: f"{MARK}-wrong"}, "status 403"),
            (own, {KEYS_VARIABLE: ""}, KEYS_VARIABLE),
            (("own-store", *tenant, "--shop", "example.com"), {}, "myshopify.com"),
            (("own-store", "--new-tenant", "Example Co", "--shop", DOMAIN), {}, "2"),
            (("own-store", "--shop", DOMAIN), {}, "2"),
            (own, {"CONNECTOR_DB_NAME": "does_not_exist"}, "Database error"),
        ]
        for arguments, changes, text in cases:
            with self.subTest(text=text):
                self.assertRegex(str(self.run_command(*arguments, **changes)[1]), text)

    def test_no_terminal_means_no_question(self) -> None:
        command = [sys.executable, "-m", "commerce_connector.connect", "woocommerce"]
        done = subprocess.run(
            [*command, "--tenant", str(self.acme), "--url", "https://shop.example.com"],
            input=f"ck_{MARK}\n",
            capture_output=True,
            text=True,
            env=os.environ | self.environment(),
            timeout=30,
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("no terminal", done.stderr)

    def test_typed_secrets_are_not_shown(self) -> None:
        """A real terminal: what is typed must not come back."""
        command = [sys.executable, "-m", "commerce_connector.connect", "woocommerce"]
        arguments = [*command, "--tenant", str(self.acme), "--url", "https://shop.example.com"]
        terminal, inside = os.openpty()
        self.addCleanup(os.close, terminal)
        child = subprocess.Popen(
            arguments,
            stdin=inside,
            stdout=inside,
            stderr=inside,
            env=os.environ | self.environment(),
            start_new_session=True,  # otherwise getpass would ask on the terminal of the person who runs the tests
        )
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        os.close(inside)
        shown = b""
        for prompt, answer in ((b"Consumer key", "ck_"), (b"Consumer secret", "cs_"), (b"Webhook secret", "")):
            end = time.monotonic() + 20
            while prompt not in shown or not shown.rstrip().endswith(b":"):
                self.assertLess(time.monotonic(), end)
                if select.select([terminal], [], [], 0.1)[0]:
                    shown += os.read(terminal, 1024)
            os.write(terminal, f"{answer}{MARK}\n".encode())
        try:
            while part := os.read(terminal, 1024):
                shown += part
        except OSError:
            pass  # the end of a terminal
        self.assertEqual(child.wait(10), 0, shown)
        self.assertIn(b": active", shown)
        self.assertNotIn(MARK.encode(), shown)
        ((shop,),) = self.as_tenant(self.acme, "select id from shop")
        self.assertEqual(self.provider.get(self.acme, shop).secret.reveal(), f"cs_{MARK}")

    def test_unusual_secret(self) -> None:
        with mock.patch.dict(os.environ, {CONSUMER_KEY_VARIABLE: os.fsdecode(f"ck_{MARK}".encode() + b"\xff")}):
            self.fails(
                ConnectError,
                lambda: connect.connect_woocommerce(self.provider, "https://a.example.com", never, tenant_id=self.acme),
                CONSUMER_KEY_VARIABLE,
            )
        self.assertEqual(self.as_tenant(self.acme, "select id from shop"), [])

    def test_unusual_redirect_address(self) -> None:
        shop = ("authorize", "--tenant", str(self.acme), "--shop", DOMAIN)
        output, code = self.run_command(*shop, "--redirect-uri", os.fsdecode(b"https://\xff"))
        self.assertEqual(code, 2)
        self.assertIn("not valid UTF-8", output)
