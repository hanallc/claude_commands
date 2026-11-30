"""Stop the live processes of one agent account on Linux."""
from __future__ import annotations

import ctypes
import math
import os
import select
import signal
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from uuid import UUID

from scripts.herdr.herdr import is_claude_process, is_codex_process, proc_root
from scripts.lib import conf, process_start
from scripts.lib.process_stop import ProcessLifetime, pin_process, supported
from scripts.whoami.agent_accounts import CLAUDE_ACCOUNT_OVERRIDE_NAMES, ClaudeConfigHome, ClaudeConfigLayout


CLEANUP_HOME_ENV = "CODEX_HARD_STOP_HOME"
CLEANUP_REQUEST_ENV = "CODEX_HARD_STOP_REQUEST"
CLAUDE_ACCOUNT_OVERRIDE_PREFIXES = tuple(os.fsencode(name) + b"=" for name in CLAUDE_ACCOUNT_OVERRIDE_NAMES)


class HardStopUnsupported(OSError):
    """This host cannot stop a process through a Linux pidfd."""


class ProcessNotEligible(Enum):
    NO_LIVE_MATCH = "no live match for the account and agent"
    CLAUDE_ACCOUNT_OVERRIDE = "the Claude process has an authentication or provider override"


class StopWithoutCleanup(Enum):
    REQUESTED = "the caller does not save a cleanup request"


class StopWithoutMoveGuard(Enum):
    REQUESTED = "the caller does not check Claude move coverage"


class WorkerCleanupTarget(TypedDict):
    worker: str
    session: str
    run: str
    open_pass: NotRequired[str]
    pass_unreadable: NotRequired[str]
    killed: NotRequired[Literal[True]]
    director: NotRequired[str]
    worker_name: NotRequired[str]


@dataclass(frozen=True)
class ProcessStopFailure:
    pid: int
    reason: str


@dataclass(frozen=True)
class HardStopReport:
    killed: tuple[int, ...]
    failures: tuple[ProcessStopFailure, ...]
    awaiting_exit: tuple[ProcessLifetime, ...] = ()
    unverified: tuple[ProcessStopFailure, ...] = ()


@dataclass(frozen=True)
class AccountDirectory:
    device: int
    inode: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> AccountDirectory:
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError("the account home is not a directory")
        return cls(info.st_dev, info.st_ino)


@dataclass(frozen=True)
class ClaudeAccountDirectories:
    home: AccountDirectory
    settings: AccountDirectory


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
            raise OSError(ctypes.get_errno(), "cannot verify the account home in the process root")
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
        return _runs_codex(Path(self.executable).name, self.arguments)

    def runs_claude(self) -> bool:
        executable = Path(self.executable)
        if is_claude_process((executable.name, *self.arguments[1:])):
            return True
        return (executable.parent.parts[-4:] == (".local", "share", "claude", "versions")
                and executable.name.count(".") >= 2
                and all(part.isascii() and part.isdecimal() for part in executable.name.split(".")))


def _runs_codex(name: str, arguments: tuple[str, ...]) -> bool:
    return name in {"codex", "codex-real"} or (
        name in {"node", "nodejs"} and len(arguments) > 1 and is_codex_process((name, arguments[1])))


@dataclass(frozen=True)
class AccountStopProcess:
    member: AccountProcess
    leader: ProcessLifetime


CodexTreeProcess = AccountStopProcess
AgentKind = Literal["codex", "claude"]


class VerifiedAccountHome(Enum):
    MATCH = "the process uses the account home"


@dataclass(frozen=True)
class RecordedCodexSession:
    session: str


class CodexSessionUnreadable(Enum):
    CURRENT = "the leader has no proved current session"


