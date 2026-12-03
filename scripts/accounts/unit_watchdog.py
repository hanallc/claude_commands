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
from datetime import datetime, timedelta
from importlib import import_module
from functools import cache
from pathlib import Path
from typing import NotRequired, TypedDict, Protocol, cast

from scripts.accounts import outage_alerts, role_map
from scripts.herdr import herdr_types
from scripts.production import showrunners, staff
from scripts.whoami import account
from scripts.agents import shutdown_failures, stop_results
from scripts.agents.shutdown_failures import RestartFailureNotice as RestartFailureNotice

SCRIPTS = Path(__file__).resolve().parents[1]
RECOVERY_REASON = "unit watchdog recovery"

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


@dataclass(frozen=True)
class RecoveryStillRunning:
    """The detached worker has time left to finish."""


@dataclass(frozen=True)
class RecoveryFinished:
    """The worker result has been read but not consumed."""
    failure: str
    result_path: Path
    timed_out: bool = False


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


@dataclass(frozen=True)
class NoRecovery:
    """The unit has no launch record or its newest launch has ended."""
    session_id: str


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


def _sources(report_failure: Callable[[str], None] = lambda _message: None) -> dict[tuple[str, str], RecoverySource | NoRecovery]:
    from scripts.accounts import accounts

    record = staff.initial_snapshot()
    sources: dict[tuple[str, str], RecoverySource | NoRecovery] = {}
    label = ""
    for member in staff.active(record, "unit"):
        if not isinstance(member.worktree, staff.PresentWorktree) or member.worktree.machine != local_machine():
            continue
        parent = record.parent_of(member)
        production = parent.name if parent is not None else ""
        try:
            entry = pane_record.launch_for_session(member.current_session)
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            report_failure(f"watchdog: {production}/{member.name} session {member.current_session}: {error}")
            continue
        if entry is None or entry.get("ended", False):
            sources[(production, member.name)] = NoRecovery(member.current_session)
            continue
        if not label:
            try:
                label = accounts.role_account("unit").label
            except accounts.AccountsError as error:
                report_failure(f"watchdog: {error}")
                return {}
        owner = RecoverableUnit(session_id=member.current_session, name=member.name,
            cwd=str(member.worktree.path), unit=member.name, production=production)
        sources[(production, member.name)] = RecoverySource(owner, label, member.id)
    return sources


class ResumeUnit(Protocol):
    def __call__(self, session: str, *, why: str, to: str) -> stop_results.ResumeResult: ...


def _restart(label: str, identity: str, source: str) -> str:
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
            identity = member.current_session
            parent = record.parent_of(member)
            if member.kind == "unit" and parent is not None:
                match live_units.listing_in(parent.name, _fresh_units()).checked_unit(member.name):
                    case unit_lookup.ProvedAbsentUnit() | unit_lookup.NonAgentPaneHolders():
                        pass
                    case unit_lookup.UnknownUnit(reason=reason):
                        return reason
                    case unit_lookup.ProvedLiveUnit():
                        return ""
            live = sessions.session_liveness(identity)
            if isinstance(live, sessions.SessionLivenessUnknown):
                return live.reason
            if isinstance(live, sessions.LiveSessionProcess):
                return ""  # Another recovery already brought this conversation back.
            resume = cast(ResumeUnit, import_module("scripts.agents.stop_resume").resume)
            result = resume(identity, why=RECOVERY_REASON, to=label)
        if isinstance(result, stop_results.ClaudeUp):
            return ""
        return (result.reason
                if isinstance(result, stop_results.ResumeFailed)
                else f"{identity}: no pane launch")
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        return str(error)


def _finish_recovery(label: str, identity: str, result: Path, source: str) -> None:
    """Run outside the notes pass. Retain only a short status, never command output."""
    failure = _restart(label, identity, source)
    temporary = result.with_suffix(".tmp")
    _ = temporary.write_text(json.dumps(failure), encoding="utf-8")
    os.replace(temporary, result)


def _recovery_seconds() -> float:
    from scripts.maintenance.settings import settings
    return settings().recovery_seconds


def _start_recovery(source: RecoverySource, job: RecoveryJob, timeout: float) -> None:
    # The child resolves the staff reference before the start.
    command = [os.environ.get("SHUTDOWN_SYSTEMD_RUN", "systemd-run"), "--user", "--collect", "--quiet", "--no-block",
        "--property=RuntimeMaxSec=" + str(_recovery_seconds()), "--working-directory=" + str(SCRIPTS.parent),
        "--", str(SCRIPTS / "lib/py"), "-m", "scripts.accounts.unit_watchdog", "--recover",
        source.label, source.identity, job["result"], source.identity]
    try:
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


def _confirm_restart(production_name: str, unit: str) -> str:
    observed = live_units.listing_in(production_name, _recovery_observations.get()())
    match observed.checked_unit(unit):
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(claude=unit_lookup.LiveClaude() as claude)) | unit_lookup.ProvedLiveUnit(owner=unit_lookup.LiveClaude() as claude):
            return _live_restart_account(claude)
        case unit_lookup.ProvedLiveUnit():
            raise OSError("the live owner is not Claude")
        case unit_lookup.ProvedAbsentUnit() | unit_lookup.NonAgentPaneHolders():
            return ""
        case unit_lookup.UnknownUnit(reason=reason):
            raise OSError(reason)


