"""Tenant A never sees or changes rows of tenant B (failure modes F01, F02 and F03)."""

import uuid

import psycopg
from psycopg import errors, sql

from commerce_connector import db
from support import TENANT_TABLES, MigratedDatabaseTest

# Tables without a tenant. Add a name here only with a reason.
POLICY_EXCEPTIONS = {
    "schema_migration",  # the list of applied files; connector_app has no rights on it
}

# The policy of ADR 0001 as Postgres prints it.
POLICY = "({column} = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)"


def tables_without_tenant_policy(conn: psycopg.Connection) -> set[str]:
    """Every table-like object that does not have exactly the policy of ADR 0001."""
    relations = conn.execute(
        """
        select c.relname, c.relkind, c.relrowsecurity and c.relforcerowsecurity,
               array(
                   select row(p.polcmd, p.polpermissive, p.polroles = '{0}',
                              pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid))::text
                   from pg_policy p where p.polrelid = c.oid
               ),
               array(
                   select row('*'::"char", true, true, e.expression, e.expression)::text
                   from (select replace(%s, '{column}',
                                        case c.relname when 'tenant' then 'id' else 'tenant_id' end)) e(expression)
               ),
               exists (
                   select from pg_attribute a
                   where a.attrelid = c.oid and a.attnotnull
                     and a.attname = case c.relname when 'tenant' then 'id' else 'tenant_id' end
               )
        from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname not in ('pg_catalog', 'information_schema', 'pg_toast')
          -- Also views and foreign tables: they cannot have a policy, so they need a decision.
          and c.relkind in ('r', 'p', 'v', 'm', 'f')
        """,
        (POLICY,),
    ).fetchall()
    return {
        name
        for name, kind, forced, policies, expected, has_tenant in relations
        if name not in POLICY_EXCEPTIONS
        and not (kind in ("r", "p") and forced and policies == expected and has_tenant)
    }


