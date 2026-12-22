"""Move a pane worker through its shared conversation and terminal APIs."""
from __future__ import annotations

import subprocess
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from scripts.accounts import accounts, moves, refusal_watch, role_map, session_state
from scripts.agents.worker_lifecycle import WorkerStateUnreadable
from scripts.accounts.accounts import SessionMoveOutcome
from scripts.herdr import herdr, herdr_types, worker_panes
from scripts.direct import progress_history, recorder_state
from scripts.lib import conf, operation_deadline, unit_runs
from scripts.lib.resume_message import AccountMove, BusyPass, NO_OWN_PASS, resume_message
from scripts.lib.script_envelope import SCRIPT_ENVELOPE_END, SCRIPT_ENVELOPE_START, script_prompt
from scripts.message import session_records
from scripts.production import development_roles, session_staff, staff, worker_admission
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
    operation: str = ""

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
    policy = worker_panes.launch_policy(role, family, member=move.row)
    try:
        kind, _, arguments = restart.session_launch(str(move.row.current_session), move.row.name)
    except OSError:
        return policy
    return replace(policy, settings=worker_panes.kept_settings(policy.settings, arguments)) if kind == policy.settings.kind else policy


def _request(move: WorkerMove, source: str, terminal: str, operation: str = "") -> moves.MoveCommon:
    common = moves.MoveCommon(at=datetime.now(timezone.utc).isoformat(), tool="codex" if move.family == "codex" else "claude",
                              subject=move.row.id, move_id=operation or uuid4().hex)
    if operation:
        for entry in reversed(moves.read_moves()):
            if entry["kind"] == "requested" and entry["move_id"] == operation:
                return {**common, "at": entry["at"]}
    requested: moves.RequestedMove = {**common, "kind": "requested", "scope": "group", "terminal": terminal,
                                      "from": source, "to": move.target, "why": move.why, "window": "unknown"}
    moves.append_move(requested)
    refusal = refusal_watch.transcript_refusal(str(move.row.current_session))
    if isinstance(refusal, refusal_watch.TranscriptRefusal):
        progress_history.mark_pass_refused(move.run, move.row.name)
    return common


def _transcript_paths(move: WorkerMove, opened: worker_panes.OpenWorker) -> list[Path]:
    if move.family == "codex":
        home = opened.row.home
        if not isinstance(home, staff.SessionHome):
            raise ValueError("The continuation transcript has no saved Codex home.")
        try:
            paths = [worker_admission.codex_transcript_source(move.row.current_session, home.path)]
        except ValueError as error:
            raise FileNotFoundError(str(error)) from error
    else:
        paths = session_records.transcript_locations(move.row.current_session)
    if not paths:
        raise FileNotFoundError("The continuation transcript is unavailable.")
    return paths


def _waits_after_a_reply(move: WorkerMove, opened: worker_panes.OpenWorker) -> bool:
    """The worker's last turn ended with a reply, so it is not in the middle of its pass."""
    try:
        source = max(_transcript_paths(move, opened), key=lambda path: path.stat().st_mtime)
        return worker_admission.turn_ended_with_reply(source)
    except (OSError, ValueError):
        # Without proof that the turn ended, the move keeps the pass going.
        return False


def _continuation_received(move: WorkerMove, opened: worker_panes.OpenWorker, prompt: str) -> bool:
    paths = _transcript_paths(move, opened)
    unreadable = False
    for path in paths:
        for entry in worker_admission.transcript_entries(path, set()):
            if isinstance(entry, worker_admission.TornTranscriptRecord):
                unreadable = True
            elif entry.removeprefix("user:\n").strip() == prompt and entry.startswith("user:\n"):
                return True
    if unreadable:
        raise ValueError("The continuation transcript has unreadable records.")
    return False


