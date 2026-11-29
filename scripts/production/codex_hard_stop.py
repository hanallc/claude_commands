"""Stop the live processes of one Codex account on Linux."""
from __future__ import annotations

import ctypes
import math
import os
import select
import signal
import stat
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from uuid import UUID

from scripts.herdr.herdr import is_claude_process, is_codex_process, proc_root
from scripts.lib import conf, process_start
from scripts.lib.process_stop import ProcessLifetime, pin_process, supported


CLEANUP_HOME_ENV = "CODEX_HARD_STOP_HOME"
CLEANUP_REQUEST_ENV = "CODEX_HARD_STOP_REQUEST"


class HardStopUnsupported(OSError):
    """This host cannot stop a process through a Linux pidfd."""


class ProcessNotEligible(Enum):
    NO_LIVE_MATCH = "no live match for the account and Codex tree"


class NoStopCapture(Enum):
    REQUESTED = "the caller does not capture worker state"


class NoResumeSession(Enum):
    FOUND = "the process has no proved resume session"


class WorkerCleanupTarget(TypedDict):
    worker: str
    session: str
    run: str
    open_pass: NotRequired[str]


class NoWorkerCleanupTarget(Enum):
    FOUND = "the stopped session has no worker cleanup target"


def capture_worker_cleanup(session: str) -> WorkerCleanupTarget | NoWorkerCleanupTarget:
    """Read the worker and its open pass before signaling the session."""
    from scripts.direct import progress_history, recorder_state
    from scripts.herdr import worker_panes
    from scripts.production import staff

    record = staff.local_snapshot()
    row = record.by_current_session(session)
    if row is None or row.kind != "worker":
        return NoWorkerCleanupTarget.FOUND
    try:
        run = worker_panes.worker_run(row, record=record)
    except recorder_state.OldRecorderState as error:
        raise ValueError(str(error)) from error
    dispatch = progress_history.active_dispatch(row.id, run)
    if isinstance(dispatch, progress_history.ActiveDispatchUnavailable):
        raise ValueError(dispatch.reason)
    target = WorkerCleanupTarget(worker=row.id, session=session, run=str(run))
    if isinstance(dispatch, progress_history.ActiveDispatch):
        target["open_pass"] = dispatch.instance_id
    return target


@dataclass(frozen=True)
class ProcessStopFailure:
    pid: int
    reason: str


@dataclass(frozen=True)
class HardStopReport:
    killed: tuple[int, ...]
    failures: tuple[ProcessStopFailure, ...]
    awaiting_exit: tuple[ProcessLifetime, ...] = ()
    sessions: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccountDirectory:
    device: int
    inode: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> AccountDirectory:
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError("the account home is not a directory")
        return cls(info.st_dev, info.st_ino)


def _process_home(root: Path, home: bytes) -> AccountDirectory:
    # openat2 keeps absolute symlinks and parent traversal inside the process root.
    if os.uname().machine not in {"x86_64", "aarch64"}:
        raise OSError("account home checks require openat2 on a supported architecture")
    syscall = cast(Callable[[int, int, bytes, object, int], int], ctypes.CDLL(None, use_errno=True).syscall)
    openat2 = 437
    resolve_in_root = 0x10
    resolve_no_magiclinks = 0x02
    options = (ctypes.c_uint64 * 3)(os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC, 0,
                                   resolve_in_root | resolve_no_magiclinks)
    root_fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fd = syscall(openat2, root_fd, home, ctypes.byref(options), ctypes.sizeof(options))
        if fd < 0:
            raise OSError(ctypes.get_errno(), "cannot verify CODEX_HOME in the process root")
        try:
            return AccountDirectory.from_stat(os.fstat(fd))
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


@dataclass(frozen=True)
class AccountProcess:
    lifetime: ProcessLifetime
    executable: str
    arguments: tuple[str, ...]

    def runs_codex(self) -> bool:
        name = Path(self.executable).name
        return name in {"codex", "codex-real"} or (
            name in {"node", "nodejs"} and len(self.arguments) > 1
            and is_codex_process((name, self.arguments[1])))

    def resume_session(self) -> str | NoResumeSession:
        if self.runs_codex():
            for argument, value in zip(self.arguments, self.arguments[1:]):
                if argument == "resume":
                    with suppress(ValueError):
                        if str(UUID(value)) == value:
                            return value
                    break
        return NoResumeSession.FOUND


