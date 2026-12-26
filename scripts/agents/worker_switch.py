"""Keep the open task of a worker when the worker changes its program."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from functools import cache
from pathlib import Path

from scripts.agents import detached_runs
from scripts.direct import pass_record, progress_history
from scripts.herdr import herdr, herdr_types, pane_reader, pass_notices, turn_end, worker_panes
from scripts.lib import conf, models_registry, unit_runs
from scripts.production import staff, worker, worker_admission
from scripts.production.development_roles import base_kind


@dataclass(frozen=True)
class OpenWorkerTask:
    """The pass that the worker did not finish."""

    run: Path
    instance: str
    delivery: pass_record.DispatchDelivery


class NoOpenWorkerTask(Enum):
    CURRENT = "the worker has no open task"


class NoWorkerLock(Enum):
    DIRECTOR = "only a worker has a dispatch lock"


type TaskLock = worker_panes.WorkerLockHold | worker_panes.Kept | NoWorkerLock

_held: ContextVar[worker_panes.WorkerLockHold | NoWorkerLock] = ContextVar("worker_switch_lock", default=NoWorkerLock.DIRECTOR)


@contextmanager
def task_lock(row: staff.StaffRow) -> Generator[TaskLock]:
    """Hold the lock that the dispatch and the end-of-turn hook use. A nested call keeps the held lock."""
    held = _held.get()
    if base_kind(row.kind) != "worker" or not isinstance(row.parent, staff.ReportsTo):
        yield NoWorkerLock.DIRECTOR
        return
    if isinstance(held, worker_panes.WorkerLockHold) and held.owns(row):
        yield held
        return
    deadline = time.monotonic() + conf.read("direct").number("worker_publish_lock_seconds")
    with worker_panes.worker_lock(row.parent.id, staff.WorkerName.parse(row.name), deadline=deadline) as hold:
        if isinstance(hold, worker_panes.Kept):
            yield hold
            return
        with use_task_lock(hold):
            yield hold


@contextmanager
def use_task_lock(hold: worker_panes.WorkerLockHold) -> Generator[None]:
    """Let a switch use the worker lock that its caller holds."""
    token = _held.set(hold)
    try:
        yield
    finally:
        _held.reset(token)


def open_task(row: staff.StaffRow, run: Path, record: staff.StaffSnapshot) -> OpenWorkerTask | NoOpenWorkerTask:
    """Read the pass that is still open for this worker."""
    passed = worker_panes.worker_pass(row, run, record=record)
    if passed.get("status") not in ("active", "refused"):
        return NoOpenWorkerTask.CURRENT
    return OpenWorkerTask(run, str(passed.get("instance_id", "")), pass_record.dispatch_delivery(passed))


def saves_setting_only(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    """A live worker with no open task changes its program at its next assignment."""
    return row.kind == "worker" and isinstance(
        open_task(row, worker_panes.worker_run(row, record=record), record), NoOpenWorkerTask)


def with_open_task(rows: list[staff.StaffRow], record: staff.StaffSnapshot) -> list[staff.StaffRow]:
    """Select the workers that have an open task. One scan of the runs serves all of them."""
    if not rows:
        return []
    scanned = worker_panes.parent_run_index(record)
    try:
        runs = worker_panes.PassRuns(record, scanned=scanned)
    except (OSError, ValueError, staff.StaffRefused):
        read = cache(worker_panes.run_state)

        def run_for(row: staff.StaffRow) -> Path:
            return worker_panes.worker_run(row, record=record, read=read, scanned=scanned)
    else:
        def run_for(row: staff.StaffRow) -> Path:
            return runs.of(row)[0]

    def has_task(row: staff.StaffRow) -> bool:
        try:
            return not isinstance(open_task(row, run_for(row), record), NoOpenWorkerTask)
        except (OSError, ValueError, staff.StaffRefused):
            return False

    return [row for row in rows if has_task(row)]


def settle_finished_task(source: staff.StaffRow, run: Path, record: staff.StaffSnapshot) -> None:
    """Record a DONE that the stopped source wrote before its end-of-turn hook could record it."""
    hold = _held.get()
    parent = record.parent_of(source)
    if parent is None or not isinstance(hold, worker_panes.WorkerLockHold):
        return
    task = open_task(source, run, record)
    if isinstance(task, NoOpenWorkerTask):
        return
    if isinstance(source.ownership, staff.RecordedOwnership):
        # The switch fences the owner, and a fenced owner has no transcript.
        source = replace(source, ownership=replace(source.ownership, fenced=False))
    try:
        _ = turn_end.recover_completion(source, parent, run, hold, record=record,
                                        pane=worker_panes.KeepCompletedPane.KEEP)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError, staff.StaffRefused) as error:
        # The task stays open, so the new session gets it again.
        unit_runs.report_anomaly(f"anomaly: {source.name}: cannot read the result of the old session: {error}")
        return
    completion = progress_history.hook_completion(worker_panes.worker_pass(source, run, record=record))
    if isinstance(open_task(source, run, record), NoOpenWorkerTask) and isinstance(completion, progress_history.HookCompletion):
        outcome = completion.outcome
        hold.defer_until_unlock(("switch-result", task.instance),
                                lambda: pass_notices.retry_result(run, task.instance, outcome))


def bind_task(published: staff.StaffRow, task: OpenWorkerTask, settings: models_registry.LaunchSettings,
              source_family: staff.NativeFamily) -> None:
    """Give the open pass to the published session. The old session's receipts do not count for it."""
    if not progress_history.rebind_pass(task.run, published.id, task.instance, published.current_session, settings,
                                        source_family=source_family):
        return
    worker.forget_session_receipts(published, task.run, task.instance, task.delivery.completion_id)


