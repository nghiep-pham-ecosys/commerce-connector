"""Webhook intake: verify, find the shop, store a small event, answer (ADR 0002, sections 1 and 2).

Nothing is processed here. Bodies, headers, paths and secrets are never logged: a body can hold
personal data, and the path of a WooCommerce shop holds its key.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
import waitress
from flask import Flask, Response, abort, g, request
from werkzeug.exceptions import HTTPException

from commerce_connector import db
from commerce_connector.credentials import webhook_secrets
from commerce_connector.secret_box import Secret, SecretBox, SecretBoxError

SHOPIFY_SECRET_VARIABLE = "CONNECTOR_SHOPIFY_CLIENT_SECRET"
SHOPIFY_PREVIOUS_SECRET_VARIABLE = "CONNECTOR_SHOPIFY_CLIENT_SECRET_PREVIOUS"

MAX_BODY_BYTES = 5 * 1024 * 1024
# Shopify waits 5 s for the whole request, so a slow database must become a 503 before that.
# The deadline is for all database work of a request, from connecting to the commit.
DATABASE_DEADLINE_SECONDS = 3
CONNECT_TIMEOUT_SECONDS = 2
STATEMENT_TIMEOUT_MS = 2000

# A thread mostly waits for the database. With more threads, a few silent connections block nobody.
THREADS = 16
# A body is held in memory, so this also limits the memory: 200 x 5 MiB is about 1 GB at worst.
CONNECTION_LIMIT = 200
# A connection without traffic is closed after this time, so slow senders cannot hold all places for long.
CHANNEL_TIMEOUT_SECONDS = 15
CLEANUP_INTERVAL_SECONDS = 5

# Header names: https://shopify.dev/docs/apps/build/webhooks/delivery-structure#headers
# Topics and fields: https://shopify.dev/docs/api/webhooks/latest
SHOPIFY_STOCK_TOPICS = {"inventory_levels/connect", "inventory_levels/update", "inventory_levels/disconnect"}
SHOPIFY_TOPICS = SHOPIFY_STOCK_TOPICS | {
    "orders/create",
    "orders/updated",
    "orders/delete",
    "products/create",
    "products/update",
    "products/delete",
}
# Header names (deliver), topics (get_default_topic_hooks) and fields (build_payload):
# https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php
WOOCOMMERCE_TOPICS = {
    "order.created",
    "order.updated",
    "order.deleted",
    "order.restored",
    "product.created",
    "product.updated",
    "product.deleted",
    "product.restored",
    "product.published",
}
NO_TIME = "none"
# The form of every topic of both platforms. A topic is not signed, so nothing else is logged.
TOPIC_IN_LOG = re.compile(r"[a-z_./]{1,64}")

# These values come from outside and go into a query or an index, so their form and length are limited.
SHOP_DOMAIN = re.compile(r"[a-z0-9][a-z0-9.-]{0,252}")
WOOCOMMERCE_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
DELIVERY_ID = re.compile(r"[!-~]{1,200}")
SOURCE_ID = re.compile(r"[0-9]{1,20}")
SOURCE_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]\d\d:\d\d)?", re.ASCII)

logger = logging.getLogger("commerce_connector.intake")


@dataclass(frozen=True)
class Event:
    """All that is kept of a delivery."""

    delivery_key: str
    topic: str
    source_id: str
    source_location_id: str | None
    source_updated_at: datetime | None


def signature_is_valid(body: bytes, signature: str | None, secrets: Sequence[Secret]) -> bool:
    """Compare base64 HMAC-SHA256 of the raw bytes with the header, against every secret."""
    given = (signature or "").encode("utf-8", "replace")
    valid = False
    for secret in secrets:
        expected = base64.b64encode(hmac.digest(secret.reveal().encode(), body, hashlib.sha256))
        # No early exit: the time must not show which secret matched.
        valid |= hmac.compare_digest(expected, given)
    return valid


def shopify_event(topic: str, delivery_id: str, body: bytes) -> Event:
    payload = _payload(body)
    stock = topic in SHOPIFY_STOCK_TOPICS
    return Event(
        delivery_key=delivery_id,
        topic=topic,
        source_id=_id(payload, "inventory_item_id" if stock else "id"),
        source_location_id=_id(payload, "location_id") if stock else None,
        source_updated_at=_time(payload, "updated_at"),
    )


def woocommerce_event(topic: str, delivery_id: str, body: bytes) -> Event:
    payload = _payload(body)
    source_id = _id(payload, "id")
    modified = _time(payload, "date_modified_gmt")
    # Two orders changed in one second can share a delivery id, so the id alone is not enough.
    key = f"{delivery_id}|{source_id}|{modified.isoformat() if modified else NO_TIME}"
    return Event(key, topic, source_id, None, modified)


def _payload(body: bytes) -> dict:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        abort(400, "The body is not valid JSON.")
    if not isinstance(payload, dict):
        abort(400, "The body is not a JSON object.")
    return payload


def _id(payload: dict, field: str) -> str:
    value = payload.get(field)
    # A bool is an int in Python. A huge int cannot become a text, so its size is checked first.
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**20:
        value = str(value)
    if not isinstance(value, str) or not SOURCE_ID.fullmatch(value):
        abort(400, f"The field {field} is missing or is not an id.")
    return value


def _time(payload: dict, field: str) -> datetime | None:
    value = payload.get(field)
    if value is None:
        return None
    try:
        if not SOURCE_TIME.fullmatch(value):
            raise ValueError
        moment = datetime.fromisoformat(value)
        # WooCommerce sends GMT without a zone. Shopify always sends a zone.
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        abort(400, f"The field {field} is not a time.")


def _delivery_id(header: str) -> str:
    value = request.headers.get(header, "")
    if not DELIVERY_ID.fullmatch(value):
        abort(400, f"The header {header} is missing or malformed.")
    return value


def _topic(header: str) -> str:
    topic = request.headers.get(header)
    if not topic:
        abort(400, f"The header {header} is missing.")
    return topic


def _find_shop(conn: psycopg.Connection, platform: str, key: str) -> tuple[UUID, UUID] | None:
    return conn.execute("select tenant_id, shop_id from find_shop(%s, %s)", (platform, key)).fetchone()


def _store(conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, event: Event) -> Response:
    """Commit first, then answer 200. The same delivery again changes nothing and also gets a 200."""
    with db.tenant_transaction(conn, tenant_id):
        cursor = conn.execute(
            """
            insert into raw_event
                (tenant_id, shop_id, delivery_key, topic, source_id, source_location_id, source_updated_at)
            values (%s, %s, %s, %s, %s, %s, %s)
            on conflict (tenant_id, shop_id, delivery_key) do nothing
            """,
            (
                tenant_id,
                shop_id,
                event.delivery_key,
                event.topic,
                event.source_id,
                event.source_location_id,
                event.source_updated_at,
            ),
        )
        stored = cursor.rowcount == 1
    logger.info("shop %s: %s", shop_id, "event stored" if stored else "delivery was already stored")
    return _text("stored" if stored else "already stored")


def _ignored(shop_id: UUID, topic: str) -> Response:
    shown = topic if TOPIC_IN_LOG.fullmatch(topic) else "(malformed)"
    logger.warning("shop %s: a delivery with the unsupported topic %s was ignored", shop_id, shown)
    return _text("ignored: this topic is not supported")


def _text(message: str, status: int = 200) -> Response:
    return Response(message + "\n", status, mimetype="text/plain")


def create_app(shopify_secrets: Sequence[Secret], box: SecretBox, dbname: str | None = None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
    # Stands in for the shop that an unknown WooCommerce key does not have.
    decoy = (uuid4(), uuid4())
    decoy_ciphertext = box.encrypt(Secret(uuid4().hex + uuid4().hex), *decoy)

    def connect() -> psycopg.Connection:
        return db.connect(
            db.APP_ROLE,
            dbname,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            statement_timeout_ms=STATEMENT_TIMEOUT_MS,
            deadline_seconds=DATABASE_DEADLINE_SECONDS,
        )

    @app.post("/webhooks/shopify")
    def shopify() -> Response:
        if not shopify_secrets:
            logger.error("a Shopify delivery was refused: %s is not set", SHOPIFY_SECRET_VARIABLE)
            abort(503, "Shopify is not configured.")
        body = request.get_data()
        if not signature_is_valid(body, request.headers.get("X-Shopify-Hmac-Sha256"), shopify_secrets):
            abort(401, "The signature is missing or wrong.")
        g.signed_shop = "unknown"
        domain = request.headers.get("X-Shopify-Shop-Domain", "").lower()
        if not SHOP_DOMAIN.fullmatch(domain):
            abort(400, "The header X-Shopify-Shop-Domain is missing or malformed.")
        with connect() as conn:
            found = _find_shop(conn, "shopify", domain)
            if not found:
                abort(404, "This shop is not connected.")
            g.signed_shop = found[1]
            topic = _topic("X-Shopify-Topic")
            if topic not in SHOPIFY_TOPICS:
                return _ignored(found[1], topic)
            event = shopify_event(topic, _delivery_id("X-Shopify-Webhook-Id"), body)
            return _store(conn, *found, event)

    @app.post("/webhooks/woocommerce/<key>")
    def woocommerce(key: str) -> Response:
        body = request.get_data()
        with connect() as conn:
            # An unknown key takes the same steps as a known one: the same queries, one decryption and
            # one HMAC. The time then says little about whether the key exists.
            found = _find_shop(conn, "woocommerce", key if WOOCOMMERCE_KEY.fullmatch(key) else "")
            tenant_id, shop_id = found or decoy
            with db.tenant_transaction(conn, tenant_id):
                secrets = webhook_secrets(conn, box, tenant_id, shop_id)
            secrets = secrets or [box.decrypt(decoy_ciphertext, *decoy)]
            valid = signature_is_valid(body, request.headers.get("X-WC-Webhook-Signature"), secrets)
            if not found or not valid:
                abort(401, "The signature is missing or wrong.")
            g.signed_shop = shop_id
            topic = _topic("X-WC-Webhook-Topic")
            if topic not in WOOCOMMERCE_TOPICS:
                return _ignored(shop_id, topic)
            event = woocommerce_event(topic, _delivery_id("X-WC-Webhook-Delivery-ID"), body)
            return _store(conn, tenant_id, shop_id, event)

    @app.errorhandler(HTTPException)
    def refused(error: HTTPException) -> Response:
        if "signed_shop" in g:
            # The platform itself sent this, so somebody has to look. After the signature check every
            # description is a fixed text of this file, without a value from the request.
            logger.warning(
                "shop %s: a signed delivery was refused with %s: %s", g.signed_shop, error.code, error.description
            )
        else:
            logger.info("request refused with %s", error.code)
        response = _text(error.description or error.name, error.code or 500)
        if error.code == 405:
            response.headers["Allow"] = "POST, OPTIONS"
        return response

    @app.errorhandler(psycopg.Error)
    def database_failed(error: psycopg.Error) -> Response:
        # The message of the error can hold values, so only its class is logged.
        logger.error("database error %s (%s), answered 503", type(error).__name__, error.sqlstate)
        return _text("The event could not be stored. Try again later.", 503)

    @app.errorhandler(Exception)
    def failed(error: Exception) -> Response:
        # Without this handler Flask logs the path, which holds the key of a WooCommerce shop.
        place = traceback.extract_tb(error.__traceback__)[-1]
        logger.error("unexpected %s at %s:%s", type(error).__name__, os.path.basename(place.filename), place.lineno)
        return _text("Internal error.", 500)

    return app


def create_server(app: Flask, host: str = "127.0.0.1", port: int = 8080):
    # At INFO, Waitress logs the path of a request whose sender went away.
    logging.getLogger("waitress").setLevel(logging.WARNING)
    return waitress.create_server(
        app,
        host=host,
        port=port,
        threads=THREADS,
        connection_limit=CONNECTION_LIMIT,
        channel_timeout=CHANNEL_TIMEOUT_SECONDS,
        cleanup_interval=CLEANUP_INTERVAL_SECONDS,
        # Flask holds the exact limit. This one also stops a body without a Content-Length header while
        # it is still coming in. It counts the chunk headers too, so it is a little higher.
        max_request_body_size=MAX_BODY_BYTES + 64 * 1024,
        # A body above this size would go to a temporary file. Bodies must not reach the disk.
        inbuf_overflow=2 * MAX_BODY_BYTES,
    )


def shopify_secrets_from_environment() -> list[Secret]:
    names = (SHOPIFY_SECRET_VARIABLE, SHOPIFY_PREVIOUS_SECRET_VARIABLE)
    values = [db.text_setting(name) for name in names]
    for name, value in zip(names, values, strict=True):
        if value != value.strip():
            # Often a line end from copying. Every signature would be wrong, and nothing would say why.
            raise db.SettingsError(f"{name} starts or ends with white space.")
    if values[1] and not values[0]:
        raise db.SettingsError(f"{SHOPIFY_PREVIOUS_SECRET_VARIABLE} is set, but {SHOPIFY_SECRET_VARIABLE} is not.")
    return [Secret(value) for value in values if value]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        host = db.text_setting("CONNECTOR_INTAKE_HOST", "127.0.0.1")
        port = db.port_setting("CONNECTOR_INTAKE_PORT", 8080)
        secrets = shopify_secrets_from_environment()
        box = SecretBox.from_environment()
        # Read here only to find a mistake now and not in the first request.
        db.host(), db.port(), db.database_name(), db.password(db.APP_ROLE)
    except (db.SettingsError, SecretBoxError) as error:
        sys.exit(f"The intake cannot start: {error}")
    if not secrets:
        logger.warning("%s is not set: Shopify deliveries get a 503", SHOPIFY_SECRET_VARIABLE)
    server = create_server(create_app(secrets, box), host, port)
    logger.info("listening on %s:%s", host, port)
    server.run()


if __name__ == "__main__":
    main()
