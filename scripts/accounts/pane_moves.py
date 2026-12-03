"""Move a pane worker through its shared conversation and terminal APIs."""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from scripts.accounts import accounts, moves, refusal_watch, role_map
from scripts.agents.worker_lifecycle import WorkerStateUnreadable
from scripts.accounts.accounts import SessionMoveOutcome
from scripts.herdr import herdr, worker_panes
from scripts.direct import progress_history
from scripts.lib import conf
from scripts.lib.resume_message import AccountMove, BusyPass, NO_OWN_PASS, resume_message
from scripts.production import session_staff, staff
from scripts.agents import detached_runs, restart, stop_resume, stop_results

WorkerStartFailure = (worker_panes.IncompleteStart | worker_panes.AdmissionRefused | worker_panes.UnpublishedWorker
                      | worker_panes.ProcessUnknownWorker | worker_panes.UncertainWorker | worker_panes.StartRefused)


@dataclass(frozen=True)
class WorkerMove:
    row: staff.StaffRow
    parent: staff.StaffId
    family: str
    target: str
    why: str
    run: Path
    client: herdr.Herdr

    @property
    def account_role(self) -> role_map.Role:
        return "workers" if self.family == "codex" else moves.member_group(self.row)


@dataclass(frozen=True)
class WorkerResume:
    """A worker can resume its conversation on the destination account."""

    state: worker_panes.OpenWorker | worker_panes.StoppedWorker | worker_panes.ClosedWorker
    role: staff.WorkerRole
    source: str
    policy: worker_panes.LaunchPolicy
    close_check: worker_panes.CloseAllowed | worker_panes.Kept = worker_panes.CloseAllowed()
    detached_context: str = ""

    @property
    def kept_open_reason(self) -> str:
        return self.close_check.blocker if isinstance(self.close_check, worker_panes.Kept) else ""


def _observe(move: WorkerMove) -> worker_panes.WorkerPane:
    states = worker_panes.observe(move.parent, staff.local_snapshot())
    return next((item for item in states if item.row.id == move.row.id),
                worker_panes.UncertainWorker(move.row, "worker is absent from staff"))


def _failed(row: staff.StaffRow, result: WorkerStartFailure) -> accounts.SessionMoveRefused:
    if isinstance(result, worker_panes.StartRefused):
        return accounts.SessionMoveRefused(row.id, f"{result.reason.value}: {result.detail}", 2)
    if isinstance(result, worker_panes.AdmissionRefused):
        return accounts.SessionMoveRefused(row.id, result.reason, 2)
    reason = result.cause if isinstance(result, worker_panes.UnpublishedWorker) else result.reason
    return accounts.SessionMoveRefused(row.id, f"anomaly: {reason}")


def _confirm(move: WorkerMove, common: moves.MoveCommon) -> None:
    confirmed = moves.ConfirmedMove(**common, kind="confirmed", worker=move.row.name, run=str(move.run))
    moves.append_move(confirmed)


def _confirm_pending(move: WorkerMove) -> None:
    entries = moves.read_moves()
    request = next((entry for entry in reversed(entries) if entry["kind"] == "requested"
                    and entry["subject"] == move.row.id and entry["to"] == move.target), None)
    if request is not None and not any(entry["kind"] == "confirmed" and entry["move_id"] == request["move_id"]
                                       for entry in entries):
        _confirm(move, moves.MoveCommon(at=request["at"], tool=request["tool"], subject=move.row.id, move_id=request["move_id"]))


def _source_account(row: staff.StaffRow) -> str:
    kind, environment, _ = restart.session_launch(str(row.current_session), row.name)
    if kind == "codex":
        return accounts.codex_home_label(Path(environment["CODEX_HOME"]))
    return accounts.claude_config_label(Path(environment.get("CLAUDE_CONFIG_DIR", str(accounts.main_config_dir()))))


def _own_policy(move: WorkerMove, role: staff.WorkerRole) -> worker_panes.LaunchPolicy:
    """Keep the worker's launch settings across the move."""
    passed = worker_panes.worker_pass(move.row, move.run)
    if progress_history.parked_worker_pass(passed):
        saved = worker_panes.parked_launch_policy(move.row, passed)
        if isinstance(saved, progress_history.ParkedLaunchUnavailable):
            raise ValueError(saved.value)
        return saved
    family = "codex" if move.family == "codex" else "claude" if move.family == "claude" else "assigned"
    policy = worker_panes.launch_policy(role, family)
    try:
        kind, _, arguments = restart.session_launch(str(move.row.current_session), move.row.name)
    except OSError:
        return policy
    return replace(policy, settings=worker_panes.kept_settings(policy.settings, arguments)) if kind == policy.settings.kind else policy


