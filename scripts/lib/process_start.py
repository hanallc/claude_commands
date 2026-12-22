"""Read a process start without losing the reason for an absent identity."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING, NamedTuple, TypeVar

if TYPE_CHECKING:
    from typing import override
else:
    _Method = TypeVar("_Method")

    def override(method: _Method) -> _Method:
        return method


class Started:
    """A live process has this stored start identity."""

    def __init__(self, start: str) -> None:
        self.start: str = start

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Started and self.start == other.start


class Zombie:
    """An ended process still owns its PID and start identity."""

    def __init__(self, start: str) -> None:
        self.start: str = start

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Zombie and self.start == other.start


class Gone:
    """The process no longer exists."""

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Gone


class Unreadable:
    """The process can exist, but its start cannot be read."""

    def __init__(self, reason: str) -> None:
        self.reason: str = reason

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is Unreadable and self.reason == other.reason


if TYPE_CHECKING:
    ProcessStart = Started | Zombie | Gone | Unreadable
else:
    # Python 3.9 imports this module from board.sh. Annotations stay deferred.
    ProcessStart = object


def process_start_format() -> str:
    """Name the identity format used on this host."""
    return "darwin-lstart-utc-c-v1" if sys.platform == "darwin" else "linux-proc-stat22-v1"


class ProcessReadDeadline:
    """A monotonic deadline for reading a process start."""

    __slots__: tuple[str, ...] = ("_at",)

    def __init__(self, at: float) -> None:
        self._at: float = at

    @property
    def at(self) -> float:
        return self._at

    @override
    def __setattr__(self, name: str, value: object) -> None:
        if name != "_at" or hasattr(self, "_at"):
            raise AttributeError(f"cannot assign to {name!r}")
        object.__setattr__(self, name, value)

    @override
    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"cannot delete {name!r}")

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return (self.at,) == (other.at,)

    @override
    def __hash__(self) -> int:
        return hash((self.at,))

    @override
    def __repr__(self) -> str:
        return f"{type(self).__name__}(at={self.at!r})"


class StandardProcessReadBudget:
    """Use the standard process read timeout."""


if TYPE_CHECKING:
    ProcessReadBudget = StandardProcessReadBudget | ProcessReadDeadline
else:
    ProcessReadBudget = object

STANDARD_PROCESS_READ_BUDGET = StandardProcessReadBudget()


def ps_read_timeout(budget: ProcessReadBudget) -> float:
    """Limit the standard ps timeout to the time that remains."""
    cap = 5.0
    return min(cap, budget.at - time.monotonic()) if isinstance(budget, ProcessReadDeadline) else cap


def _darwin_start_and_state(text: str) -> Started | Zombie | Unreadable:
    fields = text.strip().rsplit(None, 1)
    if (len(fields) != 2 or not re.fullmatch(
            r"[A-Z][a-z]{2} [A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", fields[0])
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+<>-]*", fields[1])):
        return Unreadable("invalid ps process identity")
    return Zombie(fields[0]) if fields[1].startswith("Z") else Started(fields[0])


def process_start(pid: int, *, budget: ProcessReadBudget = STANDARD_PROCESS_READ_BUDGET) -> ProcessStart:
    """Check the budget before reading the start and use it to limit the ps timeout."""
    timeout = ps_read_timeout(budget)
    if timeout <= 0:
        return Unreadable("the process read reached its deadline")
    if sys.platform == "darwin":
        if pid <= 0:
            return Unreadable("invalid process id")
        try:
            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "lstart=", "-o", "stat="],
                capture_output=True, text=True, timeout=timeout, check=False,
                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        except (OSError, UnicodeError, subprocess.SubprocessError) as error:
            return Unreadable(str(error))
        if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
            return Gone()
        if result.returncode:
            return Unreadable(result.stderr.strip() or "ps failed")
        return _darwin_start_and_state(result.stdout)
    return proc_table_start(pid, Path(os.environ.get("VERIFY_PROC_ROOT", "/proc")))


def proc_table_start(pid: int, proc_root: Path) -> ProcessStart:
    """Read the process start from the specified Linux process table."""
    if pid <= 0:
        return Unreadable("invalid process id")
    try:
        path = proc_root / str(pid) / "stat"
        _, separator, rest = path.read_bytes().rpartition(b")")
        fields = rest.split()
        if not separator or len(fields) <= 19 or not fields[19].isdigit() or fields[0] not in (b"R", b"S", b"D", b"Z", b"T", b"t", b"X", b"x", b"K", b"W", b"P", b"I"):
            return Unreadable("invalid process stat fields")
        start = fields[19].decode("ascii")
        return Zombie(start) if fields[0] == b"Z" else Started(start)
    except (FileNotFoundError, ProcessLookupError):
        return Gone()
    except (OSError, UnicodeError) as error:
        return Unreadable(str(error))


class ProcessParentLink(NamedTuple):
    parent: int
    start_ticks: int


def read_process_parent(pid: int) -> ProcessParentLink:
    """Read the parent and start ticks of a live process from the host's proc table."""
    try:
        raw = (Path("/proc") / str(pid) / "stat").read_bytes()
    except FileNotFoundError as error:
        raise ProcessLookupError(f"process {pid} exited") from error
    _, close, tail = raw.rpartition(b")")
    fields = tail.split()
    if not close or len(fields) <= 19 or not fields[1].isdigit() or not fields[19].isdigit():
        raise ProcessLookupError(f"cannot read the parent and start of process {pid}")
    if fields[0] in {b"Z", b"X", b"x"}:
        raise ProcessLookupError(f"process {pid} exited")
    return ProcessParentLink(int(fields[1]), int(fields[19]))