def _wait_for_continuation(move: WorkerMove, opened: worker_panes.OpenWorker, prompt: str) -> bool:
    timeout = conf.read_or_repository("shutdown", missing_keys_from_repository=True).number("start_seconds")
    deadline = time.monotonic() + operation_deadline.remaining(timeout)
    while True:
        try:
            if _continuation_received(move, opened, prompt):
                return True
        except FileNotFoundError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(herdr.PANE_POLL_SECONDS, remaining))


def _continue_pass(move: WorkerMove, opened: worker_panes.OpenWorker, source: str, target: str,
                   detached: str = "", *,
                   claim: moves.MemberMoveClaim | moves.NoAdmittedMemberMove = moves.NoAdmittedMemberMove.NONE) -> bool:
    if isinstance(claim, moves.MemberMoveClaim) and isinstance(claim.continuation, moves.WorkerContinuationIntent):
        if claim.continuation.delivery is moves.ContinuationDelivery.CONFIRMED:
            return True
        prompt = claim.continuation.prompt
        if claim.continuation.delivery is moves.ContinuationDelivery.SUBMITTED:
            try:
                if _continuation_received(move, opened, prompt):
                    _ = moves.mark_member_move_continued(move.row.id, claim)
                    return True
            except (OSError, ValueError):
                return False
    else:
        passed = worker_panes.worker_pass(move.row, move.run)
        detached = detached or detached_runs.resume_context(move.run / detached_runs.DETACHED_RUNS_DIR, move.row.name)
        if passed.get("status") not in ("active", "refused") and not detached:
            return True
        # A worker that ended its turn with a reply waits for a result or an answer. A prompt to continue would
        # start a finished or abandoned pass again (lfofix, Dec 19). A refused pass still continues on the new account.
        if passed.get("status") == "active" and not detached and _waits_after_a_reply(move, opened):
            return True
        own = BusyPass(str(passed["instance_id"])) if passed.get("status") in ("active", "refused") else NO_OWN_PASS
        prompt = resume_message(move.why, move=AccountMove(source, target), own_pass=own, detached=detached)
        if isinstance(claim, moves.MemberMoveClaim):
            content = prompt.removeprefix(SCRIPT_ENVELOPE_START).removesuffix(SCRIPT_ENVELOPE_END).strip()
            prompt = script_prompt(f"{content}\nAccount move ID: {claim.request.operation}")
            claim = moves.record_member_move_continuation(move.row.id, claim, prompt)
    if isinstance(claim, moves.NoAdmittedMemberMove):
        move.client.prompt(opened.pane, prompt, target=str(move.row.current_session))
        return True
    claim = moves.record_member_move_submission(move.row.id, claim)
    try:
        move.client.prompt(opened.pane, prompt, target=str(move.row.current_session))
        if not _wait_for_continuation(move, opened, prompt):
            return False
    except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure):
        return False
    _ = moves.mark_member_move_continued(move.row.id, claim)
    return True


@dataclass(frozen=True)
class WorkerMoveNeedsRollback:
    move: WorkerMove
    claim: moves.MemberMoveClaim
    source: str
    role: staff.WorkerRole
    policy: worker_panes.LaunchPolicy
    failure: accounts.SessionMoveRefused
    journal: moves.MoveCommon


def _rollback_result(needed: WorkerMoveNeedsRollback, outcome: str) -> accounts.SessionMoveRefused:
    reason = f"{needed.failure.reason}; {outcome}"
    moves.append_move(moves.FailedMove(**needed.journal, kind="failed", reason=reason))
    return replace(needed.failure, reason=reason)


