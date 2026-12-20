"""Stop live processes for one agent account."""
from __future__ import annotations

import ctypes
import errno
import json
import math
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time
from _thread import start_new_thread
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import cache
from importlib import import_module
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TYPE_CHECKING, TypedDict, cast, final
from uuid import UUID

from scripts.accounts import refusals
from scripts.herdr.herdr_types import HerdrFailure
from scripts.herdr.pane_reader import proc_root
from scripts.herdr.herdr import codex_managed_daemon, is_claude_process, is_codex_process
from scripts.lib import agent_program, conf, operation_deadline, process_start
from scripts.lib.mac_process_executable import MacProcessExecutable
from scripts.lib.process_stop import ProcessLifetime, pin_process, supported
from scripts.whoami import usage_store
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


class LocalStop(Enum):
    REQUESTED = "the stop has no remote authorization"


@dataclass
class MacStopRequestChannel:
    descriptor: int
    _revoked: bool = field(default=False, init=False)

    def verify_open(self) -> None:
        """The channel can close between this check and the signal."""
        if not self._revoked:
            try:
                _ = os.read(self.descriptor, 1)
            except BlockingIOError:
                return
            except OSError:
                self._revoked = True
                raise
            self._revoked = True
        raise PermissionError("the Mac stop request channel closed")


@dataclass(frozen=True)
class FreshMacWeeklyWindow:
    stored: usage_store.StoredWindow
    observed_at: datetime


def fresh_mac_weekly_window(window: object, now: datetime, stale_after: timedelta) -> FreshMacWeeklyWindow | refusals.NoReading:
    """Validate one weekly window and check its age."""
    if not isinstance(window, dict):
        return refusals.NoReading()
    fields = cast(dict[str, object], window)
    left, at, resets = fields.get("left"), fields.get("at"), fields.get("resets")
    if (not isinstance(left, (int, float)) or isinstance(left, bool) or not 0 <= left <= 100
            or not isinstance(at, str) or not isinstance(resets, str)):
        return refusals.NoReading()
    stored = usage_store.StoredWindow(left=left, at=at, resets=resets)
    reading = refusals.usage_reading_with_age("claude", {"weekly": stored}, now, stale_after)
    if isinstance(reading, refusals.FreshReading):
        return FreshMacWeeklyWindow(stored, reading.weekly.at)
    return refusals.NoReading()


@dataclass(frozen=True)
class WeeklyZero:
    """The natedev reading that found an account's weekly allowance at zero."""

    tool: Literal["Claude", "Codex"]
    login: str
    observed_at: datetime

    def verify_no_newer_allowance(self) -> None:
        weekly = usage_store.load().get(usage_store.key(self.tool, self.login), {}).get("weekly")
        if weekly is None:
            return
        stale_after = timedelta(minutes=conf.read("accounts").whole("usage_stale_minutes"))
        reading = fresh_mac_weekly_window(weekly, datetime.now(timezone.utc), stale_after)
        if (isinstance(reading, FreshMacWeeklyWindow) and reading.stored["left"] > 0
                and reading.observed_at > self.observed_at):
            raise PermissionError(f"a newer Mac weekly reading shows {self.tool} allowance")


@dataclass(frozen=True)
class MacStopAuthorization:
    channel: MacStopRequestChannel
    weekly_zero: WeeklyZero

    def verify_before_signal(self) -> None:
        self.weekly_zero.verify_no_newer_allowance()
        self.channel.verify_open()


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

    def encode(self) -> str:
        """Encode the Mac stop report."""
        fields = asdict(self)
        del fields["deferred"]
        return json.dumps(fields)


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
    from scripts.accounts import moves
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
    if sys.platform == "darwin":
        reader = MacProcesses()
        remaining: list[ProcessLifetime] = []
        for process in sorted(processes, key=lambda process: process.pid):
            try:
                current = reader.identity(process.pid)
            except OSError:
                remaining.append(process)
            else:
                if isinstance(current, MacSignalTarget) and current.lifetime == process:
                    remaining.append(process)
        return tuple(remaining)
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
              mac_authorization: MacStopAuthorization | LocalStop = LocalStop.REQUESTED,
              recovery: tuple[ProcessLifetime, ...] = (),
              ) -> HardStopReport:
    """Verify account processes, send SIGKILL, and check their exits."""
    if sys.platform == "darwin":
        return _stop_mac(home, agent, move_guard, before_signal, after_signals, mac_authorization)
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


