#!/usr/bin/env python3
"""Coordinate build-step use of the Mac: one claim per repository, and the Mac block."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import threading
import uuid
from typing import TYPE_CHECKING, Literal, TypeGuard, cast
from urllib.parse import quote


from scripts.build_queue import execution_identity
from scripts.build_hold.owning_session import NoOwningSession, OwningSession
from scripts.build_hold import override_guard
from scripts.mac_test import claim_state
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.mac_test.claim_state import (
    WaitClaimCheck,
    claim_worktree_path,
    recorded_worktree_matches,
    CiSwitch as CiSwitch,
    NoMacBlock as NoMacBlock,
    RecordedSession as RecordedSession,
    HolderQueue as HolderQueue,
    MessageDelivery as MessageDelivery,
    NamedShowrunner as NamedShowrunner,
    NoShowrunner as NoShowrunner,
    Showrunner as Showrunner,
    WaitingOnLocalRun as WaitingOnLocalRun,
    WaitingOnCiJob as WaitingOnCiJob,
    WaitingOnCiMacJob as WaitingOnCiMacJob,
    WaitingOnUnknownCi as WaitingOnUnknownCi,
    WaitingOn as WaitingOn,
    FreeMessageNotNeeded as FreeMessageNotNeeded,
    FreeMessageOwed as FreeMessageOwed,
    FreeMessageSent as FreeMessageSent,
    FreeMessage as FreeMessage,
    PendingMacBlock as PendingMacBlock,
    ActiveMacBlock as ActiveMacBlock,
    MacBlockState as MacBlockState,
    MacBlockEvent as MacBlockEvent,
    StateReadError as StateReadError,
    ClaimStateUnreadable as ClaimStateUnreadable,
    ClaimOwnerRecord as ClaimOwnerRecord,
    ProcessBoundClaim as ProcessBoundClaim,
    RemoteJobClaim as RemoteJobClaim,
    RunRecord as RunRecord,
    RepositoryScope as RepositoryScope,
    WholeMacScope as WholeMacScope,
    ClaimScope as ClaimScope,
    WHOLE_MAC as WHOLE_MAC,
    HeldClaim as HeldClaim,
    NoRun as NoRun,
    RunState as RunState,
    NO_RUN as NO_RUN,
    StatePaths as StatePaths,
    locked as locked,
    read_json_object as read_json_object,
    read_run as read_run,
    aware_timestamp as aware_timestamp,
    required_string as required_string,
    scopes_overlap as scopes_overlap,
    target_claim_scope as target_claim_scope,
    claim_files as claim_files,
    read_claims as read_claims,
    record_after_unlock as record_after_unlock,
    pending_hold_events as pending_hold_events,
    coordination_depth as coordination_depth,
)
from scripts.lib import conf
from scripts.buildlog import transfer_bytes
from scripts.lib.user_zone import user_zone

from scripts.message import session_send
from scripts.lib import process_start as process_identity
from scripts.build_targets import target_config
from scripts.build_targets.target_config import ConfigError
from scripts.buildlog.mac_idle_alert import MacIdleConfigError, idle_config as idle_config

if TYPE_CHECKING:
    from scripts.build_queue.placement import SubmittingSession
    from scripts.build_queue import placement
    from scripts.mac_test import eligibility, offload

MESSAGE_TIMEOUT_S = 30.0
MAC_LINUX_CLAIM_ID_PREFIX = "mac-linux-"


@dataclass(frozen=True)
class ClaimFinished:
    """The result of a claim acquisition, handoff, or retirement."""

    status: Literal[0, 13, 14]
    lines: tuple[str, ...]


@dataclass(frozen=True)
class ClaimDenied:
    """A claim attempt that ended without transferring ownership."""

    status: int
    reason: str
    to_stderr: bool = False


@dataclass(frozen=True)
class ClaimBusy:
    """A claim attempt refused by a live claim whose scope overlaps."""

    holder: RunRecord


@dataclass(frozen=True)
class ClaimHeldByCopy:
    """A claim attempt whose overlapping live claims are all copies, which give way."""

    holders: tuple[RunRecord, ...]


ClaimAttempt = ClaimFinished | ClaimDenied | ClaimBusy | ClaimHeldByCopy


@dataclass(frozen=True)
class _VerifiedMacReservation:
    """A local Mac reservation that passed the retirement checks under the provider lock."""

    path: Path
    record: ProcessBoundClaim


class _KeepOtherReservations:
    """This acquisition does not replace a local reservation."""


_KEEP_OTHER_RESERVATIONS = _KeepOtherReservations()


class NoRemoteJob:
    """A claim requested for the calling process alone."""


NO_REMOTE_JOB = NoRemoteJob()


NO_MAC_BLOCK = NoMacBlock()
NO_SHOWRUNNER = NoShowrunner()
WAITING_ON_CI_JOB = WaitingOnCiJob()
WAITING_ON_CI_MAC_JOB = WaitingOnCiMacJob()
WAITING_ON_UNKNOWN_CI = WaitingOnUnknownCi()
FREE_MESSAGE_NOT_NEEDED = FreeMessageNotNeeded()
FREE_MESSAGE_SENT = FreeMessageSent()


@dataclass(frozen=True)
class GhAnswer:
    """Text returned by a successful gh call."""

    stdout: str


@dataclass(frozen=True)
class GhFailure:
    """The useful final line from a failed gh call."""

    line: str


GhResult = GhAnswer | GhFailure


@dataclass(frozen=True)
class CiSwitchReadFailed:
    """The current CI switch value could not be read."""

    line: str


@dataclass(frozen=True)
class CiSwitchWriteUnconfirmed:
    """The request to turn off the CI switch had no confirmed result."""

    line: str


CiSwitchOffResult = (
    Literal["off_before", "off_by_this_block"]
    | CiSwitchReadFailed
    | CiSwitchWriteUnconfirmed
)


class CiIdle:
    """No queued or running CI Mac job exists."""


class CiJobNotStarted:
    """A CI run still needs its Mac job to start."""


class CiMacJobRunning:
    """A CI Mac job is running on the Mac."""


@dataclass(frozen=True)
class CiUnknown:
    """CI could not be checked."""

    line: str


CiActivity = CiIdle | CiJobNotStarted | CiMacJobRunning | CiUnknown
CI_IDLE = CiIdle()
CI_JOB_NOT_STARTED = CiJobNotStarted()
CI_MAC_JOB_RUNNING = CiMacJobRunning()


class NoProblem:
    """No diagnostic line was produced."""


@dataclass(frozen=True)
class ProblemLine:
    """A diagnostic line produced by an external call."""

    line: str


Problem = NoProblem | ProblemLine
NO_PROBLEM = NoProblem()


class NoExpiredBlockLiftFailure:
    """No expired block remains in place because its lift failed."""


@dataclass(frozen=True)
class ExpiredBlockLiftFailed:
    """An expired block remains because its CI switch could not be restored."""

    gh_error_line: str


ExpiredBlockLiftFailure = NoExpiredBlockLiftFailure | ExpiredBlockLiftFailed
NO_EXPIRED_BLOCK_LIFT_FAILURE = NoExpiredBlockLiftFailure()
BLOCK_LIFT_FAILURE_FILE = "block-lift-failure.json"


@dataclass(frozen=True)
class MacTestConfig:
    """Mac claim, block and CI settings."""

    ci_repo: str
    ci_variable: str
    ci_workflow: str
    ci_job: str
    gh_timeout_s: float
    ci_jobless_queued_minutes: float
    block_hours: float
    block_max_hours: float
    block_warn_minutes: float
    host: str = "mac"
    connect_timeout_s: float = 6.0
    claim_idle_minutes: float = 15.0
    claim_poll_seconds: float = 60.0


@dataclass(frozen=True)
class MacActive:
    """The user's Mac processes seen by the activity check."""

    count: int
    work: int


@dataclass(frozen=True)
class MacIdle:
    """The activity check found no Mac process."""


@dataclass(frozen=True)
class ActivityCheckFailed:
    """Mac activity could not be checked or its answer could not be read."""

    reason: str


MacActivity = MacActive | MacIdle | ActivityCheckFailed


@dataclass(frozen=True)
class SettleOutcome:
    """State and diagnostics after one complete settlement pass."""

    claims: tuple[HeldClaim, ...]
    block: MacBlockState
    expired_block_lift_failure: ExpiredBlockLiftFailure
    ci_problem: Problem
    waiting_problem: Problem


@dataclass(frozen=True)
class ValidBlockDuration:
    """A finite block duration accepted by the configured limit."""

    hours: float


class InvalidBlockDuration:
    """A block duration outside the configured limit."""


BlockDuration = ValidBlockDuration | InvalidBlockDuration
INVALID_BLOCK_DURATION = InvalidBlockDuration()
FreeNowAnswer = Literal["free", "off", "backoff", "blocked", "busy", "state", "bad"]


@dataclass(frozen=True)
class UnassignedClaim:
    """A manual claim uses the provider's existing scope selection."""


UNASSIGNED_CLAIM = UnassignedClaim()



class CliArguments(argparse.Namespace):
    """Arguments accepted across the mac-test subcommands."""

    def __init__(self) -> None:
        super().__init__()
        self.command: str = ""
        self.pid: int = 0
        self.what: str = ""
        self.worktree: str = ""
        self.wait: float = 0.0
        self.remote: str | NoRemoteJob = NO_REMOTE_JOB
        self.holder: str = ""
        self.reason: str = ""
        self.hours: str = ""
        self.showrunner: str = ""
        self.settings: str = ""
        self.deadline_monotonic: float | None = None
        self.repo_root: str = ""
        self.copy: bool = False
        self.target: str = ""
        self.leased_slots: list[int] = []
        self.assignment_file: str = ""
        self.assignment: str = ""
        self.mac_repository: str = ""
        self.from_pid: int = 0
        self.retire_wait: str = ""
        self.package: str = ""
        self.verb: eligibility.MacVerb = "nextest"
        self.claim_id: str = ""
        self.episode: str = ""
        self.attempt: str = ""
        self.identity: bool = False
        self.session: SubmittingSession | claim_state.CallingSession = claim_state.CALLING_SESSION
        self.asking: AskingSession | NoAskingSession = NO_ASKING_SESSION


def state_paths(target: str = "") -> StatePaths:
    from scripts.mac_test import eligibility

    if target == eligibility.MAC_LINUX_TARGET:
        guest = eligibility.configured_ssh_target(target)
        return StatePaths(eligibility.ssh_target_state_directory(target), target,
                          registry_selected=True, platform=guest.platform)
    return claim_state.state_paths(target)


def config_path(target: str = "") -> Path:
    from scripts.mac_test import eligibility

    return eligibility.configured_ssh_target(target).settings if target else conf.path("mac_test")


def read_config(target: str = "") -> MacTestConfig:
    from scripts.mac_test import eligibility

    settings = config_path(target)
    config = conf.read(settings)
    values = config.values()
    platform = eligibility.configured_ssh_target(target).platform if target else "macos"
    if platform == "macos":
        _ = idle_config(config)
    if "ci_repo" not in values:
        ci_repo = config.text("ci_repo")
    else:
        ci_repo = values["ci_repo"]
    if platform == "linux" and ci_repo:
        raise StateReadError(f"{settings}: ci_repo must be empty for a Linux target")
    ci_fields = {key: config.text(key) if ci_repo else values.get(key, "")
                 for key in ("ci_variable", "ci_workflow", "ci_job")}

    return MacTestConfig(
        ci_repo=ci_repo,
        ci_variable=ci_fields["ci_variable"],
        ci_workflow=ci_fields["ci_workflow"],
        ci_job=ci_fields["ci_job"],
        gh_timeout_s=config.number("gh_timeout_s"),
        ci_jobless_queued_minutes=config.number("ci_jobless_queued_minutes") if ci_repo else 0.0,
        block_hours=config.number("block_hours"),
        block_max_hours=config.number("block_max_hours"),
        block_warn_minutes=config.number("block_warn_minutes"),
        host=config.text("host"),
        connect_timeout_s=config.number("connect_timeout_s"),
        claim_idle_minutes=config.number("claim_idle_minutes"),
        claim_poll_seconds=config.number("claim_poll_seconds"),
    )


