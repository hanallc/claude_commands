"""Lock the account stack and the controller work of each AWS folder."""
from collections.abc import Generator
from contextlib import contextmanager
import fcntl
from pathlib import Path

from scripts.lib.file_lock import LockResult


@contextmanager
def account_stack_lock(directory: Path, *, shared: bool = False) -> Generator[LockResult]:
    """Take the account stack lock without waiting."""
    gate = directory / 'gate-up'
    gate.mkdir(parents=True, exist_ok=True)
    with (gate / 'controller.lock').open('a') as lock:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            yield LockResult.BUSY
            return
        yield LockResult.ACQUIRED


@contextmanager
def control_lock(directory: Path, *, existing: bool = False) -> Generator[None, None, None]:
    if not existing:
        directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'controller.lock').open('r' if existing else 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
