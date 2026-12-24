#!/usr/bin/env python3
"""Keep one hold per staff member and decide when builds may resume."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import json
import os
import pwd
import re
import shlex
import subprocess
import sys
import time
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time as ClockTime, timedelta, timezone
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TextIO, TypedDict, cast, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scripts.agents import detached_run_record
from scripts.alerts import switch
from scripts.lib.process_failure import failure_detail
from scripts.lib.process_lineage import (
    ProcessIdentity as ProcessIdentity, caller_processes as caller_processes, process_start_time as process_start_time,
)
from scripts.lib.user_zone import user_zone
from scripts.build_hold import owning_session as session_owner
from scripts.build_hold import override_guard
from scripts.build_hold.override_guard import require_hold_write as require_hold_write
from scripts.build_hold.shared_state_defaults import (
    DEFAULT_HOLDER_DIRECTORY as DEFAULT_HOLDER_DIRECTORY,
    DEFAULT_RELEASE_DIRECTORY as DEFAULT_RELEASE_DIRECTORY,
    DEFAULT_PROC_ROOT,
    StopStatus as StopStatus,
    hold_target,
    holder_directory as holder_directory,
    ssh_hold_target,
    read_stop_confirmation,
    release_directory as release_directory,
    stop_confirmation_path as stop_confirmation_path,
    write_stop_confirmation,
)
from scripts.build_targets.target_config import ConfigError, SshTarget, configured_hold_target

from scripts.message import session_send
from scripts.message.send_result import SEND_ABSENT_EXIT, SEND_CLOSED_EXIT, ConfirmedSendOutcome, send_outcome
from scripts.production import hold_words

if TYPE_CHECKING:
    from scripts.build_queue import named_machines
    from scripts.mac_test.claim_state import HeldClaim
    from scripts.production import staff


BUILD_COMMANDS = frozenset({"cargo", "rustc", "cargo-nextest"})
PROC_ROOT = DEFAULT_PROC_ROOT
NO_HOLD_WORDS = hold_words.WordsNotRecorded()
INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})")
SAFE = re.compile(r"[^A-Za-z0-9._-]")
# Retry a failed session lookup before reporting an undelivered release notice.
LOOKUP_TRIES = 3
LOOKUP_RETRY_S = 1.0
# One notice names at most this many stopped runs. Linux limits one argv string to 128 KiB.
RELEASE_NOTICE_RUN_LIMIT = 500
RELEASE_NOTICE = ("/build:hold: the build hold has been released. Start your builds and BRP launches now; "
                  "their memory gate orders them. No answer is needed.")

DeliveryOutcome = Literal[
    "NotAttempted", "Delivered", "QueuedUnconfirmed", "RecipientGone", "WorkerClosed", "DeliveryFailed",
]
DELIVERY_OUTCOMES = frozenset(cast(tuple[object, ...], get_args(DeliveryOutcome)))


class StoppedRun(TypedDict):
    id: str
    label: str
    staff_id: str
    director_dir: str


class ReleaseEntry(TypedDict):
    session_id: str
    name: str
    delivery: DeliveryOutcome
    run: NotRequired[StoppedRun]




class StopRequest(TypedDict):
    id: str
    entry: ReleaseEntry
    runner_record: NotRequired[str]


class HoldCycle(TypedDict):
    id: str
    opened_at: str
    holders: dict[str, dict[str, str]]
    recipients: dict[str, str]
    entries: list[ReleaseEntry]
    release_started_at: str
    stop_logs: NotRequired[list[str]]


class ReleaseRecordReadError(ValueError):
    """The stored hold cycle cannot be read safely."""


@dataclass(frozen=True)
class NoCycle:
    pass


@dataclass(frozen=True)
class NoStaffRead:
    """Status has not read the staff snapshot yet."""


class CycleReleaseNotices(TypedDict):
    kind: Literal["cycle"]
    cycle_id: str
    recipients: dict[str, str]
    runs: NotRequired[list[ReleaseEntry]]
    stop_requests: NotRequired[list[StopRequest]]


class BroadcastReleaseNotice(TypedDict):
    kind: Literal["broadcast"]


class ReleaseIntent(TypedDict):
    holder_key: str
    holder_name: str
    holder_purpose: NotRequired[str]
    cycle_holders: NotRequired[dict[str, dict[str, str]]]
    holder_since: str
    holder_directory: str
    released_at: str
    notices: CycleReleaseNotices | BroadcastReleaseNotice


@dataclass(frozen=True)
class NoReleaseIntent:
    pass


@dataclass(frozen=True)
class RecordedRelease:
    path: Path
    intent: ReleaseIntent
    state: Literal["pending", "completed"]


@dataclass(frozen=True)
class DamagedRecordSetAside:
    path: Path


@dataclass(frozen=True)
class ReleaseRecordsForChange:
    records: list[RecordedRelease]
    set_aside: list[DamagedRecordSetAside]


@dataclass(frozen=True)
class CycleNoticesToSend:
    cycle: HoldCycle
    entries: list[ReleaseEntry]
    unresolved_stops: int
    # Queued notices arrive when their session returns. A release does not send them again.
    queued: list[ReleaseEntry]


class ReleaseNoticeReadError(ReleaseRecordReadError):
    path: Path

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(reason)
        self.path = path


def release_record_error_line(error: ReleaseRecordReadError) -> str:
    return f"release record could not be read: {error}; /build:hold release sets it aside and ends the hold"


@dataclass(frozen=True)
class RecipientGone:
    pass


@dataclass(frozen=True)
class RecipientLive:
    socket: str


@dataclass(frozen=True)
class RecipientLookupFailed:
    reason: str


@dataclass(frozen=True)
class ReleaseDelivered:
    pass


@dataclass(frozen=True)
class ReleaseQueued:
    pass


@dataclass(frozen=True)
class ReleaseWorkerClosed:
    """The sender found a closed or stopped worker with no route."""


@dataclass(frozen=True)
class ReleaseSendFailed:
    reason: str


@dataclass(frozen=True)
class HolderMessageSent:
    """The sender delivered or queued the holder's message."""


@dataclass(frozen=True)
class HolderMessageFailed:
    """The sender could not deliver or queue the holder's message."""
    reason: str


@dataclass(frozen=True)
class KnownReleaseEta:
    at: datetime


@dataclass(frozen=True)
class UnknownReleaseEta:
    pass


ReleaseEta = KnownReleaseEta | UnknownReleaseEta


@dataclass(frozen=True)
class CurrentTime:
    """Read the current time at the rendering entry point."""


CURRENT_TIME = CurrentTime()


@dataclass(frozen=True)
class NoReleaseEta:
    pass


@dataclass(frozen=True)
class ClockReleaseEta:
    clock: ClockTime
    zone: ZoneInfo


@dataclass(frozen=True)
class DatedReleaseEta:
    """The request names a release date and time in its zone."""
    when: datetime


ReleaseRequest = NoReleaseEta | ClockReleaseEta | DatedReleaseEta


@dataclass(frozen=True)
class HolderIdentity:
    key: str
    name: str


@dataclass(frozen=True)
class Holder:
    # The current staff name, or the text given for a holder outside staff.
    name: str
    since: datetime
    purpose: str
    release: ReleaseEta
    # The fixed staff ID, or the text given for a holder outside staff.
    key: str
    keep: tuple[ProcessIdentity, ...] = ()
    start_recorded: bool = True
    words: hold_words.HoldWords | hold_words.WordsNotRecorded = NO_HOLD_WORDS


@dataclass(frozen=True)
class HomeHolds:
    in_force: tuple[Holder, ...]


@dataclass(frozen=True)
class NoHolders:
    pass


@dataclass(frozen=True)
class ActiveHolders:
    holders: tuple[Holder, ...]

    def __post_init__(self) -> None:
        if not self.holders:
            raise ValueError("active holders cannot be empty")
        if tuple(sorted(self.holders, key=lambda holder: holder.since)) != self.holders:
            raise ValueError("active holders must be ordered by since")


HoldState = NoHolders | ActiveHolders


@dataclass(frozen=True)
class Process:
    pid: int
    user: str
    command: str


@dataclass(frozen=True)
class ProcessCpuTime:
    ticks: int
    started_at_ticks: int


@dataclass(frozen=True)
class CurrentProcessCpu:
    process: Process
    cpu_percent: float


@dataclass(frozen=True)
class Quiet:
    processes: tuple[Process, ...]


@dataclass(frozen=True)
class Busy:
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class LiveClaims:
    """Name the processes that a hold must not stop.

    `routed` names the identities that only a step record routed off natedev claims. A drain does not keep them:
    a later natedev step of that call waits for the release.
    """
    identities: frozenset[ProcessIdentity]
    routed: frozenset[ProcessIdentity] = frozenset()


@dataclass(frozen=True)
class ClaimsUnreadable:
    reason: str


class PidNamespaceRelation(Enum):
    """Describe the process PID namespace relative to the auditor."""

    SAME = auto()
    DIFFERENT = auto()
    UNREADABLE = auto()


@dataclass(frozen=True)
class AuditProcess:
    identity: ProcessIdentity
    parent_pid: int
    command: str
    argv: tuple[str, ...]
    cwd: str
    environment: Mapping[str, str]
    in_build_scope: bool
    uid: int = -1
    tty_nr: int = 0
    executable: str = ""
    desktop_app: bool = False
    pid_namespace: PidNamespaceRelation = PidNamespaceRelation.UNREADABLE


@dataclass(frozen=True)
class FullBuildAudit:
    pass


@dataclass(frozen=True)
class DrainBuildAudit:
    pass


@dataclass(frozen=True)
class HoldBuildCandidates:
    uid: int


FULL_BUILD_AUDIT = FullBuildAudit()
DRAIN_BUILD_AUDIT = DrainBuildAudit()
SYSTEM_CGROUP_ROOT = Path("/sys/fs/cgroup")


BuildClass = Literal["holder", "admitted", "claimed", "other_session", "no_session"]
AUDIT_COMMANDS = frozenset({"cargo-tile-real", "cargo", "cargo-nextest", "rustc", "rustdoc"})
CARGO_COMMANDS = AUDIT_COMMANDS - {"rustc", "rustdoc"}


@dataclass(frozen=True)
class AuditedBuild:
    process: AuditProcess
    owner: session_owner.OwningSession | session_owner.NoOwningSession
    classification: BuildClass
    children: tuple[ProcessIdentity, ...]


