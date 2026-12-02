"""Hold an exclusive file lock for one operation."""
from __future__ import annotations

import fcntl
import os
import stat
import time
from collections.abc import Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal


PROC_LOCKS = "/proc/locks"
# Read again because the kernel can omit a line when another lock ends.
PROC_LOCKS_READS = 3
# The pause between tries of a lock with a time limit; flock has no timed wait.
LOCK_RETRY_SECONDS = 0.05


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
    with path.open("a", encoding="utf-8") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            if wait:
                raise
            yield LockResult.BUSY
            return
        try:
            yield LockResult.ACQUIRED
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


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


class ClaudeConfigLockRefused(OSError):
    """The Claude settings file could not be locked."""


def _remove_idle_claude_config_lock(lock: Path, stale_seconds: float) -> bool:
    """Remove a stale directory or an empty legacy file without a flock holder."""
    try:
        original = lock.lstat()
        if stat.S_ISDIR(original.st_mode):
            if time.time_ns() - original.st_mtime_ns <= stale_seconds * 1_000_000_000:
                return False
            current = lock.lstat()
            if not os.path.samestat(original, current) or current.st_mtime_ns != original.st_mtime_ns:
                return False
            try:
                lock.rmdir()
            except NotADirectoryError:
                return False
            return True
        if not stat.S_ISREG(original.st_mode) or original.st_size != 0:
            raise ClaudeConfigLockRefused(f"{lock}: expected a lock directory or an empty legacy lock file")
        try:
            if device_key(lock) in held_flock_keys():
                return False
        except FileNotFoundError:
            # macOS has no kernel lock table at /proc/locks.
            pass
        descriptor = os.open(lock, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = lock.lstat()
            if os.path.samestat(original, current) and os.path.samestat(current, os.fstat(descriptor)):
                if current.st_size != 0:
                    raise ClaudeConfigLockRefused(f"{lock}: the legacy lock file contains data")
                lock.unlink()
                return True
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        return True
    except (BlockingIOError, IsADirectoryError):
        return False
    return False


@contextmanager
def claude_config_lock(path: Path) -> Generator[None]:
    """Hold Claude's directory lock while an operation reads or writes its settings."""
    from scripts.lib import waits

    lock = path.with_name(path.name + ".lock")
    wait_seconds = waits.read(waits.WaitKind.LOCK).seconds
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            try:
                lock.mkdir()
                break
            except FileExistsError:
                # Claude refreshes locks every 5 s and treats them as stale after 10 s. The waits.conf lock.seconds limit protects live locks.
                if _remove_idle_claude_config_lock(lock, wait_seconds):
                    continue
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(LOCK_RETRY_SECONDS, remaining))
                if time.monotonic() >= deadline:
                    raise ClaudeConfigLockRefused(f"{path}: timed out waiting for the Claude settings lock") from None
        acquired = lock.lstat()
    except ClaudeConfigLockRefused:
        raise
    except OSError as error:
        raise ClaudeConfigLockRefused(
            f"{path}: cannot take the Claude settings lock: {type(error).__name__}: {error}"
        ) from error
    try:
        yield
    finally:
        try:
            if os.path.samestat(acquired, lock.lstat()):
                lock.rmdir()
        except FileNotFoundError:
            pass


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
