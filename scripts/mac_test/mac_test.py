#!/usr/bin/env python3
"""Coordinate build-step use of the Mac: one claim per repository, and the Mac block."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
import fcntl
import json
import math
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import threading
import uuid
from typing import TYPE_CHECKING, Literal, TypeGuard, cast
from urllib.parse import quote


from scripts.agents import worker_lifecycle
from scripts.alerts import switch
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
    read_lost_mac_fences as read_lost_mac_fences,
    MAC_LINUX_CLAIM_ID_PREFIX as MAC_LINUX_CLAIM_ID_PREFIX,
    record_after_unlock as record_after_unlock,
    pending_hold_events as pending_hold_events,
    coordination_depth as coordination_depth,
)
from scripts.lib import conf, process_lineage
from scripts.lib import process_start as process_identity
from scripts.build_targets import target_config
from scripts.build_targets.target_config import ConfigError
from scripts.buildlog.mac_idle_alert import MacIdleConfigError, idle_config as idle_config
from scripts.production import hold_words

if TYPE_CHECKING:
    from scripts.build_queue.placement import SubmittingSession
    from scripts.build_queue import placement
    from scripts.buildlog import transfer_bytes
    from scripts.mac_test import eligibility, offload

MESSAGE_TIMEOUT_S = 30.0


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


class NoCiRestoreDue:
    """No block needs to restore the CI switch."""


@dataclass(frozen=True)
class CiRestoreDue:
    holder: str
    delivery: MessageDelivery
    showrunner: Showrunner
    since: datetime
    attempted_at: datetime
    gh_error_line: str


CiRestore = NoCiRestoreDue | CiRestoreDue
NO_CI_RESTORE = NoCiRestoreDue()
BLOCK_LIFT_FAILURE_FILE = "block-lift-failure.json"
CI_RESTORE_MINUTES = 60


@dataclass(frozen=True)
class MacTestConfig:
    """Mac claim, block and CI settings."""

    ci_repo: str
    ci_variable: str
    ci_workflow: str
    ci_job: str
    gh_timeout_s: float
    ci_jobless_queued_minutes: float
    block_max_hours: float
    block_warn_minutes: float
    host: str = "mac"
    connect_timeout_s: float = 6.0
    claim_idle_minutes: float = 15.0
    claim_poll_seconds: float = 60.0
    kept_run_cleanup_minutes: float = 30.0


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
MAC_WORK_OBSERVATIONS = "work-observations.json"
# The watcher saves here why each lost claim stays, so the queue can show the reason to a waiting run.
LOST_CLAIM_REASONS = "lost-claim-reasons.json"


@dataclass(frozen=True)
class SettleOutcome:
    """State and diagnostics after one complete settlement pass."""

    claims: tuple[HeldClaim, ...]
    block: MacBlockState
    restore: CiRestore
    ci_problem: Problem
    waiting_problem: Problem


@dataclass(frozen=True)
class ValidBlockDuration:
    """A positive finite number of hours. command_block checks the limit."""

    hours: float


class InvalidBlockDuration:
    """The caller gave no positive finite duration."""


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
        self.words: str = ""
        self.reason: str = ""
        self.hours: str = ""
        self.showrunner: str = ""
        self.settings: str = ""
        self.deadline_monotonic: float | None = None
        self.repo_root: str = ""
        self.copy: bool = False
        self.target: str = ""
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
        self.asking: str = ""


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
        block_max_hours=config.number("block_max_hours"),
        block_warn_minutes=config.number("block_warn_minutes"),
        host=config.text("host"),
        connect_timeout_s=config.number("connect_timeout_s"),
        claim_idle_minutes=config.number("claim_idle_minutes"),
        claim_poll_seconds=config.number("claim_poll_seconds"),
        kept_run_cleanup_minutes=config.number("kept_run_cleanup_minutes"),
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


def decode_block_words(values: dict[str, object], path: Path) -> hold_words.HoldWords | hold_words.WordsNotRecorded:
    try:
        return hold_words.read_words(values)
    except ValueError as error:
        raise StateReadError(f"{path} has an invalid block record: {error}") from error


def decode_legacy_block(values: dict[str, object], path: Path) -> MacBlockState:
    required = {"holder", "session", "for", "since", "state"}
    if values.keys() - {"words"} != required:
        raise StateReadError(f"{path} has an invalid block record")
    holder = required_string(values, "holder", path)
    reason = required_string(values, "for", path)
    since = aware_timestamp(values.get("since"), path, "since")
    delivery = decoded_delivery(values.get("session"), holder, path)
    words = decode_block_words(values, path)
    state = values.get("state")
    if state == "pending":
        return PendingMacBlock(
            holder, reason, since, since + timedelta(hours=48), delivery,
            NO_SHOWRUNNER, "still_on", WaitingOnLocalRun("a test"), words=words,
        )
    if state == "active":
        return ActiveMacBlock(
            holder, reason, since, since + timedelta(hours=48), delivery,
            NO_SHOWRUNNER, "still_on", FREE_MESSAGE_NOT_NEEDED, words=words,
        )
    raise StateReadError(f"{path} has an invalid block record")


def decode_kept_runs(value: object, path: Path) -> tuple[process_lineage.ProcessIdentity, ...]:
    invalid = StateReadError(f"{path} has an invalid block keep list")
    if not isinstance(value, list):
        raise invalid
    runs: list[process_lineage.ProcessIdentity] = []
    for entry in cast(list[object], value):
        if not isinstance(entry, dict):
            raise invalid
        fields = cast(dict[str, object], entry)
        pid, start = fields.get("pid"), fields.get("start_time")
        if (set(fields) != {"pid", "start_time"} or type(pid) is not int or pid <= 0
                or not isinstance(start, str) or not start.isdecimal()):
            raise invalid
        runs.append(process_lineage.ProcessIdentity(pid, start))
    return tuple(dict.fromkeys(runs))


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
    if values.get("version") != 2 or values.keys() - {"words", "keep"} != expected_keys:
        raise StateReadError(f"{path} has an invalid block record")
    holder = required_string(values, "holder", path)
    reason = required_string(values, "for", path)
    since = aware_timestamp(values.get("since"), path, "since")
    expires = aware_timestamp(values.get("expires"), path, "expires")
    delivery = decoded_delivery(values.get("session"), holder, path)
    showrunner = decoded_showrunner(values.get("showrunner"), path)
    ci = decoded_ci(values.get("ci"), path)
    words = decode_block_words(values, path)
    keep = decode_kept_runs(values.get("keep", []), path)
    if state == "pending":
        return PendingMacBlock(
            holder, reason, since, expires, delivery, showrunner, ci,
            decode_waiting(values.get("waiting_on"), path), words=words, keep=keep,
        )
    if state == "active":
        return ActiveMacBlock(
            holder, reason, since, expires, delivery, showrunner, ci,
            decode_free_message(values.get("free_message"), path), words=words, keep=keep,
        )
    raise StateReadError(f"{path} has an invalid block record")


def read_claim_block(paths: StatePaths) -> MacBlockState:
    """Read the block that refuses new claims until its record is removed."""
    return read_block(paths.block)


def machine_switched_off(target: str) -> bool:
    """Tell whether the machine switch enabled.<target> is off. It is the one switch for a machine (List 2531).

    Off: the queue sends the machine no work, and no sender messages about it. A read fault counts as on.
    """
    try:
        with conf.diagnostics(report=False):
            # Recover a missing switch from the live checkout's history.
            registry = replace(conf.read("build_targets"), repository_allowed=False)
            return not target_config.target_enabled(registry, target,
                                                    missing=conf.UseConfiguredValue.CURRENT, recover_missing=True)
    except ConfigError:
        return False


def blocking_claim_block(paths: StatePaths, session: SubmittingSession,
                         lineage: process_lineage.CallerLineage) -> MacBlockState:
    """Return the block that prevents this session from starting new work."""
    block = read_claim_block(paths)
    if isinstance(block, NoMacBlock) or block_belongs_to(block, session) or claim_state.kept_caller(block.keep, lineage):
        return NO_MAC_BLOCK
    return block


def lift_expired_claim_block(
    paths: StatePaths, session: SubmittingSession, block: PendingMacBlock | ActiveMacBlock,
) -> MacBlockState:
    if utc_now() < block.expires:
        return block
    with locked(paths.control_lock):
        current = blocking_claim_block(paths, session, claim_state.local_lineage(os.getpid()))
        if isinstance(current, NoMacBlock) or utc_now() < current.expires:
            return current
        target = paths.target if paths.registry_selected else ""
        outcome = expire_block(paths, read_config(target), (), current)
        if isinstance(outcome.restore, CiRestoreDue):
            start_watcher(paths)
        return outcome.block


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
    if block.keep:
        record["keep"] = [{"pid": run.pid, "start_time": run.start_time} for run in block.keep]
    if isinstance(block.words, hold_words.HoldWords):
        record["words"] = hold_words.words_record(block.words)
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
    from scripts.lib.user_zone import user_zone

    format_string = "%H:%M %Z" if include_zone else "%H:%M"
    return datetime.fromisoformat(instant).astimezone(user_zone()).strftime(format_string)


def block_time(instant: datetime) -> str:
    from scripts.lib.user_zone import user_zone

    return instant.astimezone(user_zone()).strftime("%a %H:%M %Z")


def message_time(instant: datetime) -> str:
    from scripts.lib.user_zone import user_zone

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
        if paths.platform == "macos":
            name = claim_state.mac_claim_stem(scope.key) if scope.key else quote(scope.name, safe="")
            return paths.claims / f"{name}.json"
        key = eligibility.KnownRepository(scope.name, scope.key).path_key
        return paths.claims / f"{key}.json"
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
        paths.platform == "macos" and isinstance(claim.scope, RepositoryScope)
        and claim_kind(claim.record) is MacClaimKind.MIRROR
        and isinstance(scope, RepositoryScope) and scope.name == claim.scope.name)


class MacClaimKind(Enum):
    MIRROR = "mirror"
    GUEST = "guest"


def claim_kind(record: RunRecord) -> MacClaimKind:
    """Read the claim kind from the claim id. Only a mac-linux guest claim id has the guest prefix."""
    return MacClaimKind.GUEST if record["claim_id"].startswith(MAC_LINUX_CLAIM_ID_PREFIX) else MacClaimKind.MIRROR


def claim_uses_mac_lane(claim: HeldClaim, kind: MacClaimKind) -> bool:
    """Keep unscoped claims in both lanes until they settle."""
    return isinstance(claim.scope, WholeMacScope) or claim_kind(claim.record) is kind


class LaneClaimStatus(Enum):
    """Describe how a claim affects new work on the lane."""

    NO_LIVE_CLAIM = "no live claim"
    RECOVERABLE_CLEANUP = "recoverable cleanup"
    HELD = "held"


def claim_lane_status(paths: StatePaths, claim: HeldClaim, scope: ClaimScope, *,
                      mac_kind: MacClaimKind | WholeMacScope = MacClaimKind.MIRROR,
                      mirror_name: str = "") -> LaneClaimStatus:
    """Check if a live claim holds the lane or allows a cleanup takeover."""
    mac = paths.platform == "macos"
    if mac and isinstance(mac_kind, MacClaimKind) and not claim_uses_mac_lane(claim, mac_kind):
        return LaneClaimStatus.NO_LIVE_CLAIM
    overlaps = (scopes_overlap(claim.scope, scope, mac=mac)
                or (mac and bool(mirror_name) and isinstance(claim.scope, RepositoryScope)
                    and claim.scope.name == mirror_name))
    if not overlaps or not run_is_live(claim.record):
        return LaneClaimStatus.NO_LIVE_CLAIM
    # A kept claim whose owner ended holds only leftovers, so the next run takes over its cleanup.
    # This holds for an ended copy too; a copy whose owner still runs stays held.
    if mac and cleanup_claim_matches(paths, claim, scope) and recoverable_kept_claim(claim.record):
        return LaneClaimStatus.RECOVERABLE_CLEANUP
    return LaneClaimStatus.HELD


def mac_claim_holders(scope: RepositoryScope, claims: tuple[HeldClaim, ...], *,
                      kind: MacClaimKind, mirror_name: str = "") -> tuple[HeldClaim, ...]:
    """Find claims that share a repository or a native Mac mirror."""
    return tuple(claim for claim in claims
                 if claim_uses_mac_lane(claim, kind) and (scopes_overlap(claim.scope, scope, mac=True)
                 or (kind is MacClaimKind.MIRROR and isinstance(claim.scope, RepositoryScope)
                     and claim.scope.name == (mirror_name or scope.name))))


def live_claims(paths: StatePaths) -> tuple[HeldClaim, ...]:
    """Read every claim and remove each one whose owner has ended."""
    claims, retained = claim_state.sweep_mac_replacements(paths, read_claims(paths))
    live: list[HeldClaim] = []
    for claim in claims:
        if (claim.path in retained or run_is_live(claim.record)
                or claim_state.has_saved_lost_mac_fence(paths, claim.path, claim.record)):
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


# The Mac claim idle row on the Alerts page (scripts/alerts/registry.py): the idle claim and the block time warning.
CLAIM_IDLE_ALERT = 4


def send_message(
    target: str,
    summary: str,
    key: str,
    repeat_minutes: float,
    text: str,
) -> bool:
    from scripts.message import session_send

    send_script = Path(os.environ.get("MAC_TEST_SEND", str(session_send.default_send_script()))).expanduser()
    try:
        result = subprocess.run(
            session_send.send_argv("--to", target, "--from", "mac-test", "--summary", summary,
                                   "--key", key, "--repeat-minutes", f"{repeat_minutes:g}",
                                   "--text", text, send_script=send_script, urgent=False),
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
    # A write without a reply can still turn the switch off.
    return ci in ("off_by_this_block", "off_unconfirmed")


def ci_may_still_be_on(ci: CiSwitch) -> bool:
    return ci in ("still_on", "off_unconfirmed")


def replace_ci(
    block: PendingMacBlock | ActiveMacBlock,
    ci: CiSwitch,
) -> PendingMacBlock | ActiveMacBlock:
    return replace(block, ci=ci)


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
    block: PendingMacBlock | ActiveMacBlock | CiRestoreDue,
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


def read_ci_restore(paths: StatePaths) -> CiRestore:
    path = paths.directory / BLOCK_LIFT_FAILURE_FILE
    saved = read_json_object(path)
    if saved is None:
        return NO_CI_RESTORE
    holder = required_string(saved, "holder", path)
    since = aware_timestamp(saved.get("since"), path, "since")
    return CiRestoreDue(holder, decoded_delivery(saved.get("session"), holder, path),
                        decoded_showrunner(saved.get("showrunner"), path), since,
                        aware_timestamp(saved.get("attempted_at", saved.get("since")), path, "attempted_at"),
                        required_string(saved, "gh_error_line", path))


def save_ci_restore(paths: StatePaths, owner: PendingMacBlock | ActiveMacBlock | CiRestoreDue,
                    error: GhFailure) -> CiRestoreDue:
    due = CiRestoreDue(owner.holder, owner.delivery, owner.showrunner, owner.since, utc_now(), error.line)
    write_json(paths.directory / BLOCK_LIFT_FAILURE_FILE, {
        "holder": due.holder, "since": timestamp(due.since), "gh_error_line": due.gh_error_line,
        "attempted_at": timestamp(due.attempted_at),
        "session": due.delivery.name if isinstance(due.delivery, RecordedSession) else None,
        "showrunner": due.showrunner.name if isinstance(due.showrunner, NamedShowrunner) else None,
    })
    return due


def restore_notice(due: CiRestoreDue) -> str:
    return ("The hold ended. The Mac takes queue work. Hana CI on the Mac stays off "
            f"({due.gh_error_line}). Run github-warmup.")


def notify_restore_due(paths: StatePaths, due: CiRestoreDue) -> None:
    send_to_block_recipients(due, "Hana CI on the Mac stays off",
        f"{paths.target}-block-stuck-{timestamp(due.since)}-{timestamp(due.attempted_at)}", CI_RESTORE_MINUTES,
        "Message from mac-test: " + restore_notice(due))


def retry_ci_restore(paths: StatePaths, config: MacTestConfig, due: CiRestore) -> CiRestore:
    if (isinstance(due, NoCiRestoreDue) or not config.ci_repo
            or utc_now() < due.attempted_at + timedelta(minutes=CI_RESTORE_MINUTES)):
        return due
    restored = switch_ci_back(config)
    if isinstance(restored, GhFailure):
        due = save_ci_restore(paths, due, restored)
        notify_restore_due(paths, due)
        return due
    send_to_block_recipients(due, "Mac block lifted", f"{paths.target}-block-expired-{timestamp(due.since)}",
                             1440, "Message from mac-test: CI may use the Mac again.\n" + skipped_ci_runs(config, due.since))
    (paths.directory / BLOCK_LIFT_FAILURE_FILE).unlink()
    return NO_CI_RESTORE


def remove_block(paths: StatePaths, block: PendingMacBlock | ActiveMacBlock) -> None:
    with locked(paths.lock):
        at = utc_now()
        try:
            paths.block.unlink()
        except FileNotFoundError:
            pass
        else:
            record_hold_event("ended", block, at, paths.target)


def end_block(paths: StatePaths, config: MacTestConfig, block: PendingMacBlock | ActiveMacBlock) -> CiRestore:
    if config.ci_repo and ci_needs_restore(block.ci):
        restored = switch_ci_back(config)
        if isinstance(restored, GhFailure):
            due = save_ci_restore(paths, block, restored)
            notify_restore_due(paths, due)
            remove_block(paths, block)
            return due
        (paths.directory / BLOCK_LIFT_FAILURE_FILE).unlink(missing_ok=True)
    remove_block(paths, block)
    return NO_CI_RESTORE


def expire_block(
    paths: StatePaths,
    config: MacTestConfig,
    claims: tuple[HeldClaim, ...],
    block: PendingMacBlock | ActiveMacBlock,
) -> SettleOutcome:
    label = "Mac" if paths.target == "mac" else paths.target
    if not config.ci_repo:
        block = replace_ci(block, "not_configured")
    restore = end_block(paths, config, block)
    if isinstance(restore, CiRestoreDue):
        return SettleOutcome(claims, NO_MAC_BLOCK, restore, NO_PROBLEM, NO_PROBLEM)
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
        NO_CI_RESTORE,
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


def _watcher_command(paths: StatePaths, unit: str, action: Literal["watch", "watch-claim"]) -> list[str]:
    state_overrides: list[str] = []
    if "MAC_TEST_STATE_DIR" in os.environ:
        state_overrides.append(f"--setenv=MAC_TEST_STATE_DIR={target_config.ssh_target_state_directory('mac')}")
    if "BUILD_TARGETS_STATE_DIR" in os.environ:
        state_overrides.append(f"--setenv=BUILD_TARGETS_STATE_DIR={target_config.build_targets_state_root()}")
    environment = [
        f"{name}={value}"
        for name, value in sorted(os.environ.items())
        if (name.startswith("MAC_TEST_") and name != "MAC_TEST_STATE_DIR") or name == "CONF_DIR"
    ]
    return [
        "systemd-run",
        "--user",
        "--collect",
        "--quiet",
        "--no-block",
        "--unit",
        f"{unit}-{os.getpid()}",
        *state_overrides,
        "--",
        "/usr/bin/env",
        f"HOME={os.environ.get('HOME', '')}",
        f"PATH={os.environ.get('PATH', '')}",
        *environment,
        str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).resolve()),
        action,
        *(["--target", paths.target] if paths.registry_selected or paths.target != "mac" else []),
    ]


def start_watcher(paths: StatePaths) -> None:
    if watcher_is_running(paths):
        return
    command = _watcher_command(paths, "mac-test-watch", "watch")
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
    command = _watcher_command(paths, "mac-test-claim-watch", "watch-claim")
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
    from scripts.mac_test import offload, offload_folder_record

    return offload.mirror_selector_script(offload_folder_record.ALL_MIRRORS) + r'''
mirror_pids=$(select_leftovers) || exit 1
process_records=$(ps -axww -o pid=,uid=,comm=) || exit 1
activity_user=$(id -u) || exit 1
executable_records=$(printf '%s\n' "$process_records" | awk -v user="$activity_user" '
    $2 == user {
        executable = $0
        sub(/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+[[:space:]]+/, "", executable)
        name = executable
        sub(/^.*\//, "", name)
        # cargo replaces itself with an external subcommand program, such as cargo-mend.
        compiler = name == "rustc" || name ~ /^cargo(-|$)/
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
    from scripts.buildlog import transfer_bytes
    from scripts.mac_test import mac_transport

    def capture(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False, timeout=10,
        )
        stdout, stderr = result.stdout.decode(), result.stderr.decode()
        ledger = transfer_bytes.active_transfers.get()
        if isinstance(ledger, transfer_bytes.TransferLedger):
            ledger.observe_bytes("ssh_activity", arguments, result.stdout, result.stderr)
        return subprocess.CompletedProcess(arguments, result.returncode, stdout, stderr)

    prefix = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={config.connect_timeout_s:g}", host]
    try:
        result = mac_transport.run_mac_command(prefix, mac_activity_script(), capture,
                                                 marker=mac_transport.MacStatusMarker.RC)
    except subprocess.TimeoutExpired:
        return ActivityCheckFailed("SSH activity check timed out after 10 s")
    except OSError as error:
        return ActivityCheckFailed(f"SSH activity check could not start: {error}")
    except UnicodeError:
        return ActivityCheckFailed("the activity check answer could not be read")
    if isinstance(result, mac_transport.MacCommandUnconfirmed):
        if result.ssh_status:
            return ActivityCheckFailed(" ".join(result.stderr.split()) or f"SSH exited {result.ssh_status}")
        return ActivityCheckFailed("the activity check answer could not be read")
    lines = result.output.splitlines()
    if (result.status != 0 or len(lines) != 2 or not lines[0].startswith("active=")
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


@dataclass
class KeptFenceHolds:
    """When the watcher first saw each kept claim's start fence held, or missing, after its owner ended.

    The watcher keeps these times in memory, so a watcher restart starts each wait again.
    """
    first_seen: dict[tuple[claim_state.ClaimIdentity, int, str, str], datetime]
    fence_missing_since: dict[tuple[claim_state.ClaimIdentity, int, str, str], datetime] = field(default_factory=dict)
    # The last printed reason why each saved lost claim stays.
    lost_claim_reasons: dict[Path, str] = field(default_factory=dict)


def claim_watch_pass(paths: StatePaths, config: MacTestConfig, holds: KeptFenceHolds | None = None) -> bool:
    """Check each kept mirror and share one idle check per host.

    Without holds, the pass starts each fence wait again.
    """
    holds = KeptFenceHolds({}) if holds is None else holds
    from scripts.buildlog import transfer_bytes

    with locked(paths.lock):
        claim_state.recover_lost_mac_retirement(paths)
        claims = read_claims(paths)
        active = {claim.path: claim.record for claim in claims}
        staged: set[Path] = set()
        fences: list[HeldClaim] = []
        for fence in claim_state.read_lost_mac_fences(paths):
            path = paths.claims / fence.claim_file_name
            if (original := active.get(path)) is not None and claim_state.same_lost_mac_fence(original, fence.record):
                staged.add(path)
            elif "remote_host" in fence.record:
                fences.append(fence)
        claims = tuple(claim for claim in claims if claim.path not in staged and run_is_live(claim.record))
    watched = (bool(fences) and watch_lost_mac_fences(paths, tuple(fences), holds)) or bool(staged)
    if paths.platform == "macos":
        # The Mac activity probe cannot see guest work. The guest holder releases its claim.
        claims = tuple(claim for claim in claims
                       if "remote_host" in claim.record or claim_kind(claim.record) is MacClaimKind.MIRROR)
    if not claims:
        return watched
    if paths.platform == "linux":
        # The Linux controller must confirm remote cleanup before claim removal.
        return True
    activity: dict[str, tuple[float, MacActivity]] = {}
    traffic: dict[str, transfer_bytes.TransferLedger] = {}
    for claim in claims:
        host = claim_host(claim.record, config)
        if host not in activity:
            traffic[host] = transfer_bytes.TransferLedger()
            with transfer_bytes.measure_transfers(traffic[host]):
                started = utc_now().timestamp()
                activity[host] = (started, check_mac_activity(config, host))
    now = utc_now()
    work_path = paths.directory / MAC_WORK_OBSERVATIONS
    previous_work: dict[str, object] = {}
    if any(isinstance(answer, ActivityCheckFailed) for _, answer in activity.values()):
        try:
            previous_work = read_json_object(work_path) or {}
        except StateReadError:
            pass
    work: dict[str, object] = {}
    for claim in claims:
        host = claim_host(claim.record, config)
        started, answer = activity[host]
        key = claim_state.pending_start_key(claim_state.claim_identity(claim.record))
        if isinstance(answer, MacActive) and answer.work > 0:
            work[key] = {"host": host, "observed_at": started}
        elif isinstance(answer, ActivityCheckFailed) and key in previous_work:
            work[key] = previous_work[key]
    try:
        if work:
            write_json(work_path, work)
        else:
            work_path.unlink(missing_ok=True)
    except OSError as error:
        print(f"Mac work observation could not be saved: {error}", flush=True)
    for claim in claims:
        host = claim_host(claim.record, config)
        _, answer = activity[host]
        with transfer_bytes.measure_transfers(traffic[host]):
            if watch_claim(paths, config, claim, answer, now, holds):
                watched = True
    return watched


def watch_lost_mac_fences(paths: StatePaths, fences: tuple[HeldClaim, ...], holds: KeptFenceHolds) -> bool:
    """Reconcile each saved fence under the lease for its original mirror.

    Print why a saved lost claim stays, once for each change of the reason, and save the reason for the queue.
    """
    from scripts.copies import copies
    from scripts.mac_test import offload

    pending = False
    reasons: dict[str, str] = {}
    for claim in fences:
        run = claim.record
        assert "remote_host" in run and "mac_watch_origin" in run
        saved = claim_state.saved_mac_repository(run)
        root = MacMirrorRoot(run["mac_watch_origin"]["mirror_root"])
        try:
            with offload.mac_cleanup_lease(saved, run["remote_host"], paths.target, mirror_root=root):
                result = release_exact_claims(paths, run["pid"], claim_state.claim_identity(run), "",
                                              watched_claim=claim, watched_idle=True)
        except (OSError, ValueError, copies.CopyError) as error:
            result = ClaimReleaseRefused(str(error) or type(error).__name__)
        name = (f"claim_id={mirror_diagnostic_text(run['claim_id'], 64)} "
                f"what={json.dumps(mirror_diagnostic_text(run['what'], 64), ensure_ascii=False)}")
        if isinstance(result, ClaimReleaseRefused):
            pending = True
            reasons[claim_state.pending_start_key(claim_state.claim_identity(run))] = mirror_diagnostic_text(
                result.plain_reason or result.reason, LOST_CLAIM_REASON_CHARACTERS)
            reason = mirror_diagnostic_text(result.reason, 600)
            if not reason.startswith("claim_id="):
                reason = f"{name} reason: {reason}"
            if holds.lost_claim_reasons.get(claim.path) != reason:
                holds.lost_claim_reasons[claim.path] = reason
                print(f"Lost Mac claim stays: {reason}", flush=True)
        else:
            _ = holds.lost_claim_reasons.pop(claim.path, None)
            print(f"Lost Mac claim released: {name}", flush=True)
    save_lost_claim_reasons(paths, fences, reasons)
    return pending


def save_lost_claim_reasons(paths: StatePaths, fences: tuple[HeldClaim, ...], reasons: dict[str, str]) -> None:
    """Save the unit and the reason of each lost claim that stays; write only a change."""
    from scripts.lint import memory_admit

    path = paths.directory / LOST_CLAIM_REASONS
    try:
        saved = read_json_object(path) or {}
    except StateReadError:
        saved = {}
    entries: dict[str, object] = {}
    for claim in fences:
        run = claim.record
        key = claim_state.pending_start_key(claim_state.claim_identity(run))
        if key not in reasons:
            continue
        previous = saved.get(key)
        if isinstance(previous, dict) and (unit := cast(dict[str, object], previous).get("unit")):
            entries[key] = {"unit": unit, "reason": reasons[key]}
            continue
        session = run["submitting_session"]
        unit = memory_admit.queue_unit("", session, memory_admit.priority_labels([session]) if session else {})
        # A run without a unit shows its step.
        entries[key] = {"unit": unit or mirror_diagnostic_text(run["what"], 64), "reason": reasons[key]}
    if entries == saved:
        return
    try:
        if entries:
            write_json(path, entries)
        else:
            path.unlink(missing_ok=True)
    except OSError as error:
        print(f"Lost Mac claim reasons could not be saved: {error}", flush=True)


def lost_claim_waits(paths: StatePaths) -> tuple[tuple[HeldClaim, str], ...]:
    """Give the wait text of each lost claim that the watcher could not release."""
    from scripts.build_queue import placement

    saved = read_json_object(paths.directory / LOST_CLAIM_REASONS)
    if not saved:
        return ()
    waits: list[tuple[HeldClaim, str]] = []
    for fence in claim_state.read_lost_mac_fences(paths):
        entry = saved.get(claim_state.pending_start_key(claim_state.claim_identity(fence.record)))
        if isinstance(entry, dict):
            fields = cast(dict[str, object], entry)
            since = local_time(fence.record["since"], include_zone=False)
            waits.append((fence, f"{placement.LOST_MAC_CLAIM_PREFIX}{fields.get('unit')} since {since}: {fields.get('reason')}"))
    return tuple(waits)


def lost_claim_wait(paths: StatePaths, waits: tuple[tuple[HeldClaim, str], ...], scope: ClaimScope) -> str:
    """Give the wait text of the lost claim that holds the Mac lane of a scope, or no text."""
    return next((text for fence, text in waits if claim_blocks_scope(paths, fence, scope)
                 and claim_uses_mac_lane(fence, MacClaimKind.MIRROR)), "")


def watch_claim(
    paths: StatePaths, config: MacTestConfig, claim: HeldClaim, activity: MacActivity, now: datetime,
    holds: KeptFenceHolds,
) -> bool:
    """Apply one activity answer to one claim; return whether it is still watched."""
    run = claim.record
    if "remote_host" in run:
        saved = claim_state.saved_mac_repository(run)
        origin = run.get("mac_watch_origin") if isinstance(saved, claim_state.MacMirrorIdentity) else None
        check_mirror = origin is not None and recoverable_kept_claim(run)
        idle_expired = isinstance(activity, MacIdle) and claim_idle_expired(run, claim.path, config, now)
        if not check_mirror and not idle_expired:
            return apply_claim_activity(paths, config, claim, activity, now, holds, release_remote=False)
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
            restart: offload.MacAttemptRestarted | claim_state.MacRestartNotConfirmed = (
                claim_state.MAC_RESTART_NOT_CONFIRMED)
            if check_mirror and origin is not None and "boot_session_uuid" in origin and paths.platform == "macos":
                answer = _watch_claim_boot(paths, claim, origin)
                if isinstance(answer, offload.MacAttemptRestarted):
                    restart = answer
            return apply_claim_activity(paths, config, claim, activity, now, holds,
                                        release_remote=True, check_mirror=check_mirror, restart=restart)
    return apply_claim_activity(paths, config, claim, activity, now, holds, release_remote=False)


def _watch_claim_boot(paths: StatePaths, claim: HeldClaim, origin: claim_state.MacWatchOrigin
                      ) -> offload.MacAttemptSameBoot | offload.MacAttemptRestarted | offload.MacReconnectIdentityUnavailable:
    """Read the saved attempt's boot on the configured host."""
    from scripts.mac_test import eligibility, offload

    try:
        settings = eligibility.probe_settings(conf.read(config_path(paths.target)))
        if settings.host != claim.record.get("remote_host"):
            return offload.MacReconnectProbeRefused(detail="the configured host differs from the saved host")
        deadline = time.monotonic() + settings.probe_timeout_s
        controller = offload.ProcessController()
        controller.claim_identity = claim_state.claim_identity(claim.record)
        controller.claim_scope_key = claim_state.claim_fence_scope_key(claim.path, claim.record)
        controller.mac_attempt_boot = claim_state.mac_attempt_boot(origin["machine_id"], origin.get("boot_session_uuid"))
        return offload.reconnect_mac_attempt(controller, settings, paths.target, deadline, watching_claim=True)
    except (OSError, ValueError) as error:
        return offload.MacReconnectProbeRefused(detail=str(error))


