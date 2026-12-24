"""Wait for a result in the sealed copy. This module loads no browser and no test support."""
from __future__ import annotations

import time
from collections.abc import Callable

from scripts.list_copy import manifest


class Failed(Exception):
    """An operation did not have its result."""


def wait_for(reason: str, condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + manifest.read_proof().wait_seconds
    while not condition():
        if time.monotonic() >= deadline:
            raise Failed(reason)
        time.sleep(0.1)
