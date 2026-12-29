"""Keys, forbidden columns and the rights of the roles."""

import re

import psycopg
from psycopg import errors

from commerce_connector import db
from support import TENANT_TABLES, MigratedDatabaseTest

# Names of personal data (docs/data-model.md, "What is not stored"). Parts of a column name.
FORBIDDEN_PARTS = re.compile(
    r"mail|phone|mobile|address|customer|birth|browser|user_?agent"
    r"|(^|_)(name|firstname|lastname|fullname|surname|street|city|zip|postcode|postal|ip|note|notes|payload|body|metadata)(_|$)"
)
# Free-form types could hide personal fields that no column name shows.
FORBIDDEN_TYPES = {"json", "jsonb", "xml", "hstore"}
COLUMN_EXCEPTIONS = {("schema_migration", "name")}  # the name of a migration file

# Unique keys without tenant_id. Add a name here only with a reason.
GLOBAL_KEYS = {
    "shop_base_url_key",  # a shop belongs to one tenant in the whole system
    "shop_platform_shop_key_key",  # the intake must find one shop before it knows the tenant
}
# A primary key shows that an id exists, but only to somebody who already knows the random id (ADR 0001).
PRIMARY_KEYS = {f"{table}_pkey" for table in TENANT_TABLES}


def forbidden_columns(conn: psycopg.Connection) -> set[tuple[str, str]]:
    rows = conn.execute(
        """
        select table_name, column_name, udt_name from information_schema.columns
        where table_schema not in ('pg_catalog', 'information_schema')
        """
    ).fetchall()
    return {
        (table, column)
        for table, column, kind in rows
        if (FORBIDDEN_PARTS.search(column.lower()) or kind in FORBIDDEN_TYPES)
        and (table, column) not in COLUMN_EXCEPTIONS
    }


class ForbiddenColumnTest(MigratedDatabaseTest):
    def test_no_column_for_personal_data(self) -> None:
        self.assertEqual(forbidden_columns(self.connect(db.ADMIN_ROLE)), set())

    def test_check_reports_such_columns(self) -> None:
        columns = ("name text", "first_name text", "billing_address text", "email text", "e_mail text")
        columns += ("phone_number text", "customer_id text", "note text", "ip inet", "extra jsonb")
        admin = self.connect(db.ADMIN_ROLE)
        with admin.transaction(force_rollback=True):
            admin.execute(f"alter table shop_order {', '.join(f'add {column}' for column in columns)}")
            expected = {("shop_order", column.split()[0]) for column in columns}
            self.assertEqual(forbidden_columns(admin), expected)


class KeyTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_tenant("acme")
        self.first = self.add_shop(self.acme, "acme-first")
        self.second = self.add_shop(self.acme, "acme-second")

    def test_variant_cannot_point_to_a_product_of_another_shop(self) -> None:
        product = self.add_product(self.acme, self.first)
        with self.assertRaises(errors.ForeignKeyViolation):
            self.add_variant(self.acme, self.second, product)
        self.add_variant(self.acme, self.first, product)

    def test_two_shops_can_hold_the_same_source_id(self) -> None:
        for shop in (self.first, self.second):
            product = self.add_product(self.acme, shop, "P1")
            self.add_variant(self.acme, shop, product, "V1")
            self.add_order(self.acme, shop, "O1")
            self.add_level(self.acme, shop)
            self.add_event(self.acme, shop, "D1")
            self.add_credential(self.acme, shop)
        for table in ("shop_credential", "product", "variant", "shop_order", "inventory_level", "raw_event"):
            with self.subTest(table=table):
                self.assertEqual(self.as_tenant(self.acme, f"select count(*) from {table}"), [(2,)])

    def test_one_shop_holds_a_source_id_once(self) -> None:
        product = self.add_product(self.acme, self.first)
        order = self.add_order(self.acme, self.first)
        self.add_variant(self.acme, self.first, product)
        self.add_line(self.acme, order)
        self.add_level(self.acme, self.first)
        self.add_event(self.acme, self.first, "D1")
        self.add_credential(self.acme, self.first)
        attempts = {
            "shop_credential": lambda: self.add_credential(self.acme, self.first),
            "product": lambda: self.add_product(self.acme, self.first),
            "variant": lambda: self.add_variant(self.acme, self.first, product),
            "shop_order": lambda: self.add_order(self.acme, self.first),
            "order_line": lambda: self.add_line(self.acme, order),
            "inventory_level": lambda: self.add_level(self.acme, self.first),
            "raw_event": lambda: self.add_event(self.acme, self.first, "D1"),
        }
        for table, attempt in attempts.items():
            with self.subTest(table=table), self.assertRaises(errors.UniqueViolation):
                attempt()

    def connect_shop(self, tenant_id, platform: str, base_url: str, shop_key: str) -> None:
        self.as_tenant(
            tenant_id,
            "insert into shop (tenant_id, platform, base_url, shop_key) values (%s, %s, %s, %s)",
            (tenant_id, platform, base_url, shop_key),
        )

    def test_shop_address_cannot_be_connected_twice(self) -> None:
        example = self.add_tenant("example-co")
        address = "https://acme-first.example.com"
        for tenant in (self.acme, example):
            for platform in ("woocommerce", "shopify"):
                with self.subTest(tenant=tenant, platform=platform), self.assertRaises(errors.UniqueViolation):
                    self.connect_shop(tenant, platform, address, "another-key")

    def test_shop_key_is_unique_per_platform(self) -> None:
        example = self.add_tenant("example-co")
        with self.assertRaises(errors.UniqueViolation):
            self.connect_shop(example, "woocommerce", "https://new.example.com", "key-acme-first")
        self.connect_shop(example, "shopify", "https://new.example.com", "key-acme-first")

    def test_unknown_kind_or_grant_is_refused(self) -> None:
        shopify = self.add_shop(self.acme, "acme-shopify", platform="shopify")
        statements = [
            ("update shop_credential set kind = 'password'", None),
            ("update shop set access_grant = 'password' where id = %s", self.first),
            ("update shop set access_grant = 'client_credentials' where id = %s", self.first),
            ("update shop set access_grant = 'key_pair' where id = %s", shopify),
        ]
        self.add_credential(self.acme, self.first)
        for statement, shop in statements:
            with self.subTest(statement=statement), self.assertRaises(errors.CheckViolation):
                self.as_tenant(self.acme, statement, (shop,) if shop else ())

    def test_address_that_is_not_normalised_is_refused(self) -> None:
        addresses = ("https://ACME-first.example.com", "https://acme-first.example.com/", "acme-first.example.com")
        addresses += ("https://user@acme-first.example.com", "https://acme-first.example.com?a=1", "https://a.example.com/b/")
        for address in addresses:
            with self.subTest(address=address), self.assertRaises(errors.CheckViolation):
                self.connect_shop(self.acme, "woocommerce", address, "another-key")
        self.connect_shop(self.acme, "woocommerce", "https://acme-first.example.com:8443/Shop", "another-key")

    def test_foreign_keys_and_unique_keys_contain_the_tenant(self) -> None:
        keys = self.connect(db.ADMIN_ROLE).execute(
            """
            select k.conname, k.contype::text,
                   (select array_agg(a.attname::text) from pg_attribute a
                    where a.attrelid = k.conrelid and a.attnum = any (k.conkey))
            from pg_constraint k
            join pg_class c on c.oid = k.conrelid
            where c.relname = any (%s) and k.contype in ('f', 'u', 'p')
            """,
            (list(TENANT_TABLES),),
        ).fetchall()
        self.assertTrue(keys)
        without_tenant = {name for name, _, columns in keys if "tenant_id" not in columns}
        self.assertEqual(without_tenant, GLOBAL_KEYS | PRIMARY_KEYS)
        # A unique index without a constraint would escape the check above.
        loose = self.connect(db.ADMIN_ROLE).execute(
            """
            select i.indexrelid::regclass::text from pg_index i
            join pg_class c on c.oid = i.indrelid
            where c.relname = any (%s) and i.indisunique
              and not exists (select from pg_constraint k where k.conindid = i.indexrelid and k.contype in ('p', 'u'))
            """,
            (list(TENANT_TABLES),),
        ).fetchall()
        self.assertEqual(loose, [])