def claim_idle_expired(run: RunRecord, path: Path, config: MacTestConfig, now: datetime) -> bool:
    return ("idle_since" in run and now - aware_timestamp(run["idle_since"], path, "idle_since")
            >= timedelta(minutes=config.claim_idle_minutes))


def apply_claim_activity(
    paths: StatePaths, config: MacTestConfig, claim: HeldClaim, activity: MacActivity, now: datetime,
    holds: KeptFenceHolds, *, release_remote: bool, check_mirror: bool = False,
    restart: offload.MacAttemptRestarted | claim_state.MacRestartNotConfirmed = claim_state.MAC_RESTART_NOT_CONFIRMED,
) -> bool:
    """Check the saved claim again before updating or releasing it."""
    from scripts.buildlog import transfer_bytes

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
            print(f"Mac claim activity check failed: {activity.reason}", flush=True)
        else:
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
        restarted = not isinstance(restart, claim_state.MacRestartNotConfirmed)
        if (isinstance(activity, ActivityCheckFailed) and not restarted
                and not (check_mirror and current.get("cleanup_given_back"))):
            return True
        idle_release = (isinstance(activity, MacIdle) and claim_idle_expired(current, claim.path, config, now)
                        and ("remote_host" not in current or release_remote))
    mirror_ended = False
    owner_gone = False
    if check_mirror:
        owner = claim_owner(current)
        missing_since = holds.fence_missing_since.get(owner)
        # The start fence of an ended owner stays missing: no start can come, so the claim is released
        # also while other runs use the Mac (L3119).
        owner_gone = (missing_since is not None
                      and now - missing_since >= timedelta(minutes=config.kept_run_cleanup_minutes))
        try:
            result = release_exact_claims(paths, current["pid"], claim_state.claim_identity(current), "",
                                          watched_claim=claim, watched_idle=idle_release or owner_gone, restart=restart)
        except (OSError, ValueError) as error:
            result = ClaimReleaseRefused(str(error))
        if isinstance(result, ClaimReleaseRefused) and result.fence_missing:
            _ = holds.fence_missing_since.setdefault(owner, now)
        else:
            _ = holds.fence_missing_since.pop(owner, None)
        if isinstance(result, ClaimReleaseRefused):
            if restarted:
                print(f"Mac claim restart cleanup kept the claim: {result.reason}", flush=True)
                return True
            if not result.idle_only:
                if not result.fence_missing:
                    print(f"Mac claim mirror check kept the claim: {result.reason}", flush=True)
                    end_kept_fence_holders(paths, config, claim.path, current, result.fence_holders, now, holds)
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
    reason = ("the Mac restarted" if restarted else "the run left its mirror" if mirror_ended
              else f"its run ended and left nothing on the Mac for {config.kept_run_cleanup_minutes:g} minutes"
              if owner_gone and not idle_release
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
    if "holder_session" in current and switch.allowed(CLAIM_IDLE_ALERT):
        _ = send_message(
            f"session:{current['holder_session']}", "Mac claim released",
            f"mac-claim-idle-{current['pid']}-{current['since']}", 0, text,
        )
    return False


KEPT_FENCE_END_PROGRAM = '''import os, pathlib, signal, sys, time

deadline = time.monotonic() + float(sys.argv[2])

def remaining():
    return max(0.0, deadline - time.monotonic())

if mac_machine_id(remaining()) != sys.argv[3]:
    sys.exit("the Mac identity changed")
path = pathlib.Path.home() / bytes.fromhex(sys.argv[1]).decode()

def signal_holders(number, name):
    holders = fence_holders(path, remaining())
    for pid, command in holders.items():
        try:
            os.kill(int(pid), number)
        except ProcessLookupError:
            continue
        print("fence_holder_signalled=" + name + " " + pid.decode() + " " + command, flush=True)
    return holders

try:
    if signal_holders(signal.SIGTERM, "TERM"):
        time.sleep(1)
        if signal_holders(signal.SIGKILL, "KILL"):
            time.sleep(1)
    count = len(fence_holders(path, remaining()))
except OSError as error:
    sys.exit(str(error))
print("leftovers=" + str(count))
print("rc=0")
'''


def kept_fence_end_command(fence: Path, timeout_s: float, machine_id: str) -> str:
    """End each process that holds the exact start fence on the Mac with machine_id, then count the holders left."""
    from scripts.mac_test import offload

    program = offload.FENCE_HOLDER_PROGRAM + offload.MAC_MACHINE_ID_PROGRAM + KEPT_FENCE_END_PROGRAM
    return shlex.join(["python3", "-c", program, str(fence).encode().hex(), str(timeout_s), machine_id])


def end_kept_fence_holders(paths: StatePaths, config: MacTestConfig, path: Path, record: RunRecord,
                           holders: tuple[FenceHolder, ...], now: datetime, holds: KeptFenceHolds) -> None:
    """End the Mac processes that still hold a kept claim's start fence after its owner ended.

    The fence file is named by the claim identity, so each holder is a process of this claim's dispatch.
    The wait starts when the watcher first sees the fence held after the owner ended.
    """
    owner = claim_owner(record)
    origin = record.get("mac_watch_origin")
    if not holders or origin is None or "remote_host" not in record or not claim_state.claim_owner_ended(record):
        _ = holds.first_seen.pop(owner, None)
        return
    first_seen = holds.first_seen.setdefault(owner, now)
    if now - first_seen < timedelta(minutes=config.kept_run_cleanup_minutes):
        return
    from scripts.mac_test import eligibility, offload, offload_folder_record

    identity = claim_state.claim_identity(record)
    scope_key = claim_state.claim_fence_scope_key(path, record)
    fence = offload.start_fence_relative(identity, paths.target, scope_key=scope_key).with_suffix(".lock")
    connection = eligibility.read_connection_settings(config_path(paths.target))
    observed = offload.read_leftovers(connection, record["remote_host"],
                                      kept_fence_end_command(fence, connection.leftover_timeout_s, origin["machine_id"]),
                                      paths.target)
    prefix = "fence_holder_signalled="
    signalled = [mirror_diagnostic_text(line.removeprefix(prefix), 80)
                 for line in observed.output.splitlines() if line.startswith(prefix)]
    result = observed.result
    remaining = ""
    if isinstance(result, offload_folder_record.LeftoversRemain):
        remaining = f" remaining={result.count}" if isinstance(result.count, int) else " remaining=unresolved"
    elif isinstance(result, offload_folder_record.LeftoverCheckFailed):
        remaining = " detail=" + json.dumps(mirror_diagnostic_text(result.reason, 120), ensure_ascii=False)
    what = json.dumps(mirror_diagnostic_text(record["what"], 64), ensure_ascii=False)
    print(f"Mac claim watcher ended the start fence holders of an ended owner: "
          + f"claim_id={mirror_diagnostic_text(record['claim_id'], 64)} pid={record['pid']} what={what} "
          + f"held_minutes={(now - first_seen).total_seconds() / 60:.0f} "
          + f"signalled={json.dumps(', '.join(signalled) or 'none', ensure_ascii=False)} "
          + f"result={type(result).__name__}{remaining}", flush=True)


def source_revision() -> str:
    """Return the Git revision of the installed scripts, or an empty string when Git cannot read it."""
    try:
        result = subprocess.run(["git", "-C", str(Path(__file__).resolve().parents[2]), "rev-parse", "--verify", "HEAD"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def command_watch_claim(paths: StatePaths, config: MacTestConfig) -> int:
    with ExitStack() as watcher_lock:
        acquired = watcher_lock.enter_context(lock_if_available(paths.claim_watch_lock))
        if not acquired:
            return 0
        holds = KeptFenceHolds({})
        started_revision = source_revision()
        while True:
            try:
                if not claim_watch_pass(paths, config, holds):
                    with locked(paths.lock):
                        if (not any(run_is_live(claim.record) for claim in read_claims(paths))
                                and not claim_state.read_lost_mac_fences(paths)):
                            # A new claimant must see the watcher lock released.
                            watcher_lock.close()
                            return 0
            except (OSError, StateReadError) as error:
                print(f"Mac claim state unreadable: {error}", flush=True)
            time.sleep(config.claim_poll_seconds)
            if started_revision and source_revision() not in ("", started_revision):
                # A long watcher keeps the code it started with: load the merged code in a new process (L3092).
                watcher_lock.close()
                os.execv(sys.executable, sys.orig_argv)


def pending_with_wait(
    block: PendingMacBlock,
    waiting_on: WaitingOn,
) -> PendingMacBlock:
    return replace(block, waiting_on=waiting_on)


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
        words=block.words, keep=block.keep,
    )


def mark_free_message_sent(block: ActiveMacBlock) -> ActiveMacBlock:
    return replace(block, free_message=FREE_MESSAGE_SENT)


def kept_run_wait(block: PendingMacBlock) -> str:
    count = sum(process_lineage.process_start_time(run.pid) == run.start_time for run in block.keep)
    if not count:
        return ""
    return f"waits for {count} {'run' if count == 1 else 'runs'} that already started"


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
    pending = read_ci_restore(paths)
    if (not isinstance(block, NoMacBlock) and isinstance(pending, CiRestoreDue)
            and pending.since == block.since and pending.holder == block.holder):
        # Repeat the same message key if the previous process stopped during delivery.
        notify_restore_due(paths, pending)
        remove_block(paths, block)
        block = NO_MAC_BLOCK
    if isinstance(block, NoMacBlock):
        restore = retry_ci_restore(paths, config, pending)
        if isinstance(restore, CiRestoreDue) and not watcher_holds_lock:
            start_watcher(paths)
        return SettleOutcome(claims, NO_MAC_BLOCK, restore, NO_PROBLEM, NO_PROBLEM)
    now = utc_now()
    if now >= block.expires:
        outcome = expire_block(paths, config, claims, block)
        if not watcher_holds_lock and isinstance(outcome.restore, CiRestoreDue):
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
        # A holder claim alone needs no message. A kept run still needs one when it ends.
        message_needed = activation_message_needed and (bool(block.keep) or not claims)
        if waiting_claims or kept_run_wait(block):
            what = waiting_claims[0].record["what"] if waiting_claims else "The runs that already started"
            block = pending_with_wait(block, WaitingOnLocalRun(what))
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

    if block.expires - now <= timedelta(minutes=config.block_warn_minutes) and switch.allowed(CLAIM_IDLE_ALERT):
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
        NO_CI_RESTORE,
        ci_problem,
        waiting_problem,
    )


def block_duration(raw: str) -> BlockDuration:
    try:
        value = float(raw)
    except ValueError:
        return INVALID_BLOCK_DURATION
    if not math.isfinite(value) or value <= 0:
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
    _, mirror_number = claim_state.legacy_linux_claim_name(path)
    slot = (f"slot: {mirror_number}",) if mirror_number != 1 else ()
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
    if kept["pid"] != args.pid or kept["proc_start"] != proc_start.start:
        kept["cleanup_previous_pid"] = kept["pid"]
        kept["cleanup_previous_proc_start"] = kept["proc_start"]
    kept["pid"] = args.pid
    kept["proc_start"] = proc_start.start
    kept["submitting_session"] = claim_state.session_id(session)
    kept["cleanup_pending"] = True
    _ = kept.pop("cleanup_given_back", None)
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
        claim_state.recover_lost_mac_retirement(paths)
        claims = live_claims(paths)
        fences = claim_state.read_lost_mac_fences(paths)
    except ClaimStateUnreadable as error:
        return unreadable_claim(error.path)
    for fence in fences:
        if paths.platform == "macos" and isinstance(scope, RepositoryScope) and not claim_uses_mac_lane(fence, mac_kind):
            continue
        if claim_blocks_scope(paths, fence, scope):
            start_claim_watcher(paths)
            return ClaimBusy(fence.record)
    if isinstance(replaces, _VerifiedMacReservation):
        claims = tuple(claim for claim in claims if claim.path != replaces.path)
    overlapping = tuple(claim for claim in claims if scopes_overlap(claim.scope, scope, mac=paths.platform == "macos")
        and (paths.platform != "macos" or not isinstance(scope, RepositoryScope) or claim_uses_mac_lane(claim, mac_kind)))
    identity = claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt)
    try:
        block = blocking_claim_block(paths, session, claim_state.local_lineage(args.pid))
    except (OSError, StateReadError):
        return unreadable_claim(paths.block)
    for claim in overlapping:
        record = claim.record
        if ("remote_host" in record and "replaced_reservation" not in record and record.get("cleanup_pending")
                and record["pid"] == args.pid and claim_state.claim_identity(record) == identity
                and claim_state.cleanup_scope_is_known(paths, claim)
                and not run_is_kept(record)):
            return finished_claim(args, record, claim.path)
    if paths.platform == "macos" and isinstance(scope, RepositoryScope) and isinstance(block, NoMacBlock):
        mirror = mac_repository.mirror_name if isinstance(mac_repository, claim_state.MacMirrorIdentity) else ""
        overlapping = mac_claim_holders(scope, claims, kind=mac_kind, mirror_name=mirror)
    if paths.platform == "linux" and isinstance(block, NoMacBlock):
        for claim in overlapping:
            record = claim.record
            if (record["pid"] == args.pid and recorded_worktree_matches(record["worktree"], Path(args.worktree))
                    and claim_state.claim_identity(record) == identity and not run_is_kept(record)):
                if reserve_wait and "remote_host" not in record:
                    claim_state.save_wait_location(paths, identity,
                                                   claim_state.WaitReservationLocation.for_claim(claim.path, record))
                return finished_claim(args, record, claim.path)
    try:
        from scripts.mac_test.eligibility import KnownRepository

        registry = conf.read("build_targets")
        target = "mac-linux" if mac_kind is MacClaimKind.GUEST else paths.target
        # Admission checks the switch when it authorizes an assigned Mac start.
        assigned_mac = (paths.platform == "macos" and mac_kind is MacClaimKind.MIRROR
                        and not isinstance(assignment, UnassignedClaim)
                        and assignment.destination.provider == "mac" and assignment.destination.target == paths.target)
        if (not target_config.target_enabled(registry, target) and not assigned_mac
                or isinstance(scope, RepositoryScope) and isinstance(target_config.lane_limit(registry, target,
                    KnownRepository(scope.name, scope.key).policy_name), target_config.ClosedLane)):
            return ClaimDenied(12, f"The {target} lane is off")
    except ConfigError as error:
        return ClaimDenied(12, str(error), to_stderr=True)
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
    # A copy gives way to new work. It keeps the claim when the new request is a copy.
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
    path = claim_path(paths, scope)
    if isinstance(mac_repository, claim_state.MacMirrorIdentity) and isinstance(scope, RepositoryScope):
        prefix = MAC_LINUX_CLAIM_ID_PREFIX if mac_kind is MacClaimKind.GUEST else ""
        selected_repository = mac_repository.for_new_claim(prefix=prefix)
        if mac_kind is MacClaimKind.MIRROR and any(
                claim.path == paths.claims / selected_repository.claim_file and not claim_uses_mac_lane(claim, mac_kind)
                for claim in claims):
            # A guest from older code can still hold the original claim file.
            selected_repository = mac_repository.for_new_claim(prefix="native-")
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
        scope = RepositoryScope(scope.name, repository.key)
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
    all_claims = owners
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
    # A reservation grants capacity. A later block still prevents new work.
    # Retained remote work keeps its cleanup path.
    if "remote_host" not in claim.record:
        mac_kind = claim_kind(claim.record) if isinstance(claim.scope, RepositoryScope) else WHOLE_MAC
        for other in all_claims:
            # An unrelated claim still holds the lane when its cleanup can transfer.
            if (other.path != claim.path
                    and claim_lane_status(paths, other, scope, mac_kind=mac_kind) is not LaneClaimStatus.NO_LIVE_CLAIM):
                return ClaimBusy(other.record)
        try:
            block = blocking_claim_block(paths, session, claim_state.local_lineage(args.pid))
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
    # The runner needs the ended owner's identity if cleanup cannot finish.
    _ = record.pop("cleanup_request_id", None)
    cleanup_only = record.get("cleanup_pending") is True
    if not cleanup_only:
        record["worktree"] = str(claim_worktree_path(record["worktree"]))
    write_json(claim.path, record)
    return finished_claim(args, record, claim.path, adopted=True)