def leader_session(home: Path, leader: ProcessLifetime) -> RecordedCodexSession | CodexSessionUnreadable:
    """Read the leader's writable rollout from the Linux process table."""
    from scripts.production.staff_sources import codex_thread_host

    root = proc_root()
    started = process_start.Started(leader.start)
    try:
        observed = _process_identity(root, leader.pid, "codex")
    except OSError:
        return CodexSessionUnreadable.CURRENT
    if (not isinstance(observed, AccountProcess) or observed.lifetime != leader or not observed.runs_codex()
            or not observed.arguments or codex_thread_host(list(observed.arguments))):
        return CodexSessionUnreadable.CURRENT
    entry = root / str(leader.pid)
    sessions: set[str] = set()
    try:
        sessions_directory = (home / "sessions").resolve(strict=True)
        for descriptor in (entry / "fd").iterdir():
            try:
                rollout = descriptor.readlink()
                if (not rollout.is_relative_to(sessions_directory) or rollout.suffix != ".jsonl"
                        or not rollout.name.startswith("rollout-")):
                    continue
                session = rollout.stem[-36:]
                if str(UUID(session)) != session:
                    continue
            except (FileNotFoundError, ValueError):
                continue
            try:
                fields = (entry / "fdinfo" / descriptor.name).read_text().splitlines()
                flags = next((line.split()[1] for line in fields if line.startswith("flags:\t")), "0")
                if (int(flags, 8) & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR) and descriptor.readlink() == rollout:
                    sessions.add(session)
            except FileNotFoundError:
                continue
    except (OSError, ValueError, IndexError):
        return CodexSessionUnreadable.CURRENT
    if len(sessions) != 1 or process_start.proc_table_start(leader.pid, root) != started:
        return CodexSessionUnreadable.CURRENT
    return RecordedCodexSession(sessions.pop())


def _process_identity(root: Path, pid: int, agent: AgentKind) -> AccountProcess | ProcessNotEligible:
    entry = root / str(pid)
    if entry.stat().st_uid != os.getuid():
        return ProcessNotEligible.NO_LIVE_MATCH
    start = process_start.proc_table_start(pid, root)
    if isinstance(start, process_start.Unreadable):
        raise OSError(start.reason)
    if not isinstance(start, process_start.Started):
        return ProcessNotEligible.NO_LIVE_MATCH
    arguments = tuple(os.fsdecode(value) for value in (entry / "cmdline").read_bytes().split(b"\0") if value)
    executable = os.readlink(entry / "exe").removesuffix(" (deleted)")
    process = AccountProcess(ProcessLifetime(pid, start.start), executable, arguments)
    if agent == "codex" and (process.runs_claude() or is_claude_process(arguments)):
        return ProcessNotEligible.NO_LIVE_MATCH
    if process_start.proc_table_start(pid, root) != start:
        return ProcessNotEligible.NO_LIVE_MATCH
    return process


@dataclass(frozen=True)
class ObservedProcessHome:
    directory: bytes
    layout: ClaudeConfigLayout
    has_claude_override: bool

    def claude_config(self) -> ClaudeConfigHome:
        return ClaudeConfigHome(Path(os.fsdecode(self.directory)), self.layout)


def _observe_process_home(entry: Path, agent: AgentKind) -> ObservedProcessHome | ProcessNotEligible:
    environment = (entry / "environ").read_bytes().split(b"\0")
    variable = "CODEX_HOME" if agent == "codex" else "CLAUDE_CONFIG_DIR"
    prefix = variable.encode() + b"="
    homes = tuple(value.removeprefix(prefix) for value in environment if value.startswith(prefix))
    if len(homes) > 1:
        raise OSError(f"the process has more than one {variable}")
    layout = ClaudeConfigLayout.IMPLICIT
    if homes and (agent == "codex" or homes[0]):
        layout = ClaudeConfigLayout.EXPLICIT
        directory = homes[0]
        if not os.path.isabs(directory):
            raise OSError(f"{variable} is relative")
    else:
        defaults = tuple(value.removeprefix(b"HOME=") for value in environment if value.startswith(b"HOME="))
        if len(defaults) != 1 or not os.path.isabs(defaults[0]):
            return ProcessNotEligible.NO_LIVE_MATCH
        directory = os.path.join(defaults[0], f".{agent}".encode())
    override = agent == "claude" and any(value.startswith(CLAUDE_ACCOUNT_OVERRIDE_PREFIXES) for value in environment)
    return ObservedProcessHome(directory, layout, override)