def _recover_claim_source(needed: WorkerMoveNeedsRollback) -> accounts.SessionMoveRefused:
    move, claim = needed.move, needed.claim
    absent = "source not started; no fresh proof that the target process is absent"
    if not isinstance(_observe(move), (worker_panes.StoppedWorker, worker_panes.ClosedWorker)):
        return _rollback_result(needed, absent)
    source = needed.source
    if development_roles.is_test_kind(move.row.kind):
        try:
            with accounts.worker_moves_remote_checks():
                source = moves.test_member_account(move.account_role).label
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return _rollback_result(needed, f"source not started; {' '.join(str(error).splitlines())}")
    name = staff.WorkerName.parse(move.row.name)
    with worker_panes.worker_lock(move.parent, name) as hold:
        if isinstance(hold, worker_panes.Kept):
            return _rollback_result(needed, hold.blocker)
        if (moves.read_member_move_claims(move.row.id).admitted != claim
                or not isinstance(_observe(move), (worker_panes.StoppedWorker, worker_panes.ClosedWorker))):
            return _rollback_result(needed, absent)
        with moves.use_move_launch_account(move.row.id, move.account_role, source):
            rollback = worker_panes.start_or_resume(move.parent, name, needed.role,
                        account=worker_panes.DestinationWorkerAccount(source), lock=hold, policy=needed.policy)
        if isinstance(rollback, worker_panes.OpenWorker):
            _ = _continue_pass(move, rollback, move.target, source)
            _ = moves.finish_member_move(move.row.id, claim)
            return _rollback_result(needed, f"source resumed on {source}")
        return _rollback_result(needed, _failed(move.row, rollback).reason)


def _recover_source(move: WorkerMove, source: str, role: staff.WorkerRole, policy: worker_panes.LaunchPolicy,
                    hold: worker_panes.WorkerLockHold) -> str:
    fresh = _observe(move)
    if not isinstance(fresh, (worker_panes.StoppedWorker, worker_panes.ClosedWorker)):
        return "source not started; no fresh proof that the target process is absent"
    test_role = development_roles.is_test_kind(move.row.kind)
    try:
        if test_role:
            source = moves.test_member_account(move.account_role).label
        _ = moves.pin_member(move.row.id, move.account_role, source, action=moves.MemberPinAction.ROLLBACK, test_pin=test_role)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"source not started; cannot pin {source}: {' '.join(str(error).splitlines())}"
    rollback = worker_panes.start_or_resume(move.parent, staff.WorkerName.parse(move.row.name), role,
                account=worker_panes.DestinationWorkerAccount(source), lock=hold, policy=policy)
    if isinstance(rollback, worker_panes.OpenWorker):
        _ = _continue_pass(move, rollback, move.target, source)
        return f"source resumed on {source}"
    return _failed(move.row, rollback).reason



