"""Lock the account stack and the controller work of each AWS folder."""
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
from pathlib import Path
from time import monotonic, sleep

from scripts.lib.file_lock import LockResult


@dataclass(frozen=True)
class StackLockWait:
    timeout_s: int
    retry_s: float


@contextmanager
def account_stack_lock(directory: Path, *, shared: bool = False, wait: StackLockWait | None = None,
                       on_wait: Callable[[], None] | None = None) -> Generator[LockResult]:
    """Take the account stack lock. Only exclusive holders can wait."""
    gate = directory / 'gate-up'
    gate.mkdir(parents=True, exist_ok=True)
    with (gate / 'controller.lock').open('a') as lock:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if shared:
            wait = None
        deadline = monotonic() + wait.timeout_s if wait is not None else 0
        while True:
            try:
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                if wait is None:
                    break
                if on_wait is not None:
                    on_wait()
                    on_wait = None
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                sleep(min(wait.retry_s, remaining))
                if monotonic() >= deadline:
                    break
            else:
                yield LockResult.ACQUIRED
                return
        yield LockResult.BUSY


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