@dataclass(frozen=True)
class CodexTreeProcess:
    member: AccountProcess
    leader: ProcessLifetime
    depth: int


def _account_process(root: Path, pid: int, home: AccountDirectory) -> AccountProcess | ProcessNotEligible:
    entry = root / str(pid)
    if entry.stat().st_uid != os.getuid():
        return ProcessNotEligible.NO_LIVE_MATCH
    start = process_start.proc_table_start(pid, root)
    if isinstance(start, process_start.Unreadable):
        raise OSError(start.reason)
    if not isinstance(start, process_start.Started):
        return ProcessNotEligible.NO_LIVE_MATCH
    environment = (entry / "environ").read_bytes().split(b"\0")
    homes = tuple(value.removeprefix(b"CODEX_HOME=") for value in environment if value.startswith(b"CODEX_HOME="))
    if len(homes) > 1:
        raise OSError("the process has more than one CODEX_HOME")
    if homes:
        directory = homes[0]
        if not os.path.isabs(directory):
            raise OSError("CODEX_HOME is relative")
    else:
        defaults = tuple(value.removeprefix(b"HOME=") for value in environment if value.startswith(b"HOME="))
        if len(defaults) != 1 or not os.path.isabs(defaults[0]):
            return ProcessNotEligible.NO_LIVE_MATCH
        directory = os.path.join(defaults[0], b".codex")
    if _process_home(entry / "root", directory) != home:
        return ProcessNotEligible.NO_LIVE_MATCH
    arguments = tuple(os.fsdecode(value) for value in (entry / "cmdline").read_bytes().split(b"\0") if value)
    if not arguments:
        raise OSError("the command line is unavailable")
    executable = os.readlink(entry / "exe").removesuffix(" (deleted)")
    if Path(executable).name == "claude" or is_claude_process(arguments):
        return ProcessNotEligible.NO_LIVE_MATCH
    if process_start.proc_table_start(pid, root) != start:
        return ProcessNotEligible.NO_LIVE_MATCH
    return AccountProcess(ProcessLifetime(pid, start.start), executable, arguments)


def _codex_tree_process(root: Path, pid: int, home: AccountDirectory) -> CodexTreeProcess | ProcessNotEligible:
    member = _account_process(root, pid, home)
    if isinstance(member, ProcessNotEligible):
        return member
    branch = member
    visited = {pid}
    while True:
        if isinstance(branch, AccountProcess) and branch.runs_codex():
            return CodexTreeProcess(member, branch.lifetime, len(visited) - 1)
        for line in (root / str(pid) / "status").read_bytes().splitlines():
            if line.startswith(b"PPid:") and (parent := line.removeprefix(b"PPid:").strip()).isdigit():
                pid = int(parent)
                break
        else:
            raise OSError("the process parent is unreadable")
        if pid <= 1 or pid in visited:
            return ProcessNotEligible.NO_LIVE_MATCH
        visited.add(pid)
        branch = _account_process(root, pid, home)


def _stop_account(account: AccountDirectory, root: Path, kill: Callable[[CodexTreeProcess], None]) -> HardStopReport:
    processes: list[CodexTreeProcess] = []
    failures: list[ProcessStopFailure] = []
    for entry in root.iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal() or (pid := int(entry.name)) <= 1:
            continue
        if pid == os.getpid():
            # The quota pass must finish the stop and start record cleanup.
            continue
        try:
            if isinstance(process := _codex_tree_process(root, pid, account), CodexTreeProcess):
                processes.append(process)
        except FileNotFoundError as error:
            if entry.is_dir():
                failures.append(ProcessStopFailure(pid, f"cannot read process: {error}"))
        except OSError as error:
            failures.append(ProcessStopFailure(pid, f"cannot read process: {error}"))

    killed: list[int] = []
    sessions: set[str] = set()
    # Keep ancestors alive until their selected descendants have been checked.
    for process in sorted(processes, key=lambda member: -member.depth):
        pid = process.member.lifetime.pid
        try:
            kill(process)
        except OSError as error:
            failures.append(ProcessStopFailure(pid, f"cannot kill process: {error}"))
        else:
            killed.append(pid)
            if isinstance(session := process.member.resume_session(), str):
                sessions.add(session)
    return HardStopReport(tuple(killed), tuple(failures), sessions=tuple(sorted(sessions)))