def read_audit_processes(
    proc_root: Path, selection: FullBuildAudit | DrainBuildAudit | HoldBuildCandidates = FULL_BUILD_AUDIT,
    cgroup_root: Path = SYSTEM_CGROUP_ROOT,
) -> dict[int, AuditProcess]:
    """Read process details for the selected audit. Only the drain reads PID namespaces."""
    processes: dict[int, AuditProcess] = {}
    desktop_pids: set[int] = set()
    if isinstance(selection, HoldBuildCandidates):
        cgroup_root = Path(os.environ.get("BUILD_HOLD_CGROUP_ROOT", str(cgroup_root)))
        apps = cgroup_root / f"user.slice/user-{selection.uid}.slice/user@{selection.uid}.service/app.slice"
        for unit in apps.glob("app-*"):
            if not (unit.name.endswith(".scope") or "@" in unit.name and unit.name.endswith(".service")):
                continue
            for file in unit.rglob("cgroup.procs"):
                try:
                    desktop_pids.update(int(pid) for pid in file.read_text().split() if pid.isdecimal())
                except OSError:
                    continue
    for directory in proc_root.iterdir():
        if not directory.name.isdecimal():
            continue
        pid = int(directory.name)
        try:
            stat = (directory / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
            start = stat[19]
            if stat[0] == "Z" or not start.isdecimal():
                continue
            parent_pid = int(stat[1])
            command = (directory / "comm").read_text(errors="replace").strip()
            uid, tty_nr = directory.stat().st_uid, int(stat[4])
        except (OSError, ValueError, IndexError):
            continue
        try:
            executable = (directory / "exe").readlink().name.removesuffix(" (deleted)")
        except OSError:
            executable = command
        processes[pid] = AuditProcess(ProcessIdentity(pid, start), parent_pid, command, (), "", {}, False,
                                      uid, tty_nr, executable, pid in desktop_pids)
    details: set[int] = set()
    for pid, process in processes.items():
        if (not isinstance(selection, HoldBuildCandidates) or process.uid == selection.uid and
                any(name in AUDIT_COMMANDS | {"pytest", "py.test", "sccache", "bash", "sh", "dash", "zsh",
                                             "verify.sh", "gate.py", "clippy-driver", "rust-analyzer",
                                             "basedpyright", "node", "nodejs"}
                    or name.startswith("python") for name in (process.command, process.executable))):
            details.add(pid)
            details.update(parent.identity.pid for parent in audit_ancestors(process, processes))
    auditor_namespace = None
    if isinstance(selection, DrainBuildAudit):
        try:
            auditor_namespace = (proc_root / "self/ns/pid").readlink()
        except OSError:
            pass
    for pid in details:
        process = processes[pid]
        directory = proc_root / str(pid)
        try:
            argv = tuple(part.decode("utf-8", "replace") for part in
                         (directory / "cmdline").read_bytes().split(b"\0") if part)
        except OSError:
            argv = ()
        try:
            environment = dict(part.decode("utf-8", "replace").split("=", 1) for part in
                               (directory / "environ").read_bytes().split(b"\0") if b"=" in part)
        except OSError:
            environment = {}
        try:
            cwd = str((directory / "cwd").readlink())
        except OSError:
            cwd = ""
        pid_namespace = PidNamespaceRelation.UNREADABLE
        if auditor_namespace is not None:
            try:
                namespace = (directory / "ns/pid").readlink()
                pid_namespace = (PidNamespaceRelation.SAME if namespace == auditor_namespace
                                 else PidNamespaceRelation.DIFFERENT)
            except OSError:
                pass
        in_build_scope = False
        if not isinstance(selection, HoldBuildCandidates):
            try:
                in_build_scope = any("/builds.slice/" in line
                                     and "/builds.slice/builds-detached.slice/" not in line
                                     for line in (directory / "cgroup").read_text(errors="replace").splitlines())
            except OSError:
                pass
        if process_start_time(pid, proc_root) != process.identity.start_time:
            del processes[pid]
            continue
        processes[pid] = AuditProcess(process.identity, process.parent_pid, process.command, argv, cwd,
                                      environment, in_build_scope, process.uid, process.tty_nr,
                                      process.executable, process.desktop_app, pid_namespace=pid_namespace)
    return processes


def audit_ancestors(process: AuditProcess, processes: Mapping[int, AuditProcess]) -> tuple[AuditProcess, ...]:
    ancestors: list[AuditProcess] = []
    seen = {process.identity.pid}
    while process.parent_pid in processes and process.parent_pid not in seen:
        parent = processes[process.parent_pid]
        # A new process at an old parent PID cannot own the child.
        if int(parent.identity.start_time) > int(process.identity.start_time):
            break
        ancestors.append(parent)
        seen.add(parent.identity.pid)
        process = parent
    return tuple(ancestors)


def audit_command(process: AuditProcess) -> str:
    executable = Path(process.argv[0]).name if process.argv else process.command
    return executable if executable in AUDIT_COMMANDS | {"claude", "codex"} else process.command


@dataclass(frozen=True)
class RunAgent:
    """The agent that runs this command receives its release notice."""
    session_id: str


@dataclass(frozen=True)
class NoRunAgent:
    """The command and its ancestors identify no agent."""


def run_agent(process: AuditProcess, ancestors: Sequence[AuditProcess]) -> RunAgent | NoRunAgent:
    """Find the nearest agent independently of the unit director that owns the run."""
    for item in (process, *ancestors):
        thread_id = item.environment.get("CODEX_THREAD_ID", "")
        if thread_id:
            return RunAgent(f"codex:{thread_id}")
        session_id = item.environment.get("CLAUDE_CODE_SESSION_ID", "")
        if session_id:
            return RunAgent(session_id)
    return NoRunAgent()


def audit_owner(process: AuditProcess, ancestors: Sequence[AuditProcess]) -> session_owner.OwningSession | session_owner.NoOwningSession:
    for item in (process, *ancestors):
        session_id = item.environment.get("CLAUDE_CODE_SESSION_ID", "")
        if session_id:
            return session_owner.OwningSession(session_id)
        owner = session_owner.owning_session(item.environment)
        if isinstance(owner, session_owner.OwningSession):
            return owner
        if item.environment.get("CODEX_THREAD_ID"):
            return session_owner.OwningSession(item.environment["CODEX_THREAD_ID"])
    for parent in ancestors:
        if audit_command(parent) in {"claude", "codex"}:
            owner = session_owner.owning_session(parent.environment)
            if isinstance(owner, session_owner.OwningSession):
                return owner
            return session_owner.OwningSession(parent.environment.get("CODEX_THREAD_ID")
                                 or f"{audit_command(parent)}:{parent.identity.pid}:{parent.identity.start_time}")
    return session_owner.NoOwningSession()


def owner_is_sole_holder(owner: session_owner.OwningSession | session_owner.NoOwningSession, holders: Sequence[Holder]) -> bool:
    return (isinstance(owner, session_owner.OwningSession) and bool(holders)
            and all(holder.key == holder_path(Path(), holder_of(owner.session_id).key).name for holder in holders))


class HoldEnforcer(Protocol):
    def admitted_processes(self) -> frozenset[ProcessIdentity]: ...
    def claimed_processes(self, proc_root: Path = PROC_ROOT) -> LiveClaims | ClaimsUnreadable: ...
    def holds_claim(self, process: AuditProcess, processes: Mapping[int, AuditProcess],
                    claimed: frozenset[ProcessIdentity]) -> bool: ...
    def start(self) -> None: ...
    def clear_queued_runs(self, proc_root: Path) -> None: ...
    def record_clear_cutoff(self, identity: HolderIdentity, since: datetime) -> None: ...
    def drain_identities(self, proc_root: Path, identity: HolderIdentity) -> tuple[ProcessIdentity, ...]: ...
    def kept_remote_runs(self, target: str, processes: Mapping[int, AuditProcess], *,
                         claims: Sequence[HeldClaim], include_guest: bool, exempt_session: str,
                         before: float) -> tuple[ProcessIdentity, ...]: ...
    def wait_for_kept_runs(self, holder: Holder, proc_root: Path) -> int: ...
    def ci_placement_lines(self, proc_root: Path) -> list[str]: ...
    def record_build(self, build: AuditedBuild, holder: Holder, proc_root: Path,
                     action: Literal["audit", "stopped"]) -> None: ...
    def report(self, proc_root: Path, directory: Path, *, drain: bool = False) -> list[str]: ...


def hold_enforcer() -> HoldEnforcer:
    # The enforcer uses these audit types; load it after this module is ready.
    import importlib
    return cast(HoldEnforcer, cast(object, importlib.import_module('scripts.build_hold.hold_enforcer')))


def audit_builds(proc_root: Path, holders: Sequence[Holder]) -> tuple[AuditedBuild, ...]:
    processes = read_audit_processes(proc_root)
    admitted = hold_enforcer().admitted_processes()
    claims = hold_enforcer().claimed_processes(proc_root) if holders else LiveClaims(frozenset())
    if isinstance(claims, ClaimsUnreadable):
        print(f"claims unreadable: {claims.reason}", file=sys.stderr)
    claimed: frozenset[ProcessIdentity] = claims.identities if isinstance(claims, LiveClaims) else frozenset()
    builds: list[AuditedBuild] = []
    children: dict[int, list[ProcessIdentity]] = {}
    roots: list[AuditProcess] = []
    for process in processes.values():
        if audit_command(process) not in AUDIT_COMMANDS:
            continue
        ancestors = audit_ancestors(process, processes)
        cargo_parents = [parent for parent in ancestors if audit_command(parent) in CARGO_COMMANDS]
        if cargo_parents:
            children.setdefault(cargo_parents[-1].identity.pid, []).append(process.identity)
        else:
            roots.append(process)
    for process in sorted(roots, key=lambda item: item.identity.pid):
        ancestors = audit_ancestors(process, processes)
        if any(process_start_time(item.identity.pid, proc_root) != item.identity.start_time
               for item in (process, *ancestors)):
            continue
        owner = audit_owner(process, ancestors)
        classification: BuildClass
        if hold_enforcer().holds_claim(process, processes, claimed):
            classification = "claimed"
        elif owner_is_sole_holder(owner, holders):
            classification = "holder"
        elif process.in_build_scope or any(item.identity in admitted for item in (process, *ancestors)):
            classification = "admitted"
        elif isinstance(owner, session_owner.OwningSession):
            classification = "other_session"
        else:
            classification = "no_session"
        live_children = tuple(sorted((child for child in children.get(process.identity.pid, [])
                                      if process_start_time(child.pid, proc_root) == child.start_time),
                                     key=lambda item: item.pid))
        builds.append(AuditedBuild(process, owner, classification, live_children))
    return tuple(builds)


def audit_lines(builds: Sequence[AuditedBuild], *, beginning: bool = False) -> list[str]:
    lines = ["Build audit: tests and builds outside the hold are stopped; use --keep <pid> to keep a run."
             if beginning else "Build audit:"]
    for build in builds:
        if build.classification == "no_session":
            continue
        owner = build.owner.session_id if isinstance(build.owner, session_owner.OwningSession) else ""
        command = shlex.join(build.process.argv) or build.process.command
        reason = "holds a live Mac or AWS claim" if build.classification == "claimed" else build.classification
        lines.append(f"  {reason}: {owner}, pid {build.process.identity.pid}: {command}"
                     + (f" ({len(build.children)} build children)" if build.children else ""))
    if len(lines) == 1:
        lines.append("  No session-owned builds are running.")
    return lines


def audit_hold(directory: Path, proc_root: Path) -> tuple[AuditedBuild, ...]:
    try:
        holders = home_holds(directory).in_force
    except ReleaseRecordReadError:
        state = read_holders(directory)
        holders = state.holders if isinstance(state, ActiveHolders) else ()
    builds = audit_builds(proc_root, holders)
    for build in builds:
        if build.classification in {"holder", "admitted", "claimed"}:
            continue
        for holder in holders:
            hold_enforcer().record_build(build, holder, proc_root, "audit")
    return builds


def print_hold_audit(directory: Path, proc_root: Path, *, beginning: bool = False, drain: bool = False) -> None:
    if not hold_target():
        try:
            builds = audit_hold(directory, proc_root)
        except (OSError, ValueError) as error:
            print(f"Build audit unavailable: {error}")
            return
        print("\n".join(audit_lines(builds, beginning=beginning)))
    try:
        for line in hold_enforcer().report(proc_root, directory, drain=drain):
            print(line)
    except (OSError, ValueError) as error:
        print(f"Hold enforcer report unavailable: {error}")


def holder_path(directory: Path, name: str) -> Path:
    safe = SAFE.sub("-", name)
    if not safe or safe in {".", ".."}:
        raise ValueError("holder name must contain a file-name character")
    return directory / safe


def holder_of(given: str | None) -> HolderIdentity:
    """Resolve a fixed staff key and its current display name."""
    from scripts.production import staff

    try:
        membership = staff.snapshot()
    except staff.StaffAbsent:
        membership = staff.StaffSnapshot(())
    if given is None:
        own = staff.lead_identity(record=membership)
        member = membership.by_current_session(own) if own else None
        if member is None:
            raise ValueError("give --holder: this caller has no staff row")
        return HolderIdentity(member.id, member.name)
    from scripts.message.sessions import staff_recipient

    member = membership.by_member_reference(given)
    resolved = member if member is not None else staff_recipient(given, membership)
    return HolderIdentity(resolved.id, resolved.name) if isinstance(resolved, staff.StaffRow) else HolderIdentity(given, given)


def holder_address(key: str) -> str:
    """Use a staff ID directly; preserve native session addresses for other keys."""
    from scripts.production import staff

    member = staff.initial_snapshot().by_id(staff.StaffId(key))
    return key if member is not None else f"session:{key}"


# The Build hold notices row on the Alerts page (scripts/alerts/registry.py).
NOTICES_ALERT = 65


def send_holder_message(key: str, text: str, *, once: str = "") -> HolderMessageSent | HolderMessageFailed:
    """Send one holder message within the configured timeout. A switched-off alert counts as sent."""
    from scripts.lib import conf

    if not switch.allowed(NOTICES_ALERT):
        return HolderMessageSent()
    try:
        with conf.diagnostics(report=False):
            timeout = conf.read("build_targets").number("hold_sender_timeout_seconds")
        flags = ("--key", once, "--once-per-key", "--from", "build-hold") if once else ()
        result = subprocess.run(session_send.send_argv("--to", holder_address(key), "--text", text, *flags, urgent=False),
                                capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        return HolderMessageFailed(f"send timed out after {error.timeout:g} seconds")
    except (OSError, conf.Unusable) as error:
        return HolderMessageFailed(str(error))
    if result.returncode in (0, 1):
        return HolderMessageSent()
    return HolderMessageFailed(failure_detail(result))


def holder_session(key: str) -> str:
    """Use a staff holder's current session; keep a native session key as it is."""
    from scripts.production import staff

    member = staff.initial_snapshot().by_id(staff.StaffId(key))
    return member.current_session if member is not None else key


def held_key(directory: Path, given: str | None) -> str:
    """Find only the resolved holder's fixed key."""
    identity = holder_of(given)
    if not holder_path(directory, identity.key).is_file():
        raise ValueError(f"{given or identity.name} held nothing")
    return identity.key


def aware_instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.utcoffset() is None:
        raise ValueError("instant needs an offset")
    return instant


def read_holder(path: Path) -> Holder:
    """Even an unreadable or malformed regular file remains an active hold."""
    from scripts.production import staff

    fallback = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    try:
        content = path.read_text().strip()
    except FileNotFoundError:
        raise
    except (OSError, UnicodeError):
        return Holder(path.name, fallback, "unreadable holder file", UnknownReleaseEta(), path.name, start_recorded=False)
    try:
        raw = cast(object, json.loads(content))
        if isinstance(raw, dict):
            fields = cast(dict[str, object], raw)
            name = fields.get("holder")
            since = fields.get("since")
            purpose = fields.get("for")
            release = fields.get("release_eta")
            if isinstance(name, str) and isinstance(since, str) and isinstance(purpose, str) and isinstance(release, str):
                eta: ReleaseEta = UnknownReleaseEta() if release == "unknown" else KnownReleaseEta(aware_instant(release))
                member = staff.initial_snapshot().by_id(staff.StaffId(path.name))
                now = member.name if member is not None else name
                keep: list[ProcessIdentity] = []
                values = fields.get("keep", [])
                if isinstance(values, list):
                    for value in cast(list[object], values):
                        if isinstance(value, dict):
                            entry = cast(dict[str, object], value)
                            pid, start = entry.get("pid"), entry.get("start_time")
                            if isinstance(pid, int) and pid > 0 and isinstance(start, str) and start.isdecimal():
                                keep.append(ProcessIdentity(pid, start))
                return Holder(now, aware_instant(since), purpose, eta, path.name, tuple(keep),
                              words=hold_words.read_words(fields))
    except (ValueError, TypeError):
        pass
    match = INSTANT.search(content)
    if match is None:
        return Holder(path.name, fallback, content, UnknownReleaseEta(), path.name, start_recorded=False)
    try:
        since = aware_instant(match.group())
    except ValueError:
        return Holder(path.name, fallback, content[match.end():].lstrip(" ,;:-").strip(), UnknownReleaseEta(), path.name,
                      start_recorded=False)
    return Holder(path.name, since, content[match.end():].lstrip(" ,;:-").strip(), UnknownReleaseEta(), path.name)


def read_holders(directory: Path) -> HoldState:
    try:
        paths = [path for path in directory.iterdir() if path.is_file()]
    except FileNotFoundError:
        return NoHolders()
    found: list[Holder] = []
    for path in paths:
        try:
            found.append(read_holder(path))
        except FileNotFoundError:
            continue
    holders = tuple(sorted(found, key=lambda holder: (holder.since, holder.name)))
    return ActiveHolders(holders) if holders else NoHolders()


def has_holder_file(directory: Path) -> bool:
    try:
        return any(path.is_file() for path in directory.iterdir())
    except FileNotFoundError:
        return False


def live_holds(cycle: HoldCycle, directory: Path) -> tuple[Holder, ...]:
    holders = read_holders(directory)
    if isinstance(holders, NoHolders):
        return ()
    return holders_in_force(cycle, directory, holders.holders)


def holders_in_force(cycle: HoldCycle, directory: Path, holders: tuple[Holder, ...]) -> tuple[Holder, ...]:
    # Cycle fields record history. Only removal of a holder file ends a hold.
    _ = cycle
    return tuple(holder for holder in holders if holder_path(directory, holder.key).is_file())


def home_holds(directory: Path) -> HomeHolds:
    holders = read_holders(directory)
    if isinstance(holders, NoHolders):
        return HomeHolds(())
    return HomeHolds(holders.holders)


def release_eta_text(release: ReleaseEta) -> str:
    if isinstance(release, UnknownReleaseEta):
        return "unknown"
    return release.at.astimezone(user_zone()).strftime("%H:%M %Z")


def release_overdue(release: ReleaseEta, now: datetime) -> bool:
    """A known release is overdue at or after its instant."""
    return (isinstance(release, KnownReleaseEta)
            and release.at.astimezone(timezone.utc) <= now.astimezone(timezone.utc))


def holder_text(holder: Holder, now: datetime | CurrentTime = CURRENT_TIME) -> str:
    instant = datetime.now(timezone.utc) if isinstance(now, CurrentTime) else now
    overdue = ", overdue" if release_overdue(holder.release, instant) else ""
    return (f"{holder.name} (for {holder.purpose}, release eta {release_eta_text(holder.release)}{overdue})"
            + hold_words.saved_words(holder.words, prefix=" | "))


def live_kept_runs(holder: Holder, proc_root: Path = PROC_ROOT) -> tuple[ProcessIdentity, ...]:
    """Count only kept identities whose process start times still match."""
    return tuple(item for item in dict.fromkeys(holder.keep)
                 if process_start_time(item.pid, proc_root) == item.start_time)


def holder_state(holder: Holder, proc_root: Path = PROC_ROOT) -> str:
    remaining = len(live_kept_runs(holder, proc_root))
    return f"draining ({remaining} runs left)" if remaining else "held"


def ci_process(pid: int, start_time: str, proc_root: Path) -> bool:
    """Recognize a CI worker lineage without reading private process details."""
    lineage = caller_processes(proc_root, pid)
    if ProcessIdentity(pid, start_time) not in lineage:
        return False
    for identity in lineage:
        directory = proc_root / str(identity.pid)
        try:
            if (directory / "comm").read_text().strip() == "Runner.Worker":
                return True
        except OSError:
            pass
        try:
            if pwd.getpwuid(directory.stat().st_uid).pw_name == "hana-linux":
                return True
        except (OSError, KeyError):
            pass
    return False


def ci_placement_lines(proc_root: Path) -> list[str]:
    return hold_enforcer().ci_placement_lines(proc_root)


def resume_refusal(holders: tuple[Holder, ...]) -> str:
    now = datetime.now(timezone.utc)
    return ("a hold is in force (" + "; ".join(holder_text(holder, now) for holder in holders)
            + "); --resume only continues a release already begun. Release that hold without --resume.")


def release_request(release_time: str | None, zone_name: str | None) -> ReleaseRequest:
    if release_time is None:
        if zone_name is not None:
            raise ValueError("--zone goes with --release-eta")
        return NoReleaseEta()
    if zone_name is None:
        raise ValueError("--zone goes with --release-eta")
    dated = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d", release_time))
    if not dated and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", release_time):
        raise ValueError("release ETA must be HH:MM or YYYY-MM-DDTHH:MM")
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError:
        raise ValueError(f"unknown IANA zone: {zone_name}") from None
    if dated:
        return DatedReleaseEta(datetime.fromisoformat(release_time).replace(tzinfo=zone))
    hour, minute = map(int, release_time.split(":"))
    return ClockReleaseEta(ClockTime(hour, minute), zone)


def release_instant(request: ClockReleaseEta | DatedReleaseEta, now: datetime) -> datetime:
    release = (request.when if isinstance(request, DatedReleaseEta)
               else datetime.combine(now.astimezone(request.zone).date(), request.clock, request.zone))
    if release.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
        raise ValueError("release ETA has already passed")
    return release


class KeptRunRecord(TypedDict):
    pid: int
    start_time: str


HoldFileRecord = TypedDict("HoldFileRecord", {
    "holder": str, "since": str, "for": str, "release_eta": str, "keep": list[KeptRunRecord],
    "words": NotRequired[hold_words.HoldWordsRecord],
})


def write_hold(directory: Path, identity: HolderIdentity, purpose: str, request: ReleaseRequest | ReleaseEta, now: datetime,
               keep: Sequence[ProcessIdentity] = (), *,
               words: hold_words.HoldWords | hold_words.WordsNotRecorded = NO_HOLD_WORDS,
               before_publish: Callable[[], None] | None = None) -> str:
    """Keep a hold under its resolved key and display name."""
    path = holder_path(directory, identity.key)
    temporary = directory.parent / f"{directory.name}.{path.name}.tmp"
    require_hold_write(directory, temporary)
    if not purpose.strip() or "\n" in purpose:
        raise ValueError("hold purpose must be one line of text")
    if isinstance(request, (NoReleaseEta, UnknownReleaseEta)):
        release_eta = "unknown"
    elif isinstance(request, KnownReleaseEta):
        release_eta = request.at.isoformat()
    else:
        release_eta = release_instant(request, now).isoformat()
    directory.mkdir(parents=True, exist_ok=True)
    previous = read_holder(path).keep if path.is_file() else ()
    record: HoldFileRecord = {
        "holder": identity.name, "since": now.isoformat(), "for": purpose.strip(), "release_eta": release_eta,
        "keep": [{"pid": item.pid, "start_time": item.start_time} for item in dict.fromkeys((*previous, *keep))],
    }
    if isinstance(words, hold_words.HoldWords):
        record["words"] = hold_words.words_record(words)
    _ = temporary.write_text(json.dumps(record, ensure_ascii=False) + "\n")
    if before_publish is not None:
        before_publish()
    os.replace(temporary, path)
    if target := hold_target():
        return (f"{target} is held for {purpose.strip()}. "
                "Existing work outside the allow rules stops. "
                f"New {target} work waits until release. Kept runs continue.")
    return (f"natedev is held for {purpose.strip()}. "
            "Existing queued runs and running work outside the allow rules stop. "
            "New natedev work waits until release. "
            "Kept runs and their children continue. Eligible tests can use the Mac. "
            "Stopped sessions get a release notice. Repeat stopped work after release. "
            "No release after 2 h: ask me.")


@dataclass(frozen=True)
class HoldEvent:
    target: str
    kind: Literal["began", "ended"]
    holder: Holder
    at: datetime


pending_hold_events: ContextVar[tuple[HoldEvent, ...]] = ContextVar("pending_hold_events", default=())
coordination_depth: ContextVar[int] = ContextVar("coordination_depth", default=0)


@contextmanager
def record_after_unlock() -> Generator[None, None, None]:
    depth = coordination_depth.get()
    token = coordination_depth.set(depth + 1)
    try:
        yield
    finally:
        coordination_depth.reset(token)
        if depth == 0:
            events = pending_hold_events.get()
            _ = pending_hold_events.set(())
            for event in events:
                start_hold_recorder(event)


def start_hold_recorder(event: HoldEvent) -> None:
    until = event.holder.release.at.isoformat() if isinstance(event.holder.release, KnownReleaseEta) else ""
    command = [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).resolve().parent.parent / "buildlog" / "record.py"),
               "hold-event", event.kind, event.target, event.holder.key, event.holder.name, event.holder.purpose,
               event.at.astimezone(timezone.utc).isoformat(), until]
    start_recorder(command)


