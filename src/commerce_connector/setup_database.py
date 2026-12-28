"""Create the roles and the database. Needs a superuser; run it once, before the migrations.

This is not a migration, because the migrations run as connector_owner and that role cannot
create a role with BYPASSRLS. A second run changes nothing except that it sets the role
attributes and passwords again.
"""

import psycopg
from psycopg import sql

from commerce_connector import db

ROLE_ATTRIBUTES = {
    db.OWNER_ROLE: "login nosuperuser nobypassrls nocreatedb nocreaterole noreplication",
    db.APP_ROLE: "login nosuperuser nobypassrls nocreatedb nocreaterole noreplication",
    # Owns the router functions, which run before the tenant is known. Nobody can log in as this role.
    db.ROUTER_ROLE: "nologin nosuperuser bypassrls nocreatedb nocreaterole noreplication",
}

# Any fixed number works. It only has to differ from other advisory locks in the maintenance database.
SETUP_LOCK = 7_301_001


class SetupError(Exception):
    """The server is in a state that this step does not repair on its own."""


def setup_database(dbname: str) -> None:
    with db.connect(db.ADMIN_ROLE, dbname="postgres") as admin:
        # Roles belong to the whole server, so two setups at once would collide.
        admin.execute("select pg_advisory_lock(%s)", (SETUP_LOCK,))
        for role, attributes in ROLE_ATTRIBUTES.items():
            _ensure_role(admin, role, attributes)
        _check_app_memberships(admin)

        # connector_owner must hand the router functions to connector_router, which needs the right to
        # switch to that role. Without INHERIT, ordinary statements of the owner stay under the policies.
        admin.execute(
            sql.SQL("grant {} to {} with inherit false, set true, admin false").format(
                sql.Identifier(db.ROUTER_ROLE), sql.Identifier(db.OWNER_ROLE)
            )
        )

        database = sql.Identifier(dbname)
        found = admin.execute(
            "select datdba::regrole::text from pg_database where datname = %s", (dbname,)
        ).fetchone()
        if found and found[0] != db.OWNER_ROLE:
            raise SetupError(
                f"database {dbname} belongs to {found[0]}, not to {db.OWNER_ROLE}. "
                "Set CONNECTOR_DB_NAME to another name, or change the owner."
            )
        if not found:
            admin.execute(sql.SQL("create database {} owner {}").format(database, sql.Identifier(db.OWNER_ROLE)))
        # By default every role may connect and create temporary tables.
        admin.execute(sql.SQL("revoke all on database {} from public").format(database))
        admin.execute(sql.SQL("grant connect on database {} to {}").format(database, sql.Identifier(db.APP_ROLE)))


def _check_app_memberships(admin: psycopg.Connection) -> None:
    """A role that connector_app belongs to could carry it past the policies."""
    roles = admin.execute(
        "select roleid::regrole::text from pg_auth_members where member = %s::regrole order by 1", (db.APP_ROLE,)
    ).fetchall()
    if roles:
        names = ", ".join(name for (name,) in roles)
        raise SetupError(f"{db.APP_ROLE} must not be a member of any role. Revoke: {names}")


def _ensure_role(admin: psycopg.Connection, role: str, attributes: str) -> None:
    name = sql.Identifier(role)
    if not admin.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone():
        admin.execute(sql.SQL("create role {}").format(name))
    admin.execute(sql.SQL("alter role {} with {}").format(name, sql.SQL(attributes)))
    if role in db.PASSWORD_VARIABLES:
        # Hash here, so that the plain password cannot reach a server log.
        hashed = admin.pgconn.encrypt_password(db.password(role).encode(), role.encode(), b"scram-sha-256")
        admin.execute(sql.SQL("alter role {} password {}").format(name, sql.Literal(hashed.decode())))


if __name__ == "__main__":
    setup_database(db.database_name())
    print(f"setup: roles and database {db.database_name()} are ready")