@dataclass(frozen=True)
class TaskPrompt:
    """The part of the first prompt that names the work."""

    command: str
    ending: str = "Use the saved dispatch and message IDs. Continue the last unfinished authorized work."


class TaskPromptSent(Enum):
    EARLIER = "an earlier attempt gave the task to this session"


def _has_transcript(row: staff.StaffRow) -> bool:
    """Treat an unreadable or unknown session as one with no transcript."""
    backend = staff.backend(row)
    if isinstance(backend, staff.BackendUnavailable):
        return False
    try:
        return worker_admission.has_transcript(row, backend)
    except (OSError, ValueError):
        return False


def task_prompt(published: staff.StaffRow, task: OpenWorkerTask | NoOpenWorkerTask,
                source: staff.StaffRow) -> TaskPrompt | TaskPromptSent:
    """Send the saved task line only to a new session that does not have it."""
    if isinstance(task, NoOpenWorkerTask):
        return TaskPrompt("The worker has no open task.", "Wait for the next task.")
    runs = "".join(f"{line}\n" for line in detached_runs.resume_context_for_staff(
        task.run / detached_runs.DETACHED_RUNS_DIR, published.id))
    delivery = task.delivery
    if not delivery.line:
        return TaskPrompt(f"{runs}Continue the saved dispatch {task.instance}.")
    if published.current_session == source.current_session:
        return TaskPrompt(f"{runs}Continue the saved dispatch {delivery.completion_id}.")
    receipt = worker.dispatch_receipt(published, delivery.line, delivery.completion_id, run=task.run)
    if isinstance(receipt, worker.DispatchEvidenceUnknown) and _has_transcript(published):
        raise ValueError(f"{published.name}: cannot prove that the new session has the task: {receipt.reason}")
    if not isinstance(receipt, (worker.DispatchNotSubmitted, worker.DispatchEvidenceUnknown)):
        return TaskPromptSent.EARLIER
    return TaskPrompt(f"{runs}Continue this task. Look at the worktree first: the old session did a part of it.\n{delivery.line}")


def confirm_task(published: staff.StaffRow, task: OpenWorkerTask | NoOpenWorkerTask) -> None:
    """Record that the published session has the task, so no later command types it again."""
    if isinstance(task, OpenWorkerTask) and task.delivery.completion_id:
        progress_history.confirm_assignment_submission(task.run, task.instance, task.delivery.completion_id,
                                                       worker_thread=published.current_session)


class NoSourceSplit(Enum):
    CLOSED = "the pane of the source is closed"
    IN_USE = "another program uses the pane of the source"


def source_split(client: herdr.Herdr, pane: str, terminal: str) -> herdr.ExistingPane | NoSourceSplit:
    """Wait for the shell of the stopped source, so the worker keeps its place beside the director."""
    deadline = time.monotonic() + conf.read("shutdown").number("start_seconds")
    while True:
        row = client.pane_row(pane)
        if isinstance(row, pane_reader.NoPane) or row.get("terminal_id") != terminal:
            return NoSourceSplit.CLOSED
        if isinstance(client.pane_activity(pane), herdr.PaneAtShell):
            return herdr.ExistingPane(pane, terminal)
        if time.monotonic() >= deadline:
            return NoSourceSplit.IN_USE
        time.sleep(herdr.PANE_POLL_SECONDS)
