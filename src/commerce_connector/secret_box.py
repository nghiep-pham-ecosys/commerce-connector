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
        # Stored next to each secret, so that a rotation can count which rows still use an old key.
        self.key_id = hashlib.sha256(keys[0].reveal().encode()).hexdigest()[:8]

    @classmethod
    def from_environment(cls) -> "SecretBox":
        parts = [part.strip() for part in os.environ.get(KEYS_VARIABLE, "").split(",")]
        keys = [Secret(part) for part in parts if part]
        if not keys:
            raise SecretBoxError(f"Set {KEYS_VARIABLE}: one or more Fernet keys, separated by commas, newest first.")
        return cls(keys)

    def encrypt(self, secret: Secret, tenant_id: UUID, shop_id: UUID) -> bytes:
        content = {"tenant_id": str(tenant_id), "shop_id": str(shop_id), "secret": secret.reveal()}
        return self._fernet.encrypt(json.dumps(content).encode())

    def decrypt(self, ciphertext: bytes, tenant_id: UUID, shop_id: UUID) -> Secret:
        try:
            content = json.loads(self._fernet.decrypt(ciphertext))
        except InvalidToken:
            raise SecretBoxError("no key in the list decrypts this secret, or it was changed") from None
        except ValueError:
            raise SecretBoxError("the decrypted content is not JSON") from None
        try:
            owner, secret = (content["tenant_id"], content["shop_id"]), Secret(content["secret"])
        except (KeyError, TypeError, ValueError):
            raise SecretBoxError("the decrypted content does not have the expected fields") from None
        if owner != (str(tenant_id), str(shop_id)):
            raise SecretBoxError("this secret was encrypted for another shop")
        return secret