def _resume_destination(move: WorkerMove, decision: WorkerResume, hold: worker_panes.WorkerLockHold,
                        claim: moves.MemberMoveClaim | moves.NoAdmittedMemberMove = moves.NoAdmittedMemberMove.NONE
                        ) -> SessionMoveOutcome | WorkerMoveNeedsRollback:
    state, role = decision.state, decision.role
    source = (claim.source_account if isinstance(claim, moves.MemberMoveClaim) else "") or decision.source
    policy = decision.policy
    terminal = state.terminal if isinstance(state, (worker_panes.OpenWorker, worker_panes.StoppedWorker)) else ""
    member = move.row.id
    if isinstance(claim, moves.NoAdmittedMemberMove):
        try:
            _ = moves.pin_member(member, move.account_role, move.target, test_pin=False)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return accounts.SessionMoveRefused(member, " ".join(str(error).splitlines()))
    common = _request(move, source, terminal, claim.request.operation if isinstance(claim, moves.MemberMoveClaim) else move.operation)
    began = time.monotonic()
    if isinstance(state, worker_panes.OpenWorker):
        stop_seconds = moves.worker_stop_seconds()
        stopped = restart.stop_row(move.row, move.client, deadline=time.monotonic() + stop_seconds)
        fresh = _observe(move)
        if not stopped or not isinstance(fresh, (worker_panes.StoppedWorker, worker_panes.ClosedWorker)):
            reason = "anomaly: stop did not prove the worker stopped"
            moves.append_move(moves.FailedMove(**common, kind="failed", reason=reason))
            return accounts.SessionMoveRefused(move.row.id, reason)
        try:
            policy = _own_policy(move, role)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failure = accounts.SessionMoveRefused(member, f"anomaly: worker launch settings are unreadable: {error}")
            return _resume_failure(move, failure, common, source, role, decision.policy, hold, claim)
    launch = (moves.use_move_launch_account(member, move.account_role, move.target)
              if isinstance(claim, moves.MemberMoveClaim) else nullcontext())
    with launch:
        result = worker_panes.start_or_resume(move.parent, staff.WorkerName.parse(move.row.name), role,
                    account=worker_panes.DestinationWorkerAccount(move.target), lock=hold, policy=policy)
    if isinstance(result, worker_panes.OpenWorker):
        elapsed_seconds = time.monotonic() - began
        if isinstance(claim, moves.NoAdmittedMemberMove):
            _confirm(move, common)
        if not _continue_pass(move, result, source, move.target, decision.detached_context, claim=claim):
            return accounts.SessionMoveRefused(member, "continuation unconfirmed")
        if isinstance(claim, moves.MemberMoveClaim):
            _confirm(move, common)
            if not claim.authority_generation:
                _ = moves.finish_member_move(member, claim)
        return stop_results.ClaudeUp(move.row.id, result.pane, move.target, elapsed_seconds=elapsed_seconds)
    return _resume_failure(move, _failed(move.row, result), common, source, role, policy, hold, claim)


def _resume_failure(move: WorkerMove, failure: accounts.SessionMoveRefused, common: moves.MoveCommon, source: str,
                    role: staff.WorkerRole, policy: worker_panes.LaunchPolicy, hold: worker_panes.WorkerLockHold,
                    claim: moves.MemberMoveClaim | moves.NoAdmittedMemberMove
                    ) -> accounts.SessionMoveRefused | WorkerMoveNeedsRollback:
    if isinstance(claim, moves.MemberMoveClaim):
        return WorkerMoveNeedsRollback(move, claim, source, role, policy, failure, common)
    reason = f"{failure.reason}; {_recover_source(move, source, role, policy, hold)}"
    moves.append_move(moves.FailedMove(**common, kind="failed", reason=reason))
    return replace(failure, reason=reason)


def _nothing_to_move(state: worker_panes.WorkerPane,
                     tasks: tuple[progress_history.ActiveDispatch | progress_history.NoActiveDispatch
                                  | progress_history.ActiveDispatchUnavailable, ...], *, detached: bool) -> bool:
    return (isinstance(state, worker_panes.ClosedWorker) and not detached
            and all(isinstance(task, progress_history.NoActiveDispatch) for task in tasks))