def start_recorder(command: list[str]) -> None:
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except OSError:
        return
    threading.Thread(target=process.wait, name="hold-event-recorder", daemon=True).start()


def record_hold_event(event: Literal["began", "ended"], holder: Holder, at: datetime) -> None:
    record = HoldEvent(hold_target() or "natedev", event, holder, at)
    if coordination_depth.get():
        _ = pending_hold_events.set((*pending_hold_events.get(), record))
    else:
        start_hold_recorder(record)


def release_hold(directory: Path, holder: Holder) -> str:
    require_hold_write(directory)
    path = directory / holder.key
    now = datetime.now(timezone.utc)
    try:
        path.unlink()
    except FileNotFoundError:
        raise ValueError(f"{holder.name} held nothing") from None
    record_hold_event("ended", holder, now)
    state = read_holders(directory)
    if isinstance(state, NoHolders):
        return "released, builds may resume."
    return "released; still held by " + "; ".join(holder_text(holder, now) for holder in state.holders)


@dataclass(frozen=True)
class ReleaseLockHeld:
    """The release lock covers these validated holder and release directories."""
    holders: Path
    releases: Path
    lock: TextIO

    def require(self, *paths: Path) -> None:
        if self.lock.closed:
            raise ValueError("the release lock is no longer held")
        require_hold_write(*paths)
        if holder_directory().resolve() != self.holders or release_directory().resolve() != self.releases:
            raise ValueError("the release lock directories changed")
        if any(not path.resolve().is_relative_to(self.releases) for path in paths):
            raise ValueError("the release record is outside the locked release directory")


class HoldStateChanging(Exception):
    """Another process holds the release lock, so the hold state is changing."""


