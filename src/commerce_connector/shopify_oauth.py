"""The OAuth steps of Shopify: the authorization address, the check of the callback, the token requests.

Facts, read on 2026-12-28:
https://shopify.dev/docs/apps/build/authentication-authorization/authenticate-standalone-apps
https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens
https://shopify.dev/docs/apps/build/authentication-authorization/implement-token-exchange (refresh and its errors)
https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant
"""

import hashlib
import hmac
import json
import re
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit

from commerce_connector import db
from commerce_connector.credentials import SHOPIFY_SECRET_VARIABLE, shopify_secrets_from_environment
from commerce_connector.platform_http import Answer, NoAnswer, PlatformHttp
from commerce_connector.reader import AccessError, SetupError, TemporaryError, ThrottledError
from commerce_connector.secret_box import Secret

CLIENT_ID_VARIABLE = "CONNECTOR_SHOPIFY_CLIENT_ID"
# Used with fullmatch(), which also refuses a line end after the name.
SHOP_DOMAIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9\-]*\.myshopify\.com")
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")

# What the connector reads. It never asks for a write scope.
NEEDED_SCOPES = ("read_orders", "read_products", "read_inventory")
ALL_ORDERS_SCOPE = "read_all_orders"
# Without that scope: https://shopify.dev/docs/api/usage/access-scopes#orders-permissions
DEFAULT_ORDER_WINDOW_DAYS = 60

# The documented errors of the client credentials grant that mean "this shop does not let the app in". The
# page shows them as text, without a status or a format, so they are searched for in the whole answer.
SHOP_REFUSES = re.compile(rb"\b(app_not_installed|shop_not_permitted)\b")
MAX_LIFE_SECONDS = 366 * 24 * 60 * 60
DEFAULT_THROTTLE_SECONDS = 10


class CallbackError(Exception):
    """The address that the browser came back to cannot be trusted. The message holds no part of it."""


@dataclass(frozen=True)
class ShopifyApp:
    client_id: str
    secrets: tuple[Secret, ...]  # the current one first, then the old one during a rotation

    @classmethod
    def from_environment(cls) -> "ShopifyApp":
        secrets = shopify_secrets_from_environment()
        # No local variable: somebody may have put the secret there.
        if not CLIENT_ID.fullmatch(db.text_setting(CLIENT_ID_VARIABLE)):
            raise db.SettingsError(f"Set {CLIENT_ID_VARIABLE} to the client id of the Shopify app.")
        if not secrets:
            raise db.SettingsError(f"Set {SHOPIFY_SECRET_VARIABLE} to the client secret of the Shopify app.")
        return cls(db.text_setting(CLIENT_ID_VARIABLE), tuple(secrets))


@dataclass(frozen=True)
class NewToken:
    access_token: Secret
    refresh_token: Secret | None
    expires_in: int  # seconds, counted from the request
    scopes: frozenset[str]


def check_domain(shop: str) -> str:
    """The name of a shop in lower case. Every request goes through this, so a secret goes to no other host."""
    if not SHOP_DOMAIN.fullmatch(shop):
        raise SetupError("the shop address is not of the form <name>.myshopify.com")
    return shop.lower()


def missing_scopes(scopes: Collection[str], needed: Collection[str] = NEEDED_SCOPES) -> list[str]:
    """A write scope includes its read scope, and Shopify may list only the write scope."""
    return [name for name in needed if name not in scopes and name.replace("read_", "write_", 1) not in scopes]


def authorization_address(
    app: ShopifyApp, shop: str, redirect_uri: str, state: Secret, scopes: Collection[str] = NEEDED_SCOPES
) -> str:
    query = {
        "client_id": app.client_id,
        "scope": ",".join(scopes),
        "redirect_uri": redirect_uri,
        "state": state.reveal(),
    }
    return f"https://{check_domain(shop)}/admin/oauth/authorize?{urlencode(query)}"


def code_from_callback(app: ShopifyApp, shop: str, state: Secret, address: Secret) -> Secret:
    """Check everything that Shopify asks to check, and return the authorization code."""
    values, problem = _callback_values(app, shop, state, address)
    if values is None:
        raise CallbackError(problem)
    return values