def _request(move: WorkerMove, source: str, terminal: str) -> moves.MoveCommon:
    common = moves.MoveCommon(at=datetime.now(timezone.utc).isoformat(), tool="codex" if move.family == "codex" else "claude",
                              subject=move.row.id, move_id=uuid4().hex)
    requested: moves.RequestedMove = {**common, "kind": "requested", "scope": "group", "terminal": terminal,
                                      "from": source, "to": move.target, "why": move.why, "window": "unknown"}
    moves.append_move(requested)
    refusal = refusal_watch.transcript_refusal(str(move.row.current_session))
    if isinstance(refusal, refusal_watch.TranscriptRefusal):
        progress_history.mark_pass_refused(move.run, move.row.name)
    return common


def _continue_pass(move: WorkerMove, opened: worker_panes.OpenWorker, source: str, target: str,
                   detached: str = "") -> None:
    passed = worker_panes.worker_pass(move.row, move.run)
    detached = detached or detached_runs.resume_context(move.run / detached_runs.DETACHED_RUNS_DIR, move.row.name)
    if passed.get("status") in ("active", "refused") or detached:
        own = BusyPass(str(passed["instance_id"])) if passed.get("status") in ("active", "refused") else NO_OWN_PASS
        move.client.prompt(opened.pane, resume_message(move.why, move=AccountMove(source, target),
                           own_pass=own, detached=detached),
                           target=str(move.row.current_session))


def _recover_source(move: WorkerMove, source: str, role: staff.WorkerRole, policy: worker_panes.LaunchPolicy,
                    hold: worker_panes.WorkerLockHold) -> str:
    fresh = _observe(move)
    if not isinstance(fresh, (worker_panes.StoppedWorker, worker_panes.ClosedWorker)):
        return "source not started; no fresh proof that the target process is absent"
    try:
        moves.pin_member(move.row.id, move.account_role, source, action=moves.MemberPinAction.ROLLBACK)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"source not started; cannot pin {source}: {' '.join(str(error).splitlines())}"
    rollback = worker_panes.start_or_resume(move.parent, staff.WorkerName.parse(move.row.name), role,
                account=worker_panes.DestinationWorkerAccount(source), lock=hold, policy=policy)
    if isinstance(rollback, worker_panes.OpenWorker):
        _continue_pass(move, rollback, move.target, source)
        return f"source resumed on {source}"
    return _failed(move.row, rollback).reason


def _resume_destination(move: WorkerMove, decision: WorkerResume,
                        hold: worker_panes.WorkerLockHold) -> SessionMoveOutcome:
    state, source, role = decision.state, decision.source, decision.role
    policy = decision.policy
    terminal = state.terminal if isinstance(state, (worker_panes.OpenWorker, worker_panes.StoppedWorker)) else ""
    try:
        moves.pin_member(move.row.id, move.account_role, move.target)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return accounts.SessionMoveRefused(move.row.id, " ".join(str(error).splitlines()))
    common = _request(move, source, terminal)
    began = time.monotonic()
    if isinstance(state, worker_panes.OpenWorker):
        settings = conf.read("shutdown")
        stop_seconds = sum(settings.whole(key) for key in ("stop_grace_seconds", "kill_grace_seconds", "move_stop_margin_seconds"))
        stopped = restart.stop_row(move.row, move.client, deadline=time.monotonic() + stop_seconds)
        fresh = _observe(move)
        if not stopped or not isinstance(fresh, (worker_panes.StoppedWorker, worker_panes.ClosedWorker)):
            reason = "anomaly: stop did not prove the worker stopped"
            moves.append_move(moves.FailedMove(**common, kind="failed", reason=reason))
            return accounts.SessionMoveRefused(move.row.id, reason)
        try:
            policy = _own_policy(move, role)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            recovery = _recover_source(move, source, role, decision.policy, hold)
            reason = f"anomaly: worker launch settings are unreadable: {error}; {recovery}"
            moves.append_move(moves.FailedMove(**common, kind="failed", reason=reason))
            return accounts.SessionMoveRefused(move.row.id, reason)
    result = worker_panes.start_or_resume(move.parent, staff.WorkerName.parse(move.row.name), role,
                account=worker_panes.DestinationWorkerAccount(move.target), lock=hold, policy=policy)
    if isinstance(result, worker_panes.OpenWorker):
        elapsed_seconds = time.monotonic() - began
        _confirm(move, common)
        _continue_pass(move, result, source, move.target, decision.detached_context)
        return stop_results.ClaudeUp(move.row.id, result.pane, move.target, elapsed_seconds=elapsed_seconds)
    failure = _failed(move.row, result)
    reason = f"{failure.reason}; {_recover_source(move, source, role, policy, hold)}"
    moves.append_move(moves.FailedMove(**common, kind="failed", reason=reason))
    return replace(failure, reason=reason)