def select_workers(rows: tuple[staff.StaffRow, ...], record: staff.StaffSnapshot) -> accounts.WorkerMoveSelection:
    """Use shared evidence only to omit empty workers and order the remaining moves."""
    workers = [row for row in rows if row.kind == "worker" and not row.is_document_worker]
    if not workers:
        return accounts.WorkerMoveSelection(rows, ())
    parents = {parent.id: parent for row in workers if (parent := record.parent_of(row)) is not None}
    try:
        observed = worker_panes.observe_parents(tuple(parents.values()), record)
        states = {state.row.id: state for group in observed.values() for state in group}
        scanned = worker_panes.parent_run_index(record)
        runs = worker_panes.PassRuns(record, scanned=scanned)
        folders = {row.id: runs.of(row) for row in workers}
        detached = session_state.running_detached_work(
            record, worker_runs=unit_runs.LauncherRunDirectories(folders, scanned))
    except (OSError, ValueError, recorder_state.OldRecorderState, staff.StaffRefused, herdr_types.HerdrFailure):
        return accounts.WorkerMoveSelection(rows, ())

    busy: list[staff.StaffRow] = []
    active: list[staff.StaffRow] = []
    other: list[staff.StaffRow] = []
    empty: list[staff.StaffRow] = []
    for row in rows:
        state = states.get(row.id)
        if state is None or row.id not in folders:
            other.append(row)
            continue
        try:
            tasks = runs.dispatches(row)
            if any(isinstance(task, progress_history.ActiveDispatch) for task in tasks):
                (busy if worker_panes.worker_state(state) == "busy" else active).append(row)
                continue
            if (_nothing_to_move(state, tasks, detached=row.id in detached.staff_ids or row.id in detached.unreadable_workers)
                    and not isinstance(worker_panes.check_worker_lock(row, include_name=True), worker_panes.Kept)):
                empty.append(row)
                continue
        except (OSError, ValueError, recorder_state.OldRecorderState, staff.StaffRefused):
            # The individual move checks the row again and reports any error.
            pass
        other.append(row)
    return accounts.WorkerMoveSelection((*busy, *active, *other), tuple(empty))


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
    if _nothing_to_move(state, (active,), detached=bool(detached)):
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
            return accounts.IdleWorkerPaneClose(source)
    role = worker_panes.dispatch_role(move.row)
    if isinstance(role, worker_panes.WorkerRoleUnavailable):
        return accounts.SessionMoveRefused(move.row.id, role.reason)
    try:
        policy = _own_policy(move, role)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return accounts.SessionMoveRefused(move.row.id, f"anomaly: worker launch settings are unreadable: {error}")
    return WorkerResume(state, role, source, policy, close_check, detached)


@dataclass(frozen=True)
class WorkerMoveNeedsAdmission:
    move: WorkerMove
    source: str


def _move_locked(move: WorkerMove, hold: worker_panes.WorkerLockHold, claim_renewals: ExitStack, *, test_move: bool,
                 prepared: moves.MemberMoveClaim | moves.NoAdmittedMemberMove = moves.NoAdmittedMemberMove.NONE
                 ) -> SessionMoveOutcome | WorkerMoveNeedsAdmission | WorkerMoveNeedsRollback:
    decision = _move_decision(move, lock=hold)
    if isinstance(decision, accounts.IdleWorkerPaneClose):
        if test_move and move.operation:
            if isinstance(prepared, moves.NoAdmittedMemberMove):
                return WorkerMoveNeedsAdmission(move, decision.source)
            if moves.read_member_move_claims(move.row.id).admitted != prepared:
                return accounts.SessionMoveRefused(move.row.id, moves.MoveSuperseded(move.row.id).reason)
        closed = worker_panes.close(move.parent, staff.WorkerName.parse(move.row.name), lock=hold)
        if isinstance(closed, worker_panes.Closed):
            if isinstance(prepared, moves.MemberMoveClaim) and not prepared.authority_generation:
                _ = moves.finish_member_move(move.row.id, prepared)
            return accounts.SessionIdlePaneClosed(move.row.id)
        reason = closed.blocker if isinstance(closed, worker_panes.Kept) else closed.reason
        return accounts.SessionMoveRefused(move.row.id, reason)
    if isinstance(decision, WorkerResume):
        if test_move and isinstance(prepared, moves.NoAdmittedMemberMove):
            return WorkerMoveNeedsAdmission(move, decision.source)
        if isinstance(prepared, moves.MemberMoveClaim) and moves.read_member_move_claims(move.row.id).admitted != prepared:
            return accounts.SessionMoveRefused(move.row.id, moves.MoveSuperseded(move.row.id).reason)
        return _resume_destination(move, decision, hold, prepared)
    if isinstance(decision, stop_results.ClaudeUp):
        if test_move and isinstance(opened := _observe(move), worker_panes.OpenWorker):
            claim = moves.read_member_move_claims(move.row.id).admitted
            if isinstance(claim, moves.MemberMoveClaim) and claim.request.account == move.target:
                if isinstance(prepared, moves.NoAdmittedMemberMove):
                    claim_renewals.enter_context(moves.keep_member_move_claim_fresh(move.row.id, claim))
                if not _continue_pass(move, opened, claim.source_account, move.target, claim=claim):
                    return accounts.SessionMoveRefused(move.row.id, "continuation unconfirmed")
                if not claim.authority_generation:
                    _ = moves.finish_member_move(move.row.id, claim)
        _confirm_pending(move)
    return decision