@contextmanager
def release_lock(*directories: Path, wait: bool = True) -> Generator[ReleaseLockHeld]:
    """Lock the hold records. With wait=False, raise HoldStateChanging instead of waiting for the lock."""
    require_hold_write(*directories)
    directory = release_directory()
    require_hold_write(directory / "release.lock")
    directory.mkdir(parents=True, exist_ok=True)
    with record_after_unlock(), (directory / "release.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise HoldStateChanging(str(error)) from error
        try:
            yield ReleaseLockHeld(holder_directory().resolve(), directory.resolve(), lock)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def cycle_path() -> Path | NoCycle:
    current = release_directory() / "current"
    try:
        cycle_id = current.read_text().strip()
    except FileNotFoundError:
        return NoCycle()
    if not re.fullmatch(r"[0-9a-f]{32}", cycle_id):
        raise ValueError("invalid current hold cycle")
    return release_directory() / cycle_id / "cycle.json"


def read_cycle() -> HoldCycle | NoCycle:
    try:
        path = cycle_path()
    except (OSError, ValueError) as error:
        raise ReleaseRecordReadError(str(error)) from error
    return path if isinstance(path, NoCycle) else read_hold_cycle(path)


def read_stopped_run(value: object) -> StoppedRun:
    match value:
        case {"id": str(run_id), "label": str(label), "staff_id": str(staff_id), "director_dir": str(directory)} if run_id and label:
            return {"id": run_id, "label": label, "staff_id": staff_id, "director_dir": directory}
        case _:
            raise ValueError("invalid stopped run in release record")


def read_hold_cycle(path: Path) -> HoldCycle:
    """Read current and retained cycles through the same validation boundary."""
    try:
        record = cast(object, json.loads(path.read_text()))
        if not isinstance(record, dict):
            raise ValueError("invalid hold cycle: expected object")
        cycle = cast(dict[str, object], record)
        for field in ("id", "opened_at", "release_started_at"):
            if not isinstance(cycle.get(field), str):
                raise ValueError(f"invalid {field}: expected string")
        holders = cycle.get("holders")
        if not isinstance(holders, dict):
            raise ValueError("invalid holders: expected object")
        for name, instants in cast(dict[object, object], holders).items():
            if not isinstance(name, str) or not isinstance(instants, dict):
                raise ValueError("invalid holder: expected name and object")
            fields = cast(dict[str, object], instants)
            if not isinstance(fields.get("since"), str) or not isinstance(fields.get("released_at"), str):
                raise ValueError(f"invalid holder {name}: expected since and released_at strings")
            _ = aware_instant(cast(str, fields["since"]))
        recipients = cycle.get("recipients")
        if not isinstance(recipients, dict):
            raise ValueError("invalid recipients: expected object")
        if any(not isinstance(name, str) or not isinstance(session_id, str)
               for session_id, name in cast(dict[object, object], recipients).items()):
            raise ValueError("invalid recipients: expected string names and session IDs")
        if "stop_logs" in cycle:
            logs = cycle["stop_logs"]
            if not isinstance(logs, list) or any(
                not isinstance(name, str) or not re.fullmatch(r"hold-builds-[0-9a-f]{64}\.jsonl", name)
                for name in cast(list[object], logs)
            ):
                raise ValueError("invalid hold stop logs")
        entries = cycle.get("entries")
        if not isinstance(entries, list):
            raise ValueError("invalid entries: expected list")
        normalized: list[ReleaseEntry] = []
        for index, value in enumerate(cast(list[object], entries)):
            if not isinstance(value, dict):
                raise ValueError(f"invalid entry {index}: expected object")
            entry = cast(dict[str, object], value)
            session_id, name = entry.get("session_id"), entry.get("name")
            if not isinstance(session_id, str) or not isinstance(name, str):
                raise ValueError(f"invalid entry {index}: expected session ID and name")
            old_state = entry.get("state")
            old_outcomes = {"DeliveryFailed": "DeliveryFailed", "RecipientGone": "RecipientGone",
                            "DeliveryQueued": "QueuedUnconfirmed", "ReleasedAwaitingAdmission": "Delivered",
                            "NoAdmissionAck": "Delivered", "WaitingForMemory": "Delivered",
                            "MemoryGateReturned": "Delivered"}
            delivery = entry.get("delivery", old_outcomes.get(str(old_state), "NotAttempted"))
            # Old cycles keep delivery by holder generation and include call and gate fields.
            if isinstance(delivery, dict):
                old_delivery = cast(dict[str, object], delivery)
                delivery = (old_delivery.get("outcome", "NotAttempted")
                            if old_delivery.get("generation") == cycle.get("holder_generation", 1)
                            else "NotAttempted")
            if delivery not in DELIVERY_OUTCOMES:
                raise ValueError(f"invalid delivery for entry {index}")
            item: ReleaseEntry = {"session_id": session_id, "name": name, "delivery": cast(DeliveryOutcome, delivery)}
            if "run" in entry:
                item["run"] = read_stopped_run(entry["run"])
            normalized.append(item)
        cycle["entries"] = normalized
        return cast(HoldCycle, cast(object, cycle))
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ReleaseRecordReadError(str(error)) from error


def set_aside_damaged_record(held: ReleaseLockHeld, path: Path) -> DamagedRecordSetAside:
    """Preserve a damaged record under release.lock without replacing an earlier copy."""
    held.require(path.parent)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = path.with_name(f"{path.name}.damaged-{timestamp}")
    suffix = 2
    while destination.exists() or destination.is_symlink():
        destination = path.with_name(f"{path.name}.damaged-{timestamp}-{suffix}")
        suffix += 1
    held.require(destination)
    _ = path.rename(destination)
    return DamagedRecordSetAside(destination)


def read_cycle_for_change(held: ReleaseLockHeld) -> HoldCycle | NoCycle | DamagedRecordSetAside:
    """Read a cycle while release.lock is held, setting damage aside if found."""
    held.require()
    try:
        return read_cycle()
    except ReleaseRecordReadError as error:
        current = release_directory() / "current"
        try:
            path = cycle_path()
        except (OSError, ValueError):
            path = NoCycle()
        damaged = path if isinstance(path, Path) and (path.is_symlink() or path.exists()) else current
        saved = set_aside_damaged_record(held, damaged)
        current.unlink(missing_ok=True)
        print(f"release record {damaged} could not be read ({error}); set aside as {saved.path}; this hold now releases every session at once", flush=True)
        return saved


def save_cycle(cycle: HoldCycle) -> None:
    path = release_directory() / cycle["id"] / "cycle.json"
    temporary = path.with_suffix(".tmp")
    require_hold_write(path, temporary)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = temporary.write_text(json.dumps(cycle, ensure_ascii=False) + "\n")
    os.replace(temporary, path)


def read_release_intent(path: Path) -> ReleaseIntent | NoReleaseIntent:
    try:
        raw = cast(object, json.loads(path.read_text()))
    except FileNotFoundError:
        return NoReleaseIntent()
    if not isinstance(raw, dict):
        raise ValueError("invalid release intent: expected object")
    fields = cast(dict[str, object], raw)
    for field in ("holder_key", "holder_name", "holder_since", "holder_directory", "released_at"):
        if not isinstance(fields.get(field), str) or not fields[field]:
            raise ValueError(f"invalid release intent: {field}")
    _ = aware_instant(cast(str, fields["holder_since"]))
    _ = aware_instant(cast(str, fields["released_at"]))
    notices = fields.get("notices")
    if not isinstance(notices, dict):
        raise ValueError("invalid release intent: notices")
    notice_fields = cast(dict[str, object], notices)
    if notice_fields.get("kind") == "cycle":
        cycle_id, recipients = notice_fields.get("cycle_id"), notice_fields.get("recipients")
        if not isinstance(cycle_id, str) or not re.fullmatch(r"[0-9a-f]{32}", cycle_id):
            raise ValueError("invalid release intent: cycle ID")
        if not isinstance(recipients, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in cast(dict[object, object], recipients).items()
        ):
            raise ValueError("invalid release intent: recipients")
        runs = notice_fields.get("runs", [])
        if not isinstance(runs, list):
            raise ValueError("invalid release intent: stopped runs")
        for entry in cast(list[object], runs):
            _ = read_restart_entry(entry)
        requests = notice_fields.get("stop_requests", [])
        if not isinstance(requests, list):
            raise ValueError("invalid release intent: stop requests")
        for request in cast(list[object], requests):
            fields_by_name = cast(dict[str, object], request) if isinstance(request, dict) else {}
            match fields_by_name:
                case {"id": str(request_id), "entry": entry} if re.fullmatch(r"[0-9a-f]{32}", request_id):
                    _ = read_restart_entry(entry)
                    runner_record = fields_by_name.get("runner_record", "")
                    if not isinstance(runner_record, str) or runner_record and not Path(runner_record).is_absolute():
                        raise ValueError("invalid release intent: runner record path")
                case _:
                    raise ValueError("invalid release intent: stop request")
    elif notice_fields.get("kind") != "broadcast":
        raise ValueError("invalid release intent: notice kind")
    return cast(ReleaseIntent, cast(object, fields))


def save_release_intent(intent: ReleaseIntent) -> None:
    path = release_directory() / "pending-release.json"
    require_hold_write(path, Path(intent["holder_directory"]))
    temporary = path.with_suffix(".tmp")
    _ = temporary.write_text(json.dumps(intent, ensure_ascii=False) + "\n")
    retain_release_record(path)
    os.replace(temporary, path)


def retain_release_record(path: Path) -> None:
    """Move a prior pending release out of the current slot without dropping its notices."""
    require_hold_write(path)
    if path.is_file():
        destination = release_directory() / "releases" / uuid.uuid4().hex / path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, destination)


def complete_release_record(held: ReleaseLockHeld, record: RecordedRelease) -> None:
    """Keep the holder's latest release receipt after its notices are done."""
    receipt = holder_path(release_directory() / "receipts", record.intent["holder_key"]) / "completed-release.json"
    held.require(record.path, receipt)
    require_hold_write(Path(record.intent["holder_directory"]))
    receipt.parent.mkdir(parents=True, exist_ok=True)
    previous = read_release_intent(receipt)
    if (isinstance(previous, NoReleaseIntent)
            or aware_instant(previous["released_at"]) <= aware_instant(record.intent["released_at"])):
        os.replace(record.path, receipt)
    else:
        # An older pending release can finish after a newer release for this holder.
        record.path.unlink()
    if record.path.parent.parent == release_directory() / "releases":
        try:
            record.path.parent.rmdir()
        except OSError:
            # A directory that still contains another record must stay.
            pass


def pending_release_paths() -> list[Path]:
    return [release_directory() / "pending-release.json",
            *sorted((release_directory() / "releases").glob("*/pending-release.json"))]


def first_release_entries(cycle: HoldCycle) -> dict[str, ReleaseEntry]:
    """Use the first recorded entry for each session."""
    first: dict[str, ReleaseEntry] = {}
    for entry in cycle["entries"]:
        if "run" not in entry:
            _ = first.setdefault(entry["session_id"], entry)
    return first


def stopped_run_entries(entries: Sequence[ReleaseEntry]) -> dict[str, ReleaseEntry]:
    runs: dict[str, ReleaseEntry] = {}
    for entry in entries:
        if "run" in entry:
            _ = runs.setdefault(entry["run"]["id"], entry)
    return runs


def release_entries(cycle: HoldCycle, recipients: Mapping[str, str],
                    saved_runs: Sequence[ReleaseEntry] = ()) -> list[ReleaseEntry]:
    first = first_release_entries(cycle)
    runs = stopped_run_entries([*cycle["entries"], *saved_runs])
    owners = {entry["session_id"].removeprefix("codex:") for entry in runs.values()}
    return [*runs.values(), *(first[session_id] if session_id in first else new_entry(session_id, name)
                             for session_id, name in recipients.items() if session_id.removeprefix("codex:") not in owners)]


def release_notice_pending(entry: ReleaseEntry) -> bool:
    """A queued notice arrives later. A gone Claude session has no route later; a Codex thread can open again."""
    delivery = entry["delivery"]
    return (delivery in ("NotAttempted", "DeliveryFailed", "WorkerClosed")
            or delivery == "RecipientGone" and entry["session_id"].startswith("codex:"))


def release_notices(intent: ReleaseIntent) -> CycleNoticesToSend | BroadcastReleaseNotice:
    """Read and select a release's unsent entries without changing its files or cycle."""
    notices = intent["notices"]
    if notices["kind"] == "broadcast":
        return notices
    path = release_directory() / notices["cycle_id"] / "cycle.json"
    try:
        cycle = read_hold_cycle(path)
        if cycle["id"] != notices["cycle_id"]:
            raise ValueError("release intent does not match its hold cycle")
    except (OSError, ValueError) as error:
        raise ReleaseNoticeReadError(path, str(error)) from error
    runs = list(notices.get("runs", []))
    unresolved = 0
    for request in notices.get("stop_requests", []):
        match stop_request_status(request):
            case "stopped":
                runs.append(request["entry"])
            case None:
                unresolved += 1
            case "not_stopped":
                pass
    entries = release_entries(cycle, notices["recipients"], runs)
    return CycleNoticesToSend(cycle, [entry for entry in entries if release_notice_pending(entry)], unresolved,
                              [entry for entry in entries if entry["delivery"] == "QueuedUnconfirmed"])


def entry_name(entry: ReleaseEntry, recipients: Mapping[str, str], membership: staff.StaffSnapshot | None) -> str:
    """Use the staff name when a staff row matches. Otherwise use the recorded name."""
    run = entry.get("run")
    if membership is not None:
        row = (run_worker(entry, run, membership) if run is not None
               else membership.by_member_reference(entry["session_id"].removeprefix("codex:")))
        if row is not None:
            return row.name
    return entry["name"] if run is not None else recipients.get(entry["session_id"], entry["name"])


