"""List and replay the events that ran out of tries, for one tenant or one shop.

python -m commerce_connector.dead_events list --shop <id>
python -m commerce_connector.dead_events replay --shop <id> [--error-class temporary]
"""

import argparse
import sys
from uuid import UUID

import psycopg

from commerce_connector import db

SELECTED = """
    tenant_id = %(tenant)s and status = 'dead'
    and (%(shop)s::uuid is null or shop_id = %(shop)s)
    and (%(error_class)s::text is null or error_class = %(error_class)s)
"""


def find_tenant(conn: psycopg.Connection, tenant_id: UUID | None, shop_id: UUID | None) -> UUID | None:
    """The tenant of a shop, or the given tenant if it has a shop. None if there is no such id."""
    for tenant, shop in conn.execute("select tenant_id, shop_id from list_all_shops()"):
        if tenant == tenant_id or shop == shop_id:
            return tenant
    return None


def list_dead(
    conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID | None = None, error_class: str | None = None
) -> list[tuple]:
    """Shop, topic, error class, count and the time of the oldest event."""
    with db.tenant_transaction(conn, tenant_id):
        return conn.execute(
            f"""
            select shop_id, topic, error_class, count(*), min(received_at)
            from raw_event where {SELECTED} group by 1, 2, 3 order by 1, 2, 3
            """,
            {"tenant": tenant_id, "shop": shop_id, "error_class": error_class},
        ).fetchall()


def replay(
    conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID | None = None, error_class: str | None = None
) -> int:
    """Give dead events all their tries again. Safe to repeat: the worker reads the current state."""
    with db.tenant_transaction(conn, tenant_id):
        return conn.execute(
            f"""
            update raw_event
            set status = 'pending', attempts = 0, waits = 0, error_class = null, dead_logged = false,
                next_attempt_at = clock_timestamp()
            where {SELECTED}
            """,
            {"tenant": tenant_id, "shop": shop_id, "error_class": error_class},
        ).rowcount


def main() -> None:
    parser = argparse.ArgumentParser(prog="dead_events", description="List or replay events that ran out of tries.")
    parser.add_argument("command", choices=("list", "replay"))
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--tenant", type=UUID, help="every shop of this tenant")
    scope.add_argument("--shop", type=UUID, help="this shop only")
    parser.add_argument("--error-class", help="only events with this error class")
    arguments = parser.parse_args()
    try:
        with db.connect(deadline_seconds=60) as conn:
            tenant_id = find_tenant(conn, arguments.tenant, arguments.shop)
            if tenant_id is None:
                sys.exit("There is no shop with this id, or no tenant with this id and a shop.")
            selection = (conn, tenant_id, arguments.shop, arguments.error_class)
            if arguments.command == "replay":
                print(f"{replay(*selection)} events will be tried again")
                return
            for shop_id, topic, error_class, count, oldest in list_dead(*selection):
                print(f"shop {shop_id}  {topic}  {error_class}  {count} events, oldest {oldest:%Y-%m-%d %H:%M %Z}")
    except db.SettingsError as error:
        sys.exit(f"The command cannot start: {error}")
    except psycopg.Error as error:
        sys.exit(f"Database error {type(error).__name__} ({error.sqlstate}).")


if __name__ == "__main__":
    main()