def command_claim_wait(args: CliArguments, paths: StatePaths, *, kind: str = "",
                       session: SubmittingSession | claim_state.CallingSession = claim_state.CALLING_SESSION,
                       assignment: placement.PlacementAssignment | UnassignedClaim = UNASSIGNED_CLAIM) -> int:
    """Reserve a claim for a live local wait without starting remote work."""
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
        if destination.provider == "ssh" and not isinstance(scope, RepositoryScope):
            return 12
        if paths.platform == "macos" and isinstance(scope, RepositoryScope) and not args.from_pid:
            if not isinstance(mac_repository, claim_state.MacMirrorIdentity):
                print(claim_state.MAC_HISTORY_KEY_UNAVAILABLE)
                return claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS
            if scope.key and claim_state.mac_claim_key(scope.key) != claim_state.mac_claim_key(mac_repository.key):
                print("the assigned Mac repository has changed", file=sys.stderr)
                return 12
            # Keep the mirror file name for an assignment from an older client.
            scope = RepositoryScope(scope.name, mac_repository.key)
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
class FenceHolder:
    """A Mac process that holds the remote start fence of a claim."""
    pid: int
    command: str


@dataclass(frozen=True)
class ClaimReleaseRefused:
    """The reason explains why the claim release was refused."""
    reason: str
    fence_missing: bool = False
    idle_only: bool = False
    # The processes that held the exact start fence when the watched check found it held.
    fence_holders: tuple[FenceHolder, ...] = ()
    # A reason with protocol fields also gives the reason in plain words.
    plain_reason: str = ""


