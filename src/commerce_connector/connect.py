"""Connect a shop, or authorise it again. No secret is an argument: arguments end up in the shell history.

python -m commerce_connector.connect own-store   --new-tenant acme --shop acme.myshopify.com
python -m commerce_connector.connect authorize   --tenant <id> --shop example-co.myshopify.com --redirect-uri <uri>
python -m commerce_connector.connect woocommerce --tenant <id> --url https://shop.example.com

own-store: client credentials, for a store in the organization of the app.
authorize: authorization code, for any other Shopify shop. The command prints the address for the browser. After
the approval the browser goes to the redirect address. Nothing has to answer there: paste its address here.
"""

import argparse
import getpass
import logging
import os
import re
import secrets
import sys
from collections.abc import Callable
from urllib.parse import urlsplit
from uuid import UUID

import psycopg

from commerce_connector import db, shopify_oauth
from commerce_connector.reader import ReadError
from commerce_connector.secret_box import Secret, SecretBox, SecretBoxError
from commerce_connector.shopify_oauth import CallbackError, ShopifyApp
from commerce_connector.tokens import TokenProvider

CONSUMER_KEY_VARIABLE = "CONNECTOR_WOOCOMMERCE_CONSUMER_KEY"
CONSUMER_SECRET_VARIABLE = "CONNECTOR_WOOCOMMERCE_CONSUMER_SECRET"
WEBHOOK_SECRET_VARIABLE = "CONNECTOR_WOOCOMMERCE_WEBHOOK_SECRET"
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
HOST = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
PATH = re.compile(r"(/[A-Za-z0-9._~%-]+)*")

Ask = Callable[[str], str]

logger = logging.getLogger("commerce_connector.connect")


class ConnectError(Exception):
    """The shop was not connected. The message holds no secret."""


def ask_without_echo(prompt: str) -> str:
    if not sys.stdin.isatty():
        # getpass would read on, and show what is typed.
        raise ConnectError("there is no terminal to ask for a secret; see the README for the variables")
    return getpass.getpass(prompt)


def read_secret(variable: str, prompt: str, ask: Ask) -> Secret | None:
    """From the environment, or typed in. None if it is empty."""
    # The plain value stays in _as_secret, so a traceback from here cannot show it.
    secret, is_text = _as_secret(os.environ.get(variable) or ask(f"{prompt} (hidden): "))
    if not is_text:
        raise ConnectError(f"{variable} holds bytes that are not valid UTF-8")
    return secret


def _as_secret(value: str) -> tuple[Secret | None, bool]:
    if not db.is_text(value):
        return None, False
    return (Secret(value.strip()) if value.strip() else None), True


def woocommerce_address(url: str) -> str:
    """The address in one form, because it must be unique. HTTPS only: the key goes with every request."""
    try:
        parts = urlsplit(url.strip())
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        raise ConnectError("the address of the shop cannot be read") from None
    path = parts.path.rstrip("/")
    if parts.scheme != "https":
        raise ConnectError("the address of the shop must start with https://")
    if "@" in parts.netloc or parts.query or parts.fragment or not HOST.fullmatch(host) or not PATH.fullmatch(path):
        raise ConnectError("the address of the shop must be a host and a path, nothing else")
    return f"https://{host}{f':{port}' if port and port != 443 else ''}{path}"


def ensure_shop(
    platform: str,
    base_url: str,
    shop_key: str,
    *,
    tenant_id: UUID | None = None,
    new_tenant: str | None = None,
    dbname: str | None = None,
) -> tuple[UUID, UUID, str]:
    """Find the shop of this tenant, or add it. Returns tenant id, shop id and shop key.

    A new shop starts as authorize_again: its events are stored and wait until it has a credential.
    """
    with db.connect(db.APP_ROLE, dbname, deadline_seconds=20) as conn:
        tenant = tenant_id or conn.execute("select uuidv7()").fetchone()[0]
        with db.tenant_transaction(conn, tenant):
            if new_tenant is not None:
                conn.execute("insert into tenant (id, label) values (%s, %s)", (tenant, new_tenant))
            elif not conn.execute("select 1 from tenant where id = %s", (tenant,)).fetchone():
                raise ConnectError("there is no tenant with this id")
            conn.execute(
                """
                insert into shop (tenant_id, platform, base_url, shop_key, status)
                values (%s, %s, %s, %s, 'authorize_again') on conflict do nothing
                """,
                (tenant, platform, base_url, shop_key),
            )
            row = conn.execute(
                "select id, shop_key from shop where tenant_id = %s and platform = %s and base_url = %s",
                (tenant, platform, base_url),
            ).fetchone()
            if row is None:
                # Rolls back the new tenant too.
                raise ConnectError("this shop belongs to another tenant")
    # Before the token request: if that fails, the next try needs the id of the tenant.
    logger.info("tenant %s, shop %s", tenant, row[0])
    return tenant, *row