def _recovery_result(job: RecoveryJob, now: datetime) -> RecoveryStillRunning | RecoveryFinished:
    from scripts.maintenance.settings import settings
    result = Path(job["result"])
    if not result.exists() and now - datetime.fromisoformat(job["started"]) < timedelta(seconds=settings().recovery_result_seconds):
        return RecoveryStillRunning()
    if not result.exists():
        return RecoveryFinished("detached restart did not finish within its time limit", result, timed_out=True)
    failure = cast(object, json.loads(result.read_text(encoding="utf-8")))
    if not isinstance(failure, str):
        raise ValueError("invalid watchdog recovery result")
    return RecoveryFinished(failure, result)


def run(now: datetime, *, dry_run: bool, exited: ExitRecovery | None = None) -> list[str]:
    """Serialize direct calls with the same state lock as the scheduled pass."""
    if not role_map.is_role_map_host():
        return []
    if dry_run:
        with herdr.process_snapshot():
            return _run(now, dry_run=True)
    path = _state_file().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with herdr.process_snapshot():
            token = _recovery_observations.set(cache(_fresh_units))
            try:
                return _run(now, dry_run=dry_run, exited=exited)
            finally:
                _recovery_observations.reset(token)


def _retain_exit(exited: ExitRecovery, outage: DownOutage, state: dict[str, DownOutage]) -> None:
    if exited.notice is not None:
        notice = shutdown_failures.prepare(exited.identity, exited.notice)
        active = shutdown_failures.active(exited.identity, notice["account"])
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


def _run(now: datetime, *, dry_run: bool, exited: ExitRecovery | None = None) -> list[str]:
    """Check local production units, under the watcher's lock."""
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
        sources = _sources(lines.append)
        runners = showrunners.registered_showrunners()
        observed_at = time.time()

        @cache
        def unit_observations() -> unit_lookup.LabeledProductions:
            return unit_lookup.every_labeled_session()

        retained = dict(state)
        for runner in runners:
            try:
                @cache
                def fresh_production() -> live_units.UnitListing:
                    return live_units.listing_in(runner["name"], _recovery_observations.get()())

                for found in live_units.listing_in(runner["name"], unit_observations()).units:
                    unit = found.unit
                    try:
                        source = sources.get((runner["name"], unit))
                        if source is None:
                            continue
                        if isinstance(source, RecoverySource) and not isinstance(
                                staff.row_activity(source.identity), staff.RowAvailable):
                            continue
                        owner = found.owner
                        if not isinstance(owner, unit_lookup.ProvedLiveUnit):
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
                        match owner:
                            case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(claude=unit_lookup.LiveClaude() as live)) | unit_lookup.ProvedLiveUnit(owner=unit_lookup.LiveClaude() as live):
                                claude = live
                            case unit_lookup.ProvedLiveUnit():
                                raise OSError("the live owner is not Claude")
                            case unit_lookup.ProvedAbsentUnit() | unit_lookup.NonAgentPaneHolders():
                                claude = unit_lookup.ClaudeNotRunning()
                        if isinstance(claude, unit_lookup.LiveClaude):
                            outage = state.get(claude.session_id)
                            restored = ""
                            if outage is not None and "job" in outage and not dry_run:
                                restored = _confirm_restart(runner["name"], unit)
                                if not restored:
                                    claude = unit_lookup.ClaudeNotRunning()
                            if isinstance(claude, unit_lookup.LiveClaude):
                                if exited is not None and source.session["session_id"] == exited.identity:
                                    exited.managed = True
                                if not dry_run:
                                    _ = outage_alerts.clear(claude.session_id, observed_at)
                                if outage is not None and not dry_run:
                                    if "job" in outage:
                                        Path(outage["job"]["result"]).unlink(missing_ok=True)
                                        lines.append(f"watchdog: {unit}: restarted on {restored}")
                                    _ = state.pop(claude.session_id, None)
                                    _ = retained.pop(claude.session_id, None)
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
                            restored = _confirm_restart(runner["name"], unit)
                            if not restored:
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
                        remaining = dispatch_deadline - time.monotonic()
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
                        lines.append(f"watchdog: {runner['name']}/{unit}: {error}")
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                # Keep pending recovery evidence when discovery is incomplete.
                retained.update({key: value for key, value in state.items() if key not in retained})
                lines.append(f"watchdog: {runner['name']}: {error}")
        if not dry_run and retained != before:
            _write_state(retained)
    except (OSError, ValueError) as error:
        lines.append(f"watchdog: {error}")
    if runners.lookup_failures:
        for line in lines:
            print(line)
        _ = showrunners.require_complete(runners)
    return lines


if __name__ == "__main__":
    if len(sys.argv) != 6 or sys.argv[1] != "--recover":
        raise SystemExit("usage: unit_watchdog --recover <account> <session> <result> <source>")
    _finish_recovery(sys.argv[2], sys.argv[3], Path(sys.argv[4]), sys.argv[5])