def recipients_text(entries: Sequence[ReleaseEntry], recipients: Mapping[str, str],
                    membership: staff.StaffSnapshot | None) -> str:
    """Name each recipient session once, with the count of its stopped runs."""
    sessions: dict[str, tuple[str, int]] = {}
    for entry in entries:
        name, runs = sessions.get(entry["session_id"]) or (entry_name(entry, recipients, membership), 0)
        sessions[entry["session_id"]] = (name, runs + int("run" in entry))
    return ", ".join(f"{name} ({runs} stopped run{'s' if runs > 1 else ''})" if runs else name
                     for name, runs in sessions.values()) or "none"


def pending_release_status_lines() -> list[str]:
    """Name unfinished notices without locking, migrating or changing release state."""
    from scripts.production import staff

    lines: list[str] = []
    membership: staff.StaffSnapshot | None | NoStaffRead = NoStaffRead()
    for path in pending_release_paths():
        try:
            intent = read_release_intent(path)
            if isinstance(intent, NoReleaseIntent):
                continue
            pending = release_notices(intent)
            notices = intent["notices"]
            if isinstance(pending, CycleNoticesToSend) and notices["kind"] == "cycle":
                if isinstance(membership, NoStaffRead):
                    try:
                        membership = staff.initial_snapshot()
                    except staff.StaffUnreadable:
                        membership = None
                unsent = recipients_text(pending.entries, notices["recipients"], membership)
                if pending.queued:
                    unsent += "; queued: " + recipients_text(pending.queued, notices["recipients"], membership)
            else:
                unsent = "every session (broadcast)"
            if isinstance(pending, CycleNoticesToSend) and pending.unresolved_stops:
                unsent += f". Pending stop confirmations: {pending.unresolved_stops}"
        except (OSError, ValueError) as error:
            if isinstance(error, ReleaseNoticeReadError):
                path = error.path
            lines.append(f"release pending: {path} could not be read: {error}; /build:hold release sets it aside")
            continue
        released = aware_instant(intent["released_at"]).astimezone(user_zone())
        lines.append(f"release pending: {intent['holder_name']}, released {released:%H:%M %Z} - unsent: {unsent}; run /build:hold release to finish it")
    return lines


def recorded_releases(held: ReleaseLockHeld) -> list[RecordedRelease]:
    return release_records_for_change(held).records


def release_records_for_change(held: ReleaseLockHeld) -> ReleaseRecordsForChange:
    """Read releases under the lock, preserving damaged pending records and continuing."""
    held.require()
    records: list[RecordedRelease] = []
    set_aside: list[DamagedRecordSetAside] = []
    for state in ("pending", "completed"):
        if state == "pending":
            paths = pending_release_paths()
        else:
            paths = sorted((release_directory() / "receipts").glob("*/completed-release.json"))
        for path in paths:
            try:
                intent = read_release_intent(path)
            except (OSError, ValueError) as error:
                if state != "pending":
                    raise
                saved = set_aside_damaged_record(held, path)
                set_aside.append(saved)
                print(f"release pending: {path} could not be read: {error}; set aside as {saved.path}", flush=True)
                continue
            if not isinstance(intent, NoReleaseIntent):
                records.append(RecordedRelease(path, intent, state))
    return ReleaseRecordsForChange(records, set_aside)


def recorded_release_holder(directory: Path, given: str | None, *, resume: bool) -> HolderIdentity | NoReleaseIntent | DamagedRecordSetAside:
    """Resolve a stopped or completed release without accepting an unrelated holder."""
    with release_lock(directory) as held:
        # A completed release must never hide a current hold.
        if given is None and resume:
            if has_holder_file(directory):
                return NoReleaseIntent()
        else:
            try:
                _ = held_key(directory, given)
            except ValueError:
                pass
            else:
                return NoReleaseIntent()
        recovered = release_records_for_change(held)
        for record in recovered.records:
            intent = record.intent
            if intent["holder_directory"] != str(directory.resolve()):
                continue
            if given is None and resume:
                return HolderIdentity(intent["holder_key"], intent["holder_name"])
            identity = holder_of(given)
            if holder_path(directory, identity.key).name == intent["holder_key"]:
                return identity
        if recovered.set_aside and not has_holder_file(directory):
            for record in recovered.records:
                if record.state == "pending" and record.intent["holder_directory"] == str(directory.resolve()):
                    return HolderIdentity(record.intent["holder_key"], record.intent["holder_name"])
            return recovered.set_aside[0]
    return NoReleaseIntent()


def finish_release_intent(held: ReleaseLockHeld, intent: ReleaseIntent) -> str:
    """Drain all unfinished releases for this holder directory under release.lock."""
    directory = Path(intent["holder_directory"])
    held.require()
    require_hold_write(directory)
    state = read_holders(directory)
    if isinstance(state, ActiveHolders):
        raise ValueError(resume_refusal(state.holders))
    result = "released, builds may resume."
    failures: list[str] = []
    for record in recorded_releases(held):
        if record.state == "pending" and record.intent["holder_directory"] == intent["holder_directory"]:
            try:
                result += finish_recorded_notices(held, record)
            except Exception as error:
                # A failed record must not stop notices for another release.
                failures.append(f"{record.intent['holder_name']}: {error}")
    if failures:
        raise OSError(result + " Release notices remain pending: " + "; ".join(failures))
    return result


def finish_recorded_notices(held: ReleaseLockHeld, record: RecordedRelease) -> str:
    intent = record.intent
    directory = Path(intent["holder_directory"])
    held.require()
    require_hold_write(directory)
    released_hold = {"name": intent["holder_name"], "purpose": intent.get("holder_purpose", ""),
                     "since": intent["holder_since"], "released_at": intent["released_at"]}
    released_holds = intent.get("cycle_holders", {intent["holder_key"]: released_hold})
    try:
        pending = release_notices(intent)
    except ReleaseNoticeReadError as error:
        # The intent still names its recipients. Preserve the damaged cycle and
        # rebuild only that release's delivery state; an uncertain send can repeat.
        # A stop after the rename leaves the intent, so a missing cycle also recovers.
        if error.path.exists() or error.path.is_symlink():
            saved = set_aside_damaged_record(held, error.path)
            print(f"release pending: {error.path} could not be read: {error}; set aside as {saved.path}", flush=True)
        notices = intent["notices"]
        assert notices["kind"] == "cycle"
        save_cycle({"id": notices["cycle_id"], "opened_at": intent["holder_since"],
                    "holders": released_holds,
                    "recipients": dict(notices["recipients"]), "entries": [], "release_started_at": intent["released_at"]})
        pending = release_notices(intent)
    if not isinstance(pending, CycleNoticesToSend):
        # The pending record is the broadcast entry. Keep it until the send returns.
        send_release_broadcast(release_notice(released_holds))
        result = " No hold cycle: broadcast this release to every session."
    else:
        cycle = pending.cycle
        notices = intent["notices"]
        assert notices["kind"] == "cycle"
        changed = False
        # A gone entry outside the cycle's recipients marks a quiet skip.
        first = first_release_entries(cycle)
        for session_id, name in notices["recipients"].items():
            entry = first.get(session_id)
            if (session_id not in cycle["recipients"]
                    and (entry is None or entry["delivery"] != "RecipientGone" or release_notice_pending(entry))):
                cycle["recipients"][session_id] = name
                changed = True
        for key, instants in cycle["holders"].items():
            if (holder_path(directory, key).name == intent["holder_key"] and not instants["released_at"]
                    and aware_instant(instants["since"]) == aware_instant(intent["holder_since"])):
                instants["released_at"] = intent["released_at"]
                changed = True
        if not cycle["release_started_at"]:
            cycle["release_started_at"] = intent["released_at"]
            changed = True
        if changed:
            save_cycle(cycle)
        result = send_cycle_notices(cycle, pending.entries)
        if pending.unresolved_stops:
            return result + f" Pending stop confirmations: {pending.unresolved_stops}."
        if any(release_notice_pending(entry) for entry in pending.entries):
            return result
    complete_release_record(held, record)
    return result


def open_cycle(now: datetime) -> HoldCycle:
    cycle: HoldCycle = {"id": uuid.uuid4().hex, "opened_at": now.isoformat(), "holders": {}, "recipients": {}, "entries": [], "release_started_at": ""}
    save_cycle(cycle)
    temporary = release_directory() / "current.tmp"
    _ = temporary.write_text(cycle["id"] + "\n")
    os.replace(temporary, release_directory() / "current")
    return cycle


def start_hold(directory: Path, identity: HolderIdentity, purpose: str, request: ReleaseRequest, now: datetime,
               keep: Sequence[ProcessIdentity] = (), *,
               words: hold_words.HoldWords | hold_words.WordsNotRecorded = NO_HOLD_WORDS,
               before_publish: Callable[[], None] | None = None, renew_only: bool = False) -> str:
    with release_lock(directory) as held:
        at = datetime.now(timezone.utc)
        new_hold = not holder_path(directory, identity.key).is_file()
        if renew_only and new_hold:
            return ""
        if isinstance(read_holders(directory), NoHolders):
            cycle = open_cycle(now)
        else:
            cycle = read_cycle_for_change(held)
        notice = write_hold(directory, identity, purpose, request, now, keep,
                            words=words, before_publish=before_publish)
        if new_hold:
            record_hold_event("began", read_holder(holder_path(directory, identity.key)), at)
        if not isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
            if cycle["release_started_at"]:
                cycle["release_started_at"] = ""
                for entry in cycle["entries"]:
                    entry["delivery"] = "NotAttempted"
            cycle["holders"][identity.key] = {"name": identity.name, "purpose": purpose,
                                              "since": now.isoformat(), "released_at": ""}
            save_cycle(cycle)
        return notice


def record_recipients(recipients: Sequence[tuple[str, str]]) -> None:
    if not has_holder_file(holder_directory()):
        return
    with release_lock() as held:
        if isinstance(read_holders(holder_directory()), NoHolders):
            return
        cycle = read_cycle_for_change(held)
        if isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
            return
        for name, session_id in recipients:
            if session_id:
                cycle["recipients"][session_id] = name
                for entry in cycle["entries"]:
                    if "run" not in entry and entry["session_id"] == session_id:
                        entry["name"] = name
        save_cycle(cycle)


def register_wait(session_id: str, name: str = "") -> str:
    if not session_id:
        return "NoSessionId: hold remains active; this session cannot register"
    if not has_holder_file(holder_directory()):
        return "no build hold"
    with release_lock():
        if isinstance(read_holders(holder_directory()), NoHolders):
            return "no build hold"
        cycle = read_cycle()
        if isinstance(cycle, NoCycle):
            return "no hold cycle: wait for the release broadcast"
        _ = cycle["recipients"].setdefault(session_id, name or session_id)
        if session_id not in first_release_entries(cycle):
            cycle["entries"].append(new_entry(session_id, cycle["recipients"][session_id]))
        save_cycle(cycle)
        return f"registered {session_id}; wait for release before building"


def track_stop_log(held: ReleaseLockHeld, name: str) -> None:
    """Track the log even when its holder leaves before the cycle ends."""
    cycle = read_cycle_for_change(held)
    if isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
        return
    logs = cycle.setdefault("stop_logs", [])
    if name not in logs:
        logs.append(name)
        save_cycle(cycle)


def save_stop_confirmation(held: ReleaseLockHeld, request_id: str, status: StopStatus) -> None:
    """Save the signal outcome before the audit update."""
    path = stop_confirmation_path(request_id)
    held.require(path)
    write_stop_confirmation(path, status)


def stop_request_status(request: StopRequest) -> StopStatus | None:
    status = read_stop_confirmation(request["id"])
    if status is not None:
        return status
    runner_record = request.get("runner_record")
    run = request["entry"].get("run")
    if runner_record and run is not None:
        if detached_run_record.confirms_hold_stop(Path(runner_record), run["id"], request["id"]):
            return "stopped"
        # Prune can copy the confirmation and remove the record during this read.
        return read_stop_confirmation(request["id"])
    return None


def read_restart_entry(value: object) -> ReleaseEntry:
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    match fields:
        case {"session_id": str(session_id), "name": str(name), "delivery": "NotAttempted", "run": run}:
            return {**new_entry(session_id, name), "run": read_stopped_run(run)}
        case _:
            raise ValueError("invalid release intent: stopped run notice")