def held_fence_holders(identity: claim_state.ClaimIdentity, output: str) -> tuple[FenceHolder, ...]:
    """Read the holders of a start fence that the watched check found held."""
    key = claim_state.pending_start_key(identity)
    lines = output.splitlines()
    if f"dispatch_start_pending_mac={key}" not in lines:
        return ()
    prefix = f"dispatch_start_holder={key} "
    holders: list[FenceHolder] = []
    for line in lines:
        if line.startswith(prefix):
            pid, _, command = line.removeprefix(prefix).partition(" ")
            if pid.isascii() and pid.isdecimal():
                holders.append(FenceHolder(int(pid), command))
    return tuple(holders)


CLAIM_RELEASE_DEADLINE_EXPIRED = "the claim release deadline expired"
REMOTE_WORK_NOT_ENDED = "the remote work of the claim has not ended"
LOST_CLAIM_REASON_CHARACTERS = 120


def mirror_diagnostic_text(value: str, limit: int) -> str:
    """Redact and shorten journal text."""
    from scripts.aws_target.admin_secrets import redact

    text = " ".join("".join(char if char.isprintable() else " " for char in redact(value)).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def watched_mirror_refusal(record: RunRecord, identity: claim_state.ClaimIdentity,
                           observation: offload.LeftoverObservation) -> str:
    """Report the result and protocol fields of a refused check."""
    from scripts.mac_test import offload, offload_folder_record

    lines = observation.output.splitlines()
    fields = {"leftovers": "missing", "rc": "missing"}
    for line in lines:
        name, separator, value = line.partition("=")
        if separator and name in fields:
            digits = value.removeprefix("-")
            fields[name] = value if len(digits) <= 12 and digits.isascii() and digits.isdecimal() else "invalid"
    claim_id = mirror_diagnostic_text(record["claim_id"], 64)
    what = json.dumps(mirror_diagnostic_text(record["what"], 64), ensure_ascii=False)
    result = observation.result
    reason = (f"claim_id={claim_id} pid={record['pid']} what={what} result={type(result).__name__} "
              f"leftovers={fields['leftovers']} rc={fields['rc']}")
    if isinstance(result, offload_folder_record.LeftoverCheckFailed):
        reason += " detail=" + json.dumps(mirror_diagnostic_text(result.reason, 120), ensure_ascii=False)
    elif isinstance(result, offload_folder_record.LeftoversRemain):
        count = str(result.count) if isinstance(result.count, int) else "unresolved"
        reason += f" count={mirror_diagnostic_text(count, 16)}"
    if any(line.startswith(("dispatch_start_settled=", "dispatch_start_missing=", "dispatch_start_pending=",
                            "dispatch_start_pending_mac=", "dispatch_start_holder=")) for line in lines):
        fence_reason = offload.start_fence_reason(identity, observation.output) or "the remote start fence settled"
        reason += " fence=" + json.dumps(mirror_diagnostic_text(fence_reason, 120), ensure_ascii=False)
    return reason


def plain_mirror_refusal(identity: claim_state.ClaimIdentity, observation: offload.LeftoverObservation) -> str:
    """Say in plain words why a watched check did not release its claim."""
    from scripts.mac_test import offload, offload_folder_record

    if isinstance(observation.result, offload_folder_record.LeftoverCheckFailed):
        return observation.result.reason
    if isinstance(observation.result, offload_folder_record.LeftoversRemain):
        return REMOTE_WORK_NOT_ENDED
    return offload.start_fence_reason(identity, observation.output) or REMOTE_WORK_NOT_ENDED


def same_cleanup_claim(current: RunRecord, record: RunRecord) -> bool:
    return (claim_owner(current) == claim_owner(record)
            and current.get("remote_host") == record.get("remote_host")
            and current.get("mac_repository") == record.get("mac_repository")
            and current.get("mac_watch_origin") == record.get("mac_watch_origin"))


def release_exact_claims(
    paths: StatePaths, pid: int, identity: claim_state.ClaimIdentity, settings: str, *,
    provider_lock_held: bool = False, remote_work: EndStoppedWork | KeepRemoteWork = KEEP_REMOTE_WORK,
    finish_wait: bool = False,
    release_deadline: claim_state.ClaimReleaseDeadline | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
    watched_claim: HeldClaim | None = None, watched_idle: bool = False,
    expected_owner: claim_state.ClaimProcessOwner | None = None,
    restart: offload.MacAttemptRestarted | claim_state.MacRestartNotConfirmed = claim_state.MAC_RESTART_NOT_CONFIRMED,
) -> ClaimsReleased | ClaimReleaseRefused:
    """Release the claims that pid holds under identity, after their remote start fence settles.

    A provider lock wait past release_deadline raises OperationDeadlineExpired.
    """
    lock_deadline = (release_deadline.expires_at if isinstance(release_deadline, claim_state.ClaimReleaseDeadline)
                     else worker_lifecycle.NO_LOCK_DEADLINE)

    def provider_lock() -> AbstractContextManager[None]:
        return nullcontext() if provider_lock_held else locked(paths.lock, deadline=lock_deadline)

    with provider_lock():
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
            if (isinstance(record, dict) and record["pid"] == pid and claim_state.claim_identity(record) == identity
                    and (expected_owner is None or expected_owner.matches(record))):
                if claim_state.has_saved_lost_mac_fence(paths, path, record):
                    return ClaimReleaseRefused("the lost claim is pending retirement")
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
        origin = record.get("mac_watch_origin")
        stop_mac_groups = paths.platform == "macos" and isinstance(remote_work, EndStoppedWork)
        with ExitStack() as cleanup:
            if stop_mac_groups and "remote_host" in record:
                from scripts.copies import copies
                from scripts.mac_test import offload

                try:
                    cleanup.enter_context(offload.mac_cleanup_lease(
                        saved, record["remote_host"], paths.target,
                        mirror_root=MacMirrorRoot(origin["mirror_root"]) if origin is not None else None))
                except copies.BusyRemoteMirror:
                    return ClaimReleaseRefused("the cleanup lease is busy")
                except copies.CopyError as error:
                    return ClaimReleaseRefused(f"the cleanup lease is unavailable: {error}")
            pending = claim_state.claim_pending_start(paths, path, record)
            fence_pending = pending.exists()
            if "remote_host" in record and (fence_pending or stop_mac_groups or watched_claim is not None):
                # Only remote work loads offload, so a local release starts light.
                from scripts.mac_test import eligibility, offload, offload_folder_record

                scope_key = claim_state.claim_fence_scope_key(path, record)
                if isinstance(remote_work, EndStoppedWork):
                    with provider_lock():
                        current = read_run(path)
                        if isinstance(current, NoRun) or not same_cleanup_claim(current, record):
                            return ClaimReleaseRefused("the exact claim changed before cleanup")
                        if stop_mac_groups and not claim_state.claim_owner_ended(current):
                            return ClaimReleaseRefused("the stopped claim owner has not ended")
                connection = eligibility.read_connection_settings(Path(settings) if settings else config_path(paths.target))
                if isinstance(remote_work, EndStoppedWork):
                    if stop_mac_groups:
                        fence = (offload.start_fence_relative(identity, paths.target, scope_key=scope_key)
                                 .with_suffix(".lock") if fence_pending else None)
                        command = offload.leftover_check_script(
                            offload.mac_cleanup_scope(saved), paths.target, 1, fence=fence,
                            mode=offload.LeftoverCheckMode.STOP_FENCE_GROUPS,
                            mirror_root=MacMirrorRoot(origin["mirror_root"]) if origin is not None else None)
                    else:
                        _, slot = claim_state.legacy_linux_claim_name(path)
                        command = offload.leftover_check_script(
                            remote_work.repository, paths.target, slot, mode=offload.LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES)
                    command += "\n"
                else:
                    command = ""
                if watched_claim is not None:
                    if origin is None or not isinstance(saved, claim_state.MacMirrorIdentity):
                        return ClaimReleaseRefused("the saved Mac or mirror is unavailable", idle_only=True)
                    machine_id = origin["machine_id"]
                    mode = offload.LeftoverCheckMode.OBSERVE
                    if isinstance(restart, offload.MacAttemptRestarted):
                        if (restart.boot.machine_id != machine_id or "boot_session_uuid" not in origin
                                or origin["boot_session_uuid"] == restart.boot.session_uuid
                                or not recoverable_kept_claim(record)):
                            return ClaimReleaseRefused("the saved claim does not match the confirmed restart")
                        mode = offload.LeftoverCheckMode.OBSERVE_RESTARTED_MIRROR
                    root = MacMirrorRoot(origin["mirror_root"])
                    fence = offload.start_fence_relative(identity, paths.target, scope_key=scope_key).with_suffix(".lock")
                    observation = offload.leftover_check_script(offload.mac_cleanup_scope(saved), paths.target,
                                                                fence=fence, mode=mode, mirror_root=root)
                    command = offload.start_fence_command(identity, paths.target, settle=True, scope_key=scope_key,
                        report_holders=True, leftover_observation=(observation, connection.leftover_timeout_s, machine_id),
                        restart=restart)
                elif fence_pending:
                    if isinstance(remote_work, EndStoppedWork):
                        # The suffix preserves the final newline in command substitution.
                        command = "leftover_reply=$(\n(\n" + command + ") && printf .\n) || exit $?\n"
                    if stop_mac_groups:
                        command += 'if [ "$leftover_reply" = "$(printf \'leftovers=0\\nrc=0\\n.\')" ]; then\n'
                    command += offload.start_fence_command(identity, paths.target, settle=True, scope_key=scope_key,
                                                         report_holders=paths.platform == "macos") + "\n"
                    if stop_mac_groups:
                        command += "fi\n"
                    if isinstance(remote_work, EndStoppedWork):
                        command += 'printf \'%s\' "${leftover_reply%.}"\n'
                if stop_mac_groups and origin is not None:
                    check_mac = offload.MAC_MACHINE_ID_PROGRAM + '''import sys
actual = mac_machine_id(float(sys.argv[2]))
if actual != sys.argv[1]:
    sys.exit("the Mac identity changed" if actual else "the Mac identity is unavailable")
'''
                    guard = shlex.join(["python3", "-c", check_mac, origin["machine_id"],
                                        str(connection.leftover_timeout_s)])
                    command = guard + " || exit $?\n" + command
                if watched_claim is None and isinstance(remote_work, KeepRemoteWork):
                    # This status confirms fence settlement. It does not count processes.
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
                    receipt = ["leftovers=0", "rc=0"]
                    fence_missing = (isinstance(observed.result, offload_folder_record.LeftoversEnded)
                                     and lines == [identity_reply + machine_id, f"dispatch_start_missing={key}", *receipt])
                    if fence_missing:
                        if not watched_idle and isinstance(restart, claim_state.MacRestartNotConfirmed):
                            return ClaimReleaseRefused("the exact start fence is missing", fence_missing=True)
                    elif not isinstance(observed.result, offload_folder_record.LeftoversEnded) or lines != [
                            identity_reply + machine_id, f"dispatch_start_settled={key}", *receipt]:
                        return ClaimReleaseRefused(watched_mirror_refusal(record, identity, observed),
                                                   fence_holders=held_fence_holders(identity, observed.output),
                                                   plain_reason=plain_mirror_refusal(identity, observed))
                elif stop_mac_groups and isinstance(observed.result, offload_folder_record.LeftoverCheckFailed):
                    return ClaimReleaseRefused(observed.result.reason)
                elif fence_pending and (not stop_mac_groups or isinstance(observed.result, offload_folder_record.LeftoversEnded)):
                    reason = offload.start_fence_reason(identity, observed.output)
                    if reason is not None:
                        return ClaimReleaseRefused(reason)
                if not isinstance(observed.result, offload_folder_record.LeftoversEnded):
                    return ClaimReleaseRefused(REMOTE_WORK_NOT_ENDED)
            with provider_lock():
                if isinstance(release_deadline, claim_state.ClaimReleaseDeadline) and release_deadline.remaining() <= 0:
                    return ClaimReleaseRefused(CLAIM_RELEASE_DEADLINE_EXPIRED)
                # The watcher can update its fields during cleanup.
                current = read_run(path)
                if isinstance(current, NoRun) or claim_owner(current) != claim_owner(record):
                    return ClaimReleaseRefused("the exact claim changed during cleanup")
                if watched_claim is not None and not same_cleanup_claim(current, watched_claim.record):
                    return ClaimReleaseRefused("the exact claim changed during cleanup")
                if claim_state.has_saved_lost_mac_fence(paths, path, current):
                    return ClaimReleaseRefused("the lost claim is pending retirement")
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
    try:
        with provider_lock():
            block_present = not isinstance(read_block(paths.block), NoMacBlock)
    except worker_lifecycle.OperationDeadlineExpired:
        # The claims are gone, so the watcher reads the block itself.
        block_present = True
    if block_present:
        start_watcher(paths)
    return ClaimsReleased(len(owned), tuple(transfers), fence_missing=fence_missing)


def print_claim_release(released: ClaimsReleased) -> None:
    if released.transfers:
        print("copy_bytes=" + json.dumps(list(released.transfers)))


def command_give_back(args: CliArguments, paths: StatePaths) -> int:
    """Give a taken-over claim back to its ended owner after a failed cleanup.

    The claim then shows an ended owner again, so the watcher rechecks the Mac
    each pass and one next step can take over the cleanup.
    """
    identity = claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt)
    start = process_identity.process_start(args.pid)
    if isinstance(start, process_identity.Unreadable):
        print(f"cannot give back: process {args.pid} start is unreadable", file=sys.stderr)
        return 12
    if isinstance(start, process_identity.Started):
        with locked(paths.lock):
            for claim in read_claims(paths):
                record = claim.record
                if ("remote_host" not in record or record.get("cleanup_pending") is not True
                        or "replaced_reservation" in record or "cleanup_previous_pid" not in record
                        or "cleanup_previous_proc_start" not in record
                        or claim_state.claim_identity(record) != identity
                        or record["pid"] != args.pid or record["proc_start"] != start.start):
                    continue
                given: RemoteJobClaim = {**record, "pid": record["cleanup_previous_pid"],
                                         "proc_start": record["cleanup_previous_proc_start"],
                                         "cleanup_given_back": True}
                _ = given.pop("cleanup_previous_pid")
                _ = given.pop("cleanup_previous_proc_start")
                _ = given.pop("cleanup_request_id", None)
                write_json(claim.path, given)
                print("given back")
                return 0
    print(f"cannot give back: process {args.pid} holds no taken-over claim", file=sys.stderr)
    return 12