def _move_decision(move: WorkerMove, *, lock: worker_panes.WorkerLockHold | worker_panes.WorkerLockAtUse =
                   worker_panes.WorkerLockAtUse.ACQUIRE
                   ) -> WorkerResume | accounts.IdleWorkerPaneClose | accounts.SessionMoveRefused | stop_results.ClaudeUp:
    """Use the same evidence for a preview and a locked move."""
    locked = worker_panes.check_worker_lock(move.row, lock)
    if isinstance(locked, worker_panes.Kept):
        return accounts.SessionMoveRefused(move.row.id, locked.blocker)
    state = _observe(move)
    if isinstance(state, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
        return accounts.SessionMoveRefused(move.row.id, f"anomaly: {state.reason}")
    active = progress_history.active_dispatch(move.row.id, move.run)
    if isinstance(active, progress_history.ActiveDispatchUnavailable):
        return accounts.SessionMoveRefused(move.row.id, f"anomaly: {' '.join(active.reason.splitlines())}")
    detached = detached_runs.resume_context(move.run / detached_runs.DETACHED_RUNS_DIR, move.row.name)
    if not detached and isinstance(active, progress_history.NoActiveDispatch) and isinstance(state, worker_panes.ClosedWorker):
        return accounts.SessionMoveRefused(move.row.id, "nothing to move", 0)
    if isinstance(state, worker_panes.OpenWorker):
        running = stop_resume.running_on_account(str(move.row.current_session), state.pane, kind=move.family)
        if not isinstance(running, stop_results.ClaudeUp):
            reason = running.reason if isinstance(running, stop_results.ResumeFailed) else "live worker account is unproved"
            return accounts.SessionMoveRefused(move.row.id, f"anomaly: {reason}")
        source = running.account
        if source == move.target:
            return replace(running, session_id=move.row.id)
    else:
        source = _source_account(move.row)
        if source == move.target:
            return accounts.SessionMoveRefused(move.row.id, f"already on {move.target}", 0)
    close_check: worker_panes.CloseAllowed | worker_panes.Kept = worker_panes.CloseAllowed()
    # A live run needs an immediate resume to receive its result.
    if (not detached and isinstance(state, (worker_panes.OpenWorker, worker_panes.StoppedWorker))
            and worker_panes.worker_state(state) == "idle"):
        close_check = worker_panes.can_close(state, run=worker_panes.DispatchRun(move.run), lock=lock)
        if isinstance(close_check, worker_panes.CloseAllowed):
            return accounts.IdleWorkerPaneClose()
    role = worker_panes.dispatch_role(move.row)
    if isinstance(role, worker_panes.WorkerRoleUnavailable):
        return accounts.SessionMoveRefused(move.row.id, role.reason)
    try:
        policy = _own_policy(move, role)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return accounts.SessionMoveRefused(move.row.id, f"anomaly: worker launch settings are unreadable: {error}")
    return WorkerResume(state, role, source, policy, close_check, detached)


def _move_locked(move: WorkerMove, hold: worker_panes.WorkerLockHold) -> SessionMoveOutcome:
    decision = _move_decision(move, lock=hold)
    if isinstance(decision, accounts.IdleWorkerPaneClose):
        closed = worker_panes.close(move.parent, staff.WorkerName.parse(move.row.name), lock=hold)
        if isinstance(closed, worker_panes.Closed):
            return accounts.SessionIdlePaneClosed(move.row.id)
        reason = closed.blocker if isinstance(closed, worker_panes.Kept) else closed.reason
        return accounts.SessionMoveRefused(move.row.id, reason)
    if isinstance(decision, WorkerResume):
        return _resume_destination(move, decision, hold)
    if isinstance(decision, stop_results.ClaudeUp):
        _confirm_pending(move)
    return decision


def run_for_worker(row: staff.StaffRow, record: staff.StaffSnapshot) -> Path:
    if not row.current_session:
        return Path()
    parent = record.parent_of(row)
    try:
        return worker_panes.worker_run(row, record=record) if parent is not None else Path()
    except WorkerStateUnreadable as error:
        raise ValueError(f"anomaly: {error}") from error


def _worker_move(row: staff.StaffRow, record: staff.StaffSnapshot, target: str,
                 why: str, run: Path) -> WorkerMove | accounts.SessionMoveRefused:
    if not row.current_session:
        return accounts.SessionMoveRefused(row.id, "nothing to move", 0)
    parent = record.parent_of(row)
    if parent is None:
        return accounts.SessionMoveRefused(row.id, "worker parent is unavailable")
    return WorkerMove(row, parent.id, session_staff.worker_family(record, row.id), target, why, run,
                      herdr.Herdr(herdr.shared_session()))


def preview_worker(row: staff.StaffRow, record: staff.StaffSnapshot, target: str,
                   why: str, run: Path) -> WorkerResume | accounts.IdleWorkerPaneClose | accounts.SessionMoveRefused | stop_results.ClaudeUp:
    """Read a worker's move decision without stopping or resuming it."""
    move = _worker_move(row, record, target, why, run)
    return move if isinstance(move, accounts.SessionMoveRefused) else _move_decision(move)


def move_worker(row: staff.StaffRow, record: staff.StaffSnapshot, target: str, why: str, run: Path) -> SessionMoveOutcome:
    move = _worker_move(row, record, target, why, run)
    if isinstance(move, accounts.SessionMoveRefused):
        return move
    with worker_panes.worker_lock(move.parent, staff.WorkerName.parse(row.name)) as hold:
        if isinstance(hold, worker_panes.Kept):
            return accounts.SessionMoveRefused(row.id, hold.blocker)
        return _move_locked(move, hold)
