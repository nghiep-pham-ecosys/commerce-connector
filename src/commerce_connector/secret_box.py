"""Secrets in memory and at rest (ADR 0001, section 5).

`Secret` hides a value from logs and errors. `SecretBox` encrypts it for one shop of one tenant.
"""

import hashlib
import json
import os
from collections.abc import Sequence
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

KEYS_VARIABLE = "CONNECTOR_ENCRYPTION_KEYS"


class SecretBoxError(Exception):
    """A key list or a stored secret cannot be used. The message never holds a key or a secret."""


class Secret:
    """A text that shows only a mask when it is printed. `reveal()` is the one way to the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        # An empty HMAC key would accept signatures that anybody can make.
        if not isinstance(value, str) or not value:
            raise ValueError("a secret must be a text that is not empty")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(****)"

    def __reduce__(self) -> None:
        raise TypeError("a secret cannot be pickled or copied")


class SecretBox:
    """The first key encrypts, every key decrypts."""

    def __init__(self, keys: Sequence[Secret]) -> None:
        if not keys:
            raise SecretBoxError("at least one encryption key is needed")
        fernets = []
        for position, key in enumerate(keys, start=1):
            try:
                fernets.append(Fernet(key.reveal()))
            except ValueError:
                raise SecretBoxError(f"encryption key {position} is not a valid Fernet key") from None
        self._fernet = MultiFernet(fernets)
        # In the order of the list. An id says which key is meant without showing it.
        self.key_ids = [hashlib.sha256(key.reveal().encode()).hexdigest()[:8] for key in keys]
        # Stored next to each secret, so that a rotation can count which rows still use an old key.
        self.key_id = self.key_ids[0]

    @classmethod
    def from_environment(cls) -> "SecretBox":
        keys = _keys_from_environment()
        if not keys:
            raise SecretBoxError(f"Set {KEYS_VARIABLE}: one or more Fernet keys, separated by commas, newest first.")
        return cls(keys)

    def encrypt(self, secret: Secret, tenant_id: UUID, shop_id: UUID, kind: str) -> bytes:
        content = {"tenant_id": str(tenant_id), "shop_id": str(shop_id), "kind": kind, "secret": secret.reveal()}
        return self._fernet.encrypt(json.dumps(content).encode())

    def decrypt(self, ciphertext: bytes, tenant_id: UUID, shop_id: UUID, kind: str) -> Secret:
        """Only for the shop and the kind that it was encrypted for."""
        secret, problem = self._open(ciphertext, tenant_id, shop_id, kind)
        if secret is None:
            raise SecretBoxError(problem)
        return secret

    def _open(self, ciphertext: bytes, tenant_id: UUID, shop_id: UUID, kind: str) -> tuple[Secret | None, str]:
        # Returns the problem instead of raising it, so that no traceback starts where the secret is plain text.
        try:
            content = json.loads(self._fernet.decrypt(ciphertext))
        except InvalidToken:
            return None, "no key in the list decrypts this secret, or it was changed"
        except ValueError:
            return None, "the decrypted content is not JSON"
        try:
            owner, stored_kind = (content["tenant_id"], content["shop_id"]), content["kind"]
            secret = Secret(content["secret"])
        except (KeyError, TypeError, ValueError):
            return None, "the decrypted content does not have the expected fields"
        if owner != (str(tenant_id), str(shop_id)):
            return None, "this secret was encrypted for another shop"
        if stored_kind != kind:
            return None, "this secret was encrypted as another kind"
        return secret, ""


def _keys_from_environment() -> list[Secret]:
    parts = [part.strip() for part in os.environ.get(KEYS_VARIABLE, "").split(",")]
    return [Secret(part) for part in parts if part]