def collect_stop_notices(cycle: HoldCycle, notices: CycleReleaseNotices) -> None:
    """Save confirmed notices and unresolved requests in the release intent."""
    from scripts.buildlog import store

    runs = stopped_run_entries(cycle["entries"])
    pending: list[StopRequest] = []
    logs = cycle.get("stop_logs", [])
    if logs:
        folder = store.root() / store.host_name()
        for name in logs:
            for row in store.locked_rows(folder / name):
                restart, status = row.get("restart"), row.get("stop_status")
                if row.get("kind") != "hold_build" or status not in ("stopped", "requested") or not isinstance(restart, dict):
                    continue
                entry = read_restart_entry(cast(dict[str, object], restart))
                if status == "stopped":
                    run = entry.get("run")
                    assert run is not None
                    _ = runs.setdefault(run["id"], entry)
                elif isinstance(request_id := row.get("stop_request_id"), str):
                    request: StopRequest = {"id": request_id, "entry": entry}
                    if isinstance(runner_record := row.get("runner_record"), str):
                        request["runner_record"] = runner_record
                    pending.append(request)
    if runs:
        notices["runs"] = [{**entry, "delivery": "NotAttempted"} for entry in runs.values()]
    if pending:
        notices["stop_requests"] = pending


def new_entry(session_id: str, name: str) -> ReleaseEntry:
    return {"session_id": session_id, "name": name, "delivery": "NotAttempted"}


def socket_for(session_id: str) -> RecipientLive | RecipientGone | RecipientLookupFailed:
    script = Path(__file__).resolve().parent.parent / "message" / "sessions.py"
    reason = ""
    for attempt in range(LOOKUP_TRIES):
        if attempt:
            time.sleep(LOOKUP_RETRY_S)
        try:
            result = subprocess.run([str(Path(__file__).resolve().parents[1] / "lib/py"), str(script), "socket", f"session:{session_id}"], capture_output=True, text=True)
        except OSError as error:
            reason = str(error)
            continue
        # Exit 1 is no such live session. Any other failure is the lookup itself failing.
        if result.returncode in (0, 1):
            socket = result.stdout.strip()
            return RecipientLive(socket) if result.returncode == 0 and socket else RecipientGone()
        reason = result.stderr.strip() or f"sessions.py exited {result.returncode}"
    return RecipientLookupFailed(reason)


def release_notice(holders: Mapping[str, Mapping[str, str]]) -> str:
    """Name each released hold in the user's time zone."""
    descriptions: list[str] = []
    zone = user_zone()
    for key, holder in holders.items():
        name = holder.get("name", key)
        purpose = holder.get("purpose", "")
        work = f" for {purpose}" if purpose else ""
        started = aware_instant(holder["since"]).astimezone(zone).strftime("%H:%M:%S %Z")
        descriptions.append(f"{name} hold{work}, from {started}")
    target = hold_target()
    notice = (f"/build:hold: the build hold on {target} has been released." if target else RELEASE_NOTICE)
    return notice + " Released holds: " + "; ".join(descriptions) + "."


ReleaseNoticeResult = ReleaseDelivered | ReleaseQueued | ReleaseWorkerClosed | RecipientGone | ReleaseSendFailed


def send_release(entry: ReleaseEntry, socket: str, notice: str) -> ReleaseNoticeResult:
    """Tell a recipient to start its builds; the memory gate orders them."""
    return send_release_to([entry], f"uds:{socket}", notice)


def send_release_to(entries: Sequence[ReleaseEntry], address: str, notice: str) -> ReleaseNoticeResult:
    """Send the same release text to a session socket or a Codex thread. Name each session of the entries once.

    A switched-off alert counts as delivered.
    """
    if not switch.allowed(NOTICES_ALERT):
        return ReleaseDelivered()
    sessions = list(dict.fromkeys(entry["session_id"] for entry in entries))
    notice += f" Session {sessions[0]}." if len(sessions) == 1 else f" Sessions {', '.join(sessions)}."
    try:
        options = ("--skip-closed",) if address.startswith("codex:") else ()
        result = subprocess.run(session_send.send_argv("--to", address, "--text", notice, *options, urgent=False),
                                capture_output=True, text=True)
    except OSError as error:
        return ReleaseSendFailed(str(error))
    if result.returncode == 0:
        return ReleaseDelivered()
    outcome = send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, ConfirmedSendOutcome) and outcome.header.outcome == "queued":
        return ReleaseQueued()
    if options and result.returncode == SEND_CLOSED_EXIT:
        return ReleaseWorkerClosed()
    if options and result.returncode == SEND_ABSENT_EXIT:
        return RecipientGone()
    return ReleaseSendFailed(f"send.py: {failure_detail(result)}")


def send_session_release(entry: ReleaseEntry, notice: str) -> ReleaseNoticeResult:
    session_id = entry["session_id"]
    if session_id.startswith("codex:"):
        return send_release_to([entry], session_id, notice)
    recipient = socket_for(session_id)
    if isinstance(recipient, RecipientLive):
        return send_release(entry, recipient.socket, notice)
    return recipient if isinstance(recipient, RecipientGone) else ReleaseSendFailed(recipient.reason)


def run_worker(entry: ReleaseEntry, run: StoppedRun, membership: staff.StaffSnapshot | None) -> staff.StaffRow | None:
    if membership is None:
        return None
    return membership.by_member_reference(run["staff_id"] or entry["session_id"].removeprefix("codex:"))


def run_address(entry: ReleaseEntry, worker: staff.StaffRow | None, membership: staff.StaffSnapshot | None) -> str:
    """Name the first address of a stopped run notice. A run without a staff row goes to its session."""
    from scripts.production import staff

    if worker is None:
        return entry["session_id"]
    if worker.kind == "worker" and (
        entry["session_id"].startswith("codex:")
        or membership is not None and isinstance(membership.backends.get(worker.id), staff.CodexBackend)
    ):
        return f"codex:{worker.current_session}"
    return str(worker.id)


def run_ids_text(runs: Sequence[StoppedRun]) -> str:
    """Name each run ID once. Runs with the same label share it."""
    ids: dict[str, list[str]] = {}
    for run in runs:
        ids.setdefault(run["label"], []).append(run["id"])
    return "; ".join(f"{label} (Run ID{'s' if len(group) > 1 else ''} {', '.join(group)})"
                     for label, group in ids.items())


def stopped_runs_text(entries: Sequence[ReleaseEntry], membership: staff.StaffSnapshot | None) -> str:
    """Name the stopped runs of the entries, grouped by the worker that owns them."""
    owners: dict[str, list[StoppedRun]] = {}
    for entry in entries:
        run = entry.get("run")
        assert run is not None
        owners.setdefault(entry_name(entry, {}, membership), []).append(run)
    if len(entries) == 1:
        (name, (run,)), = owners.items()
        return f" Restart the stopped run {run['label']} for {name}. Run ID {run['id']}."
    if len(owners) == 1:
        (name, runs), = owners.items()
        return f" Restart the {len(entries)} stopped runs for {name}: {run_ids_text(runs)}."
    return f" Restart the {len(entries)} stopped runs." + "".join(
        f" For {name}: {run_ids_text(runs)}." for name, runs in owners.items())


def notice_chunks(entries: Sequence[ReleaseEntry]) -> list[list[ReleaseEntry]]:
    """Split the entries of one recipient so that each notice fits in one argv string."""
    return [list(entries[start:start + RELEASE_NOTICE_RUN_LIMIT])
            for start in range(0, len(entries), RELEASE_NOTICE_RUN_LIMIT)]


def notice_batches(entries: Sequence[ReleaseEntry], membership: staff.StaffSnapshot | None) -> list[list[ReleaseEntry]]:
    """Put the stopped runs with one route into one batch. Each session notice is a batch of its own."""
    batches: list[list[ReleaseEntry]] = []
    routes: dict[tuple[str, str, str], list[ReleaseEntry]] = {}
    for entry in entries:
        run = entry.get("run")
        if run is None:
            batches.append([entry])
            continue
        worker = run_worker(entry, run, membership)
        # The director fallback reads the worker parent or the run director folder.
        route = (str(worker.id) if worker is not None else "", run_address(entry, worker, membership),
                 run["director_dir"])
        if route not in routes:
            routes[route] = []
            batches.append(routes[route])
        routes[route].append(entry)
    return [chunk for batch in batches for chunk in notice_chunks(batch)]


def send_stopped_runs_release(entries: Sequence[ReleaseEntry], notice: str,
                              membership: staff.StaffSnapshot | None) -> ReleaseNoticeResult:
    """Send one notice for stopped runs with one route to the run owner. The first entry sets the route."""
    entry = entries[0]
    run = entry.get("run")
    assert run is not None
    worker = run_worker(entry, run, membership)
    notice += stopped_runs_text(entries, membership)
    if worker is None:
        return send_session_release(entry, notice)
    return send_release_to(entries, run_address(entry, worker, membership), notice)


def run_director(entry: ReleaseEntry, membership: staff.StaffSnapshot | None) -> staff.StaffRow | None | ReleaseSendFailed:
    """Find the director that takes a stopped run notice when the run owner is closed or gone."""
    from scripts.production import staff, worker_admission

    if membership is None:
        return ReleaseSendFailed("staff membership is unavailable")
    run = entry.get("run")
    assert run is not None
    worker = run_worker(entry, run, membership)
    director = membership.parent_of(worker) if worker is not None else None
    if director is None and run["director_dir"]:
        try:
            director = worker_admission.parent(membership, run=Path(run["director_dir"]))
        except (worker_admission.RunOwnerUnavailable, staff.StaffUnreadable) as error:
            return ReleaseSendFailed(str(error))
    return director


def send_release_broadcast(notice: str) -> None:
    if not switch.allowed(NOTICES_ALERT):
        return
    script = Path(__file__).resolve().parent.parent / "production" / "broadcast.py"
    result = subprocess.run([str(Path(__file__).resolve().parents[1] / "lib/py"), str(script), "--from", "build-hold", "--all", notice],
                            capture_output=True, text=True)
    if result.returncode:
        raise OSError(f"release broadcast: {failure_detail(result)}")


def entry_text(entry: ReleaseEntry) -> str:
    return f"{entry['name']} [{entry['session_id']}]: {entry['delivery']}"


def cycle_status_lines(cycle: HoldCycle) -> list[str]:
    return [entry_text(entry) for entry in cycle["entries"]]


def not_reached_detail(cycle: HoldCycle) -> str:
    entries = release_entries(cycle, cycle["recipients"])
    # Name each session once, however many of its runs are listed.
    missing = list({entry["session_id"]: f"{entry['name']} (session gone)" for entry in entries
                    if entry["delivery"] == "RecipientGone" and not release_notice_pending(entry)}.values())
    pending = list({entry["session_id"]: entry["name"] for entry in entries if release_notice_pending(entry)}.values())
    failed = " Not reached, tell them yourself: " + ", ".join(missing) if missing else ""
    if not pending:
        return failed
    return failed + ("." if failed else "") + " Release notices still pending for " + ", ".join(pending) + "."


def notify_release(cycle: HoldCycle) -> str:
    with release_lock():
        current = read_cycle()
        if (isinstance(current, NoCycle) or current["id"] != cycle["id"]
                or not current["release_started_at"]
                or current["release_started_at"] != cycle["release_started_at"]):
            return ""
        return notify_released_cycle(current)


def notify_released_cycle(cycle: HoldCycle) -> str:
    return send_cycle_notices(cycle, [entry for entry in release_entries(cycle, cycle["recipients"])
                                     if entry["delivery"] == "NotAttempted"])


def send_cycle_notices(cycle: HoldCycle, entries: Sequence[ReleaseEntry]) -> str:
    from scripts.production import staff

    # The release lock prevents a same-session re-hold between this check and a send.
    if has_holder_file(holder_directory()):
        return ""
    if not entries:
        return not_reached_detail(cycle)

    without_staff: set[str] = set()
    try:
        membership = staff.initial_snapshot()
    except staff.StaffUnreadable:
        # An unreadable snapshot cannot prove that a staff row is absent.
        membership = None
    else:
        without_staff = {entry["session_id"] for entry in entries
                         if membership.by_member_reference(entry["session_id"].removeprefix("codex:")) is None}
    notice = release_notice(cycle["holders"])
    # A director takes one notice for the runs of all its closed or gone workers.
    fallbacks: dict[str, list[ReleaseEntry]] = {}
    for batch in notice_batches(entries, membership):
        if has_holder_file(holder_directory()):
            return not_reached_detail(cycle)
        save_attempt(cycle, batch)
        run = "run" in batch[0]
        result = (send_stopped_runs_release(batch, notice, membership) if run
                  else send_session_release(batch[0], notice))
        if run and isinstance(result, (ReleaseWorkerClosed, RecipientGone)):
            director = run_director(batch[0], membership)
            if isinstance(director, ReleaseSendFailed):
                result = director
            elif director is not None:
                # The entries stay NotAttempted until the director notice returns.
                fallbacks.setdefault(str(director.id), []).extend(batch)
                continue
        save_outcome(cycle, batch, result, without_staff)
    for address, group in fallbacks.items():
        for chunk in notice_chunks(group):
            if has_holder_file(holder_directory()):
                return not_reached_detail(cycle)
            save_attempt(cycle, chunk)
            result = send_release_to(chunk, address, notice + stopped_runs_text(chunk, membership))
            save_outcome(cycle, chunk, result, without_staff)
    return not_reached_detail(cycle)


