"""Restore stopped production units from current staff rows."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from copy import deepcopy
from collections.abc import Callable
from dataclasses import dataclass
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from importlib import import_module
from functools import cache, partial
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, Protocol, cast

from scripts.accounts import moves, outage_alerts, role_map
from scripts.herdr import herdr_types
from scripts.production import session_staff, showrunners, staff
from scripts.production.development_roles import base_kind
from scripts.whoami import account
from scripts.whoami.note_file import NumberedAccountLabel
from scripts.agents import shutdown_failures, stop_results
from scripts.agents.shutdown_failures import RestartFailureNotice as RestartFailureNotice
from scripts.lib import models_registry, process_supervisor

SCRIPTS = Path(__file__).resolve().parents[1]
RECOVERY_REASON = "unit watchdog recovery"
RECOVERY_TIMEOUT = "detached restart did not finish within its time limit"
MOVE_PENDING = "account move pending"

from scripts.agents.remote import local_machine

from scripts.herdr import herdr
from scripts.production import live_units, unit_lookup
from scripts.agents import pane_record
from scripts.message import sessions
from scripts.lib.user_zone import user_zone


class RecoveryJob(TypedDict):
    result: str
    started: str
    source: NotRequired[str]


class RecoveryOwner(TypedDict):
    production: str
    unit: str


class InstantExitHold(TypedDict):
    account: str
    revision: NotRequired[str]


class DownOutage(TypedDict):
    first_seen: str
    job: NotRequired[RecoveryJob]
    alert_context: NotRequired[RecoveryOwner]
    restart_notices: NotRequired[dict[str, RestartFailureNotice]]
    legacy_restart_notice: NotRequired[RestartFailureNotice]
    instant_exit_hold: NotRequired[InstantExitHold]


@dataclass(frozen=True)
class WatchdogResumeExit:
    unit: str
    account: str


@dataclass(frozen=True)
class OtherResumeExit:
    """The watchdog did not start the session."""


@dataclass
class ExitRecovery:
    identity: str
    notice: RestartFailureNotice | None
    managed: bool = False
    origin: WatchdogResumeExit | OtherResumeExit = OtherResumeExit()
    kind: Literal["unit", "test_unit"] = "unit"


@dataclass(frozen=True)
class RecoveryStillRunning:
    """The detached worker has time left to finish."""


@dataclass(frozen=True)
class RecoveryFinished:
    """The worker result has been read but not consumed."""
    failure: str
    result_path: Path
    timed_out: bool = False
    pending: bool = False


@dataclass(frozen=True)
class RecoveryPending:
    reason: str = ""


class RecoverableUnit(TypedDict):
    session_id: str
    name: str
    cwd: str
    unit: str
    production: str


@dataclass(frozen=True)
class RecoverySource:
    """Current staff facts and the account for a recovery attempt."""
    session: RecoverableUnit
    label: str
    identity: str
    generation: int = 0
    family: staff.NativeFamily = "claude"
    kind: Literal["unit", "test_unit"] = "unit"


@dataclass(frozen=True)
class NoRecovery:
    """The unit has no launch record or its newest launch has ended."""
    session_id: str
    kind: Literal["unit", "test_unit"] = "unit"


@dataclass(frozen=True)
class TestRecoveryDiscovery:
    sources: dict[tuple[str, str], RecoverySource | NoRecovery]
    showrunners: showrunners.ShowrunnerDiscovery


def _state_file() -> Path:
    return Path.home() / ".local/state/accounts/unit_watchdog.json"


def _read_restart_notice(raw: object) -> RestartFailureNotice:
    if not isinstance(raw, dict):
        raise ValueError("invalid watchdog restart notice")
    details = cast(dict[str, object], raw)
    label, generation = details.get("account"), details.get("generation")
    session, reference = details.get("session"), details.get("reference")
    if not (isinstance(label, str) and isinstance(generation, str)
            and isinstance(session, str) and isinstance(reference, str)):
        raise ValueError("invalid watchdog restart notice")
    notice = RestartFailureNotice(account=label, generation=generation,
        session=session, reference=reference, delivered=details.get("delivered") is True)
    if isinstance(failure_id := details.get("failure_id"), str) and failure_id:
        notice["failure_id"] = failure_id
    if isinstance(cause := details.get("cause"), str) and cause:
        notice["cause"] = cause
    if isinstance(move_batch := details.get("move_batch"), str) and move_batch:
        notice["move_batch"] = move_batch
    return notice


def _read_restart_notices(outage: DownOutage, fields: dict[str, object]) -> None:
    if "restart_notices" in fields:
        raw = fields["restart_notices"]
        if not isinstance(raw, dict):
            raise ValueError("invalid watchdog restart notices")
        notices = outage.setdefault("restart_notices", {})
        for failure_id, entry in cast(dict[str, object], raw).items():
            notice = _read_restart_notice(entry)
            if not failure_id or notice.get("failure_id") != failure_id:
                raise ValueError("invalid watchdog restart notice ID")
            notices[failure_id] = notice
    legacy = fields.get("legacy_restart_notice", fields.get("restart_notice"))
    if isinstance(legacy, dict):
        notice = _read_restart_notice(cast(dict[str, object], legacy))
        if "failure_id" in notice:
            _ = outage.setdefault("restart_notices", {}).setdefault(notice["failure_id"], notice)
        else:
            outage["legacy_restart_notice"] = notice


def _read_state() -> dict[str, DownOutage]:
    try:
        value = cast(object, json.loads(_state_file().read_text(encoding="utf-8")))
        if not isinstance(value, dict):
            raise ValueError("watchdog state is not an object")
        result: dict[str, DownOutage] = {}
        for key, raw in cast(dict[str, object], value).items():
            if not isinstance(raw, dict):
                raise ValueError("invalid watchdog outage")
            fields = cast(dict[str, object], raw)
            at = fields.get("first_seen")
            if not isinstance(at, str) or datetime.fromisoformat(at).tzinfo is None:
                raise ValueError("invalid watchdog outage")
            outage = DownOutage(first_seen=at)
            context = fields.get("alert_context")
            if isinstance(context, dict):
                details = cast(dict[str, object], context)
                production, unit = details.get("production"), details.get("unit")
                if not isinstance(production, str) or not isinstance(unit, str):
                    raise ValueError("invalid watchdog recovery owner")
                outage["alert_context"] = RecoveryOwner(production=production, unit=unit)
            _read_restart_notices(outage, fields)
            hold = fields.get("instant_exit_hold")
            if isinstance(hold, dict):
                details = cast(dict[str, object], hold)
                label, revision = details.get("account"), details.get("revision")
                if not isinstance(label, str) or (revision is not None and not isinstance(revision, str)):
                    raise ValueError("invalid watchdog instant exit hold")
                outage["instant_exit_hold"] = InstantExitHold(account=label)
                if isinstance(revision, str):
                    outage["instant_exit_hold"]["revision"] = revision
            job = fields.get("job")
            if isinstance(job, dict):
                job_fields = cast(dict[str, object], job)
                path, started = job_fields.get("result"), job_fields.get("started")
                if not isinstance(path, str) or not isinstance(started, str) or datetime.fromisoformat(started).tzinfo is None:
                    raise ValueError("invalid watchdog recovery job")
                outage["job"] = RecoveryJob(result=path, started=started)
                identity = job_fields.get("source")
                if isinstance(identity, str):
                    outage["job"]["source"] = identity
            result[key] = outage
        return result
    except FileNotFoundError:
        return {}


def _write_state(state: dict[str, DownOutage]) -> None:
    path = _state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
            _ = stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _recovery_account(member: staff.StaffRow, family: staff.NativeFamily) -> str:
    """Return the account that the unit starts on when no account move is open."""
    from scripts.accounts import accounts

    if member.kind == "test_unit":
        return moves.test_member_account("workers" if family == "codex" else "units").label
    if family == "codex":
        pin = moves.member_pin(member.id, "workers", test_member=False)
        return pin.label if isinstance(pin, NumberedAccountLabel) else role_map.read_role_map().workers
    return accounts.role_account("unit").label


def _sources(report_failure: Callable[[str], None] = lambda _message: None, *,
             kind: Literal["unit", "test_unit"] = "unit") -> dict[tuple[str, str], RecoverySource | NoRecovery]:
    from scripts.accounts import accounts

    record = staff.initial_snapshot()
    sources: dict[tuple[str, str], RecoverySource | NoRecovery] = {}
    label = ""
    for member in staff.active(record, kind):
        if not isinstance(member.worktree, staff.PresentWorktree):
            continue
        generation = 0
        family = models_registry.conversation_family(member)
        parent = record.parent_of(member)
        production = parent.name if parent is not None else ""
        ownership = staff.resolve_owner(record, member.id)
        match ownership:
            case staff.LegacyOwner():
                if member.worktree.machine != local_machine():
                    continue
            case staff.StaffOwner() as owner:
                if staff.worktree_host(owner.host) != staff.worktree_host(local_machine()):
                    continue
                generation = owner.generation
            case staff.OwnerStopped(owner=owner):
                if staff.worktree_host(owner.host) == staff.worktree_host(local_machine()):
                    sources[(production, member.name)] = NoRecovery(member.current_session, kind)
                continue
            case staff.OwnerFenced() | staff.OwnerUnproved() as unavailable:
                report_failure(f"watchdog: {production}/{member.name}: {unavailable.reason}")
                continue
        try:
            entry = pane_record.launch_for_session(member.current_session)
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            report_failure(f"watchdog: {production}/{member.name} session {member.current_session}: {error}")
            continue
        if entry is None or entry.get("ended", False):
            target = ""
            try:
                claim = moves.read_member_move_claims(member.id).admitted
                if isinstance(claim, moves.MemberMoveClaim):
                    target = claim.request.account
                elif generation:
                    shared = accounts.shared_recovery_move(member)
                    if isinstance(shared, moves.PendingMoveRequest):
                        target = shared.request.target
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                report_failure(f"watchdog: {production}/{member.name}: {error}")
                continue
            if not target:
                sources[(production, member.name)] = NoRecovery(member.current_session, kind)
                continue
            session = RecoverableUnit(session_id=member.current_session, name=member.name,
                cwd=str(member.worktree.path), unit=member.name, production=production)
            sources[(production, member.name)] = RecoverySource(session, target, member.id, generation, family, kind)
            continue
        if kind == "test_unit" or family == "codex":
            try:
                source_label = _recovery_account(member, family)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                report_failure(f"watchdog: {production}/{member.name}: {error}")
                continue
        else:
            if not label:
                try:
                    label = _recovery_account(member, family)
                except accounts.AccountsError as error:
                    report_failure(f"watchdog: {error}")
                    return {}
            source_label = label
        session = RecoverableUnit(session_id=member.current_session, name=member.name,
            cwd=str(member.worktree.path), unit=member.name, production=production)
        sources[(production, member.name)] = RecoverySource(
            session, source_label, member.id, generation, family, kind)
    return sources


class ResumeUnit(Protocol):
    def __call__(self, session: str, *, why: str, to: str | None) -> stop_results.ResumeResult: ...


class ResumeAdmittedMove(Protocol):
    def __call__(self, sessions: list[str], target: str, *, why: str, request: moves.PendingMoveRequest,
                 intent: moves.ExplicitMoveTarget, operation: str) -> list[stop_results.MoveResult]: ...


def _restore_move_request(shared: moves.PendingMoveRequest) -> moves.PendingMoveRequest | moves.NoLatestMoveRequest:
    identity = shared.member.reference
    with moves.claim_lock():
        request = moves.read_pending_move_request(identity)
        if isinstance(request, moves.NoLatestMoveRequest):
            moves.write_latest_request(identity, shared.request, name=shared.member.name)
            request = moves.read_pending_move_request(identity)
        if isinstance(request, moves.PendingMoveRequest) and request.request.request_id != shared.request.request_id:
            return moves.NoLatestMoveRequest()
        return request


def _restart(label: str, identity: str, source: str, generation: int = 0) -> str | RecoveryPending:
    """Resolve the current session before the recovery starts."""
    try:
        record = staff.snapshot()
        member = record.by_member_reference(identity) or record.by_member_reference(source) or record.by_path(identity)
        if member is None:
            return f"{identity}: unknown staff member"
        if not isinstance(staff.row_activity(member.id), staff.RowAvailable):
            return "account move in progress"
        with staff.slot_operation(member.id, member.name):
            record = staff.snapshot()
            current = record.by_id(member.id)
            if current is None:
                return "staff member no longer exists"
            member = current
            ownership = staff.resolve_owner(record, member.id)
            if isinstance(ownership, (staff.OwnerFenced, staff.OwnerStopped, staff.OwnerUnproved)):
                return ownership.reason
            if isinstance(ownership, staff.StaffOwner):
                if (ownership.generation != generation or identity not in (member.id, member.current_session)
                        or staff.worktree_host(ownership.host) != staff.worktree_host(local_machine())):
                    return f"{member.id}: recovery owner changed"
                staff.require_current_owner(ownership)
            elif generation:
                return f"{member.id}: recovery owner proof is unavailable"
            identity = member.current_session
            parent = record.parent_of(member)
            if base_kind(member.kind) == "unit" and parent is not None:
                owner = (_checked_test_unit(parent.name, member.id) if member.kind == "test_unit"
                         else live_units.listing_in(parent.name, _fresh_units()).checked_unit(member.name))
                match owner:
                    case unit_lookup.ProvedAbsentUnit() | unit_lookup.NonAgentPaneHolders():
                        pass
                    case unit_lookup.UnknownUnit(reason=reason):
                        return reason
                    case unit_lookup.ProvedLiveUnit():
                        return ""
            family = models_registry.conversation_family(member)
            if family == "codex":
                observed = herdr.read_conversation(identity, "codex")
                if isinstance(observed, herdr.UnknownConversation):
                    return observed.reason
                if not isinstance(observed, herdr.StoppedConversation):
                    return ""
            else:
                live = sessions.session_liveness(identity)
                if isinstance(live, sessions.SessionLivenessUnknown):
                    return live.reason
                if isinstance(live, sessions.LiveSessionProcess):
                    return ""
            native = import_module("scripts.agents.stop_resume")
            from scripts.accounts import accounts

            claim = moves.read_member_move_claims(member.id).admitted
            recovery: tuple[str, moves.PendingMoveRequest] | None = None
            shared_conflict = False
            other_driver = (isinstance(claim, moves.MemberMoveClaim)
                            and claim.request.driver != moves.NativeGroupMove(member.id, identity))
            if isinstance(claim, moves.MemberMoveClaim) and not other_driver:
                request = moves.read_pending_move_request(identity)
                if isinstance(request, moves.PendingMoveRequest) and request.request.request_id == claim.request.operation:
                    recovery = claim.request.account, request
            if recovery is None and not other_driver and isinstance(ownership, staff.StaffOwner):
                shared = accounts.shared_recovery_move(member)
                if isinstance(shared, moves.PendingMoveRequest):
                    request = _restore_move_request(shared)
                    if isinstance(request, moves.PendingMoveRequest):
                        recovery = shared.request.target, request
                    else:
                        shared_conflict = True
            if recovery is None and (shared_conflict or isinstance(claim, moves.MemberMoveClaim)):
                if moves.member_move_claim_is_fresh(member.id):
                    return RecoveryPending()
                # An ended launch can leave the old claim target in the queued job.
                if not generation:
                    label = _recovery_account(member, family)

            now = datetime.now(timezone.utc)
            exhausted = (accounts.quota_stop_account(family, member.home.path, now)
                         if recovery is None and isinstance(ownership, staff.StaffOwner)
                         and isinstance(member.home, staff.SessionHome) else "")
            if recovery is None and not isinstance(ownership, staff.StaffOwner):
                empty = accounts.exhausted_account(label, now)
                if isinstance(empty, accounts.ExhaustedAccount):
                    return RecoveryPending(empty.reason)
            if recovery is None and not exhausted:
                resume = cast(ResumeUnit, native.resume)
                result = resume(identity, why=RECOVERY_REASON, to=None if family == "codex" or generation else label)
                if isinstance(result, stop_results.ClaudeUp):
                    return ""
                return (result.reason if isinstance(result, stop_results.ResumeFailed) else f"{identity}: no pane launch")

        # The move controller acquires the staff row lock.
        if recovery is not None:
            target, request = recovery
            resume_move = cast(ResumeAdmittedMove, native.move_sessions)
            moved, = resume_move([identity], target, why=RECOVERY_REASON, request=request,
                                 intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT, operation=request.request.request_id)
            if isinstance(moved, stop_results.ClaudeUp):
                return ""
            if isinstance(moved, (stop_results.ResumePending, moves.MoveWaitingForRow)):
                return RecoveryPending(moved.reason)
            if isinstance(moved, (stop_results.ResumeFailed, stop_results.StopFailed)):
                return moved.reason
            return RecoveryPending()
        choice = accounts.quota_recovery_target(member, record, family, exhausted, now)
        if not isinstance(choice, accounts.PickedAccount):
            return RecoveryPending(f"{exhausted} has no eligible {family} recovery account")
        scope = moves.ProfileMoveScope(base_kind(member.kind), member.id)
        target = moves.ProfileMoveTarget(account=choice.label)
        request_id = uuid.uuid4().hex
        preview = accounts.preview_move(scope, target, request_id)
        if not preview["eligible"]:
            return RecoveryPending(preview["reason"])
        submission = accounts.apply_move(preview["preview_id"], request_id, scope=scope, target=target)
        reason = submission.report["reason"]
        if submission.report.get("status") == "pending":
            return RecoveryPending(reason)
        return reason if submission.exit_code else ""
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return str(error)


def _finish_recovery(label: str, identity: str, result: Path, source: str, generation: int = 0) -> None:
    """Run outside the notes pass. Retain only a short status, never command output."""
    failure = _restart(label, identity, source, generation)
    payload = {"pending": failure.reason} if isinstance(failure, RecoveryPending) else failure
    temporary = result.with_suffix(".tmp")
    _ = temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, result)


def _recovery_seconds() -> float:
    from scripts.maintenance.settings import settings
    return settings().recovery_seconds


def _supervise_mac_recovery(arguments: list[str]) -> int:
    command = [sys.executable, "-m", "scripts.accounts.unit_watchdog", "--recover", *arguments]
    try:
        child = process_supervisor.run(command, timeout=_recovery_seconds(), stdin=subprocess.DEVNULL)
        if child.returncode == 0:
            return 0
        failure = f"detached restart exited with status {child.returncode}"
    except subprocess.TimeoutExpired:
        failure = RECOVERY_TIMEOUT
    except (OSError, subprocess.SubprocessError) as error:
        failure = f"could not supervise restart: {type(error).__name__}"
    result = Path(arguments[2])
    temporary = result.with_suffix(".tmp")
    _ = temporary.write_text(json.dumps(failure), encoding="utf-8")
    os.replace(temporary, result)
    return 0


def _start_recovery(source: RecoverySource, job: RecoveryJob, timeout: float) -> None:
    # The child checks ownership before recovery.
    mac_recovery = bool(source.generation) and sys.platform == "darwin"
    mode = "--recover-mac" if mac_recovery else "--recover"
    child_command = [str(SCRIPTS / "lib/py"), "-m", "scripts.accounts.unit_watchdog", mode,
        source.label, source.session["session_id"] if source.generation else source.identity, job["result"], source.identity]
    if source.generation:
        child_command.append(str(source.generation))
    try:
        if mac_recovery:
            _ = subprocess.Popen(child_command, cwd=SCRIPTS.parent, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            failure = ""
        else:
            command = [os.environ.get("SHUTDOWN_SYSTEMD_RUN", "systemd-run"), "--user", "--collect", "--quiet",
                "--no-block", "--property=RuntimeMaxSec=" + str(_recovery_seconds()),
                "--working-directory=" + str(SCRIPTS.parent), "--", *child_command]
            child = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                   text=True, timeout=timeout, check=False)
            failure = "" if child.returncode == 0 else f"could not detach restart (status {child.returncode})"
    except (OSError, subprocess.SubprocessError) as error:
        failure = f"could not detach restart: {type(error).__name__}"
    if failure:
        _ = Path(job["result"]).write_text(json.dumps(failure), encoding="utf-8")


@herdr.process_action()
def _fresh_units() -> unit_lookup.LabeledProductions:
    return unit_lookup.every_labeled_session()


def _checked_test_unit(production: str, reference: str) -> unit_lookup.UnitOwner:
    record = staff.snapshot()
    row = record.by_member_reference(reference)
    parent = record.parent_of(row) if row is not None else None
    if (row is None or row.kind != "test_unit" or parent is None
            or parent.kind != "test_showrunner" or parent.name != production):
        return unit_lookup.UnknownUnit("the recorded test unit owner changed")
    observed = unit_lookup.observed_session_labels(record=record)
    retained = session_staff.retained_session_labels(observed, row, production, record=record,
                                                     sources=unit_lookup.member_sources())
    return retained.checked_unit(production, row.name)


# Recovery decisions share one fresh observation, independent of earlier reports.
_recovery_observations: ContextVar[Callable[[], unit_lookup.LabeledProductions]] = ContextVar(
    "watchdog_recovery_observations", default=_fresh_units)


def _live_restart_account(claude: unit_lookup.LiveClaude) -> str:
    """Return the account of the live unit."""
    from scripts.accounts import accounts

    identity = account.process_config_dir(claude.pid)
    if not isinstance(identity, account.ConfiguredClaudeFolder):
        raise OSError("the restarted session's account is unreadable")
    return accounts.claude_config_label(identity.path)


def _live_account(production_name: str, unit: str, source: RecoverySource | None = None) -> str:
    from scripts.accounts import accounts

    if source is not None and source.kind == "test_unit":
        owner = _checked_test_unit(production_name, source.identity)
    else:
        owner = live_units.listing_in(production_name, _recovery_observations.get()()).checked_unit(unit)
    if source is not None and source.generation and not _live_recovery_session(owner, source):
        return ""
    match owner:
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(claude=unit_lookup.LiveClaude() as claude)) | unit_lookup.ProvedLiveUnit(owner=unit_lookup.LiveClaude() as claude):
            return _live_restart_account(claude)
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(
                process=session_staff.ProvedCodexPaneProcess(pid=pid))) if source is not None and source.family == "codex":
            setting = account.process_codex_home(pid)
            if isinstance(setting, account.ProcessEnvironmentUnread):
                raise OSError(setting.reason)
            return accounts.codex_home_label(setting.home if isinstance(setting, account.ProcessCodexHome) else Path.home() / ".codex")
        case unit_lookup.ProvedLiveUnit():
            raise OSError("the live owner is not Claude")
        case unit_lookup.ProvedAbsentUnit() | unit_lookup.NonAgentPaneHolders():
            return ""
        case unit_lookup.UnknownUnit(reason=reason):
            raise OSError(reason)


def _live_recovery_session(owner: unit_lookup.UnitOwner, source: RecoverySource) -> str:
    match owner:
        case unit_lookup.ProvedAbsentUnit() | unit_lookup.NonAgentPaneHolders():
            return ""
        case unit_lookup.UnknownUnit(reason=reason):
            raise OSError(reason)
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(claude=unit_lookup.LiveClaude() as live)) | unit_lookup.ProvedLiveUnit(owner=unit_lookup.LiveClaude() as live):
            if (source.kind == "test_unit" or source.generation) and (
                    source.family != "claude" or source.session["session_id"] != live.session_id):
                raise OSError("the live session differs from the current recovery owner")
            return live.session_id
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(
                identity=session_staff.LiveSession(id=identity), process=session_staff.ProvedCodexPaneProcess())):
            if source.family == "codex" and source.session["session_id"] == identity:
                return identity
            if source.generation or source.family == "codex":
                raise OSError("the live session differs from the current recovery owner")
            raise OSError("the live owner is not Claude")
        case unit_lookup.ProvedLiveUnit():
            raise OSError("the live owner is not Claude")


def _recovery_result(job: RecoveryJob, now: datetime) -> RecoveryStillRunning | RecoveryFinished:
    from scripts.maintenance.settings import settings
    result = Path(job["result"])
    if not result.exists() and now - datetime.fromisoformat(job["started"]) < timedelta(seconds=settings().recovery_result_seconds):
        return RecoveryStillRunning()
    if not result.exists():
        return RecoveryFinished(RECOVERY_TIMEOUT, result, timed_out=True)
    failure = cast(object, json.loads(result.read_text(encoding="utf-8")))
    if isinstance(failure, dict):
        fields = cast(dict[str, object], failure)
        if isinstance(reason := fields.get("pending"), str):
            return RecoveryFinished(f"{MOVE_PENDING}: {reason}" if reason else MOVE_PENDING, result, pending=True)
    if not isinstance(failure, str):
        raise ValueError("invalid watchdog recovery result")
    return RecoveryFinished(failure, result, timed_out=failure == RECOVERY_TIMEOUT)


def run(now: datetime, *, dry_run: bool, exited: ExitRecovery | None = None) -> list[str]:
    """Serialize direct calls with the same state lock as the scheduled pass."""
    if not role_map.is_role_map_host():
        return []
    if exited is not None:
        if exited.kind == "test_unit":
            return _test_pass(now, dry_run=dry_run, exited=exited)
        return _run_pass(now, dry_run=dry_run, exited=exited)
    lines = _run_pass(now, dry_run=dry_run)
    lines.extend(_test_pass(now, dry_run=dry_run))
    return lines


def _test_pass(now: datetime, *, dry_run: bool, exited: ExitRecovery | None = None) -> list[str]:
    lines: list[str] = []
    try:
        with herdr.process_snapshot():
            sources = _sources(lines.append, kind="test_unit")
            if not sources:
                return lines
            runners = showrunners.registered_showrunners(kind="test_showrunner")
            if runners.lookup_failures:
                reason = " ".join(" ".join(runners.failures).splitlines())
                lines.append(f"watchdog: test showrunner discovery: {reason}")
        discovery = TestRecoveryDiscovery(sources, runners)
        lines.extend(_run_pass(now, dry_run=dry_run, exited=exited, tests=discovery))
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        reason = " ".join(str(error).splitlines())
        lines.append(f"watchdog: test unit discovery: {reason}")
    return lines


def _run_pass(now: datetime, *, dry_run: bool, exited: ExitRecovery | None = None,
              tests: TestRecoveryDiscovery | None = None) -> list[str]:
    if dry_run:
        with herdr.process_snapshot():
            return _run(now, dry_run=True, tests=tests)
    path = _state_file().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with herdr.process_snapshot():
            token = _recovery_observations.set(cache(_fresh_units))
            try:
                return _run(now, dry_run=False, exited=exited, tests=tests)
            finally:
                _recovery_observations.reset(token)


def _retain_exit(exited: ExitRecovery, outage: DownOutage, state: dict[str, DownOutage]) -> None:
    if exited.notice is not None:
        notice = shutdown_failures.prepare(exited.identity, exited.notice)
        active = shutdown_failures.active(exited.identity)
        if isinstance(active, shutdown_failures.ActiveRestartFailure) and active.id == notice.get("failure_id"):
            notices = outage.setdefault("restart_notices", {})
            if active.id not in notices:
                notices[active.id] = notice
                _write_state(state)
    exited.managed = True


def _deliver_restart_notices(identity: str, outage: DownOutage, state: dict[str, DownOutage]) -> None:
    legacy = outage.get("legacy_restart_notice")
    if legacy is not None and not legacy.get("delivered"):
        notice = shutdown_failures.prepare(identity, legacy)
        if "failure_id" in notice:
            _ = outage.setdefault("restart_notices", {}).setdefault(notice["failure_id"], notice)
            del outage["legacy_restart_notice"]
            _write_state(state)
    pending = [notice for notice in outage.get("restart_notices", {}).values() if not notice.get("delivered")]
    if pending:
        send = cast(Callable[[str, RestartFailureNotice], bool],
                    import_module("scripts.agents.stop_resume").send_restart_failure)
        for notice in pending:
            if send(identity, notice):
                notice["delivered"] = True


def _code_revision() -> str:
    """Return an empty string if Git cannot read the installed revision."""
    try:
        result = subprocess.run(["git", "-C", str(SCRIPTS.parent), "rev-parse", "--verify", "HEAD"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _run(now: datetime, *, dry_run: bool, exited: ExitRecovery | None = None,
         tests: TestRecoveryDiscovery | None = None) -> list[str]:
    """Check local units under the watchdog lock."""
    lines: list[str] = []
    runners = showrunners.ShowrunnerDiscovery()
    from scripts.maintenance.settings import settings
    limits = settings()
    dispatch_deadline = time.monotonic() + limits.recovery_dispatch_seconds
    code_revision = cache(_code_revision)
    try:
        state = _read_state()
        before = deepcopy(state)
        if exited is not None:
            if isinstance(exited.origin, WatchdogResumeExit):
                # Save the hold even if the recovery job still owns the staff row.
                outage = state.setdefault(exited.identity, DownOutage(first_seen=now.isoformat()))
                if "instant_exit_hold" not in outage:
                    hold = InstantExitHold(account=exited.origin.account)
                    if revision := code_revision():
                        hold["revision"] = revision
                    outage["instant_exit_hold"] = hold
                    _write_state(state)
                    lines.append(f"watchdog: {exited.origin.unit}: held after an instant exit on {exited.origin.account}; "
                                 + "retry when the code or account changes")
                _retain_exit(exited, outage, state)
            elif (outage := state.get(exited.identity)) is not None and "job" in outage:
                _retain_exit(exited, outage, state)
        sources = _sources(lines.append) if tests is None else tests.sources
        runners = showrunners.registered_showrunners() if tests is None else tests.showrunners
        observed_at = time.time()

        @cache
        def unit_observations() -> unit_lookup.LabeledProductions:
            return unit_lookup.every_labeled_session()

        retained = dict(state)
        def check_productions(discovered: showrunners.ShowrunnerDiscovery,
                              sources: dict[tuple[str, str], RecoverySource | NoRecovery], *,
                              test_role: bool, deadline: float, observed_at: float) -> None:
            for runner in discovered:
                production = runner["name"]
                try:
                    @cache
                    def fresh_production() -> live_units.UnitListing:
                        return live_units.listing_in(production, _recovery_observations.get()())

                    if test_role:
                        observed = [(unit, _checked_test_unit(production, source.identity if isinstance(source, RecoverySource)
                                                              else source.session_id))
                                    for (parent, unit), source in sources.items()
                                    if parent == production and source.kind == "test_unit"]
                    else:
                        observed = [(unit.unit, unit.owner) for unit in live_units.listing_in(production, unit_observations()).units]
                    for unit, owner in observed:
                        try:
                            source = sources.get((production, unit))
                            if source is None or (source.kind == "test_unit") != test_role:
                                continue
                            if isinstance(source, RecoverySource) and not isinstance(
                                    staff.row_activity(source.identity), staff.RowAvailable):
                                continue
                            if not test_role and not isinstance(owner, unit_lookup.ProvedLiveUnit):
                                owner = fresh_production().checked_unit(unit)
                            if isinstance(owner, unit_lookup.UnknownUnit) and not isinstance(owner, unit_lookup.NonAgentPaneHolders):
                                raise OSError(owner.reason)
                            if isinstance(source, NoRecovery):
                                if not dry_run:
                                    key = source.session_id
                                    outage = state.get(key)
                                    if outage is not None and "job" in outage:
                                        Path(outage["job"]["result"]).unlink(missing_ok=True)
                                    _ = state.pop(key, None)
                                    _ = retained.pop(key, None)
                                continue
                            live_account = partial(_live_account, production, unit, source)
                            live_session = _live_recovery_session(owner, source)
                            if live_session:
                                outage = state.get(live_session)
                                restored = ""
                                if outage is not None and "job" in outage and not dry_run:
                                    restored = live_account()
                                    if not restored:
                                        live_session = ""
                                if live_session:
                                    if exited is not None and source.session["session_id"] == exited.identity:
                                        exited.managed = True
                                    if not dry_run:
                                        _ = outage_alerts.clear(live_session, observed_at)
                                    if outage is not None and not dry_run:
                                        if "job" in outage:
                                            Path(outage["job"]["result"]).unlink(missing_ok=True)
                                            lines.append(f"watchdog: {unit}: restarted on {restored}")
                                        _ = state.pop(live_session, None)
                                        _ = retained.pop(live_session, None)
                                        _write_state({**state, **retained})
                                    continue
                            key = source.session["session_id"]
                            outage = state.get(key)
                            if outage is None:
                                outage = DownOutage(first_seen=now.isoformat())
                            retained[key] = outage
                            reported_exit = exited is not None and key == exited.identity
                            if exited is not None and reported_exit and not exited.managed:
                                _retain_exit(exited, outage, retained)
                            hold = outage.get("instant_exit_hold")
                            retry_after_hold = False
                            if hold is not None:
                                revision = code_revision()
                                held_revision = hold.get("revision")
                                retry_after_hold = (source.label != hold["account"]
                                                    or bool(revision and held_revision and revision != held_revision))
                                if retry_after_hold:
                                    _ = outage.pop("instant_exit_hold")
                                elif revision and not held_revision:
                                    hold["revision"] = revision
                            held = "instant_exit_hold" in outage
                            if (datetime.fromisoformat(outage["first_seen"]) >= now
                                    and not reported_exit and not retry_after_hold):
                                continue
                            if dry_run:
                                if not held:
                                    lines.append(f"watchdog: would restart {unit} from {source.label}'s pane launch")
                                continue
                            job = outage.get("job")
                            if job is not None:
                                outcome = _recovery_result(job, now)
                                if isinstance(outcome, RecoveryStillRunning):
                                    continue
                                failure = outcome.failure
                                restored = live_account()
                                if not restored and not outcome.pending:
                                    _deliver_restart_notices(key, outage, {**state, **retained})
                                # Keep the result and job if the fresh read is unreadable.
                                outcome.result_path.unlink(missing_ok=True)
                                _ = outage.pop("job")
                                if outcome.timed_out:
                                    from scripts.lib import limit_stops
                                    limit_stops.record(limit_stops.ConfigLimit("agent_notes", "watchdog.recovery_seconds"),
                                                       _recovery_seconds(), f"unit watchdog restart of {unit}")
                                since = datetime.fromisoformat(outage["first_seen"]).astimezone(user_zone()).strftime("%H:%M %Z")
                                text = (f"watchdog: {unit} was down since {since}; restarted on {restored}" if restored else
                                    f"watchdog: {unit} was down since {since}; {failure or 'restart did not make the session live'}; "
                                    + f"retry from {source.label}'s pane launch")
                                if restored or not held:
                                    lines.append(text)
                                if restored:
                                    del retained[key]
                                    _ = state.pop(key, None)
                                _write_state({**state, **retained})
                                if restored:
                                    continue
                            if held:
                                continue
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                continue
                            results = _state_file().parent / "unit-watchdog-results"
                            results.mkdir(parents=True, exist_ok=True)
                            job = RecoveryJob(result=str(results / (uuid.uuid4().hex + ".json")), started=now.isoformat())
                            outage["job"] = job
                            # Save ownership before detaching; a later pass never starts a second copy.
                            _write_state({**state, **retained})
                            _start_recovery(source, job, min(limits.dispatch_seconds, remaining))
                        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                            # Preserve incomplete observations, then continue with the next unit.
                            retained.update({key: value for key, value in state.items() if key not in retained})
                            lines.append(f"watchdog: {production}/{unit}: {error}")
                except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                    # Keep pending recovery evidence when discovery is incomplete.
                    retained.update({key: value for key, value in state.items() if key not in retained})
                    lines.append(f"watchdog: {production}: {error}")

        check_productions(runners, sources, test_role=tests is not None, deadline=dispatch_deadline, observed_at=observed_at)
        if not dry_run and retained != before:
            _write_state(retained)
    except (OSError, ValueError) as error:
        lines.append(f"watchdog: {error}")
    if tests is None and runners.lookup_failures:
        for line in lines:
            print(line)
        _ = showrunners.require_complete(runners)
    return lines


if __name__ == "__main__":
    if len(sys.argv) == 7 and sys.argv[1] == "--recover-mac":
        raise SystemExit(_supervise_mac_recovery(sys.argv[2:]))
    if len(sys.argv) not in (6, 7) or sys.argv[1] != "--recover":
        raise SystemExit("usage: unit_watchdog --recover <account> <session> <result> <source>")
    _finish_recovery(sys.argv[2], sys.argv[3], Path(sys.argv[4]), sys.argv[5],
                     int(sys.argv[6]) if len(sys.argv) == 7 else 0)
