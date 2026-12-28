"""A real worker process with a fake reader, for the tests that kill or stop it. The mode is the argument."""

import os
import signal
import sys
import time
from functools import partial

from commerce_connector import worker
from commerce_connector.reader import Resource
from fake_reader import FakeReader, order


def say(word: str) -> None:
    print(word, flush=True)


def hang_in_read():
    say("reading")
    time.sleep(60)


def slow_read():
    say("reading")
    time.sleep(1)
    return order(minutes=5)


def kill_self():
    os.kill(os.getpid(), signal.SIGKILL)


def hang_before_commit() -> None:
    original = worker.Worker._let_go

    def let_go(*arguments) -> None:
        original(*arguments)
        say("written")
        time.sleep(60)

    worker.Worker._let_go = staticmethod(let_go)
    # Short, so that the test sees soon how the server ends a frozen transaction.
    worker.Settings = partial(worker.Settings, database_deadline=2, connect_timeout=2)


steps = {"hang-in-read": hang_in_read, "slow-read": slow_read, "kill-self": kill_self}
mode = sys.argv[1]
if mode == "hang-before-commit":
    hang_before_commit()
reader = FakeReader()
reader.set(Resource.ORDER, "1001", steps.get(mode, order(minutes=5)))
worker.main(reader)
