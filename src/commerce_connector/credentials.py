"""The secrets of a shop in the database, and the client secrets of the Shopify app in the environment.

Call the functions that take a connection inside `db.tenant_transaction`.
"""

import json
import logging
from datetime import datetime
from uuid import UUID

import psycopg

from commerce_connector import db
from commerce_connector.secret_box import Secret, SecretBox, SecretBoxError

WEBHOOK_SECRET = "webhook_secret"
WEBHOOK_SECRET_PREVIOUS = "webhook_secret_previous"
SHOPIFY_TOKEN = "shopify_token"
WOOCOMMERCE_KEY = "woocommerce_key"

SHOPIFY_SECRET_VARIABLE = "CONNECTOR_SHOPIFY_CLIENT_SECRET"
SHOPIFY_PREVIOUS_SECRET_VARIABLE = "CONNECTOR_SHOPIFY_CLIENT_SECRET_PREVIOUS"

# The first number of the two-number advisory lock for the credentials of one shop. See model.STOCK_LOCK.
CREDENTIAL_LOCK = 7_301_004

logger = logging.getLogger("commerce_connector.credentials")


def lock(conn: psycopg.Connection, shop_id: UUID) -> None:
    """One caller at a time per shop, until the transaction ends. Two shops with one hash only wait for each other.

    Everything that asks the platform for a token, or writes a token or a key again, takes this lock first. It
    is not a lock on the shop row, because new events need that row for their foreign key.
    """
    conn.execute("select pg_advisory_xact_lock(%s, hashtext(%s))", (CREDENTIAL_LOCK, str(shop_id)))


def store(
    conn: psycopg.Connection,
    box: SecretBox,
    tenant_id: UUID,
    shop_id: UUID,
    kind: str,
    secret: Secret,
    expires_at: datetime | None = None,
) -> None:
    """Add a secret, or replace the one of the same kind."""
    conn.execute(
        """
        insert into shop_credential (tenant_id, shop_id, kind, ciphertext, key_id, expires_at)
        values (%s, %s, %s, %s, %s, %s)
        on conflict (tenant_id, shop_id, kind) do update
        set ciphertext = excluded.ciphertext, key_id = excluded.key_id, expires_at = excluded.expires_at
        """,
        (tenant_id, shop_id, kind, box.encrypt(secret, tenant_id, shop_id, kind), box.key_id, expires_at),
    )


def pack(values: dict[str, Secret | None]) -> Secret:
    """Several secrets as one, so that they are encrypted, stored and replaced together."""
    return Secret(json.dumps({name: value.reveal() for name, value in values.items() if value is not None}))


def unpack(packed: Secret, *names: str) -> list[Secret] | None:
    """The secrets with these names. None if one is missing. Nothing here raises: the text is plain."""
    try:
        content = json.loads(packed.reveal())
        return [Secret(content[name]) for name in names]
    except (KeyError, TypeError, ValueError):
        return None


def store_webhook_secret(
    conn: psycopg.Connection,
    box: SecretBox,
    tenant_id: UUID,
    shop_id: UUID,
    secret: Secret,
    kind: str = WEBHOOK_SECRET,
    expires_at: datetime | None = None,
) -> None:
    """Add a webhook secret, or replace the one of the same kind.

    WooCommerce decodes HTML entities in its secret before it signs (generate_signature in
    class-wc-webhook.php), so a secret should have letters and digits only.
    """
    store(conn, box, tenant_id, shop_id, kind, secret, expires_at)


def webhook_secrets(conn: psycopg.Connection, box: SecretBox, tenant_id: UUID, shop_id: UUID) -> list[Secret]:
    """Every secret that is valid now: the current one, and the old one during a rotation."""
    rows = conn.execute(
        """
        select kind, key_id, ciphertext from shop_credential
        where tenant_id = %s and shop_id = %s and kind = any (%s)
          and (expires_at is null or expires_at > now())
        order by kind
        """,
        (tenant_id, shop_id, [WEBHOOK_SECRET, WEBHOOK_SECRET_PREVIOUS]),
    ).fetchall()
    secrets = []
    for kind, key_id, ciphertext in rows:
        try:
            secrets.append(box.decrypt(ciphertext, tenant_id, shop_id, kind))
        except SecretBoxError as error:
            # One bad row must not block the other one. An operator has to see it.
            logger.error("shop %s: %s (key id %s) cannot be used: %s", shop_id, kind, key_id, error)
    return secrets


def shopify_secrets_from_environment() -> list[Secret]:
    names = (SHOPIFY_SECRET_VARIABLE, SHOPIFY_PREVIOUS_SECRET_VARIABLE)
    for name in names:
        # Nothing here keeps the plain value in a variable: a traceback from here could show it.
        if db.text_setting(name) != db.text_setting(name).strip():
            # Often a line end from copying. Every signature would be wrong, and nothing would say why.
            raise db.SettingsError(f"{name} starts or ends with white space.")
    secrets = [Secret(db.text_setting(name)) if db.text_setting(name) else None for name in names]
    if secrets[1] and not secrets[0]:
        raise db.SettingsError(f"{SHOPIFY_PREVIOUS_SECRET_VARIABLE} is set, but {SHOPIFY_SECRET_VARIABLE} is not.")
    return [secret for secret in secrets if secret]
