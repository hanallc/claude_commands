"""Hold an exclusive file lock for one operation."""
from __future__ import annotations

import fcntl
import os
import stat
import time
from collections.abc import Collection, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal


PROC_LOCKS = "/proc/locks"
# Read again because the kernel can omit a line when another lock ends.
PROC_LOCKS_READS = 3
# The pause between tries of a lock with a time limit; flock has no timed wait.
LOCK_RETRY_SECONDS = 0.05


# The monotonic time at which a waiting exclusive() gives up; None waits with no limit.
_wait_deadline: ContextVar[float | None] = ContextVar("file_lock_wait_deadline", default=None)


class LockWaitExpired(TimeoutError):
    """A lock holder kept the lock past the wait limit of this context."""


@contextmanager
def wait_limit(seconds: float) -> Generator[None]:
    """Each waiting exclusive() in this context gives up after seconds from now and raises LockWaitExpired.

    The limit applies only at the lock waits, so it never stops a write halfway. A new thread starts with no limit.
    """
    token = _wait_deadline.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _wait_deadline.reset(token)


class LockResult(Enum):
    ACQUIRED = "acquired"
    BUSY = "busy"


class LockAvailability(Enum):
    AVAILABLE = "available"
    HELD = "held"


def probe_existing_exclusive(path: Path) -> LockAvailability:
    """Probe the lock without waiting or creating a file."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return LockAvailability.AVAILABLE
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"{path}: expected a regular lock file")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return LockAvailability.HELD
    finally:
        os.close(descriptor)
    return LockAvailability.AVAILABLE


@dataclass(frozen=True)
class ExclusiveLock:
    """Own a locked descriptor that a child can inherit."""

    descriptor: int

    def close(self) -> None:
        """Close this handle without releasing a child's inherited lock."""
        os.close(self.descriptor)

    def release(self) -> None:
        """Release the shared lock and close this handle."""
        try:
            fcntl.flock(self.descriptor, fcntl.LOCK_UN)
        finally:
            self.close()


def take_exclusive(path: Path) -> ExclusiveLock | Literal[LockResult.BUSY]:
    """Acquire a lock without waiting; transfer its ownership to the caller."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return LockResult.BUSY
    except BaseException:
        os.close(descriptor)
        raise
    return ExclusiveLock(descriptor)


@contextmanager
def exclusive(path: Path, *, wait: bool = True) -> Generator[LockResult]:
    """Release an acquired lock when the operation ends."""
    deadline = _wait_deadline.get() if wait else None
    while True:
        with path.open("a", encoding="utf-8") as stream:
            try:
                if deadline is None:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
                else:
                    _wait_until(stream.fileno(), path, deadline)
            except BlockingIOError:
                if wait:
                    raise
                yield LockResult.BUSY
                return
            if not _names_open_file(path, stream.fileno()):
                # The holder removed the lock file before it let go, so this lock guards nothing: open the path again.
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                continue
            try:
                yield LockResult.ACQUIRED
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return


def _names_open_file(path: Path, descriptor: int) -> bool:
    try:
        named = os.stat(path)
    except FileNotFoundError:
        return False
    opened = os.fstat(descriptor)
    return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)


def _wait_until(descriptor: int, path: Path, deadline: float) -> None:
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LockWaitExpired(f"{path}: another holder kept the lock past the time limit") from None
            time.sleep(min(LOCK_RETRY_SECONDS, remaining))


@contextmanager
def exclusive_within(path: Path, seconds: float) -> Generator[LockResult]:
    """Take the lock within `seconds`, or yield BUSY when a holder keeps it longer."""
    deadline = time.monotonic() + seconds
    with path.open("a", encoding="utf-8") as stream:
        while True:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    yield LockResult.BUSY
                    return
                time.sleep(min(LOCK_RETRY_SECONDS, remaining))
        try:
            yield LockResult.ACQUIRED
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def claude_config_lock(path: Path) -> Generator[None]:
    """Wait for the kernel lock until the current holder releases it."""
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def device_key(path: str | Path) -> str:
    """Identify the device and inode used by the kernel lock table."""
    status = os.stat(path)
    return f"{os.major(status.st_dev):02x}:{os.minor(status.st_dev):02x}:{status.st_ino}"


def held_flock_keys(locks: str = PROC_LOCKS) -> dict[str, int]:
    """Read the kernel table once and map held flock keys to process ids."""
    with open(locks, encoding="ascii", errors="replace") as handle:
        lines = handle.read().splitlines()
    held: dict[str, int] = {}
    for line in lines:
        fields = line.split()
        if len(fields) > 5 and fields[1] == "FLOCK" and fields[4].isdigit():
            _ = held.setdefault(fields[5], int(fields[4]))
    return held


def held_flock_pids(keys: Collection[str], locks: str | None = None, *, reads: int = PROC_LOCKS_READS) -> dict[str, int]:
    """Map held flock keys to pids from up to `reads` table reads; stop when each asked key is seen.

    One read can omit a held lock while another lock ends, so a missing key is read again.
    None reads the kernel table. A failed read raises OSError.
    """
    held: dict[str, int] = {}
    for _ in range(reads):
        for key, pid in (held_flock_keys() if locks is None else held_flock_keys(locks)).items():
            _ = held.setdefault(key, pid)
        if all(key in held for key in keys):
            break
    return held


def lock_holder(lock: str, locks: str = PROC_LOCKS, *, reads: int = PROC_LOCKS_READS) -> int | None:
    """Read the flock holder pid; repeat when the kernel omits a holder line."""
    try:
        device = device_key(lock)
        return held_flock_pids((device,), locks, reads=reads).get(device)
    except OSError:
        return None
