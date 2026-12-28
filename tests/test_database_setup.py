"""Settings, the setup step and the Postgres image."""

import os
import re
import unittest
from pathlib import Path
from unittest import mock

from commerce_connector import db
from commerce_connector.setup_database import setup_database
from support import ScratchDatabaseTest

ROOT = Path(__file__).resolve().parent.parent


class SettingsTest(unittest.TestCase):
    def test_default_password_is_for_this_machine_only(self) -> None:
        with mock.patch.dict(os.environ, {"CONNECTOR_DB_HOST": "db.example.com"}, clear=True):
            for role, variable in db.PASSWORD_VARIABLES.items():
                with self.subTest(role=role), self.assertRaisesRegex(RuntimeError, variable):
                    db.password(role)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(db.password(db.APP_ROLE), db.DEFAULT_PASSWORD)

    def test_ci_and_compose_use_the_same_pinned_image(self) -> None:
        image = re.compile(r"image: (postgres:\S+)")
        compose = image.findall((ROOT / "compose.yaml").read_text(encoding="utf-8"))
        workflow = image.findall((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        self.assertEqual(len(compose), 1)
        self.assertEqual(compose, workflow)
        self.assertRegex(compose[0], r"^postgres:18\.\d+-\w+@sha256:[0-9a-f]{64}$")

    def test_compose_port_is_bound_to_this_machine(self) -> None:
        text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn('- "127.0.0.1:${CONNECTOR_DB_PORT:-55440}:5432"', text)


class SetupTest(ScratchDatabaseTest):
    def test_server_is_postgres_18(self) -> None:
        self.assertEqual(self.app_version() // 10000, 18)

    def app_version(self) -> int:
        return self.connect().info.server_version

    def test_second_setup_is_harmless(self) -> None:
        setup_database(self.dbname)
        self.assertEqual(self.connect().execute("select current_user").fetchone(), (db.APP_ROLE,))

    def test_owner_gets_no_router_rights_without_asking(self) -> None:
        row = self.connect(db.ADMIN_ROLE).execute(
            """
            select inherit_option, set_option, admin_option from pg_auth_members
            where roleid = 'connector_router'::regrole and member = 'connector_owner'::regrole
            """
        ).fetchall()
        self.assertEqual(row, [(False, True, False)])