class TenantIsolationTest(MigratedDatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_everything("acme")
        self.example = self.add_everything("example-co")

    def test_tests_run_as_the_application_role(self) -> None:
        role = self.app.execute(
            "select current_user, session_user, rolsuper, rolbypassrls from pg_roles where rolname = current_user"
        ).fetchone()
        self.assertEqual(role, ("connector_app", "connector_app", False, False))

    def test_query_without_filter_shows_own_rows_only(self) -> None:
        for table in TENANT_TABLES:
            with self.subTest(table=table):
                rows = self.as_tenant(self.acme["tenant"], f"select id from {table}")
                self.assertEqual(rows, [(self.acme[table],)])

    def test_asking_for_a_foreign_id_shows_nothing(self) -> None:
        for table in TENANT_TABLES:
            with self.subTest(table=table):
                query = f"select id from {table} where id = %s"
                self.assertEqual(self.as_tenant(self.acme["tenant"], query, (self.example[table],)), [])

    def test_no_tenant_means_no_rows(self) -> None:
        for table in TENANT_TABLES:
            with self.subTest(table=table):
                self.assertEqual(self.app.execute(f"select id from {table}").fetchall(), [])

    def test_no_tenant_means_no_insert(self) -> None:
        with self.assertRaisesRegex(errors.InsufficientPrivilege, "row-level security"):
            self.app.execute("insert into tenant (label) values ('acme')")

    def test_update_without_filter_changes_own_rows_only(self) -> None:
        for table in TENANT_TABLES:
            with self.subTest(table=table):
                rows = self.as_tenant(self.acme["tenant"], f"update {table} set id = id returning id")
                self.assertEqual(rows, [(self.acme[table],)])

    def test_row_cannot_be_moved_to_another_tenant(self) -> None:
        for table in TENANT_TABLES:
            column = "id" if table == "tenant" else "tenant_id"
            with self.subTest(table=table), self.assertRaisesRegex(errors.InsufficientPrivilege, "row-level security"):
                self.as_tenant(self.acme["tenant"], f"update {table} set {column} = %s", (self.example["tenant"],))

    def test_insert_for_another_tenant_is_refused(self) -> None:
        for table in TENANT_TABLES:
            # A full copy of an own row with only the tenant changed, so nothing but the policy can refuse it.
            # The policy is checked before the unique keys and the foreign keys.
            changed = {"id": self.example["tenant"]} if table == "tenant" else {"tenant_id": self.example["tenant"]}
            with self.subTest(table=table), self.assertRaisesRegex(errors.InsufficientPrivilege, "row-level security"):
                with db.tenant_transaction(self.app, self.acme["tenant"]):
                    row = self.app.execute(f"select * from {table}")
                    names = [column.name for column in row.description]
                    values = dict(zip(names, row.fetchone(), strict=True)) | changed
                    self.app.execute(
                        sql.SQL("insert into {} ({}) values ({})").format(
                            sql.Identifier(table),
                            sql.SQL(", ").join(map(sql.Identifier, names)),
                            sql.SQL(", ").join(sql.Placeholder() * len(names)),
                        ),
                        list(values.values()),
                    )

    def test_delete_without_filter_removes_own_rows_only(self) -> None:
        for table in ("order_line", "rate_reservation"):
            with self.subTest(table=table):
                rows = self.as_tenant(self.acme["tenant"], f"delete from {table} returning id")
                self.assertEqual(rows, [(self.acme[table],)])
                self.assertEqual(len(self.as_tenant(self.example["tenant"], f"select id from {table}")), 1)

    def test_other_tables_cannot_be_deleted_from_or_truncated(self) -> None:
        for table in TENANT_TABLES:
            statements = [f"truncate {table} cascade"]
            if table not in ("order_line", "rate_reservation"):
                statements.append(f"delete from {table}")
            for statement in statements:
                with self.subTest(statement=statement):
                    with self.assertRaisesRegex(errors.InsufficientPrivilege, "permission denied"):
                        self.as_tenant(self.acme["tenant"], statement)

    def test_foreign_key_cannot_reach_another_tenant(self) -> None:
        acme, example = self.acme, self.example
        attempts = {
            "credential to shop": lambda: self.add_credential(acme["tenant"], example["shop"]),
            "event to shop": lambda: self.add_event(acme["tenant"], example["shop"], "D2"),
            "product to shop": lambda: self.add_product(acme["tenant"], example["shop"], "P2"),
            "variant to product": lambda: self.add_variant(acme["tenant"], acme["shop"], example["product"], "V2"),
            "order to shop": lambda: self.add_order(acme["tenant"], example["shop"], "O2"),
            "line to order": lambda: self.add_line(acme["tenant"], example["shop_order"], "L2"),
            "stock to shop": lambda: self.add_level(acme["tenant"], example["shop"]),
        }
        for name, attempt in attempts.items():
            with self.subTest(name), self.assertRaises(errors.ForeignKeyViolation):
                attempt()

    def test_policy_applies_to_the_owner_of_the_tables(self) -> None:
        owner = self.connect(db.OWNER_ROLE)
        for table in TENANT_TABLES:
            with self.subTest(table=table):
                self.assertEqual(owner.execute(f"select id from {table}").fetchall(), [])


class TenantTransactionTest(MigratedDatabaseTest):
    """One connection serves several tenants in turn, as in a pool."""

    def setUp(self) -> None:
        super().setUp()
        self.acme = self.add_tenant("acme")
        self.example = self.add_tenant("example-co")

    def visible(self) -> list[tuple]:
        return self.app.execute("select id from tenant").fetchall()

    def test_tenant_ends_with_commit(self) -> None:
        with db.tenant_transaction(self.app, self.acme):
            self.assertEqual(self.visible(), [(self.acme,)])
        self.assertEqual(self.visible(), [])

    def test_tenant_ends_with_rollback(self) -> None:
        with self.assertRaises(ZeroDivisionError), db.tenant_transaction(self.app, self.acme):
            self.app.execute("update tenant set label = 'changed'")
            raise ZeroDivisionError
        self.assertEqual(self.visible(), [])
        self.assertEqual(self.as_tenant(self.acme, "select label from tenant"), [("acme",)])

    def test_next_tenant_sees_own_rows_only(self) -> None:
        for tenant in (self.acme, self.example, self.acme):
            with db.tenant_transaction(self.app, tenant):
                self.assertEqual(self.visible(), [(tenant,)])

    def test_open_transaction_is_refused(self) -> None:
        with self.app.transaction():
            with self.assertRaises(RuntimeError), db.tenant_transaction(self.app, self.acme):
                self.fail("the block must not run")
            self.assertEqual(self.visible(), [])

    def test_only_a_uuid_is_accepted(self) -> None:
        for value in (None, "", str(self.acme)):
            with self.subTest(value=value), self.assertRaises(TypeError):
                with db.tenant_transaction(self.app, value):
                    self.fail("the block must not run")

    def test_unknown_tenant_sees_nothing(self) -> None:
        self.assertEqual(self.as_tenant(uuid.uuid4(), "select id from tenant"), [])


class PolicyCheckTest(MigratedDatabaseTest):
    """The check that fails when somebody adds a table and forgets the policy."""

    def assert_check_reports(self, name: str, *statements: str) -> None:
        admin = self.connect(db.ADMIN_ROLE)
        with admin.transaction(force_rollback=True):
            for statement in statements:
                admin.execute(statement)
            self.assertEqual(tables_without_tenant_policy(admin), {name})

    def test_every_table_has_the_policy(self) -> None:
        self.assertEqual(tables_without_tenant_policy(self.connect(db.ADMIN_ROLE)), set())

    def test_the_known_tables_are_there(self) -> None:
        rows = self.connect(db.ADMIN_ROLE).execute("select tablename from pg_tables where schemaname = 'public'")
        self.assertEqual({name for (name,) in rows}, {*TENANT_TABLES, *POLICY_EXCEPTIONS})

    def test_new_table_without_policy_is_reported(self) -> None:
        self.assert_check_reports("forgotten", "create table forgotten (tenant_id uuid not null)")

    def test_new_table_without_tenant_column_is_reported(self) -> None:
        self.assert_check_reports("forgotten", "create table forgotten (id uuid)")

    def test_new_table_in_another_schema_is_reported(self) -> None:
        self.assert_check_reports("forgotten", "create schema other", "create table other.forgotten (tenant_id uuid)")

    def test_view_is_reported(self) -> None:
        # A view reads with the rights of its owner, so it can go around the policies.
        self.assert_check_reports("all_shops", "create view all_shops as select * from shop")

    def test_weakened_policy_is_reported(self) -> None:
        cases = {
            "not forced": "alter table product no force row level security",
            "disabled": "alter table product disable row level security",
            "second policy": "create policy extra on product using (true)",
            "open for writing": "alter policy tenant_isolation on product with check (true)",
            "open for reading": "alter policy tenant_isolation on product using (true)",
            "one role only": "alter policy tenant_isolation on product to connector_app",
        }
        for name, statement in cases.items():
            with self.subTest(name):
                self.assert_check_reports("product", statement)