def _admit_worker_move(needed: WorkerMoveNeedsAdmission, claim_renewals: ExitStack
                       ) -> moves.MemberMoveClaim | moves.NoAdmittedMemberMove:
    move = needed.move
    member = move.row.id
    claims = moves.read_member_move_claims(member)
    previous = claims.admitted
    if isinstance(previous, moves.MemberMoveClaim) and previous.request.driver is not moves.PaneWorkerMove.PANE:
        return moves.NoAdmittedMemberMove.NONE
    pending = claims.pending
    if (isinstance(previous, moves.MemberMoveClaim) and previous.request.account == move.target
            and (not move.operation or previous.request.operation == move.operation)):
        request = previous.request
    elif (isinstance(pending, moves.MemberMoveRequest) and pending.account == move.target and pending.driver is moves.PaneWorkerMove.PANE
          and (not move.operation or pending.operation == move.operation)):
        request = pending
    else:
        revision = moves.member_move_revision(move.account_role, member=member, target=move.target)
        if not revision:
            return moves.NoAdmittedMemberMove.NONE
        request = moves.MemberMoveRequest(move.operation or uuid4().hex, revision, move.target)
        _ = moves.queue_member_move(member, request)
    admission = moves.AccountSelectionAdmission(move.account_role)
    authority_generation = 0
    if not role_map.is_role_map_host():
        authority_generation = moves.admit_authority_member_move(member, admission, request, needed.source)
        if not authority_generation:
            return moves.NoAdmittedMemberMove.NONE
    claim = moves.admit_member_move(member, request, request.revision, previous=previous,
                                   source_account=needed.source, admission=admission)
    if isinstance(claim, moves.NoAdmittedMemberMove):
        return claim
    claim_renewals.enter_context(moves.keep_member_move_claim_fresh(member, claim))
    if authority_generation:
        claim = moves.bind_authority_member_move(member, claim, authority_generation)
    pinned = moves.pin_member(member, move.account_role, move.target, expected_revision=request.revision, test_pin=True)
    if not pinned:
        return moves.NoAdmittedMemberMove.NONE
    return claim


def finish_worker_authority_claim(member: staff.StaffId, account: str, *, operation: str = "") -> bool:
    """Finish the peer claim for a proved test worker move."""
    claim = moves.read_member_move_claims(member).admitted
    if (not isinstance(claim, moves.MemberMoveClaim) or not claim.authority_generation
            or claim.request.account != account or (operation and claim.request.operation != operation)
            or claim.request.driver is not moves.PaneWorkerMove.PANE):
        return True
    try:
        with accounts.worker_moves_remote_checks():
            if not moves.finish_authority_member_move(member, claim.request.operation, claim.authority_generation):
                return False
        return moves.finish_member_move(member, claim)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _finish_worker_authority(move: WorkerMove, result: SessionMoveOutcome) -> SessionMoveOutcome:
    if not isinstance(result, (stop_results.ClaudeUp, accounts.SessionIdlePaneClosed)) or not development_roles.is_test_kind(move.row.kind):
        return result
    if isinstance(result, accounts.SessionIdlePaneClosed) and not move.operation:
        return result
    account = result.account if isinstance(result, stop_results.ClaudeUp) else move.target
    if not finish_worker_authority_claim(move.row.id, account, operation=move.operation):
        return accounts.SessionMoveRefused(move.row.id, "move completion unconfirmed")
    return result


