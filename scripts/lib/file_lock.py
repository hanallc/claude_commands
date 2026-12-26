"""Hold an exclusive file lock for one operation."""
from __future__ import annotations

import errno
import fcntl
import os
import stat
import threading
import time
from collections.abc import Collection, Generator
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, TextIO


PROC_LOCKS = "/proc/locks"
# Read again because the kernel can omit a line when another lock ends.
PROC_LOCKS_READS = 3
# The pause between tries of a lock with a time limit; flock has no timed wait.
LOCK_RETRY_SECONDS = 0.05
# Claude takes its lock folder as dead at this age. Keep this number equal to the number of Claude.
CLAUDE_LOCK_DEAD_SECONDS = 10
# A holder renews the time of its lock folder at this interval, so a slow disk does not make a live lock look dead.
CLAUDE_LOCK_RENEW_SECONDS = 2
# Claude holds its lock for some milliseconds, so a longer wait shows a fault. The limit must be above the dead age
# and below start_seconds of config/shutdown.conf, so the pane shows the lock error before the start limit ends.
CLAUDE_LOCK_WAIT_SECONDS = 15


# A process that execs scripts/lib/wait.sh keeps its held lock descriptors open. This variable lists them as
# "fd:path fd:path", and the resumed process adopts each one instead of a new open of the path.
HELD_FDS_ENV = "WAIT_HELD_FDS"

# The locks that exclusive() holds now in this process: descriptor to path.
_held: dict[int, Path] = {}
# The descriptors inherited through HELD_FDS_ENV that no exclusive() has adopted yet, by device_key.
_inherited: dict[str, int] | None = None


def _inherited_fds() -> dict[str, int]:
    global _inherited
    if _inherited is None:
        _inherited = {}
        for entry in os.environ.get(HELD_FDS_ENV, "").split():
            number, _, path = entry.partition(":")
            descriptor = int(number)
            status = os.fstat(descriptor)
            key = f"{os.major(status.st_dev):02x}:{os.minor(status.st_dev):02x}:{status.st_ino}"
            if key != device_key(path):
                raise OSError(f"{HELD_FDS_ENV}: descriptor {descriptor} is not {path}")
            _inherited[key] = descriptor
    return _inherited


def take_inherited_fds() -> None:
    """Read the inherited descriptors now, so that no child of this process reads them again."""
    _ = _inherited_fds()
    _ = os.environ.pop(HELD_FDS_ENV, None)


def inherits(path: Path) -> bool:
    """Return True when an inherited descriptor that nothing has adopted yet holds the lock of the path."""
    inherited = _inherited_fds()
    return bool(inherited) and path.exists() and device_key(path) in inherited


def _adopted(path: Path) -> int | None:
    inherited = _inherited_fds()
    if inherited and path.exists() and (descriptor := inherited.pop(device_key(path), None)) is not None:
        os.set_inheritable(descriptor, False)
        return descriptor
    return None


def open_lock_file(path: Path) -> TextIO:
    """Open the path, or adopt the inherited descriptor that already holds its lock."""
    descriptor = _adopted(path)
    return os.fdopen(descriptor, "a", encoding="utf-8") if descriptor is not None else path.open("a", encoding="utf-8")


def open_lock_descriptor(path: Path, flags: int, mode: int) -> int:
    """Open a raw lock descriptor, or adopt the inherited descriptor that already holds its lock."""
    descriptor = _adopted(path)
    return descriptor if descriptor is not None else os.open(path, flags, mode)


@contextmanager
def recorded(descriptor: int, path: Path) -> Generator[None]:
    """Name a lock that the caller took with its own flock for HELD_FDS_ENV while the block runs."""
    _held[descriptor] = path
    try:
        yield
    finally:
        _ = _held.pop(descriptor, None)


def held_fds_value() -> str:
    """Make each held lock descriptor inheritable and name them for HELD_FDS_ENV."""
    entries: list[str] = []
    for descriptor, path in sorted(_held.items()):
        text = str(path.resolve())
        if any(character.isspace() for character in text):
            raise OSError(f"{HELD_FDS_ENV} cannot name a path with white space: {text}")
        os.set_inheritable(descriptor, True)
        entries.append(f"{descriptor}:{text}")
    return " ".join(entries)


# The seconds after which each waiting exclusive() gives up; None waits with no limit.
_wait_seconds: ContextVar[float | None] = ContextVar("file_lock_wait_seconds", default=None)


class LockWaitExpired(TimeoutError):
    """A lock holder kept the lock past the wait limit of this context."""


@contextmanager
def wait_limit(seconds: float) -> Generator[None]:
    """Each waiting exclusive() in this context gives up after seconds from its start and raises LockWaitExpired.

    The limit starts again at each wait, so work between the waits does not use it.
    The limit applies only at the lock waits, so it never stops a write halfway. A new thread starts with no limit.
    """
    token = _wait_seconds.set(seconds)
    try:
        yield
    finally:
        _wait_seconds.reset(token)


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
        _ = _held.pop(self.descriptor, None)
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
    _held[descriptor] = path
    return ExclusiveLock(descriptor)