def command_release(args: CliArguments, paths: StatePaths, *, provider_lock_held: bool = False,
                    finish_wait: bool = False) -> int:
    deadline = args.deadline_monotonic
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("the claim release deadline must be finite")
    release_deadline = (claim_state.ClaimReleaseDeadline(deadline) if deadline is not None
                        else conf.UseConfiguredValue.CURRENT)
    try:
        released = release_exact_claims(paths, args.pid, claim_state.ClaimIdentity(args.claim_id, args.episode, args.attempt),
                                        args.settings, provider_lock_held=provider_lock_held, finish_wait=finish_wait,
                                        release_deadline=release_deadline)
    except worker_lifecycle.OperationDeadlineExpired:
        released = ClaimReleaseRefused(CLAIM_RELEASE_DEADLINE_EXPIRED)
    if isinstance(released, ClaimReleaseRefused):
        print(f"cannot release: {released.reason}", file=sys.stderr)
        return 12
    print_claim_release(released)
    return 0


def free_now(
    paths: StatePaths, settings: Path | eligibility.DefaultMacSettings, repo_root: Path, copy: bool = False,
    *, session: SubmittingSession | claim_state.CallingSession = claim_state.CALLING_SESSION,
    lineage: process_lineage.CallerLineage | claim_state.CallingSession = claim_state.CALLING_SESSION,
    configuration: conf.ConfigRead | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
    mac_kind: MacClaimKind = MacClaimKind.MIRROR,
    mac_repository: claim_state.MacMirrorIdentity | WholeMacScope | claim_state.ResolveMacRepository
    = claim_state.RESOLVE_MAC_REPOSITORY,
    mac_scope: ClaimScope | claim_state.ResolveMacRepository = claim_state.RESOLVE_MAC_REPOSITORY,
    recover_mac_backoff: bool = False,
    switch_check: target_config.MacSwitchCheck = target_config.MacSwitchCheck.BEFORE_CLAIM,
) -> FreeNowAnswer:
    """Whether a claim for repo_root's repository made now could start a Mac run.

    Read local records without taking the claim lock.
    Mirror runs can replace a test copy and take over a kept claim for cleanup.
    Guest runs skip the mirror checks.
    """
    from scripts.mac_test import eligibility
    from scripts.buildlog import repository

    registry = target_config.read_registry()
    guest = paths.platform == "macos" and mac_kind is MacClaimKind.GUEST
    if paths.target == eligibility.MAC_LINUX_TARGET:
        if not eligibility.mac_linux_enabled(registry):
            return "off"
        if not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),
                                                   eligibility.ActiveBackoff):
            return "backoff"
    elif guest:
        if not target_config.target_enabled(registry, eligibility.MAC_LINUX_TARGET):
            return "off"
    else:
        if (not target_config.target_enabled(registry, paths.target)
                and switch_check is target_config.MacSwitchCheck.BEFORE_CLAIM):
            return "off"
        target_settings = (eligibility.read_target_settings(settings)
                           if isinstance(configuration, conf.UseConfiguredValue) else configuration)
        _ = target_settings.text("host")
        if not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),
                                                   eligibility.ActiveBackoff):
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
    if guest and not isinstance(scope, RepositoryScope):
        return "state"
    try:
        caller = claim_state.local_lineage(os.getpid()) if isinstance(lineage, claim_state.CallingSession) else lineage
        block = blocking_claim_block(paths, session, caller)
        if not isinstance(block, NoMacBlock):
            return "blocked"
        claims = read_claims(paths)
        fences = claim_state.read_lost_mac_fences(paths)
    except (OSError, StateReadError):
        return "state"
    if any(claim_blocks_scope(paths, fence, scope) and (paths.platform != "macos"
           or not isinstance(scope, RepositoryScope) or claim_uses_mac_lane(fence, mac_kind)) for fence in fences):
        if recover_mac_backoff:
            start_claim_watcher(paths)
        return "busy"
    repository_name = (None if guest else repository.repo_name(str(repo_root)) if paths.platform == "linux"
                       else scope.name if isinstance(scope, RepositoryScope) else None)
    lane = "mac-linux" if guest else paths.target
    if isinstance(scope, RepositoryScope):
        name = eligibility.KnownRepository(scope.name, scope.key).policy_name
        if isinstance(target_config.lane_limit(registry, lane, name), target_config.ClosedLane):
            return "off"
    if repository_name is not None and isinstance(
            eligibility.read_mirror_busy(time.time(), repository_name, paths.target), eligibility.ActiveBackoff):
        return "busy"
    if paths.platform == "linux":
        held = any(scopes_overlap(claim.scope, scope) and run_holds_work(claim.record)
                   and (copy or not copy_gives_way(claim.record)) for claim in claims)
    else:
        lane_kind = mac_kind if isinstance(scope, RepositoryScope) else WHOLE_MAC
        available = (LaneClaimStatus.NO_LIVE_CLAIM,) if guest else (
            LaneClaimStatus.NO_LIVE_CLAIM, LaneClaimStatus.RECOVERABLE_CLEANUP)
        held = any(claim_lane_status(paths, claim, scope, mac_kind=lane_kind, mirror_name=repository_name or "")
                   not in available
                   for claim in claims)
    if held:
        return "busy"
    if isinstance(eligibility.read_failed_probe(paths.directory, time.time()), eligibility.FailedProbe):
        return "bad"
    if guest:
        return "free"
    if repository_name is not None and eligibility.linux_version_decline_path(paths.target, repository_name).exists():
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
    if runs := kept_run_wait(block):
        return f"Block pending for {holder_name(block.holder)}. The block {runs}."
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