def save_attempt(cycle: HoldCycle, batch: Sequence[ReleaseEntry]) -> None:
    """Save the pending entries before a send. A stop before the outcome is saved may cause a harmless second notice."""
    for entry in batch:
        if entry not in cycle["entries"]:
            cycle["entries"].append(entry)
        entry["delivery"] = "NotAttempted"
    save_cycle(cycle)


def save_outcome(cycle: HoldCycle, batch: Sequence[ReleaseEntry], result: ReleaseNoticeResult,
                 without_staff: set[str]) -> None:
    """Save one send outcome on every entry of the batch, only after the send returns."""
    session_id = batch[0]["session_id"]
    run = "run" in batch[0]
    delivery = release_delivery(result, run=run)
    for entry in batch:
        entry["delivery"] = delivery
        if (isinstance(result, RecipientGone) and not release_notice_pending(entry)
                and entry["session_id"] in without_staff):
            _ = cycle["recipients"].pop(entry["session_id"], None)
    if isinstance(result, ReleaseSendFailed) and (run or session_id.startswith("codex:")):
        print(f"build_hold: release notice for {session_id}: {result.reason}", file=sys.stderr)
    save_cycle(cycle)


def release_delivery(result: ReleaseNoticeResult, *, run: bool) -> DeliveryOutcome:
    match result:
        case ReleaseDelivered():
            return "Delivered"
        case ReleaseQueued():
            return "QueuedUnconfirmed"
        case ReleaseWorkerClosed():
            return "RecipientGone" if run else "WorkerClosed"
        case RecipientGone():
            return "RecipientGone"
        case ReleaseSendFailed():
            return "DeliveryFailed"


HOLD_CONTINUES = "hold continues: its end time is later."
HOLDER_CHANGED = "The holder changed. Check the hold and repeat the release."


def release_cycle(directory: Path, name: str, *, resume: bool = False, ended_by: datetime | None = None,
                  notices_only: bool = False, after_release: Callable[[Holder], None] | None = None,
                  clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> str:
    """Release the hold of `name`. With `ended_by`, release it only when its end time is at or before that instant."""
    with ExitStack() as notices_after_unlock, release_lock(directory) as held:
        path = holder_path(directory, name)
        if not path.is_file():
            for record in recorded_releases(held):
                intent = record.intent
                if (intent["holder_directory"] != str(directory.resolve())
                        or intent["holder_key"] != path.name):
                    continue
                if record.state == "completed":
                    if not has_holder_file(directory):
                        detail = finish_release_intent(held, intent).removeprefix("released, builds may resume.")
                        return "hold is already released." + detail
                    return "hold is already released."
                return finish_release_intent(held, intent)
            raise ValueError(f"{name} held nothing")
        if notices_only:
            raise ValueError(HOLDER_CHANGED)
        cycle = read_cycle_for_change(held)
        if resume and not isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
            holds = live_holds(cycle, directory)
            if holds:
                raise ValueError(resume_refusal(holds))
        holder = read_holder(path)
        if ended_by is not None and not release_overdue(holder.release, ended_by):
            return HOLD_CONTINUES
        state = read_holders(directory)
        intent: ReleaseIntent | NoReleaseIntent = NoReleaseIntent()
        if isinstance(state, ActiveHolders) and len(state.holders) == 1:
            notices: CycleReleaseNotices | BroadcastReleaseNotice = {"kind": "broadcast"}
            if not isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
                notices = {"kind": "cycle", "cycle_id": cycle["id"], "recipients": dict(cycle["recipients"])}
                collect_stop_notices(cycle, notices)
            intent = {"holder_key": holder.key, "holder_name": holder.name, "holder_purpose": holder.purpose,
                      "holder_since": holder.since.isoformat(), "holder_directory": str(directory.resolve()),
                      "released_at": clock().isoformat(), "notices": notices}
            if not isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
                intent["cycle_holders"] = {key: dict(fields) for key, fields in cycle["holders"].items()}
            save_release_intent(intent)
        try:
            result = release_hold(directory, holder)
        finally:
            if after_release is not None and not path.is_file():
                _ = notices_after_unlock.callback(after_release, holder)
        if not isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
            for key, instants in cycle["holders"].items():
                if holder_path(directory, key).name == holder.key and aware_instant(instants["since"]) == holder.since:
                    instants["released_at"] = clock().isoformat()
            save_cycle(cycle)
        if isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
            if result != "released, builds may resume.":
                return result
            if isinstance(intent, NoReleaseIntent):
                raise ValueError("last holder has no release intent")
            return finish_release_intent(held, intent)
        remaining = live_holds(cycle, directory)
        if remaining:
            now = clock()
            return "released; still held by " + "; ".join(holder_text(other, now) for other in remaining)
        cycle["release_started_at"] = clock().isoformat()
        save_cycle(cycle)
        if isinstance(intent, NoReleaseIntent):
            raise ValueError("last holder has no release intent")
        return finish_release_intent(held, intent)


def quiet_verdict(processes: Sequence[Process], user: str) -> Quiet | Busy:
    builds = [process for process in processes if process.command in BUILD_COMMANDS]
    reasons: list[str] = []
    for owner in sorted({process.user for process in builds}, key=lambda owner: (owner != user, owner)):
        counts = Counter(process.command for process in builds if process.user == owner)
        label = "your builds still running" if owner == user else owner
        reasons.append(label + ": " + ", ".join(
            f"{count} {command}" for command, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))))
    if reasons:
        return Busy(tuple(reasons))
    return Quiet(tuple(processes))


def read_processes() -> list[Process]:
    output = subprocess.check_output(["ps", "-eo", "pid=,user:32=,comm="], text=True)
    processes: list[Process] = []
    for line in output.splitlines():
        parts = line.split(maxsplit=2)
        if len(parts) == 3:
            pid, user, command = parts
            try:
                processes.append(Process(int(pid), user, Path(command).name))
            except ValueError:
                continue
    return processes


def read_process_cpu_times(processes: Sequence[Process], proc_root: Path) -> dict[int, ProcessCpuTime]:
    readings: dict[int, ProcessCpuTime] = {}
    for process in processes:
        try:
            # comm can contain spaces and closing parentheses; the remaining fields start at 3.
            fields = (proc_root / str(process.pid) / "stat").read_text().rsplit(")", 1)[1].split()
            readings[process.pid] = ProcessCpuTime(int(fields[11]) + int(fields[12]), int(fields[19]))
        except (OSError, ValueError, IndexError):
            continue
    return readings


def heaviest_processes(
    processes: Sequence[Process],
    *,
    proc_root: Path = PROC_ROOT,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[CurrentProcessCpu, ...]:
    if not processes:
        return ()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    started = clock()
    before = read_process_cpu_times(processes, proc_root)
    sleep(1)
    after = read_process_cpu_times(processes, proc_root)
    elapsed = clock() - started
    if elapsed <= 0:
        return ()
    usage: list[CurrentProcessCpu] = []
    for process in processes:
        if process.pid not in before or process.pid not in after:
            continue
        first, last = before[process.pid], after[process.pid]
        if first.started_at_ticks != last.started_at_ticks or last.ticks <= first.ticks:
            continue
        percent = 100 * (last.ticks - first.ticks) / (elapsed * ticks_per_second)
        usage.append(CurrentProcessCpu(process, percent))
    return tuple(sorted(usage, key=lambda reading: reading.cpu_percent, reverse=True)[:5])


def wait_for_quiet(
    max_wait: float = 600,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    processes: Callable[[], Sequence[Process]] = read_processes,
    user: str | None = None,
) -> Quiet | Busy:
    if max_wait < 0:
        raise ValueError("max wait must be non-negative")
    current_user = user or os.environ.get("USER", "")
    deadline = clock() + max_wait
    while True:
        result = quiet_verdict(processes(), current_user)
        if isinstance(result, Quiet) or clock() >= deadline:
            return result
        sleep(min(10, max(0, deadline - clock())))


@dataclass(frozen=True)
class ReleaseAllowed:
    actor: str
    recipients: tuple[str, ...]


@dataclass(frozen=True)
class ReleaseRefused:
    status: int
    reason: str


def retirement_cleanup(key: str, members: staff.StaffSnapshot) -> bool:
    """Only shutdown releases the removed unit and worker records during checkout cleanup."""
    from scripts.production import staff

    if not members.retirement_cleanup or members.by_id(staff.StaffId(key)) is not None:
        return False
    try:
        parent = Path("/proc") / str(os.getppid())
        argv = (parent / "cmdline").read_bytes().split(b"\0")
        return (len(argv) > 1 and (parent / "exe").samefile(sys.executable)
                and Path(os.fsdecode(argv[1])).samefile(Path(__file__).resolve().parents[1] / "agents/shutdown.py"))
    except OSError:
        return False


def release_refusal(name: str) -> str:
    return f"Only {name}, a producer or nate at a user terminal can end this hold."


def release_permission(key: str, answer: str, *, mac: bool = False) -> ReleaseAllowed | ReleaseRefused:
    from scripts.build_queue import named_machines
    from scripts.production import producer_map, staff

    members = staff.initial_snapshot()
    if not mac and retirement_cleanup(key, members):
        return ReleaseAllowed("retirement cleanup", ())
    caller = named_machines.hold_caller(members)
    holder = members.by_id(staff.StaffId(key))
    if mac and holder is None:
        matches = [row for row in members.rows if row.name == key]
        if len(matches) == 1:
            holder = matches[0]
    name = holder.name if holder else key or "an unknown holder"
    if isinstance(caller, staff.StaffRow) and holder and caller.id == holder.id:
        return ReleaseAllowed(caller.name, ())
    if isinstance(caller, named_machines.NotProducer) or (isinstance(caller, staff.StaffRow) and caller.kind != "producer"):
        return ReleaseRefused(1, release_refusal(name))
    producer = None
    if holder:
        if holder.kind == "producer":
            producer = holder
        else:
            try:
                mapped = producer_map.producer_for(holder.id, members)
                if isinstance(mapped, producer_map.MappedProducer):
                    producer = mapped.producer
            except (OSError, ValueError, staff.StaffRefused):
                pass
    recipients = [str(holder.id) if holder else key]
    if producer and producer != holder:
        recipients.append(str(producer.id))
    if isinstance(caller, staff.StaffRow):
        if (not producer or producer.id != caller.id) and not answer.strip():
            ask = f"Ask {producer.name} first." if producer else f"{name} has no known producer."
            return ReleaseRefused(2, f"{ask} Give the producer's answer with --words.")
        return ReleaseAllowed(caller.name, tuple(recipient for recipient in recipients if recipient != caller.id))
    return ReleaseAllowed("nate at a user terminal", tuple(recipients))


def notify_release_actor(permission: ReleaseAllowed, target: str, holder: str, since: datetime, answer: str) -> None:
    text = f"{permission.actor} ended the hold of {holder} on {target}."
    if answer.strip():
        text += f" The answer was {json.dumps(answer, ensure_ascii=False)}."
    for recipient in permission.recipients:
        key = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([target, holder, since.isoformat(), recipient]))
        result = send_holder_message(recipient, text, once=f"hold-ended-{key}")
        if isinstance(result, HolderMessageFailed):
            reason = " ".join(result.reason.splitlines())
            print(f"{recipient} got no release message. {reason}")


def resume_holder(directory: Path) -> str:
    """Find the holder before recovery can change a damaged record."""
    state = read_holders(directory)
    if isinstance(state, ActiveHolders):
        if len(state.holders) == 1:
            return state.holders[0].key
        try:
            cycle = read_cycle()
        except ReleaseRecordReadError:
            return ""
        if not isinstance(cycle, NoCycle):
            for key, entry in cycle["holders"].items():
                if entry["released_at"] and holder_path(directory, key).is_file():
                    return key
    return ""


def clear_order(caller: named_machines.HoldCaller, quote: str, tab: str, said: str, zone: str,
                now: datetime) -> hold_words.HoldWords | hold_words.WordsNotRecorded:
    from scripts.build_queue import named_machines

    if isinstance(caller, named_machines.UserTerminal):
        return hold_words.WordsNotRecorded()
    missing = [flag for flag, value in (("--words", quote), ("--tab", tab), ("--time", said)) if not value.strip()]
    if missing:
        raise ValueError("a clear stops running work, and only nate can order it. "
                         + "Give his exact words with --words, the tab with --tab and the time with --time. Missing: "
                         + ", ".join(missing) + ".")
    if not re.fullmatch(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}T)?(?:[01][0-9]|2[0-3]):[0-5][0-9]", said):
        raise ValueError("--time needs HH:MM or YYYY-MM-DDTHH:MM.")
    local = ZoneInfo(zone)
    today = now.astimezone(local).date()
    times = ([datetime.fromisoformat(said)] if "T" in said else
             [datetime.combine(today - timedelta(days=days), ClockTime.fromisoformat(said)) for days in (0, 1)])
    # The clock can show the same minute twice when daylight saving time ends.
    instants = [wall.replace(tzinfo=local, fold=fold).astimezone(timezone.utc) for wall in times for fold in (0, 1)]
    valid = [instant for instant in instants if instant <= now and instant.astimezone(local).replace(tzinfo=None) in times]
    if not valid:
        raise ValueError("--time must name a real time that is not in the future.")
    return hold_words.HoldWords(quote, Path(tab), max(valid))


