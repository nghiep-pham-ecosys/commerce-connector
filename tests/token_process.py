"""A real process that asks the token provider, for the tests that need two processes or kill one.

Arguments: mode, port of the fake server, file of its authority, tenant id, shop id. The database, the key and
the client secret come from the environment.
"""

import logging
import os
import signal
import sys
import time
from uuid import UUID

from commerce_connector import rotate_keys, tokens
from commerce_connector.secret_box import SecretBox
from commerce_connector.shopify_oauth import ShopifyApp
from fake_shopify import http_client

mode, port, authority, tenant, shop = sys.argv[1:]
logging.basicConfig(level=logging.INFO)
settings = tokens.Settings(margin=120)


def say(word: str) -> None:
    print(word, flush=True)


def stop_before_commit(*arguments: object) -> None:
    """The new pair is in our hands and even written, but not committed."""
    original_save(*arguments)
    say("written")
    if mode == "die-before-commit":
        os.kill(os.getpid(), signal.SIGKILL)
    time.sleep(60)


if mode in ("die-before-commit", "freeze-before-commit"):
    original_save = tokens.TokenProvider._save
    tokens.TokenProvider._save = stop_before_commit
    settings = tokens.Settings(total=6, request=2, save=1, connect_timeout=2)
if mode == "die-before-commit":
    # Postgres would end the idle transaction only after 45 s, so nothing but the death of the process frees the lock.
    settings = tokens.Settings(total=60, request=30, save=15, connect_timeout=5)

box = SecretBox.from_environment()
say("ready")
sys.stdin.readline()  # all processes start at one moment
if mode == "rotate":
    original_encrypt = SecretBox.encrypt

    def slow_encrypt(*arguments):
        say("read")
        time.sleep(1)
        return original_encrypt(*arguments)

    SecretBox.encrypt = slow_encrypt
    say(f"changed {rotate_keys.rotate(box).changed}")
else:
    provider = tokens.TokenProvider(box, ShopifyApp.from_environment(), http_client(int(port), authority), settings)
    credential = provider.get(UUID(tenant), UUID(shop))
    say(f"token {credential.secret.reveal()}")