def _verify_observed_home(root: Path, process: AccountProcess, home: AccountDirectory | ClaudeAccountDirectories,
                          observed: ObservedProcessHome) -> VerifiedAccountHome | ProcessNotEligible:
    pid = process.lifetime.pid
    process_root = root / str(pid) / "root"
    directory = observed.directory
    verified_home = _process_home(process_root, directory)
    if verified_home != (home.home if isinstance(home, ClaudeAccountDirectories) else home):
        return ProcessNotEligible.NO_LIVE_MATCH
    if isinstance(home, ClaudeAccountDirectories):
        settings_directory = observed.claude_config().settings_file().parent
        settings = verified_home if os.fsencode(settings_directory) == directory else _process_home(
            process_root, os.fsencode(settings_directory))
        if settings != home.settings:
            return ProcessNotEligible.NO_LIVE_MATCH
    if process_start.proc_table_start(pid, root) != process_start.Started(process.lifetime.start):
        return ProcessNotEligible.NO_LIVE_MATCH
    if observed.has_claude_override:
        return ProcessNotEligible.CLAUDE_ACCOUNT_OVERRIDE
    return VerifiedAccountHome.MATCH


def _verify_process_home(root: Path, process: AccountProcess, home: AccountDirectory | ClaudeAccountDirectories,
                         agent: AgentKind) -> VerifiedAccountHome | ProcessNotEligible:
    observed = _observe_process_home(root / str(process.lifetime.pid), agent)
    if isinstance(observed, ProcessNotEligible):
        return observed
    return _verify_observed_home(root, process, home, observed)


def _unverified_for_account(entry: Path, account: AccountDirectory) -> bool:
    """Check whether an unreadable process is relevant to the account scan."""
    try:
        owned = entry.stat().st_uid == os.getuid()
    except OSError:
        return False
    if not owned:
        return False
    try:
        observed = _observe_process_home(entry, "codex")
        return isinstance(observed, ObservedProcessHome) and _process_home(entry / "root", observed.directory) == account
    except OSError:
        try:
            name = Path(os.readlink(entry / "exe").removesuffix(" (deleted)")).name
            arguments = (tuple(os.fsdecode(part) for part in (entry / "cmdline").read_bytes().split(b"\0") if part)
                         if name in {"node", "nodejs"} else ())
            return _runs_codex(name, arguments)
        except OSError:
            pass
        return False


def _stop_process(root: Path, pid: int, home: AccountDirectory | ClaudeAccountDirectories,
                  agent: AgentKind) -> AccountStopProcess | ProcessNotEligible:
    member = _process_identity(root, pid, agent)
    if isinstance(member, ProcessNotEligible):
        return member
    if not member.arguments:
        raise OSError("the command line is unavailable")
    if agent == "claude":
        if not member.runs_claude():
            return ProcessNotEligible.NO_LIVE_MATCH
        verified = _verify_process_home(root, member, home, agent)
        if isinstance(verified, ProcessNotEligible):
            return verified
        return AccountStopProcess(member, member.lifetime)
    branch = member
    visited = {pid}
    member_home_verified = False
    while True:
        if isinstance(branch, AccountProcess) and branch.runs_codex():
            if not member_home_verified:
                if _verify_process_home(root, member, home, agent) is not VerifiedAccountHome.MATCH:
                    return ProcessNotEligible.NO_LIVE_MATCH
                member_home_verified = True
            if branch is member or _verify_process_home(root, branch, home, agent) is VerifiedAccountHome.MATCH:
                return AccountStopProcess(member, branch.lifetime)
        for line in (root / str(pid) / "status").read_bytes().splitlines():
            if line.startswith(b"PPid:") and (parent := line.removeprefix(b"PPid:").strip()).isdigit():
                pid = int(parent)
                break
        else:
            raise OSError("the process parent is unreadable")
        if pid <= 1 or pid in visited:
            return ProcessNotEligible.NO_LIVE_MATCH
        visited.add(pid)
        try:
            branch = _process_identity(root, pid, agent)
        except PermissionError:
            branch = ProcessNotEligible.NO_LIVE_MATCH


AccountCleanupStep = Callable[[tuple[AccountStopProcess, ...]], None]
AccountSignalStep = Callable[[tuple[ProcessLifetime, ...]], None]


@dataclass(frozen=True)
class AccountProcessScan:
    matches: tuple[AccountStopProcess, ...]
    unverified: tuple[ProcessStopFailure, ...]