def started_runs(paths: StatePaths, block: PendingMacBlock, claims: tuple[HeldClaim, ...], *,
                 before: float = math.inf) -> tuple[process_lineage.ProcessIdentity, ...]:
    if paths.target != "mac":
        return ()
    from scripts.build_hold import build_hold

    processes = build_hold.read_audit_processes(build_hold.PROC_ROOT, build_hold.DRAIN_BUILD_AUDIT)
    exempt = block.delivery.name if isinstance(block.delivery, RecordedSession) else ""
    return build_hold.hold_enforcer().kept_remote_runs(
        paths.target, processes, claims=claims, include_guest=True, exempt_session=exempt, before=before)


def command_block(
    args: CliArguments,
    paths: StatePaths,
    config: MacTestConfig,
) -> int:
    duration = block_duration(args.hours)
    if isinstance(duration, InvalidBlockDuration):
        print(f"mac_test: a Mac block needs an end time. Give --hours N, more than 0 and at most {config.block_max_hours:g}.")
        return 2
    if duration.hours > config.block_max_hours:
        print(f"mac_test: a hold lasts at most {config.block_max_hours:g} hours. "
              + "To hold the Mac longer, run the same command again before the hold ends.")
        return 2
    expires = utc_now() + timedelta(hours=duration.hours)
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
            inherited = isinstance(read_ci_restore(paths), CiRestoreDue) and bool(config.ci_repo)
            if isinstance(existing, NoMacBlock):
                pending = PendingMacBlock(
                    args.holder,
                    args.reason,
                    now,
                    expires,
                    requested_delivery(args.holder),
                    requested_showrunner(args.showrunner),
                    "off_unconfirmed" if inherited else "still_on",
                    WAITING_ON_UNKNOWN_CI,
                )
                block: PendingMacBlock | ActiveMacBlock = replace(pending, keep=started_runs(paths, pending, claims))
                write_block(paths.block, block)
                publication = time.time()
                tick = time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK") // 1_000_000_000
                try:
                    added = started_runs(paths, block, claims, before=publication)
                except (OSError, ValueError):
                    paths.block.unlink()
                    raise
                keep = tuple(dict.fromkeys((*block.keep, *(run for run in added if int(run.start_time) <= tick))))
                if keep != block.keep:
                    block = replace(block, keep=keep)
                    write_block(paths.block, block)
                if inherited:
                    (paths.directory / BLOCK_LIFT_FAILURE_FILE).unlink()
                record_hold_event("began", block, now, paths.target)
            else:
                block = replace(
                    existing, reason=args.reason, expires=expires, delivery=requested_delivery(args.holder),
                    ci="off_unconfirmed" if inherited else existing.ci,
                    showrunner=requested_showrunner(args.showrunner), words=hold_words.WordsNotRecorded(),
                )
                write_block(paths.block, block)
                if inherited:
                    (paths.directory / BLOCK_LIFT_FAILURE_FILE).unlink()
        outcome = full_settle(
            paths,
            config,
            activation_message_needed=not isinstance(existing, NoMacBlock),
        )
        if isinstance(outcome.block, NoMacBlock):
            if isinstance(outcome.restore, CiRestoreDue):
                print(restore_notice(outcome.restore))
                return 2
            return 0
        print(block_state_line(outcome.block, outcome.waiting_problem, paths.target))
        if ci_may_still_be_on(outcome.block.ci):
            line = outcome.ci_problem.line if isinstance(outcome.ci_problem, ProblemLine) else "unknown error"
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
        from scripts.build_hold import build_hold

        if block.holder != args.holder:
            print(f"mac_test: {build_hold.release_refusal(holder_name(block.holder))}")
            return 1

        permission = build_hold.release_permission(block.holder, args.words, mac=True)
        if isinstance(permission, build_hold.ReleaseRefused):
            print(f"mac_test: {permission.reason}")
            return permission.status
        if not config.ci_repo:
            block = replace_ci(block, "not_configured")
        restore = end_block(paths, config, block)
        build_hold.notify_release_actor(permission, paths.target, block.holder, block.since, args.words)
        if isinstance(restore, CiRestoreDue):
            start_watcher(paths)
            print(restore_notice(restore))
            return 2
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


