"""Stop live processes for one agent account."""
from __future__ import annotations

import ctypes
import math
import os
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import cache
from importlib import import_module
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TYPE_CHECKING, TypedDict, cast
from uuid import UUID

from scripts.herdr.herdr_types import HerdrFailure
from scripts.herdr.pane_reader import proc_root
from scripts.herdr.herdr import codex_managed_daemon, is_claude_process, is_codex_process
from scripts.lib import agent_program, conf, process_start
from scripts.lib.process_stop import ProcessLifetime, pin_process, supported
from scripts.whoami.agent_accounts import ClaudeConfigHome, ClaudeConfigLayout
from scripts.production.development_roles import base_kind


CLEANUP_HOME_ENV = "CODEX_HARD_STOP_HOME"
CLEANUP_REQUEST_ENV = "CODEX_HARD_STOP_REQUEST"
CLAUDE_ACCOUNT_OVERRIDE_PREFIXES = tuple(
    os.fsencode(name) + b"=" for name in agent_program.CLAUDE_PROVIDER_OVERRIDES
)


class HardStopUnsupported(OSError):
    """This host cannot verify the target of the stop."""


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
    deferred: tuple[ProcessLifetime, ...] = ()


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
        return _runs_claude(self.executable, self.arguments)


def _runs_claude(path: str, arguments: tuple[str, ...]) -> bool:
    executable = Path(path)
    if is_claude_process((executable.name, *arguments[1:])):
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


@dataclass(frozen=True)
class DaemonThreads:
    sessions: frozenset[str]


def daemon_threads(home: Path, leader: ProcessLifetime) -> DaemonThreads | CodexSessionUnreadable:
    """Read the threads of the account's shared app-server daemon while it runs."""
    from scripts.message import codex_daemon

    root = proc_root()
    try:
        arguments = list(_process_arguments(root / str(leader.pid)))
    except OSError:
        return CodexSessionUnreadable.CURRENT
    if not codex_managed_daemon(arguments) or _remaining_processes({leader}, root) != (leader,):
        return CodexSessionUnreadable.CURRENT
    read = codex_daemon.loaded_sessions(home / "app-server-control/app-server-control.sock")
    if isinstance(read, codex_daemon.DaemonUnreadable):
        return CodexSessionUnreadable.CURRENT
    return DaemonThreads(frozenset(item.thread_id for item in read))


def leader_session(home: Path, leader: ProcessLifetime) -> RecordedCodexSession | CodexSessionUnreadable:
    """Read the leader's writable rollout from the Linux process table."""
    root = proc_root()
    started = process_start.Started(leader.start)
    try:
        observed = _process_identity(root, leader.pid, "codex")
    except OSError:
        return CodexSessionUnreadable.CURRENT
    if (not isinstance(observed, AccountProcess) or observed.lifetime != leader or not observed.runs_codex()
            or not observed.arguments or agent_program.codex_thread_host(list(observed.arguments))):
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


def _process_arguments(entry: Path) -> tuple[str, ...]:
    return tuple(os.fsdecode(value) for value in (entry / "cmdline").read_bytes().split(b"\0") if value)


def _process_identity(root: Path, pid: int, agent: AgentKind) -> AccountProcess | ProcessNotEligible:
    entry = root / str(pid)
    if entry.stat().st_uid != os.getuid():
        return ProcessNotEligible.NO_LIVE_MATCH
    start = process_start.proc_table_start(pid, root)
    if isinstance(start, process_start.Unreadable):
        raise OSError(start.reason)
    if not isinstance(start, process_start.Started):
        return ProcessNotEligible.NO_LIVE_MATCH
    arguments = _process_arguments(entry)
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


class ClaudeProcessIdentity(Enum):
    CLAUDE = "the process runs Claude"
    OTHER = "the process runs another program"
    UNKNOWN = "the process identity is unknown"