def run_for_worker(row: staff.StaffRow, record: staff.StaffSnapshot) -> Path:
    if not row.current_session:
        return Path()
    parent = record.parent_of(row)
    try:
        return worker_panes.worker_run(row, record=record) if parent is not None else Path()
    except (WorkerStateUnreadable, recorder_state.OldRecorderState) as error:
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
    if isinstance(move, accounts.SessionMoveRefused):
        return move
    if development_roles.is_test_kind(row.kind):
        try:
            _ = moves.test_member_account(move.account_role, requested=target)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return accounts.SessionMoveRefused(row.id, str(error))
    return _move_decision(move)


def move_worker(row: staff.StaffRow, record: staff.StaffSnapshot, target: str, why: str, run: Path, *,
                operation: str = "") -> SessionMoveOutcome:
    if row.is_document_worker:
        active = staff.resolve_document_job(record, row.current_session)
        if not isinstance(active, staff.ActiveDocumentJob) or active.owner.staff_id != row.id:
            return accounts.SessionMoveRefused(row.id, f"The document job owner is unproved. {staff.DOCUMENT_JOB_STAFF_HELP}")
        from scripts.production import document_job

        caller = record.parent_of(row)
        if caller is None:
            return accounts.SessionMoveRefused(row.id, f"The document job caller is missing. {staff.DOCUMENT_JOB_STAFF_HELP}")
        try:
            request = document_job.DocumentJobMove(active, target, stop_resume.stop_document_client)
            moved = document_job.move_document_job(request, caller)
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            return accounts.SessionMoveRefused(row.id, str(error))
        return stop_results.ClaudeUp(row.id, moved.pane, target)
    move = _worker_move(row, record, target, why, run)
    if isinstance(move, accounts.SessionMoveRefused):
        return move
    if operation:
        move = replace(move, operation=operation)
    with ExitStack() as claim_renewals:
        return _move_worker(move, claim_renewals)


def _move_worker(move: WorkerMove, claim_renewals: ExitStack) -> SessionMoveOutcome:
    row = move.row
    name = staff.WorkerName.parse(row.name)
    test_move = development_roles.is_test_kind(row.kind)
    if test_move:
        try:
            with accounts.worker_moves_remote_checks():
                _ = moves.test_member_account(move.account_role, requested=move.target)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return accounts.SessionMoveRefused(row.id, str(error))
    with worker_panes.worker_lock(move.parent, name) as hold:
        if isinstance(hold, worker_panes.Kept):
            return accounts.SessionMoveRefused(row.id, hold.blocker)
        result = _move_locked(move, hold, claim_renewals, test_move=test_move)
    if not isinstance(result, WorkerMoveNeedsAdmission):
        return (_finish_worker_authority(move, result) if not isinstance(result, WorkerMoveNeedsRollback)
                else _recover_claim_source(result))

    prepared: moves.MemberMoveClaim | moves.NoAdmittedMemberMove = moves.NoAdmittedMemberMove.NONE
    try:
        with accounts.worker_moves_remote_checks():
            prepared = _admit_worker_move(result, claim_renewals)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return accounts.SessionMoveRefused(row.id, " ".join(str(error).splitlines()))
    if test_move and isinstance(prepared, moves.NoAdmittedMemberMove):
        return accounts.SessionMoveRefused(row.id, moves.MoveSuperseded(row.id).reason)
    with worker_panes.worker_lock(move.parent, name) as hold:
        if isinstance(hold, worker_panes.Kept):
            return accounts.SessionMoveRefused(row.id, hold.blocker)
        result = _move_locked(move, hold, claim_renewals, test_move=test_move, prepared=prepared)
    if isinstance(result, WorkerMoveNeedsRollback):
        return _recover_claim_source(result)
    assert not isinstance(result, WorkerMoveNeedsAdmission)
    return _finish_worker_authority(move, result)