def idle_target_status(paths: StatePaths, now: float) -> str:
    from scripts.mac_test import eligibility

    if isinstance(eligibility.read_failed_probe(paths.directory, now), eligibility.FailedProbe):
        return "unreachable: failed probe"
    if isinstance(eligibility.read_retry_window(eligibility.retry_deadline_path(paths.directory), now),
                  eligibility.RetryWindow):
        return "unreachable: retry backoff"
    return "free"


def command_status(paths: StatePaths, config: MacTestConfig) -> int:
    with locked(paths.control_lock):
        outcome = full_settle(paths, config)
        switch_problem = outcome.ci_problem
        if paths.platform == "macos" and target_config.live_machine_switched_off(paths.target):
            print("off")
        elif not outcome.claims:
            print(idle_target_status(paths, time.time()))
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
            if isinstance(outcome.restore, CiRestoreDue):
                print(restore_notice(outcome.restore))
            else:
                print_switch_without_block(config)
        elif isinstance(block, PendingMacBlock):
            runs = kept_run_wait(block)
            waiting = pending_wait_text(block.waiting_on) if outcome.claims or not runs else runs
            print(
                f"block pending for {holder_name(block.holder)} "
                + f"({waiting}), "
                + f"lifts {block_time(block.expires)}: {block.reason}"
            )
            if runs and outcome.claims:
                print(f"The block {runs}.")
            if line := hold_words.saved_words(block.words):
                print(line)
            print_switch_with_block(block, switch_problem)
        else:
            print(
                f"blocked by {holder_name(block.holder)} since {block_time(block.since)}, "
                + f"lifts {block_time(block.expires)}: {block.reason}"
            )
            if line := hold_words.saved_words(block.words):
                print(line)
            if isinstance(block.free_message, FreeMessageOwed):
                print(
                    f'The "{"Mac" if paths.target == "mac" else paths.target} is free" message '
                    + f'has not reached {holder_name(block.holder)} yet.'
                )
            print_switch_with_block(block, switch_problem)
    return 0