def _claude_process_identity(entry: Path) -> ClaudeProcessIdentity:
    try:
        executable = os.readlink(entry / "exe").removesuffix(" (deleted)")
    except OSError:
        executable = ""
    if executable and Path(executable).name not in {"node", "nodejs"}:
        return ClaudeProcessIdentity.CLAUDE if _runs_claude(executable, ()) else ClaudeProcessIdentity.OTHER
    try:
        arguments = _process_arguments(entry)
    except OSError:
        return ClaudeProcessIdentity.UNKNOWN
    if not arguments:
        return ClaudeProcessIdentity.UNKNOWN
    path = executable or arguments[0]
    if len(arguments) > 1 and Path(path).name in {"node", "nodejs"} and Path(arguments[1]).name == "claude":
        return ClaudeProcessIdentity.CLAUDE
    return ClaudeProcessIdentity.CLAUDE if _runs_claude(path, arguments) else ClaudeProcessIdentity.OTHER


def _owned_process(entry: Path) -> bool:
    try:
        return entry.stat().st_uid == os.getuid()
    except OSError:
        return False


def _unverified_claude_for_account(entry: Path, account: AccountDirectory) -> bool:
    if _claude_process_identity(entry) is ClaudeProcessIdentity.OTHER:
        return False
    try:
        observed = _observe_process_home(entry, "claude")
        return isinstance(observed, ObservedProcessHome) and _process_home(entry / "root", observed.directory) == account
    except OSError:
        return True


def _unverified_for_account(entry: Path, account: AccountDirectory, agent: AgentKind) -> bool:
    """Check whether an unreadable process is relevant to the account scan."""
    if not _owned_process(entry):
        return False
    if agent == "claude":
        return _unverified_claude_for_account(entry, account) and _owned_process(entry)
    try:
        observed = _observe_process_home(entry, "codex")
        return isinstance(observed, ObservedProcessHome) and _process_home(entry / "root", observed.directory) == account
    except OSError:
        try:
            name = Path(os.readlink(entry / "exe").removesuffix(" (deleted)")).name
            arguments = _process_arguments(entry) if name in {"node", "nodejs"} else ()
            return _runs_codex(name, arguments)
        except OSError:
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


if TYPE_CHECKING:
    from scripts.production import staff


class AccountStopPolicy(Protocol):
    def try_quota_member_move(self, owner: staff.StaffOwner, record: staff.StaffSnapshot,
                              home: Path | ClaudeConfigHome, now: datetime) -> bool: ...

    def quota_stop_account(self, family: AgentKind, home: Path | ClaudeConfigHome, now: datetime) -> str: ...


@dataclass(frozen=True)
class QuotaStopPlan:
    processes: tuple[AccountStopProcess, ...]
    signal: Callable[[AccountStopProcess], None]
    deferred: tuple[ProcessLifetime, ...] = ()


NO_RECOVERY_LEADERS: frozenset[ProcessLifetime] = frozenset()


