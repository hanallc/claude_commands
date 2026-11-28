"""Keep placement startup separate from checkout writes."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path


def _path() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "live-settings" / "checkout-move.lock"


@contextmanager
def _hold(operation: int) -> Generator[int]:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, operation)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def shared() -> Generator[int]:
    """Hold a read lock and provide its descriptor for exec."""
    with _hold(fcntl.LOCK_SH) as fd:
        yield fd


@contextmanager
def exclusive() -> Generator[None]:
    """Hold a write lock after the caller takes the journal lock."""
    with _hold(fcntl.LOCK_EX):
        yield
