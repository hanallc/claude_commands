#!/usr/bin/env python3
"""Stop Codex workers when capacity ends.

At weekly zero with credits off, the quota pass kills the account's processes.
This command checks each recorded worker before it finishes the worker's records.
Other stops use pane proof before they signal a worker.

No command starts workers again. When capacity returns, quota_alert.py sends
the notice, and the next assign of a unit director starts its worker.

A detached run outside the stopped process tree can continue.
Its result goes to the director.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from subprocess import run as run_message_command
from threading import Event, Lock
from typing import Literal, cast

from scripts.agents import detached_runs, restart
from scripts.accounts import moves
from scripts.agents import remote
from scripts.alerts import switch
from scripts.direct import progress_history, recorder_state
from scripts.herdr import herdr, herdr_types, turn_end, worker_panes
from scripts.lib import atomic_file, conf, file_lock
from scripts.message import send_result, session_send
from scripts.production import broadcast, codex_hard_stop, session_staff, showrunners, staff, worker
from scripts.production.development_roles import is_test_role
from scripts.whoami import quota_state

SENDER = "worker-capacity"
# A dispatch holds the worker lock while it submits; the stop waits this long for it.
LOCK_WAIT_SECONDS = 60
USAGE = "usage: worker_capacity.py stop [--repeat] | retry-report REPORT_ID"
# One stop episode sends each report text to a recipient once; a repeated stop sends only changed reports.
SENT_REPORTS_NAME = "worker-stop-reports.json"
_PANE_RECOVERY = Lock()


@dataclass(frozen=True)
class PassesNotCanceled:
    reason: str


@dataclass(frozen=True)
class PaneOpen:
    """The stopped worker's pane did not close. A pane kept by a live detached run closes when the run ends."""

    close: Literal["kept", "uncertain"]
    reason: str


@dataclass(frozen=True)
class WorkerStopped:
    """The worker process is proved absent."""

    name: str
    process: Literal["stopped", "absent"]
    canceled_passes: int | PassesNotCanceled
    detached_runs: tuple[str, ...] = ()
    pane: PaneOpen | None = None


@dataclass(frozen=True)
class WorkerNotStopped:
    name: str
    reason: str


@dataclass(frozen=True)
class WorkerRunsUnread:
    """The runs of a parent could not be read, so no closed worker of that parent is proved idle."""

    reason: str


@dataclass(frozen=True)
class WorkerWithUnknownPane(WorkerNotStopped):
    pane: str


@dataclass(frozen=True)
class ExhaustedAccountCleanup:
    home: Path
    workers: dict[str, codex_hard_stop.WorkerCleanupTarget]


@dataclass(frozen=True)
class CleanupNotice:
    recipient: str
    text: str
    key: str


@dataclass(frozen=True)
class AccountCleanupReport:
    notices: tuple[CleanupNotice, ...]

    @classmethod
    def read(cls, path: Path) -> AccountCleanupReport:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(value, dict):
            raise ValueError(f"{path}: expected a cleanup report")
        fields = cast(dict[str, object], value)
        notices = fields.get("notices")
        if not isinstance(notices, list):
            raise ValueError(f"{path}: invalid cleanup report")
        parsed: list[CleanupNotice] = []
        for notice in cast(list[object], notices):
            if not isinstance(notice, dict):
                raise ValueError(f"{path}: invalid cleanup notice")
            entry = cast(dict[str, object], notice)
            recipient, text, key = entry.get("recipient"), entry.get("text"), entry.get("key")
            if not isinstance(recipient, str) or not isinstance(text, str) or not isinstance(key, str):
                raise ValueError(f"{path}: invalid cleanup notice")
            parsed.append(CleanupNotice(recipient, text, key))
        return cls(tuple(parsed))

    def save(self, path: Path) -> None:
        atomic_file.write_text_atomic(path, json.dumps({
            "notices": [{"recipient": notice.recipient, "text": notice.text, "key": notice.key}
                        for notice in self.notices],
        }), new_file_mode=0o600)


class StopAllWorkers(Enum):
    IN_NO_WORKER_MODE = "stop all local Codex workers in no-worker mode"


class StopSweep:
    def __init__(self, scope: ExhaustedAccountCleanup | StopAllWorkers = StopAllWorkers.IN_NO_WORKER_MODE) -> None:
        self.scope: ExhaustedAccountCleanup | StopAllWorkers = scope
        self.mode_ended: Event = Event()

    def active(self) -> bool:
        if isinstance(self.scope, ExhaustedAccountCleanup):
            return True
        if not quota_state.no_worker_mode():
            self.mode_ended.set()
        return not self.mode_ended.is_set()