def _account_directory(home: Path) -> AccountDirectory:
    if not home.is_absolute():
        raise ValueError("the account home must be absolute")
    return AccountDirectory.from_stat(home.stat())


def stop(home: Path, *, root: Path, kill: Callable[[ProcessLifetime], None]) -> HardStopReport:
    """Signal each account match in a snapshot of the process table."""
    return _stop_account(_account_directory(home), root, lambda member: kill(member.member.lifetime))


def _wait_until_stopped(task: Path, grace: int) -> None:
    deadline = time.monotonic() + grace
    while True:
        threads = set(task.iterdir())
        if (threads and all(
                any(line.split()[:2] == [b"State:", b"T"] for line in (thread / "status").read_bytes().splitlines())
                for thread in threads) and threads == set(task.iterdir())):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("process stop was not confirmed after SIGSTOP")
        time.sleep(0.01)


def _wait_for_exit(observer: select.poll, pending: dict[int, int], grace: int) -> tuple[ProcessStopFailure, ...]:
    deadline = time.monotonic() + grace
    failures: list[ProcessStopFailure] = []
    while pending:
        timeout = math.ceil(max(0, deadline - time.monotonic()) * 1000)
        ready = observer.poll(timeout)
        if not ready:
            break
        for descriptor, events in ready:
            observer.unregister(descriptor)
            pid = pending.pop(descriptor)
            if not events & (select.POLLIN | select.POLLHUP):
                failures.append(ProcessStopFailure(pid, "pidfd exit check failed"))
        if time.monotonic() >= deadline:
            break
    failures.extend(ProcessStopFailure(pid, "exit not confirmed after SIGKILL") for pid in pending.values())
    return tuple(failures)


def unconfirmed_exits(processes: set[ProcessLifetime]) -> tuple[ProcessLifetime, ...]:
    """Check whether any recorded process lifetime still exists."""
    return _remaining_processes(processes, proc_root())


def _remaining_processes(processes: set[ProcessLifetime], root: Path) -> tuple[ProcessLifetime, ...]:
    remaining = []
    for process in sorted(processes, key=lambda process: process.pid):
        start = process_start.proc_table_start(process.pid, root)
        if isinstance(start, process_start.Unreadable) or start == process_start.Started(process.start):
            remaining.append(process)
    return tuple(remaining)


def stop_live(home: Path, *, capture_session: Callable[[str], None] | NoStopCapture = NoStopCapture.REQUESTED) -> HardStopReport:
    """Stop each pinned process before the final account check."""
    if not supported():
        raise HardStopUnsupported("the host does not support Linux pidfd stop")
    root = proc_root()
    account = _account_directory(home)
    grace = conf.read("shutdown").whole("kill_grace_seconds")
    observer = select.poll()
    pending: dict[int, ProcessLifetime] = {}
    with ExitStack() as pins:
        def kill(member: CodexTreeProcess) -> None:
            process = member.member.lifetime

            def require_match() -> None:
                if _codex_tree_process(root, process.pid, account) != member:
                    raise PermissionError("the process no longer matches the account and Codex tree")

            with ExitStack() as pin:
                descriptor = pin.enter_context(pin_process(process))
                session = member.member.resume_session()
                if isinstance(session, str) and not isinstance(capture_session, NoStopCapture):
                    capture_session(session)
                require_match()
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                try:
                    _wait_until_stopped(root / str(process.pid) / "task", grace)
                    require_match()
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                except BaseException:
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                    raise
                observer.register(descriptor, select.POLLIN)
                pending[descriptor] = process
                _ = pins.enter_context(pin.pop_all())

        report = _stop_account(account, root, kill)
        unconfirmed = _wait_for_exit(observer, {fd: process.pid for fd, process in pending.items()}, grace)
        unconfirmed_pids = {failure.pid for failure in unconfirmed}
        awaiting = {process for process in pending.values() if process.pid in unconfirmed_pids}
    return HardStopReport(report.killed, (*report.failures, *unconfirmed),
                          _remaining_processes(awaiting, root), report.sessions)