class RoleTest(MigratedDatabaseTest):
    def rights(self, role: str) -> dict[str, set[str]]:
        """Every right on a table or a column of the schema, by table."""
        rows = self.connect(db.ADMIN_ROLE).execute(
            """
            select c.relname, x.privilege_type from pg_class c
            join pg_namespace n on n.oid = c.relnamespace and n.nspname = 'public'
            cross join lateral aclexplode(c.relacl) x
            where x.grantee = %(role)s::regrole
            union
            select c.relname, x.privilege_type || ' ' || a.attname from pg_class c
            join pg_attribute a on a.attrelid = c.oid
            cross join lateral aclexplode(a.attacl) x
            where x.grantee = %(role)s::regrole and c.relnamespace = 'public'::regnamespace
            """,
            {"role": role},
        ).fetchall()
        result: dict[str, set[str]] = {}
        for table, right in rows:
            result.setdefault(table, set()).add(right)
        return result

    def test_rights_of_the_application(self) -> None:
        expected = {table: {"SELECT", "INSERT", "UPDATE"} for table in TENANT_TABLES}
        expected["order_line"].add("DELETE")
        expected["rate_reservation"].add("DELETE")
        # USAGE without UPDATE: the application takes numbers but cannot set the sequence back.
        expected["read_number_seq"] = {"USAGE"}
        self.assertEqual(self.rights(db.APP_ROLE), expected)

    def test_rights_of_the_router(self) -> None:
        expected = {"shop": {"SELECT", "UPDATE last_claimed_at"}, "raw_event": {"SELECT", "UPDATE"}}
        expected["reconciliation_run"] = {"SELECT"}
        self.assertEqual(self.rights(db.ROUTER_ROLE), expected)

    def test_role_attributes(self) -> None:
        rows = self.connect(db.ADMIN_ROLE).execute(
            """
            select rolname, rolcanlogin, rolbypassrls,
                   rolsuper or rolcreaterole or rolcreatedb or rolreplication
            from pg_roles where rolname = any (%s) order by rolname
            """,
            ([db.APP_ROLE, db.OWNER_ROLE, db.ROUTER_ROLE],),
        ).fetchall()
        expected = [
            ("connector_app", True, False, False),
            ("connector_owner", True, False, False),
            ("connector_router", False, True, False),
        ]
        self.assertEqual(rows, expected)

    def test_application_is_member_of_no_role(self) -> None:
        for role in (db.OWNER_ROLE, db.ROUTER_ROLE):
            with self.subTest(role=role), self.assertRaises(errors.InsufficientPrivilege):
                self.app.execute(f"set role {role}")
        memberships = self.connect(db.ADMIN_ROLE).execute(
            "select roleid::regrole::text from pg_auth_members where member = 'connector_app'::regrole"
        )
        self.assertEqual(memberships.fetchall(), [])

    def test_owned_objects(self) -> None:
        rows = self.connect(db.ADMIN_ROLE).execute(
            """
            select relowner::regrole::text, relname from pg_class where relnamespace = 'public'::regnamespace
            union all
            select proowner::regrole::text, proname from pg_proc where pronamespace = 'public'::regnamespace
            """
        ).fetchall()
        by_owner = {role: {name for owner, name in rows if owner == role} for role, _ in rows}
        self.assertEqual(set(by_owner), {db.OWNER_ROLE, db.ROUTER_ROLE})
        self.assertEqual(
            by_owner[db.ROUTER_ROLE],
            {"find_shop", "claim_event", "list_all_shops", "take_unlogged_dead", "shops_due"},
        )

    def test_application_cannot_create_objects(self) -> None:
        for statement in ("create table t (id int)", "create temporary table t (id int)", "create schema s"):
            with self.subTest(statement=statement), self.assertRaises(errors.InsufficientPrivilege):
                self.app.execute(statement)