def _account_process_ids(root: Path) -> Iterator[int]:
    # The quota pass must finish the stop and start record cleanup.
    own_pid = os.getpid()
    for entry in root.iterdir():
        if entry.name.isascii() and entry.name.isdecimal() and (pid := int(entry.name)) > 1 and pid != own_pid:
            yield pid


def _scan_account(account: AccountDirectory | ClaudeAccountDirectories, root: Path,
                  agent: AgentKind = "codex") -> AccountProcessScan:
    processes: list[AccountStopProcess] = []
    unverified: list[ProcessStopFailure] = []
    codex_home = account.home if isinstance(account, ClaudeAccountDirectories) else account
    for pid in _account_process_ids(root):
        entry = root / str(pid)
        try:
            process = _stop_process(root, pid, account, agent)
            if isinstance(process, AccountStopProcess):
                processes.append(process)
            elif process is ProcessNotEligible.CLAUDE_ACCOUNT_OVERRIDE:
                unverified.append(ProcessStopFailure(pid, process.value))
        except FileNotFoundError as error:
            if entry.is_dir() and (agent == "claude" or _unverified_for_account(entry, codex_home)):
                unverified.append(ProcessStopFailure(pid, f"cannot read process: {error}"))
        except OSError as error:
            if agent == "claude" or _unverified_for_account(entry, codex_home):
                unverified.append(ProcessStopFailure(pid, f"cannot read process: {error}"))
    return AccountProcessScan(tuple(processes), tuple(unverified))


def _signal_matches(processes: tuple[AccountStopProcess, ...], kill: Callable[[AccountStopProcess], None],
                    before_signal: AccountCleanupStep | StopWithoutCleanup,
                    after_signals: AccountSignalStep | StopWithoutCleanup) -> HardStopReport:
    if processes and not isinstance(before_signal, StopWithoutCleanup):
        before_signal(processes)
    killed: list[ProcessLifetime] = []
    failures: list[ProcessStopFailure] = []
    for process in processes:
        pid = process.member.lifetime.pid
        try:
            kill(process)
        except OSError as error:
            failures.append(ProcessStopFailure(pid, f"cannot kill process: {error}"))
        else:
            killed.append(process.member.lifetime)
    if processes and not isinstance(after_signals, StopWithoutCleanup):
        after_signals(tuple(killed))
    return HardStopReport(tuple(process.pid for process in killed), tuple(failures))


def _account_directory(home: Path | ClaudeConfigHome) -> AccountDirectory | ClaudeAccountDirectories:
    directory = home.directory if isinstance(home, ClaudeConfigHome) else home
    if not directory.is_absolute():
        raise ValueError("the account home must be absolute")
    account = AccountDirectory.from_stat(directory.stat())
    if isinstance(home, ClaudeConfigHome):
        settings = AccountDirectory.from_stat(home.settings_file().parent.stat())
        return ClaudeAccountDirectories(account, settings)
    return account


def linked_implicit_claude_homes(numbered_homes: Iterable[Path]) -> tuple[ClaudeConfigHome, ...]:
    """Find implicit Claude homes that use one of the numbered directories."""
    if not supported():
        return ()
    numbered: set[AccountDirectory] = set()
    for path in numbered_homes:
        try:
            numbered.add(AccountDirectory.from_stat(path.stat()))
        except OSError:
            continue
    if not numbered:
        return ()

    root = proc_root()
    try:
        pids = tuple(_account_process_ids(root))
    except OSError:
        return ()
    found: dict[ClaudeConfigHome, None] = {}
    for pid in pids:
        try:
            process = _process_identity(root, pid, "claude")
            if not isinstance(process, AccountProcess) or not process.runs_claude():
                continue
            observed = _observe_process_home(root / str(pid), "claude")
            if (not isinstance(observed, ObservedProcessHome) or observed.layout is not ClaudeConfigLayout.IMPLICIT
                    or observed.has_claude_override):
                continue
            config = observed.claude_config()
            if config in found:
                continue
            home = _account_directory(config)
            if (isinstance(home, ClaudeAccountDirectories) and home.home in numbered
                    and _verify_observed_home(root, process, home, observed) is VerifiedAccountHome.MATCH):
                found[config] = None
        except OSError:
            continue
    return tuple(found)


