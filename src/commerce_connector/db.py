"""Database connections, and the one way to work as a tenant."""

import math
import os
import time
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


class SettingsError(RuntimeError):
    """An environment variable cannot be used. The message names the variable and never shows its value."""


def text_setting(variable: str, default: str = "") -> str:
    """Read a variable. Empty counts as not set."""
    # The value can be a secret, so it is in no local variable of a function that raises.
    if not is_text(os.environ.get(variable) or default):
        # Python hides such bytes in the text. They would only fail later, inside a request.
        raise SettingsError(f"{variable} holds bytes that are not valid UTF-8.")
    return os.environ.get(variable) or default


def is_text(value: str) -> bool:
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def port_setting(variable: str, default: int) -> int:
    port = _port(text_setting(variable, str(default)))
    if port is None:
        raise SettingsError(f"{variable} must be a port number from 1 to 65535.")
    return port


def _port(value: str) -> int | None:
    good = value.isascii() and value.isdigit() and 1 <= int(value[:6]) <= 65535
    return int(value) if good else None


def host() -> str:
    return text_setting("CONNECTOR_DB_HOST", "127.0.0.1")


def port() -> int:
    return port_setting("CONNECTOR_DB_PORT", 55440)


def database_name() -> str:
    return text_setting("CONNECTOR_DB_NAME", "commerce_connector")


def password(role: str) -> str:
    variable = PASSWORD_VARIABLES[role]
    value = text_setting(variable, DEFAULT_PASSWORD)
    if value == DEFAULT_PASSWORD and host() not in LOOPBACK_HOSTS:
        raise SettingsError(f"Set {variable}: the default password is only for a database on this machine.")
    return value


class DeadlineExceeded(psycopg.OperationalError):
    """The database did not answer in time. The connection is closed; a commit may still have happened."""


class DeadlineConnection(psycopg.Connection):
    """A connection that never waits past one point in time, whatever it waits for.

    psycopg sends every statement, also BEGIN and COMMIT, through wait(). So this one limit covers a
    server or a network that goes silent, which a timeout of the server cannot do.
    """

    deadline = math.inf  # on the clock of time.monotonic()

    def wait(self, gen, *args, **kwargs):
        if self.deadline < math.inf:
            kwargs["timeout"] = max(0.0, self.deadline - time.monotonic())
        try:
            return super().wait(gen, *args, **kwargs)
        except psycopg.OperationalError:
            if time.monotonic() < self.deadline:
                raise
            # Closing sends nothing that needs an answer. The rollback that follows then fails at once.
            self.close()
            raise DeadlineExceeded("the database did not answer in time") from None


def connect(
    role: str = APP_ROLE,
    dbname: str | None = None,
    *,
    connect_timeout: int = 5,
    statement_timeout_ms: int | None = None,
    idle_in_transaction_timeout_ms: int | None = None,
    deadline_seconds: float = math.inf,
) -> psycopg.Connection:
    """Connect as one role. No transaction is open until the code asks for one.

    The deadline counts from now and covers everything that is done on the connection. While the
    connection is being made, `connect_timeout` is the limit, for each address of the host.
    `idle_in_transaction_timeout_ms` is for a process that freezes: the server then ends the transaction
    and frees its locks.
    """
    started = time.monotonic()
    limits = {
        "statement_timeout": statement_timeout_ms,
        "idle_in_transaction_session_timeout": idle_in_transaction_timeout_ms,
    }
    conn = DeadlineConnection.connect(
        host=host(),
        port=port(),
        user=role,
        password=password(role),
        dbname=dbname or database_name(),
        connect_timeout=connect_timeout,
        options=" ".join(f"-c {name}={value}" for name, value in limits.items() if value) or None,
        autocommit=True,
    )
    conn.deadline = started + deadline_seconds
    return conn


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