class _DarwinProcessRow(NamedTuple):
    parent: int
    start_and_state: str


def _darwin_ancestor_starts(pid: int, strict: bool, budget: ProcessReadBudget) -> dict[int, str]:
    timeout = ps_read_timeout(budget)
    if timeout <= 0:
        raise TimeoutError("ancestor read reached its deadline")
    try:
        rows = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,lstart=,stat="], text=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, UnicodeError, subprocess.SubprocessError):
        if strict:
            raise
        return {}
    processes: dict[int, _DarwinProcessRow] = {}
    for row in rows.splitlines():
        if ps_read_timeout(budget) <= 0:
            raise TimeoutError("ancestor read reached its deadline")
        fields = row.split(None, 2)
        if len(fields) == 3 and fields[0].isascii() and fields[0].isdigit() and fields[1].isascii() and fields[1].isdigit():
            processes[int(fields[0])] = _DarwinProcessRow(int(fields[1]), fields[2])
    starts: dict[int, str] = {}
    while pid > 0 and pid not in starts and pid in processes:
        process = processes[pid]
        identity = _darwin_start_and_state(process.start_and_state)
        if not isinstance(identity, Started):
            break
        starts[pid] = identity.start
        pid = process.parent
    if strict and pid:
        raise ValueError(f"incomplete ancestor chain at process {pid}")
    return starts


def running_ancestor_starts(*, strict: bool = False,
                            budget: ProcessReadBudget = STANDARD_PROCESS_READ_BUDGET) -> dict[int, str]:
    """Return start identities for this process and its verified live ancestors."""
    pid = os.getpid()
    if os.uname().sysname == "Darwin":
        return _darwin_ancestor_starts(pid, strict, budget)

    starts: dict[int, str] = {}
    child_ticks = 0
    while pid > 0 and pid not in starts:
        if ps_read_timeout(budget) <= 0:
            raise TimeoutError("ancestor read reached its deadline")
        try:
            process = read_process_parent(pid)
        except (OSError, ValueError):
            if strict:
                raise
            break
        if starts and process.start_ticks > child_ticks:
            break
        child_ticks = process.start_ticks
        starts[pid] = str(process.start_ticks)
        pid = process.parent
    if strict and pid:
        raise ValueError(f"incomplete ancestor chain at process {pid}")
    return starts