class StopSweepAtUse(Enum):
    UNCONDITIONAL = "stop outside a quota sweep"


class StopSkipped(Enum):
    MODE_ENDED = "no-worker mode ended"
    NO_OPEN_WORK = "the worker is closed and has no open pass"
    WORKER_MOVED = "the worker's account or session changed"
    PASS_CHANGED = "the worker's open pass changed"
    CAPACITY_AVAILABLE = "the worker has account capacity"


def _observe(parent: staff.StaffRow, row: staff.StaffRow, record: staff.StaffSnapshot) -> worker_panes.WorkerPane:
    states = worker_panes.observe(parent.id, record)
    return next((state for state in states if state.row.id == row.id),
                worker_panes.UncertainWorker(row, "worker is absent from staff"))


def _observe_account_worker(parent: staff.StaffRow, row: staff.StaffRow, record: staff.StaffSnapshot,
                            client: herdr.Herdr) -> worker_panes.WorkerPane | herdr.UnknownPane:
    read = worker_panes._read_panes(record, client)  # pyright: ignore[reportPrivateUsage]
    if isinstance(read, worker_panes.PaneReadUnavailable):
        return worker_panes.UncertainWorker(row, read.reason)
    if read.scan.unknown:
        return read.scan.unknown[0]
    evidence = worker_panes._parent_evidence(  # pyright: ignore[reportPrivateUsage]
        parent.id, record, read, client, selection=worker_panes.SelectedWorkerRows(frozenset({row.id})))
    return next(iter(evidence.states), worker_panes.UncertainWorker(row, "the worker has no observation"))


def _stop_seconds() -> int:
    settings = conf.read("shutdown")
    return sum(settings.whole(key) for key in ("stop_grace_seconds", "kill_grace_seconds", "move_stop_margin_seconds"))


