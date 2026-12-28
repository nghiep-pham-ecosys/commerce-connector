"""Secrets are masked in memory and bound to one shop in the database. All keys are made at run time."""

import copy
import json
import os
import pickle
import secrets
import unittest
from unittest import mock
from uuid import uuid4

from cryptography.fernet import Fernet

from commerce_connector.secret_box import KEYS_VARIABLE, Secret, SecretBox, SecretBoxError
from leaks import MARK, error_of


def new_key() -> Secret:
    return Secret(Fernet.generate_key().decode())


class SecretTest(unittest.TestCase):
    def test_text_forms_are_masked(self) -> None:
        value = secrets.token_hex(16)
        secret = Secret(value)
        forms = [str(secret), repr(secret), f"{secret}", f"{secret!r}", "%s" % secret, str([secret])]
        for form in forms:
            self.assertIn("****", form)
            self.assertNotIn(value, form)
        self.assertEqual(secret.reveal(), value)

    def test_it_cannot_be_written_out_by_accident(self) -> None:
        secret = Secret(secrets.token_hex(16))
        for attempt in (json.dumps, pickle.dumps, copy.copy, vars):
            with self.subTest(attempt=attempt.__name__), self.assertRaises(TypeError):
                attempt(secret)

    def test_empty_secret_is_refused(self) -> None:
        for value in ("", None, b"bytes"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Secret(value)


class SecretBoxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.shop = (uuid4(), uuid4(), "webhook_secret")
        self.secret = Secret(secrets.token_hex(16))

    def test_round_trip(self) -> None:
        box = SecretBox([new_key()])
        ciphertext = box.encrypt(self.secret, *self.shop)
        self.assertNotIn(self.secret.reveal().encode(), ciphertext)
        self.assertEqual(box.decrypt(ciphertext, *self.shop).reveal(), self.secret.reveal())

    def test_first_key_encrypts_and_all_keys_decrypt(self) -> None:
        old, new = new_key(), new_key()
        before, during, after = SecretBox([old]), SecretBox([new, old]), SecretBox([new])
        from_old, from_new = before.encrypt(self.secret, *self.shop), during.encrypt(self.secret, *self.shop)
        for ciphertext in (from_old, from_new):
            self.assertEqual(during.decrypt(ciphertext, *self.shop).reveal(), self.secret.reveal())
        self.assertEqual(after.decrypt(from_new, *self.shop).reveal(), self.secret.reveal())
        with self.assertRaises(SecretBoxError):
            after.decrypt(from_old, *self.shop)
        self.assertEqual(during.key_id, after.key_id)
        self.assertNotEqual(before.key_id, after.key_id)
        self.assertEqual(len(after.key_id), 8)
        self.assertNotIn(after.key_id, new.reveal())

    def test_ciphertext_of_another_shop_or_tenant_is_refused(self) -> None:
        box = SecretBox([new_key()])
        ciphertext = box.encrypt(self.secret, *self.shop)
        tenant, shop, kind = self.shop
        for other in ((tenant, uuid4(), kind), (uuid4(), shop, kind)):
            with self.assertRaisesRegex(SecretBoxError, "another shop") as caught:
                box.decrypt(ciphertext, *other)
            self.assertNotIn(self.secret.reveal(), str(caught.exception))

    def test_ciphertext_of_another_kind_is_refused(self) -> None:
        box = SecretBox([new_key()])
        ciphertext = box.encrypt(self.secret, *self.shop)
        with self.assertRaisesRegex(SecretBoxError, "another kind"):
            box.decrypt(ciphertext, *self.shop[:2], "webhook_secret_previous")

    def test_no_error_shows_a_secret_in_a_traceback(self) -> None:
        box = SecretBox([new_key()])
        ciphertext = box.encrypt(Secret(f"{MARK}-secret"), *self.shop)
        tenant, shop, kind = self.shop
        for other in ((tenant, uuid4(), kind), (tenant, shop, "shopify_token")):
            error, shown = error_of(lambda other=other: box.decrypt(ciphertext, *other))
            self.assertIs(type(error), SecretBoxError)
            self.assertNotIn(MARK, shown)
        good = new_key().reveal()
        with mock.patch.dict(os.environ, {KEYS_VARIABLE: f"{good},{MARK}-broken-key"}):
            error, shown = error_of(SecretBox.from_environment)
        self.assertRegex(str(error), "encryption key 2")
        self.assertNotIn(MARK, shown)
        self.assertNotIn(good, shown)

    def test_changed_ciphertext_is_refused(self) -> None:
        box = SecretBox([new_key()])
        ciphertext = bytearray(box.encrypt(self.secret, *self.shop))
        ciphertext[40] ^= 1
        with self.assertRaises(SecretBoxError):
            box.decrypt(bytes(ciphertext), *self.shop)

    def test_content_of_another_form_is_refused(self) -> None:
        key = new_key()
        tenant, shop, kind = map(str, self.shop)
        contents = [b"", b"\xff", b"{}", b"[]", b"null", b'"text"', json.dumps({"tenant_id": tenant}).encode()]
        for value in (None, "", 5, []):
            contents.append(json.dumps({"tenant_id": tenant, "shop_id": shop, "kind": kind, "secret": value}).encode())
        # The form from before the kind was part of it. There is no way to read it on purpose.
        contents.append(json.dumps({"tenant_id": tenant, "shop_id": shop, "secret": "x"}).encode())
        for content in contents:
            with self.subTest(content=content), self.assertRaisesRegex(SecretBoxError, "decrypted content"):
                SecretBox([key]).decrypt(Fernet(key.reveal()).encrypt(content), *self.shop)

    def test_key_list_from_the_environment(self) -> None:
        new, old = new_key(), new_key()
        with mock.patch.dict(os.environ, {KEYS_VARIABLE: f"{new.reveal()}, {old.reveal()}"}):
            box = SecretBox.from_environment()
        self.assertEqual(box.key_id, SecretBox([new]).key_id)
        ciphertext = SecretBox([old]).encrypt(self.secret, *self.shop)
        self.assertEqual(box.decrypt(ciphertext, *self.shop).reveal(), self.secret.reveal())

    def test_missing_or_broken_key_list_is_refused_without_showing_it(self) -> None:
        for value in ("", " , "):
            with mock.patch.dict(os.environ, {KEYS_VARIABLE: value}), self.assertRaisesRegex(SecretBoxError, "Set"):
                SecretBox.from_environment()
        broken = new_key().reveal()[:-5]
        with mock.patch.dict(os.environ, {KEYS_VARIABLE: f"{new_key().reveal()},{broken}"}):
            with self.assertRaisesRegex(SecretBoxError, "encryption key 2") as caught:
                SecretBox.from_environment()
        self.assertNotIn(broken, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
