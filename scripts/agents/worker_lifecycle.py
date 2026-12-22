"""Read worker state, bound operations, and watch files or sockets."""
from __future__ import annotations

import ctypes
import errno
import socket
import struct
from enum import Enum
from importlib import import_module

import fcntl
import contextlib
import os
import json
import threading
import time
import select
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO, final, cast

from scripts.lib.atomic_file import write_text_atomic


@dataclass(frozen=True)
class RecordedTurnSettings:
    """The recorded model and effort for display."""
    model: str
    effort: str


def recorded_turn_settings(record: Mapping[str, object]) -> RecordedTurnSettings:
    """Use accepted-turn fields together, with the legacy pair as a fallback."""
    model = record.get("turn_model")
    prefix = "turn_" if isinstance(model, str) and model else ""
    model, effort = record.get(prefix + "model"), record.get(prefix + "effort")
    return RecordedTurnSettings(model if isinstance(model, str) else "", effort if isinstance(effort, str) else "")


# Codex uses thread_unload_delay_secs. Four measurements gave 60 s after exit or the last turn.
CODEX_UNLOAD_SECONDS = 60
CODEX_HELD = ("Codex still holds the conversation: another Codex session has it open, or a message started a turn. "
              + "Close the other session if there is one, then run the command again.")


stop_progress: ContextVar[TextIO | None] = ContextVar("stop_progress", default=None)


@contextmanager
def show_stop_progress(stream: TextIO) -> Generator[None]:
    """Keep progress visible when a command captures its result."""
    token = stop_progress.set(stream)
    try:
        yield
    finally:
        stop_progress.reset(token)


def stop_budget(stop_grace: float, kill_grace: float, *, daemon_client: bool) -> float:
    return stop_grace + kill_grace + (CODEX_UNLOAD_SECONDS if daemon_client else 0)


NO_LOCK_DEADLINE = float("inf")


@final
class _OperationState(threading.local):
    def __init__(self) -> None:
        self.deadline: float = NO_LOCK_DEADLINE
        self.state_files: dict[Path, int] = {}


_operation = _OperationState()


class OperationDeadlineExpired(TimeoutError):
    """The scoped operation budget, rather than a transport limit, expired."""


def effective_deadline(deadline: float = NO_LOCK_DEADLINE) -> float:
    """An explicit monotonic limit may shorten, but never extend, this scope."""
    return min(deadline, _operation.deadline)


@contextmanager
def operation_deadline(*, deadline: float = NO_LOCK_DEADLINE,
                       timeout: float = NO_LOCK_DEADLINE) -> Generator[float]:
    """Scope one monotonic budget; nested operations inherit the earlier limit.

    State is local to this thread. A handoff to another thread or process must
    explicitly pass the yielded deadline. Restoration also runs on exceptions.
    """
    previous = _operation.deadline
    _operation.deadline = min(previous, deadline, time.monotonic() + timeout)
    try:
        yield _operation.deadline
    finally:
        _operation.deadline = previous


class LockFileDescriptor(Protocol):
    """An open descriptor eligible for the shared flock primitive."""

    def fileno(self) -> int: ...


