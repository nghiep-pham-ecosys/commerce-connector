"""The authorization address and the check of the callback. No database and no network."""

import hashlib
import hmac
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

from commerce_connector import db, shopify_oauth
from commerce_connector.credentials import SHOPIFY_PREVIOUS_SECRET_VARIABLE, SHOPIFY_SECRET_VARIABLE
from commerce_connector.reader import SetupError
from commerce_connector.secret_box import Secret
from commerce_connector.shopify_oauth import CLIENT_ID_VARIABLE, CallbackError, ShopifyApp
from leaks import MARK, error_of

SHOP = "acme.myshopify.com"
APP = ShopifyApp("client", (Secret("MARKER-new"), Secret("MARKER-old")))
STATE = Secret("MARKER-state")


def sign(values: dict[str, str], secret: str = "MARKER-new") -> str:
    message = "&".join(f"{name}={values[name]}" for name in sorted(values))
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def callback(secret: str = "MARKER-new", signature: str | None = None, **changes: str | None) -> Secret:
    values = {"code": "MARKER-code", "shop": SHOP, "state": "MARKER-state", "timestamp": "1767225600"} | changes
    values = {name: value for name, value in values.items() if value is not None}
    values["hmac"] = sign(values, secret) if signature is None else signature
    return Secret(f"https://connector.example.com/callback?{urlencode(values)}")


class ShopNameTest(unittest.TestCase):
    def test_names(self) -> None:
        for name in (SHOP, "a.myshopify.com", "1-2.myshopify.com", "ACME.myshopify.com"):
            self.assertEqual(shopify_oauth.check_domain(name), name.lower())
        for name in (
            "acme.myshopify.com.example.com",
            "acme.myshopify.com\n",
            "acme.myshopify.com/",
            "acme.myshopify.com:443",
            "acme.myshopify.com?x=",
            "example.com#acme.myshopify.com",
            "user@acme.myshopify.com",
            "a.b.myshopify.com",
            "-acme.myshopify.com",
            "acmeXmyshopify.com",
            "äcme.myshopify.com",
            ".myshopify.com",
            "myshopify.com",
            "https://acme.myshopify.com",
            "",
        ):
            with self.subTest(name=name), self.assertRaises(SetupError):
                shopify_oauth.check_domain(name)


class AuthorizationAddressTest(unittest.TestCase):
    def test_parameters(self) -> None:
        redirect = "https://x.example/cb?a=1&b"
        found = urlsplit(shopify_oauth.authorization_address(APP, "Acme.myshopify.com", redirect, STATE))
        self.assertEqual(found[:3], ("https", SHOP, "/admin/oauth/authorize"))
        self.assertEqual(
            parse_qs(found.query),
            {
                "client_id": ["client"],
                "scope": ["read_orders,read_products,read_inventory"],
                "redirect_uri": ["https://x.example/cb?a=1&b"],
                "state": ["MARKER-state"],
            },
        )
        self.assertNotIn("write_", found.query)


class CallbackTest(unittest.TestCase):
    def refused(self, address: Secret, text: str) -> None:
        error, shown = error_of(lambda: shopify_oauth.code_from_callback(APP, SHOP, STATE, address))
        self.assertIs(type(error), CallbackError, shown)
        self.assertRegex(str(error), text)
        self.assertNotIn(MARK, shown)

    def test_good_callback(self) -> None:
        for address in (
            callback(),
            callback("MARKER-old"),  # the client secret is being rotated
            callback(shop="ACME.myshopify.com"),
            callback(host="a b/ü=&", empty=""),  # unknown parameters are signed too
        ):
            self.assertEqual(shopify_oauth.code_from_callback(APP, SHOP, STATE, address).reveal(), "MARKER-code")

    def test_the_signature_of_the_documentation_text(self) -> None:
        """Written out by hand: sorted, joined with '&', hex."""
        message = b"code=MARKER-code&shop=acme.myshopify.com&state=MARKER-state&timestamp=1767225600"
        signature = hmac.new(b"MARKER-new", message, hashlib.sha256).hexdigest()
        self.assertEqual(
            shopify_oauth.code_from_callback(APP, SHOP, STATE, callback(signature=signature)).reveal(), "MARKER-code"
        )

    def test_state(self) -> None:
        for state in ("another", "", None):
            self.refused(callback(state=state), "state")

    def test_signature(self) -> None:
        self.refused(callback("another secret"), "signature")
        self.refused(callback(signature=""), "signature")
        self.refused(callback(signature="ü"), "signature")
        good = callback().reveal()
        self.refused(Secret(good.replace("MARKER-code", "MARKER-other")), "signature")
        self.refused(Secret(good + "&more=1"), "signature")
        self.refused(Secret(good.split("&hmac=")[0]), "signature")

    def test_shop(self) -> None:
        for shop in ("example-co.myshopify.com", "acme.myshopify.com.example.com", f"{SHOP}\n", None):
            self.refused(callback(shop=shop), "another shop")

    def test_code(self) -> None:
        for code in (None, ""):
            self.refused(callback(code=code), "no authorization code")

    def test_other_text(self) -> None:
        self.refused(Secret("-"), "state")
        self.refused(Secret(callback().reveal() + "&state=MARKER-state"), "twice")
        self.refused(Secret("https://[MARKER"), "cannot be read")
        self.refused(Secret(callback().reveal() + "&x=%ff"), "cannot be read")
        # Bytes that are no UTF-8, as Python hides them in a text. In a value and in a name.
        self.refused(Secret(callback().reveal() + "&x=\udcff"), "cannot be read")
        self.refused(Secret(callback().reveal() + "&\udcff=x"), "cannot be read")


