"""Encrypt every stored secret again with the first key of the list (ADR 0001, section 5).

python -m commerce_connector.rotate_keys          encrypt again, then count
python -m commerce_connector.rotate_keys --count  count only

Before this runs, every process must have the list with the new key in front. The job ends with the keys that stay
and the keys that can be removed, by their place in the list and their id. Check that the new key is the one that
stays: with a list in the wrong order, the old key stays and nothing changes. The job can be stopped and started
again at any time: a row that already uses the new key is left alone.
"""

import argparse
import logging
import sys
from dataclasses import dataclass
from uuid import UUID

import psycopg

from commerce_connector import credentials, db
from commerce_connector.secret_box import SecretBox, SecretBoxError

LOCK_TIMEOUT_MS = 30_000  # longer than a token request can hold the lock
SHOP_DEADLINE_SECONDS = 60

logger = logging.getLogger("commerce_connector.rotate_keys")


@dataclass
class Result:
    changed: int = 0
    unreadable: int = 0  # rows
    busy: int = 0  # shops


def rotate(box: SecretBox, dbname: str | None = None) -> Result:
    """Shop by shop, each one in its own transaction."""
    result = Result()
    for tenant_id, shop_id in _all_shops(dbname):
        try:
            changed, unreadable = _rotate_shop(box, tenant_id, shop_id, dbname)
        except psycopg.errors.LockNotAvailable:
            logger.warning("shop %s: its credentials are in use, run the job again", shop_id)
            result.busy += 1
            continue
        result.changed += changed
        result.unreadable += unreadable
    return result


def _all_shops(dbname: str | None) -> list[tuple[UUID, UUID]]:
    with _connect(dbname) as conn:
        return conn.execute("select tenant_id, shop_id from list_all_shops()").fetchall()


def _connect(dbname: str | None) -> psycopg.Connection:
    return db.connect(
        db.APP_ROLE,
        dbname,
        idle_in_transaction_timeout_ms=SHOP_DEADLINE_SECONDS * 1000,
        deadline_seconds=SHOP_DEADLINE_SECONDS,
    )


def _rotate_shop(box: SecretBox, tenant_id: UUID, shop_id: UUID, dbname: str | None) -> tuple[int, int]:
    changed = unreadable = 0
    with _connect(dbname) as conn, db.tenant_transaction(conn, tenant_id):
        conn.execute("select set_config('lock_timeout', %s, true)", (str(LOCK_TIMEOUT_MS),))
        # The lock comes before the read. Otherwise a token pair that is saved in between would be replaced by
        # the older one. The row locks do the same for a writer that does not know this lock.
        credentials.lock(conn, shop_id)
        rows = conn.execute(
            """
            select id, kind, key_id, ciphertext from shop_credential
            where tenant_id = %s and shop_id = %s and key_id <> %s
            order by kind for update
            """,
            (tenant_id, shop_id, box.key_id),
        ).fetchall()
        for row_id, kind, key_id, ciphertext in rows:
            try:
                secret = box.decrypt(ciphertext, tenant_id, shop_id, kind)
            except SecretBoxError as error:
                logger.error("shop %s: %s (key id %s) was not changed: %s", shop_id, kind, key_id, error)
                unreadable += 1
                continue
            conn.execute(
                "update shop_credential set ciphertext = %s, key_id = %s where tenant_id = %s and id = %s",
                (box.encrypt(secret, tenant_id, shop_id, kind), box.key_id, tenant_id, row_id),
            )
            changed += 1
    return changed, unreadable


def count_old(box: SecretBox, dbname: str | None = None) -> dict[UUID, int]:
    """For every tenant with a shop: how many rows do not use the first key. Zeros are listed too."""
    counts = {}
    for tenant_id in dict.fromkeys(tenant for tenant, _ in _all_shops(dbname)):
        with _connect(dbname) as conn, db.tenant_transaction(conn, tenant_id):
            counts[tenant_id] = conn.execute(
                "select count(*) from shop_credential where tenant_id = %s and key_id <> %s", (tenant_id, box.key_id)
            ).fetchone()[0]
    return counts


def verdict(box: SecretBox) -> str:
    """Which keys may go, once the count is zero. Names them by place and id, because a key is a secret."""
    if len(box.key_ids) == 1:
        return f"There is only one key in the list (id {box.key_id}). No key can be removed."
    old = [f"key {place} (id {key_id})" for place, key_id in enumerate(box.key_ids, 1) if key_id != box.key_id]
    if not old:
        return f"All places of the list hold the same key (id {box.key_id}). It must stay."
    return f"Keep key 1 (id {box.key_id}), which encrypts everything now. Can be removed: {', '.join(old)}."


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="rotate_keys", description="Encrypt all stored secrets with the first key.")
    parser.add_argument("--count", action="store_true", help="change nothing, only count")
    arguments = parser.parse_args()
    try:
        box = SecretBox.from_environment()
        if not arguments.count:
            result = rotate(box)
            print(f"{result.changed} rows changed, {result.unreadable} unreadable, {result.busy} shops in use")
        counts = count_old(box)
    except (db.SettingsError, SecretBoxError) as error:
        sys.exit(f"The job cannot start: {error}")
    except psycopg.Error as error:
        sys.exit(f"Database error {type(error).__name__} ({error.sqlstate}). Run the job again.")
    for tenant_id, count in counts.items():
        print(f"tenant {tenant_id}: {count} rows use another key than {box.key_id}")
    if any(counts.values()):
        sys.exit("Keep the old keys: some rows still need them, or cannot be read.")
    print(verdict(box))


if __name__ == "__main__":
    main()
