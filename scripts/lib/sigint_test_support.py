"""Start a test child with the default SIGINT action."""

from __future__ import annotations

import sys
from collections.abc import Sequence

# A runner can start the tests with SIGINT ignored, and a child keeps an ignored signal.
_RESTORE_SIGINT = ("import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); "
                   "os.execvp(sys.argv[1], sys.argv[1:])")


def with_default_sigint(command: Sequence[str]) -> list[str]:
    """Return a command that restores the default SIGINT action, then runs `command` in the same process."""
    return [sys.executable, "-c", _RESTORE_SIGINT, *command]
