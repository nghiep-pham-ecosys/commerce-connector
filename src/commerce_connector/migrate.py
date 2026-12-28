"""Apply the numbered SQL files: once, in order, forward only.

Rules (ADR 0001): one transaction per file, one advisory lock for the whole run, and the name and
hash of each file are recorded. A file that was applied must never change.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from commerce_connector import db

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
FILE_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
# A file that ends the transaction itself could leave half of its work behind. This early check catches
# common forms only, before anything runs. _apply() catches every form, but only after the file ran.
TRANSACTION_CONTROL = re.compile(
    rb"^\s*(begin|start\s+transaction|commit|rollback|abort)(\s+(work|transaction))?\s*;", re.I | re.M
)
# Any fixed number works, as long as every runner uses the same one.
MIGRATION_LOCK = 7_301_002


class MigrationError(Exception):
    """The files are wrong, or they do not fit the database. No later file was applied."""


@dataclass(frozen=True)
class Migration:
    name: str
    body: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()


def load(directory: Path) -> list[Migration]:
    """Read the files in order. A gap or a double number means that a file was lost or misnamed."""
    migrations = []
    for number, path in enumerate(sorted(directory.glob("*.sql")), start=1):
        match = FILE_NAME.fullmatch(path.name)
        if not match or int(match[1]) != number:
            raise MigrationError(f"{path.name}: expected a name like {number:04d}_what_it_does.sql")
        body = path.read_bytes()
        if TRANSACTION_CONTROL.search(body):
            raise MigrationError(f"{path.name}: the runner opens and ends the transaction, not the file")
        migrations.append(Migration(path.name, body))
    if not migrations:
        raise MigrationError(f"no migration files in {directory}")
    return migrations


def migrate(conn: psycopg.Connection, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply what is missing and return the names. Needs an autocommit connection as connector_owner."""
    if not conn.autocommit:
        raise ValueError("migrate needs an autocommit connection, so that each file gets its own transaction")
    migrations = load(directory)
    conn.execute("select pg_advisory_lock(%s)", (MIGRATION_LOCK,))
    try:
        conn.execute(
            """
            create table if not exists public.schema_migration (
                name       text primary key,
                sha256     text not null,
                applied_at timestamptz not null default now()
            )
            """
        )
        applied = conn.execute("select name, sha256 from public.schema_migration order by name").fetchall()
        _check_history(applied, migrations)
        pending = migrations[len(applied) :]
        for migration in pending:
            _apply(conn, migration)
        return [migration.name for migration in pending]
    finally:
        # After a lost connection there is nothing to unlock: the server released the lock.
        if not conn.broken:
            conn.execute("select pg_advisory_unlock(%s)", (MIGRATION_LOCK,))


def _apply(conn: psycopg.Connection, migration: Migration) -> None:
    with conn.transaction():
        before = conn.execute("select pg_current_xact_id()").fetchone()
        conn.execute(migration.body)
        # "commit; begin;" and "commit and chain" leave a transaction open, but it is another one.
        if (
            conn.info.transaction_status != TransactionStatus.INTRANS
            or conn.execute("select pg_current_xact_id()").fetchone() != before
        ):
            raise MigrationError(
                f"{migration.name}: the file ended the transaction of the runner. It is not recorded, "
                "but a part of it may be stored. Check the database by hand."
            )
        conn.execute(
            "insert into public.schema_migration (name, sha256) values (%s, %s)",
            (migration.name, migration.sha256),
        )


def _check_history(applied: list[tuple[str, str]], migrations: list[Migration]) -> None:
    """The applied files must be the first files, unchanged. Checked before anything is applied."""
    for position, (name, sha256) in enumerate(applied):
        if position >= len(migrations) or migrations[position].name != name:
            raise MigrationError(f"{name} was applied, but the file is missing or was renamed")
        if migrations[position].sha256 != sha256:
            raise MigrationError(f"{name} was changed after it was applied. Write a new migration instead.")


if __name__ == "__main__":
    with db.connect(db.OWNER_ROLE) as connection:
        names = migrate(connection)
    print("migrate: " + (", ".join(names) if names else "nothing to do"))
