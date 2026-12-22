"""Admission of each List operation, and the stop that waits until no operation is in flight.

Each List operation holds the admission lock shared from its start to its last effect. A List stop takes the gate lock,
so that new operations wait, and then the admission lock exclusive. The state file keeps the stop after its tool dies:
the locks go, but a new operation reads the file and waits until the recovery command releases the List.
"""
from __future__ import annotations

import errno
import fcntl
import functools
import json
import os
import sys
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import conf, file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_lineage import caller_processes
from scripts.lib.process_stat import PROC_ROOT
from scripts.lib.showrunner_state import state_root

CONFIG = "list_stop"
STATE_FILE = "list-stop.json"
GATE_LOCK = ".list-stop.lock"
ADMISSION_LOCK = ".list-admission.lock"


class StopState(StrEnum):
    STOPPED = "stopped"
    BACKED_UP = "backed up"
    CHANGING = "changing"
    CHECKING = "checking"
    SWITCHED = "switched"
    RELEASED = "released"
    RESTORING = "restoring"


@dataclass(frozen=True)
class StopRecord:
    """The saved state of the last stop. `backup` is the folder of its backup."""
    name: str
    state: StopState
    backup: Path


class _StopFile(TypedDict):
    name: str
    state: str
    backup: str


class Admission(Enum):
    ADMITTED = "admitted"
    STOPPED = "stopped"


class DrainExpired(TimeoutError):
    """An operation in flight did not end in the time limit. The List has no change."""


def read() -> StopRecord | None:
    """Read the last stop. No file means that no stop was made."""
    try:
        saved = cast(_StopFile, json.loads((state_root() / STATE_FILE).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    return StopRecord(saved["name"], StopState(saved["state"]), Path(saved["backup"]))


def write(record: StopRecord) -> None:
    """Save the state. Only the holder of both locks calls it."""
    saved: _StopFile = {"name": record.name, "state": record.state, "backup": str(record.backup)}
    write_text_atomic(state_root() / STATE_FILE, json.dumps(saved, indent=1) + "\n")


def poll_seconds() -> float:
    """Give the time between two checks of an operation that waits for the release."""
    return conf.read_or_repository(CONFIG).number("wait_poll_seconds")


def is_stopped() -> bool:
    """Report if the state file keeps new operations out."""
    record = read()
    return record is not None and record.state is not StopState.RELEASED


def prepare() -> None:
    """Make the List folder and its two locks. The page server runs this at its start, before each operation."""
    root = state_root()
    root.mkdir(parents=True, exist_ok=True)
    for name in (GATE_LOCK, ADMISSION_LOCK):
        (root / name).touch(exist_ok=True)


@contextmanager
def operation(*, wait: bool = True) -> Generator[Admission]:
    """Hold admission for one List operation, from its start to its last effect.

    During a stop, wait until the List is released, or yield STOPPED when `wait` is false.
    A process that already holds admission is part of that operation, and so is each process that it started.
    """
    root = state_root()
    try:
        descriptor = file_lock.open_lock_descriptor(root / ADMISSION_LOCK, os.O_RDONLY | os.O_CLOEXEC, 0)
    except FileNotFoundError:
        # Only prepare() and a stop make the locks. Without them no stop ran, so the operation needs no admission.
        yield Admission.ADMITTED
        return
    told = False
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        while True:
            if _enter(root, stream.fileno()):
                break
            if _part_of_admitted_operation(root, stream.fileno()):
                break
            if not wait:
                yield Admission.STOPPED
                return
            if not told:
                print("The List is stopped. This command waits until the List is released.", file=sys.stderr)
                told = True
            time.sleep(poll_seconds())
        with file_lock.recorded(stream.fileno(), root / ADMISSION_LOCK):
            yield Admission.ADMITTED


# A process that cannot write the state folder, such as a read-only sandbox, cannot change the List either.
_NO_WRITE_ACCESS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


def admitted[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run the function as one List operation. In a List stop it waits until the release."""
    @functools.wraps(function)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        with ExitStack() as stack:
            try:
                _ = stack.enter_context(operation())
            except OSError as error:
                if error.errno not in _NO_WRITE_ACCESS:
                    raise
            return function(*args, **kwargs)
    return run


def _enter(root: Path, admission: int) -> bool:
    """Pass the gate and take admission. The gate stays closed for the full time of a stop."""
    with (root / GATE_LOCK).open(encoding="utf-8") as gate:
        return _try_lock(gate.fileno(), fcntl.LOCK_SH) and not is_stopped() and _try_lock(admission, fcntl.LOCK_SH)


def _try_lock(descriptor: int, kind: int) -> bool:
    try:
        fcntl.flock(descriptor, kind | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _part_of_admitted_operation(root: Path, admission: int) -> bool:
    """Report if this process, or a process that started it, holds admission. Then hold it too."""
    lineage = {process.pid for process in caller_processes(PROC_ROOT, os.getpid())}
    if not lineage & set(holders(root)):
        return False
    # Another thread of the server can end its operation here, and a stop can then take the lock. The lock has only the
    # stop as its holder then. A stop waits for the work of its own processes, so such a process continues.
    return _try_lock(admission, fcntl.LOCK_SH) or bool(lineage & set(holders(root)))


def holders(root: Path) -> tuple[int, ...]:
    """Give each process that holds admission now."""
    key = file_lock.device_key(root / ADMISSION_LOCK)
    # One read of the kernel table can omit a held lock while another lock ends.
    found = {pid for _ in range(file_lock.PROC_LOCKS_READS) for pid, _kind in file_lock.flock_holders(key)}
    return tuple(sorted(found))


@contextmanager
def drained(seconds: float) -> Generator[None]:
    """Keep new operations out and wait until each operation in flight ends. Hold the List until the block ends."""
    root = state_root()
    root.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    with file_lock.exclusive_within(root / GATE_LOCK, seconds) as gate:
        if gate is file_lock.LockResult.BUSY:
            raise DrainExpired("Another List stop holds the List.")
        with file_lock.exclusive_within(root / ADMISSION_LOCK, max(0.0, deadline - time.monotonic())) as admission:
            if admission is file_lock.LockResult.BUSY:
                raise DrainExpired(f"These processes still change the List: {', '.join(map(str, holders(root)))}.")
            yield