def _callback_values(app: ShopifyApp, shop: str, state: Secret, address: Secret) -> tuple[Secret | None, str]:
    # Returns the problem instead of raising it, so that no traceback starts where the code is plain text.
    try:
        address.reveal().encode()  # bytes that are no UTF-8 would only fail further down
        pairs = parse_qsl(urlsplit(address.reveal()).query, keep_blank_values=True, errors="strict")
    except ValueError:
        return None, "the address cannot be read"
    if any(count > 1 for count in Counter(name for name, _ in pairs).values()):
        return None, "the address has a parameter twice"
    values = dict(pairs)
    if not hmac.compare_digest(values.get("state", "").encode(), state.reveal().encode()):
        return None, "the state does not belong to this authorization"
    signature = values.pop("hmac", "").encode()
    message = "&".join(f"{name}={value}" for name, value in sorted(values.items())).encode()
    # Signed requests can use either client secret during a rotation. Hex is in the official sample only:
    # the text of the page does not name the encoding.
    if not any(
        hmac.compare_digest(hmac.new(secret.reveal().encode(), message, hashlib.sha256).hexdigest().encode(), signature)
        for secret in app.secrets
    ):
        return None, "the signature is wrong"
    name = values.get("shop", "")
    if not SHOP_DOMAIN.fullmatch(name) or name.lower() != shop.lower():
        return None, "the address is for another shop"
    if not values.get("code"):
        return None, "there is no authorization code, perhaps the access was denied"
    return Secret(values["code"]), ""


def first_token(http: PlatformHttp, app: ShopifyApp, shop: str, code: Secret, deadline: float) -> NewToken:
    return _request(http, app, shop, {"code": code, "expiring": "1"}, deadline, pair=True)


def refreshed_token(http: PlatformHttp, app: ShopifyApp, shop: str, token: Secret, deadline: float) -> NewToken:
    form = {"grant_type": "refresh_token", "refresh_token": token}
    return _request(http, app, shop, form, deadline, pair=True)


def client_token(http: PlatformHttp, app: ShopifyApp, shop: str, deadline: float) -> NewToken:
    return _request(http, app, shop, {"grant_type": "client_credentials"}, deadline, pair=False)


def _request(
    http: PlatformHttp, app: ShopifyApp, shop: str, grant: Mapping[str, str | Secret], deadline: float, *, pair: bool
) -> NewToken:
    url = f"https://{check_domain(shop)}/admin/oauth/access_token"
    form = {"client_id": app.client_id, "client_secret": app.secrets[0], **grant}
    try:
        answer = http.request("POST", url, deadline, form=form)
    except NoAnswer as error:
        raise TemporaryError(f"the token request got no answer ({error})") from None
    if answer.status == 200:
        token = _read_token(answer, pair)
        if token is None:
            raise TemporaryError("the answer to the token request cannot be used")
        return token
    if answer.status == 429:
        raise ThrottledError(wait_seconds(answer))
    if answer.status >= 500:
        raise TemporaryError(f"the token request got status {answer.status}")
    # Only these answers are about the shop. Any other refusal is a fault of the app or of this code, and it
    # would hit every shop, so it must not make all of them wait for a person.
    if _refuses_shop(answer, grant.get("grant_type")):
        raise AccessError("Shopify no longer accepts the authorization of this shop")
    raise SetupError(f"Shopify refused the token request with status {answer.status}")


def wait_seconds(answer: Answer) -> int:
    """How long a 429 asks us to wait."""
    wait = answer.headers.get("Retry-After", "")
    return int(wait) if re.fullmatch(r"[0-9]{1,6}", wait) else DEFAULT_THROTTLE_SECONDS


def _refuses_shop(answer: Answer, grant_type: object) -> bool:
    if grant_type == "refresh_token":
        content = _json(answer)
        return answer.status == 401 and content.get("error") == "invalid_grant"
    return (
        grant_type == "client_credentials"
        and 400 <= answer.status < 500
        and SHOP_REFUSES.search(answer.body) is not None
    )


def _json(answer: Answer) -> dict:
    try:
        content = json.loads(answer.body)
    except (ValueError, RecursionError):
        return {}
    return content if isinstance(content, dict) else {}


def _read_token(answer: Answer, pair: bool) -> NewToken | None:
    content = _json(answer)
    access, refresh = content.get("access_token"), content.get("refresh_token")
    life, scope = content.get("expires_in"), content.get("scope")
    if not (
        _is_token(access)
        and (_is_token(refresh) or not pair)
        # A token without an end is not what we asked for.
        and type(life) is int
        and 0 < life <= MAX_LIFE_SECONDS
        and isinstance(scope, str)
    ):
        return None
    scopes = frozenset(name.strip() for name in scope.split(",") if name.strip())
    return NewToken(Secret(access), Secret(refresh) if pair else None, life, scopes)


def _is_token(value: object) -> bool:
    # It goes into a header of every request.
    return isinstance(value, str) and re.fullmatch(r"[!-~]{1,4096}", value) is not None
