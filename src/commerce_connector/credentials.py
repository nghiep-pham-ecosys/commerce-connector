"""The webhook secrets of a shop in the database. Call these inside `db.tenant_transaction`."""

import logging
from datetime import datetime
from uuid import UUID

import psycopg

from commerce_connector.secret_box import Secret, SecretBox, SecretBoxError

WEBHOOK_SECRET = "webhook_secret"
WEBHOOK_SECRET_PREVIOUS = "webhook_secret_previous"

logger = logging.getLogger("commerce_connector.credentials")


def store_webhook_secret(
    conn: psycopg.Connection,
    box: SecretBox,
    tenant_id: UUID,
    shop_id: UUID,
    secret: Secret,
    kind: str = WEBHOOK_SECRET,
    expires_at: datetime | None = None,
) -> None:
    """Add a secret, or replace the one of the same kind.

    WooCommerce decodes HTML entities in its secret before it signs (generate_signature in
    class-wc-webhook.php), so a secret should have letters and digits only.
    """
    conn.execute(
        """
        insert into shop_credential (tenant_id, shop_id, kind, ciphertext, key_id, expires_at)
        values (%s, %s, %s, %s, %s, %s)
        on conflict (tenant_id, shop_id, kind) do update
        set ciphertext = excluded.ciphertext, key_id = excluded.key_id, expires_at = excluded.expires_at
        """,
        (tenant_id, shop_id, kind, box.encrypt(secret, tenant_id, shop_id), box.key_id, expires_at),
    )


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
            secrets.append(box.decrypt(ciphertext, tenant_id, shop_id))
        except SecretBoxError as error:
            # One bad row must not block the other one. An operator has to see it.
            logger.error("shop %s: %s (key id %s) cannot be used: %s", shop_id, kind, key_id, error)
    return secrets
