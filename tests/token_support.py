"""Shared by the tests of tokens: a fake Shopify, shops, and a search for secrets in every log and error."""

import io
import logging
import os
import select
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from cryptography.fernet import Fernet

from commerce_connector import db, tokens
from commerce_connector.credentials import SHOPIFY_SECRET_VARIABLE
from commerce_connector.secret_box import KEYS_VARIABLE, Secret, SecretBox
from commerce_connector.shopify_oauth import CLIENT_ID_VARIABLE
from fake_shopify import MARK, FakeShopify
from leaks import error_of
from support import MigratedDatabaseTest


def new_key() -> Secret:
    return Secret(Fernet.generate_key().decode())


class TokenTest(MigratedDatabaseTest):
    """Every test also fails if a secret of the fake server reaches any log, at any level."""

    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeShopify()
        self.addCleanup(self.fake.close)
        self.key = new_key()
        self.box = SecretBox([self.key])
        self.provider = self.new_provider()
        self.acme = self.add_tenant("acme")
        self.log = io.StringIO()
        root, handler = logging.getLogger(), logging.StreamHandler(self.log)
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(self.check_log)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)

    def check_log(self) -> None:
        self.assertNotIn(MARK, self.log.getvalue())
        self.assertNotIn(self.key.reveal(), self.log.getvalue())

    def new_provider(self, box: SecretBox | None = None, **settings) -> tokens.TokenProvider:
        return tokens.TokenProvider(
            box or self.box, self.fake.app, self.fake.http(), tokens.Settings(**settings), self.dbname
        )

    def fails(self, kind: type[Exception], act: Callable[[], object], text: str = "") -> Exception:
        """The call raises exactly this class, and its traceback shows no secret, not even in local variables."""
        error, shown = error_of(act)
        self.assertNotIn(MARK, shown)
        self.assertIs(type(error), kind, shown)
        if text:
            self.assertRegex(str(error), text)
        return error

    def add_shopify(self, name: str = "acme", grant: str | None = "client_credentials", tenant: UUID | None = None):
        tenant = tenant or self.acme
        domain = f"{name}.myshopify.com"
        return self.as_tenant(
            tenant,
            """
            insert into shop (tenant_id, platform, base_url, shop_key, access_grant)
            values (%s, 'shopify', %s, %s, %s) returning id
            """,
            (tenant, f"https://{domain}", domain, grant),
        )[0][0]

    def connected(self, name: str = "acme") -> UUID:
        """A shop with a token pair from a code. The requests of the fake server are cleared."""
        shop = self.add_shopify(name, None)
        self.provider.authorize_with_code(self.acme, shop, self.fake.new_code(f"{name}.myshopify.com"))
        self.fake.requests.clear()
        return shop

    def use_up(self, shop: UUID) -> None:
        self.as_tenant(
            self.acme,
            "update shop_credential set expires_at = now() - interval '1 minute' where shop_id = %s",
            (shop,),
        )

    def shop(self, shop: UUID, columns: str = "status") -> object:
        row = self.as_tenant(self.acme, f"select {columns} from shop where id = %s", (shop,))[0]
        return row[0] if len(row) == 1 else row

    def rows(self) -> list[tuple]:
        """Every stored credential, as superuser."""
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            query = "select shop_id, kind, key_id, ciphertext from shop_credential order by 1, 2"
            return admin.execute(query).fetchall()

    def start(self, mode: str, shop: UUID, key: Secret | None = None) -> subprocess.Popen:
        """A process that asks for a token."""
        where = (str(self.fake.port), self.fake.authority, str(self.acme), str(shop))
        return self.start_script("token_process.py", mode, *where, key=key)

    def start_script(
        self, script: str, *arguments: str, key: Secret | None = None, shopify: bool = True
    ) -> subprocess.Popen:
        """A real process. It waits for a line on its input."""
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).parent / script), *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=os.environ
            | {
                "CONNECTOR_DB_NAME": self.dbname,
                KEYS_VARIABLE: (key or self.key).reveal(),
                CLIENT_ID_VARIABLE: self.fake.app.client_id if shopify else "",
                SHOPIFY_SECRET_VARIABLE: self.fake.app.secrets[0].reveal() if shopify else "",
            },
        )

        def clean_up() -> None:
            process.kill()
            process.communicate()

        self.addCleanup(clean_up)
        self.read_line(process, "ready")
        return process

    def read_line(self, process: subprocess.Popen, start: str, seconds: float = 20) -> str:
        if not select.select([process.stdout], [], [], seconds)[0]:
            self.fail(f"the process did not say {start!r} in time")
        line = process.stdout.readline().strip()
        if not line.startswith(start):
            process.kill()
            self.fail(f"expected {start!r}, got {line!r}: {process.communicate()[1][-2000:]}")
        return line

    @staticmethod
    def go(*processes: subprocess.Popen) -> None:
        for process in processes:
            process.stdin.write("\n")
            process.stdin.flush()

    def wait_for(self, condition: Callable[[], object], seconds: float = 10) -> None:
        end = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > end:
                self.fail("the condition did not come true in time")
            time.sleep(0.01)

    def waiting_for_lock(self) -> int:
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            return admin.execute(
                "select count(*) from pg_stat_activity where datname = %s and wait_event_type = 'Lock'", (self.dbname,)
            ).fetchone()[0]