def _owner_stop_signal(home: Path | ClaudeConfigHome, agent: AgentKind,
                       processes: tuple[AccountStopProcess, ...], kill: Callable[[AccountStopProcess], None], *,
                       recovery: frozenset[ProcessLifetime] = NO_RECOVERY_LEADERS) -> QuotaStopPlan:
    """Select legacy stops first. Recover only the test leaders from that pass."""
    from scripts.accounts import moves
    from scripts.agents import remote
    from scripts.production import staff

    if not processes:
        return QuotaStopPlan((), kill)
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    except (staff.StaffUnreadable, ValueError):
        return QuotaStopPlan(() if recovery else processes, kill)

    policy = cast(AccountStopPolicy, cast(object, import_module("scripts.accounts.accounts")))
    owners: dict[ProcessLifetime, staff.StaffOwner | staff.OwnerFenced | staff.OwnerStopped] = {}
    unowned: dict[ProcessLifetime, str] = {}
    recovering: set[ProcessLifetime] = set()
    refused: dict[ProcessLifetime, str] = {}

    @cache
    def local_host() -> str:
        return staff.worktree_host(remote.local_machine())

    def read_identity(leader: ProcessLifetime) -> str:
        if agent == "codex" and isinstance(home, Path):
            evidence = leader_session(home, leader)
            return evidence.session if isinstance(evidence, RecordedCodexSession) else ""
        return staff.runtime_id(leader.pid)

    for leader in dict.fromkeys(process.leader for process in processes if not recovery or process.leader in recovery):
        try:
            identity = read_identity(leader)
        except (OSError, ValueError, staff.StaffRefused, HerdrFailure, subprocess.SubprocessError):
            continue
        if not identity:
            continue
        owner = staff.resolve_native_owner(record, identity)
        if isinstance(owner, staff.LegacyOwner):
            continue
        if isinstance(owner, (staff.StaffOwner, staff.OwnerFenced, staff.OwnerStopped)):
            recorded = owner if isinstance(owner, staff.StaffOwner) else owner.owner
            if recorded.family != agent or base_kind(recorded.row.kind) not in ("producer", "unit", "showrunner", "worker"):
                continue
            owners[leader] = owner
            if (recovery and isinstance(owner, staff.StaffOwner)
                    and staff.worktree_host(owner.host) == local_host()):
                try:
                    if policy.try_quota_member_move(owner, record, home, datetime.now(timezone.utc)):
                        recovering.add(leader)
                except (OSError, ValueError, staff.StaffRefused, HerdrFailure, subprocess.SubprocessError) as error:
                    print(f"quota-alert: {owner.row.name}: account recovery failed: {error}", file=sys.stderr)
                if leader not in recovering:
                    # Read authority and quota before the signal callbacks take their locks.
                    try:
                        staff.require_current_owner(owner)
                        if not policy.quota_stop_account(agent, home, datetime.now(timezone.utc)):
                            refused[leader] = "the account can spend credits or has capacity"
                    except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
                        refused[leader] = str(error)
        elif not recovery:
            unowned[leader] = identity

    @cache
    def unowned_claim(leader: ProcessLifetime) -> moves.AdmittedMoveClaimLease | moves.NoAdmittedMemberMove | OSError:
        identity = unowned.get(leader)
        try:
            return moves.NoAdmittedMemberMove.NONE if identity is None else moves.native_group_claim_lease(identity)
        except OSError as error:
            return error

    def guarded(process: AccountStopProcess) -> None:
        leader = process.leader
        if leader in recovering:
            raise PermissionError("an account move owns the session")
        owner = owners.get(leader)
        if owner is None:
            claim = unowned_claim(leader)
            if isinstance(claim, OSError):
                raise claim
            if isinstance(claim, moves.AdmittedMoveClaimLease) and claim.is_fresh():
                raise PermissionError("an account move owns the session")
            kill(process)
            return
        if not isinstance(owner, staff.StaffOwner) or staff.worktree_host(owner.host) != local_host():
            raise PermissionError("the current owner is unavailable on this host")
        if leader in refused:
            raise PermissionError(refused[leader])
        try:
            with moves.claim_lock():
                if isinstance(moves.member_move_claim(owner.staff_id, owner.native_session), moves.MemberMoveClaim):
                    raise PermissionError("an account move owns the session")
                kill(process)
        except ValueError as error:
            raise PermissionError(str(error)) from error

    if recovery:
        return QuotaStopPlan(tuple(process for process in processes if process.leader in owners), guarded)
    return QuotaStopPlan(tuple(process for process in processes if process.leader not in owners), guarded, tuple(owners))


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
    account_home = account.home if isinstance(account, ClaudeAccountDirectories) else account
    for pid in _account_process_ids(root):
        entry = root / str(pid)
        try:
            process = _stop_process(root, pid, account, agent)
            if isinstance(process, AccountStopProcess):
                processes.append(process)
            elif process is ProcessNotEligible.CLAUDE_ACCOUNT_OVERRIDE:
                unverified.append(ProcessStopFailure(pid, process.value))
        except OSError as error:
            if _unverified_for_account(entry, account_home, agent):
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
            if not isinstance(process, AccountProcess) or not process.arguments or not process.runs_claude():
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
              after_signals: AccountSignalStep | StopWithoutCleanup = StopWithoutCleanup.REQUESTED,
              recovery: tuple[ProcessLifetime, ...] = (),
              ) -> HardStopReport:
    """Verify account processes, send SIGKILL, and check their exits."""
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
            if recovery and member.leader not in recovery:
                continue
            process = member.member.lifetime
            try:
                pinned[member] = pins.enter_context(pin_process(process))
            except OSError as error:
                unverified.append(ProcessStopFailure(process.pid, str(error)))
        def verify_match(member: AccountStopProcess) -> None:
            if _stop_process(root, member.member.lifetime.pid, account, agent) != member:
                raise PermissionError("the process no longer matches the account and agent")

        def signal_match(member: AccountStopProcess) -> None:
            signal.pidfd_send_signal(pinned[member], signal.SIGKILL)

        plan = QuotaStopPlan(tuple(pinned), signal_match)
        if agent == "codex" and not isinstance(before_signal, StopWithoutCleanup):
            plan = _owner_stop_signal(home, agent, tuple(pinned), signal_match, recovery=frozenset(recovery))
        if agent == "codex" and not recovery and plan.processes and not isinstance(before_signal, StopWithoutCleanup):
            before_signal(plan.processes)
            if _account_directory(home) != account:
                raise OSError("the account home changed before the stop")
        checked: dict[AccountStopProcess, int] = {}
        for member in plan.processes:
            process = member.member.lifetime
            try:
                verify_match(member)
            except OSError as error:
                unverified.append(ProcessStopFailure(process.pid, str(error)))
            else:
                if agent == "claude" and not isinstance(move_guard, StopWithoutMoveGuard) and move_guard(member.member):
                    continue
                checked[member] = pinned[member]
        if not checked:
            if agent == "codex" and not recovery and plan.processes and not isinstance(after_signals, StopWithoutCleanup):
                after_signals(())
            return HardStopReport((), (), unverified=tuple(unverified), deferred=plan.deferred)
        if (agent == "claude" or recovery) and _account_directory(home) != account:
            raise PermissionError("the account home changed during the process check")

        selected = tuple(checked)
        if agent == "claude" and not isinstance(before_signal, StopWithoutCleanup):
            plan = _owner_stop_signal(home, agent, selected, signal_match, recovery=frozenset(recovery))
            selected = plan.processes
            if recovery:
                for member in selected:
                    try:
                        verify_match(member)
                    except OSError as error:
                        unverified.append(ProcessStopFailure(member.member.lifetime.pid, str(error)))
                        del checked[member]
                selected = tuple(member for member in selected if member in checked)
        report = _signal_matches(selected, plan.signal,
                                 before_signal if agent == "claude" or recovery else StopWithoutCleanup.REQUESTED,
                                 after_signals)

        killed = set(report.killed)
        pending = {fd: member.member.lifetime for member, fd in checked.items() if member.member.lifetime.pid in killed}
        observer = select.poll()
        for descriptor in pending:
            observer.register(descriptor, select.POLLIN)
        unconfirmed = _wait_for_exit(observer, {fd: process.pid for fd, process in pending.items()},
                                     time.monotonic() + grace)

    unconfirmed_pids = {failure.pid for failure in unconfirmed}
    awaiting = tuple(process for process in pending.values() if process.pid in unconfirmed_pids)
    return HardStopReport(report.killed, (*report.failures, *unconfirmed), awaiting, tuple(unverified), plan.deferred)


@dataclass(frozen=True)
class ClaudeMoveProtection:
    sessions: frozenset[str]
    staff_coverage_unverified: bool = False

    def protects(self, process: AccountProcess) -> bool:
        from scripts.production import staff

        if not self.sessions and not self.staff_coverage_unverified:
            return False
        try:
            identity = staff.runtime_id(process.lifetime.pid)
        except (OSError, ValueError, staff.StaffRefused):
            identity = ""
        if identity:
            return identity in self.sessions or self.staff_coverage_unverified
        # An explicit print command cannot be a live group member.
        offset = 2 if Path(process.executable).name in {"node", "nodejs"} else 1
        return process.arguments[offset:offset + 1] not in {("-p",), ("--print",)}
