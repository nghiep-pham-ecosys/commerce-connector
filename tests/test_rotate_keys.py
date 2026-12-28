"""The key rotation job against a real Postgres, as connector_app."""

import io
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from unittest import mock

from commerce_connector import credentials, db, rotate_keys
from commerce_connector.secret_box import KEYS_VARIABLE, Secret, SecretBox
from fake_shopify import MARK
from token_support import TokenTest, new_key

DOMAIN = "acme.myshopify.com"


class RotationTest(TokenTest):
    def setUp(self) -> None:
        super().setUp()
        self.new = new_key()
        self.both = SecretBox([self.new, self.key])
        self.only_new = SecretBox([self.new])

    def add_woo(self, name: str, tenant=None):
        """A shop with a key pair and two webhook secrets, all under the old key."""
        tenant = tenant or self.acme
        shop = self.add_shop(tenant, name)
        self.provider.authorize_woocommerce(
            tenant, shop, Secret(f"ck_{MARK}{name}"), Secret(f"cs_{MARK}{name}"), Secret(f"{MARK}-hook-{name}")
        )
        with db.tenant_transaction(self.app, tenant):
            credentials.store_webhook_secret(
                self.app, self.box, tenant, shop, Secret(f"{MARK}-old-{name}"), credentials.WEBHOOK_SECRET_PREVIOUS
            )
        return shop

    def rotate(self, box: SecretBox | None = None) -> tuple[int, int, int]:
        result = rotate_keys.rotate(box or self.both, self.dbname)
        return result.changed, result.unreadable, result.busy

    def count(self, box: SecretBox | None = None) -> dict:
        return rotate_keys.count_old(box or self.both, self.dbname)

    def test_every_row_of_every_shop_of_every_tenant(self) -> None:
        """Done when: key rotation changes the rows of every shop, and a count shows what still needs the old key."""
        example, empty = self.add_tenant("example-co"), self.add_tenant("empty")
        self.add_shopify("not-connected", tenant=empty)
        shops = {self.connected(): self.acme, self.add_woo("one"): self.acme, self.add_woo("two", example): example}
        self.assertEqual(self.count(), {self.acme: 4, example: 3, empty: 0})
        self.assertEqual(self.rotate(), (7, 0, 0))
        self.assertEqual(self.count(), {self.acme: 0, example: 0, empty: 0})
        rows = self.rows()
        self.assertEqual(len(rows), 7)
        for shop, kind, key_id, ciphertext in rows:
            self.assertEqual(key_id, self.only_new.key_id)
            self.assertIn(MARK, self.only_new.decrypt(ciphertext, shops[shop], shop, kind).reveal())
        provider = self.new_provider(self.only_new)
        self.fake.requests.clear()
        for shop, tenant in shops.items():
            provider.get(tenant, shop)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.rotate(), (0, 0, 0))
        self.assertEqual(self.rows(), rows, "a second run must change nothing")

    def test_it_keeps_the_end_of_a_secret(self) -> None:
        self.connected()
        ends = self.as_tenant(self.acme, "select expires_at from shop_credential")
        self.rotate()
        self.assertEqual(self.as_tenant(self.acme, "select expires_at from shop_credential"), ends)

    def test_unreadable_row_is_reported_and_does_not_stop_the_others(self) -> None:
        shops = [self.add_woo(name) for name in ("one", "two", "three")]
        with db.connect(db.ADMIN_ROLE, dbname=self.dbname) as admin:
            admin.execute(
                "update shop_credential set ciphertext = 'broken' where shop_id = %s and kind = 'webhook_secret'",
                (shops[1],),
            )
        self.assertEqual(self.rotate(), (8, 1, 0))
        self.assertEqual(self.count(), {self.acme: 1})
        line = f"shop {shops[1]}: webhook_secret (key id {self.box.key_id}) was not changed"
        self.assertIn(line, self.log.getvalue())
        self.assertEqual(self.rotate(), (0, 1, 0))

    def test_stopped_job_goes_on(self) -> None:
        for name in ("one", "two", "three"):
            self.add_woo(name)
        original, calls = SecretBox.encrypt, []

        def fail_in_the_second_shop(*arguments):
            calls.append(1)
            if len(calls) == 5:
                raise KeyboardInterrupt
            return original(*arguments)

        with mock.patch.object(SecretBox, "encrypt", fail_in_the_second_shop), self.assertRaises(KeyboardInterrupt):
            self.rotate()
        self.assertEqual(self.count(), {self.acme: 6}, "a shop is changed as a whole or not at all")
        self.assertEqual(self.rotate(), (6, 0, 0))
        self.assertEqual(self.count(), {self.acme: 0})

    def test_rotation_during_a_refresh(self) -> None:
        """Done when: key rotation during a refresh does not bring the old pair back."""
        shop = self.connected()
        self.use_up(shop)
        self.fake.delay = 0.5
        with ThreadPoolExecutor(2) as pool:
            # This process already has both keys, but a row of the old one.
            refresh = pool.submit(self.new_provider(self.both).get, self.acme, shop)
            self.wait_for(lambda: self.fake.requests)
            job = pool.submit(self.rotate)
            self.wait_for(self.waiting_for_lock)
            token = refresh.result(20).secret.reveal()
            self.assertEqual(job.result(20), (0, 0, 0))
        self.check_newest(shop, token)

    def test_refresh_during_a_rotation(self) -> None:
        shop = self.connected()
        self.use_up(shop)
        process = self.start("rotate", shop, Secret(f"{self.new.reveal()},{self.key.reveal()}"))
        self.go(process)
        self.read_line(process, "read")
        token = self.new_provider(self.both).get(self.acme, shop).secret.reveal()
        self.read_line(process, "changed 1")
        self.check_newest(shop, token)

    def check_newest(self, shop, token: str) -> None:
        newest = self.fake.newest(DOMAIN)
        self.assertEqual(token, newest["access_token"])
        self.assertEqual(self.count(), {self.acme: 0})
        ((_, kind, _, ciphertext),) = self.rows()
        packed = self.only_new.decrypt(ciphertext, self.acme, shop, kind)
        stored = credentials.unpack(packed, "access_token", "refresh_token")
        self.assertEqual([one.reveal() for one in stored], [newest["access_token"], newest["refresh_token"]])

    def test_shop_in_use_is_reported_and_the_others_go_on(self) -> None:
        shops = [self.add_woo(name) for name in ("one", "two")]
        with (
            mock.patch.object(rotate_keys, "LOCK_TIMEOUT_MS", 200),
            self.connect() as holder,
            db.tenant_transaction(holder, self.acme),
        ):
            credentials.lock(holder, shops[0])
            self.assertEqual(self.rotate(), (3, 0, 1))
        self.assertEqual(self.rotate(), (3, 0, 0))

    def test_webhook_secret_stored_during_the_rotation_wins(self) -> None:
        """Its writer does not take the lock of the shop, so the job must lock the rows."""
        shop = self.add_woo("one")
        original = SecretBox.decrypt
        with ThreadPoolExecutor(1) as pool:
            writes = []

            def store() -> None:
                with self.connect() as conn, db.tenant_transaction(conn, self.acme):
                    credentials.store_webhook_secret(conn, self.both, self.acme, shop, Secret(f"{MARK}-newest"))

            def decrypt(*arguments):
                if not writes:
                    writes.append(pool.submit(store))
                    self.wait_for(lambda: writes[0].done() or self.waiting_for_lock())
                return original(*arguments)

            with mock.patch.object(SecretBox, "decrypt", decrypt):
                self.rotate()
            writes[0].result(10)
        with db.tenant_transaction(self.app, self.acme):
            secrets = credentials.webhook_secrets(self.app, self.only_new, self.acme, shop)
        self.assertEqual([one.reveal() for one in secrets], [f"{MARK}-newest", f"{MARK}-old-one"])

    def command(self, *arguments: str, keys: str | None = None) -> tuple[str, object]:
        environment = {
            KEYS_VARIABLE: keys or f"{self.new.reveal()},{self.key.reveal()}",
            "CONNECTOR_DB_NAME": self.dbname,
        }
        output, code = io.StringIO(), None
        with mock.patch.dict(os.environ, environment), mock.patch.object(sys, "argv", ["rotate_keys", *arguments]):
            with redirect_stdout(output):
                try:
                    rotate_keys.main()
                except SystemExit as end:
                    code = end.code
        return output.getvalue(), code

    def test_command(self) -> None:
        self.add_woo("one")
        output, code = self.command("--count")
        self.assertIn(f"tenant {self.acme}: 3 rows use another key than {self.both.key_id}", output)
        self.assertRegex(code, "Keep the old keys")
        output, code = self.command(keys=self.new.reveal())  # the old key was taken out of the list too early
        self.assertIn("0 rows changed, 3 unreadable", output)
        self.assertRegex(code, "Keep the old keys")
        output, code = self.command()
        self.assertIn("3 rows changed, 0 unreadable, 0 shops in use", output)
        old, new = self.box.key_id, self.both.key_id
        self.assertIn(f"Keep key 1 (id {new})", output)
        self.assertIn(f"Can be removed: key 2 (id {old}).", output)
        self.assertIsNone(code)
        for key in (self.new, self.key):
            self.assertNotIn(key.reveal(), output)
        self.assertRegex(self.command(keys="broken")[1], "cannot start")

    def test_list_in_the_wrong_order_names_the_new_key_as_the_one_to_remove(self) -> None:
        """Nothing changes and the count is zero, so only the ids show that the list is wrong."""
        self.add_woo("one")
        for arguments in ((), ("--count",)):
            output, code = self.command(*arguments, keys=f"{self.key.reveal()},{self.new.reveal()}")
            self.assertIn(f"Keep key 1 (id {self.box.key_id})", output)
            self.assertIn(f"Can be removed: key 2 (id {self.only_new.key_id}).", output)
            self.assertIsNone(code)

    def test_one_key_means_nothing_can_be_removed(self) -> None:
        self.add_woo("one")
        one = self.key.reveal()
        for keys, text in ((one, "only one key .* No key can be removed"), (f"{one},{one}", "same key .* must stay")):
            output, code = self.command(keys=keys)
            self.assertIn(f"(id {self.box.key_id})", output)
            self.assertNotIn("an be removed: ", output)
            self.assertRegex(output, text)
            self.assertIsNone(code)