class ScopeTest(unittest.TestCase):
    def test_write_scope_includes_the_read_scope(self) -> None:
        missing = shopify_oauth.missing_scopes
        self.assertEqual(missing({"read_orders", "read_products", "read_inventory"}), [])
        self.assertEqual(missing({"write_orders", "read_products", "write_inventory"}), [])
        self.assertEqual(missing({"read_all_orders", "read_products"}), ["read_orders", "read_inventory"])


class ShopifyAppTest(unittest.TestCase):
    def test_from_the_environment(self) -> None:
        good = {CLIENT_ID_VARIABLE: "abc", SHOPIFY_SECRET_VARIABLE: "new", SHOPIFY_PREVIOUS_SECRET_VARIABLE: "old"}
        with mock.patch.dict(os.environ, good):
            app = ShopifyApp.from_environment()
        self.assertEqual((app.client_id, [one.reveal() for one in app.secrets]), ("abc", ["new", "old"]))
        for name, value in ((CLIENT_ID_VARIABLE, ""), (CLIENT_ID_VARIABLE, "MARKER 1"), (SHOPIFY_SECRET_VARIABLE, "")):
            with mock.patch.dict(os.environ, good | {SHOPIFY_PREVIOUS_SECRET_VARIABLE: "", name: value}):
                self.refused(name)

    def refused(self, text: str) -> None:
        error, shown = error_of(ShopifyApp.from_environment)
        self.assertIs(type(error), db.SettingsError, shown)
        self.assertRegex(str(error), text)
        self.assertNotIn(MARK, shown)

    def test_no_error_shows_a_secret_in_a_traceback(self) -> None:
        good = {CLIENT_ID_VARIABLE: "abc", SHOPIFY_SECRET_VARIABLE: f"{MARK}1", SHOPIFY_PREVIOUS_SECRET_VARIABLE: ""}
        undecodable = os.fsdecode(MARK.encode() + b"\xff")
        for changes, text in (
            ({SHOPIFY_SECRET_VARIABLE: f"{MARK}1\n"}, "white space"),
            ({SHOPIFY_PREVIOUS_SECRET_VARIABLE: f" {MARK}2"}, "white space"),
            ({SHOPIFY_SECRET_VARIABLE: undecodable}, "UTF-8"),
            ({SHOPIFY_PREVIOUS_SECRET_VARIABLE: undecodable}, "UTF-8"),
            ({SHOPIFY_SECRET_VARIABLE: "", SHOPIFY_PREVIOUS_SECRET_VARIABLE: f"{MARK}2"}, "is not"),
            ({CLIENT_ID_VARIABLE: f"{MARK} typed here by mistake"}, CLIENT_ID_VARIABLE),
        ):
            with self.subTest(text=text), mock.patch.dict(os.environ, good | changes):
                self.refused(text)

    def test_other_settings_do_not_show_a_value(self) -> None:
        undecodable = os.fsdecode(MARK.encode() + b"\xff")
        for name, value, act in (
            ("CONNECTOR_DB_APP_PASSWORD", undecodable, lambda: db.password(db.APP_ROLE)),
            ("CONNECTOR_DB_PORT", MARK, db.port),
        ):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: value}):
                error, shown = error_of(act)
                self.assertIs(type(error), db.SettingsError)
                self.assertNotIn(MARK, shown)


if __name__ == "__main__":
    unittest.main()