@contextmanager
def lock_if_available(path: Path) -> Generator[bool, None, None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def holder_name(key: str) -> str:
    """Show the current staff name when the fixed holder key resolves."""
    from scripts.production import staff

    try:
        member = staff.initial_snapshot().by_id(staff.StaffId(key))
    except staff.StaffUnreadable:
        return key
    return member.name if member is not None else key


def decoded_delivery(session: object, holder: str, path: Path) -> MessageDelivery:
    if session is None:
        return HolderQueue(holder)
    if not isinstance(session, str):
        raise StateReadError(f"{path} has an invalid block record")
    return RecordedSession(session, holder)


def decoded_showrunner(showrunner: object, path: Path) -> Showrunner:
    if showrunner is None:
        return NO_SHOWRUNNER
    if not isinstance(showrunner, str):
        raise StateReadError(f"{path} has an invalid block record")
    return NamedShowrunner(showrunner)


def decoded_ci(value: object, path: Path) -> CiSwitch:
    if value not in (
        "off_by_this_block",
        "off_before",
        "not_configured",
        "still_on",
        "off_unconfirmed",
    ):
        raise StateReadError(f"{path} has an invalid block record")
    return value


def decode_waiting(value: object, path: Path) -> WaitingOn:
    if not isinstance(value, dict):
        raise StateReadError(f"{path} has an invalid block record")
    item = cast(dict[str, object], value)
    kind = item.get("kind")
    if kind == "local_run" and set(item) == {"kind", "what"}:
        what = item.get("what")
        if isinstance(what, str):
            return WaitingOnLocalRun(what)
    if kind == "ci_job" and set(item) == {"kind"}:
        return WAITING_ON_CI_JOB
    if kind == "ci_mac_job" and set(item) == {"kind"}:
        return WAITING_ON_CI_MAC_JOB
    if kind == "ci_unknown" and set(item) == {"kind"}:
        return WAITING_ON_UNKNOWN_CI
    raise StateReadError(f"{path} has an invalid block record")


def decode_free_message(value: object, path: Path) -> FreeMessage:
    if not isinstance(value, dict):
        raise StateReadError(f"{path} has an invalid block record")
    item = cast(dict[str, object], value)
    kind = item.get("kind")
    if kind == "not_needed" and set(item) == {"kind"}:
        return FREE_MESSAGE_NOT_NEEDED
    if kind == "sent" and set(item) == {"kind"}:
        return FREE_MESSAGE_SENT
    if kind == "owed" and set(item) == {"kind", "what", "ended"}:
        what = item.get("what")
        if isinstance(what, str):
            return FreeMessageOwed(what, aware_timestamp(item.get("ended"), path, "ended"))
    raise StateReadError(f"{path} has an invalid block record")


def decode_legacy_block(values: dict[str, object], path: Path) -> MacBlockState:
    required = {"holder", "session", "for", "since", "state"}
    if set(values) != required:
        raise StateReadError(f"{path} has an invalid block record")
    holder = required_string(values, "holder", path)
    reason = required_string(values, "for", path)
    since = aware_timestamp(values.get("since"), path, "since")
    delivery = decoded_delivery(values.get("session"), holder, path)
    state = values.get("state")
    if state == "pending":
        return PendingMacBlock(
            holder, reason, since, since + timedelta(hours=48), delivery,
            NO_SHOWRUNNER, "still_on", WaitingOnLocalRun("a test"),
        )
    if state == "active":
        return ActiveMacBlock(
            holder, reason, since, since + timedelta(hours=48), delivery,
            NO_SHOWRUNNER, "still_on", FREE_MESSAGE_NOT_NEEDED,
        )
    raise StateReadError(f"{path} has an invalid block record")


def read_block(path: Path) -> MacBlockState:
    values = read_json_object(path)
    if values is None:
        return NO_MAC_BLOCK
    if "version" not in values:
        return decode_legacy_block(values, path)
    state = values.get("state")
    common_keys = {
        "version", "holder", "session", "showrunner", "for", "since",
        "expires", "state", "ci",
    }
    expected_keys = common_keys | ({"waiting_on"} if state == "pending" else {"free_message"})
    if values.get("version") != 2 or set(values) != expected_keys:
        raise StateReadError(f"{path} has an invalid block record")
    holder = required_string(values, "holder", path)
    reason = required_string(values, "for", path)
    since = aware_timestamp(values.get("since"), path, "since")
    expires = aware_timestamp(values.get("expires"), path, "expires")
    delivery = decoded_delivery(values.get("session"), holder, path)
    showrunner = decoded_showrunner(values.get("showrunner"), path)
    ci = decoded_ci(values.get("ci"), path)
    if state == "pending":
        return PendingMacBlock(
            holder, reason, since, expires, delivery, showrunner, ci,
            decode_waiting(values.get("waiting_on"), path),
        )
    if state == "active":
        return ActiveMacBlock(
            holder, reason, since, expires, delivery, showrunner, ci,
            decode_free_message(values.get("free_message"), path),
        )
    raise StateReadError(f"{path} has an invalid block record")


def read_claim_block(paths: StatePaths) -> MacBlockState:
    """Read the block that refuses new claims until its record is removed."""
    return read_block(paths.block)


@dataclass(frozen=True)
class OffOnPurpose:
    """The user turned the machine off. No watcher sends an outage push for it."""

    reason: str


@dataclass(frozen=True)
class MachineInUse:
    """No block or setting turns the machine off, so an outage push goes to the user."""


MACHINE_IN_USE = MachineInUse()


@dataclass(frozen=True)
class AskingSession:
    """The session that asks. A Mac block that it holds does not turn the Mac off for it."""

    name: str


class NoAskingSession:
    """No session asks, so every Mac block counts."""


NO_ASKING_SESSION = NoAskingSession()


def machine_off_on_purpose(target: str, asking_session: AskingSession | NoAskingSession = NO_ASKING_SESSION
                           ) -> OffOnPurpose | MachineInUse:
    """The one rule for every machine notice and outage push: the user turned the named target off.

    Each target reads enabled.<target>=off. The local target also reads the /build:hold holds in force. An SSH
    target also reads the block in its own state folder and one switch in its settings file: offload=off for a
    macOS target, and enabled=off for another target. Hana and the cloud gate keep their enabled key in their
    settings files. A Hana GPU target also reads hana_gpu_route_enabled=off. A block is a lease that a showrunner
    gives to one session, so it does not count when its holder asks. An unreadable record or setting proves
    nothing, so the target counts as in use and a real outage still sends its notice.
    """
    enabled = f"enabled.{target}"
    try:
        # The gate refuses an unknown guest, but a missing key here counts as in use: an alert must not hide an outage.
        if not conf.read("build_targets").value(enabled, conf.on_off, default=True, recover_invalid=False):
            return OffOnPurpose(f"{enabled}=off")
    except ConfigError:
        pass
    try:
        configured = target_config.configured_ssh_target(target)
    except ConfigError:
        # The local target has no block and no settings switch. A hold in force turns it off.
        return local_hold(target)
    try:
        block = read_claim_block(StatePaths(target_config.ssh_target_state_directory(target), target))
        if not isinstance(block, NoMacBlock) and asking_session != AskingSession(block.holder):
            return OffOnPurpose(f"{block.holder} blocks it: {block.reason}")
    except StateReadError:
        pass
    switch = "offload" if target_config.uses_legacy_mac_layout(configured.platform) else "enabled"
    try:
        # A missing key reads the committed file, as the router does. A bad value counts as in use.
        if not conf.read(configured.settings).value(switch, conf.on_off, recover_invalid=False):
            return OffOnPurpose(f"{switch}=off")
    except ConfigError:
        pass
    return gpu_route_off(configured)


def local_hold(target: str) -> OffOnPurpose | MachineInUse:
    """A /build:hold hold in force turns the local target off. An unreadable hold state counts as in use."""
    from scripts.build_hold import build_hold

    try:
        if not any(isinstance(found, target_config.LocalTarget) for found in target_config.read_targets(
                selected=target, purpose=target_config.RegistryRead.PLACEMENT)):
            return MACHINE_IN_USE
        holds = build_hold.natedev_holds(build_hold.holder_directory())
    except (ConfigError, OSError, UnicodeError, ValueError):
        return MACHINE_IN_USE
    if not holds.in_force:
        return MACHINE_IN_USE
    return OffOnPurpose("; ".join(f"{holder.name} holds it: {holder.purpose}" for holder in holds.in_force))


def gpu_route_off(configured: target_config.SshTarget) -> OffOnPurpose | MachineInUse:
    """The GPU route has its own switch, hana_gpu_route_enabled. Only "off" counts; another value is a setup fault."""
    from scripts.aws_target import hana_placement
    from scripts.build_targets.execution_transport import HanaGpuNextestTransport

    switch = "hana_gpu_route_enabled"
    try:
        transport = hana_placement.read_execution_transport(configured)
        if (isinstance(transport, HanaGpuNextestTransport)
                and conf.read(transport.settings).value(switch, str, default="", recover_invalid=False) == "off"):
            return OffOnPurpose(f"{switch}=off")
    except (ConfigError, OSError, ValueError):
        pass
    return MACHINE_IN_USE


def blocking_claim_block(paths: StatePaths, session: SubmittingSession) -> MacBlockState:
    """Return the block that prevents this session from starting new work."""
    block = read_claim_block(paths)
    if isinstance(block, NoMacBlock) or block_belongs_to(block, session):
        return NO_MAC_BLOCK
    return block


def lift_expired_claim_block(
    paths: StatePaths, session: SubmittingSession, block: PendingMacBlock | ActiveMacBlock,
) -> MacBlockState:
    if utc_now() < block.expires:
        return block
    with locked(paths.control_lock):
        current = blocking_claim_block(paths, session)
        if isinstance(current, NoMacBlock) or utc_now() < current.expires:
            return current
        if isinstance(read_block_lift_failure(paths, current), ExpiredBlockLiftFailed):
            return current
        target = paths.target if paths.registry_selected else ""
        return expire_block(paths, read_config(target), (), current).block


def blocked_claim(block: PendingMacBlock | ActiveMacBlock) -> ClaimDenied:
    return ClaimDenied(10, f"blocked by {holder_name(block.holder)}: {block.reason}")


def unreadable_claim(path: Path) -> ClaimDenied:
    return ClaimDenied(12, f"state unreadable: {path}")


def timestamp(value: datetime) -> str:
    return value.isoformat()


def block_record(block: PendingMacBlock | ActiveMacBlock) -> dict[str, object]:
    record: dict[str, object] = {
        "version": 2,
        "holder": block.holder,
        "for": block.reason,
        "since": timestamp(block.since),
        "expires": timestamp(block.expires),
        "session": block.delivery.name if isinstance(block.delivery, RecordedSession) else None,
        "showrunner": block.showrunner.name if isinstance(block.showrunner, NamedShowrunner) else None,
        "state": "pending" if isinstance(block, PendingMacBlock) else "active",
        "ci": block.ci,
    }
    if isinstance(block, PendingMacBlock):
        waiting = block.waiting_on
        if isinstance(waiting, WaitingOnLocalRun):
            record["waiting_on"] = {"kind": "local_run", "what": waiting.what}
        elif isinstance(waiting, WaitingOnCiJob):
            record["waiting_on"] = {"kind": "ci_job"}
        elif isinstance(waiting, WaitingOnCiMacJob):
            record["waiting_on"] = {"kind": "ci_mac_job"}
        else:
            record["waiting_on"] = {"kind": "ci_unknown"}
    else:
        message = block.free_message
        if isinstance(message, FreeMessageOwed):
            record["free_message"] = {
                "kind": "owed", "what": message.what, "ended": timestamp(message.ended),
            }
        elif isinstance(message, FreeMessageSent):
            record["free_message"] = {"kind": "sent"}
        else:
            record["free_message"] = {"kind": "not_needed"}
    return record


def write_json(path: Path, record: RunRecord | dict[str, object]) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", delete=False,
        ) as output:
            temporary_path = Path(output.name)
            json.dump(record, output, separators=(",", ":"))
            _ = output.write("\n")
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def write_block(path: Path, block: PendingMacBlock | ActiveMacBlock) -> None:
    write_json(path, block_record(block))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def start_hold_recorder(event: MacBlockEvent) -> None:
    command = [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).resolve().parent.parent / "buildlog" / "record.py"),
               "hold-event", event.kind, event.target, timestamp(event.block.since), event.block.holder, event.block.reason,
               timestamp(event.at.astimezone(timezone.utc)), timestamp(event.block.expires)]
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except OSError:
        return
    threading.Thread(target=process.wait, name="hold-event-recorder", daemon=True).start()


def record_hold_event(
    event: Literal["began", "ended"], block: PendingMacBlock | ActiveMacBlock,
    at: datetime, target: str = "mac",
) -> None:
    record = MacBlockEvent(event, block, at, target)
    if coordination_depth.get():
        _ = pending_hold_events.set((*pending_hold_events.get(), record))
    else:
        start_hold_recorder(record)


def local_time(instant: str, include_zone: bool = True) -> str:
    format_string = "%H:%M %Z" if include_zone else "%H:%M"
    return datetime.fromisoformat(instant).astimezone(user_zone()).strftime(format_string)


def block_time(instant: datetime) -> str:
    return instant.astimezone(user_zone()).strftime("%a %H:%M %Z")


def message_time(instant: datetime) -> str:
    return instant.astimezone(user_zone()).strftime("%H:%M %Z")


def run_is_live(run: RunRecord) -> bool:
    if "remote_host" in run:
        return True
    return ("wait_released" not in run
            and process_identity.process_start(run["pid"]) == process_identity.Started(run["proc_start"]))


def claim_owner(run: RunRecord) -> tuple[claim_state.ClaimIdentity, int, str, str]:
    """The fields that name a claim's owner; the claim watcher changes none of them."""
    return claim_state.claim_identity(run), run["pid"], run["proc_start"], run["since"]


def run_is_kept(run: RunRecord) -> TypeGuard[RemoteJobClaim]:
    return "remote_host" in run and ("replaced_reservation" in run
        or process_identity.process_start(run["pid"]) != process_identity.Started(run["proc_start"]))


def recoverable_kept_claim(run: RunRecord) -> TypeGuard[RemoteJobClaim]:
    """Require proof that the saved owner of the remote claim ended."""
    return "remote_host" in run and "replaced_reservation" not in run and claim_state.claim_owner_ended(run)


def run_holds_work(run: RunRecord) -> bool:
    """Report running work without counting claims kept for cleanup."""
    return run_is_live(run) and not run_is_kept(run)


def copy_gives_way(run: RunRecord) -> bool:
    """A live test copy whose process still runs, so a new step can stop it.

    A kept copy claim holds leftovers like any other kept claim and never gives way.
    """
    return ("replaced_reservation" not in run and "wait_released" not in run and run.get("copy") is True
            and process_identity.process_start(run["pid"]) == process_identity.Started(run["proc_start"]))


def claim_scope(worktree: str) -> ClaimScope:
    """The repository a claim covers: the one its worktree is in, else the whole Mac."""
    from scripts.mac_test import eligibility

    repository = eligibility.repository_identity(Path(worktree))
    if isinstance(repository, eligibility.KnownRepository):
        return RepositoryScope(repository.name, repository.key)
    return WHOLE_MAC


def claim_path(paths: StatePaths, scope: ClaimScope) -> Path:
    from scripts.mac_test import eligibility

    if isinstance(scope, RepositoryScope):
        if paths.platform == "macos" and scope.key:
            return paths.claims / f"{claim_state.mac_claim_stem(scope.key, scope.slot)}.json"
        key = (eligibility.KnownRepository(scope.name, scope.key).path_key
               if paths.platform == "linux" and scope.key else quote(scope.name, safe=""))
        if not scope.slot:
            return paths.claims / f"{key}.json"
        # Quoting encodes ! in repository names and keys.
        suffix = f"!{scope.slot}" if paths.platform == "macos" else f".slot-{scope.slot}"
        return paths.claims / f"{key}{suffix}.json"
    return paths.run


def claim_scope_matches(paths: StatePaths, claim: HeldClaim, scope: ClaimScope) -> bool:
    """Match a claim for handoff or cleanup."""
    if paths.platform == "linux":
        return scopes_overlap(claim.scope, scope)
    if isinstance(claim.scope, RepositoryScope) and isinstance(scope, RepositoryScope):
        return bool(scope.key) and claim_state.mac_claim_key(claim.scope.key) == claim_state.mac_claim_key(scope.key)
    return isinstance(scope, WholeMacScope) and claim.path == paths.run and claim.scope == scope


def cleanup_claim_matches(paths: StatePaths, claim: HeldClaim, scope: ClaimScope) -> bool:
    """Match a cleanup scope, including a keyless Mac claim from any repository."""
    return claim_state.cleanup_scope_is_known(paths, claim) and (
        claim_scope_matches(paths, claim, scope) or (paths.platform == "macos" and not claim.record.get("repo_key")))


def wait_claim_matches(paths: StatePaths, claim: HeldClaim, scope: ClaimScope, worktree: Path) -> bool:
    """Match a reservation before verifying its exact owner."""
    if claim.record.get("cleanup_pending"):
        if not claim_state.cleanup_scope_is_known(paths, claim):
            return False
        if paths.platform == "macos" and cleanup_claim_matches(paths, claim, scope):
            return True
    if claim_scope_matches(paths, claim, scope):
        return True
    if paths.platform != "macos" or not isinstance(claim.scope, WholeMacScope):
        return False
    saved_worktree = claim.record["worktree"]
    if Path(saved_worktree).is_absolute():
        return recorded_worktree_matches(saved_worktree, worktree)
    # Older remote claims can have only a repository file name and a relative path.
    return ("remote_host" in claim.record and isinstance(scope, RepositoryScope)
            and claim.path.name == f"{quote(scope.name, safe='')}.json"
            and claim.record.get("repo_name", scope.name) == scope.name)


def claim_blocks_scope(paths: StatePaths, claim: HeldClaim, scope: ClaimScope) -> bool:
    """Match a claim by scope or by the native mirror it holds."""
    return scopes_overlap(claim.scope, scope, mac=paths.platform == "macos") or (
        paths.platform == "macos" and isinstance(claim.scope, RepositoryScope) and not claim.scope.slot
        and isinstance(scope, RepositoryScope) and scope.name == claim.scope.name)


def slot_capacity(paths: StatePaths, scope: ClaimScope, *,
                  configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT) -> int:
    if isinstance(scope, WholeMacScope):
        return 1
    if paths.platform == "macos":
        from scripts.lib.build_slots import configured_maximum

        hosts = conf.read_or_repository("machines").words("mac.hosts")
        if not hosts:
            raise ConfigError("machines.conf: mac.hosts needs a host name")
        if scope.key.startswith("git-dir:"):
            repository = Path(scope.key.removeprefix("git-dir:")).parent.name
        else:
            repository = scope.key.rsplit("/", 1)[-1] or scope.name
        if repository == ".claude":
            repository = "claude_commands"
        maximum = configured_maximum(conf.read_or_repository("build_folders"), hosts[0], repository)
        if maximum < 1:
            raise ConfigError(f"build_folders.conf: {repository} on {hosts[0]} needs a positive slot limit")
        return maximum
    settings = conf.read(config_path(paths.target)) if isinstance(configuration, conf.UseConfiguredValue) else configuration
    missing = (target_config.MissingSlotCapacity.REQUIRE_CONFIGURED if scope.key
               else target_config.MissingSlotCapacity.SINGLE_SLOT)
    return target_config.slot_capacity(settings, scope.name, missing=missing)


class MacClaimKind(Enum):
    MIRROR = "mirror"
    GUEST = "guest"


def claim_kind(record: RunRecord) -> MacClaimKind:
    """Read the claim kind from the claim id. Only a mac-linux guest claim id has the guest prefix."""
    return MacClaimKind.GUEST if record["claim_id"].startswith(MAC_LINUX_CLAIM_ID_PREFIX) else MacClaimKind.MIRROR


@dataclass(frozen=True)
class MacClaimSlotsBusy:
    holders: tuple[HeldClaim, ...]


def mac_claim_slot(paths: StatePaths, scope: RepositoryScope, claims: tuple[HeldClaim, ...], capacity: int,
                   *, kind: MacClaimKind, mirror_name: str = "") -> RepositoryScope | MacClaimSlotsBusy:
    """Select a claim file within the shared repository limit."""
    repository = RepositoryScope(scope.name, scope.key)
    overlapping = tuple(claim for claim in claims if scopes_overlap(claim.scope, repository, mac=True))
    whole_mac = tuple(claim for claim in overlapping if isinstance(claim.scope, WholeMacScope))
    if whole_mac:
        return MacClaimSlotsBusy(whole_mac)
    if kind is MacClaimKind.MIRROR:
        mirror_holders = tuple(claim for claim in claims
                               if not claim.record.get("slot") and isinstance(claim.scope, RepositoryScope)
                               and claim.scope.name == (mirror_name or scope.name))
        if mirror_holders:
            return MacClaimSlotsBusy(mirror_holders)
    # The native runner uses one mirror and the unnumbered claim file.
    numbers = (0,) if kind is MacClaimKind.MIRROR else range(capacity, 0, -1)
    has_capacity = len(overlapping) < capacity
    if kind is MacClaimKind.GUEST and not has_capacity:
        return MacClaimSlotsBusy(overlapping)
    occupied_paths = {claim.path: claim for claim in claims}
    occupied_slots = {claim.scope.slot: claim for claim in overlapping if isinstance(claim.scope, RepositoryScope)}
    holders: list[HeldClaim] = []
    for number in numbers:
        candidate = RepositoryScope(scope.name, scope.key, number)
        holder = occupied_paths.get(claim_path(paths, candidate)) or occupied_slots.get(number)
        if holder is not None:
            holders.append(holder)
        elif has_capacity:
            return candidate
    return MacClaimSlotsBusy(tuple(holders) or overlapping)


