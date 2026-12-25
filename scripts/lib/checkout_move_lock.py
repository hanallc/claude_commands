"""Keep placement startup separate from checkout writes."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path


def journal_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "live-settings" / "waiting.json"


def _path() -> Path:
    return journal_path().with_name("checkout-move.lock")


@contextmanager
def _hold(operation: int) -> Generator[int]:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        os.chmod(lock.fileno(), 0o600)
        fcntl.flock(lock, operation)
        yield lock.fileno()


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
