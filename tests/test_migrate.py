"""The migration runner: once, in order, all or nothing per file."""

import tempfile
import threading
from pathlib import Path

from psycopg import errors

from commerce_connector import db
from commerce_connector.migrate import MIGRATION_LOCK, MIGRATIONS_DIR, MigrationError, load, migrate
from support import ScratchDatabaseTest


class MigrateTest(ScratchDatabaseTest):
    def setUp(self) -> None:
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute("drop schema public cascade")
            admin.execute("create schema public authorization pg_database_owner")
        self.owner = self.connect(db.OWNER_ROLE)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.write("0001_first.sql", "create table step (id integer generated always as identity, label text);")
        # Works only after the first file.
        self.write("0002_second.sql", "insert into step (label) values ('second');")

    def write(self, name: str, text: str) -> None:
        (self.folder / name).write_text(text, encoding="utf-8")

    def steps(self) -> list[str]:
        return [label for (label,) in self.owner.execute("select label from step order by id")]

    def recorded(self) -> list[str]:
        return [name for (name,) in self.owner.execute("select name from schema_migration order by name")]

    def test_files_run_in_order_and_are_recorded_with_their_hash(self) -> None:
        self.assertEqual(migrate(self.owner, self.folder), ["0001_first.sql", "0002_second.sql"])
        self.assertEqual(self.steps(), ["second"])
        rows = self.owner.execute("select name, sha256 from schema_migration order by name").fetchall()
        self.assertEqual(rows, [(migration.name, migration.sha256) for migration in load(self.folder)])

    def test_second_run_changes_nothing(self) -> None:
        migrate(self.owner, self.folder)
        before = self.owner.execute("select * from schema_migration order by name").fetchall()
        self.assertEqual(migrate(self.owner, self.folder), [])
        self.assertEqual(self.steps(), ["second"])
        self.assertEqual(self.owner.execute("select * from schema_migration order by name").fetchall(), before)

    def test_only_new_files_are_applied(self) -> None:
        migrate(self.owner, self.folder)
        self.write("0003_third.sql", "insert into step (label) values ('third');")
        self.assertEqual(migrate(self.owner, self.folder), ["0003_third.sql"])
        self.assertEqual(self.steps(), ["second", "third"])

    def test_changed_file_is_refused_before_anything_runs(self) -> None:
        migrate(self.owner, self.folder)
        self.write("0002_second.sql", "insert into step (label) values ('changed');")
        self.write("0003_third.sql", "insert into step (label) values ('third');")
        with self.assertRaisesRegex(MigrationError, "0002_second.sql was changed"):
            migrate(self.owner, self.folder)
        self.assertEqual(self.steps(), ["second"])

    def test_missing_or_renamed_file_is_refused(self) -> None:
        migrate(self.owner, self.folder)
        (self.folder / "0002_second.sql").rename(self.folder / "0002_renamed.sql")
        with self.assertRaisesRegex(MigrationError, "0002_second.sql was applied"):
            migrate(self.owner, self.folder)
        (self.folder / "0002_renamed.sql").unlink()
        with self.assertRaisesRegex(MigrationError, "0002_second.sql was applied"):
            migrate(self.owner, self.folder)

    def test_failed_file_leaves_nothing_behind(self) -> None:
        self.write("0003_broken.sql", "insert into step (label) values ('third'); select 1 / 0;")
        self.write("0004_never.sql", "insert into step (label) values ('fourth');")
        with self.assertRaises(errors.DivisionByZero):
            migrate(self.owner, self.folder)
        self.assertEqual(self.steps(), ["second"])
        self.assertEqual(self.recorded(), ["0001_first.sql", "0002_second.sql"])
        # The lock is free again, and the repaired file runs.
        self.write("0003_broken.sql", "insert into step (label) values ('third');")
        self.assertEqual(migrate(self.owner, self.folder), ["0003_broken.sql", "0004_never.sql"])

    def test_file_and_its_record_are_one_transaction(self) -> None:
        # This file takes its own name in the list, so only the record of the runner fails.
        self.write(
            "0003_third.sql",
            "insert into step (label) values ('third');"
            "insert into public.schema_migration (name, sha256) values ('0003_third.sql', 'x');",
        )
        with self.assertRaises(errors.UniqueViolation):
            migrate(self.owner, self.folder)
        self.assertEqual(self.steps(), ["second"])
        self.assertEqual(self.recorded(), ["0001_first.sql", "0002_second.sql"])

    def test_file_names_need_a_number_without_gaps(self) -> None:
        for name in ("0004_gap.sql", "0002_twice.sql", "third.sql"):
            with self.subTest(name=name):
                self.write(name, "select 1;")
                with self.assertRaisesRegex(MigrationError, "expected a name like"):
                    load(self.folder)
                (self.folder / name).unlink()

    def test_file_must_not_end_the_transaction(self) -> None:
        for statement in ("commit;", "BEGIN;", "  rollback work ;"):
            with self.subTest(statement=statement):
                self.write("0003_third.sql", f"select 1;\n{statement}\n")
                with self.assertRaisesRegex(MigrationError, "opens and ends the transaction"):
                    load(self.folder)

    def test_hidden_end_of_the_transaction_is_found_after_the_file(self) -> None:
        # Forms that the early check does not see.
        forms = {
            "end": "create table hidden (id integer);\nend;",
            "one line": "create table hidden (id integer); commit;",
            "chain": "create table hidden (id integer);\ncommit and chain;",
            "comment": "create table hidden (id integer);\n/* x */ commit;",
            "new transaction": "create table hidden (id integer); commit; begin;",
        }
        self.write("0004_never.sql", "insert into step (label) values ('never');")
        for name, text in forms.items():
            with self.subTest(name):
                self.write("0003_third.sql", text)
                with self.assertRaisesRegex(MigrationError, "0003_third.sql: the file ended the transaction"):
                    migrate(self.owner, self.folder)
                self.assertEqual(self.recorded(), ["0001_first.sql", "0002_second.sql"])
                self.assertEqual(self.steps(), ["second"])
                self.owner.execute("drop table hidden")

    def test_rows_from_before_the_read_number_count_as_oldest(self) -> None:
        # The real files. Release 0003 holds a row, then 0004 comes.
        for file in sorted(MIGRATIONS_DIR.glob("000[123]_*.sql")):
            self.write(file.name, file.read_text(encoding="utf-8"))
        for name in ("0001_first.sql", "0002_second.sql"):
            (self.folder / name).unlink()
        migrate(self.owner, self.folder)
        app = self.connect()
        tenant = app.execute("select uuidv7()").fetchone()[0]
        insert = """
            insert into product
                (tenant_id, shop_id, source_id, title, status, source_status, source_updated_at, fetched_at)
            select tenant_id, id, %s, 'Blue mug', 'active', 'publish', now(), now() from shop
        """
        with db.tenant_transaction(app, tenant):
            app.execute("insert into tenant (id, label) values (%s, 'acme')", (tenant,))
            app.execute(
                """
                insert into shop (tenant_id, platform, base_url, shop_key)
                values (%s, 'woocommerce', 'https://acme.example.com', 'key-acme')
                """,
                (tenant,),
            )
            app.execute(insert, ("P1",))
        migrate(self.owner)
        with db.tenant_transaction(app, tenant):
            self.assertEqual(app.execute("select read_number from product").fetchall(), [(0,)])
            self.assertEqual(app.execute("select nextval('read_number_seq')").fetchone(), (1,))
        with self.assertRaises(errors.NotNullViolation), db.tenant_transaction(app, tenant):
            app.execute(insert, ("P2",))

    def test_empty_folder_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as empty, self.assertRaisesRegex(MigrationError, "no migration files"):
            migrate(self.owner, Path(empty))

    def test_second_runner_waits_for_the_lock(self) -> None:
        holder = self.connect(db.OWNER_ROLE)
        holder.execute("select pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        self.owner.execute("set lock_timeout = '100ms'")
        with self.assertRaises(errors.LockNotAvailable):
            migrate(self.owner, self.folder)
        self.assertIsNone(holder.execute("select to_regclass('public.step')").fetchone()[0])

    def test_two_runners_apply_each_file_once(self) -> None:
        results: list[list[str]] = []
        connections = [self.owner, self.connect(db.OWNER_ROLE)]
        threads = [
            threading.Thread(target=lambda conn=conn: results.append(migrate(conn, self.folder)))
            for conn in connections
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertCountEqual(results, [["0001_first.sql", "0002_second.sql"], []])
        self.assertEqual(self.steps(), ["second"])