def affinity_path(paths: StatePaths, scope: RepositoryScope) -> Path:
    from scripts.mac_test import eligibility

    return paths.affinity / f"{eligibility.KnownRepository(scope.name, scope.key).path_key}.json"


def preferred_slots(paths: StatePaths, scope: RepositoryScope, worktree: str, capacity: int) -> tuple[int, ...]:
    affinity = read_json_object(affinity_path(paths, scope)) or {}
    if any(type(slot) is not int or slot < 1 for slot in affinity.values()):
        raise StateReadError("invalid repository slot affinity")
    preferred = affinity.get(str(claim_worktree_path(worktree)))
    slots = tuple(range(1, capacity + 1))
    return (cast(int, preferred), *(slot for slot in slots if slot != preferred)) if preferred in slots else slots


def remember_slot(paths: StatePaths, scope: RepositoryScope, record: RunRecord) -> None:
    path = affinity_path(paths, scope)
    affinity = {str(claim_worktree_path(worktree)): slot for worktree, slot in (read_json_object(path) or {}).items()
                if Path(worktree).is_absolute() and Path(worktree).exists()}
    affinity[str(claim_worktree_path(record["worktree"]))] = scope.slot
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, affinity)


def live_claims(paths: StatePaths) -> tuple[HeldClaim, ...]:
    """Read every claim and remove each one whose owner has ended."""
    claims, retained = claim_state.sweep_mac_replacements(paths, read_claims(paths))
    live: list[HeldClaim] = []
    for claim in claims:
        if claim.path in retained or run_is_live(claim.record):
            live.append(claim)
        elif claim_state.claim_pending_start(paths, claim.path, claim.record).exists():
            release = CliArguments()
            release.pid, release.target = claim.record["pid"], paths.target
            release.claim_id = claim.record["claim_id"]
            release.episode, release.attempt = claim.record["episode"], claim.record["attempt"]
            if command_release(release, paths, provider_lock_held=True) != 0:
                live.append(claim)
        else:
            if "wait_released" in claim.record:
                proof = claim_state.retired_mac_reservation_path(paths, claim_state.claim_identity(claim.record))
                proof.unlink(missing_ok=True)
            claim.path.unlink(missing_ok=True)
    claim_state.sweep_wait_locations(paths, {claim.path for claim in live})
    return tuple(live)


def message_script(environment_name: str, file_name: str) -> Path:
    configured = os.environ.get(environment_name)
    if configured is not None:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parent.parent / "message" / file_name


def message_timeout_s() -> float:
    try:
        timeout = float(
            os.environ.get("MAC_TEST_MESSAGE_TIMEOUT_S", str(MESSAGE_TIMEOUT_S))
        )
    except ValueError:
        return MESSAGE_TIMEOUT_S
    return (
        timeout
        if math.isfinite(timeout) and timeout > 0
        else MESSAGE_TIMEOUT_S
    )