@final
class _MacBSDIdentity(ctypes.Structure):
    """Match the fields used from Darwin's proc_bsdinfowithuniqid."""

    _fields_ = [
        ("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("exit_status", ctypes.c_uint32),
        ("pid", ctypes.c_uint32), ("parent_pid", ctypes.c_uint32), ("uid", ctypes.c_uint32),
        ("bsd_fields", ctypes.c_byte * 96), ("seconds", ctypes.c_uint64), ("microseconds", ctypes.c_uint64),
        ("executable_uuid", ctypes.c_byte * 16), ("unique_id", ctypes.c_uint64), ("parent_id", ctypes.c_uint64),
        ("version", ctypes.c_int32), ("parent_version", ctypes.c_int32), ("reserved", ctypes.c_uint64 * 2),
    ]
    status: int = 0
    pid: int = 0
    parent_pid: int = 0
    uid: int = 0
    seconds: int = 0
    microseconds: int = 0
    unique_id: int = 0
    version: int = 0


@dataclass(frozen=True)
class MacSignalTarget:
    lifetime: ProcessLifetime
    pid_version: int
    # A parent can exit and leave its child to launchd; the child stays the same process.
    parent: int = field(default=0, compare=False)


@final
class MacProcesses:
    """Read and signal macOS processes through libproc and kqueue."""

    def __init__(self) -> None:
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        try:
            self.list_pids = cast(Callable[[int, int, object, int], int], library.proc_listpids)
            self.read_info = cast(Callable[[int, int, object, object, int], int], library.proc_pidinfo)
            self._executable = MacProcessExecutable(library)
            self.send_signal = cast(Callable[[object, int], int], library.proc_signal_with_audittoken)
        except AttributeError as error:
            raise HardStopUnsupported("macOS process identity or signal support is unavailable") from error

    def pids(self) -> tuple[int, ...]:
        uid_only = 4  # PROC_UID_ONLY
        uid = os.getuid()
        size = self.list_pids(uid_only, uid, None, 0)
        pid_size = ctypes.sizeof(ctypes.c_int)
        if size <= 0 or size % pid_size:
            raise OSError("cannot size the macOS process list")
        buffer = (ctypes.c_int * (2 * size // pid_size))()
        used = self.list_pids(uid_only, uid, buffer, ctypes.sizeof(buffer))
        if used < 0 or used >= ctypes.sizeof(buffer) or used % pid_size:
            raise OSError("cannot read the full macOS process list")
        return tuple(buffer[:used // pid_size])

    def identity(self, pid: int) -> MacSignalTarget | process_start.Gone:
        info = _MacBSDIdentity()
        size = ctypes.sizeof(info)
        _ = ctypes.set_errno(0)
        bsd_info_with_unique_id = 18  # PROC_PIDT_BSDINFOWITHUNIQID
        count = self.read_info(pid, bsd_info_with_unique_id, ctypes.c_uint64(1), ctypes.byref(info), size)
        if count != size:
            error = ctypes.get_errno()
            if error in (errno.ESRCH, errno.ENOENT):
                return process_start.Gone()
            raise OSError(error, "cannot read macOS process identity")
        if (info.pid != pid or info.uid != os.getuid() or not info.seconds or info.microseconds >= 1_000_000
                or not info.unique_id or not info.version):
            raise OSError("cannot verify macOS process identity")
        if info.status == 5:  # SZOMB
            return process_start.Gone()
        return MacSignalTarget(ProcessLifetime(pid, f"{info.seconds}.{info.microseconds:06d}/{info.unique_id}"),
                               info.version, info.parent_pid)

    def executable(self, pid: int) -> str:
        return self._executable(pid)

    def arguments(self, pid: int) -> bytes:
        try:
            sysctl = cast(Callable[[object, int, object, object, object, int], int],
                          ctypes.CDLL(None, use_errno=True).sysctl)
        except AttributeError as error:
            raise OSError("kernel process reader unavailable") from error
        limit = ctypes.c_int()
        size = ctypes.c_size_t(ctypes.sizeof(limit))
        argmax = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
        if sysctl(argmax, len(argmax), ctypes.byref(limit), ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno(), "kernel argument limit unavailable")
        if size.value != ctypes.sizeof(limit) or limit.value <= ctypes.sizeof(ctypes.c_int):
            raise OSError("kernel argument limit is invalid")
        buffer = ctypes.create_string_buffer(limit.value)
        size.value = limit.value
        query = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        if sysctl(query, len(query), buffer, ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno(), "kernel process record unavailable")
        if size.value >= limit.value:
            raise OSError("kernel process record may be truncated")
        return ctypes.string_at(buffer, size.value)

    def exit_queue(self) -> select.kqueue:
        return select.kqueue()

    def watch_exit(self, queue: select.kqueue, pid: int) -> None:
        _ = queue.control([select.kevent(pid, select.KQ_FILTER_PROC,
            select.KQ_EV_ADD | select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)], 0)

    def exits(self, queue: select.kqueue, count: int, timeout: float) -> set[int]:
        return {int(event.ident) for event in queue.control([], count, timeout)
                if event.filter == select.KQ_FILTER_PROC and event.fflags & select.KQ_NOTE_EXIT
                and not event.flags & select.KQ_EV_ERROR}

    def kill(self, target: MacSignalTarget) -> None:
        token = (ctypes.c_uint32 * 8)()
        token[5], token[7] = target.lifetime.pid, target.pid_version
        error = self.send_signal(ctypes.byref(token), signal.SIGKILL)
        if error:
            raise OSError(error, "cannot signal the verified macOS process")


def _mac_claude_match(payload: bytes, executable: str, target: MacSignalTarget,
                      home: AccountDirectory | ClaudeAccountDirectories,
                      installed_scripts: agent_program.VerifiedClaudeScripts
                      ) -> AccountStopProcess | ProcessNotEligible:
    from scripts.whoami.account import procargs2_parts

    override = False
    home_keys: dict[str, int] = {}

    def keep(name: str) -> bool:
        nonlocal override
        if name in agent_program.CLAUDE_PROVIDER_OVERRIDES:
            override = True
        if name not in {"HOME", "CLAUDE_CONFIG_DIR"}:
            return False
        home_keys[name] = home_keys.get(name, 0) + 1
        if name == "CLAUDE_CONFIG_DIR" and home_keys[name] > 1:
            raise ValueError("the process has more than one CLAUDE_CONFIG_DIR")
        return True

    parts = procargs2_parts(payload, keep)
    process = AccountProcess(target.lifetime, executable, parts.arguments)
    if Path(executable).name in {"node", "nodejs"}:
        if len(parts.arguments) < 2 or not installed_scripts.matches(parts.arguments[1]):
            return ProcessNotEligible.NO_LIVE_MATCH
    elif not process.runs_claude():
        return ProcessNotEligible.NO_LIVE_MATCH
    directory = parts.environment.get("CLAUDE_CONFIG_DIR", "")
    layout = ClaudeConfigLayout.EXPLICIT if directory else ClaudeConfigLayout.IMPLICIT
    if directory and not os.path.isabs(directory):
        raise ValueError("CLAUDE_CONFIG_DIR is relative")
    if not directory:
        default = parts.environment.get("HOME", "")
        if home_keys.get("HOME") != 1 or not os.path.isabs(default):
            return ProcessNotEligible.NO_LIVE_MATCH
        directory = os.path.join(default, ".claude")
    config: Path | ClaudeConfigHome = Path(directory)
    if isinstance(home, ClaudeAccountDirectories):
        config = ClaudeConfigHome(config, layout)
    if _account_directory(config) != home:
        return ProcessNotEligible.NO_LIVE_MATCH
    if override:
        return ProcessNotEligible.CLAUDE_ACCOUNT_OVERRIDE
    return AccountStopProcess(process, target.lifetime)


@dataclass(frozen=True)
class _MacSelection:
    """The verified macOS matches of one agent, and how each one is checked again before its signal."""

    checked: dict[AccountStopProcess, MacSignalTarget]
    unverified: list[ProcessStopFailure]
    verify: Callable[[AccountStopProcess, MacSignalTarget, bytes], None]


# Waits before each new read of a macOS process that failed a read. A process that exits
# during the scan fails its reads for a short time before libproc reports it gone.
_MAC_REREAD_WAITS_SECONDS = (0.0, 0.05, 0.2)


def _read_mac_process[Row](reader: MacProcesses, pid: int,
                           read: Callable[[MacSignalTarget], Row]) -> Row | process_start.Gone:
    """Read one listed macOS process, and skip a short-lived process that exits during the read.

    A failed read is tried again after each wait; the failure after the last wait propagates.
    """
    def read_once() -> Row | process_start.Gone:
        target = reader.identity(pid)
        return read(target) if isinstance(target, MacSignalTarget) else target

    for wait in _MAC_REREAD_WAITS_SECONDS:
        try:
            return read_once()
        except (OSError, ValueError):
            time.sleep(wait)
    return read_once()


def _mac_claude_selection(reader: MacProcesses, account: AccountDirectory | ClaudeAccountDirectories,
                          move_guard: Callable[[AccountProcess], bool] | StopWithoutMoveGuard) -> _MacSelection:
    installed_scripts = agent_program.verified_claude_scripts()
    checked: dict[AccountStopProcess, MacSignalTarget] = {}
    unverified: list[ProcessStopFailure] = []
    for pid in reader.pids():
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            read = _read_mac_process(reader, pid, lambda target: (target, _mac_claude_match(
                reader.arguments(pid), reader.executable(pid), target, account, installed_scripts)))
            if isinstance(read, process_start.Gone):
                continue
            target, match = read
            if isinstance(match, ProcessNotEligible):
                if match is ProcessNotEligible.CLAUDE_ACCOUNT_OVERRIDE:
                    unverified.append(ProcessStopFailure(pid, match.value))
                continue
            if not isinstance(move_guard, StopWithoutMoveGuard) and move_guard(match.member):
                continue
            checked[match] = target
        except (OSError, ValueError) as error:
            unverified.append(ProcessStopFailure(pid, str(error)))

    def verify(match: AccountStopProcess, target: MacSignalTarget, payload: bytes) -> None:
        try:
            verified = _mac_claude_match(payload, match.member.executable, target, account, installed_scripts)
        except ValueError as error:
            raise PermissionError("the macOS process arguments changed before the signal") from error
        if isinstance(verified, ProcessNotEligible):
            raise PermissionError("the macOS process no longer matches the account and agent")

    return _MacSelection(checked, unverified, verify)


@dataclass(frozen=True)
class _MacCodexRow:
    target: MacSignalTarget
    process: AccountProcess
    home: AccountDirectory | ProcessNotEligible


def _mac_codex_environment(payload: bytes) -> tuple[tuple[str, ...], Path | ProcessNotEligible]:
    """Read the arguments and the Codex home of one macOS process, as the Linux scan reads them."""
    from scripts.whoami.account import procargs2_parts

    counts: dict[str, int] = {}

    def keep(name: str) -> bool:
        if name not in {"HOME", "CODEX_HOME"}:
            return False
        counts[name] = counts.get(name, 0) + 1
        if name == "CODEX_HOME" and counts[name] > 1:
            raise ValueError("the process has more than one CODEX_HOME")
        return True

    parts = procargs2_parts(payload, keep)
    if "CODEX_HOME" in parts.environment:
        directory = parts.environment["CODEX_HOME"]
        if not os.path.isabs(directory):
            raise ValueError("CODEX_HOME is relative")
        return parts.arguments, Path(directory)
    default = parts.environment.get("HOME", "")
    if counts.get("HOME") != 1 or not os.path.isabs(default):
        return parts.arguments, ProcessNotEligible.NO_LIVE_MATCH
    return parts.arguments, Path(default) / ".codex"


def _mac_codex_home(directory: Path | ProcessNotEligible, homes: dict[Path, AccountDirectory | ProcessNotEligible]
                    ) -> AccountDirectory | ProcessNotEligible:
    if isinstance(directory, ProcessNotEligible):
        return directory
    if directory not in homes:
        try:
            homes[directory] = AccountDirectory.from_stat(directory.stat())
        except FileNotFoundError:
            homes[directory] = ProcessNotEligible.NO_LIVE_MATCH
    return homes[directory]


def _observe_mac_codex_claim(reader: MacProcesses, leader: MacSignalTarget, account_config: conf.ConfigRead
                             ) -> moves.ObservedAdmittedMoveClaim | moves.NoAdmittedMemberMove:
    """Read an admitted claim for this exact leader within its own deadline."""
    from scripts.accounts import moves
    from scripts.herdr import pane_reader
    from scripts.production import staff

    pid = leader.lifetime.pid
    try:
        check_seconds = account_config.number("move.mac_codex_claim_check_seconds")
        with operation_deadline.within(time.monotonic() + check_seconds):
            if not any(moves.member_move_claim_folder().glob("native-*")):
                return moves.NoAdmittedMemberMove.NONE
            if reader.identity(pid) != leader:
                return moves.NoAdmittedMemberMove.NONE
            identity = pane_reader.native_process(pid, "codex").current_identity
            operation_deadline.check()
            if not identity:
                return moves.NoAdmittedMemberMove.NONE
            try:
                row = staff.local_snapshot().by_current_session(identity)
            except (OSError, ValueError, staff.StaffRefused, RecursionError):
                row = None
            lease_seconds = account_config.number("move.admitted_claim_lease_seconds")
            claim = (moves.observe_member_move_claim(row.id, identity, lease_seconds)
                     if row is not None else moves.NoAdmittedMemberMove.NONE)
            if isinstance(claim, moves.NoAdmittedMemberMove):
                claim = moves.observe_native_group_claim(identity, lease_seconds)
            if isinstance(claim, moves.ObservedAdmittedMoveClaim) and reader.identity(pid) == leader:
                operation_deadline.check()
                return claim
    except (OSError, ValueError, staff.StaffRefused, HerdrFailure, subprocess.SubprocessError, RecursionError):
        pass
    return moves.NoAdmittedMemberMove.NONE


def _mac_codex_selection(reader: MacProcesses, account: AccountDirectory,
                         start_claim_check: Callable[[MacSignalTarget], None]) -> _MacSelection:
    """Select each process whose own Codex home and nearest Codex ancestor both use the account."""
    rows: dict[int, _MacCodexRow] = {}
    unverified: list[ProcessStopFailure] = []
    homes: dict[Path, AccountDirectory | ProcessNotEligible] = {}
    for pid in reader.pids():
        if pid <= 1 or pid == os.getpid():
            continue
        def read_row(target: MacSignalTarget) -> _MacCodexRow:
            executable = reader.executable(pid)
            arguments, directory = _mac_codex_environment(reader.arguments(pid))
            return _MacCodexRow(target, AccountProcess(target.lifetime, executable, arguments),
                                _mac_codex_home(directory, homes))

        try:
            row = _read_mac_process(reader, pid, read_row)
            if not isinstance(row, process_start.Gone):
                rows[pid] = row
                if row.home == account and row.process.runs_codex() and not row.process.runs_claude():
                    start_claim_check(row.target)
        except (OSError, ValueError) as error:
            unverified.append(ProcessStopFailure(pid, str(error)))
    checked: dict[AccountStopProcess, MacSignalTarget] = {}
    for pid, row in rows.items():
        if row.home != account or row.process.runs_claude():
            continue
        branch, visited = pid, {pid}
        while (current := rows.get(branch)) is not None:
            if current.process.runs_codex() and not current.process.runs_claude():
                if current.home == account:
                    checked[AccountStopProcess(row.process, current.target.lifetime)] = row.target
                break
            branch = current.target.parent
            if branch <= 1 or branch in visited:
                break
            visited.add(branch)

    def verify(_match: AccountStopProcess, _target: MacSignalTarget, payload: bytes) -> None:
        try:
            _, directory = _mac_codex_environment(payload)
        except ValueError as error:
            raise PermissionError("the macOS process arguments changed before the signal") from error
        if _mac_codex_home(directory, {}) != account:
            raise PermissionError("the macOS process no longer uses the Codex account home")

    return _MacSelection(checked, unverified, verify)


def _stop_mac(home: Path | ClaudeConfigHome, agent: AgentKind,
              move_guard: Callable[[AccountProcess], bool] | StopWithoutMoveGuard,
              before_signal: AccountCleanupStep | StopWithoutCleanup,
              after_signals: AccountSignalStep | StopWithoutCleanup,
              authorization: MacStopAuthorization | LocalStop) -> HardStopReport:
    account = _account_directory(home)
    shutdown = conf.read("shutdown")
    grace = shutdown.whole("kill_grace_seconds")
    reader = MacProcesses()
    claim_checks: dict[ProcessLifetime, moves.ObservedAdmittedMoveClaim] = {}

    def start_claim_check(leader: MacSignalTarget) -> None:
        def check() -> None:
            from scripts.accounts import moves

            claim = _observe_mac_codex_claim(reader, leader, account_config)
            if isinstance(claim, moves.ObservedAdmittedMoveClaim):
                claim_checks[leader.lifetime] = claim

        # Submit the check without waiting for the thread to start.
        try:
            _ = start_new_thread(check, ())
        except RuntimeError:
            return

    if agent == "claude":
        selection = _mac_claude_selection(reader, account, move_guard)
    elif isinstance(account, AccountDirectory):
        account_config = conf.read("accounts")
        selection = _mac_codex_selection(reader, account, start_claim_check)
    else:
        raise ValueError("a Codex stop needs a Codex home")
    checked = selection.checked
    with closing(reader.exit_queue()) as queue:
        for target in checked.values():
            reader.watch_exit(queue, target.lifetime.pid)
        if checked and _account_directory(home) != account:
            raise PermissionError("the account home changed during the process check")

        def signal_match(match: AccountStopProcess) -> None:
            """Account or move state can change between verification and the signal."""
            target = checked[match]
            if reader.identity(target.lifetime.pid) != target:
                raise ProcessLookupError("the macOS process identity changed before the signal")
            if reader.executable(target.lifetime.pid) != match.member.executable:
                raise PermissionError("the macOS executable changed before the signal")
            selection.verify(match, target, reader.arguments(target.lifetime.pid))
            if isinstance(authorization, MacStopAuthorization):
                authorization.verify_before_signal()
            claim = claim_checks.get(match.leader)
            if claim is not None and claim.still_held():
                raise PermissionError("an account move owns the session")
            reader.kill(target)

        report = _signal_matches(tuple(checked), signal_match, before_signal, after_signals)
        pending = set(report.killed)
        deadline = time.monotonic() + grace
        exit_failure = "exit not confirmed after SIGKILL"
        try:
            while pending:
                ready = reader.exits(queue, len(checked), max(0, deadline - time.monotonic()))
                pending.difference_update(ready)
                if not ready or time.monotonic() >= deadline:
                    break
        except OSError:
            exit_failure = "kqueue exit check failed"
    awaiting = tuple(match.member.lifetime for match in checked if match.member.lifetime.pid in pending)
    failures = tuple(ProcessStopFailure(process.pid, exit_failure) for process in awaiting)
    return HardStopReport(report.killed, (*report.failures, *failures), awaiting, tuple(selection.unverified))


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


@dataclass(frozen=True)
class MacClaudeStopRequest:
    home_name: str
    weekly_zero: WeeklyZero
    protection: ClaudeMoveProtection

    def encode(self) -> str:
        return json.dumps({
            "home": self.home_name,
            "weekly_zero": {"login": self.weekly_zero.login, "observed_at": self.weekly_zero.observed_at.isoformat()},
            "protected_sessions": sorted(self.protection.sessions),
            "staff_coverage_unverified": self.protection.staff_coverage_unverified,
        })

    @classmethod
    def decode(cls, text: str) -> MacClaudeStopRequest:
        fields = _mac_stop_object(cast(object, json.loads(text)))
        if "signal_before" in fields:
            raise ValueError("the Mac stop request uses a clock deadline")
        zero = _mac_stop_object(fields.get("weekly_zero"))
        home, login, observed = fields.get("home"), zero.get("login"), zero.get("observed_at")
        sessions, unknown = fields.get("protected_sessions"), fields.get("staff_coverage_unverified")
        if (not isinstance(home, str) or not re.fullmatch(r"\.claude[0-9]*", home)
                or not isinstance(login, str) or not login or not isinstance(observed, str) or not isinstance(unknown, bool)
                or not isinstance(sessions, list) or not all(isinstance(item, str) for item in cast(list[object], sessions))):
            raise ValueError("invalid Mac Claude stop request")
        return cls(home, WeeklyZero("Claude", login, _observation_time(observed)),
                   ClaudeMoveProtection(frozenset(cast(list[str], sessions)), unknown))


def _observation_time(text: str) -> datetime:
    observed_at = datetime.fromisoformat(text)
    if observed_at.tzinfo is None:
        raise ValueError("the weekly zero observation time needs an offset")
    return observed_at


@dataclass(frozen=True)
class MacCodexStopRequest:
    """Stop each Mac Codex home that holds the login natedev found at zero."""

    weekly_zero: WeeklyZero

    def encode(self) -> str:
        return json.dumps({"login": self.weekly_zero.login, "observed_at": self.weekly_zero.observed_at.isoformat()})

    @classmethod
    def decode(cls, text: str) -> MacCodexStopRequest:
        fields = _mac_stop_object(cast(object, json.loads(text)))
        login, observed = fields.get("login"), fields.get("observed_at")
        if set(fields) != {"login", "observed_at"} or not isinstance(login, str) or not login or not isinstance(observed, str):
            raise ValueError("invalid Mac Codex stop request")
        return cls(WeeklyZero("Codex", login, _observation_time(observed)))


def _mac_stop_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a Mac stop object")
    return cast(dict[str, object], value)


def _mac_request_channel(stdin: int) -> MacStopRequestChannel:
    if sys.platform != "darwin":
        raise OSError("the Mac stop command requires macOS")
    os.set_blocking(stdin, False)
    channel = MacStopRequestChannel(stdin)
    channel.verify_open()
    return channel


def run_mac_codex_stop(request: MacCodexStopRequest, stdin: int) -> HardStopReport:
    """Stop the Codex processes of each home that holds the login, as natedev authorized."""
    from scripts.whoami import agent_accounts

    channel = _mac_request_channel(stdin)
    login = request.weekly_zero.login.casefold()

    def holds_login(home: Path) -> bool:
        held = agent_accounts.codex_email_on_disk(home)
        return bool(held) and held.casefold() == login

    killed: list[int] = []
    failures: list[ProcessStopFailure] = []
    awaiting: list[ProcessLifetime] = []
    unverified: list[ProcessStopFailure] = []
    for home in agent_accounts.codex_homes(agent_accounts.observe_workers_home()):
        # A linked home shares its folder with the home it names.
        if home.is_symlink() or not holds_login(home):
            continue

        def verify_home_before_signal(_processes: tuple[AccountStopProcess, ...], home: Path = home) -> None:
            if not holds_login(home):
                raise PermissionError("the Mac Codex login changed before the stop")

        report = stop_live(home, before_signal=verify_home_before_signal,
                           mac_authorization=MacStopAuthorization(channel, request.weekly_zero))
        killed.extend(report.killed)
        failures.extend(report.failures)
        awaiting.extend(report.awaiting_exit)
        unverified.extend(report.unverified)
    return HardStopReport(tuple(killed), tuple(failures), tuple(awaiting), tuple(unverified))


def run_mac_claude_stop(request: MacClaudeStopRequest, stdin: int) -> HardStopReport:
    """Check one home and apply the stop authorized by natedev."""
    from scripts.whoami import agent_accounts

    channel = _mac_request_channel(stdin)
    home = Path.home() / request.home_name
    try:
        _ = home.stat()
    except FileNotFoundError:
        return HardStopReport((), ())

    def same_login() -> bool:
        account = agent_accounts.claude_on_disk(home)
        if account.email is None and account.problem != "Not logged in":
            raise OSError("the Mac Claude login could not be verified")
        return account.email is not None and account.email.casefold() == request.weekly_zero.login.casefold()

    def verify_home_before_signal(_processes: tuple[AccountStopProcess, ...]) -> None:
        if not same_login():
            raise PermissionError("the Mac Claude login changed before the stop")

    report = HardStopReport((), ())
    if same_login():
        report = stop_live(home, agent="claude", move_guard=request.protection.protects,
            before_signal=verify_home_before_signal, mac_authorization=MacStopAuthorization(channel, request.weekly_zero))
    return report


def decode_mac_stop_report(text: str) -> HardStopReport:
    fields = _mac_stop_object(cast(object, json.loads(text)))

    def entries(key: str) -> list[object]:
        values = fields.get(key)
        if not isinstance(values, list):
            raise ValueError("invalid Mac Claude stop report")
        return cast(list[object], values)

    def pid(value: object) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 1:
            raise ValueError("invalid PID in the Mac Claude stop report")
        return value

    def failures(key: str) -> tuple[ProcessStopFailure, ...]:
        result: list[ProcessStopFailure] = []
        for value in entries(key):
            row = _mac_stop_object(value)
            reason = row.get("reason")
            if not isinstance(reason, str):
                raise ValueError("invalid failure in the Mac Claude stop report")
            result.append(ProcessStopFailure(pid(row.get("pid")), reason))
        return tuple(result)

    pending: list[ProcessLifetime] = []
    for value in entries("awaiting_exit"):
        row = _mac_stop_object(value)
        start = row.get("start")
        if not isinstance(start, str) or not start:
            raise ValueError("invalid process lifetime in the Mac Claude stop report")
        pending.append(ProcessLifetime(pid(row.get("pid")), start))
    return HardStopReport(tuple(pid(value) for value in entries("killed")),
        failures("failures"), tuple(pending), failures("unverified"))