def stop_worker(parent: staff.StaffRow, row: staff.StaffRow, client: herdr.Herdr, *,
                sweep: StopSweep | StopSweepAtUse = StopSweepAtUse.UNCONDITIONAL,
                ) -> WorkerStopped | WorkerNotStopped | StopSkipped:
    """Stop one worker with proof, then end its open passes as canceled."""
    name = staff.WorkerName.parse(row.name)
    with worker_panes.worker_lock(parent.id, name, deadline=time.monotonic() + LOCK_WAIT_SECONDS) as hold:
        if isinstance(sweep, StopSweep) and not sweep.active():
            return StopSkipped.MODE_ENDED
        if isinstance(hold, worker_panes.Kept):
            return WorkerNotStopped(row.name, hold.blocker)
        record = staff.local_snapshot()
        continuing = isinstance(sweep, StopSweep) and is_test_role(row.name)
        owner = staff.resolve_owner(record, row.id) if continuing else None
        if continuing:
            if (not isinstance(owner, staff.StaffOwner) or owner.native_session != row.current_session
                    or owner.family != "codex" or staff.worktree_host(owner.host) != staff.worktree_host(remote.local_machine())):
                return StopSkipped.WORKER_MOVED
            staff.require_current_owner(owner)
            if isinstance(moves.read_member_move_claims(row.id).admitted, moves.MemberMoveClaim):
                return StopSkipped.WORKER_MOVED
        cancel_pass = True
        killed = False
        scope = sweep.scope if isinstance(sweep, StopSweep) else StopAllWorkers.IN_NO_WORKER_MODE
        if isinstance(scope, ExhaustedAccountCleanup):
            target = scope.workers.get(row.id)
            current = record.by_id(row.id)
            if (target is None or current is None or current.current_session != target["session"]
                    or not current.reports_to(parent.id) or current.name != row.name
                    or target.get("director", parent.id) != parent.id
                    or target.get("worker_name", current.name) != current.name):
                return StopSkipped.WORKER_MOVED
            backend = record.backends.get(row.id)
            if backend is None:
                return WorkerNotStopped(row.name, "the worker's current backend is unknown")
            if not isinstance(backend, staff.CodexBackend) or backend.codex_home != scope.home:
                return StopSkipped.WORKER_MOVED
            row = current
            state = _observe_account_worker(parent, row, record, client)
            if isinstance(state, herdr.UnknownPane):
                return WorkerWithUnknownPane(row.name, state.reason, state.pane)
            if isinstance(state, worker_panes.ProcessUnknownWorker):
                return WorkerWithUnknownPane(row.name, state.reason, state.pane)
            killed = target.get("killed") is True
        else:
            state = _observe(parent, row, record)
        scanned = worker_panes.parent_run_index(record)
        run = worker_panes.worker_run(row, record=record, scanned=scanned)
        if isinstance(scope, ExhaustedAccountCleanup):
            target = scope.workers[row.id]
            if target["run"] and str(run) != target["run"]:
                return StopSkipped.PASS_CHANGED
            dispatch = progress_history.active_dispatch(row.id, run)
            if isinstance(dispatch, progress_history.ActiveDispatchUnavailable):
                return WorkerNotStopped(row.name, dispatch.reason)
            cancel_pass = isinstance(dispatch, progress_history.ActiveDispatch)
            if isinstance(dispatch, progress_history.ActiveDispatch):
                if reason := target.get("pass_unreadable"):
                    return WorkerNotStopped(row.name, reason)
                if dispatch.instance_id != target.get("open_pass"):
                    return StopSkipped.PASS_CHANGED
            if not killed and not cancel_pass and isinstance(state, worker_panes.ClosedWorker):
                return StopSkipped.NO_OPEN_WORK
        if isinstance(state, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
            return WorkerNotStopped(row.name, state.reason)
        if isinstance(state, worker_panes.OpenWorker) and isinstance(scope, ExhaustedAccountCleanup):
            return WorkerNotStopped(row.name, "a worker process remains live after the account stop")
        try:
            with suppress(FileNotFoundError):
                _ = recorder_state.read_state(run / recorder_state.STATE_FILENAME)
        except recorder_state.OldRecorderState as error:
            return WorkerNotStopped(row.name, str(error))
        process: Literal["stopped", "absent"] = "stopped" if killed else "absent"
        try:
            stop_attempts = conf.read("shutdown").whole("worker.stop_attempts") if isinstance(state, worker_panes.OpenWorker) else 0
        except conf.Unusable as error:
            return WorkerNotStopped(row.name, str(error))
        for _ in range(stop_attempts):
            if not isinstance(state, worker_panes.OpenWorker):
                break
            if isinstance(sweep, StopSweep) and not sweep.active():
                return StopSkipped.MODE_ENDED
            if continuing:
                from scripts.accounts import accounts

                current = staff.resolve_owner(staff.local_snapshot(), row.id)
                if current != owner or isinstance(moves.read_member_move_claims(row.id).admitted, moves.MemberMoveClaim):
                    return StopSkipped.WORKER_MOVED
                if (isinstance(backend := record.backends.get(row.id), staff.CodexBackend)
                        and accounts.account_quota_available("codex", accounts.codex_home_label(backend.codex_home),
                                                             backend.codex_home, datetime.now(timezone.utc))):
                    return StopSkipped.CAPACITY_AVAILABLE
            process = "stopped"
            _ = restart.stop_row(state.row, client, deadline=time.monotonic() + _stop_seconds())
            state = _observe(parent, row, staff.local_snapshot())
        if isinstance(state, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
            return WorkerNotStopped(row.name, state.reason)
        if isinstance(state, worker_panes.OpenWorker):
            return WorkerNotStopped(row.name, "the stop did not prove that the worker stopped")
        if continuing:
            return WorkerStopped(row.name, process, 0, pane=PaneOpen("kept", "unfinished work stays available for an account move"))
        canceled: int | PassesNotCanceled
        detached_directories = [run / detached_runs.DETACHED_RUNS_DIR]
        try:
            canceled = 0
            if cancel_pass:
                pass_runs = worker_panes.worker_pass_runs(row, run, record, scanned=scanned)
                for cancellation in progress_history.cancel_worker_passes_in_runs(pass_runs, row.id):
                    canceled += cancellation.count
                    if cancellation.run != run:
                        detached_directories.append(cancellation.run / detached_runs.DETACHED_RUNS_DIR)
        except (OSError, ValueError, SystemExit, recorder_state.OldRecorderState) as error:
            canceled = PassesNotCanceled(" ".join(str(error).split()))
        detached = tuple(f"{command['run_id']}: result {directory / (command['run_id'] + '.json')}; log {command['log']}"
                         for directory in detached_directories
                         for command in detached_runs.live_runs_for_staff(directory, frozenset({row.id})))
        pane: PaneOpen | None = None
        try:
            # Recovery can redirect standard error. Only one recovery can do that at a time.
            with _PANE_RECOVERY:
                recovery = turn_end.recover_stopped_in_run(run, row.id, hold=hold)
        except (herdr_types.HerdrFailure, OSError, ValueError, staff.StaffRefused, recorder_state.OldRecorderState) as error:
            return WorkerStopped(row.name, process, canceled, detached, PaneOpen("uncertain", str(error)))
        # A dead worker sends no DONE. With no live detached run its pane closes, and the result record stays.
        dead_reply = (recovery is worker.CompletionRecovery.WAITING_ON_REPLY
                      and isinstance(state, worker_panes.StoppedWorker) and not detached)
        if recovery in (worker.CompletionRecovery.PENDING_CLOSE, worker.CompletionRecovery.WAITING_ON_REPLY,
                        worker.CompletionRecovery.WAITING_ON_RUNS) and not dead_reply:
            return WorkerStopped(row.name, process, canceled, detached, PaneOpen("kept", recovery.value))
        if isinstance(state, worker_panes.StoppedWorker) and (recovery is worker.CompletionRecovery.NO_PENDING_NOTICE or dead_reply):
            # The stop is complete here. The pane closes only when the close checks permit it.
            try:
                closed = worker_panes.close(parent.id, name, lock=hold,
                                            park=worker_panes.CloseEndedPane.STOPPED_AWAITING_DONE)
            except (herdr_types.HerdrFailure, OSError, ValueError, recorder_state.OldRecorderState) as error:
                closed = worker_panes.UncertainWorker(row, " ".join(str(error).split()))
            if isinstance(closed, worker_panes.Kept):
                pane = PaneOpen("kept", closed.blocker)
            elif isinstance(closed, worker_panes.UncertainWorker):
                pane = PaneOpen("uncertain", closed.reason)
        if not isinstance(canceled, PassesNotCanceled) and pane is None:
            worker_panes.forget_restart(row)
        return WorkerStopped(row.name, process, canceled, detached, pane)


def report_text(outcomes: list[WorkerStopped | WorkerNotStopped]) -> str:
    """Write one report for a unit director; the empty string when nothing changed."""
    stopped = [item for item in outcomes if isinstance(item, WorkerStopped)]
    lines: list[str] = []
    if names := [item.name for item in stopped if item.process == "stopped"]:
        lines.append(f"Stopped: {', '.join(names)}.")
    if names := [item.name for item in stopped if isinstance(item.canceled_passes, int) and item.canceled_passes]:
        lines.append(f"Passes ended as canceled: {', '.join(names)}. Continue that work yourself from the worktree.")
    for item in stopped:
        if isinstance(item.canceled_passes, PassesNotCanceled):
            lines.append(f"Pass stays open: {item.name}: {item.canceled_passes.reason}.")
        lines.extend(f"Detached run of {item.name} continues: {run}." for run in item.detached_runs)
        if item.pane is not None:
            lines.append(_pane_line(item, item.pane) + ".")
    lines.extend(f"Not proved stopped: {item.name}: {item.reason}. Send it no work."
                 for item in outcomes if isinstance(item, WorkerNotStopped))
    if not lines:
        return ""
    return "\n".join(["Codex workers have no capacity. This is the stop report for your Codex workers.", *lines])


def _pane_line(item: WorkerStopped, pane: PaneOpen) -> str:
    if pane.close == "uncertain":
        return f"Pane close is uncertain: {item.name}: {pane.reason}"
    end = "; it closes when its detached run ends" if item.detached_runs else ""
    return f"Pane stays open: {item.name}: {pane.reason}{end}"


def _fault_lines(parent: staff.StaffRow, outcomes: list[WorkerStopped | WorkerNotStopped]) -> list[str]:
    stopped = [item for item in outcomes if isinstance(item, WorkerStopped)]
    return ([f"{parent.name}: {item.name}: not proved stopped: {item.reason}"
             for item in outcomes if isinstance(item, WorkerNotStopped)]
            + [f"{parent.name}: {item.name}: pass not canceled: {item.canceled_passes.reason}"
               for item in stopped if isinstance(item.canceled_passes, PassesNotCanceled)]
            + [f"{parent.name}: {_pane_line(item, item.pane)}" for item in stopped if item.pane is not None])


# The Codex capacity end row on the Alerts page (scripts/alerts/registry.py).
CAPACITY_ALERT = 36


def _send(recipient: str, text: str, *options: str) -> bool:
    """Send one stop report. A switched-off alert counts as delivered."""
    if not switch.allowed(CAPACITY_ALERT):
        return True
    failure = broadcast.send(recipient, SENDER, text, *options)
    if failure:
        with _PANE_RECOVERY:
            print(f"worker-capacity: report to {recipient} failed: {failure}", file=sys.stderr, flush=True)
    return not failure


class SentReports:
    """The digest of the last report each recipient got in this stop episode."""

    def __init__(self, *, repeat: bool) -> None:
        self.path: Path = quota_state.state_path().with_name(SENT_REPORTS_NAME)
        self.digests: dict[str, str] = {}
        if repeat:
            with suppress(OSError, ValueError):
                saved = cast(object, json.loads(self.path.read_text(encoding="utf-8")))
                if isinstance(saved, dict):
                    self.digests = {str(key): value for key, value in cast(dict[object, object], saved).items()
                                    if isinstance(value, str)}

    def already_sent(self, recipient: str, text: str) -> bool:
        return self.digests.get(recipient) == hashlib.sha256(text.encode()).hexdigest()

    def send(self, recipient: str, text: str) -> bool:
        digest = hashlib.sha256(text.encode()).hexdigest()
        if self.digests.get(recipient) == digest:
            return True
        if not _send(recipient, text):
            return False
        self.digests[recipient] = digest
        return True

    def save(self) -> None:
        try:
            atomic_file.write_text_atomic(self.path, json.dumps(self.digests, sort_keys=True))
        except OSError as error:
            print(f"worker-capacity: report record failed: {' '.join(str(error).split())}", file=sys.stderr, flush=True)


def _parent_pass_runs(states: list[worker_panes.WorkerPane], record: staff.StaffSnapshot,
                      scanned: dict[str, list[str]]) -> worker_panes.PassRuns | WorkerRunsUnread:
    """Read each run of one parent once for all its workers; a read per worker cost a minute in an empty pass."""
    ids = {state.row.id for state in states}
    try:
        return worker_panes.PassRuns(
            replace(record, rows=tuple(row for row in record.rows if row.kind != "worker" or row.id in ids)), scanned=scanned)
    except (OSError, ValueError, recorder_state.OldRecorderState) as error:
        return WorkerRunsUnread(" ".join(str(error).split()))


def _stop_observed(parent: staff.StaffRow, state: worker_panes.WorkerPane,
                   pass_runs: worker_panes.PassRuns | WorkerRunsUnread, client: herdr.Herdr, sweep: StopSweep,
                   ) -> WorkerStopped | WorkerNotStopped | StopSkipped:
    try:
        if isinstance(state, worker_panes.ClosedWorker):
            if isinstance(pass_runs, WorkerRunsUnread):
                return WorkerNotStopped(state.row.name, pass_runs.reason)
            if all(isinstance(dispatch, progress_history.NoActiveDispatch) for dispatch in pass_runs.dispatches(state.row)):
                return StopSkipped.NO_OPEN_WORK
        if not sweep.active():
            return StopSkipped.MODE_ENDED
        if isinstance(sweep.scope, StopAllWorkers) and is_test_role(state.row.name):
            from scripts.accounts import accounts
            from scripts.agents import stop_results

            row = state.row
            record = staff.local_snapshot()
            owner = staff.resolve_owner(record, row.id)
            if (isinstance(owner, staff.StaffOwner) and owner.native_session == row.current_session
                    and owner.family == "codex" and staff.worktree_host(owner.host) == staff.worktree_host(remote.local_machine())
                    and isinstance(backend := record.backends.get(row.id), staff.CodexBackend)):
                staff.require_current_owner(owner)
                now = datetime.now(timezone.utc)
                source = accounts.codex_home_label(backend.codex_home)
                claim = moves.read_member_move_claims(row.id).admitted
                if isinstance(claim, moves.MemberMoveClaim):
                    return StopSkipped.WORKER_MOVED
                if accounts.account_quota_available("codex", source, backend.codex_home, now):
                    return StopSkipped.CAPACITY_AVAILABLE
                if isinstance(target := accounts.quota_recovery_target(row, record, "codex", source, now), accounts.PickedAccount):
                    outcome = accounts.move_profile_account(row, record, target.label, "", source)
                    if isinstance(outcome, (stop_results.ClaudeUp, accounts.SessionIdlePaneClosed)):
                        return StopSkipped.CAPACITY_AVAILABLE
        return stop_worker(parent, state.row, client, sweep=sweep)
    except (herdr_types.HerdrFailure, staff.StaffRefused, OSError, ValueError, recorder_state.OldRecorderState) as error:
        return WorkerNotStopped(state.row.name, " ".join(str(error).split()))


def stop(*, repeat: bool = False) -> int:
    """Stop local Codex workers in no-worker mode.

    The quota pass repeats the stop while the mode stays on; a repeat sends only reports that changed.
    """
    sweep = StopSweep()
    if not sweep.active():
        print("No-worker mode ended during the stop.", flush=True)
        return 0
    record = staff.snapshot()
    parents = session_staff.pane_parents(record)
    observed = worker_panes.observe_parents(parents, record)
    scanned = worker_panes.parent_run_index(record)
    client = herdr.Herdr(herdr.shared_session())
    targets = [(parent, state) for parent in parents for state in observed[parent.id]
               if isinstance(record.backends.get(state.row.id), staff.CodexBackend)]
    sent = SentReports(repeat=repeat)
    if not targets:
        sent.save()
        return 0
    by_parent_states: dict[staff.StaffId, list[worker_panes.WorkerPane]] = {}
    for parent, state in targets:
        by_parent_states.setdefault(parent.id, []).append(state)
    pass_runs = {parent_id: _parent_pass_runs(states, record, scanned) for parent_id, states in by_parent_states.items()}
    delivered = True
    faults: list[str] = []
    # Too many stops at once slow the Herdr reads past each stop deadline, and then no stop is proved.
    with ThreadPoolExecutor(max_workers=min(len(targets), conf.read("shutdown").whole("worker.stop_parallel"))) as pool:
        pending: dict[Future[WorkerStopped | WorkerNotStopped | StopSkipped], staff.StaffRow] = {}
        by_parent: dict[staff.StaffId, list[Future[WorkerStopped | WorkerNotStopped | StopSkipped]]] = {}
        for parent, state in targets:
            future = pool.submit(_stop_observed, parent, state, pass_runs[parent.id], client, sweep)
            pending[future] = parent
            by_parent.setdefault(parent.id, []).append(future)
        for future in as_completed(pending):
            parent = pending[future]
            siblings = by_parent.get(parent.id, [])
            if not siblings or not all(item.done() for item in siblings):
                continue
            del by_parent[parent.id]
            outcomes = [result for item in siblings
                        if isinstance(result := item.result(), (WorkerStopped, WorkerNotStopped))]
            faults.extend(_fault_lines(parent, outcomes))
            if (text := report_text(outcomes)) and sweep.active():
                for line in [f"{parent.name}:", *text.splitlines()]:
                    print(line, flush=True)
                if sweep.active():
                    delivered = sent.send(str(parent.id), text) and delivered
    known_faults = False
    if faults and sweep.active():
        heading = "Codex worker stop is incomplete. A Codex worker that still runs can spend credits."
        text = "\n".join([heading, *faults])
        for line in [heading, *faults]:
            print(line, file=sys.stderr, flush=True)
        recipient = showrunners.load_settings()["faults_to"]
        # A repeat with the same faults is no new failure: a failed unit each pass stops a NixOS rebuild.
        known_faults = sent.already_sent(recipient, text)
        if sweep.active():
            delivered = sent.send(recipient, text) and delivered
    sent.save()
    if not sweep.active():
        print("No-worker mode ended during the stop.", flush=True)
    return 0 if delivered and (not faults or known_faults) else 1


def _account_report(scope: ExhaustedAccountCleanup, request: str) -> tuple[int, AccountCleanupReport]:
    record = staff.local_snapshot()
    sweep = StopSweep(scope)
    notices: list[CleanupNotice] = []
    faults: list[str] = []
    for identity, target in scope.workers.items():
        row = record.by_id(staff.StaffId(identity))
        director = target.get("director", "")
        name = target.get("worker_name", identity)
        outcome: WorkerStopped | WorkerNotStopped | StopSkipped = StopSkipped.WORKER_MOVED
        if row is not None and row.current_session == target["session"]:
            parent = record.parent_of(row)
            if parent is None:
                faults.append(f"{name}: the worker owner is unavailable")
            elif not director or director == parent.id:
                try:
                    outcome = stop_worker(parent, row, herdr.Herdr(herdr.shared_session()), sweep=sweep)
                except (herdr_types.HerdrFailure, staff.StaffRefused, OSError, ValueError, recorder_state.OldRecorderState) as error:
                    outcome = WorkerNotStopped(row.name, " ".join(str(error).split()))
                if not isinstance(outcome, StopSkipped):
                    faults.extend(_fault_lines(parent, [outcome]))
        if director and target.get("killed"):
            stopped = outcome if isinstance(outcome, WorkerStopped) else WorkerStopped(name, "stopped", 0)
            text = report_text([stopped]) + f"\nKilled Codex session: {target['session']}."
            if isinstance(stopped.canceled_passes, int) and stopped.canceled_passes and (pass_id := target.get("open_pass")):
                text += f"\nCanceled pass ID {pass_id}."
            key = "stopped" if isinstance(outcome, WorkerStopped) and isinstance(outcome.canceled_passes, int) else "killed"
            notices.append(CleanupNotice(director, text, f"{request}:{identity}:{key}"))
        elif director and isinstance(outcome, WorkerStopped) and (text := report_text([outcome])):
            notices.append(CleanupNotice(director, text, f"{request}:{identity}:stopped"))
        if isinstance(outcome, WorkerWithUnknownPane) and director:
            text = f"Codex worker {name} has unknown process evidence in pane {outcome.pane}. Cleanup will retry."
            notices.append(CleanupNotice(director, text, f"{request}:{identity}:unknown-pane"))
    if faults:
        heading = "Codex worker stop is incomplete. A Codex worker that still runs can spend credits."
        text = "\n".join([heading, *faults])
        print(text, file=sys.stderr, flush=True)
        recipient = showrunners.load_settings()["faults_to"]
        notices.append(CleanupNotice(recipient, text, f"{request}:faults:{hashlib.sha256(text.encode()).hexdigest()}"))
    return int(bool(faults)), AccountCleanupReport(tuple(notices))


def _send_account_notice(notice: CleanupNotice) -> bool:
    argv = session_send.send_argv("--to", notice.recipient, "--from", SENDER, "--key", notice.key,
                                 "--once-per-key", "--text", notice.text, send_script=broadcast.SEND)
    try:
        sent = run_message_command(argv, capture_output=True, text=True, check=False)
    except OSError as error:
        print(f"worker-capacity: report to {notice.recipient} failed: {error}", file=sys.stderr, flush=True)
        return False
    result = send_result.send_outcome(sent.returncode, sent.stdout)
    if isinstance(result, send_result.ConfirmedSendOutcome):
        if result.header.outcome in ("sent", "queued", "skipped"):
            return True
    detail = (sent.stdout or sent.stderr).strip() or f"exit {sent.returncode}"
    print(f"worker-capacity: report to {notice.recipient}: {detail}", file=sys.stderr, flush=True)
    return isinstance(result, send_result.ConfirmedSendOutcome) and result.header.outcome != "failed"


def _report_at(path: Path) -> AccountCleanupReport:
    try:
        return AccountCleanupReport.read(path)
    except FileNotFoundError:
        return AccountCleanupReport(())


def _merge_account_notices(notices: tuple[CleanupNotice, ...]) -> tuple[CleanupNotice, ...]:
    merged: dict[str, CleanupNotice] = {}
    for notice in notices:
        if first := merged.get(notice.key):
            lines = dict.fromkeys((*first.text.splitlines(), *notice.text.splitlines()))
            notice = CleanupNotice(first.recipient, "\n".join(lines), first.key)
        merged[notice.key] = notice
    return tuple(merged.values())


def _queue_account_notices(path: Path, notices: tuple[CleanupNotice, ...], *, restore_saved: bool = False) -> None:
    with file_lock.exclusive(path.with_suffix(".lock")):
        try:
            pending = _report_at(path).notices
        except ValueError:
            invalid = path.with_suffix(f".invalid-{time.time_ns()}")
            _ = path.rename(invalid)
            print(f"worker-capacity: saved the malformed report in {invalid}", file=sys.stderr, flush=True)
            pending = ()
        combined = (*notices, *pending) if restore_saved else (*pending, *notices)
        AccountCleanupReport(_merge_account_notices(combined)).save(path)


def _record_account_notices(path: Path, notices: tuple[CleanupNotice, ...]) -> None:
    from scripts.whoami import quota_alert

    try:
        _queue_account_notices(path, notices)
    except OSError as error:
        print(f"worker-capacity: cannot save the report: {error}", file=sys.stderr, flush=True)
    else:
        return
    with quota_alert.state_file(stop_on_mode_entry=False) as state:
        reports = state.setdefault("weekly_zero_stop_reports", {})
        saved = tuple(CleanupNotice(notice["recipient"], notice["text"], key)
                      for key, notice in reports.get(path.stem, {}).items())
        reports[path.stem] = {notice.key: {"recipient": notice.recipient, "text": notice.text}
                              for notice in _merge_account_notices((*saved, *notices))}


def _restore_account_notices(path: Path) -> bool:
    from scripts.whoami import quota_alert

    with ExitStack() as locks:
        try:
            state = locks.enter_context(quota_alert.state_file(stop_on_mode_entry=False))
        except OSError as error:
            print(f"worker-capacity: cannot read saved notices: {error}", file=sys.stderr, flush=True)
            return False
        reports = state.get("weekly_zero_stop_reports", {})
        if saved := reports.get(path.stem):
            notices = tuple(CleanupNotice(notice["recipient"], notice["text"], key) for key, notice in saved.items())
            _queue_account_notices(path, notices, restore_saved=True)
            del reports[path.stem]
    return True


def _retry_account_report(path: Path) -> int:
    if not _restore_account_notices(path):
        return 1
    if not path.is_file():
        return 0
    with file_lock.exclusive(path.with_suffix(".delivery.lock"), wait=False) as delivery:
        if delivery is file_lock.LockResult.BUSY:
            return 0
        with file_lock.exclusive(path.with_suffix(".lock")):
            report = _report_at(path)
            if not report.notices:
                path.unlink(missing_ok=True)
        for notice in report.notices:
            print(notice.text, flush=True)
            if _send_account_notice(notice):
                with file_lock.exclusive(path.with_suffix(".lock")):
                    remaining = tuple(item for item in _report_at(path).notices if item != notice)
                    if remaining:
                        AccountCleanupReport(remaining).save(path)
                    else:
                        path.unlink(missing_ok=True)
        return int(bool(_report_at(path).notices))


def _run_account_cleanup(home: Path, token: str) -> int:
    from scripts.whoami import quota_alert

    digest = hashlib.sha256(token.encode()).hexdigest()
    reports = quota_alert.STATE.parent / "quota-stop-reports"
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / f"{digest}.json"
    with file_lock.exclusive(path.with_suffix(".cleanup.lock"), wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return 1

        def cleanup(workers: list[codex_hard_stop.WorkerCleanupTarget]) -> int:
            request = f"worker-capacity:{digest}"
            scope = ExhaustedAccountCleanup(home, {target["worker"]: target for target in workers})
            result, report = _account_report(scope, request)
            if report.notices:
                _record_account_notices(path, report.notices)
            return result

        result = quota_alert.run_weekly_zero_cleanup(home, token, cleanup)
    try:
        _ = _retry_account_report(path)
    except (OSError, ValueError) as error:
        print(f"worker-capacity: cannot deliver the report: {error}", file=sys.stderr, flush=True)
    return result


def main(arguments: list[str]) -> int:
    try:
        if len(arguments) == 2 and arguments[0] == "retry-report" and re.fullmatch("[0-9a-f]{64}", arguments[1]):
            from scripts.whoami import quota_alert

            return _retry_account_report(quota_alert.STATE.parent / "quota-stop-reports" / f"{arguments[1]}.json")
        if arguments == ["stop", "--repeat"]:
            return stop(repeat=True)
        if arguments != ["stop"]:
            print(USAGE, file=sys.stderr, flush=True)
            return 2
        if (home := os.environ.get(codex_hard_stop.CLEANUP_HOME_ENV)):
            path = Path(home)
            if not path.is_absolute():
                raise ValueError("the account stop requires an absolute Codex home")
            if token := os.environ.get(codex_hard_stop.CLEANUP_REQUEST_ENV):
                return _run_account_cleanup(path, token)
            raise ValueError("the account stop requires a cleanup request")
        return stop()
    except (staff.StaffUnreadable, herdr_types.HerdrFailure, OSError, ValueError) as error:
        print(f"worker-capacity: {' '.join(str(error).split())}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