def notify_clear(caller: named_machines.HoldCaller, order: hold_words.HoldWords | hold_words.WordsNotRecorded,
                 target: str) -> None:
    from scripts.production import producer_map, staff

    if isinstance(order, hold_words.HoldWords):
        agent = caller.name if isinstance(caller, staff.StaffRow) else "unproved caller"
        text = (f"{agent} ran a clear on {target}. Nate said {json.dumps(order.quote, ensure_ascii=False)} "
                + f"in tab {order.source} at {order.said_at.isoformat()}.")
    else:
        text = f"The clear on {target} came from a terminal with no agent."
    try:
        members = staff.initial_snapshot()
        duty = staff.duty_holder(members, staff.Duty.BUILD_QUEUE_ALERTS)
        if isinstance(duty, staff.NoDutyHolder):
            raise ValueError("No staff member holds BUILD_QUEUE_ALERTS.")
        mapped = producer_map.producer_for(duty.id, members)
        if not isinstance(mapped, producer_map.MappedProducer):
            raise ValueError(f"The producer of {duty.name} is unknown.")
        result = send_holder_message(mapped.producer.id, text)
        if isinstance(result, HolderMessageFailed):
            raise ValueError(result.reason)
    except (OSError, ValueError, staff.StaffRefused) as error:
        fault = " ".join(str(error).splitlines()) or "send failed"
        print(f"build_hold: {fault} The producer got no message.")


def main(arguments: list[str]) -> int:
    override_guard.refuse_overrides(Path(__file__), "build_hold/build_hold.py")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    clear = commands.add_parser("clear")
    _ = clear.add_argument("--holder")
    for flag in ("--words", "--tab", "--time"):
        _ = clear.add_argument(flag, default="", nargs="?", const="")
    _ = clear.add_argument("--for", dest="purpose", required=True)
    _ = clear.add_argument("--release-eta")
    _ = clear.add_argument("--zone")
    _ = clear.add_argument("target", nargs="?")
    _ = clear.add_argument("--proc-root", type=Path, default=PROC_ROOT)
    _ = clear.add_argument("--keep", type=int, action="append", default=[])
    drain = commands.add_parser("drain")
    _ = drain.add_argument("--holder")
    _ = drain.add_argument("--for", dest="purpose", required=True)
    _ = drain.add_argument("--release-eta")
    _ = drain.add_argument("--zone")
    _ = drain.add_argument("target", nargs="?")
    _ = drain.add_argument("--proc-root", type=Path, default=PROC_ROOT)
    _ = drain.add_argument("--keep", type=int, action="append", default=[])
    quiet = commands.add_parser("quiet")
    _ = quiet.add_argument("--max-wait", type=float, default=600)
    release = commands.add_parser("release")
    _ = release.add_argument("--holder")
    _ = release.add_argument("--words", default="")
    _ = release.add_argument("--resume", action="store_true")
    _ = release.add_argument("target", nargs="?")
    _ = commands.add_parser("wait")
    recipient = commands.add_parser("record-recipient")
    _ = recipient.add_argument("--session-id", required=True)
    _ = recipient.add_argument("--name", required=True)
    for action in ("status", "audit"):
        audit = commands.add_parser(action)
        _ = audit.add_argument("--proc-root", type=Path, default=PROC_ROOT)
    options = parser.parse_args(arguments)
    scope = ExitStack()
    target_name = "natedev"
    try:
        action = cast(str, options.action)
        if action in {"clear", "drain", "release"}:
            try:
                target = configured_hold_target(cast(str | None, options.target))
            except (ConfigError, OSError, UnicodeError) as error:
                print(f"build_hold: {error}")
                return 2
            target_name = target.name
            if isinstance(target, SshTarget):
                scope.enter_context(ssh_hold_target(target.name))
        if action in {"clear", "drain"}:
            from scripts.lib import conf

            now = datetime.now(timezone.utc)
            limit = conf.read("mac_test").number("block_max_hours")
            if cast(str | None, options.release_eta) is None:
                print(f"build_hold: give --release-eta HH:MM --zone <IANA zone> for a {target_name} hold, "
                      + f"at most {limit:g} hours from now")
                return 2
            requested = release_request(cast(str, options.release_eta), cast(str | None, options.zone))
            assert not isinstance(requested, NoReleaseEta)
            request = DatedReleaseEta(release_instant(requested, now))
            if request.when.astimezone(timezone.utc) - now.astimezone(timezone.utc) > timedelta(hours=limit):
                print(f"build_hold: a {target_name} hold lasts at most {limit:g} hours. "
                      + "To hold longer, run the same command again before the hold ends.")
                return 2
            if action == "clear":
                from scripts.build_queue import named_machines
                from scripts.production import staff

                caller = named_machines.hold_caller(staff.initial_snapshot())
                try:
                    order = clear_order(caller, cast(str, options.words), cast(str, options.tab), cast(str, options.time),
                                        cast(str, options.zone), now)
                except ValueError as error:
                    print(f"build_hold: {error}")
                    return 2

                clear_request = (caller, order)
            else:
                clear_request = None
            identity = holder_of(cast(str | None, options.holder))
            proc_root = cast(Path, options.proc_root)
            keep: list[ProcessIdentity] = []
            for pid in cast(list[int], options.keep):
                start = process_start_time(pid, proc_root)
                if not start:
                    raise ValueError(f"--keep {pid}: no live process with a start time")
                keep.append(ProcessIdentity(pid, start))
            purpose = cast(str, options.purpose)
            if clear_request is None:
                directory = holder_directory()
                path = holder_path(directory, identity.key)
                # A renewal does not scan: a run that started during the hold must wait for the release.
                # Check the file again under the lock.
                if not (path.is_file() and start_hold(directory, identity, purpose, request, now, keep, renew_only=True)):
                    publication_bound = 0

                    def record_publication_bound() -> None:
                        nonlocal publication_bound
                        publication_bound = time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK") // 1_000_000_000

                    keep.extend(hold_enforcer().drain_identities(proc_root, identity))
                    _ = start_hold(directory, identity, purpose, request, now, keep,
                                   before_publish=record_publication_bound)
                    keep = [run for run in hold_enforcer().drain_identities(proc_root, identity)
                            if int(run.start_time) < publication_bound]
                    with release_lock():
                        # Do not restore a hold that was released during the scan.
                        if path.is_file():
                            current = read_holder(path)
                            _ = write_hold(directory, HolderIdentity(current.key, current.name), current.purpose,
                                           current.release, current.since, keep, words=current.words)
                try:
                    holder = read_holder(path)
                except FileNotFoundError:
                    print("the hold was released; drain ends", flush=True)
                    return 0
                print(f"{target_name} is draining for {holder.purpose}. Existing runs finish; new {target_name} work waits until release.",
                      flush=True)
                hold_enforcer().start()
                return hold_enforcer().wait_for_kept_runs(holder, proc_root)

            caller, order = clear_request

            def record_clear_cutoff() -> None:
                hold_enforcer().record_clear_cutoff(identity, now)

            print(start_hold(holder_directory(), identity, purpose, request, now, keep,
                             words=order, before_publish=record_clear_cutoff))
            hold_enforcer().start()
            notify_clear(caller, order, target_name)
            print_hold_audit(holder_directory(), proc_root, beginning=True)
            hold_enforcer().clear_queued_runs(proc_root)
        elif action == "quiet":
            verdict = wait_for_quiet(cast(float, options.max_wait))
            if isinstance(verdict, Busy):
                print("; ".join(verdict.reasons))
                return 1
            heaviest = heaviest_processes(verdict.processes)
            running = ", ".join(f"{reading.process.user} {reading.process.command} {reading.cpu_percent:g}%" for reading in heaviest)
            print(f"builds are quiet: no build runs. 1-minute load {os.getloadavg()[0]:g} is other work: {running or 'none visible'}")
        elif action == "release":
            given = cast(str | None, options.holder)
            resume_requested = cast(bool, options.resume)
            answer = cast(str, options.words)
            key = resume_holder(holder_directory()) if given is None and resume_requested else holder_of(given).key
            notices_only = not key or not holder_path(holder_directory(), key).is_file()
            after_release = None
            if not notices_only:
                permission = release_permission(key, answer)
                if isinstance(permission, ReleaseRefused):
                    print(f"build_hold: {permission.reason}")
                    return permission.status

                def notify_end(ended: Holder) -> None:
                    notify_release_actor(permission, target_name, ended.key, ended.since, answer)

                after_release = notify_end
            name: str | None = None
            recorded = recorded_release_holder(holder_directory(), given, resume=resume_requested)
            if isinstance(recorded, DamagedRecordSetAside):
                print("released, builds may resume.")
                return 0
            if isinstance(recorded, HolderIdentity) and not holder_path(holder_directory(), recorded.key).is_file():
                name = recorded.key
            if name is None and given is None and resume_requested:
                with release_lock() as held:
                    if notices_only and has_holder_file(holder_directory()):
                        raise ValueError(HOLDER_CHANGED)
                    cycle = read_cycle_for_change(held)
                    if not isinstance(cycle, (NoCycle, DamagedRecordSetAside)):
                        name = next((key for key, instants in cycle["holders"].items()
                                     if instants["released_at"] and holder_path(holder_directory(), key).is_file()
                                     and aware_instant(instants["since"]) == read_holder(holder_path(holder_directory(), key)).since), None)
                        if name is None:
                            holds = live_holds(cycle, holder_directory())
                            if holds:
                                raise ValueError(resume_refusal(holds))
                    elif isinstance(cycle, DamagedRecordSetAside):
                        state = read_holders(holder_directory())
                        if isinstance(state, ActiveHolders) and len(state.holders) == 1:
                            name = state.holders[0].key
            if name is None and given is None and resume_requested:
                raise ValueError("release needs --holder, or --resume for an active release")
            if name is None:
                name = held_key(holder_directory(), given)
            if not notices_only and holder_path(holder_directory(), name) != holder_path(holder_directory(), key):
                raise ValueError(HOLDER_CHANGED)
            print(release_cycle(holder_directory(), name, resume=resume_requested,
                                notices_only=notices_only, after_release=after_release))
        elif action == "wait":
            # Use the local gate's hold and caller check; recording a notice recipient permits no build.
            import importlib
            check_local_hold = cast(Callable[[], int], getattr(
                importlib.import_module('scripts.build_targets.build_targets'), "command_check_local"))
            return check_local_hold()
        elif action == "record-recipient":
            record_recipients([(cast(str, options.name), cast(str, options.session_id))])
        elif action == "audit":
            directory = holder_directory()
            state = read_holders(directory)
            if isinstance(state, ActiveHolders):
                for holder in state.holders:
                    print(holder_text(holder))
            print("\n".join(audit_lines(audit_hold(directory, cast(Path, options.proc_root)))))
        else:
            now = datetime.now(timezone.utc)
            state = read_holders(holder_directory())
            if isinstance(state, NoHolders):
                print("no build hold")
            else:
                for holder in state.holders:
                    overdue = ", overdue" if release_overdue(holder.release, now) else ""
                    print(f"{holder.name} since {holder.since.astimezone(user_zone()):%H:%M %Z}, for {holder.purpose} - release eta: {release_eta_text(holder.release)}{overdue} - {holder_state(holder, cast(Path, options.proc_root))}")
                    if line := hold_words.saved_words(holder.words):
                        print(line)
                    for run in live_kept_runs(holder, cast(Path, options.proc_root)):
                        print(f"  kept by {holder.name}: pid {run.pid}, start {run.start_time}")
                for line in ci_placement_lines(cast(Path, options.proc_root)):
                    print(line)
                try:
                    cycle = read_cycle()
                except ReleaseRecordReadError as error:
                    print(release_record_error_line(error))
                else:
                    if not isinstance(cycle, NoCycle):
                        for line in cycle_status_lines(cycle):
                            print(line)
                print_hold_audit(holder_directory(), cast(Path, options.proc_root))
            for line in pending_release_status_lines():
                print(line)
    except override_guard.SharedStateWriteRefused as error:
        print(f"build_hold: {error}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as error:
        print(f"build_hold: {error}", file=sys.stderr)
        return 1
    finally:
        scope.close()
    return 0


if __name__ == "__main__":
    # The enforcer and this CLI must use the same domain types.
    _ = sys.modules.setdefault("scripts.build_hold.build_hold", sys.modules[__name__])
    sys.exit(main(sys.argv[1:]))
