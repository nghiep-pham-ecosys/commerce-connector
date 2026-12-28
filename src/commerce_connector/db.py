"""Database connections, and the one way to work as a tenant."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus

OWNER_ROLE = "connector_owner"
APP_ROLE = "connector_app"
ROUTER_ROLE = "connector_router"
ADMIN_ROLE = "postgres"

# A documented throwaway value for a database that only this machine can reach.
DEFAULT_PASSWORD = "local-dev-only"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")

PASSWORD_VARIABLES = {
    ADMIN_ROLE: "CONNECTOR_DB_ADMIN_PASSWORD",
    OWNER_ROLE: "CONNECTOR_DB_OWNER_PASSWORD",
    APP_ROLE: "CONNECTOR_DB_APP_PASSWORD",
}


def host() -> str:
    return os.environ.get("CONNECTOR_DB_HOST", "127.0.0.1")


def port() -> int:
    return int(os.environ.get("CONNECTOR_DB_PORT", "55440"))


def database_name() -> str:
    return os.environ.get("CONNECTOR_DB_NAME", "commerce_connector")


def password(role: str) -> str:
    variable = PASSWORD_VARIABLES[role]
    value = os.environ.get(variable) or DEFAULT_PASSWORD
    if value == DEFAULT_PASSWORD and host() not in LOOPBACK_HOSTS:
        raise RuntimeError(f"Set {variable}: the default password is only for a database on this machine.")
    return value


def connect(
    role: str = APP_ROLE,
    dbname: str | None = None,
    *,
    connect_timeout: int = 5,
    statement_timeout_ms: int | None = None,
) -> psycopg.Connection:
    """Connect as one role. No transaction is open until the code asks for one."""
    return psycopg.connect(
        host=host(),
        port=port(),
        user=role,
        password=password(role),
        dbname=dbname or database_name(),
        connect_timeout=connect_timeout,
        options=f"-c statement_timeout={statement_timeout_ms}" if statement_timeout_ms else None,
        autocommit=True,
    )


@contextmanager
def tenant_transaction(conn: psycopg.Connection, tenant_id: UUID) -> Iterator[psycopg.Connection]:
    """Open a transaction that sees and writes the rows of one tenant only.

    The tenant ends with the transaction, so the next user of the connection does not inherit it.
    """
    if not isinstance(tenant_id, UUID):
        raise TypeError("tenant_id must be a UUID")
    # Inside an open transaction this would only be a savepoint, and the tenant would stay set after it.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("tenant_transaction needs a connection without an open transaction")
    with conn.transaction():
        conn.execute("select set_config('app.tenant_id', %s, true)", (str(tenant_id),))
        yield conn
