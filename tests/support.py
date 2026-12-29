"""Shared by the tests: a database per test class, and synthetic rows.

Each class creates its own database and drops it, so development data is never touched. Tests read and
write as connector_app. The superuser only prepares and inspects.
"""

import os
import secrets
import select
import socket
import threading
import time
import unittest
from uuid import UUID

import psycopg
from psycopg import sql

from commerce_connector import db
from commerce_connector.migrate import migrate
from commerce_connector.setup_database import setup_database

TENANT_TABLES = (
    "tenant",
    "shop",
    "shop_credential",
    "raw_event",
    "product",
    "variant",
    "shop_order",
    "order_line",
    "inventory_level",
    "rate_budget",
    "rate_reservation",
    "query_cost",
    "request_pace",
    "sync_cursor",
    "reconciliation_run",
    "reconciliation_finding",
)


class ScratchDatabaseTest(unittest.TestCase):
    """An empty database with the roles in place."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.dbname = f"connector_test_{os.getpid()}_{secrets.token_hex(4)}"
        try:
            db.connect(db.ADMIN_ROLE, dbname="postgres").close()
        except psycopg.OperationalError as error:
            # An error, not a skip: a run without Postgres proves nothing about the tenants.
            raise RuntimeError(
                f"These tests need Postgres at {db.host()}:{db.port()}. Start it with `just db-up`.\n{error}"
            ) from None
        cls.addClassCleanup(cls._drop_database)
        setup_database(cls.dbname)

    @classmethod
    def _drop_database(cls) -> None:
        with db.connect(db.ADMIN_ROLE, dbname="postgres") as admin:
            admin.execute(sql.SQL("drop database if exists {} with (force)").format(sql.Identifier(cls.dbname)))

    def connect(self, role: str = db.APP_ROLE) -> psycopg.Connection:
        conn = db.connect(role, dbname=self.dbname)
        self.addCleanup(conn.close)
        # A test that waits for a lock must fail, not hang.
        conn.execute("set statement_timeout = '5s'")
        return conn


class MigratedDatabaseTest(ScratchDatabaseTest):
    """A database with all migrations. `self.app` is a connection as connector_app."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        with db.connect(db.OWNER_ROLE, dbname=cls.dbname) as owner:
            migrate(owner)

    def setUp(self) -> None:
        # As superuser, because no other role may remove these rows.
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute("truncate tenant cascade")
        self.app = self.connect()

    def as_tenant(self, tenant_id: UUID, query: str, params: tuple = ()) -> list[tuple]:
        """Run one statement as connector_app in the transaction of one tenant."""
        with db.tenant_transaction(self.app, tenant_id):
            cursor = self.app.execute(query, params)
            return cursor.fetchall() if cursor.description else []

    def add_tenant(self, label: str) -> UUID:
        tenant_id = self.app.execute("select uuidv7()").fetchone()[0]
        self.as_tenant(tenant_id, "insert into tenant (id, label) values (%s, %s)", (tenant_id, label))
        return tenant_id

    def add_shop(self, tenant_id: UUID, name: str, status: str = "active", platform: str = "woocommerce") -> UUID:
        # A Shopify shop is found by its domain, a WooCommerce shop by a key of its own.
        shop_key = f"{name}.example.com" if platform == "shopify" else f"key-{name}"
        return self.as_tenant(
            tenant_id,
            """
            insert into shop (tenant_id, platform, base_url, shop_key, status)
            values (%s, %s, %s, %s, %s) returning id
            """,
            (tenant_id, platform, f"https://{name}.example.com", shop_key, status),
        )[0][0]

    def add_credential(self, tenant_id: UUID, shop_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into shop_credential (tenant_id, shop_id, kind, ciphertext, key_id)
            values (%s, %s, 'webhook_secret', 'not a real ciphertext', 'none') returning id
            """,
            (tenant_id, shop_id),
        )[0][0]

    def add_event(self, tenant_id: UUID, shop_id: UUID, delivery_key: str) -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into raw_event (tenant_id, shop_id, delivery_key, topic, source_id, next_attempt_at)
            values (%s, %s, %s, 'order.updated', '1001', now() - interval '1 minute') returning id
            """,
            (tenant_id, shop_id, delivery_key),
        )[0][0]

    def add_product(self, tenant_id: UUID, shop_id: UUID, source_id: str = "P1") -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into product
                (tenant_id, shop_id, source_id, title, status, source_status, source_updated_at, fetched_at,
                 read_number)
            values (%s, %s, %s, 'Blue mug', 'active', 'publish', now(), now(), nextval('read_number_seq')) returning id
            """,
            (tenant_id, shop_id, source_id),
        )[0][0]

    def add_variant(self, tenant_id: UUID, shop_id: UUID, product_id: UUID, source_id: str = "V1") -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into variant
                (tenant_id, shop_id, product_id, source_id, source_item_id, price, currency,
                 source_updated_at, fetched_at, read_number)
            values (%s, %s, %s, %s, 'I1', 12.50, 'USD', now(), now(), nextval('read_number_seq')) returning id
            """,
            (tenant_id, shop_id, product_id, source_id),
        )[0][0]

    def add_order(self, tenant_id: UUID, shop_id: UUID, source_id: str = "O1") -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into shop_order
                (tenant_id, shop_id, source_id, order_number, status, source_status, total, currency,
                 source_created_at, source_updated_at, fetched_at, read_number)
            values (%s, %s, %s, '1001', 'paid', 'processing', 25, 'USD', now(), now(), now(),
                    nextval('read_number_seq')) returning id
            """,
            (tenant_id, shop_id, source_id),
        )[0][0]

    def add_line(self, tenant_id: UUID, order_id: UUID, source_id: str = "L1") -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into order_line
                (tenant_id, order_id, source_id, title, quantity, unit_price, currency, source_updated_at)
            values (%s, %s, %s, 'Blue mug', 2, 12.50, 'USD', now()) returning id
            """,
            (tenant_id, order_id, source_id),
        )[0][0]

    def add_level(self, tenant_id: UUID, shop_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into inventory_level
                (tenant_id, shop_id, source_item_id, source_location_id, available, source_updated_at, fetched_at,
                 read_number)
            values (%s, %s, 'I1', 'default', 7, now(), now(), nextval('read_number_seq')) returning id
            """,
            (tenant_id, shop_id),
        )[0][0]

    def add_budget(self, tenant_id: UUID, shop_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into rate_budget (tenant_id, shop_id, available, maximum, restore_per_second)
            values (%s, %s, 1000, 2000, 100) returning id
            """,
            (tenant_id, shop_id),
        )[0][0]

    def add_reservation(self, tenant_id: UUID, shop_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into rate_reservation (tenant_id, shop_id, cost, spent_before, expires_at)
            values (%s, %s, 10, 0, now() + interval '1 minute') returning id
            """,
            (tenant_id, shop_id),
        )[0][0]

    def add_query_cost(self, tenant_id: UUID, shop_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            "insert into query_cost (tenant_id, shop_id, query_key, requested) values (%s, %s, 'Q', 10) returning id",
            (tenant_id, shop_id),
        )[0][0]

    def add_pace(self, tenant_id: UUID, shop_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            "insert into request_pace (tenant_id, shop_id, next_at) values (%s, %s, now()) returning id",
            (tenant_id, shop_id),
        )[0][0]

    def add_cursor(self, tenant_id: UUID, shop_id: UUID, resource: str = "order") -> UUID:
        return self.as_tenant(
            tenant_id,
            "insert into sync_cursor (tenant_id, shop_id, resource) values (%s, %s, %s) returning id",
            (tenant_id, shop_id, resource),
        )[0][0]

    def add_run(
        self, tenant_id: UUID, shop_id: UUID, started: float = 0, ended: float | None = None, error: str | None = None
    ) -> UUID:
        """`started` and `ended` in minutes before now."""
        return self.as_tenant(
            tenant_id,
            """
            insert into reconciliation_run (tenant_id, shop_id, kind, started_at, finished_at, error_class)
            values (%s, %s, 'changes', now() - make_interval(secs => %s), now() - make_interval(secs => %s), %s)
            returning id
            """,
            (tenant_id, shop_id, started * 60, None if ended is None else ended * 60, error),
        )[0][0]

    def add_finding(self, tenant_id: UUID, run_id: UUID) -> UUID:
        return self.as_tenant(
            tenant_id,
            """
            insert into reconciliation_finding (tenant_id, run_id, resource, source_id, difference_class, action)
            values (%s, %s, 'order', 'O1', 'missing_here', 'added') returning id
            """,
            (tenant_id, run_id),
        )[0][0]

    def add_everything(self, name: str) -> dict[str, UUID]:
        """One tenant with one row in every table. Returns the ids by table name."""
        tenant = self.add_tenant(name)
        shop = self.add_shop(tenant, name)
        product = self.add_product(tenant, shop)
        order = self.add_order(tenant, shop)
        run = self.add_run(tenant, shop)
        return {
            "tenant": tenant,
            "shop": shop,
            "shop_credential": self.add_credential(tenant, shop),
            "raw_event": self.add_event(tenant, shop, "D1"),
            "product": product,
            "variant": self.add_variant(tenant, shop, product),
            "shop_order": order,
            "order_line": self.add_line(tenant, order),
            "inventory_level": self.add_level(tenant, shop),
            "rate_budget": self.add_budget(tenant, shop),
            "rate_reservation": self.add_reservation(tenant, shop),
            "query_cost": self.add_query_cost(tenant, shop),
            "request_pace": self.add_pace(tenant, shop),
            "sync_cursor": self.add_cursor(tenant, shop),
            "reconciliation_run": run,
            "reconciliation_finding": self.add_finding(tenant, run),
        }


class SilentProxy:
    """A TCP proxy in front of Postgres that can stop to pass data on without closing a connection."""

    def __init__(self, query: bytes, write: bytes) -> None:
        # What the client sends when a case begins. Without TLS, SQL is readable on the wire.
        self.marks = {"connect": b"", "query": query, "commit": b"COMMIT", "answer to commit": b"COMMIT"}
        self.write = write
        self.target = (db.host(), db.port())
        self.silent_from = "never"
        self.silent = 0  # how many connections went silent so far
        self.pairs: dict[socket.socket, socket.socket] = {}
        self.clients: set[socket.socket] = set()
        self.muted: set[socket.socket] = set()
        self.wrote: set[socket.socket] = set()
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=100)
        self.port = self.listener.getsockname()[1]
        self.stopped = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self) -> None:
        while not self.stopped:
            for ready in select.select([self.listener, *self.pairs], [], [], 0.05)[0]:
                if ready is self.listener:
                    client, server = self.listener.accept()[0], socket.create_connection(self.target)
                    self.pairs |= {client: server, server: client}
                    self.clients.add(client)
                elif ready in self.pairs:
                    self.pass_on(ready)
        for connection in (self.listener, *self.pairs):
            connection.close()

    def pass_on(self, source: socket.socket) -> None:
        other = self.pairs[source]
        try:
            data = source.recv(65536)
            if not data:
                raise ConnectionError
            client = source if source in self.clients else other
            if source is client and client not in self.muted:
                if self.write in data:
                    self.wrote.add(client)
                mark = self.marks.get(self.silent_from)
                # Other transactions may commit before. Only the commit after the write counts.
                if mark is not None and mark in data and (mark != b"COMMIT" or client in self.wrote):
                    self.muted.add(client)
                    self.silent += 1
                    if self.silent_from == "answer to commit":
                        other.sendall(data)
            if client not in self.muted:
                other.sendall(data)
        except OSError:
            for connection in (source, other):
                connection.close()
                self.pairs.pop(connection, None)
                self.clients.discard(connection)
                self.muted.discard(connection)
                self.wrote.discard(connection)

    def open_after(self, seconds: float) -> int:
        deadline = time.monotonic() + seconds
        while self.pairs and time.monotonic() < deadline:
            time.sleep(0.02)
        return len(self.pairs)

    def close(self) -> None:
        self.stopped = True
        self.thread.join(timeout=5)