@contextmanager
def exclusive(path: Path, *, wait: bool = True) -> Generator[LockResult]:
    """Release an acquired lock when the operation ends."""
    seconds = _wait_seconds.get() if wait else None
    deadline = None if seconds is None else time.monotonic() + seconds
    while True:
        with open_lock_file(path) as stream:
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
            _held[stream.fileno()] = path
            try:
                yield LockResult.ACQUIRED
            finally:
                del _held[stream.fileno()]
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
    with open_lock_file(path) as stream:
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
        _held[stream.fileno()] = path
        try:
            yield LockResult.ACQUIRED
        finally:
            del _held[stream.fileno()]
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class ClaudeLockRefused(OSError):
    """The lock of a Claude settings file is not available. The text names the lock and the next step."""


@contextmanager
def claude_config_lock(path: Path) -> Generator[None]:
    """Hold the lock that Claude uses for its settings file: a folder with the name of the file plus ".lock".

    Claude does not resolve a link of the settings file before it adds the suffix.
    Claude can write without the lock after a short wait, so hold it only for one read and one write.
    """
    lock = path.with_name(path.name + ".lock")
    with ExitStack() as held:
        folder = _take_claude_lock(path, lock, held)
        ended = threading.Event()
        renewal = threading.Thread(target=_renew_claude_lock, args=(folder, ended), daemon=True)
        renewal.start()
        try:
            yield
        finally:
            ended.set()
            renewal.join()


def _remove_claude_lock(lock: Path, folder: int) -> None:
    # Another program can take the folder as dead. A folder that stays here is dead for the next writer.
    with suppress(OSError):
        if _names_open_file(lock, folder):
            lock.rmdir()


def _renew_claude_lock(folder: int, ended: threading.Event) -> None:
    while not ended.wait(CLAUDE_LOCK_RENEW_SECONDS):
        with suppress(OSError):
            os.utime(folder)


def _take_claude_lock(path: Path, lock: Path, held: ExitStack) -> int:
    """Make the lock folder and return its open descriptor. An open folder keeps its inode number for itself.

    The held stack removes the folder and closes the descriptor. It also keeps the kernel lock of a removed old lock file.
    """
    deadline = time.monotonic() + CLAUDE_LOCK_WAIT_SECONDS
    while True:
        try:
            lock.mkdir()
        except FileExistsError:
            pass
        else:
            try:
                folder = os.open(lock, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                # Another program took the new folder as the dead one before it.
                continue
            _ = held.callback(os.close, folder)
            _ = held.callback(_remove_claude_lock, lock, folder)
            return folder
        if time.monotonic() >= deadline:
            raise ClaudeLockRefused(f"{lock}: another program kept the lock of {path} for {CLAUDE_LOCK_WAIT_SECONDS} seconds. "
                                    + "Start again. If the lock stays, stop the other Claude sessions of this account.")
        try:
            # Read the clock first. A pause after the read of the folder must not make a new folder look old.
            now = time.time()
            status = lock.lstat()
            if not stat.S_ISDIR(status.st_mode):
                removed = _remove_old_lock_file(path, lock, held)
            elif removed := now - status.st_mtime > CLAUDE_LOCK_DEAD_SECONDS:
                lock.rmdir()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            # Another program changed the path between two steps.
            continue
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise ClaudeLockRefused(f"{lock}: the lock folder of {path} is dead, but it has content. "
                                        + "Look at the content, remove the folder, then start again.") from error
            raise
        if not removed:
            time.sleep(LOCK_RETRY_SECONDS)


def _remove_old_lock_file(path: Path, lock: Path, held: ExitStack) -> bool:
    """Remove the empty lock file of our earlier code, which stops the lock of Claude. Return False while it is in use."""
    descriptor = os.open(lock, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    with ExitStack() as opened:
        _ = opened.callback(os.close, descriptor)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if _names_open_file(lock, descriptor):
            if os.fstat(descriptor).st_size:
                raise ClaudeLockRefused(f"{lock}: the lock path of {path} is a file with content. "
                                        + "Look at the content, remove the file, then start again.")
            lock.unlink()
            # A writer with the earlier code can wait for this file. Keep its lock until our write ends.
            # After that, this one writer does not see the lock folder of a third writer.
            _ = held.enter_context(opened.pop_all())
    return True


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


def flock_holders(key: str, locks: str = PROC_LOCKS) -> tuple[tuple[int, str], ...]:
    """Each process that holds a flock on the device key, with READ or WRITE; waiters ("->" lines) are left out."""
    with open(locks, encoding="ascii", errors="replace") as handle:
        lines = handle.read().splitlines()
    return tuple((int(fields[4]), fields[3]) for fields in map(str.split, lines)
                 if len(fields) > 5 and fields[1] == "FLOCK" and fields[4].isdigit() and fields[5] == key)


def lock_holder(lock: str, locks: str = PROC_LOCKS, *, reads: int = PROC_LOCKS_READS) -> int | None:
    """Read the flock holder pid; repeat when the kernel omits a holder line."""
    try:
        device = device_key(lock)
        return held_flock_pids((device,), locks, reads=reads).get(device)
    except OSError:
        return None
