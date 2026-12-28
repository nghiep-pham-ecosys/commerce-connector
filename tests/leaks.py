"""Search an error and its whole traceback for a secret, local variables included."""

import traceback
from collections.abc import Callable

MARK = "MARKER"


def error_of(act: Callable[[], object]) -> tuple[BaseException, str]:
    """The error of the call, and everything that a tool could show about it.

    The frame of the caller is not part of it, so a test may hold the secret itself.
    """
    try:
        act()
    except (Exception, SystemExit) as error:
        shown = "".join(traceback.TracebackException.from_exception(error, capture_locals=True).format())
        return error, f"{shown} {error} {error!r}"
    raise AssertionError("no error was raised")