def command_target_status(paths: StatePaths) -> int:
    """Show recorded target state without locks, probes or cleanup."""
    if paths.platform == "macos" and target_config.live_machine_switched_off(paths.target):
        print("off")
        return 0
    try:
        block = read_claim_block(paths)
        restore = read_ci_restore(paths) if isinstance(block, NoMacBlock) else NO_CI_RESTORE
        claims = tuple(claim for claim in read_claims(paths) if run_holds_work(claim.record))
    except (OSError, StateReadError) as error:
        print(f"state unreadable: {error}")
        return 12
    if not isinstance(block, NoMacBlock):
        print(f"blocked by {holder_name(block.holder)} since {block_time(block.since)}: {block.reason}")
        if isinstance(block, PendingMacBlock) and (waiting := kept_run_wait(block)):
            print(f"The block {waiting}.")
        if line := hold_words.saved_words(block.words):
            print(line)
    for claim in claims:
        print(f"running: {claim.record['what']} ({claim.record['worktree']})")
    if isinstance(block, NoMacBlock) and not claims:
        print(idle_target_status(paths, time.time()))
    if isinstance(restore, CiRestoreDue):
        print(restore_notice(restore))
    return 0


def command_off_on_purpose() -> int:
    """Exit 0 when the Mac switch enabled.mac is off, 1 when it is on."""
    return 0 if machine_switched_off("mac") else 1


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
    with ExitStack() as watcher:
        if not watcher.enter_context(lock_if_available(paths.watch_lock)):
            return 0
        while True:
            with locked(paths.control_lock):
                outcome = full_settle(
                    paths, config, watcher_holds_lock=True
                )
                if isinstance(outcome.block, NoMacBlock) and isinstance(outcome.restore, NoCiRestoreDue):
                    # A new block must see that it needs its own watcher.
                    watcher.close()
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
    give_back = commands.add_parser("give-back")
    _ = give_back.add_argument("--pid", type=int, required=True)
    for command in (claim, wait_claim, release, give_back):
        for field in ("claim-id", "episode", "attempt"):
            _ = command.add_argument("--" + field, required=command in (release, give_back), default="")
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
    _ = unblock.add_argument("--words", default="")

    free = commands.add_parser("free-now")
    _ = free.add_argument("--settings", default="")
    _ = free.add_argument("--repo-root", default=os.getcwd())
    _ = free.add_argument("--copy", action="store_true")

    _ = commands.add_parser("status")
    _ = commands.add_parser("watch")
    _ = commands.add_parser("watch-claim")

    def parsed_session(value: str) -> SubmittingSession:
        return OwningSession(value) if value else NoOwningSession()

    for command in (claim, wait_claim, free):
        _ = command.add_argument("--session", type=parsed_session, default=claim_state.CALLING_SESSION)
    for command in commands.choices.values():
        _ = command.add_argument("--target", default=argparse.SUPPRESS)
    # This subcommand checks only the Mac, so it takes no --target.
    off = commands.add_parser("off-on-purpose", help="exit 0 when the Mac switch enabled.mac is off, 1 when it is on")
    # Clear checks stored before List 2531 pass --asking. The switch alone decides, so the value is not read.
    _ = off.add_argument("--asking", default="", help=argparse.SUPPRESS)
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
    if args.command == "give-back":
        return command_give_back(args, paths)
    if args.command == "free-now":
        return command_free_now(args, paths)
    if args.command == "off-on-purpose":
        return command_off_on_purpose()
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