def stop(home: Path, *, root: Path, kill: Callable[[ProcessLifetime], None],
         agent: AgentKind = "codex",
         before_signal: AccountCleanupStep | StopWithoutCleanup = StopWithoutCleanup.REQUESTED,
         after_signals: AccountSignalStep | StopWithoutCleanup = StopWithoutCleanup.REQUESTED) -> HardStopReport:
    """Signal each account match in a snapshot of the process table."""
    scan = _scan_account(_account_directory(home), root, agent)
    report = _signal_matches(scan.matches, lambda member: kill(member.member.lifetime), before_signal, after_signals)
    return HardStopReport(report.killed, report.failures, unverified=scan.unverified)


def _wait_for_exit(observer: select.poll, pending: dict[int, int], deadline: float) -> tuple[ProcessStopFailure, ...]:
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
    remaining: list[ProcessLifetime] = []
    for process in sorted(processes, key=lambda process: process.pid):
        start = process_start.proc_table_start(process.pid, root)
        if isinstance(start, process_start.Unreadable) or start == process_start.Started(process.start):
            remaining.append(process)
    return tuple(remaining)


def stop_live(home: Path | ClaudeConfigHome, *,
              agent: AgentKind = "codex",
              move_guard: Callable[[AccountProcess], bool] | StopWithoutMoveGuard = StopWithoutMoveGuard.REQUESTED,
              before_signal: AccountCleanupStep | StopWithoutCleanup = StopWithoutCleanup.REQUESTED,
              after_signals: AccountSignalStep | StopWithoutCleanup = StopWithoutCleanup.REQUESTED) -> HardStopReport:
    """Check every pinned match, then send SIGKILL."""
    if not supported():
        raise HardStopUnsupported("the host does not support Linux pidfd stop")
    root = proc_root()
    account = _account_directory(home)
    grace = conf.read("shutdown").whole("kill_grace_seconds")
    scan = _scan_account(account, root, agent) if agent == "claude" else _scan_account(account, root)
    unverified = list(scan.unverified)
    with ExitStack() as pins:
        pinned: dict[AccountStopProcess, int] = {}
        for member in scan.matches:
            process = member.member.lifetime
            try:
                pinned[member] = pins.enter_context(pin_process(process))
            except OSError as error:
                unverified.append(ProcessStopFailure(process.pid, str(error)))
        if agent == "codex" and pinned and not isinstance(before_signal, StopWithoutCleanup):
            before_signal(tuple(pinned))
            if _account_directory(home) != account:
                raise OSError("the account home changed before the stop")
        checked: dict[AccountStopProcess, int] = {}
        for member, descriptor in pinned.items():
            process = member.member.lifetime
            try:
                if _stop_process(root, process.pid, account, agent) != member:
                    raise PermissionError("the process no longer matches the account and agent")
            except OSError as error:
                unverified.append(ProcessStopFailure(process.pid, str(error)))
            else:
                if agent == "claude" and not isinstance(move_guard, StopWithoutMoveGuard) and move_guard(member.member):
                    continue
                checked[member] = descriptor
        if not checked:
            if agent == "codex" and pinned and not isinstance(after_signals, StopWithoutCleanup):
                after_signals(())
            return HardStopReport((), (), unverified=tuple(unverified))
        if agent == "claude" and _account_directory(home) != account:
            raise PermissionError("the account home changed during the process check")

        report = _signal_matches(tuple(checked), lambda member: signal.pidfd_send_signal(checked[member], signal.SIGKILL),
                                 before_signal if agent == "claude" else StopWithoutCleanup.REQUESTED, after_signals)

        killed = set(report.killed)
        pending = {fd: member.member.lifetime for member, fd in checked.items() if member.member.lifetime.pid in killed}
        observer = select.poll()
        for descriptor in pending:
            observer.register(descriptor, select.POLLIN)
        unconfirmed = _wait_for_exit(observer, {fd: process.pid for fd, process in pending.items()},
                                     time.monotonic() + grace)

    unconfirmed_pids = {failure.pid for failure in unconfirmed}
    awaiting = tuple(process for process in pending.values() if process.pid in unconfirmed_pids)
    return HardStopReport(report.killed, (*report.failures, *unconfirmed), awaiting, tuple(unverified))