def delivery_target(delivery: MessageDelivery) -> str:
    from scripts.production import staff

    key = delivery.name if isinstance(delivery, HolderQueue) else delivery.holder
    member = staff.initial_snapshot().by_id(staff.StaffId(key))
    if member is not None:
        return member.id
    if isinstance(delivery, HolderQueue):
        return delivery.name
    sessions_script = message_script("MAC_TEST_SESSIONS", "sessions.py")
    try:
        result = subprocess.run(
            [
                str(Path(__file__).resolve().parents[1] / "lib/py"),
                str(sessions_script),
                "socket",
                f"session:{delivery.name}",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=message_timeout_s(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return delivery.holder
    socket = result.stdout.strip()
    if result.returncode == 0 and socket:
        return f"uds:{socket}"
    return delivery.holder


def send_message(
    target: str,
    summary: str,
    key: str,
    repeat_minutes: float,
    text: str,
) -> bool:
    send_script = Path(os.environ.get("MAC_TEST_SEND", str(session_send.SEND_SCRIPT))).expanduser()
    try:
        result = subprocess.run(
            session_send.send_argv("--to", target, "--from", "mac-test", "--summary", summary,
                                   "--key", key, "--repeat-minutes", f"{repeat_minutes:g}",
                                   "--text", text, send_script=send_script),
            capture_output=True,
            text=True,
            check=False,
            timeout=message_timeout_s(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode in (0, 1)


def run_gh(config: MacTestConfig, *arguments: str) -> GhResult:
    try:
        result = subprocess.run(
            ["gh", *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=config.gh_timeout_s,
        )
    except subprocess.TimeoutExpired:
        return GhFailure(f"gh timed out after {config.gh_timeout_s:g} s")
    except OSError as error:
        return GhFailure(str(error))
    if result.returncode == 0:
        return GhAnswer(result.stdout)
    printed = [
        line
        for line in (*result.stdout.splitlines(), *result.stderr.splitlines())
        if line.strip()
    ]
    return GhFailure(printed[-1] if printed else f"gh exited {result.returncode}")


def json_items(answer: GhAnswer) -> list[object] | GhFailure:
    try:
        decoded = cast(object, json.loads(answer.stdout))
    except json.JSONDecodeError:
        return GhFailure("gh returned invalid JSON")
    if not isinstance(decoded, list):
        return GhFailure("gh returned invalid JSON")
    return cast(list[object], decoded)


def jobs_for_run(config: MacTestConfig, database_id: int) -> list[object] | GhFailure:
    answer = run_gh(
        config,
        "run",
        "view",
        str(database_id),
        "--repo",
        config.ci_repo,
        "--json",
        "jobs",
    )
    if isinstance(answer, GhFailure):
        return answer
    try:
        decoded = cast(object, json.loads(answer.stdout))
    except json.JSONDecodeError:
        return GhFailure("gh returned invalid JSON")
    if not isinstance(decoded, dict):
        return GhFailure("gh returned invalid JSON")
    jobs = cast(dict[str, object], decoded).get("jobs")
    if not isinstance(jobs, list):
        return GhFailure("gh returned invalid JSON")
    return cast(list[object], jobs)


@dataclass(frozen=True)
class CiRun:
    """A CI run that can still need the Mac."""

    status: Literal["queued", "in_progress"]
    created_at: datetime


def ci_activity(config: MacTestConfig) -> CiActivity:
    runs: dict[int, CiRun] = {}
    now = utc_now()
    for status in ("queued", "in_progress"):
        answer = run_gh(
            config,
            "run",
            "list",
            "--repo",
            config.ci_repo,
            "--workflow",
            config.ci_workflow,
            "--status",
            status,
            "--json",
            "databaseId,createdAt",
        )
        if isinstance(answer, GhFailure):
            return CiUnknown(answer.line)
        items = json_items(answer)
        if isinstance(items, GhFailure):
            return CiUnknown(items.line)
        for item in items:
            if not isinstance(item, dict):
                return CiUnknown("gh returned invalid JSON")
            run = cast(dict[str, object], item)
            database_id = run.get("databaseId")
            created = run.get("createdAt")
            if type(database_id) is not int or not isinstance(created, str):
                return CiUnknown("gh returned invalid JSON")
            try:
                created_at = datetime.fromisoformat(created)
            except ValueError:
                return CiUnknown("gh returned invalid JSON")
            if created_at.tzinfo is None:
                return CiUnknown("gh returned invalid JSON")
            runs[database_id] = CiRun(status, created_at)
    activity: CiIdle | CiJobNotStarted = CI_IDLE
    for database_id, run in runs.items():
        jobs = jobs_for_run(config, database_id)
        if isinstance(jobs, GhFailure):
            return CiUnknown(jobs.line)
        if (run.status == "queued" and not jobs
                and now - run.created_at > timedelta(minutes=config.ci_jobless_queued_minutes)):
            continue
        mac_job_completed = False
        for raw_job in jobs:
            if not isinstance(raw_job, dict):
                return CiUnknown("gh returned invalid JSON")
            job = cast(dict[str, object], raw_job)
            if job.get("name") != config.ci_job:
                continue
            if job.get("status") == "in_progress":
                return CI_MAC_JOB_RUNNING
            if job.get("status") != "completed":
                activity = CI_JOB_NOT_STARTED
            else:
                mac_job_completed = True
        if not mac_job_completed:
            activity = CI_JOB_NOT_STARTED
    return activity


def switch_ci_off(config: MacTestConfig) -> CiSwitchOffResult:
    current = run_gh(
        config,
        "variable",
        "get",
        config.ci_variable,
        "--repo",
        config.ci_repo,
    )
    if isinstance(current, GhFailure):
        return CiSwitchReadFailed(current.line)
    if current.stdout.strip() != "true":
        return "off_before"
    changed = run_gh(
        config,
        "variable",
        "set",
        config.ci_variable,
        "--body",
        "false",
        "--repo",
        config.ci_repo,
    )
    if isinstance(changed, GhFailure):
        return CiSwitchWriteUnconfirmed(changed.line)
    return "off_by_this_block"


def switch_ci_back(config: MacTestConfig) -> GhResult:
    return run_gh(
        config,
        "variable",
        "set",
        config.ci_variable,
        "--body",
        "true",
        "--repo",
        config.ci_repo,
    )


def ci_needs_restore(ci: CiSwitch) -> bool:
    # An unanswered write may have worked. Restoring can also undo a later manual switch-off.
    return ci in ("off_by_this_block", "off_unconfirmed")


def ci_may_still_be_on(ci: CiSwitch) -> bool:
    return ci in ("still_on", "off_unconfirmed")


def replace_ci(
    block: PendingMacBlock | ActiveMacBlock,
    ci: CiSwitch,
) -> PendingMacBlock | ActiveMacBlock:
    if isinstance(block, PendingMacBlock):
        return PendingMacBlock(
            block.holder,
            block.reason,
            block.since,
            block.expires,
            block.delivery,
            block.showrunner,
            ci,
            block.waiting_on,
        )
    return ActiveMacBlock(
        block.holder,
        block.reason,
        block.since,
        block.expires,
        block.delivery,
        block.showrunner,
        ci,
        block.free_message,
    )


def send_target_free(block: ActiveMacBlock, owed: FreeMessageOwed, target: str) -> bool:
    label = "the Mac" if target == "mac" else target
    text = (
        f"Message from mac-test: {label} is free. {owed.what} ended at "
        + f"{message_time(owed.ended)}; your block ({block.reason}) is active, and "
        + "nothing is built or tested there until you run unblock."
    )
    return send_message(
        delivery_target(block.delivery),
        f"{'Mac' if target == 'mac' else target} is free",
        f"{target}-free-{timestamp(block.since)}",
        1440,
        text,
    )


@dataclass(frozen=True)
class CiRunForReport:
    """A candidate run's check suite and branch details for the skipped-job report."""

    check_suite_id: str
    branch: str
    sha: str


def skipped_mac_suites(config: MacTestConfig, suite_ids: list[str]) -> set[str] | GhFailure:
    if not suite_ids:
        return set()
    unique_ids = list(dict.fromkeys(suite_ids))
    # Each nodes field reads at most 100 IDs; both fields share one request.
    batches = [unique_ids[start:start + 100] for start in range(0, len(unique_ids), 100)]
    fields = [
        f"batch{index}: nodes(ids: {json.dumps(batch)}) {{ ... on CheckSuite {{ "
        + "id checkRuns(first: 1, filterBy: {checkName: $job, conclusions: [SKIPPED]}) "
        + "{ totalCount } } }"
        for index, batch in enumerate(batches)
    ]
    answer = run_gh(config, "api", "graphql", "-f", "query=query($job: String!) { "
                    + " ".join(fields) + " }", "-f", f"job={config.ci_job}")
    if isinstance(answer, GhFailure):
        return answer
    try:
        decoded = cast(object, json.loads(answer.stdout))
    except json.JSONDecodeError:
        return GhFailure("gh returned invalid JSON")
    if not isinstance(decoded, dict):
        return GhFailure("gh returned invalid JSON")
    response = cast(dict[str, object], decoded)
    data = response.get("data")
    if response.get("errors") or not isinstance(data, dict):
        return GhFailure("gh returned invalid JSON")
    results = cast(dict[str, object], data)
    skipped: set[str] = set()
    for index, batch in enumerate(batches):
        nodes = results.get(f"batch{index}")
        if not isinstance(nodes, list) or len(cast(list[object], nodes)) != len(batch):
            return GhFailure("gh returned invalid JSON")
        seen: set[str] = set()
        for raw_node in cast(list[object], nodes):
            if not isinstance(raw_node, dict):
                return GhFailure("gh returned invalid JSON")
            node = cast(dict[str, object], raw_node)
            suite_id = node.get("id")
            checks = node.get("checkRuns")
            if not isinstance(suite_id, str) or suite_id not in batch or suite_id in seen or not isinstance(checks, dict):
                return GhFailure("gh returned invalid JSON")
            count = cast(dict[str, object], checks).get("totalCount")
            if type(count) is not int or count < 0:
                return GhFailure("gh returned invalid JSON")
            seen.add(suite_id)
            if count:
                skipped.add(suite_id)
    return skipped


def skipped_ci_runs(config: MacTestConfig, since: datetime) -> str:
    if not config.ci_repo:
        return ""
    answer = run_gh(
        config,
        "api",
        f"repos/{config.ci_repo}/actions/workflows/{quote(config.ci_workflow, safe='')}/runs",
        "--method", "GET",
        "-f", f"created=>={timestamp(since.replace(microsecond=0))}",
        "-F", "per_page=100",
        "--paginate", "--slurp",
    )
    if isinstance(answer, GhFailure):
        return f"Could not list the CI runs that skipped the macOS job: {answer.line}"
    pages = json_items(answer)
    if isinstance(pages, GhFailure):
        return f"Could not list the CI runs that skipped the macOS job: {pages.line}"
    items: list[object] = []
    for page in pages:
        if not isinstance(page, dict):
            return "Could not list the CI runs that skipped the macOS job: gh returned invalid JSON"
        page_runs = cast(dict[str, object], page).get("workflow_runs")
        if not isinstance(page_runs, list):
            return "Could not list the CI runs that skipped the macOS job: gh returned invalid JSON"
        items.extend(cast(list[object], page_runs))
        if len(items) >= 200:
            items = items[:200]
            break
    runs: list[CiRunForReport] = []
    for item in items:
        if not isinstance(item, dict):
            return "Could not list the CI runs that skipped the macOS job: gh returned invalid JSON"
        run = cast(dict[str, object], item)
        suite_id = run.get("check_suite_node_id")
        branch = run.get("head_branch")
        sha = run.get("head_sha")
        if (
            type(run.get("id")) is not int
            or not isinstance(suite_id, str)
            or not suite_id
            or not isinstance(branch, str)
            or not isinstance(sha, str)
        ):
            return "Could not list the CI runs that skipped the macOS job: gh returned invalid JSON"
        runs.append(CiRunForReport(suite_id, branch, sha))
    skipped = skipped_mac_suites(config, [run.check_suite_id for run in runs])
    if isinstance(skipped, GhFailure):
        return f"Could not list the CI runs that skipped the macOS job: {skipped.line}"
    branch_runs: dict[str, tuple[int, str]] = {}
    for candidate in runs:
        if candidate.check_suite_id in skipped:
            prior = branch_runs.get(candidate.branch)
            branch_runs[candidate.branch] = (
                (1, candidate.sha) if prior is None else (prior[0] + 1, prior[1])
            )
    if branch_runs:
        lines = ["CI runs that skipped the macOS job under this block:"]
        lines.extend(
            f"  {branch}: {count} runs, newest {sha[:9]}"
            for branch, (count, sha) in sorted(branch_runs.items())
        )
        lines.append(
            "Run CI again on each branch's newest commit to make up its macOS check: "
            + f"gh workflow run {config.ci_workflow} --repo {config.ci_repo} --ref <branch>"
        )
    else:
        lines = ["No CI run skipped the macOS job under this block."]
    if len(items) == 200:
        lines.append(
            "Only the newest 200 runs were looked at; older ones under this block are not listed."
        )
    return "\n".join(lines)


def expiry_text(block: PendingMacBlock | ActiveMacBlock, skipped: str, target: str) -> str:
    label = "the Mac" if target == "mac" else target
    text = (
        f"Message from mac-test: {label} block by {holder_name(block.holder)} ({block.reason}) "
        + f"reached its time limit at {block_time(block.expires)} and lifted by itself."
    )
    if ci_needs_restore(block.ci):
        text += f" CI may use {label} again."
    if skipped:
        text += f"\n{skipped}"
    return text


def send_to_block_recipients(
    block: PendingMacBlock | ActiveMacBlock,
    summary: str,
    key: str,
    repeat_minutes: float,
    text: str,
) -> None:
    _ = send_message(
        delivery_target(block.delivery), summary, key, repeat_minutes, text
    )
    if isinstance(block.showrunner, NamedShowrunner):
        _ = send_message(
            block.showrunner.name, summary, key, repeat_minutes, text
        )


def read_block_lift_failure(paths: StatePaths, block: PendingMacBlock | ActiveMacBlock) -> ExpiredBlockLiftFailure:
    path = paths.directory / BLOCK_LIFT_FAILURE_FILE
    saved = read_json_object(path)
    if saved is None or saved.get("holder") != block.holder or saved.get("since") != timestamp(block.since):
        return NO_EXPIRED_BLOCK_LIFT_FAILURE
    return ExpiredBlockLiftFailed(required_string(saved, "gh_error_line", path))


def remove_block(paths: StatePaths, block: PendingMacBlock | ActiveMacBlock) -> None:
    with locked(paths.lock):
        at = utc_now()
        try:
            paths.block.unlink()
        except FileNotFoundError:
            pass
        else:
            record_hold_event("ended", block, at, paths.target)
    (paths.directory / BLOCK_LIFT_FAILURE_FILE).unlink(missing_ok=True)


def expire_block(
    paths: StatePaths,
    config: MacTestConfig,
    claims: tuple[HeldClaim, ...],
    block: PendingMacBlock | ActiveMacBlock,
    *,
    retry_failed_restore: bool = True,
) -> SettleOutcome:
    if not retry_failed_restore:
        failure = read_block_lift_failure(paths, block)
        if isinstance(failure, ExpiredBlockLiftFailed):
            return SettleOutcome(claims, block, failure, NO_PROBLEM, NO_PROBLEM)
    label = "Mac" if paths.target == "mac" else paths.target
    if not config.ci_repo:
        block = replace_ci(block, "not_configured")
    elif ci_needs_restore(block.ci):
        restored = switch_ci_back(config)
        if isinstance(restored, GhFailure):
            write_json(paths.directory / BLOCK_LIFT_FAILURE_FILE, {
                "holder": block.holder, "since": timestamp(block.since), "gh_error_line": restored.line,
            })
            text = (
                f"Message from mac-test: {label} block by {holder_name(block.holder)} is past "
                + f"its time limit but still in place: CI's {label} switch could not be "
                + f"turned back on ({restored.line}). Run github-warmup, then unblock."
            )
            send_to_block_recipients(
                block,
                f"{label} block could not lift",
                f"{paths.target}-block-stuck-{timestamp(block.since)}",
                60,
                text,
            )
            return SettleOutcome(
                claims,
                block,
                ExpiredBlockLiftFailed(restored.line),
                NO_PROBLEM,
                NO_PROBLEM,
            )
    remove_block(paths, block)
    skipped = (
        skipped_ci_runs(config, block.since)
        if block.ci != "not_configured"
        else ""
    )
    send_to_block_recipients(
        block,
        f"{label} block lifted",
        f"{paths.target}-block-expired-{timestamp(block.since)}",
        1440,
        expiry_text(block, skipped, paths.target),
    )
    return SettleOutcome(
        claims,
        NO_MAC_BLOCK,
        NO_EXPIRED_BLOCK_LIFT_FAILURE,
        NO_PROBLEM,
        NO_PROBLEM,
    )


def warning_text(block: PendingMacBlock | ActiveMacBlock, target: str) -> str:
    label = "Mac" if target == "mac" else target
    return (
        f"Message from mac-test: your {label} block ({block.reason}) lifts by itself at "
        + f"{block_time(block.expires)}. Run block again to keep it."
    )


def watcher_is_running(paths: StatePaths) -> bool:
    with lock_if_available(paths.watch_lock) as acquired:
        return not acquired


def start_watcher(paths: StatePaths) -> None:
    if watcher_is_running(paths):
        return
    environment = [
        f"{name}={value}"
        for name, value in sorted(os.environ.items())
        if name.startswith("MAC_TEST_") or name == "BUILD_TARGETS_CONFIG"
    ]
    command = [
        "systemd-run",
        "--user",
        "--collect",
        "--quiet",
        "--no-block",
        "--unit",
        f"mac-test-watch-{os.getpid()}",
        "--",
        "/usr/bin/env",
        f"HOME={os.environ.get('HOME', '')}",
        f"PATH={os.environ.get('PATH', '')}",
        *environment,
        str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).resolve()),
        "watch",
        *(["--target", paths.target] if paths.registry_selected or paths.target != "mac" else []),
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        failed = result.returncode != 0
    except OSError:
        failed = True
    if failed:
        print(
            f"warning: the {'Mac' if paths.target == 'mac' else paths.target} block watcher could not be started",
            file=sys.stderr,
        )


def start_claim_watcher(paths: StatePaths) -> None:
    with lock_if_available(paths.claim_watch_lock) as acquired:
        if not acquired:
            return
    environment = [
        f"{name}={value}"
        for name, value in sorted(os.environ.items())
        if name.startswith("MAC_TEST_") or name == "BUILD_TARGETS_CONFIG"
    ]
    command = [
        "systemd-run", "--user", "--collect", "--quiet", "--no-block",
        "--unit", f"mac-test-claim-watch-{os.getpid()}", "--", "/usr/bin/env",
        f"HOME={os.environ.get('HOME', '')}",
        f"PATH={os.environ.get('PATH', '')}",
        *environment, str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).resolve()), "watch-claim",
        *(["--target", paths.target] if paths.registry_selected or paths.target != "mac" else []),
    ]
    try:
        result = subprocess.run(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        failed = result.returncode != 0
    except OSError:
        failed = True
    if failed:
        print(f"warning: the {'Mac' if paths.target == 'mac' else paths.target} claim watcher could not be started",
              file=sys.stderr)


def mac_activity_script() -> str:
    """Count the user's mirror work and build executables without sending signals."""
    from scripts.mac_test import offload

    return offload.mirror_selector_script(offload.ALL_MIRRORS) + r'''
mirror_pids=$(select_leftovers) || exit 1
process_records=$(ps -axww -o pid=,uid=,comm=) || exit 1
activity_user=$(id -u) || exit 1
executable_records=$(printf '%s\n' "$process_records" | awk -v user="$activity_user" '
    $2 == user {
        executable = $0
        sub(/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+[[:space:]]+/, "", executable)
        name = executable
        sub(/^.*\//, "", name)
        compiler = name == "cargo" || name == "rustc" || name == "cargo-nextest"
        if (compiler || executable ~ /\/target\//)
            print $1, (!compiler && executable ~ /\/target\// && executable !~ /\/deps\//) ? "app" : "work"
    }') || exit 1
executable_pids=$(printf '%s\n' "$executable_records" | awk '{ print $1 }') || exit 1
app_pids=$(printf '%s\n' "$executable_records" | awk '$2 == "app" { print $1 }') || exit 1
active_pids=$(printf '%s\n%s\n' "$mirror_pids" "$executable_pids" | awk '/^[0-9]+$/ && !seen[$0]++ { print $0 }') || exit 1
work_count=$(printf '%s\n' "$app_pids" '--active--' "$active_pids" | awk '
    $0 == "--active--" { active=1; next }
    /^[0-9]+$/ { if (!active) app[$0]=1; else if (!app[$0]) count++ }
    END { print count+0 }') || exit 1
active_count=$(printf '%s\n' "$active_pids" | awk '/^[0-9]+$/ { count++ } END { print count+0 }') || exit 1
printf 'active=%s\nwork=%s\nrc=0\n' "$active_count" "$work_count"
'''


def check_mac_activity(config: MacTestConfig, host: str) -> MacActivity:
    arguments = ["ssh", "-o", "BatchMode=yes", "-o",
                 f"ConnectTimeout={config.connect_timeout_s:g}", host, mac_activity_script()]
    try:
        result = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, check=False, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return ActivityCheckFailed("SSH activity check timed out after 10 s")
    except OSError as error:
        return ActivityCheckFailed(f"SSH activity check could not start: {error}")
    except UnicodeError:
        return ActivityCheckFailed("the activity check answer could not be read")
    ledger = transfer_bytes.active_transfers.get()
    if isinstance(ledger, transfer_bytes.TransferLedger):
        ledger.observe("ssh_activity", arguments, result.stdout, result.stderr)
    if result.returncode != 0:
        reason = " ".join(result.stderr.split()) or f"SSH exited {result.returncode}"
        return ActivityCheckFailed(reason)
    lines = result.stdout.splitlines()
    if (len(lines) != 3 or lines[2] != "rc=0" or not lines[0].startswith("active=")
            or not lines[1].startswith("work=")):
        return ActivityCheckFailed("the activity check answer could not be read")
    counts = [lines[0].removeprefix("active="), lines[1].removeprefix("work=")]
    if any(not text.isascii() or not text.isdecimal() for text in counts):
        return ActivityCheckFailed("the activity check answer could not be read")
    try:
        count, work = (int(text) for text in counts)
    except ValueError:
        return ActivityCheckFailed("the activity check answer could not be read")
    if work > count:
        return ActivityCheckFailed("the activity check work count exceeds its active count")
    return MacActive(count, work) if count else MacIdle()


def claim_idle_clause(run: RunRecord) -> str:
    if "idle_since" not in run:
        return ""
    return f", idle since {local_time(run['idle_since'], include_zone=False)}"


def claim_host(run: RunRecord, config: MacTestConfig) -> str:
    return run["remote_host"] if "remote_host" in run else config.host


def claim_watch_pass(paths: StatePaths, config: MacTestConfig) -> bool:
    """Check each kept mirror and share one idle check per host."""

    with locked(paths.lock):
        claims = tuple(claim for claim in read_claims(paths) if run_is_live(claim.record))
    if paths.platform == "macos":
        # The Mac activity probe cannot see guest work. The guest holder releases its claim.
        claims = tuple(claim for claim in claims
                       if "remote_host" in claim.record or claim_kind(claim.record) is MacClaimKind.MIRROR)
    if not claims:
        return False
    if paths.platform == "linux":
        # The Linux controller must confirm remote cleanup before claim removal.
        return True
    activity: dict[str, MacActivity] = {}
    traffic: dict[str, transfer_bytes.TransferLedger] = {}
    for claim in claims:
        host = claim_host(claim.record, config)
        if host not in activity:
            traffic[host] = transfer_bytes.TransferLedger()
            with transfer_bytes.measure_transfers(traffic[host]):
                activity[host] = check_mac_activity(config, host)
    now = utc_now()
    watched = False
    for claim in claims:
        host = claim_host(claim.record, config)
        with transfer_bytes.measure_transfers(traffic[host]):
            if watch_claim(paths, config, claim, activity[host], now):
                watched = True
    return watched


def watch_claim(
    paths: StatePaths, config: MacTestConfig, claim: HeldClaim, activity: MacActivity, now: datetime,
) -> bool:
    """Apply one activity answer to one claim; return whether it is still watched."""
    run = claim.record
    if "remote_host" in run:
        saved = claim_state.saved_mac_repository(run)
        origin = run.get("mac_watch_origin")
        check_mirror = (origin is not None and isinstance(saved, claim_state.MacMirrorIdentity)
                        and recoverable_kept_claim(run))
        idle_expired = isinstance(activity, MacIdle) and claim_idle_expired(run, claim.path, config, now)
        if not check_mirror and not idle_expired:
            return apply_claim_activity(paths, config, claim, activity, now, release_remote=False)
        from scripts.copies import copies
        from scripts.mac_test import offload

        with ExitStack() as lease:
            try:
                if origin is None:
                    lease.enter_context(offload.mac_cleanup_lease(saved, run["remote_host"], paths.target))
                else:
                    root = MacMirrorRoot(origin["mirror_root"])
                    lease.enter_context(offload.mac_cleanup_lease(saved, run["remote_host"], paths.target, mirror_root=root))
            except copies.BusyRemoteMirror:
                return True
            except (OSError, copies.CopyError, conf.Unusable) as error:
                print(f"Mac claim cleanup lease unavailable: {error}", flush=True)
                return True
            return apply_claim_activity(paths, config, claim, activity, now,
                                        release_remote=True, check_mirror=check_mirror)
    return apply_claim_activity(paths, config, claim, activity, now, release_remote=False)


def claim_idle_expired(run: RunRecord, path: Path, config: MacTestConfig, now: datetime) -> bool:
    return ("idle_since" in run and now - aware_timestamp(run["idle_since"], path, "idle_since")
            >= timedelta(minutes=config.claim_idle_minutes))


def apply_claim_activity(
    paths: StatePaths, config: MacTestConfig, claim: HeldClaim, activity: MacActivity, now: datetime,
    *, release_remote: bool, check_mirror: bool = False,
) -> bool:
    """Check the saved claim again before updating or releasing it."""
    run = claim.record
    with locked(paths.lock):
        current = read_run(claim.path)
        if isinstance(current, NoRun):
            return False
        if not same_cleanup_claim(current, run):
            return True
        if not run_is_live(current):
            return False
        changed = False
        ledger = transfer_bytes.active_transfers.get()
        if isinstance(ledger, transfer_bytes.TransferLedger) and ledger.transfers:
            # Charge a shared host query to only one live claim.
            current["transfers"] = [*current.get("transfers", []), *ledger.transfers]
            ledger.transfers.clear()
            changed = True
        if isinstance(activity, ActivityCheckFailed):
            if changed:
                write_json(claim.path, current)
            print(f"Mac claim activity check failed: {activity.reason}", flush=True)
            return True
        if isinstance(activity, MacActive) and activity.work > 0:
            if "work_idle_since" in current:
                del current["work_idle_since"]
                changed = True
        elif "work_idle_since" not in current:
            current["work_idle_since"] = timestamp(now)
            changed = True
        if isinstance(activity, MacActive):
            if "idle_since" in current:
                del current["idle_since"]
                changed = True
        elif "idle_since" not in current:
            current["idle_since"] = timestamp(now)
            changed = True
        if changed:
            write_json(claim.path, current)
        idle_release = (claim_idle_expired(current, claim.path, config, now)
                        and ("remote_host" not in current or release_remote))
    mirror_ended = False
    if check_mirror:
        try:
            result = release_exact_claims(paths, current["pid"], claim_state.claim_identity(current), "",
                                          watched_claim=claim, watched_idle=idle_release)
        except (OSError, ValueError) as error:
            result = ClaimReleaseRefused(str(error))
        if isinstance(result, ClaimReleaseRefused):
            if not result.idle_only:
                if not result.fence_missing:
                    print(f"Mac claim mirror check kept the claim: {result.reason}", flush=True)
                return True
            check_mirror = False
        else:
            print_claim_release(result)
            mirror_ended = not result.fence_missing
    if not check_mirror:
        if not idle_release:
            return True
        release = CliArguments()
        release.pid, release.target = current["pid"], paths.target
        release.claim_id = current["claim_id"]
        release.episode, release.attempt = current["episode"], current["attempt"]
        if command_release(release, paths) != 0:
            return True
    released_at = local_time(timestamp(now), include_zone=False)
    quoted_what = "'" + current["what"].replace("'", "'\"'\"'") + "'"
    quoted_worktree = "'" + current["worktree"].replace("'", "'\"'\"'") + "'"
    remote_argument = ""
    if "remote_host" in current:
        quoted_host = "'" + current["remote_host"].replace("'", "'\"'\"'") + "'"
        remote_argument = f" --remote {quoted_host}"
    reason = ("the run left its mirror" if mirror_ended
              else f"nothing ran on the Mac for {config.claim_idle_minutes:g} minutes")
    text = (
        f'Your Mac claim "{current["what"]}" '
        + f"(since {local_time(current['since'], include_zone=False)}) was released at {released_at}: "
        + f"{reason}, so tests waiting for it can run. "
        + "Claim it again before your next Mac command: "
        + "~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py claim --pid $$ "
        + f"--what {quoted_what} --worktree {quoted_worktree}{remote_argument} (see /build:mac)."
    )
    print(text, flush=True)
    if "holder_session" in current:
        _ = send_message(
            f"session:{current['holder_session']}", "Mac claim released",
            f"mac-claim-idle-{current['pid']}-{current['since']}", 0, text,
        )
    return False


def command_watch_claim(paths: StatePaths, config: MacTestConfig) -> int:
    with ExitStack() as watcher_lock:
        acquired = watcher_lock.enter_context(lock_if_available(paths.claim_watch_lock))
        if not acquired:
            return 0
        while True:
            try:
                if not claim_watch_pass(paths, config):
                    with locked(paths.lock):
                        if not any(run_is_live(claim.record) for claim in read_claims(paths)):
                            # A new claimant must see the watcher lock released.
                            watcher_lock.close()
                            return 0
            except (OSError, StateReadError) as error:
                print(f"Mac claim state unreadable: {error}", flush=True)
            time.sleep(config.claim_poll_seconds)


def pending_with_wait(
    block: PendingMacBlock,
    waiting_on: WaitingOn,
) -> PendingMacBlock:
    return PendingMacBlock(
        block.holder,
        block.reason,
        block.since,
        block.expires,
        block.delivery,
        block.showrunner,
        block.ci,
        waiting_on,
    )


def activate_block(
    block: PendingMacBlock,
    now: datetime,
    message_needed: bool,
) -> ActiveMacBlock:
    ended_work = (
        block.waiting_on.what
        if isinstance(block.waiting_on, WaitingOnLocalRun)
        else "CI's hold on the Mac"
    )
    free_message: FreeMessage = (
        FreeMessageOwed(ended_work, now)
        if message_needed
        else FREE_MESSAGE_NOT_NEEDED
    )
    return ActiveMacBlock(
        block.holder,
        block.reason,
        block.since,
        block.expires,
        block.delivery,
        block.showrunner,
        block.ci,
        free_message,
    )


def mark_free_message_sent(block: ActiveMacBlock) -> ActiveMacBlock:
    return ActiveMacBlock(
        block.holder,
        block.reason,
        block.since,
        block.expires,
        block.delivery,
        block.showrunner,
        block.ci,
        FREE_MESSAGE_SENT,
    )


def full_settle(
    paths: StatePaths,
    config: MacTestConfig,
    *,
    activation_message_needed: bool = True,
    watcher_holds_lock: bool = False,
) -> SettleOutcome:
    with locked(paths.lock):
        claims = live_claims(paths)
        block = read_block(paths.block)
    if isinstance(block, NoMacBlock):
        return SettleOutcome(
            claims,
            block,
            NO_EXPIRED_BLOCK_LIFT_FAILURE,
            NO_PROBLEM,
            NO_PROBLEM,
        )
    now = utc_now()
    if now >= block.expires:
        outcome = expire_block(paths, config, claims, block, retry_failed_restore=not watcher_holds_lock)
        if (
            not watcher_holds_lock
            and not isinstance(outcome.block, NoMacBlock)
        ):
            start_watcher(paths)
        return outcome

    ci_problem: Problem = NO_PROBLEM
    waiting_problem: Problem = NO_PROBLEM
    if ci_may_still_be_on(block.ci):
        if not config.ci_repo:
            block = replace_ci(block, "not_configured")
            with locked(paths.lock):
                write_block(paths.block, block)
        else:
            prior_ci = block.ci
            switched = switch_ci_off(config)
            if isinstance(switched, CiSwitchReadFailed):
                ci_problem = ProblemLine(switched.line)
            elif isinstance(switched, CiSwitchWriteUnconfirmed):
                ci_problem = ProblemLine(switched.line)
                block = replace_ci(block, "off_unconfirmed")
                with locked(paths.lock):
                    write_block(paths.block, block)
            else:
                settled_ci: CiSwitch = (
                    "off_by_this_block"
                    if prior_ci == "off_unconfirmed" and switched == "off_before"
                    else switched
                )
                block = replace_ci(block, settled_ci)
                with locked(paths.lock):
                    write_block(paths.block, block)

    if isinstance(block, PendingMacBlock):
        with locked(paths.lock):
            claims = live_claims(paths)
        waiting_claims = tuple(claim for claim in claims if not claim_belongs_to_block(claim.record, block))
        # The holder's running work does not need a Mac-free message.
        message_needed = activation_message_needed and not claims
        if waiting_claims:
            block = pending_with_wait(block, WaitingOnLocalRun(waiting_claims[0].record["what"]))
            with locked(paths.lock):
                write_block(paths.block, block)
        elif config.ci_repo:
            activity = ci_activity(config)
            if isinstance(activity, (CiJobNotStarted, CiMacJobRunning)):
                block = pending_with_wait(block, WAITING_ON_CI_MAC_JOB
                                          if isinstance(activity, CiMacJobRunning) else WAITING_ON_CI_JOB)
                with locked(paths.lock):
                    write_block(paths.block, block)
            elif isinstance(activity, CiUnknown):
                waiting_problem = ProblemLine(activity.line)
                block = pending_with_wait(block, WAITING_ON_UNKNOWN_CI)
                with locked(paths.lock):
                    write_block(paths.block, block)
            else:
                block = activate_block(block, now, message_needed)
                with locked(paths.lock):
                    write_block(paths.block, block)
        else:
            block = activate_block(block, now, message_needed)
            with locked(paths.lock):
                write_block(paths.block, block)

    if (
        isinstance(block, ActiveMacBlock)
        and isinstance(block.free_message, FreeMessageOwed)
        and send_target_free(block, block.free_message, paths.target)
    ):
        block = mark_free_message_sent(block)
        with locked(paths.lock):
            write_block(paths.block, block)

    if block.expires - now <= timedelta(minutes=config.block_warn_minutes):
        _ = send_message(
            delivery_target(block.delivery),
            f"{'Mac' if paths.target == 'mac' else paths.target} block nearing its time limit",
            f"{paths.target}-block-warn-{timestamp(block.expires)}",
            1440,
            warning_text(block, paths.target),
        )
    if not watcher_holds_lock:
        start_watcher(paths)
    return SettleOutcome(
        claims,
        block,
        NO_EXPIRED_BLOCK_LIFT_FAILURE,
        ci_problem,
        waiting_problem,
    )


def block_duration(raw: str, config: MacTestConfig) -> BlockDuration:
    if raw == "":
        value = config.block_hours
    else:
        try:
            value = float(raw)
        except ValueError:
            return INVALID_BLOCK_DURATION
    if (
        not math.isfinite(value)
        or value <= 0
        or value > config.block_max_hours
    ):
        return INVALID_BLOCK_DURATION
    return ValidBlockDuration(value)


def requested_delivery(holder: str) -> MessageDelivery:
    from scripts.build_hold import owning_session

    owner = owning_session.owning_session()
    return (
        RecordedSession(owner.session_id, holder)
        if isinstance(owner, OwningSession)
        else HolderQueue(holder)
    )


def block_belongs_to(
    block: PendingMacBlock | ActiveMacBlock,
    owner: OwningSession | NoOwningSession,
) -> bool:
    return (
        isinstance(owner, OwningSession)
        and isinstance(block.delivery, RecordedSession)
        and block.delivery.name == owner.session_id
    )


def claim_belongs_to_block(
    claim: RunRecord,
    block: PendingMacBlock | ActiveMacBlock,
) -> bool:
    return (
        isinstance(block.delivery, RecordedSession)
        and claim.get("holder_session") == block.delivery.name
    )


def requested_showrunner(name: str) -> Showrunner:
    return NamedShowrunner(name) if name else NO_SHOWRUNNER


def finished_claim(args: CliArguments, record: RunRecord, path: Path, *, adopted: bool = False) -> ClaimFinished:
    lines: list[str] = []
    if args.identity:
        identity = claim_state.claim_identity(record)
        lines.append("claim_identity=" + json.dumps({"claim_id": identity.claim_id,
                     "episode": identity.episode, "attempt": identity.attempt}))
        lines.append("claim_fence=" + claim_state.claim_fence_scope_key(path, record))
        if "mac_repository" in record:
            lines.append("mac_repository=" + json.dumps(record["mac_repository"]))
    slot = (f"slot: {record['slot']}",) if "slot" in record else ()
    if "remote_host" in record and record.get("cleanup_pending"):
        leftovers = f"leftovers: {record['remote_host']}"
        return ClaimFinished(13, (*lines, *slot, leftovers) if adopted else (*lines, leftovers, *slot))
    return ClaimFinished(0, (*lines, *slot, "claimed") if adopted else (*lines, "claimed", *slot))


def take_over_kept_claim(args: CliArguments, claim: HeldClaim, kept: RemoteJobClaim,
                         *, session: SubmittingSession, cleanup_request_id: str = "") -> ClaimAttempt:
    """Transfer cleanup ownership without granting permission to run."""
    if "replaced_reservation" in kept:
        return ClaimBusy(kept)
    proc_start = process_identity.process_start(args.pid)
    if not isinstance(proc_start, process_identity.Started):
        return ClaimDenied(1, f"cannot claim: process {args.pid} is not running", to_stderr=True)
    kept["pid"] = args.pid
    kept["proc_start"] = proc_start.start
    kept["submitting_session"] = claim_state.session_id(session)
    kept["cleanup_pending"] = True
    # Match the cleanup request while keeping the identity of the remote work.
    if cleanup_request_id:
        kept["cleanup_request_id"] = cleanup_request_id
    else:
        _ = kept.pop("cleanup_request_id", None)
    worktree = kept["worktree"]
    if Path(worktree).is_absolute():
        kept["worktree"] = str(claim_worktree_path(worktree))
    if args.copy:
        kept["copy"] = True
    else:
        _ = kept.pop("copy", None)
    write_json(claim.path, kept)
    return finished_claim(args, kept, claim.path)


def claim_once(args: CliArguments, paths: StatePaths, scope: ClaimScope,
               *, session: SubmittingSession, reserve_wait: bool = False,
               allow_historyless_wait: bool = False,
               assignment: placement.PlacementAssignment | UnassignedClaim = UNASSIGNED_CLAIM,
               mac_kind: MacClaimKind = MacClaimKind.MIRROR,
               mac_repository: claim_state.MacRepositoryIdentity | claim_state.CleanupOnlyMacRepository
               | WholeMacScope = WHOLE_MAC,
               replaces: _VerifiedMacReservation | _KeepOtherReservations = _KEEP_OTHER_RESERVATIONS) -> ClaimAttempt:
    """Acquire or replace a claim under state.lock."""
    if (isinstance(mac_repository, claim_state.MacMirrorIdentity)
            and not claim_state.valid_mac_path_component(mac_repository.mirror_name)):
        return ClaimDenied(12, "invalid Mac repository path")
    try:
        claims = live_claims(paths)
    except ClaimStateUnreadable as error:
        return unreadable_claim(error.path)
    if isinstance(replaces, _VerifiedMacReservation):
        claims = tuple(claim for claim in claims if claim.path != replaces.path)
    overlapping = tuple(claim for claim in claims if scopes_overlap(claim.scope, scope, mac=paths.platform == "macos"))
    identity = claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt)
    try:
        block = blocking_claim_block(paths, session)
    except (OSError, StateReadError):
        return unreadable_claim(paths.block)
    for claim in overlapping:
        record = claim.record
        if ("remote_host" in record and "replaced_reservation" not in record and record.get("cleanup_pending")
                and record["pid"] == args.pid and claim_state.claim_identity(record) == identity
                and claim_state.cleanup_scope_is_known(paths, claim)
                and not run_is_kept(record)
                and (not args.leased_slots or record.get("slot", 1) in args.leased_slots)):
            return finished_claim(args, record, claim.path)
    if paths.platform == "macos" and isinstance(scope, RepositoryScope) and isinstance(block, NoMacBlock):
        try:
            capacity = slot_capacity(paths, scope)
        except (OSError, ConfigError) as error:
            return ClaimDenied(12, f"state unreadable: {error}")
        mirror = mac_repository.mirror_name if isinstance(mac_repository, claim_state.MacMirrorIdentity) else ""
        slot = mac_claim_slot(paths, scope, claims, capacity, kind=mac_kind, mirror_name=mirror)
        if isinstance(slot, RepositoryScope):
            if isinstance(assignment, UnassignedClaim):
                scope = slot
            overlapping = ()
        else:
            overlapping = slot.holders
    if (isinstance(assignment, UnassignedClaim)
            and not target_config.uses_legacy_mac_layout(paths.platform) and isinstance(scope, RepositoryScope)):
        try:
            capacity = slot_capacity(paths, scope)
            slots = preferred_slots(paths, scope, args.worktree, capacity)
            if args.leased_slots:
                slots = tuple(slot for slot in slots if slot in args.leased_slots)
        except (OSError, StateReadError, ConfigError) as error:
            return ClaimDenied(12, f"state unreadable: {error}")
        for claim in overlapping:
            if (claim.record["pid"] == args.pid and recorded_worktree_matches(claim.record["worktree"], Path(args.worktree))
                    and claim_state.claim_identity(claim.record) == identity
                    and not run_is_kept(claim.record) and "slot" in claim.record
                    and (not args.leased_slots or claim.record["slot"] in args.leased_slots)
                    and isinstance(block, NoMacBlock)):
                if reserve_wait and "remote_host" not in claim.record:
                    claim_state.save_wait_location(paths, identity,
                                                   claim_state.WaitReservationLocation.for_claim(claim.path, claim.record))
                return finished_claim(args, claim.record, claim.path)
        for slot in slots:
            selected = RepositoryScope(scope.name, scope.key, slot)
            selected_path = claim_path(paths, selected)
            if not any(claim.path == selected_path or scopes_overlap(claim.scope, selected) for claim in claims):
                scope = selected
                overlapping = ()
                break
        else:
            if args.leased_slots and slots:
                selected_slot = next((claim.record["slot"] for claim in overlapping
                                      if run_is_kept(claim.record) and "slot" in claim.record
                                      and claim.record["slot"] in args.leased_slots), slots[0])
                scope = RepositoryScope(scope.name, scope.key, selected_slot)
                overlapping = tuple(claim for claim in claims if scopes_overlap(claim.scope, scope))
    if (not target_config.uses_legacy_mac_layout(paths.platform) and isinstance(scope, RepositoryScope)
            and args.leased_slots and scope.slot not in args.leased_slots):
        return ClaimDenied(11, "the assigned claim slot is unavailable")
    if isinstance(replaces, _KeepOtherReservations) and (isinstance(args.remote, str) or reserve_wait):
        for claim in overlapping:
            record = claim.record
            if cleanup_claim_matches(paths, claim, scope) and recoverable_kept_claim(record):
                request_id = (args.claim_id if paths.platform == "macos"
                              and not isinstance(assignment, UnassignedClaim) else "")
                return take_over_kept_claim(args, claim, record, session=session, cleanup_request_id=request_id)
    if not isinstance(block, NoMacBlock):
        return blocked_claim(block)
    owner = session
    # A copy gives way to new work. It keeps the slot when the new request is a copy.
    if overlapping and (args.copy or not all(claim_scope_matches(paths, claim, scope) and copy_gives_way(claim.record)
                                              for claim in overlapping)):
        return ClaimBusy(overlapping[0].record)
    if (paths.platform == "macos" and (isinstance(args.remote, str) or mac_kind is MacClaimKind.GUEST
            or (isinstance(scope, RepositoryScope) and not allow_historyless_wait))
            and not isinstance(mac_repository, claim_state.MacRepositoryIdentity)):
        return ClaimDenied(claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS, claim_state.MAC_HISTORY_KEY_UNAVAILABLE)
    if overlapping:
        return ClaimHeldByCopy(tuple(claim.record for claim in overlapping))
    proc_start = process_identity.process_start(args.pid)
    if not isinstance(proc_start, process_identity.Started):
        return ClaimDenied(1, f"cannot claim: process {args.pid} is not running", to_stderr=True)
    claimed: RunRecord = {
        "claim_id": args.claim_id or uuid.uuid4().hex,
        "episode": args.episode or uuid.uuid4().hex,
        "attempt": args.attempt or uuid.uuid4().hex,
        "submitting_session": claim_state.session_id(session),
        "pid": args.pid,
        "proc_start": proc_start.start,
        "what": args.what,
        "worktree": args.worktree,
        "since": timestamp(utc_now()),
    }
    if args.copy:
        claimed["copy"] = True
    if isinstance(args.remote, str):
        remote_claim: RemoteJobClaim = {**claimed, "remote_host": args.remote}
        if isinstance(replaces, _VerifiedMacReservation):
            remote_claim["replaced_reservation"] = claim_state.replaced_reservation(replaces.record, replaces.path, paths)
        claimed = remote_claim
    if isinstance(owner, OwningSession):
        claimed["holder_session"] = owner.session_id
    if isinstance(scope, RepositoryScope):
        claimed["repo_name"] = scope.name
        claimed["repo_key"] = scope.key
        if scope.slot:
            claimed["slot"] = scope.slot
    path = claim_path(paths, scope)
    if isinstance(mac_repository, claim_state.MacMirrorIdentity) and isinstance(scope, RepositoryScope):
        selected_repository = mac_repository.for_slot(scope.slot)
        if "remote_host" in claimed:
            selected_repository = selected_repository.for_remote_claim()
        claimed["mac_repository"] = selected_repository.record()
        path = paths.claims / selected_repository.claim_file
    for claim in claims:
        if claim.path == path:
            return ClaimBusy(claim.record)
    path.parent.mkdir(parents=True, exist_ok=True)
    if reserve_wait and "remote_host" not in claimed:
        claim_state.save_wait_location(paths, claim_state.claim_identity(claimed),
                                       claim_state.WaitReservationLocation.for_claim(path, claimed))
    # Keep the old reservation until the replacement is visible.
    write_json(path, claimed)
    if isinstance(replaces, _VerifiedMacReservation):
        assert "remote_host" in claimed
        try:
            _ = claim_state.retire_replaced_reservation(paths, path, claimed, allow_retry=True)
        except claim_state.ReservationRetirementError as error:
            try:
                path.unlink(missing_ok=True)
            except OSError as unlink_error:
                print(str(claim_state.ReservationRetirementError(path, unlink_error)), file=sys.stderr)
            return ClaimDenied(12, str(error), to_stderr=True)
        del claimed["replaced_reservation"]
        write_json(path, claimed)
    if paths.platform == "linux" and isinstance(scope, RepositoryScope) and scope.slot:
        remember_slot(paths, scope, claimed)
    return finished_claim(args, claimed, path)


def copy_yield_seconds() -> float:
    try:
        seconds = float(os.environ.get("MAC_TEST_COPY_YIELD_S", "60"))
    except ValueError:
        return 60.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 60.0


def stop_copy(holder: RunRecord) -> None:
    """SIGTERM a copy claim's runner, never a process that reused its pid."""
    if process_identity.process_start(holder["pid"]) != process_identity.Started(holder["proc_start"]):
        return
    try:
        os.kill(holder["pid"], signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def refuse_wait_claim(check: WaitClaimCheck, *, status: Literal[11, 12] = 12) -> ClaimDenied:
    return ClaimDenied(status, check.diagnostic, to_stderr=True)


def replace_incomplete_wait_claim(
    args: CliArguments, paths: StatePaths, scope: ClaimScope,
    assignment: placement.PlacementAssignment | UnassignedClaim, session: SubmittingSession,
    repository: claim_state.MacRepositoryIdentity | claim_state.CleanupOnlyMacRepository | WholeMacScope,
    replaces: _VerifiedMacReservation | _KeepOtherReservations,
) -> ClaimAttempt:
    """Acquire a Mac claim under the execution lease."""
    if isinstance(repository, claim_state.CleanupOnlyMacRepository):
        return ClaimDenied(claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS, claim_state.MAC_HISTORY_KEY_UNAVAILABLE)
    if not isinstance(repository, claim_state.MacRepositoryIdentity):
        return ClaimDenied(12, "the replacement Mac claim needs a repository and history key")
    identity = claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt)
    proof = claim_state.retired_mac_reservation_path(paths, identity)
    if isinstance(assignment, UnassignedClaim):
        scope = RepositoryScope(repository.mirror_name, repository.key)
    elif not isinstance(scope, RepositoryScope) or claim_state.mac_claim_key(scope.key) != claim_state.mac_claim_key(repository.key):
        if isinstance(replaces, _VerifiedMacReservation):
            replaces.path.unlink()
        proof.unlink(missing_ok=True)
        return ClaimFinished(claim_state.LEGACY_WAIT_CLAIM_RELEASED, ("legacy reservation released",))
    else:
        scope = RepositoryScope(scope.name, repository.key, scope.slot)
    replacement = copy(args)
    replacement.claim_id, replacement.episode, replacement.attempt = "", args.retire_wait, ""
    if not isinstance(assignment, UnassignedClaim):
        replacement.episode, replacement.attempt = assignment.episode, assignment.attempt
        replacement.claim_id = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
    result = claim_once(replacement, paths, scope, session=session, assignment=assignment,
                        mac_repository=repository, replaces=replaces)
    if isinstance(result, ClaimFinished):
        proof.unlink(missing_ok=True)
    return result


def adopt_wait_claim(args: CliArguments, paths: StatePaths, scope: ClaimScope,
                     *, session: SubmittingSession,
                     assignment: placement.PlacementAssignment | UnassignedClaim = UNASSIGNED_CLAIM,
                     mac_repository: claim_state.MacRepositoryIdentity | claim_state.CleanupOnlyMacRepository
                     | WholeMacScope = WHOLE_MAC) -> ClaimAttempt:
    """Transfer a live reservation under the target lock without releasing capacity."""
    start = process_identity.process_start(args.pid)
    if not isinstance(start, process_identity.Started):
        return refuse_wait_claim(WaitClaimCheck.RUNNER_START)
    if not isinstance(args.remote, str):
        return refuse_wait_claim(WaitClaimCheck.REMOTE_MISSING)
    owners, _ = claim_state.sweep_mac_replacements(paths, read_claims(paths))
    identity = claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt)
    worktree = claim_worktree_path(args.worktree)
    if (paths.platform == "macos" and args.retire_wait
            and not any(claim_state.claim_identity(claim.record) == identity for claim in owners)):
        try:
            retired = claim_state.read_retired_mac_reservation(paths, identity)
        except StateReadError as error:
            return ClaimDenied(12, str(error), to_stderr=True)
        if isinstance(retired, claim_state.RetiredMacReservation):
            if retired.pid != args.from_pid:
                return refuse_wait_claim(WaitClaimCheck.PID)
            if retired.submitting_session != claim_state.session_id(session):
                return refuse_wait_claim(WaitClaimCheck.SESSION)
            if process_identity.process_start(args.from_pid) != process_identity.Started(retired.proc_start):
                return refuse_wait_claim(WaitClaimCheck.OWNER_START)
            if not recorded_worktree_matches(retired.worktree, worktree):
                return refuse_wait_claim(WaitClaimCheck.WORKTREE)
            return replace_incomplete_wait_claim(args, paths, scope, assignment, session, mac_repository,
                                                 _KEEP_OTHER_RESERVATIONS)
    if not owners:
        return refuse_wait_claim(WaitClaimCheck.NO_RESERVATION)
    if paths.platform == "macos" and not args.retire_wait:
        for claim in owners:
            kept = claim.record
            if (claim_state.claim_identity(kept) == identity and recoverable_kept_claim(kept)
                    and kept["submitting_session"] == claim_state.session_id(session)
                    and recorded_worktree_matches(kept["worktree"], worktree)
                    and (isinstance(scope, WholeMacScope) or claim.matches_mac_assignment_scope(scope))):
                return take_over_kept_claim(args, claim, kept, session=session)
    checks: tuple[tuple[WaitClaimCheck, Callable[[HeldClaim], bool]], ...] = (
        (WaitClaimCheck.IDENTITY, lambda claim: claim_state.claim_identity(claim.record) == identity),
        (WaitClaimCheck.SCOPE, lambda claim: wait_claim_matches(paths, claim, scope, worktree)
            or (paths.platform == "macos" and claim_state.cleanup_scope_is_known(paths, claim)
                and (isinstance(scope, WholeMacScope) or claim.matches_mac_assignment_scope(scope)))),
        (WaitClaimCheck.PID, lambda claim: claim.record["pid"] == args.from_pid),
        (WaitClaimCheck.SESSION, lambda claim: claim.record["submitting_session"] == claim_state.session_id(session)),
        (WaitClaimCheck.REMOTE_HOST, lambda claim: "remote_host" not in claim.record
            or ("replaced_reservation" not in claim.record and claim.record.get("cleanup_pending") is True)),
        (WaitClaimCheck.OWNER_START, lambda claim:
            process_identity.process_start(args.from_pid) == process_identity.Started(claim.record["proc_start"])),
        (WaitClaimCheck.WORKTREE, lambda claim: (claim.record.get("cleanup_pending") is True
            and (paths.platform == "macos" or wait_claim_matches(paths, claim, scope, worktree)))
            or recorded_worktree_matches(claim.record["worktree"], worktree)),
    )
    for check, matches in checks:
        owners = tuple(claim for claim in owners if matches(claim))
        if not owners:
            return refuse_wait_claim(check)
    if len(owners) != 1:
        return refuse_wait_claim(WaitClaimCheck.RESERVATION_COUNT)
    claim = owners[0]
    if "wait_released" in claim.record:
        return refuse_wait_claim(WaitClaimCheck.NO_RESERVATION)
    saved = claim_state.saved_mac_repository(claim.record)
    if args.retire_wait and (paths.platform != "macos" or "remote_host" in claim.record
                             or isinstance(saved, claim_state.MacRepositoryIdentity)):
        return ClaimDenied(12, "the Mac reservation changed before retirement")
    if (not target_config.uses_legacy_mac_layout(paths.platform) and isinstance(claim.scope, RepositoryScope)
            and args.leased_slots and claim.scope.slot not in args.leased_slots):
        return refuse_wait_claim(WaitClaimCheck.LEASED_SLOT, status=11)
    # A reservation grants capacity. A later block still prevents new work.
    # Retained remote work keeps its cleanup path.
    if "remote_host" not in claim.record:
        try:
            block = blocking_claim_block(paths, session)
        except (OSError, StateReadError):
            return refuse_wait_claim(WaitClaimCheck.BLOCK_STATE)
        if not isinstance(block, NoMacBlock):
            return blocked_claim(block)
        if paths.platform == "macos" and not isinstance(saved, claim_state.MacRepositoryIdentity):
            if not args.retire_wait:
                if isinstance(saved, claim_state.CleanupOnlyMacRepository):
                    return ClaimDenied(claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS, claim_state.MAC_HISTORY_KEY_UNAVAILABLE)
                return ClaimDenied(12, "the Mac reservation needs retirement under the execution lease")
            return replace_incomplete_wait_claim(args, paths, scope, assignment, session, mac_repository,
                                                 _VerifiedMacReservation(claim.path, claim.record))
    record: RemoteJobClaim
    if "remote_host" in claim.record:
        record = {**claim.record}
    else:
        record = {**claim.record, "remote_host": args.remote}
        if paths.platform == "macos" and isinstance(saved, claim_state.MacRepositoryIdentity):
            record["mac_repository"] = saved.for_remote_claim().record()
    record["pid"] = args.pid
    record["proc_start"] = start.start
    _ = record.pop("cleanup_request_id", None)
    cleanup_only = record.get("cleanup_pending") is True
    if not cleanup_only:
        record["worktree"] = str(claim_worktree_path(record["worktree"]))
    write_json(claim.path, record)
    if isinstance(claim.scope, RepositoryScope) and claim.scope.slot and not cleanup_only:
        remember_slot(paths, claim.scope, record)
    return finished_claim(args, record, claim.path, adopted=True)


def command_claim_wait(args: CliArguments, paths: StatePaths, *, kind: str = "",
                       session: SubmittingSession | claim_state.CallingSession = claim_state.CALLING_SESSION,
                       assignment: placement.PlacementAssignment | UnassignedClaim = UNASSIGNED_CLAIM) -> int:
    """Reserve a slot for a live local wait without starting remote work."""
    from scripts.mac_test import eligibility
    settings = Path(args.settings) if args.settings else config_path(args.target)
    config = eligibility.read_target_settings(settings)
    worktree = claim_worktree_path(args.repo_root)
    mac_repository = (claim_state.mac_repository_identity(str(worktree))
                      if paths.platform == "macos" else WHOLE_MAC)
    if isinstance(eligibility.mac_step_eligibility(config, worktree, args.package,
                    args.verb, args.target, kind=kind, mac_repository=mac_repository), eligibility.IneligibleMacStep):
        return 1
    args.worktree = str(worktree)
    args.what = f"{args.verb} {args.package or 'workspace'}"
    saved = mac_repository.claim_repository() if isinstance(mac_repository, claim_state.ResolvedMacMirror) else WHOLE_MAC
    return command_claim(args, paths, watch_claim=False, session=session, assignment=assignment,
                         mac_repository=saved, allow_historyless_wait=True)


def command_claim(args: CliArguments, paths: StatePaths, *, watch_claim: bool = True,
                  allow_historyless_wait: bool = False,
                  session: SubmittingSession | claim_state.CallingSession = claim_state.CALLING_SESSION,
                  assignment: placement.PlacementAssignment | UnassignedClaim = UNASSIGNED_CLAIM,
                  mac_repository: claim_state.MacRepositoryIdentity | claim_state.CleanupOnlyMacRepository
                  | WholeMacScope | claim_state.ResolveMacRepository
                  = claim_state.RESOLVE_MAC_REPOSITORY) -> int:
    if args.retire_wait and not args.from_pid:
        print("retirement needs the owner of the Mac reservation", file=sys.stderr)
        return 12
    args.worktree = str(claim_worktree_path(args.worktree))
    if (args.assignment_file or args.assignment) and isinstance(assignment, UnassignedClaim):
        from scripts.build_queue import admission_wire as wire

        saved = wire.parse_reply(args.assignment or Path(args.assignment_file).read_text())
        if not isinstance(saved, wire.Assignment):
            raise ValueError("claim requires a remote assignment")
        assignment = saved.assignment
    session = claim_state.submitting_session(session)
    if paths.platform == "macos" and (not args.from_pid or args.retire_wait):
        if args.mac_repository:
            mac_repository = claim_state.mac_repository_record(cast(object, json.loads(args.mac_repository)))
        elif not args.from_pid and isinstance(mac_repository, claim_state.ResolveMacRepository):
            mirror = claim_state.mac_repository_identity(args.worktree)
            mac_repository = mirror.claim_repository() if isinstance(mirror, claim_state.ResolvedMacMirror) else WHOLE_MAC
    if isinstance(mac_repository, claim_state.ResolveMacRepository):
        mac_repository = WHOLE_MAC
    if not isinstance(assignment, UnassignedClaim):
        destination = assignment.destination
        if destination.target != (args.target or "mac") or destination.provider not in ("mac", "ssh"):
            return 12
        scope = destination.scope
        if destination.provider == "ssh" and (not isinstance(scope, RepositoryScope) or scope.slot != destination.slot):
            return 12
        if paths.platform == "macos" and isinstance(scope, RepositoryScope) and not args.from_pid:
            if not isinstance(mac_repository, claim_state.MacMirrorIdentity):
                print(claim_state.MAC_HISTORY_KEY_UNAVAILABLE)
                return claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS
            if scope.key and claim_state.mac_claim_key(scope.key) != claim_state.mac_claim_key(mac_repository.key):
                print("the assigned Mac repository has changed", file=sys.stderr)
                return 12
            # Keep the mirror file name for an assignment from an older client.
            scope = RepositoryScope(scope.name, mac_repository.key, scope.slot)
        if not args.from_pid:
            args.episode, args.attempt = assignment.episode, assignment.attempt
            if not args.claim_id:
                args.claim_id = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
        session = assignment.session
    elif paths.platform == "linux":
        scope = target_claim_scope(paths, args.worktree)
    elif isinstance(mac_repository, claim_state.MacMirrorIdentity) and not args.retire_wait:
        scope = RepositoryScope(mac_repository.mirror_name, mac_repository.key)
    else:
        scope = WHOLE_MAC
    if (paths.platform == "macos" and not args.from_pid and isinstance(scope, WholeMacScope)
            and (isinstance(mac_repository, claim_state.MacMirrorIdentity) or claim_state.has_mac_worktree(args.worktree))):
        print(claim_state.MAC_HISTORY_KEY_UNAVAILABLE)
        return claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS
    deadline = time.monotonic() + max(args.wait, 0.0)
    yield_deadline = 0.0
    stopped: set[tuple[int, str]] = set()
    while True:
        with locked(paths.lock):
            attempt = (adopt_wait_claim(args, paths, scope, session=session, assignment=assignment,
                                        mac_repository=mac_repository) if args.from_pid
                       else claim_once(args, paths, scope, session=session, reserve_wait=not watch_claim,
                                       allow_historyless_wait=allow_historyless_wait,
                                       assignment=assignment, mac_repository=mac_repository))
        if isinstance(attempt, ClaimDenied):
            print(attempt.reason, file=sys.stderr if attempt.to_stderr else sys.stdout)
            return attempt.status
        if isinstance(attempt, ClaimFinished):
            print("\n".join(attempt.lines))
            if watch_claim and attempt.status != claim_state.LEGACY_WAIT_CLAIM_RELEASED:
                start_claim_watcher(paths)
            return attempt.status
        if isinstance(attempt, ClaimHeldByCopy):
            # Signal outside state.lock, then wait for each copy's runner to
            # clean up and release; the lock is never held while waiting.
            if not stopped:
                yield_deadline = time.monotonic() + copy_yield_seconds()
            for holder in attempt.holders:
                if (holder["pid"], holder["proc_start"]) not in stopped:
                    stopped.add((holder["pid"], holder["proc_start"]))
                    stop_copy(holder)
            if time.monotonic() < yield_deadline:
                time.sleep(0.1)
                continue
            busy_run = attempt.holders[0]
            print(f"busy: {busy_run['what']} since {local_time(busy_run['since'], include_zone=False)}")
            return 11
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            busy_run = attempt.holder
            if run_is_kept(busy_run):
                print(f"busy: leftovers of {busy_run['what']} on {busy_run['remote_host']} since "
                      + f"{local_time(busy_run['since'], include_zone=False)}")
                return 11
            print(
                f"busy: {busy_run['what']} since "
                + f"{local_time(busy_run['since'], include_zone=False)}"
            )
            return 11
        time.sleep(min(2.0, remaining))


@dataclass(frozen=True)
class EndStoppedWork:
    """Confirm that remote work has ended after the holder exits."""

    repository: eligibility.KnownRepository


@dataclass(frozen=True)
class KeepRemoteWork:
    """The holder releases its own claim, so no remote work of its own remains."""


KEEP_REMOTE_WORK = KeepRemoteWork()


@dataclass(frozen=True)
class ClaimsReleased:
    """Every claim the holder owned is gone; the transfers are what those claims recorded."""

    count: int
    transfers: tuple[transfer_bytes.TransferBytes, ...]
    fence_missing: bool = False


@dataclass(frozen=True)
class ClaimReleaseRefused:
    """The reason explains why the claim release was refused."""
    reason: str
    fence_missing: bool = False
    idle_only: bool = False


def same_cleanup_claim(current: RunRecord, record: RunRecord) -> bool:
    return (claim_owner(current) == claim_owner(record)
            and current.get("remote_host") == record.get("remote_host")
            and current.get("mac_repository") == record.get("mac_repository")
            and current.get("mac_watch_origin") == record.get("mac_watch_origin")
            and current.get("slot") == record.get("slot"))


def release_exact_claims(
    paths: StatePaths, pid: int, identity: claim_state.ClaimIdentity, settings: str, *,
    provider_lock_held: bool = False, remote_work: EndStoppedWork | KeepRemoteWork = KEEP_REMOTE_WORK,
    finish_wait: bool = False,
    release_deadline: offload.ClaimReleaseDeadline | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
    watched_claim: HeldClaim | None = None, watched_idle: bool = False,
) -> ClaimsReleased | ClaimReleaseRefused:
    """Release the claims that pid holds under identity, after their remote start fence settles."""
    from scripts.mac_test import eligibility, offload

    with nullcontext() if provider_lock_held else locked(paths.lock):
        if paths.platform == "macos":
            try:
                reservation = claim_state.read_retired_mac_reservation(paths, identity)
                if isinstance(reservation, claim_state.RetiredMacReservation) and reservation.pid == pid:
                    reservation.path.unlink()
            except (StateReadError, OSError) as error:
                return ClaimReleaseRefused(str(error))
        # Each file is read alone, so another repository's damaged record
        # cannot keep this owner's claim in place.
        owned: list[tuple[Path, RunRecord]] = []
        for path in claim_files(paths) if watched_claim is None else (watched_claim.path,):
            try:
                record = read_run(path)
            except StateReadError:
                continue
            if isinstance(record, dict) and record["pid"] == pid and claim_state.claim_identity(record) == identity:
                owned.append((path, record))
        if watched_claim is not None and (not owned or not same_cleanup_claim(owned[0][1], watched_claim.record)):
            return ClaimReleaseRefused("the exact claim changed before release")
    transfers: list[transfer_bytes.TransferBytes] = []
    retired: set[Path] = set()
    fence_missing = False
    for path, record in owned:
        if path in retired:
            continue
        saved = claim_state.saved_mac_repository(record)
        with ExitStack() as cleanup:
            if paths.platform == "macos" and isinstance(remote_work, EndStoppedWork) and "remote_host" in record:
                from scripts.copies import copies

                try:
                    cleanup.enter_context(offload.mac_cleanup_lease(saved, record["remote_host"], paths.target))
                except copies.BusyRemoteMirror:
                    return ClaimReleaseRefused("the cleanup lease is busy")
                except copies.CopyError as error:
                    return ClaimReleaseRefused(f"the cleanup lease is unavailable: {error}")
            pending = claim_state.claim_pending_start(paths, path, record)
            fence_pending = pending.exists()
            count_legacy = (paths.platform == "macos" and isinstance(saved, claim_state.NoSavedMacRepository)
                            and isinstance(remote_work, EndStoppedWork))
            if "remote_host" in record and (fence_pending or count_legacy or watched_claim is not None):
                scope_key = claim_state.claim_fence_scope_key(path, record)
                if isinstance(remote_work, EndStoppedWork):
                    with nullcontext() if provider_lock_held else locked(paths.lock):
                        current = read_run(path)
                        if isinstance(current, NoRun) or claim_owner(current) != claim_owner(record):
                            return ClaimReleaseRefused("the exact claim changed before cleanup")
                connection = eligibility.read_connection_settings(Path(settings) if settings else config_path(paths.target))
                if isinstance(remote_work, EndStoppedWork):
                    # Check stopped work before settling the fence it can hold.
                    mirror = offload.mac_cleanup_scope(saved) if paths.platform == "macos" else remote_work.repository
                    fence = (offload.start_fence_relative(identity, paths.target, scope_key=scope_key).with_suffix(".lock")
                             if fence_pending and paths.platform == "macos" else None)
                    slot = record.get("slot", 0) or 1
                    command = (offload.leftover_check_script(mirror, paths.target, slot, fence=fence)
                               if fence is not None else offload.leftover_check_script(mirror, paths.target, slot)) + "\n"
                else:
                    command = ""
                origin = record.get("mac_watch_origin")
                if watched_claim is not None:
                    if origin is None or not isinstance(saved, claim_state.MacMirrorIdentity):
                        return ClaimReleaseRefused("the saved Mac or mirror is unavailable", idle_only=True)
                    machine_id = origin["machine_id"]
                    root = MacMirrorRoot(origin["mirror_root"])
                    fence = offload.start_fence_relative(identity, paths.target, scope_key=scope_key).with_suffix(".lock")
                    observation = offload.leftover_check_script(offload.mac_cleanup_scope(saved), paths.target,
                                                                fence=fence, observe=True, mirror_root=root)
                    command = offload.start_fence_command(identity, paths.target, settle=True, scope_key=scope_key,
                        report_holders=True, leftover_observation=(observation, connection.leftover_timeout_s, machine_id))
                elif fence_pending:
                    command += offload.start_fence_command(identity, paths.target, settle=True, scope_key=scope_key,
                                                         report_holders=paths.platform == "macos") + "\n"
                if watched_claim is None and isinstance(remote_work, KeepRemoteWork):
                    command += "printf 'leftovers=0\\nrc=0\\n'\n"
                observed = offload.read_leftovers(connection, record["remote_host"], command, paths.target,
                                                  release_deadline=release_deadline)
                if watched_claim is not None and origin is not None:
                    machine_id = origin["machine_id"]
                    key = claim_state.pending_start_key(identity)
                    lines = observed.output.splitlines()
                    identity_reply = "dispatch_mac_id="
                    if len(lines) == 1 and lines[0].startswith(identity_reply):
                        reported_id = lines[0].removeprefix(identity_reply)
                        if not reported_id:
                            return ClaimReleaseRefused("the Mac identity is unavailable", idle_only=True)
                        actual = claim_state.mac_machine_id(reported_id)
                        if actual is not None and actual != machine_id:
                            return ClaimReleaseRefused("the Mac identity changed", idle_only=True)
                    prefix = [identity_reply + machine_id, "leftovers=0", "rc=0"]
                    fence_missing = (isinstance(observed.result, offload.LeftoversEnded)
                                     and lines == [*prefix, f"dispatch_start_missing={key}"])
                    if fence_missing:
                        if not watched_idle:
                            return ClaimReleaseRefused("the exact start fence is missing", fence_missing=True)
                    elif not isinstance(observed.result, offload.LeftoversEnded) or lines != [*prefix, f"dispatch_start_settled={key}"]:
                        reason = offload.start_fence_reason(identity, observed.output)
                        return ClaimReleaseRefused(reason or "the mirror check gave no answer")
                elif fence_pending:
                    reason = offload.start_fence_reason(identity, observed.output)
                    if reason is not None:
                        return ClaimReleaseRefused(reason)
                if not isinstance(observed.result, offload.LeftoversEnded):
                    return ClaimReleaseRefused("the remote work of the claim has not ended")
            with nullcontext() if provider_lock_held else locked(paths.lock):
                if isinstance(release_deadline, offload.ClaimReleaseDeadline) and release_deadline.remaining() <= 0:
                    return ClaimReleaseRefused("the claim release deadline expired")
                # The watcher can update its fields during cleanup.
                current = read_run(path)
                if isinstance(current, NoRun) or claim_owner(current) != claim_owner(record):
                    return ClaimReleaseRefused("the exact claim changed during cleanup")
                if watched_claim is not None and not same_cleanup_claim(current, watched_claim.record):
                    return ClaimReleaseRefused("the exact claim changed during cleanup")
                try:
                    retired.update(claim_state.retire_replaced_reservation(paths, path, current))
                except claim_state.ReservationRetirementError as error:
                    return ClaimReleaseRefused(str(error))
                transfers.extend(current.get("transfers", []))
                pending.unlink(missing_ok=True)
                if finish_wait and "remote_host" not in current:
                    claim_state.record_wait_removal(paths, identity, path)
                else:
                    path.unlink(missing_ok=True)
    with nullcontext() if provider_lock_held else locked(paths.lock):
        block_present = not isinstance(read_block(paths.block), NoMacBlock)
    if block_present:
        start_watcher(paths)
    return ClaimsReleased(len(owned), tuple(transfers), fence_missing=fence_missing)


def print_claim_release(released: ClaimsReleased) -> None:
    if released.transfers:
        print("copy_bytes=" + json.dumps(list(released.transfers)))


def command_release(args: CliArguments, paths: StatePaths, *, provider_lock_held: bool = False,
                    finish_wait: bool = False) -> int:
    from scripts.mac_test import offload

    deadline = args.deadline_monotonic
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("the claim release deadline must be finite")
    release_deadline = (offload.ClaimReleaseDeadline(deadline) if deadline is not None
                        else conf.UseConfiguredValue.CURRENT)
    released = release_exact_claims(paths, args.pid, claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt),
                                    args.settings, provider_lock_held=provider_lock_held, finish_wait=finish_wait,
                                    release_deadline=release_deadline)
    if isinstance(released, ClaimReleaseRefused):
        print(f"cannot release: {released.reason}", file=sys.stderr)
        return 12
    print_claim_release(released)
    return 0


@dataclass(frozen=True)
class ClaimOccupancy:
    claim: HeldClaim
    live: bool
    holds_work: bool
    recoverable: bool
    gives_way: bool


@dataclass(frozen=True)
class ClaimSnapshot:
    paths: StatePaths
    block: MacBlockState
    claims: tuple[ClaimOccupancy, ...]


def read_claim_snapshot(paths: StatePaths) -> ClaimSnapshot:
    """Read block ownership, claims, and holder liveness once."""
    block = read_claim_block(paths)
    claims: list[ClaimOccupancy] = []
    for claim in read_claims(paths):
        record = claim.record
        owner = process_identity.process_start(record["pid"])
        running = owner == process_identity.Started(record["proc_start"])
        remote = "remote_host" in record
        replaced = "replaced_reservation" in record
        waiting = "wait_released" not in record
        live = remote or waiting and running
        kept = remote and (replaced or not running)
        recoverable = remote and not replaced and not running and not isinstance(owner, process_identity.Unreadable)
        gives_way = not replaced and waiting and record.get("copy") is True and running
        claims.append(ClaimOccupancy(claim, live, live and not kept, recoverable, gives_way))
    return ClaimSnapshot(paths, block, tuple(claims))


@dataclass(frozen=True)
class RepositoryClaimReading:
    scope: ClaimScope
    limit: int
    mirror_busy: eligibility.BackoffState
    version_declined: bool


def read_repository_claims(paths: StatePaths, scope: ClaimScope, repository_name: str, *,
                           target: str, now: float,
                           configuration: conf.ConfigRead | conf.UseConfiguredValue,
                           strict: bool = False) -> RepositoryClaimReading:
    """Read the capacity and timer for one repository place."""
    from scripts.mac_test import eligibility

    limit = slot_capacity(paths, scope, configuration=configuration)
    directory = eligibility.ssh_target_state_directory(target)
    busy = (eligibility.read_mirror_busy(now, repository_name, target, strict=strict, directory=directory)
            if repository_name else eligibility.NO_BACKOFF)
    declined = bool(repository_name and paths.platform == "linux"
                    and eligibility.linux_version_decline_path(target, repository_name, directory=directory).exists())
    return RepositoryClaimReading(scope, limit, busy, declined)


def claims_block_session(block: MacBlockState, session: SubmittingSession) -> bool:
    """Tell whether this session can start under the saved block."""
    return not isinstance(block, NoMacBlock) and not block_belongs_to(block, session)


def claim_capacity(snapshot: ClaimSnapshot, repository: RepositoryClaimReading, session: SubmittingSession,
                   *, kind: MacClaimKind, copy: bool = False, own_cleanup_only: bool = False) -> FreeNowAnswer:
    """Apply one run to the saved block, mirror timer, and claim occupancy."""
    from scripts.mac_test import eligibility

    paths, scope = snapshot.paths, repository.scope
    guest = kind is MacClaimKind.GUEST
    if guest and not isinstance(scope, RepositoryScope):
        return "state"
    if claims_block_session(snapshot.block, session):
        return "blocked"
    if isinstance(repository.mirror_busy, eligibility.UnreadableBackoff):
        return "state"
    if isinstance(repository.mirror_busy, eligibility.ActiveBackoff):
        return "busy"

    def can_recover(row: ClaimOccupancy) -> bool:
        return (row.recoverable and cleanup_claim_matches(paths, row.claim, scope)
                and (not own_cleanup_only or isinstance(session, OwningSession)
                     and row.claim.record.get("submitting_session") == session.session_id))

    if paths.platform == "macos" and isinstance(scope, RepositoryScope):
        active = tuple(row.claim for row in snapshot.claims if row.live
                       and (guest or not (can_recover(row) or (not copy and row.gives_way
                                         and claim_scope_matches(paths, row.claim, scope)))))
        held = isinstance(mac_claim_slot(paths, scope, active, repository.limit, kind=kind), MacClaimSlotsBusy)
    elif paths.platform == "linux":
        if isinstance(scope, RepositoryScope) and not scope.slot:
            candidates = tuple(RepositoryScope(scope.name, scope.key, number)
                               for number in range(1, repository.limit + 1))
        else:
            candidates = (scope,)
        held = all(any(scopes_overlap(row.claim.scope, candidate) and row.holds_work and (copy or not row.gives_way)
                       for row in snapshot.claims) for candidate in candidates)
    else:
        held = any(row.live and not can_recover(row) for row in snapshot.claims)
    return "busy" if held else "free"


def free_now(
    paths: StatePaths, settings: Path | eligibility.DefaultMacSettings, repo_root: Path, copy: bool = False,
    *, session: SubmittingSession | claim_state.CallingSession = claim_state.CALLING_SESSION,
    configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
    mac_kind: MacClaimKind = MacClaimKind.MIRROR,
    mac_repository: claim_state.MacMirrorIdentity | WholeMacScope | claim_state.ResolveMacRepository
    = claim_state.RESOLVE_MAC_REPOSITORY,
    mac_scope: ClaimScope | claim_state.ResolveMacRepository = claim_state.RESOLVE_MAC_REPOSITORY,
    recover_mac_backoff: bool = False,
) -> FreeNowAnswer:
    """Check whether the current local records permit a claim."""
    from scripts.mac_test import eligibility
    from scripts.buildlog import repository

    guest = paths.platform == "macos" and mac_kind is MacClaimKind.GUEST
    target = eligibility.MAC_LINUX_TARGET if guest else paths.target
    now = time.time()
    capacity_settings = configuration
    if paths.target == eligibility.MAC_LINUX_TARGET:
        if not eligibility.mac_linux_enabled(conf.read("build_targets")):
            return "off"
    elif not guest:
        if isinstance(capacity_settings, conf.UseConfiguredValue):
            path = eligibility.config_path() if isinstance(settings, eligibility.DefaultMacSettings) else settings
            capacity_settings = conf.read(path)
        if not capacity_settings.value("offload", conf.on_off):
            return "off"
    if not recover_mac_backoff and isinstance(eligibility.read_backoff(now, paths.target), eligibility.ActiveBackoff):
        return "backoff"
    session = claim_state.submitting_session(session)
    if paths.platform == "linux":
        scope = target_claim_scope(paths, str(repo_root))
    else:
        if isinstance(mac_scope, claim_state.ResolveMacRepository):
            if isinstance(mac_repository, claim_state.ResolveMacRepository):
                mac_repository = claim_state.mac_repository_identity(str(repo_root))
            mac_scope = (RepositoryScope(mac_repository.mirror_name, mac_repository.key)
                         if isinstance(mac_repository, claim_state.MacMirrorIdentity) else WHOLE_MAC)
        scope = mac_scope
    name = ((repository.repo_name(str(repo_root)) or "") if paths.platform == "linux"
            else scope.name if isinstance(scope, RepositoryScope) else "")
    try:
        snapshot = read_claim_snapshot(paths)
        if claims_block_session(snapshot.block, session):
            return "blocked"
        reading = read_repository_claims(paths, scope, name, target=target, now=now, configuration=capacity_settings)
    except (OSError, StateReadError, ConfigError) as error:
        if paths.platform == "linux" and isinstance(error, conf.Unusable) and isinstance(configuration, conf.ConfigRead):
            raise
        return "state"
    answer = claim_capacity(snapshot, reading, session, kind=mac_kind, copy=copy)
    if answer != "free":
        return answer
    if isinstance(eligibility.read_failed_probe(paths.target), eligibility.FailedProbe) or reading.version_declined:
        return "bad"
    return "free"


def command_free_now(args: CliArguments, paths: StatePaths) -> int:
    from scripts.mac_test import eligibility

    settings = Path(args.settings) if args.settings else eligibility.DEFAULT_MAC_SETTINGS
    if not args.settings and args.target:
        settings = config_path(args.target)
    answer = free_now(paths, settings, Path(args.repo_root), args.copy, session=args.session)
    print(answer)
    return 0 if answer == "free" else 1


def block_state_line(
    block: PendingMacBlock | ActiveMacBlock,
    waiting_problem: Problem,
    target: str = "mac",
) -> str:
    host = "the Mac" if target == "mac" else target
    if isinstance(block, ActiveMacBlock):
        return (
            f"{'Mac' if target == 'mac' else target} blocked for {holder_name(block.holder)}: nothing is running there, "
            + "it is free now."
        )
    waiting = block.waiting_on
    if isinstance(waiting, WaitingOnLocalRun):
        return (
            f"Block pending for {holder_name(block.holder)}: {waiting.what} is running on {host}. "
            + "Nothing new starts there, and you get a message when it ends."
        )
    if isinstance(waiting, WaitingOnCiMacJob):
        return (
            f"Block pending for {holder_name(block.holder)}: hana CI is running on the Mac. "
            + "Nothing new starts there, and you get a message when it finishes."
        )
    if isinstance(waiting, WaitingOnCiJob):
        return (
            f"Block pending for {holder_name(block.holder)}: a CI run may still use the Mac. "
            + "Nothing new starts there, and you get a message when CI no longer "
            + "needs the Mac."
        )
    line = (
        waiting_problem.line
        if isinstance(waiting_problem, ProblemLine)
        else "unknown error"
    )
    return (
        f"Block pending for {holder_name(block.holder)}: CI could not be checked ({line}). "
        + "Nothing new starts there, and you get a message once CI's Mac job is "
        + "known to be idle."
    )


def command_block(
    args: CliArguments,
    paths: StatePaths,
    config: MacTestConfig,
) -> int:
    duration = block_duration(args.hours, config)
    if isinstance(duration, InvalidBlockDuration):
        print(
            "a block lasts more than 0 and at most "
            + f"{config.block_max_hours:g} hours"
        )
        return 2
    with locked(paths.control_lock):
        with locked(paths.lock):
            claims = live_claims(paths)
            existing = read_block(paths.block)
            if (
                not isinstance(existing, NoMacBlock)
                and existing.holder != args.holder
            ):
                print(f"already blocked by {holder_name(existing.holder)}")
                return 1
            now = utc_now()
            expires = now + timedelta(hours=duration.hours)
            if isinstance(existing, NoMacBlock):
                pending = PendingMacBlock(
                    args.holder,
                    args.reason,
                    now,
                    expires,
                    requested_delivery(args.holder),
                    requested_showrunner(args.showrunner),
                    "still_on",
                    WAITING_ON_UNKNOWN_CI,
                )
                waiting_claims = tuple(claim for claim in claims if not claim_belongs_to_block(claim.record, pending))
                block: PendingMacBlock | ActiveMacBlock = pending
                if waiting_claims:
                    block = pending_with_wait(pending, WaitingOnLocalRun(waiting_claims[0].record["what"]))
                elif not config.ci_repo:
                    block = activate_block(pending, now, False)
                new_block = True
            elif isinstance(existing, PendingMacBlock):
                block = PendingMacBlock(
                    existing.holder,
                    args.reason,
                    existing.since,
                    expires,
                    requested_delivery(args.holder),
                    requested_showrunner(args.showrunner),
                    existing.ci,
                    existing.waiting_on,
                )
                new_block = False
            else:
                block = ActiveMacBlock(
                    existing.holder,
                    args.reason,
                    existing.since,
                    expires,
                    requested_delivery(args.holder),
                    requested_showrunner(args.showrunner),
                    existing.ci,
                    existing.free_message,
                )
                new_block = False
            write_block(paths.block, block)
            if new_block:
                record_hold_event("began", block, now, paths.target)
        outcome = full_settle(
            paths,
            config,
            activation_message_needed=not new_block,
        )
        if isinstance(outcome.block, NoMacBlock):
            return 0
        print(block_state_line(outcome.block, outcome.waiting_problem, paths.target))
        if ci_may_still_be_on(outcome.block.ci):
            lift_failure = outcome.expired_block_lift_failure
            line = (
                lift_failure.gh_error_line
                if isinstance(lift_failure, ExpiredBlockLiftFailed)
                else (
                    outcome.ci_problem.line
                    if isinstance(outcome.ci_problem, ProblemLine)
                    else "unknown error"
                )
            )
            print(
                f"CI can still use the Mac: {line}. Run github-warmup, then block again."
            )
        print(
            f"It lifts by itself at {block_time(outcome.block.expires)} "
            + "unless you run block again."
        )
        return 2 if ci_may_still_be_on(outcome.block.ci) else 0


def command_unblock(
    args: CliArguments,
    paths: StatePaths,
    config: MacTestConfig,
) -> int:
    with locked(paths.control_lock):
        with locked(paths.lock):
            block = read_block(paths.block)
        if isinstance(block, NoMacBlock):
            print("no block")
            return 0
        if block.holder != args.holder:
            print(f"blocked by {holder_name(block.holder)}")
            return 1
        if not config.ci_repo:
            block = replace_ci(block, "not_configured")
        elif ci_needs_restore(block.ci):
            restored = switch_ci_back(config)
            if isinstance(restored, GhFailure):
                print(
                    "Mac still blocked: CI's Mac switch could not be turned back "
                    + f"on ({restored.line}). Run github-warmup, then unblock again."
                )
                return 2
        remove_block(paths, block)
        if ci_needs_restore(block.ci):
            print("Mac unblocked; CI may use the Mac again.")
        elif block.ci == "off_before":
            print("Mac unblocked; CI's Mac switch was already off and stays off.")
        else:
            print(f"{'Mac' if paths.target == 'mac' else paths.target} unblocked.")
        if block.ci != "not_configured":
            print(skipped_ci_runs(config, block.since))
        return 0


def pending_wait_text(waiting: WaitingOn) -> str:
    if isinstance(waiting, WaitingOnLocalRun):
        return "a test is running"
    if isinstance(waiting, WaitingOnCiMacJob):
        return "hana CI is running on the Mac"
    if isinstance(waiting, WaitingOnCiJob):
        return "a CI run may still use the Mac"
    return "CI could not be checked"


def print_switch_with_block(
    block: PendingMacBlock | ActiveMacBlock,
    problem: Problem,
) -> None:
    if block.ci == "off_by_this_block":
        print("CI's Mac switch: off (this block)")
    elif block.ci == "off_before":
        print("CI's Mac switch: off (set elsewhere)")
    elif block.ci == "not_configured":
        print("CI's Mac switch: not configured")
    else:
        line = problem.line if isinstance(problem, ProblemLine) else "unknown error"
        print(f"CI's Mac switch: still on ({line})")


def print_switch_without_block(config: MacTestConfig) -> None:
    if not config.ci_repo:
        print("CI's Mac switch: not configured")
        return
    answer = run_gh(
        config,
        "variable",
        "get",
        config.ci_variable,
        "--repo",
        config.ci_repo,
    )
    if isinstance(answer, GhFailure):
        print(f"CI's Mac switch: unknown ({answer.line})")
    elif answer.stdout.strip() == "true":
        print("CI's Mac switch: on")
    else:
        print("CI's Mac switch: off (set elsewhere)")


def command_status(paths: StatePaths, config: MacTestConfig) -> int:
    from scripts.mac_test import eligibility

    with locked(paths.control_lock):
        outcome = full_settle(paths, config)
        lift_failure = outcome.expired_block_lift_failure
        switch_problem = (
            ProblemLine(lift_failure.gh_error_line)
            if isinstance(lift_failure, ExpiredBlockLiftFailed)
            else outcome.ci_problem
        )
        if not outcome.claims:
            print("unreachable: failed probe" if isinstance(eligibility.read_failed_probe(paths.target), eligibility.FailedProbe) else "free")
        for claim in outcome.claims:
            run = claim.record
            if run_is_kept(run):
                print(f"running: leftovers of {run['what']} on {run['remote_host']} "
                      + f"since {local_time(run['since'])}, kept under pid {run['pid']}"
                      + claim_idle_clause(run))
            else:
                copy_words = "copy of " if run.get("copy") is True else ""
                print(
                    f"running: {copy_words}{run['what']} ({run['worktree']}) "
                    + f"since {local_time(run['since'])}"
                    + claim_idle_clause(run)
                )
        block = outcome.block
        if isinstance(block, NoMacBlock):
            print("no block")
            print_switch_without_block(config)
        elif isinstance(block, PendingMacBlock):
            print(
                f"block pending for {holder_name(block.holder)} "
                + f"({pending_wait_text(block.waiting_on)}), "
                + f"lifts {block_time(block.expires)}: {block.reason}"
            )
            print_switch_with_block(block, switch_problem)
        else:
            print(
                f"blocked by {holder_name(block.holder)} since {block_time(block.since)}, "
                + f"lifts {block_time(block.expires)}: {block.reason}"
            )
            if isinstance(block.free_message, FreeMessageOwed):
                print(
                    f'The "{"Mac" if paths.target == "mac" else paths.target} is free" message '
                    + f'has not reached {holder_name(block.holder)} yet.'
                )
            print_switch_with_block(block, switch_problem)
        if isinstance(lift_failure, ExpiredBlockLiftFailed):
            print(
                "The block is past its time limit but could not lift: CI's Mac "
                + "switch could not be turned back on "
                + f"({lift_failure.gh_error_line}). Run github-warmup, then unblock."
            )
    return 0


def command_target_status(paths: StatePaths) -> int:
    """Show recorded target state without locks, probes or cleanup."""
    from scripts.mac_test import eligibility

    try:
        block = read_claim_block(paths)
        claims = tuple(claim for claim in read_claims(paths) if run_holds_work(claim.record))
    except (OSError, StateReadError) as error:
        print(f"state unreadable: {error}")
        return 12
    if not isinstance(block, NoMacBlock):
        print(f"blocked by {holder_name(block.holder)} since {block_time(block.since)}: {block.reason}")
    for claim in claims:
        print(f"running: {claim.record['what']} ({claim.record['worktree']})")
    if isinstance(block, NoMacBlock) and not claims:
        if isinstance(eligibility.read_failed_probe(paths.target), eligibility.FailedProbe):
            print("unreachable: failed probe")
        elif isinstance(eligibility.read_backoff(time.time(), paths.target), eligibility.ActiveBackoff):
            print("unreachable: retry backoff")
        else:
            print("free")
    return 0


def command_off_on_purpose(asking: AskingSession | NoAskingSession) -> int:
    """Exit 0 when the user turned the Mac off for the asking session, 1 when it is in use."""
    return 0 if isinstance(machine_off_on_purpose("mac", asking), OffOnPurpose) else 1


def watch_interval() -> float:
    try:
        interval = float(os.environ.get("MAC_TEST_WATCH_INTERVAL_S", "60"))
    except ValueError:
        return 60.0
    return (
        interval
        if math.isfinite(interval) and interval > 0
        else 60.0
    )


def command_watch(paths: StatePaths, config: MacTestConfig) -> int:
    with lock_if_available(paths.watch_lock) as acquired:
        if not acquired:
            return 0
        while True:
            with locked(paths.control_lock):
                outcome = full_settle(
                    paths, config, watcher_holds_lock=True
                )
            if isinstance(outcome.block, NoMacBlock):
                return 0
            time.sleep(watch_interval() if paths.target == "mac" else config.claim_poll_seconds)


def remote_host_argument(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("remote host must not be empty")
    return value


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    _ = root.add_argument("--target", default="")
    commands = root.add_subparsers(dest="command", required=True)

    claim = commands.add_parser("claim")
    _ = claim.add_argument("--pid", type=int, required=True)
    _ = claim.add_argument("--what", required=True)
    _ = claim.add_argument("--worktree", default=os.getcwd())
    _ = claim.add_argument("--wait", type=float, default=0.0)
    _ = claim.add_argument("--remote", type=remote_host_argument, default=NO_REMOTE_JOB)
    _ = claim.add_argument("--copy", action="store_true")

    _ = claim.add_argument("--leased-slot", dest="leased_slots", type=int, action="append", default=[])
    _ = claim.add_argument("--mac-repository", default="")
    _ = claim.add_argument("--from-pid", type=int, default=0)
    _ = claim.add_argument("--retire-wait", default="", metavar="REPLACEMENT_EPISODE", help=argparse.SUPPRESS)
    wait_claim = commands.add_parser("claim-wait")
    _ = wait_claim.add_argument("--pid", type=int, required=True)
    _ = wait_claim.add_argument("--settings", default="")
    _ = wait_claim.add_argument("--repo-root", required=True)
    _ = wait_claim.add_argument("--package", default="")
    _ = wait_claim.add_argument("--verb", choices=("nextest", "check", "doc", "clippy", "mend-check"), default="nextest")

    release = commands.add_parser("release")
    _ = release.add_argument("--pid", type=int, required=True)
    _ = release.add_argument("--settings", default="")
    _ = release.add_argument("--deadline-monotonic", type=float, help=argparse.SUPPRESS)
    for command in (claim, wait_claim, release):
        for field in ("claim-id", "episode", "attempt"):
            _ = command.add_argument("--" + field, required=command is release, default="")
    for command in (claim, wait_claim):
        _ = command.add_argument("--identity", action="store_true")
        _ = command.add_argument("--assignment-file", default="")
        _ = command.add_argument("--assignment", default="")

    block = commands.add_parser("block")
    _ = block.add_argument("--holder", required=True)
    _ = block.add_argument("--for", dest="reason", required=True)
    _ = block.add_argument("--hours", default="")
    _ = block.add_argument("--showrunner", default="")

    unblock = commands.add_parser("unblock")
    _ = unblock.add_argument("--holder", required=True)

    free = commands.add_parser("free-now")
    _ = free.add_argument("--settings", default="")
    _ = free.add_argument("--repo-root", default=os.getcwd())
    _ = free.add_argument("--copy", action="store_true")

    _ = commands.add_parser("status")
    _ = commands.add_parser("watch")
    _ = commands.add_parser("watch-claim")

    def parsed_session(value: str) -> SubmittingSession:
        return OwningSession(value) if value else NoOwningSession()

    def parsed_asking(value: str) -> AskingSession | NoAskingSession:
        return AskingSession(value) if value else NO_ASKING_SESSION

    for command in (claim, wait_claim, free):
        _ = command.add_argument("--session", type=parsed_session, default=claim_state.CALLING_SESSION)
    for command in commands.choices.values():
        _ = command.add_argument("--target", default=argparse.SUPPRESS)
    # This subcommand checks only the Mac, so it takes no --target.
    off = commands.add_parser("off-on-purpose", help="exit 0 when the user turned the Mac off, 1 when it is in use")
    _ = off.add_argument("--asking", type=parsed_asking, default=NO_ASKING_SESSION, metavar="SESSION")
    return root


def main() -> int:
    override_guard.refuse_overrides(Path(__file__), "mac_test/mac_test.py")
    args = parser().parse_args(namespace=CliArguments())
    try:
        paths = state_paths(args.target)
        return dispatch_command(args, paths)
    except (OSError, UnicodeError, StateReadError) as error:
        print(f"state unreadable: {error}", file=sys.stderr)
        return 12
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2


def dispatch_command(args: CliArguments, paths: StatePaths) -> int:
    if args.command == "claim":
        return command_claim(args, paths, session=args.session)
    if args.command == "claim-wait":
        return command_claim_wait(args, paths, session=args.session)
    if args.command == "release":
        return command_release(args, paths)
    if args.command == "free-now":
        return command_free_now(args, paths)
    if args.command == "off-on-purpose":
        return command_off_on_purpose(args.asking)
    if args.command == "status" and args.target:
        return command_target_status(paths)
    try:
        config = read_config(args.target)
    except MacIdleConfigError as error:
        print(f"mac_test: {error}", file=sys.stderr)
        return 2
    if args.command == "block":
        return command_block(args, paths, config)
    if args.command == "unblock":
        return command_unblock(args, paths, config)
    if args.command == "watch":
        return command_watch(paths, config)
    if args.command == "watch-claim":
        return command_watch_claim(paths, config)
    return command_status(paths, config)


if __name__ == "__main__":
    raise SystemExit(main())