def acquire_flock(handle: int | LockFileDescriptor, *, mode: int = fcntl.LOCK_EX,
                  deadline: float = NO_LOCK_DEADLINE) -> None:
    """The sole flock primitive: SH/EX inherit the budget; NB stays immediate.

    Unlocks must always succeed, including after the operation has expired.
    """
    if mode == fcntl.LOCK_UN:
        fcntl.flock(handle, mode)
        return
    deadline = effective_deadline(deadline)
    while True:
        if time.monotonic() >= deadline:
            name = cast(object, getattr(handle, "name", handle))
            raise OperationDeadlineExpired(f"shutdown incomplete: timed out acquiring lock {name}")
        try:
            fcntl.flock(handle, mode if deadline == NO_LOCK_DEADLINE else mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if mode & fcntl.LOCK_NB:
                raise
            _ = select.select([], [], [], min(0.05, max(0.0, deadline - time.monotonic())))


class WorkerStateUnreadable(ValueError):
    """Existing worker evidence cannot be interpreted safely; never overwrite it."""

    def __init__(self, path: Path, reason: str) -> None:
        self.path: Path = path
        super().__init__(f"{path}: worker state unreadable: {reason}")


def _state_object(path: Path, value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise WorkerStateUnreadable(path, "expected a JSON object")
    return cast(dict[str, object], value)


def validate_worker_state(path: Path, value: object) -> dict[str, object]:
    """Validate nested ownership and queues without coercing damaged evidence."""
    record = _state_object(path, value)
    def objects(value: object, field: str) -> dict[str, object]:
        result = _state_object(path, value)
        for key, entry in result.items():
            if not key or not isinstance(entry, dict):
                raise WorkerStateUnreadable(path, f"invalid {field} entry {key!r}")
        return result
    if path.name.endswith(".pending.json"):
        if not record:
            return record
        if (not isinstance(record.get("messages"), list)
                or any(not isinstance(item, str) for item in cast(list[object], record.get("messages", [])))
                or ("accepting_messages" in record and not isinstance(record["accepting_messages"], bool))):
            raise WorkerStateUnreadable(path, "invalid queue fields")
    if path.name == "design.json":
        for key in ("placement", "binding"):
            _ = _state_object(path, record.get(key))
        roles = record.get("roles")
        if not isinstance(roles, list):
            raise WorkerStateUnreadable(path, "missing role instances")
        for raw in cast(list[object], roles):
            role = _state_object(path, raw)
            _ = _state_object(path, role.get("lifecycle"))
    if path.name.endswith(".account-move.json"):
        identity = "staff_id"
        for key in (identity, "turn_id", "label", "move_id"):
            if not isinstance(record.get(key), str) or not record[key]:
                raise WorkerStateUnreadable(path, f"invalid account move {key}")
    for key in ("workers", "roles"):
        if key in record:
            # Design role instances are a list; their decoder checks their tagged variants.
            if key == "roles" and isinstance(record[key], list):
                if any(not isinstance(item, dict) for item in cast(list[object], record[key])):
                    raise WorkerStateUnreadable(path, "invalid role instances")
            else:
                _ = objects(record[key], key)
    if "workers" in record:
        for name, raw in _state_object(path, record["workers"]).items():
            worker = _state_object(path, raw)
            if "staff_id" in worker:
                if not isinstance(worker["staff_id"], str) or not worker["staff_id"]:
                    raise WorkerStateUnreadable(path, f"{name}: invalid staff_id")
                required = ("ownership", "access_policy")
            else:
                required = ("ownership", "access_policy")
            for key in required:
                if key not in worker:
                    raise WorkerStateUnreadable(path, f"{name}: missing {key}")
                _ = _state_object(path, worker[key])
    return record


def validate_worker_state_value(path: Path, value: object) -> object:
    """The prompt's message-id manifest is the sole list-valued control record."""
    if path.name.endswith(".messages.json"):
        if not isinstance(value, list) or any(not isinstance(item, str) for item in cast(list[object], value)):
            raise WorkerStateUnreadable(path, "invalid pending message-id list")
        return cast(list[object], value)
    return validate_worker_state(path, value)


def _read_validated_json(path: Path, validate: Callable[[Path, object], object]) -> object:
    """Parse one complete publication, then apply the record's own schema."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OperationDeadlineExpired:
        raise
    except (OSError, UnicodeError) as error:
        raise WorkerStateUnreadable(path, str(error)) from error
    try:
        value = cast(object, json.loads(text))
    except (ValueError, UnicodeError) as error:
        raise WorkerStateUnreadable(path, str(error)) from error
    return validate(path, value)


def read_json_object(path: Path) -> dict[str, object]:
    """Strict atomic object snapshot without imposing a worker record schema."""
    return _state_object(path, _read_validated_json(path, _state_object))


def read_worker_value(path: Path) -> object:
    """Strict worker state or message-id manifest, including its nested schema."""
    return _read_validated_json(path, validate_worker_state_value)


def read_worker_state(path: Path) -> dict[str, object]:
    """Read one atomic worker snapshot."""
    return _state_object(path, read_worker_value(path))


@dataclass(frozen=True)
class WorkerStateFile:
    """Current pathname protected by a stable sidecar; never retains a data inode."""
    path: Path

    @property
    def name(self) -> str:
        return str(self.path)

    def read_object(self) -> dict[str, object]:
        return read_worker_state(self.path)

    def read(self) -> str:
        record = self.read_object()
        return json.dumps(record) if record else ""

    def publish(self, text: str) -> None:
        # Always validate the current evidence first. Repair alone may bypass this.
        _ = self.read_object()
        value = cast(object, json.loads(text))
        _ = validate_worker_state(self.path, value)
        write_text_atomic(self.path, text)


@contextmanager
def locked_state(path: Path, *, mode: int = fcntl.LOCK_EX,
                 deadline: float = NO_LOCK_DEADLINE) -> Generator[WorkerStateFile]:
    """Lock before opening data; replacement never changes the lock's inode."""
    if mode == fcntl.LOCK_SH and not path.parent.exists():
        yield WorkerStateFile(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        acquire_flock(lock, mode=mode, deadline=deadline)
        identity = path.resolve()
        _operation.state_files[identity] = mode
        try:
            yield WorkerStateFile(path)
        finally:
            del _operation.state_files[identity]
            acquire_flock(lock, mode=fcntl.LOCK_UN)


class SocketReady(Enum):
    """The watched connection can be read without blocking."""

    READY = "ready"


class WaitDeadlineExpired(Enum):
    """No relevant event arrived before the monotonic wait deadline."""

    EXPIRED = "expired"


@dataclass(frozen=True)
class StateFilesChanged:
    paths: frozenset[Path]


FileWaitResult = SocketReady | StateFilesChanged | WaitDeadlineExpired

# inotify's parent watches discover replacements; only file watches subscribe
# to content writes. Unrelated logs and heartbeats never enter our event queue.
_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_IN_REPLACEMENT = _IN_MOVED_FROM | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE
_IN_INVALIDATED = _IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED


@final
class LinuxFileChanges:
    """Watch state files directly, and names in parents only for replacements."""

    def __init__(self, paths: set[Path]) -> None:
        library = ctypes.CDLL(None, use_errno=True)
        initialize = cast(Callable[[int], int], library.inotify_init1)
        self._add_watch = cast(Callable[[int, bytes, int], int], library.inotify_add_watch)
        self._remove_watch = cast(Callable[[int, int], int], library.inotify_rm_watch)
        self.descriptor: int = initialize(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.descriptor < 0:
            raise OSError(ctypes.get_errno(), "cannot watch follower state")
        self.paths: set[Path] = paths
        self.watches: dict[int, Path] = {}
        self.directories: set[Path] = set()
        try:
            self._arm()
        except BaseException:
            self.close()
            raise

    def _arm(self) -> None:
        wanted: dict[Path, int] = {}
        for path in self.paths:
            directory = path.parent
            while not directory.is_dir():
                directory = directory.parent
            self.directories.add(directory)
            wanted[directory] = _IN_REPLACEMENT | _IN_DELETE_SELF | _IN_MOVE_SELF
            if path.is_file():
                wanted[path] = _IN_MODIFY | _IN_DELETE_SELF | _IN_MOVE_SELF | _IN_ATTRIB
        for path, mask in wanted.items():
            if path in self.watches.values():
                continue
            watch = self._add_watch(self.descriptor, os.fsencode(path), mask)
            if watch < 0:
                if ctypes.get_errno() == errno.ENOENT:
                    continue  # The already armed parent reports the next creation.
                raise OSError(ctypes.get_errno(), f"cannot watch {path}")
            self.watches[watch] = path

    def wait(self, connection: socket.socket, deadline: float) -> FileWaitResult:
        while time.monotonic() < deadline:
            ready, _, _ = select.select(
                [connection, self.descriptor], [], [], max(0.0, deadline - time.monotonic()))
            changed: set[Path] = set()
            if self.descriptor in ready:
                data = os.read(self.descriptor, 65536)
                offset = 0
                while offset < len(data):
                    watch, mask, _cookie, length = struct.unpack_from("iIII", data, offset)
                    name = os.fsdecode(data[offset + 16:offset + 16 + length].split(b"\0", 1)[0])
                    offset += 16 + length
                    path = self.watches.get(watch)
                    if mask & _IN_Q_OVERFLOW:
                        changed.update(self.paths)
                    if path is None:
                        continue
                    if path in self.directories:
                        target = path / name
                        changed.update(wanted for wanted in self.paths
                                       if target == wanted or target in wanted.parents)
                        # A replacement's pathname now names a different inode.
                        for old_watch, old_path in tuple(self.watches.items()):
                            if old_path == target and old_path not in self.directories:
                                _ = self._remove_watch(self.descriptor, old_watch)
                                _ = self.watches.pop(old_watch, None)
                    else:
                        changed.add(path)
                    if mask & _IN_INVALIDATED:
                        _ = self.watches.pop(watch, None)
                self._arm()
            if changed:
                return StateFilesChanged(frozenset(changed))
            if connection in ready:
                return SocketReady.READY
        return WaitDeadlineExpired.EXPIRED

    def close(self) -> None:
        os.close(self.descriptor)


@dataclass(frozen=True)
class WatchedFileVersion:
    """The identity and content-write timestamp of a named state file."""

    inode: int
    size: int
    modified_ns: int


class MissingWatchedFile(Enum):
    MISSING = "missing"


def _watched_file_version(path: Path) -> WatchedFileVersion | MissingWatchedFile:
    try:
        record = path.stat()
        return WatchedFileVersion(record.st_ino, record.st_size, record.st_mtime_ns)
    except FileNotFoundError:
        return MissingWatchedFile.MISSING


@final
class KqueueFileChanges:
    """Filter parent vnode events through the versions of the watched files."""

    def __init__(self, paths: set[Path]) -> None:
        self.paths: set[Path] = paths
        self.queue: select.kqueue = select.kqueue()
        self.watches: dict[Path, int] = {}
        self.versions: dict[Path, WatchedFileVersion | MissingWatchedFile] = {
            path: _watched_file_version(path) for path in paths}
        try:
            self._arm()
        except BaseException:
            self.close()
            raise

    def _arm(self) -> None:
        wanted = set(self.paths)
        for path in self.paths:
            directory = path.parent
            while not directory.is_dir():
                directory = directory.parent
            wanted.add(directory)
        for path in wanted - self.watches.keys():
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            self.watches[path] = descriptor
            flags = select.KQ_NOTE_WRITE | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
            if path in self.paths:
                flags |= select.KQ_NOTE_ATTRIB
            _ = self.queue.control([select.kevent(descriptor, filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=flags)], 0)

    def wait(self, connection: socket.socket, deadline: float) -> FileWaitResult:
        descriptor = connection.fileno()
        _ = self.queue.control([select.kevent(descriptor, filter=select.KQ_FILTER_READ,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR)], 0)
        try:
            while time.monotonic() < deadline:
                events = self.queue.control([], 64, max(0.0, deadline - time.monotonic()))
                changed: set[Path] = set()
                if any(event.filter == select.KQ_FILTER_VNODE for event in events):
                    for path in self.paths:
                        version = _watched_file_version(path)
                        if version != self.versions[path]:
                            self.versions[path] = version
                            changed.add(path)
                            old_descriptor = self.watches.pop(path, -1)
                            if old_descriptor >= 0:
                                os.close(old_descriptor)
                    for event in events:
                        if (event.filter == select.KQ_FILTER_VNODE
                                and event.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)):
                            for path, watched_descriptor in tuple(self.watches.items()):
                                if watched_descriptor == event.ident:
                                    os.close(self.watches.pop(path))
                    self._arm()
                if changed:
                    return StateFilesChanged(frozenset(changed))
                if any(event.filter == select.KQ_FILTER_READ and event.ident == descriptor for event in events):
                    return SocketReady.READY
            return WaitDeadlineExpired.EXPIRED
        finally:
            # No READ registration for an earlier connection may wake a moved worker.
            with contextlib.suppress(OSError):
                _ = self.queue.control([select.kevent(descriptor, filter=select.KQ_FILTER_READ,
                    flags=select.KQ_EV_DELETE)], 0)

    def close(self) -> None:
        self.queue.close()
        for descriptor in self.watches.values():
            os.close(descriptor)


def finished_run_status(session_dir: str) -> str:
    """Return the recorded outcome when the run has a finish time."""
    state_file = cast(str, import_module("scripts.lib.unit_runs").STATE_FILE)
    state = read_json_object(Path(session_dir) / state_file)
    status = state.get("status")
    return status if isinstance(status, str) and status and "finished_at" in state else ""


DETACHED_RUNS_DIR = "detached_runs"
DETACHED_RUN_START_GRACE_SECS = 60.0