def connect_own_store(provider: TokenProvider, shop: str, **owner) -> tuple[UUID, UUID, str]:
    name = shopify_oauth.check_domain(shop)
    tenant_id, shop_id, _ = ensure_shop("shopify", f"https://{name}", name, dbname=provider.dbname, **owner)
    return tenant_id, shop_id, provider.authorize_own_store(tenant_id, shop_id)


def connect_with_code(
    provider: TokenProvider, app: ShopifyApp, shop: str, redirect_uri: str, ask: Ask, say: Ask, **owner
) -> tuple[UUID, UUID, str]:
    name = shopify_oauth.check_domain(shop)
    # The state lives only as long as this command, so an old or a foreign callback never fits.
    state = Secret(secrets.token_urlsafe(32))
    address = shopify_oauth.authorization_address(app, name, redirect_uri, state)
    say(f"Open this address and approve the access:\n{address}")
    answer = Secret(ask("Address after the approval (hidden): ") or "-")
    code = shopify_oauth.code_from_callback(app, name, state, answer)
    tenant_id, shop_id, _ = ensure_shop("shopify", f"https://{name}", name, dbname=provider.dbname, **owner)
    return tenant_id, shop_id, provider.authorize_with_code(tenant_id, shop_id, code)


def connect_woocommerce(provider: TokenProvider, url: str, ask: Ask, **owner) -> tuple[UUID, UUID, str, str]:
    address = woocommerce_address(url)
    key = read_secret(CONSUMER_KEY_VARIABLE, "Consumer key", ask)
    secret = read_secret(CONSUMER_SECRET_VARIABLE, "Consumer secret", ask)
    # The documented form. It finds a swapped pair, which would send the secret as the user name.
    for name, value, start in (("key", key, "ck_"), ("secret", secret, "cs_")):
        if value is None or not re.fullmatch(rf"{start}[A-Za-z0-9]{{1,200}}", value.reveal()):
            raise ConnectError(f"the consumer {name} must start with {start}, followed by letters and digits")
    webhook_secret = read_secret(WEBHOOK_SECRET_VARIABLE, "Webhook secret, empty to leave it as it is", ask)
    tenant_id, shop_id, shop_key = ensure_shop(
        "woocommerce", address, secrets.token_urlsafe(32), dbname=provider.dbname, **owner
    )
    return tenant_id, shop_id, provider.authorize_woocommerce(tenant_id, shop_id, key, secret, webhook_secret), shop_key


def _label(text: str) -> str:
    if not LABEL.fullmatch(text):
        raise argparse.ArgumentTypeError("a label has small letters, digits and hyphens only")
    return text


def _redirect_uri(text: str) -> str:
    if not db.is_text(text):
        raise argparse.ArgumentTypeError("the address holds bytes that are not valid UTF-8")
    return text


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="connect", description="Connect a shop, or authorise it again.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("own-store", "authorize", "woocommerce"):
        command = commands.add_parser(name)
        owner = command.add_mutually_exclusive_group(required=True)
        owner.add_argument("--tenant", type=UUID, help="id of a tenant that exists")
        owner.add_argument("--new-tenant", type=_label, help="technical label of a new tenant, not a person's name")
        if name == "woocommerce":
            command.add_argument("--url", required=True, help="address of the shop, https only")
        else:
            command.add_argument("--shop", required=True, help="<name>.myshopify.com")
        if name == "authorize":
            command.add_argument(
                "--redirect-uri", type=_redirect_uri, required=True, help="exactly as set in the Shopify app"
            )
    arguments = parser.parse_args()
    owner = {"tenant_id": arguments.tenant, "new_tenant": arguments.new_tenant}
    shop_key = None
    try:
        box = SecretBox.from_environment()
        if arguments.command == "woocommerce":
            provider = TokenProvider(box)
            tenant_id, shop_id, status, shop_key = connect_woocommerce(
                provider, arguments.url, ask_without_echo, **owner
            )
        else:
            app = ShopifyApp.from_environment()
            provider = TokenProvider(box, app)
            if arguments.command == "own-store":
                tenant_id, shop_id, status = connect_own_store(provider, arguments.shop, **owner)
            else:
                tenant_id, shop_id, status = connect_with_code(
                    provider, app, arguments.shop, arguments.redirect_uri, ask_without_echo, print, **owner
                )
    except (db.SettingsError, SecretBoxError, ConnectError, CallbackError, ReadError) as error:
        sys.exit(f"The shop is not connected: {error or type(error).__name__}")
    except psycopg.Error as error:
        sys.exit(f"Database error {type(error).__name__} ({error.sqlstate}).")
    except (EOFError, KeyboardInterrupt):
        sys.exit("Stopped. The shop is not connected.")
    print(f"tenant {tenant_id}\nshop {shop_id}: {status}")
    if status == "paused":
        print("The credential is stored. The shop stays paused, because somebody paused it by hand.")
    if shop_key:
        print(f"Webhook path, keep it private: /webhooks/woocommerce/{shop_key}")


if __name__ == "__main__":
    main()
