#!/usr/bin/env python3
"""Show, pause, exit, retire, resume, stop, or restart sessions."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys

CAST_PRODUCER = "agents cast SESSION producer [NAME] [--job TEXT] [--dry-run]"
CAST_UNIT = "agents cast SESSION unit [NAME] --showrunner SHOWRUNNER [--plan PATH] [--unit-type direct|merge|style] [--dry-run]"
SET_MODEL_EXAMPLE = "agents {command} producers fable high"


def _usage() -> str:
    from scripts.agents import set_model

    example = SET_MODEL_EXAMPLE.format(command=set_model.COMMAND)
    return f"""usage: agents COMMAND
  agents help
  agents status [ACCOUNT] [--json] [--here]
  agents pause NAME [--finish-step] [--keep-workers] --why TEXT
  agents exit NAME [--finish-step] --why TEXT
  agents pause --production SHOWRUNNER [--except UNIT ...] [--finish-step] [--keep-workers] --why TEXT
  agents resume NAME [--why TEXT] [--to ACCOUNT]
  agents resume PRODUCER --resend-opening-prompt
  agents resume --production SHOWRUNNER
  agents clone NAME NEW_NAME
  agents retire NAME [--to PRODUCER] [--duty-to STAFF | --duty-to DUTY=STAFF ...]
  agents prune-test-state
  agents duty list
  agents duty move DUTY --to STAFF
  agents delivery check
  agents rename OLD NEW [--to-doc PATH] [--to-branch NAME]
  agents move SESSION_OR_GROUP ACCOUNT_OR_GROUP [--dry-run] [--why TEXT]
  agents reboot [--dry-run]
  agents restart [ACCOUNT] [--all] [--dry-run] [--only ID[,ID...]] [--here]
  agents restart-one STAFF_ID --why REASON
  agents stop SESSION [--dry-run] | --all [--dry-run] [--only ID[,ID...]] [--account ACCOUNT]
  agents remove-stray NAME SESSION
  agents transfer NAME
  agents add-producer NAME [--job TEXT]
  {CAST_PRODUCER}
  {CAST_UNIT}
  agents promote UNIT [NEW_NAME] [--doc PATH] [--log PATH] [--dry-run]
  agents demote SHOWRUNNER [--plan PATH] [--port N] [--unit-type direct|merge|style] [--dry-run]
  agents {set_model.COMMAND} {set_model.ARGUMENTS} [OPTIONS]   (example: {example})
"""

if __name__ == "__main__" and sys.argv[1:2] == ["status"]:
    from scripts.agents import status_entry

    raise SystemExit(status_entry.main(sys.argv[1:], usage=_usage))


def _director_command(arguments: list[str]) -> bool:
    return arguments == ["_scan-director-groups"] or (
        len(arguments) == 2 and arguments[0] in ("_recover-director-groups", "_release-director-groups"))


def _release_live_director(row: staff.StaffRow) -> int:
    from scripts.message import send

    result = send.recover_director_groups(row)
    send.report_group_wait(f"director group for {row.id}", result)
    # A busy lock is a normal wait. The report above starts and ends it in the journal.
    if not isinstance(result, send.DirectorBatchLockBusy) and result.outcome not in ("sent", "queued", "kept", "skipped"):
        raise OSError(result.detail)
    return 0


def _run_director_command(arguments: list[str]) -> int:
    from scripts.message import review_hold

    owner = arguments[1] if len(arguments) == 2 else ""
    if arguments[0] != "_release-director-groups":
        return review_hold.migrate_director_group_retry(review_hold.director_retry_unit(owner), owner)

    from scripts.production import staff

    try:
        identity = staff.StaffId(owner)
        record = staff.authority_snapshot()
        row = record.by_id(identity)
        if row is not None:
            return _release_live_director(row)
        from scripts.agents import shutdown

        return shutdown.recover_director_groups(identity, record)
    except Exception as error:
        print(f"director group for {owner}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__" and _director_command(sys.argv[1:]):
    raise SystemExit(_run_director_command(sys.argv[1:]))

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Callable, Generator, Sequence
from threading import Thread
from contextvars import Context, copy_context
from dataclasses import dataclass, replace
from enum import Enum
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout, suppress
from functools import partial
from io import StringIO
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Literal, TypedDict, NamedTuple, NotRequired, cast
from uuid import uuid4

from scripts.list_stop.admission import admitted
from scripts.production import list_records
from scripts.accounts import accounts, moves, next_moves, role_map
from scripts.build_hold import override_guard
from scripts.herdr import herdr_types
from scripts.agents import set_model
from scripts.agents import worker_lifecycle
from scripts.build_queue import admission_records
from scripts.copies import copies
from scripts.direct import progress_history, recorder_state
from scripts.herdr import pane_reader, herdr, pane_launch, worker_panes
from scripts.lib import (
    process_group, process_start, conf, berth_board, berth_release, git_exclude, git_files, git_merge_tree, unit_runs, build_folders,
    waiting_rows, models_registry, registry_rows,
)
from scripts.lib import names as display_names
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.conf import UseConfiguredValue
from scripts.message import review_hold, sessions, session_send, send_budget, send_result
from scripts.message.review_hold import retirement_journal_folder
from scripts.production import (
    pause_tree,
    producer_map,
    retired_units,
    staff,
    staff_sources,
    session_staff,
    unit_config,
    unit_move,
    production_admission,
    production_log,
    showrunners,
    worker,
    unit_names,
)
from scripts.production.production_doc import (
    FieldPresent, Production, ProductionPathsError, Refusal, require_removable_checkout,
    live_paths_lock_file, optional_field, read_new_production, read_production, remember_document_rename,
)
from scripts.production.production_names import MERGE_CHECKOUT_FIELD, NOTES_DIRECTORY
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production.session_staff import production_merge_git
from scripts.production.unit_move import RenameRefused, read_json, rename_notice_path as rename_notice_path, write_json
from scripts.lib import finished_output, merged_branch, origin_deletion, scratch, time_limit
from scripts.lib.atomic_file import sync_folder, write_bytes_atomic, write_text_atomic
from scripts.worktree import worktree_records, worktrees
from scripts.agents import (
    code_mode,
    producer_lifecycle,
    producer_transfer,
    restart,
    restart_support,
    shutdown_failures,
    shutdown_record,
    staff_record,
    stop_resume,
    status_entry,
    remote_control,
    remote,
    pane_record,
    unit_retirement,
)
from scripts.agents.remote import other_machine, run_remote as run_remote, local_machine
from scripts.agents.stop_results import StopResult, ResumeResult
from scripts.whoami import agent_accounts, note_file, quota_state
from scripts.whoami.account import (
    UnknownAccountName,
    UnreadableAccount,
    named_claude_account,
)


class CommandLine(argparse.Namespace):
    role: str = ""
    showrunner: str | None = None
    plan: str | None = None
    unit_type: staff.UnitType | None = None
    cast_job: str | None = None
    command: str = ""
    session: str = ""
    batch: str = ""
    account: str | None = None
    to: str | None = None
    # argparse copies this list before it appends a value.
    duty_to: list[str] = []
    duty_action: str = ""
    duty: str = ""
    why: str = "resumed by name"
    all: bool = False
    progress: bool = False
    tree_action: bool = False
    dry_run: bool = False
    only: str = ""
    as_json: bool = False
    here: bool = False
    pid: int = 0
    proc_start: str = ""
    who: str = ""
    production: str = ""
    excluded: list[str] = []
    finish_step: bool = False
    keep_workers: bool = False
    resend_opening_prompt: bool = False
    old: str = ""
    new: str = ""
    to_doc: str | None = None
    to_branch: str | None = None
    log: Path | None = None
    requester: str = ""
    target: str = ""
    producer: str = ""
    model: str = ""
    effort: str = ""
    member: str = ""
    remove_override: bool = False
    request_id: str = ""
    preview_id: str = ""
    job: str = ""


def wait_for_workers(record: staff.StaffSnapshot) -> None:
    """Name local worker turns and wait until each turn ends."""
    from scripts.herdr import worker_panes
    from scripts.production import session_staff

    parents = session_staff.pane_parents(record)
    announced: set[str] = set()
    while True:
        waiting: set[str] = set()
        notices: set[str] = set()
        states = worker_panes.observe_parents(parents, record)
        for rows in states.values():
            for state in rows:
                label = f"{state.row.name}: {state.row.current_session}"
                if isinstance(state, worker_panes.OpenWorker) and state.status in (herdr.AgentStatus.WORKING, herdr.AgentStatus.RUNNING):
                    waiting.add(label)
                elif isinstance(state, (worker_panes.UncertainWorker, worker_panes.ProcessUnknownWorker)):
                    notices.add(f"{label}: readiness anomaly: {state.reason}")
        for line in sorted((notices | waiting) - announced):
            print(line if line in notices else f"{line}: waiting for worker turn",
                  file=sys.stderr if line in notices else sys.stdout, flush=True)
        announced.update(notices | waiting)
        if not waiting:
            return
        time.sleep(1)


def _row_at_path(path: str, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Select one row by its full staff path, or by a path under a showrunner, such as assembly/fix2.

    Return None when no row has the path, so that the caller can try a native session name.
    """
    found: dict[staff.StaffId, str] = {}
    for full in (path, *(f"{root.name}/{path}" for root in record.rows if root.kind in ("showrunner", "producer"))):
        if (row := record.by_path(full)) is not None:
            _ = found.setdefault(row.id, full)
    if len(found) == 1:
        return record.rows_by_id[next(iter(found))]
    if found:
        paths = ", ".join(sorted(found.values()))
        raise staff.StaffRefused(f"{path}: several staff rows match: {paths}; use the full path or the staff id")
    return None


def _result_code(result: StopResult | ResumeResult) -> int:
    if isinstance(result, stop_resume.SessionNotFound):
        print(f"{result.name}: no session on this machine")
        return 2
    if isinstance(result, (stop_resume.StopFailed, stop_resume.ResumeFailed)):
        print(f"{result.session_id}: {result.reason}", file=sys.stderr)
        return 1
    if isinstance(result, stop_resume.ClaudeUp):
        print(stop_resume.claude_up_line(result))
    elif isinstance(result, stop_resume.Stopped):
        print(f"{result.session_id}: stopped pid {result.pid}")
    else:
        print(f"{result.session_id}: unchanged")
    return 0


def _cancel_closed_worker_passes(row: staff.StaffRow, stopped: stop_resume.NotRunning, *, deadline: float) -> int:
    if not isinstance(row.parent, staff.ReportsTo):
        return _result_code(stopped)
    name = staff.WorkerName.parse(row.name)
    with worker_panes.worker_lock(row.parent.id, name, deadline=deadline) as hold:
        if isinstance(hold, worker_panes.Kept):
            return _result_code(stop_resume.StopFailed(stopped.session_id, hold.blocker))
        with staff.row_operation(row.id):
            record = staff.initial_snapshot()
            current = record.by_id(row.id)
            if current is None or not hold.owns(current) or current.current_session != stopped.session_id:
                return _result_code(stop_resume.StopFailed(stopped.session_id, "the worker changed before pass cancellation"))
            scanned = worker_panes.parent_run_index(record)
            primary = worker_panes.worker_run(current, record=record, scanned=scanned)
            runs = worker_panes.worker_pass_runs(current, primary, record, scanned=scanned)
            has_open = any(not isinstance(progress_history.active_dispatch(current.id, run), progress_history.NoActiveDispatch)
                           for run in runs)
            stale_runs = [run for run in runs if any(progress_history.running_ended_assignment_statuses(
                worker_panes.run_state(run), current.id))]
            if not has_open and not stale_runs:
                return _result_code(stopped)
            backend = record.backends.get(current.id)
            kind = backend.family if isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend)) else ""
            # A result can restore the pane between the stop and the worker lock.
            observed = herdr.read_conversation(stopped.session_id, kind)
            if isinstance(observed, herdr.UnknownConversation):
                return _result_code(stop_resume.StopUnproved(stopped.session_id, observed.reason))
            if isinstance(observed, herdr.LiveConversation):
                return _result_code(stop_resume.StopFailed(stopped.session_id, "the worker resumed before pass cancellation"))
            detached, ownership = worker_panes.assignment_status_evidence(record, current.id, runs, scanned=scanned)
            ended = (sum(cancellation.count for cancellation in progress_history.cancel_worker_passes_in_runs(
                runs, current.id, status_ownership=ownership))
                     if has_open else 0)
            if ended:
                passes = "pass" if ended == 1 else "passes"
                print(f"{current.name}: ended {ended} open {passes} as canceled")
            remaining_dispatches = [progress_history.active_dispatch(current.id, run) for run in runs]
            for remaining in remaining_dispatches:
                if isinstance(remaining, progress_history.ActiveDispatchUnavailable):
                    return _result_code(stop_resume.StopFailed(stopped.session_id, remaining.reason))
                if isinstance(remaining, progress_history.ActiveDispatch):
                    return _result_code(stop_resume.StopFailed(stopped.session_id, "an open pass is pending completion"))
            released = 0
            if stale_runs:
                state = worker_panes.worker_dispatch_state(current, primary, hold, detached=detached,
                                                           record=record, related_runs=runs)
                if not isinstance(state, worker_panes.DispatchHoldsWorker):
                    released = sum(progress_history.release_ended_assignment_statuses(run, current.id, ownership)
                                   for run in stale_runs)
                    if released:
                        files = "file" if released == 1 else "files"
                        print(f"{current.name}: released {released} stale assignment status {files}")
            if ended or released:
                return 0
    return _result_code(stopped)


@dataclass(frozen=True)
class StrayProducerPane:
    """A terminal that contains the selected stray conversation."""

    pane: str
    terminal: str


class ProducerCleanupStep(Enum):
    """The next step suggested by the last successful progress write."""

    STOP = "stop"
    ADMISSION = "admission"
    PANES = "panes"
    TRANSCRIPTS = "transcripts"
    COMPLETE = "complete"


@dataclass(frozen=True)
class ProvedStrayProcess:
    """A native process proved before cleanup changes its evidence."""

    pid: int
    started: str
    kind: Literal["claude", "codex"]


@dataclass(frozen=True)
class ProvedStrayTerminal:
    """The pane, tab, and terminal selected before cleanup starts."""

    pane: str
    tab: str
    terminal: str


@dataclass(frozen=True)
class PendingProducerCleanup:
    """Durable targets and progress for one proved stray conversation."""

    name: str
    session: str
    herdr_session: str
    processes: tuple[ProvedStrayProcess, ...]
    panes: tuple[ProvedStrayTerminal, ...]
    admission_matches: bool
    admission: dict[str, object]
    transcripts: tuple[Path, ...]
    step: ProducerCleanupStep = ProducerCleanupStep.STOP


def save_producer_cleanup(path: Path, cleanup: PendingProducerCleanup) -> None:
    """Persist the targets and the progress hint together."""
    write_text_atomic(path, json.dumps({
        "name": cleanup.name, "session": cleanup.session,
        "herdr_session": cleanup.herdr_session,
        "processes": [{"pid": process.pid, "started": process.started, "kind": process.kind} for process in cleanup.processes],
        "panes": [{"pane": pane.pane, "tab": pane.tab, "terminal": pane.terminal} for pane in cleanup.panes],
        "admission_matches": cleanup.admission_matches, "admission": cleanup.admission,
        "transcripts": [str(transcript) for transcript in cleanup.transcripts], "step": cleanup.step.value,
    }) + "\n", new_file_mode=0o600)


def read_producer_cleanup(path: Path, name: str, identity: str) -> PendingProducerCleanup:
    """Read cleanup evidence without observing its former process or pane."""
    saved = pane_reader.json_object(cast(object, json.loads(path.read_text())), "producer cleanup")
    if saved.get("name") != name or saved.get("session") != identity:
        raise ValueError("producer cleanup targets another name or session")
    processes: list[ProvedStrayProcess] = []
    for value in pane_reader.json_items(saved.get("processes"), "cleanup processes"):
        process = pane_reader.json_object(value, "cleanup process")
        pid = process.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise ValueError("producer cleanup has an invalid pid")
        kind = pane_reader.json_text(process.get("kind"), "cleanup process kind")
        if kind not in ("claude", "codex"):
            raise ValueError("producer cleanup has an invalid agent kind")
        processes.append(ProvedStrayProcess(pid, pane_reader.json_text(process.get("started"), "cleanup process start"), kind))
    panes: list[ProvedStrayTerminal] = []
    for value in pane_reader.json_items(saved.get("panes"), "cleanup panes"):
        pane = pane_reader.json_object(value, "cleanup pane")
        panes.append(ProvedStrayTerminal(pane_reader.json_text(pane.get("pane"), "cleanup pane id"),
            pane_reader.json_text(pane.get("tab"), "cleanup tab id"),
            pane_reader.json_text(pane.get("terminal"), "cleanup terminal id")))
    matches = saved.get("admission_matches")
    if not isinstance(matches, bool):
        raise ValueError("producer cleanup has no admission match result")
    transcripts = tuple(Path(pane_reader.json_text(value, "cleanup transcript"))
                        for value in pane_reader.json_items(saved.get("transcripts"), "cleanup transcripts"))
    if any(not transcript.is_absolute() or transcript.name != identity + ".jsonl" for transcript in transcripts):
        raise ValueError("producer cleanup has an invalid transcript target")
    return PendingProducerCleanup(name, identity,
        pane_reader.json_text(saved.get("herdr_session"), "cleanup herdr session"), tuple(processes), tuple(panes), matches,
        pane_reader.json_object(saved.get("admission"), "cleanup admission"), transcripts,
        ProducerCleanupStep(pane_reader.json_text(saved.get("step"), "cleanup step")))


def finish_producer_cleanup(path: Path, cleanup: PendingProducerCleanup, admission: Path) -> int:
    """Complete saved steps and retain their evidence through every failure."""
    client = herdr.Herdr(cleanup.herdr_session)
    for process in cleanup.processes:
        observed = sessions.process_liveness(process.pid, process.started)
        if isinstance(observed, sessions.SessionLivenessUnknown):
            raise OSError(observed.reason)
        if isinstance(observed, sessions.SessionNotLive):
            continue
        result = stop_resume.stop(cleanup.session, process.kind, deadline=worker_lifecycle.effective_deadline())
        observed = sessions.process_liveness(process.pid, process.started)
        if isinstance(observed, sessions.SessionLivenessUnknown):
            raise OSError(observed.reason)
        if isinstance(observed, sessions.LiveSessionProcess):
            reason = result.reason if isinstance(result, stop_resume.StopFailed) else "stop is incomplete"
            raise ValueError(f"saved pid {process.pid} is still running: {reason}")
    transcripts = tuple(sorted(set(cleanup.transcripts) | set(sessions.transcript_locations(cleanup.session))))
    cleanup = replace(cleanup, step=ProducerCleanupStep.ADMISSION, transcripts=transcripts)
    save_producer_cleanup(path, cleanup)
    admission_identity = cleanup.admission.get("session_id", "")
    if cleanup.admission_matches and admission_identity in ("", cleanup.session) and admission.exists():
        saved = pane_reader.json_object(cast(object, json.loads(admission.read_text())), "producer admission")
        if saved == cleanup.admission:
            admission.unlink()
            sync_folder(admission.parent)
    cleanup = replace(cleanup, step=ProducerCleanupStep.PANES)
    save_producer_cleanup(path, cleanup)
    for pane in cleanup.panes:
        current = client.pane_row(pane.pane)
        if isinstance(current, pane_reader.NoPane):
            continue
        if current.get("tab_id") != pane.tab:
            raise ValueError(f"{pane.pane}: stray tab identity changed")
        client.wait_for_shell_after_stop(pane.pane)
        _ = client.close_retained_pane(pane.pane, terminal=pane.terminal, target=cleanup.session)
        if not isinstance(client.pane_row(pane.pane), pane_reader.NoPane):
            raise ValueError(f"{pane.pane}: stray pane closure is incomplete")
    cleanup = replace(cleanup, step=ProducerCleanupStep.TRANSCRIPTS)
    save_producer_cleanup(path, cleanup)
    for transcript in cleanup.transcripts:
        if transcript.exists():
            transcript.unlink()
        try:
            sync_folder(transcript.parent)
        except FileNotFoundError:
            pass
    _ = shutdown_failures.forget((cleanup.session,))
    cleanup = replace(cleanup, step=ProducerCleanupStep.COMPLETE)
    save_producer_cleanup(path, cleanup)
    path.unlink()
    sync_folder(path.parent)
    print(f"{cleanup.session}: removed stray")
    return 0


def stray_producer_panes(client: herdr.Herdr, identity: str) -> list[StrayProducerPane]:
    """Retain only panes with native evidence or an idle retained conversation."""
    retained = pane_record.read_strict(client.session)
    record = staff.initial_snapshot()
    observed = herdr.read_conversation(identity)
    if isinstance(observed, herdr.UnknownConversation):
        raise ValueError(observed.reason)
    selected: list[StrayProducerPane] = []
    for pane in client.panes():
        entry = retained.get(pane["pane_id"])
        retained_identity = ""
        if entry is not None:
            owner = record.by_member_reference(pane_launch.reference_id(entry))
            retained_identity = owner.current_session if owner is not None else pane_launch.reference_id(entry)
        if isinstance(observed, herdr.StoppedConversation) and retained_identity != identity:
            continue
        info = pane_reader.json_object(client.result("pane", "process-info", "--pane", pane["pane_id"]).get("process_info"),
                                 "stray pane process info")
        foreground = pane_reader.foreground_pane_owner(info)
        if isinstance(foreground, pane_reader.UnprovedForegroundOwner):
            continue
        if isinstance(foreground, pane_reader.NoForegroundAgent):
            matches = (retained_identity == identity
                       and isinstance(client.pane_activity(pane["pane_id"]), herdr.PaneAtShell))
        else:
            matches = (isinstance(observed, herdr.LiveConversation)
                       and foreground.pid in observed.pids and foreground.kind == observed.kind
                       and pane_reader.read_foreground_pane_owner(foreground, pane).current_identity == identity)
        if matches:
            selected.append(StrayProducerPane(pane["pane_id"], pane_reader.json_text(pane.get("terminal_id"), "stray terminal")))
    return selected


def remove_stray_producer(name: str, session: str) -> int:
    """Stop a proved stray and remove its terminal, transcripts, and admission record."""
    identity = str(staff.native_id(session))
    admission = stop_resume.producer_admission_record(name)
    with staff.slot_operation("producer-first-" + name, name), staff.row_operation(name):
        record = staff.initial_snapshot()
        owners = [row for row in record.rows if base_kind(row.kind) == "producer" and row.name == name]
        if len(owners) > 1:
            raise ValueError(f"{name}: several producer rows match")
        if any(row.current_session == identity for row in record.rows):
            raise ValueError(f"{identity}: current_session belongs to a staff row; removal refused")
        cleanup_path = admission.with_name(f".producer-cleanup-{name}-{identity}")
        if cleanup_path.exists():
            return finish_producer_cleanup(cleanup_path, read_producer_cleanup(cleanup_path, name, identity), admission)
        client = herdr.Herdr(herdr.shared_session())
        panes = stray_producer_panes(client, identity)
        saved: dict[str, object] = {}
        if admission.exists():
            saved = pane_reader.json_object(cast(object, json.loads(admission.read_text())), "producer admission")
        retained = pane_record.read_strict(client.session)
        admission_identity = saved.get("session_id", "")
        admission_matches = admission_identity == identity
        if admission_identity == "":
            for pane in panes:
                if saved.get("pane") != pane.pane:
                    continue
                if saved.get("terminal") == pane.terminal:
                    admission_matches = True
                    break
                entry = retained.get(pane.pane)
                if entry is not None:
                    owner = record.by_member_reference(pane_launch.reference_id(entry))
                    retained_identity = owner.current_session if owner is not None else pane_launch.reference_id(entry)
                    if retained_identity == identity:
                        admission_matches = True
                        break
        observed = herdr.read_conversation(identity)
        if isinstance(observed, herdr.UnknownConversation):
            raise ValueError(observed.reason)
        processes: list[ProvedStrayProcess] = []
        if isinstance(observed, herdr.LiveConversation):
            conflicts = stop_resume.producer_conflicts(name, client)
            if not admission_matches and not any(
                    found == identity or any(place == pane.pane for pane in panes) for found, place in conflicts):
                raise ValueError(f"{identity}: session has no producer name or pane proof for {name}")
            for pid in observed.pids:
                native = pane_reader.native_process(pid, observed.kind)
                if native.current_identity != identity:
                    raise ValueError(f"{pid}: stray native identity changed")
                processes.append(ProvedStrayProcess(pid, native.started, observed.kind))
        terminals: list[ProvedStrayTerminal] = []
        for pane in panes:
            current = client.pane_row(pane.pane)
            if isinstance(current, pane_reader.NoPane) or current.get("terminal_id") != pane.terminal:
                raise ValueError(f"{pane.pane}: stray terminal identity changed")
            terminals.append(ProvedStrayTerminal(pane.pane, pane_reader.json_text(current.get("tab_id"), "stray tab"), pane.terminal))
        transcripts = tuple(sessions.transcript_locations(identity))
        if not processes and not panes and not transcripts and not admission_matches:
            forgotten = shutdown_failures.forget((identity,))
            print(f"{identity}: {'removed the record of its failed start' if forgotten else 'unchanged'}")
            return 0
        cleanup = PendingProducerCleanup(name, identity, client.session, tuple(processes), tuple(terminals),
                                         admission_matches, saved, transcripts)
        save_producer_cleanup(cleanup_path, cleanup)
        return finish_producer_cleanup(cleanup_path, cleanup, admission)


def _message(row: staff.StaffRow, text: str, *, require_live: bool = False,
             key: str = "") -> restart_support.MessageSendOutcome:
    address = str(row.id)
    if not require_live:
        prefix = "codex:" if isinstance(staff.backend(row), staff.CodexBackend) else "session:"
        address = prefix + row.current_session
    try:
        result = restart_support.send_message(address, "agents lifecycle", text, key=key,
                                              recipient_kind=row.kind if require_live else None,
                                              once_per_key=bool(key))
    except (OSError, ValueError, RuntimeError) as error:
        result = restart_support.MessageUnconfirmed(kind="unconfirmed", reason=str(error))
    accepted = (restart_support.message_was_accepted(result) if key else restart_support.message_was_delivered(result))
    if not accepted:
        purpose = "pause notice" if text == review_hold.PAUSE_NOTICE else "continuation delivery"
        print(f"anomaly: {row.name}: {purpose}: {result}", file=sys.stderr)
    return result


def _deliver_pending_resume(row: staff.StaffRow, *, started: stop_resume.ClaudeUp | None = None) -> int:
    pending = row.resume_pending
    assert isinstance(pending, staff.ResumePending)
    text = review_hold.PAUSE_CONTINUATION
    keep_workers = pending.original_pause.keep_workers
    if not keep_workers:
        workers = (quota_state.no_worker_notice() if quota_state.no_worker_mode()
                   else review_hold.RESUME_WORKERS_NOTICE)
        text = f"{text} {workers}"
    courier = row.mailbox_owner == staff.MailboxOwner.CARGO_COURIER
    delivery = (_continue_with_courier(row, text) if courier
                else _message(row, text, require_live=True, key=pending.key) if keep_workers
                else _message(row, text, key=pending.key))
    if restart_support.message_was_accepted(delivery) or courier and delivery["kind"] == "kept":
        current = staff.finish_resume(row.id, pending.key)
        if isinstance(current.paused, staff.Active) and isinstance(current.exited, staff.Active):
            shutdown_record.remove_started([str(row.id)])
            if started is None:
                print(f"{row.name}: active")
        return 0
    if delivery["kind"] == "rejected":
        _ = staff.finish_resume(row.id, pending.key, restore_pause=True)
    return 1


def _continue_with_courier(row: staff.StaffRow, text: str) -> restart_support.MessageSendOutcome:
    """Send the continuation as ordinary mail, because cargo-courier has no rules for a pause message.

    The pause already ended. The pending resume stays until a send is accepted, so a stop here loses no message.
    """
    prefix = "codex:" if isinstance(staff.backend(row), staff.CodexBackend) else "session:"
    try:
        result = restart_support.send_message(prefix + row.current_session, "agents lifecycle", text, urgent=True)
    except (OSError, ValueError, RuntimeError) as error:
        result = restart_support.MessageUnconfirmed(kind="unconfirmed", reason=str(error))
    if result["kind"] not in ("sent", "kept"):
        print(f"anomaly: {row.name}: continuation delivery: {result}", file=sys.stderr)
    return result


def _finish_tasks(row: staff.StaffRow, record: staff.StaffSnapshot) -> None:
    from scripts.lib.resume_message import BusyPass
    from scripts.production import worker

    children = record.children(row.id, "worker")
    while any(isinstance(worker.own_pass(child, record), BusyPass) for child in children):
        time.sleep(1)
    wait_for_workers(staff.StaffSnapshot(tuple(children)))


def _worktree_is_remote(row: staff.StaffRow) -> bool:
    return not isinstance(row.worktree, staff.WorktreeUnfilled) and not unit_retirement.unit_machine_is_local(row.worktree.machine)


def _paused_resume_needs_message(row: staff.StaffRow) -> bool:
    remote = (_worktree_is_remote(row) if not isinstance(row.worktree, staff.WorktreeUnfilled) else
              isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and not unit_retirement.unit_machine_is_local(row.doc.machine))
    return isinstance(row.paused, staff.Paused) and (remote or isinstance(
        stop_resume.running_on_account(str(row.current_session), "", kind=models_registry.conversation_family(row)),
        stop_resume.ClaudeUp))


def _resume_worker(row: staff.StaffRow, options: CommandLine) -> int:
    """Resume a worker with no machine of its own through its parent (List 2730)."""
    parent = staff.initial_snapshot().by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
    if parent is None:
        print(f"{row.name}: resume refused because the worker has no parent staff row", file=sys.stderr)
        return 1
    machine = stop_resume.member_machine(parent)
    if machine and not unit_retirement.unit_machine_is_local(machine):
        return _resume_on(row, machine, options)
    from scripts.production import worker

    # The restore checks no-worker mode and the holds. Then it ends the pause or the exit, and starts the worker.
    code = worker.restore(parent.id, only=frozenset({row.id}), worker_hold=worker.WorkerHold.END)
    if code == worker.ExitCode.OK:
        current = staff.initial_snapshot().by_id(row.id)
        if (staff.is_paused_or_exited(row) and current is not None
                and (current.paused, current.exited) == (row.paused, row.exited)):
            # The worker needed no start, so its pause or its exit is still there.
            _ = staff.resume(str(row.id))
        print(f"{row.name}: restored under {parent.name}")
    return int(code)


def _forward_resume(row: staff.StaffRow, options: CommandLine) -> int | None:
    """Resume a staff row on its configured workstation."""
    machine = stop_resume.member_machine(row)
    if not machine and base_kind(row.kind) == "worker":
        return _resume_worker(row, options)
    if not machine:
        if options.production:
            # Keep the local lookup for production units without a recorded machine.
            return None
        print(f"{row.name}: resume refused because the staff row has no machine", file=sys.stderr)
        return 1
    if unit_retirement.unit_machine_is_local(machine):
        return None
    return _resume_on(row, machine, options)


def _resume_on(row: staff.StaffRow, machine: str, options: CommandLine) -> int:
    """Run the resume on the other workstation that holds the row."""
    if options.here:
        print(f"{row.name}: session is on {machine}", file=sys.stderr)
        return 1
    route = remote.machine_alias(machine)
    if isinstance(route, remote.MachineNameRefused):
        print(f"{row.name}: {route.reason}", file=sys.stderr)
        return 1
    if route.alias != other_machine():
        print(f"{row.name}: no resume route to {machine}", file=sys.stderr)
        return 1
    arguments = ["resume", "--here", f"--why={options.why}"]
    if options.to is not None:
        arguments.append(f"--to={options.to}")
    arguments.extend(("--", str(row.id)))
    code, output = run_remote(arguments)
    if code == 255:
        print(f"{row.name}: cannot reach {machine} to resume the session", file=sys.stderr)
        return 1
    if output:
        print(output)
    elif code:
        print(f"{row.name}: resume failed on {machine} (status {code})", file=sys.stderr)
    return code


def _local_keep_workers_refusal(row: staff.StaffRow) -> str:
    try:
        observed = herdr.read_conversation(str(row.current_session))
        kind = observed.kind if isinstance(observed, herdr.LiveConversation) else pane_launch.current_kind(row)
    except (OSError, ValueError, herdr_types.HerdrFailure):
        return "The director's backend is unavailable. Use the default pause."
    if kind == "codex":
        return "The running Codex hook is unverified. Use the default pause."
    return ""


def _keep_workers_refusal(row: staff.StaffRow) -> str:
    machine = stop_resume.member_machine(row)
    if machine and not unit_retirement.unit_machine_is_local(machine):
        status, output = run_remote(["_keep-workers-check", str(row.id), str(row.current_session)])
        if status == 0 and output.strip() == "claude":
            return ""
        if status == 2 and output.strip():
            return " ".join(output.splitlines())
        return f"Cannot check the director on {machine}. Use the default pause."
    return _local_keep_workers_refusal(row)


def _remote_keep_workers_check(identity: str, session: str) -> int:
    try:
        row = staff.initial_snapshot().by_id(staff.StaffId(identity))
        if row is None or row.current_session != session:
            raise ValueError("the director changed before the hook check")
        machine = stop_resume.member_machine(row)
        if machine and not unit_retirement.unit_machine_is_local(machine):
            raise ValueError(f"the director belongs to {machine}")
        reason = _local_keep_workers_refusal(row)
    except (OSError, ValueError, staff.StaffRefused) as error:
        reason = " ".join(str(error).splitlines()) + ". Use the default pause."
    if reason:
        print(reason)
        return 2
    print("claude")
    return 0


def _check_paused_profile(row: staff.StaffRow) -> bool:
    if not (isinstance(row.paused, staff.Paused) or isinstance(row.resume_pending, staff.ResumePending)):
        return False
    if not moves.is_profile_member(row, base_kind(row.kind)):
        return False
    if is_test_kind(row.kind) or role_map.is_role_map_host():
        return True
    # Only the host with the original receipt can finish a live publication.
    for saved in moves.profile_submissions():
        if saved.result:
            continue
        with suppress(ValueError):
            match cast(object, json.loads(saved.preview)):
                case {"owner": str(owner), "requested_account": str(account)} if owner == row.id and account:
                    return True
                case _:
                    continue
    return False


def _finish_paused_profile_publication(row: staff.StaffRow) -> None:
    group = moves.member_group(row)
    pending = moves.paused_profile_publication(row.id, group)
    if pending is None:
        return
    if pending.registry_host and pending.registry_host != next_moves.profile_registry_host():
        machine = stop_resume.member_machine(row)
        if not machine and base_kind(row.kind) == "worker" and isinstance(row.parent, staff.ReportsTo):
            parent = staff.initial_snapshot().by_id(row.parent.id)
            if parent is not None:
                machine = stop_resume.member_machine(parent)
        if machine and not unit_retirement.unit_machine_is_local(machine):
            return
        raise ValueError(moves.PAUSED_PROFILE_PUBLICATION_PENDING)
    accounts.replay_paused_profile(row.id, group, pending)


@contextmanager
def _pause_tree_lock(options: CommandLine) -> Generator[None]:
    if options.command == "exit" or options.production or options.here or not staff.is_owner():
        yield
        return
    lock_path = staff.record_path().with_suffix(".pause-tree.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(lock_path, wait=False) as hold:
        if hold is LockResult.BUSY:
            raise ValueError("A pause or resume command is already active.")
        yield


def _lifecycle(options: CommandLine) -> int:
    from scripts.production import session_staff

    why = options.why
    try:
        record = staff.initial_snapshot()
    except (OSError, ValueError, staff.StaffRefused) as error:
        if options.progress:
            raise
        print(f"anomaly: staff hold: {error}", file=sys.stderr)
        record = staff.StaffSnapshot(())
    expanded = False
    target = options.session
    if options.production:
        production = session_staff.production_members(record).get(options.production, ())
        excluded = session_staff.excluded_unit_ids(production, options.excluded, options.production)
        rows = [row for row in production if row.id not in excluded]
    else:
        matches = [member for member in record.rows if base_kind(member.kind) == "unit" and member.name == options.session]
        row = (record.by_member_reference(options.session)
               or (matches[0] if len(matches) == 1 else record.by_path(options.session)))
        if row is None and options.command != "exit":
            found = producer_map.find_member(options.session, record, pause_tree.DIRECTORS)
            if isinstance(found, staff.StaffRow):
                row = found
            elif found.matches:
                raise ValueError(found.reason(pause_tree.DIRECTORS))
        if row is None and options.command == "resume":
            named = [member for member in record.rows if member.name == options.session]
            if len(named) == 1 and moves.is_profile_member(named[0], base_kind(named[0].kind)):
                row = named[0]
        rows = [row] if row is not None else []
        if row is not None and options.command != "exit" and not options.here:
            target = row.name
            if options.command == "pause" and base_kind(row.kind) not in ("unit", "showrunner", "producer"):
                raise ValueError("Choose a unit, showrunner or producer to pause.")
            expanded = options.command == "pause"
            if base_kind(row.kind) in ("producer", "showrunner"):
                mapping = producer_map.read_rows()
                if options.command == "pause" or row.id not in pause_tree.paused_descendants(record, mapping):
                    rows = list(pause_tree.tree(row, record, mapping))
                    expanded = True
        if not rows:
            if options.command == "resume":
                named = [member for member in record.rows if member.name == options.session]
                if len(named) == 1:
                    forwarded = _forward_resume(named[0], options)
                    if forwarded is not None:
                        return forwarded
                if options.here:
                    print(f"{options.session}: no staff row on this machine", file=sys.stderr)
                    return 1
                return _result_code(stop_resume.resume(options.session, why=why, to=options.to))
            raise staff.StaffNotFound(staff.StaffId(options.session))
    if (expanded or options.progress) and record.completeness is not staff.StaffCompleteness.COMPLETE:
        raise ValueError("The staff record is incomplete.")
    if options.progress and not all(base_kind(row.kind) in ("unit", "showrunner", "producer") for row in rows):
        raise ValueError("Choose a unit, showrunner or producer.")
    if not (expanded or options.progress):
        return _lifecycle_rows(options, rows, record)
    if not staff.is_owner():
        arguments = [options.command, f"--why={why}", rows[0].id]
        if options.progress:
            arguments.append("--progress")
        if options.keep_workers:
            arguments.append("--keep-workers")
        if options.finish_step:
            arguments.append("--finish-step")
        if options.to is not None:
            arguments.append(f"--to={options.to}")
        code, output = run_remote(arguments, limit={"kind": "while link alive"},
                                  progress=(lambda line: print(line, flush=True)) if options.progress else None)
        if output:
            print(output, flush=True)
        if code == 255:
            raise OSError("The staff authority could not confirm the pause action.")
        return code
    options.tree_action = True
    return _run_pause_tree(options, rows, record, target)


def _run_pause_tree(options: CommandLine, rows: list[staff.StaffRow], record: staff.StaffSnapshot,
                    target: str) -> int:
    resume = options.command == "resume"
    selected = [row for index, row in enumerate(rows)
                if (resume and not index)
                or (not isinstance(row.exited, staff.Exited) and
                    (not resume or isinstance(row.paused, staff.Paused) or isinstance(row.resume_pending, staff.ResumePending)))]

    def report(done: int, row: staff.StaffRow | None = None) -> None:
        if options.progress:
            print("pause-progress " + json.dumps({"name": target, "done": done, "total": len(selected),
                "member": str(row.id) if row is not None else "",
                "running": pause_tree.can_run(row) if row is not None else False}), flush=True)

    report(0)
    code = 0
    for done, row in enumerate(selected, 1):
        try:
            if resume:
                code = max(code, _lifecycle_rows(options, [row], record))
            else:
                current = staff.initial_snapshot()
                member = current.by_id(row.id)
                if member is None or member not in staff.active(current, row.kind):
                    raise ValueError("The selected staff row is no longer active.")
                code = max(code, _lifecycle_rows(options, [member], current))
        except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound, herdr_types.HerdrFailure) as error:
            print(f"{row.name}: {error}", file=sys.stderr)
            code = max(code, 2)
        if options.progress:
            report(done, staff.initial_snapshot().by_id(row.id))
    return code


def _lifecycle_rows(options: CommandLine, rows: list[staff.StaffRow], record: staff.StaffSnapshot) -> int:
    why = options.why
    target = options.to
    code = 0
    for row in rows:
        if options.command == "resume":
            if not isinstance(row.worktree, staff.RemovedWorktree) and _check_paused_profile(row):
                try:
                    _finish_paused_profile_publication(row)
                except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound,
                        herdr_types.HerdrFailure, subprocess.TimeoutExpired) as error:
                    reason = " ".join(str(error).splitlines())
                    print(f"{row.name}: {reason}", file=sys.stderr)
                    code = max(code, 1)
                    continue
            if not isinstance(row.worktree, staff.RemovedWorktree):
                forwarded = _forward_resume(row, options)
                if forwarded is not None:
                    code = max(code, forwarded)
                    continue
            with ExitStack() as operation:
                try:
                    _ = operation.enter_context(staff.row_operation(str(row.id)))
                except staff.StaffRefused as error:
                    if not options.production:
                        raise
                    print(f"shutdown: StaffRefused: {error}", file=sys.stderr)
                    code = 2
                    continue
                current = staff.initial_snapshot().by_id(row.id)
                if current is None:
                    print(f"{row.name}: staff row is missing", file=sys.stderr)
                    code = 2
                    continue
                row = current
                if isinstance(row.worktree, staff.RemovedWorktree):
                    print(f"{row.name}: worktree is removed. Use agents retire {row.id} to remove the record.",
                          file=sys.stderr)
                    code = 2
                    continue
                if _check_paused_profile(row):
                    try:
                        if moves.paused_profile_operation(row.id, moves.member_group(row)):
                            raise ValueError(moves.PAUSED_PROFILE_PUBLICATION_PENDING)
                    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                        print(f"{row.name}: {error}", file=sys.stderr)
                        code = max(code, 1)
                        continue
                started: stop_resume.ClaudeUp | None = None
                if isinstance(row.resume_pending, staff.ResumePending) and isinstance(row.paused, staff.Active):
                    if isinstance(row.exited, staff.Exited):
                        result = stop_resume.resume(str(row.id), why=why, to=target)
                        code = max(code, _result_code(result))
                        if not isinstance(result, stop_resume.ClaudeUp):
                            continue
                        started = result
                        row = staff.resume(str(row.id))
                    status = _deliver_pending_resume(row, started=started)
                    code = max(code, status)
                    continue
                pause = row.paused
                if isinstance(pause, staff.Paused):
                    takeover_pending = base_kind(row.kind) in ("unit", "showrunner") and isinstance(
                        stop_resume.pending_director_opening(row), code_mode.PendingDirectorOpening)
                    if (takeover_pending or stop_resume.has_open_live_switch(row)
                            or not _paused_resume_needs_message(row)):
                        result = stop_resume.resume(str(row.id), why=why, to=target, keep_workers=pause.keep_workers)
                        code = max(code, _result_code(result))
                        if base_kind(row.kind) in ("unit", "showrunner") or not isinstance(result, stop_resume.ClaudeUp):
                            continue
                        started = result
                    status = _deliver_pending_resume(staff.begin_resume(row.id, pause), started=started)
                    code = max(code, status)
                else:
                    result = stop_resume.resume(str(row.id), why=why, to=target)
                    if isinstance(result, stop_resume.ClaudeUp) and base_kind(row.kind) != "producer" and isinstance(row.exited, staff.Exited):
                        _ = staff.resume(str(row.id))
                    code = max(code, _result_code(result))
            continue
        if options.command == "exit" and base_kind(row.kind) == "producer":
            if _worktree_is_remote(row):
                outcome = unit_remote_command("exit-producer", row, record, why=why)
                stopped = outcome["code"]
            else:
                result = stop_resume.stop_producer(row.id, why, deadline=worker_lifecycle.effective_deadline())
                stopped = 0 if isinstance(result, (stop_resume.Stopped, stop_resume.NotRunning)) else _result_code(result)
            if not stopped:
                print(f"{row.name}: exited")
            code = max(code, stopped)
            continue
        if options.keep_workers and base_kind(row.kind) in ("unit", "showrunner") and (reason := _keep_workers_refusal(row)):
            print(f"{row.name}: --keep-workers refused. {reason}", file=sys.stderr)
            code = 2
            continue
        already_exited = options.command == "exit" and isinstance(row.exited, staff.Exited)
        held = row if already_exited else staff.pause(str(row.id), why, keep_workers=options.keep_workers)
        remote_exit = options.command == "exit" and _worktree_is_remote(row)
        if options.finish_step and not remote_exit:
            _finish_tasks(row, record)
        if remote_exit:
            outcome = unit_remote_command("stop", row, record, finish_step=options.finish_step)
            stopped = int(outcome["code"])
        elif options.keep_workers:
            stopped = 0
        elif options.tree_action:
            stopped = _stop_pause_workers(row, record)
        else:
            unresolved = stop_resume.stop_unit_workers(row.id, record)
            stopped = int(bool(unresolved))
            if options.command == "exit":
                stopped = max(stopped, _result_code(stop_resume.stop(str(row.id), deadline=worker_lifecycle.effective_deadline())))
        code = max(code, stopped)
        if options.command == "exit":
            if stopped:
                continue
            if not already_exited:
                held = staff.exit(str(row.id), why)
        else:
            _ = _message(row, review_hold.PAUSE_NOTICE)
        print(f"{row.name}: {'exited' if isinstance(held.exited, staff.Exited) else 'paused'}")
        for lock in staff.delivery_locks(held) if isinstance(held.exited, staff.Exited) else ():
            print(lock.exited)
    return code


def _stop_pause_workers(row: staff.StaffRow, record: staff.StaffSnapshot) -> int:
    if not record.children(row.id, "worker"):
        return 0
    machine = stop_resume.member_machine(row)
    if not machine or unit_retirement.unit_machine_is_local(machine):
        return int(bool(stop_resume.stop_unit_workers(row.id, record)))
    status, output = run_remote(["_pause-tree-workers", row.id], limit={"kind": "while link alive"})
    if status:
        print(f"{row.name}: {output or 'Worker stop failed on ' + machine}", file=sys.stderr)
    return int(bool(status))


def _restart_account(requested: str | None) -> restart.AllRestartAccounts | accounts.AccountSelection:
    """Resolve an optional account for restart selection."""
    if not requested:
        return restart.AllRestartAccounts()
    parsed = note_file.parse_account_label(requested)
    if isinstance(parsed, note_file.NumberedAccountLabel) and parsed.tool == "codex":
        if not isinstance(note_file.read_note(note_file.note_path(parsed.label)), note_file.Note):
            raise UnknownAccountName(f"unknown account {parsed.label}")
        home = agent_accounts.codex_account_home(parsed.label)
        return accounts.CodexWorkersAccount(home.label, home.home)
    named = named_claude_account(requested)
    return accounts.NamedAccount(named.label, accounts.account_dir(named.label))


def _parse_command(arguments: list[str]) -> CommandLine:
    parser = argparse.ArgumentParser(prog="agents", usage=_usage().removeprefix("usage: ").rstrip())
    commands = parser.add_subparsers(prog=parser.prog, dest="command", required=True, metavar="COMMAND")
    command = commands.add_parser("stop")
    selection = command.add_mutually_exclusive_group(required=True)
    _ = selection.add_argument("session", nargs="?")
    _ = selection.add_argument("--all", action="store_true")
    _ = command.add_argument("--dry-run", action="store_true")
    _ = command.add_argument("--only", default="")
    _ = command.add_argument("--account", dest="account")
    command = commands.add_parser("clone")
    _ = command.add_argument("session", metavar="NAME")
    _ = command.add_argument("new", metavar="NEW_NAME")
    command = commands.add_parser("remove-stray")
    _ = command.add_argument("producer", metavar="NAME")
    _ = command.add_argument("session", metavar="SESSION")
    command = commands.add_parser("transfer")
    _ = command.add_argument("producer", metavar="NAME")
    command = cast_parser = commands.add_parser("cast", usage=f"{CAST_PRODUCER}\n       {CAST_UNIT}",
        description="Make a live session a producer or a unit. Resume its conversation on the role account.")
    _ = command.add_argument("session", metavar="SESSION", help="Herdr tab name or native session ID")
    _ = command.add_argument("role", choices=("producer", "unit"))
    _ = command.add_argument("producer", metavar="NAME", nargs="?", default="", help="The tab name is the default. An ID needs NAME.")
    _ = command.add_argument("--job", dest="cast_job", metavar="TEXT", help="Job for the producer README")
    _ = command.add_argument("--showrunner")
    _ = command.add_argument("--plan", metavar="PATH")
    _ = command.add_argument("--unit-type", choices=staff.UNIT_TYPES)
    _ = command.add_argument("--dry-run", action="store_true", help="Show the request without changes")
    command = commands.add_parser("add-producer")
    _ = command.add_argument("producer", metavar="NAME")
    _ = command.add_argument("--job", default="")
    example = SET_MODEL_EXAMPLE.format(command=set_model.COMMAND)
    model_command = commands.add_parser(
        set_model.COMMAND, usage="%(prog)s [-h] ROLE [MODEL [EFFORT]] [--member MEMBER] [OPTIONS]",
        description=f"Example: {example}")
    _ = model_command.add_argument("role", metavar="ROLE")
    _ = model_command.add_argument("model", metavar="MODEL", nargs="?", default="")
    _ = model_command.add_argument("effort", metavar="EFFORT", nargs="?", default="")
    _ = model_command.add_argument("--member", default="", help="Select a producer, showrunner, unit or worker, or a named test profile for design or review.")
    _ = model_command.add_argument("--remove-override", action="store_true", help="Remove the selected named override.")
    _ = model_command.add_argument("--account", help="Move --member to this numbered account, or check the account with --dry-run.")
    _ = model_command.add_argument("--request-id", default="", help="Identify the request.")
    _ = model_command.add_argument("--preview-id", default="", help="Submit or retry with the same preview ID and request ID.")
    _ = model_command.add_argument("--dry-run", action="store_true", help="Print the preview.")
    for verb in ("pause", "exit", "resume"):
        command = commands.add_parser(verb)
        selection = command.add_mutually_exclusive_group(required=True)
        _ = selection.add_argument("session", nargs="?")
        _ = selection.add_argument("--production", default="")
        if verb != "exit":
            _ = command.add_argument("--progress", action="store_true", help=argparse.SUPPRESS)
        if verb == "resume":
            _ = command.add_argument("--here", action="store_true", help=argparse.SUPPRESS)
            _ = command.add_argument("--resend-opening-prompt", action="store_true")
            _ = command.add_argument("--to")
            _ = command.add_argument("--why", default="resumed by name")
        else:
            _ = command.add_argument("--why", required=True)
            _ = command.add_argument("--finish-step", action="store_true")
            _ = command.add_argument("--except", dest="excluded", action="append", default=[])
            if verb == "pause":
                _ = command.add_argument("--keep-workers", action="store_true")
    command = commands.add_parser("retire")
    _ = command.add_argument("session")
    _ = command.add_argument("--to")
    _ = command.add_argument("--duty-to", metavar="[DUTY=]STAFF", action="append", default=[])
    _ = commands.add_parser("prune-test-state", help="Finish test showrunner retirements and remove unused test overrides and pins.")
    command = commands.add_parser("duty")
    duty_commands = command.add_subparsers(dest="duty_action", required=True)
    _ = duty_commands.add_parser("list", help="Show the holder of each duty.")
    command = duty_commands.add_parser("move", help="Assign a duty to a staff member.")
    _ = command.add_argument("duty", metavar="DUTY", choices=tuple(staff.Duty))
    _ = command.add_argument("--to", required=True, metavar="STAFF", dest="target")
    delivery_commands = commands.add_parser("delivery").add_subparsers(required=True)
    _ = delivery_commands.add_parser("check", help="Check the holder of each delivery duty and, for Claude, its listener.")
    command = commands.add_parser("rename")
    _ = command.add_argument("old")
    _ = command.add_argument("new")
    _ = command.add_argument("--to-doc")
    _ = command.add_argument("--to-branch")
    # A self-rename continues in a detached process, which writes its output to --log.
    _ = command.add_argument("--log", type=Path, help=argparse.SUPPRESS)
    _ = command.add_argument("--requester", default="", help=argparse.SUPPRESS)
    command = commands.add_parser("move", description="Move Claude sessions to <claudeN>, or a Codex worker to <codexN>.",
                                  epilog="Use agents move ROLE ROLE to swap the accounts of two Claude roles.")
    _ = command.add_argument("session", metavar="SESSION_OR_GROUP")
    _ = command.add_argument("target", metavar="ACCOUNT")
    _ = command.add_argument("--dry-run", action="store_true")
    _ = command.add_argument("--why", default="")
    command = commands.add_parser("stop-move", description="Stop a running group move.")
    _ = command.add_argument("session", metavar="GROUP", choices=accounts.CLAUDE_GROUPS)
    command = commands.add_parser("_stop-move", help=argparse.SUPPRESS)
    _ = command.add_argument("session", choices=accounts.CLAUDE_GROUPS)
    command = commands.add_parser("reboot")
    _ = command.add_argument("--dry-run", action="store_true")
    command = commands.add_parser("restart")
    _ = command.add_argument("--why", default=restart.DEFAULT_RESTART_CAUSE)
    _ = command.add_argument("--all", action="store_true")
    _ = command.add_argument("--dry-run", action="store_true")
    _ = command.add_argument("--only", default="")
    _ = command.add_argument("--here", action="store_true")
    _ = command.add_argument("account", nargs="?")
    command = commands.add_parser("restart-one", help="Restart one idle agent in its pane.")
    _ = command.add_argument("session", nargs="?", default="", metavar="STAFF_ID")
    _ = command.add_argument("--why", default="", metavar="REASON")
    status_entry.add_arguments(commands.add_parser("status"))
    command = commands.add_parser("records")
    _ = command.add_argument("--json", action="store_true", dest="as_json")
    _ = command.add_argument("--here", action="store_true")
    command = commands.add_parser("held-sessions")
    _ = command.add_argument("--only", default="")
    _ = command.add_argument("account", nargs="?")
    command = commands.add_parser("remote-control")
    _ = command.add_argument("session")
    _ = command.add_argument("--pid", type=int, required=True)
    _ = command.add_argument("--proc-start", required=True)
    _ = command.add_argument("--who", required=True)
    _ = command.add_argument("--session", dest="account", required=True)
    options = parser.parse_args(arguments, namespace=CommandLine())
    if options.command == "cast":
        if options.role == "producer":
            if any(value is not None for value in (options.showrunner, options.plan, options.unit_type)):
                cast_parser.error("--showrunner, --plan and --unit-type require the unit role. Use " + CAST_PRODUCER)
        elif options.cast_job is not None or not options.showrunner:
            cast_parser.error("A unit needs --showrunner and cannot take --job. Use " + CAST_UNIT)
    if options.command == set_model.COMMAND:
        extended_account = False
        if options.account and (not options.model or not options.dry_run):
            try:
                saved_move = bool(not options.dry_run and options.preview_id and options.request_id)
                extended_account = saved_move and moves.profile_submission_for_request(options.request_id) is not None
                if options.member and (saved_move or options.dry_run) and not extended_account:
                    extended_account = set_model.is_account_member(options.role, options.member)
            except (OSError, ValueError, conf.Unusable, staff.StaffRefused) as error:
                model_command.error(str(error))
        if not options.model and not options.remove_override and not extended_account:
            model_command.error("the following arguments are required: MODEL")
        model_move = bool(options.account and options.model
                          and (not options.preview_id or options.request_id and not options.member))
        if options.account is not None and not (options.dry_run or extended_account or model_move):
            model_command.error("Use --account with --dry-run, with MODEL, "
                                + "or with the --request-id and --preview-id of a saved move")
        if options.remove_override and (not options.member or options.model or options.effort or options.account):
            model_command.error("--remove-override needs --member and accepts no model, effort or account")
    return options


def _save_held_sessions(options: CommandLine) -> int:
    record = staff.StaffSnapshot(())
    rows: list[staff.StaffRow] = []
    account = _restart_account(options.account)
    scoped = bool(options.only) or not isinstance(account, restart.AllRestartAccounts)
    try:
        record = staff.initial_snapshot()
        if options.only:
            selection = restart.SelectedRestartRows(frozenset(row.id for reference in options.only.split(",")
                if (row := record.by_member_reference(reference)) is not None))
            reading = restart.live_rows(record, herdr.Herdr(herdr.shared_session()), save_tabs=True,
                                     account=account, selection=selection)
        else:
            reading = restart.live_rows(record, herdr.Herdr(herdr.shared_session()), save_tabs=True, account=account)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        print(f"restart: save anomaly: {error}", file=sys.stderr)
    else:
        rows = reading.rows
        if not scoped:
            restart.prune_live_rows(reading)
        else:
            for row in rows:
                if restart.leaves_record(row, record) is not None:
                    continue
                try:
                    with staff.row_operation(str(row.id)):
                        shutdown_record.update(started=[], pending=[str(row.id)])
                except staff.StaffRefused as error:
                    print(f"restart: save anomaly: {error}", file=sys.stderr)
    saved = "rows for restart" if scoped else "live row tabs"
    print(f"saved {len(rows)} {saved} at {time.strftime('%H:%M')}", flush=True)
    wait_for_workers(record)
    return 0


def cleanup_retired_test_state(members: Sequence[staff.StaffRow] | None = None, *,
                               on_authority: bool = False) -> None:
    """Clean selected retired members or scan for absent test members."""
    if members is not None and not members:
        return
    try:
        if not staff.is_owner() or not role_map.is_role_map_host():
            if on_authority or other_machine() != role_map.ROLE_MAP_HOST:
                raise ValueError("the staff and account authority is unavailable")
            payload = None if members is None else [row.to_json() for row in members]
            status, output = run_remote(["_cleanup-retired-test-state"], stdin=json.dumps(payload))
            if status:
                raise OSError(output or "the staff and account authority is unavailable")
            return
        test_pins = (moves.test_pin_members() if members is None else
                     frozenset(row.id for row in members if is_test_kind(row.kind)))
        live = frozenset(row.id for row in members or () if not is_test_kind(row.kind))
        from scripts.production import add_unit

        models_registry.remove_retired_models(members, test_pins, pilot_reserved=add_unit.pilot_profile_reserved)
        moves.remove_retired_test_pins(test_pins, live_members=live)
    except (OSError, ValueError) as error:
        reason = str(error).rstrip()
        recovery = "Run agents prune-test-state."
        if members and not is_test_kind(members[0].kind):
            reason = reason.removesuffix(recovery).rstrip()
            recovery = f"Run agents retire {members[0].id}."
        else:
            reason = f"test retirement cleanup is incomplete: {reason}"
        if not reason.endswith(recovery):
            reason = f"{reason.rstrip('.')}. {recovery}"
        raise staff.StaffRefused(reason) from error


def cleanup_without_retirement_journal(members: Sequence[staff.StaffRow]) -> None:
    """Keep the rows for a retry if a worker or an old unit has no retirement journal."""
    try:
        cleanup_retired_test_state(members)
    except staff.StaffRefused:
        if not is_test_kind(members[0].kind):
            path = retirement_journal_folder() / f"{members[0].id}.profiles"
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, json.dumps([row.to_json() for row in members]) + "\n")
        raise


def _retire_member(options: CommandLine) -> int:
    def cleanup_producer(row: staff.StaffRow) -> None:
        cleanup_retired_test_state((row,))

    record = staff.initial_snapshot()
    if (producer_lifecycle.pending_admission(options.session)
            or producer_lifecycle.lookup(options.session, record) is not None):
        return producer_lifecycle.retire(options.session, to=options.to, duty_to=options.duty_to,
                                         cleanup_profile=cleanup_producer)
    absent = "/" not in options.session and not any(
        options.session in (row.name, row.id, row.current_session) for row in record.all_rows)
    if absent and producer_lifecycle.finish_removed(options.session, record, cleanup_profile=cleanup_producer):
        return 0
    if options.to:
        raise ValueError("--to is only for producer retirement")
    if absent:
        path = retirement_journal_folder() / f"{options.session}.profiles"
        if path.is_file():
            rows = cast(list[object], json.loads(path.read_text()))
            cleanup_retired_test_state([staff.StaffRow.from_json(row) for row in rows])
            path.unlink()
            return 0
    member = record.by_member_reference(options.session)
    if member is None:
        member = next((row for row in record.rows if base_kind(row.kind) == "showrunner" and row.name == options.session), None)
        if member is not None:
            units = [row for row in record.find(kind="unit") if row.name == member.name]
            if units:
                matches = [f"showrunner {member.name} ({member.id})"]
                matches.extend(f"unit {record.qualified_name(row)} ({row.id})" for row in units)
                raise ValueError(f"{member.name}: several staff rows match: {', '.join(matches)}. Use a staff ID.")
    if member is not None and base_kind(member.kind) == "showrunner":
        return retire_showrunner(member, duty_to=options.duty_to)
    return retire_named_unit(options.session, duty_to=options.duty_to)


def _stop_session(options: CommandLine) -> int:
    record = staff.initial_snapshot()
    session = options.session
    row = _row_at_path(session, record) if "/" in session else None
    if row is not None:
        target = row
        session = str(row.id)
    else:
        matches = [member for member in record.rows if member.name == session]
        target = record.by_member_reference(session) or (matches[0] if len(matches) == 1 else None)
        row = target or record.by_path(session)
    if options.dry_run:
        stop_target = stop_resume.stop_target(session)
        if isinstance(stop_target, (stop_resume.SessionNotFound, stop_resume.StopFailed)):
            return _result_code(stop_target)
        if row is not None and base_kind(row.kind) in ("unit", "showrunner"):
            for child in record.children(row.id, "worker"):
                print(f"{child.name}: would stop")
        print(f"{row.name if row is not None else session}: would stop")
        return 0
    unresolved = stop_resume.stop_unit_workers(row.id, record) if row is not None and base_kind(row.kind) in ("unit", "showrunner") else []
    worker_was_stopped = (row is not None and base_kind(row.kind) == "worker" and isinstance(row.parent, staff.ReportsTo)
        and isinstance(worker_panes.observe_worker(row.parent.id, row, record),
                       (worker_panes.ClosedWorker, worker_panes.StoppedWorker)))
    deadline = worker_lifecycle.effective_deadline()
    result = (stop_resume.stop_producer(target.id, "agents stop ran", deadline=deadline)
              if target is not None and base_kind(target.kind) == "producer" else stop_resume.stop(session, deadline=deadline))
    if (worker_was_stopped and isinstance(result, stop_resume.NotRunning)
            and row is not None and row.current_session == result.session_id):
        try:
            return _cancel_closed_worker_passes(row, result, deadline=deadline)
        except recorder_state.OldRecorderState as error:
            return _result_code(stop_resume.StopFailed(result.session_id, str(error)))
    return max(_result_code(result), int(bool(unresolved)))


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["status"]:
        return status_entry.main(arguments, usage=_usage)
    if not arguments or arguments in (["help"], ["--help"], ["-h"]):
        print(_usage(), end="")
        return 0
    if arguments[0] == set_model.LOCAL_COMMAND:
        try:
            return set_model.on_remote(arguments[1:])
        except (OSError, ValueError, conf.Unusable) as error:
            print(error)
            return 2
    if arguments == ["_unit-local"]:
        return unit_local_command()
    if arguments[:1] == ["_retire-showrunner"] and len(arguments) <= 2:
        return retirement_showrunner_command(arguments[1:])
    if arguments[:1] == ["_retire-production"] and (
            len(arguments) == 2 or len(arguments) == 3 and arguments[2] == "--legacy"):
        return retirement_production_command(staff.StaffId(arguments[1]), legacy=len(arguments) == 3)
    if arguments[:1] == [RENAME_UNIT_RECORDS] and len(arguments) == 4:
        try:
            rename_unit_records(staff.native_id(arguments[1]), arguments[2], arguments[3], staff.snapshot())
            return 0
        except (Refusal, staff.StaffRefused, staff.StaffUnreadable, OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
    if arguments[:1] == [RENAME_REVIEW_LIST] and (len(arguments) == 3 or arguments[3:] == ["--check"]):
        try:
            _ = rename_review_list(arguments[1], arguments[2], check=len(arguments) == 4)
            return 0
        except (Refusal, OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
    if arguments[:1] == ["_retire-list-owner"] and (len(arguments) == 3 or arguments[3:] == ["--check"]):
        try:
            identity, owner = map(staff.native_id, arguments[1:3])
            record = staff.authority_snapshot()
            row = record.by_id(identity)
            parent = record.parent_of(row) if row is not None else None
            if row is None or row.kind != "unit" or parent is None or parent.kind != "showrunner" or parent.id != owner:
                raise RetirementBeforeRemoval("The unit or its showrunner changed before the item and review row moves.")
            retirement_list_ownership(identity, owner, write=len(arguments) == 3)
            return 0
        except (RetirementBeforeRemoval, *RETIREMENT_IO_ERRORS) as error:
            print(error)
            return 1

    if len(arguments) == 3 and arguments[0] == "_retired-origin-tip":
        try:
            tip = retired_origin_tip_at(Path(arguments[1]), arguments[2])
            print(json.dumps(tip if isinstance(tip, str) else None))
            return 0
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(str(error))
            return 1
    if len(arguments) == 3 and arguments[0] == "_retired-checkout-absent":
        machine, path = arguments[1:]
        try:
            if not unit_retirement.unit_machine_is_local(machine):
                raise ValueError(f"checkout belongs to {machine}")
            check_retired_checkout(staff.RemovedWorktree(machine, Path(path)))
            return 0
        except (OSError, ValueError, RetirementRefused) as error:
            print(str(error))
            return 1
    if len(arguments) == 4 and arguments[0] == "_retired-copy-cleanup":
        owner, token, machine = arguments[1:]
        try:
            request = staff.RetiredCopyCleanupRequest(staff.StaffId(owner), token, machine)
            state = cleanup_retired_copies_here(request)
            print(f"{COPY_CLEANUP_RESULT}{state.value}")
            return 0
        except (RetirementDeferred, *RETIREMENT_IO_ERRORS) as error:
            print(error)
            return 1
    if len(arguments) == 2 and arguments[0] == "_retire-check-mirrors":
        with check_retirement_registries(staff.StaffId(arguments[1]), RetirementRegistries.HERE) as checked:
            return MIRROR_CHECK_PENDING if checked is RetirementResult.PENDING else checked.code
    if len(arguments) == 2 and arguments[0] == "_retired-retry-journal":
        return retry_retirement_journal_here(arguments[1])
    if _director_command(arguments):
        return _run_director_command(arguments)
    if arguments == ["_retry-director-groups"]:
        return retry_waiting_mail()
    if len(arguments) in (2, 3) and arguments[0] == "_pilot-intent-active":
        try:
            _, key, *profile = arguments
            value = profile[0] if profile else ""
            record = staff.initial_snapshot()
            if record.completeness is not staff.StaffCompleteness.COMPLETE:
                raise ValueError("the staff record is incomplete")
            from scripts.production import add_unit

            active = add_unit.pilot_intent_active_here(record, registry_rows.parse_role_key(key), value)
            print("active" if active else "absent")
            return 0
        except (OSError, ValueError, staff.StaffRefused) as error:
            print(error)
            return 1
    if arguments == ["_cleanup-retired-test-state"]:
        try:
            value = cast(object, json.loads(sys.stdin.read()))
            if value is not None and not isinstance(value, list):
                raise ValueError("invalid test retirement cleanup request")
            cleanup_retired_test_state(None if value is None else
                                       [staff.StaffRow.from_json(row) for row in cast(list[object], value)],
                                       on_authority=True)
            return 0
        except (ValueError, staff.StaffRefused, staff.StaffUnreadable) as error:
            print(error)
            return 1
    if len(arguments) == 3 and arguments[0] == "_keep-workers-check":
        return _remote_keep_workers_check(arguments[1], arguments[2])
    if len(arguments) == 2 and arguments[0] == "_pause-tree-workers":
        try:
            record = staff.initial_snapshot()
            row = record.by_id(staff.StaffId(arguments[1]))
            if row is None or not isinstance(row.paused, staff.Paused) or not unit_retirement.unit_machine_is_local(staff.member_machine(row)):
                raise ValueError("The local director has no active pause.")
            unresolved = stop_resume.stop_unit_workers(row.id, record)
            if unresolved:
                print("\n".join(unresolved))
            return int(bool(unresolved))
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
            print(error)
            return 2
    if arguments[0] in ("promote", "demote"):
        try:
            if arguments[0] == "promote":
                from scripts.production import promote_showrunner

                return promote_showrunner.main(arguments[1:])
            from scripts.production import demote_showrunner

            return staff.record_command(__file__, arguments, lambda values: demote_showrunner.main(values[1:]))
        except herdr.RebootLockBusy as error:
            print(error, file=sys.stderr)
            return 1
    options = _parse_command(arguments)
    if options.command == set_model.COMMAND:
        try:
            return set_model.run(options.role, options.model, options.effort, member=options.member,
                                 account=options.account or "", request_id=options.request_id,
                                 preview_id=options.preview_id, dry_run=options.dry_run,
                                 remove_override=options.remove_override)
        except (OSError, ValueError, conf.Unusable, staff.StaffRefused) as error:
            return set_model.report_error(error)
    locks = ExitStack()
    try:
        if options.command == "cast" and options.role == "unit":
            from scripts.agents import cast as cast_command

            assert options.showrunner
            return cast_command.unit(options.session, options.producer, options.showrunner, options.plan,
                                     options.unit_type, dry_run=options.dry_run)
        if options.command in ("resume", "restart", "add-producer", "cast", "transfer", "move", "clone") and not options.dry_run:
            locks.enter_context(herdr.reboot_lock())
        if options.command == "clone":
            from scripts.agents import clone_session

            return clone_session.run(options.session, options.new)
        if options.command == "resume" and options.resend_opening_prompt:
            if options.production:
                raise ValueError("--resend-opening-prompt needs one producer name and an active pane")
            return _result_code(stop_resume.resend_producer_opening(options.session, to=options.to or ""))
        if options.command == "remove-stray":
            return remove_stray_producer(options.producer, options.session)
        if options.command == "transfer":
            return producer_transfer.transfer(options.producer)
        if options.command == "cast":
            from scripts.agents import cast as cast_command

            return cast_command.run(options.session, options.producer, job=options.cast_job or "", dry_run=options.dry_run)
        if options.command == "add-producer":
            return producer_lifecycle.add(options.producer, job=options.job)
        if options.command == "reboot":
            from scripts.agents import reboot

            return reboot.run(dry_run=options.dry_run)
        if options.command == "stop" and options.all:
            selection = restart.BulkCommand("stop", account=options.account, all_rows=True,
                only=tuple(item for item in options.only.split(",") if item), dry_run=options.dry_run)
            return restart.run_command(lambda: restart.stop_all(dry_run=selection.dry_run,
                                    only=selection.only, account=_restart_account(selection.account)), selection)
        if options.command == "move":
            move_arguments = ["move", options.session, note_file.canonical_label(options.target)]
            if options.dry_run:
                move_arguments.append("--dry-run")
            if options.why:
                move_arguments.extend(("--why", options.why))
            return accounts.main(move_arguments)
        if options.command == "stop-move":
            return accounts.main(["stop-move", options.session])
        if options.command == "_stop-move":
            if not role_map.is_role_map_host():
                print("The role map host must accept the stop.")
                return 1
            with redirect_stderr(sys.stdout):
                return accounts.main(["stop-move", options.session])
        if options.command == "restart":
            selection = restart.BulkCommand(account=options.account, all_rows=options.all,
                only=tuple(item for item in options.only.split(",") if item), why=options.why,
                dry_run=options.dry_run, here=options.here)
            return restart.run_command(lambda: restart.restart(stop_all=selection.all_rows, dry_run=selection.dry_run,
                                   only=selection.only, account=_restart_account(selection.account), why=selection.why), selection)
        if options.command == "restart-one":
            return restart.restart_one(options.session, options.why)
        if options.command == "records":
            print(json.dumps(shutdown_record.read()))
            return 0
        if options.command == "held-sessions":
            return _save_held_sessions(options)
        if options.command == "remote-control":
            result = remote_control.fix(options.session, options.pid, options.proc_start,
                                        options.who, options.account or "")
            return int(isinstance(result, remote_control.Failed))
        if options.command == "rename":
            return _rename_command(options)
        if options.command == "retire":
            return _retire_member(options)
        if options.command == "prune-test-state":
            record = staff.authority_snapshot()
            for identity, receipt in record.retirement_cleanup.items():
                if isinstance(receipt, staff.ShowrunnerRetirementReceipt) and receipt.test_names:
                    if retirement_completion_for_reference(staff.native_id(identity), record) != 0:
                        return 1
            cleanup_retired_test_state()
            print("Removed unused test model overrides and pins.")
            return 0
        if options.command == "duty":
            if options.duty_action == "list":
                record = staff.snapshot()
                for duty in staff.Duty:
                    holder = staff.duty_holder(record, duty)
                    name = f"{holder.name} ({holder.id})" if isinstance(holder, staff.StaffRow) else "no holder"
                    print(f"{duty}: {name}")
                for holder in record.all_rows:
                    for unknown_duty in holder.unknown_duties:
                        print(f"{unknown_duty}: {holder.name} ({holder.id}) (unknown to this copy)")
                return 0
            duty = staff.Duty(options.duty)
            previous, destination = staff.move_duty(duty, options.target)
            print(f"{duty}: {previous} -> {destination}")
            return 0
        if options.command == "delivery":
            from scripts.agents import delivery_check

            return delivery_check.check()
        if options.command in ("pause", "exit", "resume"):
            with _pause_tree_lock(options):
                return _lifecycle(options)
        return _stop_session(options)
    except herdr.RebootLockBusy as error:
        print(error, file=sys.stderr)
        return 1
    except staff.StaffRefused as error:
        print(f"shutdown: StaffRefused: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError, staff.StaffNotFound, UnknownAccountName, UnreadableAccount,
            herdr_types.HerdrFailure) as error:
        print(f"shutdown: {error}", file=sys.stderr)
        return 2
    finally:
        locks.close()


SCRIPTS = Path(__file__).resolve().parent.parent

DETACHED_RUNS = "detached_runs"
# The commands that the Mac runs on natedev during a rename.
RENAME_UNIT_RECORDS = "_rename-unit-records"
RENAME_REVIEW_LIST = "_rename-review-list"

MAC_CLAIMS = Path.home() / ".local/state/mac-test/claims"

class RetirementRefused(Exception):
    pass


class MacClaim(NamedTuple):
    path: Path
    what: str
    pid: int
    proc_start: str

def retirement_branch(folder: Path) -> str:
    """The checked-out branch from Git's files; "" when HEAD is detached or the folder is no checkout."""
    try:
        return git_files.current_branch(folder)
    except git_files.GitFilesError:
        return ""

def retirement_production_of(production_name: str, *, record: staff.StaffSnapshot) -> Production:
    found = staff_sources.member(staff_sources.ShowrunnerMember(production_name), record)
    if isinstance(found, staff_sources.NoSuchMember) or isinstance(found.row.doc, staff.DocUnfilled):
        raise ValueError(f"{production_name}: no showrunner staff document")
    if not unit_retirement.unit_machine_is_local(found.row.doc.machine):
        raise ValueError(f"{production_name}: run retire on {found.row.doc.machine}")
    return read_production(found.row)

def retirement_recorder_line_only(worktree: Path, path: str, *, settings: conf.ConfigRead) -> bool:
    """Whether the file's whole change against HEAD is one added `Project started` line."""
    diff = unit_retirement.retirement_run(["git", "-C", str(worktree), "diff", "--no-color", "--unified=0", "HEAD", "--", path], settings=settings)
    changed = [line for line in diff.stdout.splitlines()
               if line[:1] in ("+", "-") and not line.startswith(("+++ ", "--- "))]
    return (diff.returncode == 0 and len(changed) == 1 and changed[0].startswith("+")
            and progress_history.PROJECT_STARTED_PATTERN.fullmatch(changed[0][1:]) is not None)

def retirement_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

def retirement_proc_start(pid: int) -> str:
    """Read the host's process identity used by its claim records."""
    if sys.platform == "darwin":
        observed = process_start.process_start(pid)
        if isinstance(observed, process_start.Unreadable):
            raise OSError(observed.reason)
        return observed.start if isinstance(observed, (process_start.Started, process_start.Zombie)) else ""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return ""
    return stat.rsplit(")", 1)[-1].split()[19]

def retirement_process_ended(pid: int) -> bool:
    return isinstance(process_start.process_start(pid), (process_start.Gone, process_start.Zombie))

def retirement_json(path: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}

def retirement_command_line(pid: int, *, settings: conf.ConfigRead) -> list[str]:
    """The process's arguments; empty once it has gone. The Mac has no /proc: ps splits them at spaces."""
    if sys.platform == "darwin":
        return unit_retirement.retirement_run(["ps", "-o", "args=", "-p", str(pid)], settings=settings).stdout.split()
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return []

def retirement_hold_directory() -> Path:
    return Path(os.environ.get("BUILD_HOLD_DIR", str(Path.home() / ".local/state/build-hold")))

def retirement_holds(holder_ids: set[str]) -> tuple[str, ...]:
    """Find the build holds kept under the retiring members' fixed staff IDs."""
    return tuple(sorted(key for key in holder_ids if key and (retirement_hold_directory() / key).is_file()))

def retirement_reservations(unit: unit_retirement.RetiringUnit) -> tuple[berth_board.Reservation, ...] | berth_board.BoardUnavailable:
    """The reservations of the unit's checkout that have not ended; none in a repository without cargo-berth.

    Each checkout of a repository reads the same board, so the production checkout answers for an absent one."""
    board = berth_board.read_board(retirement_berth_folder(unit))
    if isinstance(board, berth_board.BoardUnavailable):
        return () if board.ledger_missing else board
    return tuple(item for item in board.reservations()
                 if item.lifecycle != "released" and item.holder_worktree_root.resolve() == unit.worktree.resolve())

def retirement_berth_folder(unit: unit_retirement.RetiringUnit) -> Path:
    return unit.worktree if unit_move.exists(unit.worktree) else unit.production.checkout

def retirement_mac_claims(worktree: Path) -> tuple[MacClaim, ...]:
    found: list[MacClaim] = []
    for path in sorted(MAC_CLAIMS.glob("*.json")) if MAC_CLAIMS.is_dir() else ():
        claim = retirement_json(path)
        pid = claim.get("pid")
        if claim.get("worktree") == str(worktree) and isinstance(pid, int) and not isinstance(pid, bool):
            found.append(MacClaim(path, str(claim.get("what", path.stem)), pid, str(claim.get("proc_start", ""))))
    return tuple(found)

def retirement_terminate(pids: list[int], what: dict[int, str], wait: float | None = None, *, settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> list[str]:
    """SIGTERM each pid, observing the configured wait and poll limits."""
    if not pids:
        return []
    if isinstance(settings, UseConfiguredValue):
        settings = conf.read("production")
    duration = settings.number("retire_term_wait_seconds")
    operation_limit = worker_lifecycle.effective_deadline()
    started = time.monotonic()
    if started >= operation_limit:
        raise worker_lifecycle.OperationDeadlineExpired("retirement operation deadline expired")
    poll = settings.number("retire_poll_seconds")
    if wait is not None:
        duration = min(duration, max(0, wait))
    deadline = min(started + duration, operation_limit)
    signalled: set[int] = set()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            signalled.add(pid)
        except ProcessLookupError:
            continue
        except PermissionError as error:
            what[pid] += f": {error}"
    while any(retirement_alive(pid) for pid in pids):
        now = time.monotonic()
        if now >= operation_limit:
            raise worker_lifecycle.OperationDeadlineExpired("retirement operation deadline expired")
        remaining = deadline - now
        if remaining <= 0:
            break
        time.sleep(min(poll, remaining))
    left: list[str] = []
    for pid in pids:
        if retirement_alive(pid):
            left.append(f"{what[pid]}: still runs after SIGTERM")
        elif pid in signalled:
            print(f"stopped: {what[pid]}")
    return left

def retirement_process_description(pid: int, *, settings: conf.ConfigRead) -> str:
    try:
        parent = str(pane_record.process_parent(pid)) if sys.platform == "darwin" else (
            Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        parent = "unknown"
    return (f"unowned process {pid}, parent {parent}, command {' '.join(retirement_command_line(pid, settings=settings)).strip() or 'unknown'}, "
            f"start {retirement_proc_start(pid) or 'unknown'}")

def retirement_process_session(pid: int) -> str:
    if sys.platform == "darwin":
        return pane_reader.darwin_process_environment(pid).get("CLAUDE_CODE_SESSION_ID", "")
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    for field in raw.split(b"\0"):
        key, _, value = field.partition(b"=")
        if key == b"CLAUDE_CODE_SESSION_ID":
            return value.decode("utf-8")
    return ""

def retirement_process_ids(*, settings: conf.ConfigRead) -> list[int]:
    if sys.platform == "darwin":
        result = unit_retirement.retirement_run(["ps", "-axo", "pid="], settings=settings)
        if result.returncode:
            raise OSError(f"ps -axo pid=: {unit_retirement.retirement_failure(result)}")
        return [int(value) for value in result.stdout.split() if value.isdecimal()]
    return [int(entry.name) for entry in Path("/proc").iterdir() if entry.name.isdecimal()]

def retirement_process_inside(pid: int, worktree: Path) -> bool:
    if sys.platform == "darwin":
        return pid in unit_move.processes_inside(worktree)
    return Path(f"/proc/{pid}/cwd").resolve(strict=True).is_relative_to(worktree.resolve())

def retirement_stop_orphan(unit: unit_retirement.RetiringUnit, pid: int, recorded_session_id: str = "", *,
                           settings: conf.ConfigRead) -> list[str]:
    """Only a proven, isolated group of this stopped session can be ended."""
    duration = settings.number("retire_term_wait_seconds")
    operation_limit = worker_lifecycle.effective_deadline()
    if operation_limit != worker_lifecycle.NO_LOCK_DEADLINE and time.monotonic() >= operation_limit:
        raise worker_lifecycle.OperationDeadlineExpired("retirement operation deadline expired")
    poll = settings.number("retire_poll_seconds")
    description = f"unowned process {pid}"
    try:
        description = retirement_process_description(pid, settings=settings)
        started = retirement_proc_start(pid)
        session_id = recorded_session_id or retirement_last_session(unit)
        if not started or not session_id or retirement_process_session(pid) != session_id:
            raise RetirementRefused("no recorded session ownership")
        observed = sessions.session_processes(session_id)
        if isinstance(observed, sessions.SessionLivenessUnknown) or observed.pids:
            raise RetirementRefused("the recorded session is live or unreadable")
        members = retirement_orphan_members(unit, pid, session_id, settings=settings)
        observed = sessions.session_processes(session_id)
        if isinstance(observed, sessions.SessionLivenessUnknown) or observed.pids:
            raise RetirementRefused("the recorded session became live or unreadable")
        if any(retirement_proc_start(member) != birth or os.getpgid(member) != pid
               or retirement_process_session(member) != session_id
               or not retirement_process_inside(member, unit.worktree)
               for member, birth in members.items()) or retirement_proc_start(pid) != started:
            raise RetirementRefused("process identity changed before signal")
        if operation_limit != worker_lifecycle.NO_LOCK_DEADLINE and time.monotonic() >= operation_limit:
            raise worker_lifecycle.OperationDeadlineExpired("retirement operation deadline expired")
        process_group.send_process_group(pid, signal.SIGTERM)
    except worker_lifecycle.OperationDeadlineExpired:
        raise
    except ProcessLookupError:
        return []
    except (OSError, ValueError, RetirementRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        if retirement_process_ended(pid):
            return []
        return [f"{description} works inside {unit.worktree}; stop it first: {error}"]
    deadline = min(time.monotonic() + duration, operation_limit)
    def still_running() -> bool:
        observed = process_start.process_start(pid)
        return isinstance(observed, process_start.Unreadable) or (
            isinstance(observed, process_start.Started) and observed.start == started and retirement_alive(pid))
    while still_running():
        now = time.monotonic()
        if now >= operation_limit:
            raise worker_lifecycle.OperationDeadlineExpired("retirement operation deadline expired")
        remaining = deadline - now
        if remaining <= 0:
            break
        time.sleep(min(poll, remaining))
    if still_running():
        return [f"{description}: still runs after SIGTERM"]
    print(f"stopped: {description} of session {session_id}")
    return []


def retirement_orphan_members(unit: unit_retirement.RetiringUnit, leader: int, session_id: str, *,
                              settings: conf.ConfigRead) -> dict[int, str]:
    """Prove that every member belongs to the session and uses the worktree."""
    if os.getpgid(leader) != leader:
        raise RetirementRefused("process does not lead an isolated group")
    _ = process_group.check_process_group(leader)
    members: dict[int, str] = {}
    for pid in retirement_process_ids(settings=settings):
        try:
            if os.getpgid(pid) != leader:
                continue
            if not retirement_process_inside(pid, unit.worktree) or retirement_process_session(pid) != session_id:
                raise RetirementRefused(f"group member {pid} has no worktree/session ownership")
            started = retirement_proc_start(pid)
            if not started:
                raise RetirementRefused(f"group member {pid} has no start time")
            members[pid] = started
        except ProcessLookupError:
            continue
    if leader not in members:
        raise RetirementRefused("process group identity is unreadable")
    return members


def retirement_session_owns_process(pid: int, roots: set[int]) -> bool:
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        if pid in roots:
            return True
        seen.add(pid)
        try:
            pid = pane_record.process_parent(pid)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return False
    return False


@dataclass(frozen=True)
class CheckoutTab:
    client: herdr.Herdr
    pane: str
    terminal: str
    title: str
    refusal: str

    def description(self) -> str:
        return f'tab "{self.title}" ({self.client.session}:{self.pane})'

    def retained(self, member: staff.StaffRow, reason: str = "") -> str:
        reason = reason or self.refusal or "Herdr could not confirm closure"
        return (f"{self.description()} stays open: {reason.rstrip('.')}."
                + f" End its work or close the tab, then run agents retire {member.id}.")


def retirement_checkout_tabs(processes: set[int], recorded: RetiringPane | pane_reader.NoPane
                             ) -> tuple[dict[int, CheckoutTab], list[str]]:
    """Match unexplained checkout processes to local shells without closing a pane."""
    tabs: dict[int, CheckoutTab] = {}
    unknown: list[str] = []
    if not processes:
        return tabs, unknown
    try:
        sessions_here = herdr.live_sessions()
    except RETIREMENT_IO_ERRORS as error:
        return tabs, [f"Cannot read Herdr sessions: {error}"]
    for session in sessions_here:
        name = session["name"]
        try:
            client = herdr.Herdr(name)
            rows = client.panes()
            titles = {item["tab_id"]: label for item in client.listed("tab")
                      if "tab_id" in item and isinstance(label := item.get("label"), str)}
        except RETIREMENT_IO_ERRORS as error:
            unknown.append(f"Cannot read panes in {name}: {error}")
            continue
        for row in rows:
            pane = row["pane_id"]
            title = titles.get(row.get("tab_id", "")) or row.get("label") or pane
            if isinstance(recorded, RetiringPane) and (name, pane) == (recorded.session, recorded.pane):
                continue
            try:
                info = showrunner_pane_info(client, pane)
                pid = info.get("shell_pid")
                if type(pid) is not int or pid <= 0:
                    raise ValueError("the shell PID is unknown")
            except RETIREMENT_IO_ERRORS as error:
                unknown.append(f'Cannot read tab "{title}" ({name}:{pane}): {error}')
                continue
            if pid not in processes:
                continue
            terminal = row.get("terminal_id", "")
            refusal = ""
            try:
                client.check_empty_shell_pane(row, info, terminal=terminal)
            except RETIREMENT_IO_ERRORS as error:
                refusal = str(error) or "the pane state is unknown"
            tabs[pid] = CheckoutTab(client, pane, terminal, title, refusal)
    return tabs, unknown


def check_retirement_processes(unit: unit_retirement.RetiringUnit, record: staff.StaffSnapshot,
                               pane: RetiringPane | pane_reader.NoPane, *, settings: conf.ConfigRead) -> None:
    inside = unit_move.processes_inside(unit.worktree) if unit.worktree.exists() else []
    if not inside:
        return
    claims = retirement_live_claims(retirement_mac_claims(unit.worktree))
    owned = {*(claim.pid for claim in claims),
             *retirement_run_processes(unit.staff_member, inside, record=record, settings=settings)}
    session_roots: set[int] = set()
    director = unit.staff_member.current_session
    director_stopped = False
    for member in retirement_members(unit, record):
        observed = sessions.session_processes(member.current_session)
        if isinstance(observed, sessions.SessionProcesses):
            session_roots.update(observed.pids)
            if member.id == unit.staff_member.id:
                director_stopped = bool(director and not observed.pids)
        place = pane if member.id == unit.staff_member.id else retirement_pane(member, record)
        if isinstance(place, RetiringPane):
            try:
                client = herdr.Herdr(place.session)
                target = next((item for item in client.panes() if item["pane_id"] == place.pane
                               and item.get("terminal_id") == place.terminal), None)
                if target is not None:
                    info = showrunner_pane_info(client, place.pane)
                    foreground = herdr.foreground_pane_conversation(info, target)
                    if (isinstance(foreground, pane_launch.ProvedPaneConversation)
                            and foreground.identity == member.current_session):
                        session_roots.add(foreground.pid)
                        if type(shell := info.get("shell_pid")) is int:
                            owned.add(shell)
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                pass
    if os.getpid() in inside:
        raise RetirementBeforeRemoval(f"Run retirement from outside {unit.worktree}.")
    unexplained = [pid for pid in inside if pid not in owned and not retirement_idle_shell(pane, pid)
                   and not retirement_session_owns_process(pid, session_roots)]
    tabs, unknown = retirement_checkout_tabs(set(unexplained), pane)
    for pid in sorted(unexplained, key=lambda pid: pid not in tabs):
        tab = tabs.get(pid)
        if pid in owned or (tab is not None and not tab.refusal):
            continue
        try:
            if not director_stopped or retirement_process_session(pid) != director:
                raise RetirementRefused("no recorded session ownership")
            owned.update(retirement_orphan_members(unit, os.getpgid(pid), director, settings=settings))
            if pid not in owned:
                raise RetirementRefused("process group identity changed")
        except ProcessLookupError:
            continue
        except (OSError, ValueError, RetirementRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            if retirement_process_ended(pid):
                continue
            if tab is not None:
                reason = tab.retained(unit.staff_member)
            else:
                description = retirement_process_description(pid, settings=settings)
                reason = f"{description} works inside {unit.worktree}; stop it first: {error}"
            raise RetirementBeforeRemoval(" ".join([reason, *unknown])) from error

def retirement_live_claims(claims: tuple[MacClaim, ...]) -> tuple[MacClaim, ...]:
    live: list[MacClaim] = []
    for claim in claims:
        if retirement_alive(claim.pid):
            started = retirement_proc_start(claim.pid)
            if not started or not claim.proc_start:
                raise OSError(f"claim {claim.what}: process identity is unreadable")
            if started == claim.proc_start:
                live.append(claim)
    return tuple(live)

def retirement_runs_of(owner: staff.StaffRow, record: staff.StaffSnapshot) -> list[Path]:
    """Read run ownership through the staff row's session identities."""
    found: list[Path] = []
    for folder in unit_runs.run_folders(os.environ.get("RETIRE_UNIT_RUN_ROOT") or None):
        if record.by_member_reference(unit_runs.director(folder, record=record)) == owner:
            found.append(folder)
    return found

def retirement_session_of(pid: int) -> int:
    try:
        return os.getsid(pid)
    except OSError:
        return 0

def retirement_run_processes(owner: staff.StaffRow, inside: list[int], *, record: staff.StaffSnapshot,
                             settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> dict[int, str]:
    """Name the detached command processes that remain in the worktree."""
    if isinstance(settings, UseConfiguredValue):
        settings = conf.read("production")
    runs = retirement_runs_of(owner, record)
    leaders: dict[int, str] = {}
    for folder in runs:
        for path in sorted((folder / DETACHED_RUNS).glob("*.json")):
            run_record = retirement_json(path)
            pid = run_record.get("pid")
            if (run_record.get("status") == "running" and isinstance(pid, int) and not isinstance(pid, bool)
                    and pid > 0 and str(path) in retirement_command_line(pid, settings=settings)):
                leaders[pid] = f"run supervisor {pid} of {run_record.get('label', path.stem)} in run {recorder_state.run_id(folder)}"
                # The command leads its own session; a live session ID is never reused, so its members are this run's.
                group = run_record.get("command_group")
                if isinstance(group, int) and not isinstance(group, bool) and group > 0:
                    leaders[group] = leaders[pid]
    return {pid: f"process {pid} ({retirement_command_name(pid)}) of the {leaders[leader]}"
            for pid in inside if (leader := retirement_session_of(pid)) in leaders}

def retirement_command_name(pid: int) -> str:
    if sys.platform == "darwin":
        return unit_retirement.retirement_run(["ps", "-o", "comm=", "-p", str(pid)]).stdout.strip() or "?"
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
    except OSError:
        return "?"

def retirement_find_unit(production_name: str, given: str, *,
              record: staff.StaffSnapshot | None = None) -> unit_retirement.RetiringUnit:
    record = staff.snapshot() if record is None else record
    production = retirement_production_of(production_name, record=record)
    member = record.by_id(staff.StaffId(given))
    if member is None or base_kind(member.kind) != "unit":
        selected = staff_sources.member(staff_sources.UnitMember(production.name, given), record)
        if isinstance(selected, staff_sources.NoSuchMember):
            raise ValueError(f"{production.name}/{given}: no matching staff member")
        member = selected.row
    location = member.worktree
    if isinstance(location, staff.WorktreeUnfilled):
        raise ValueError(f"{member.name}: staff worktree is unfilled")
    branch = location.branch.value if isinstance(location, staff.RemovedWorktree) and isinstance(location.branch, staff.ParkedBranch) else ""
    if isinstance(location, staff.PresentWorktree) and unit_retirement.unit_machine_is_local(location.machine) and location.path.is_dir():
        branch = retirement_branch(location.path)
    return unit_retirement.RetiringUnit(production, member.name, location.path, branch, member)

def retirement_last_session(unit: unit_retirement.RetiringUnit) -> str:
    return unit.staff_member.current_session

class RetirementCheck(NamedTuple):
    refusals: list[str]
    branch: merged_branch.BranchTips
    detached_commit: str
    kept_work: str = ""
    origin_protection: origin_deletion.ProtectedRef | None = None


class RetirementResult(Enum):
    COMPLETE = "complete"
    KEPT = "work kept"
    PENDING = "cleanup pending"
    REFUSED = "refused"
    SUPERSEDED = "superseded"

    @property
    def code(self) -> int:
        return int(self is RetirementResult.REFUSED)


class RetirementRun(Enum):
    CHECK = "retire-check"
    RETIRE = "retire"


class RetirementRegistries(Enum):
    HERE = "here"
    BOTH = "both"


MIRROR_CHECK_PENDING = 2
RETIREMENT_PROTOCOL = 3


class RetirementDeferred(Exception):
    """Retirement needs more evidence before it can continue."""


class RetirementRace(Exception):
    """A retirement check found a change that needs a fresh request."""


class RetirementBeforeRemoval(Exception):
    """A required operation failed before the staff removal was confirmed."""


class RetirementKeptWork(Exception):
    """Keep the checkout and its branch refs."""


RETIREMENT_IO_ERRORS = (OSError, ValueError, staff.StaffRefused, Refusal, admission_records.CopyError,
                        worktree_records.Refused, herdr_types.HerdrFailure, conf.Unusable, unit_config.ConfigRefused,
                        subprocess.SubprocessError)


NO_RETIREMENT_CHANGES = "Retirement removed nothing"
RETIREMENT_DUTIES_MOVED = "Retirement is incomplete. The duties moved"


def retirement_race(row: staff.StaffRow, reason: str, retained: str = NO_RETIREMENT_CHANGES) -> RetirementRace:
    return RetirementRace(f"{reason}. {retained}. Run agents retire {row.id} again.")


def retirement_origin_tip(unit: unit_retirement.RetiringUnit, branch_ref: str, *,
                          settings: conf.ConfigRead) -> merged_branch.PresentTip | merged_branch.AbsentTip:
    tip = origin_deletion.exact_tip(partial(unit_retirement.retirement_git, unit, settings=settings), branch_ref)
    return merged_branch.PresentTip(tip) if tip else merged_branch.AbsentTip()


def retirement_branch_tips(unit: unit_retirement.RetiringUnit, branch: str,
                           *, settings: conf.ConfigRead, origin_protected: bool = False) -> merged_branch.BranchTips:
    branch_ref = f"refs/heads/{branch}"
    if origin_protected:
        return merged_branch.BranchTips(unit_retirement.retirement_local_tip(unit, branch_ref, settings=settings))
    origin_tip = retirement_origin_tip(unit, branch_ref, settings=settings)
    if isinstance(origin_tip, merged_branch.PresentTip):
        fetched = origin_deletion.fetch_without_refs(partial(unit_retirement.retirement_git, unit, settings=settings), "origin", branch_ref)
        if fetched.returncode:
            raise OSError(unit_retirement.retirement_failure(fetched))
    return merged_branch.BranchTips(unit_retirement.retirement_local_tip(unit, branch_ref, settings=settings), origin_tip)


def retired_origin_tip_at(checkout: Path, branch: str) -> str | staff.OriginBranchAbsent:
    settings = conf.read("production")
    environment = staff.child_environment(os.environ)
    _ = environment.pop("CLAUDE_CODE_SESSION_ID", None)

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        # Git and its transport must not inherit the staff locks.
        return subprocess.run(["git", "-C", str(checkout), *arguments],
                              env=environment, capture_output=True, text=True,
                              check=False, timeout=unit_retirement.retirement_command_seconds(settings))

    return merged_branch.origin_tip(run, f"refs/heads/{branch}") or staff.OriginBranchAbsent()


def retired_remote_read(machine: str, arguments: list[str]) -> str:
    route = remote.machine_alias(machine)
    if not isinstance(route, remote.MachineAlias) or route.alias != other_machine():
        raise ValueError(f"no route to {machine}")
    seconds = min(remote.STANDARD_TIME_LIMIT["seconds"], unit_retirement.retirement_seconds_remaining())
    status, output = run_remote(arguments, limit={"kind": "time limit", "seconds": seconds},
                                propagate_timeout=True)
    _ = unit_retirement.retirement_seconds_remaining()
    if status == time_limit.TIMED_OUT:
        raise subprocess.TimeoutExpired(arguments, seconds)
    if status:
        raise ValueError(output or f"cannot read from {machine}")
    return output


def retired_check_timeout(identity: staff.StaffId, check: str) -> staff.StaffRefused:
    return staff.StaffRefused(f"{check} did not finish in time. Run agents retire {identity} again.")


COPY_CLEANUP_RESULT = "copy_cleanup_result="


def cleanup_retired_copies_here(request: staff.RetiredCopyCleanupRequest) -> staff.CopyCleanupState:
    if not unit_retirement.unit_machine_is_local(request.machine):
        raise RetirementDeferred(f"copy cleanup belongs to {request.machine}")
    record = staff.authority_snapshot()
    receipt = request.current_receipt(record)
    if receipt is None:
        return request.state(record)
    with ExitStack() as members:
        for identity in receipt.members:
            _ = members.enter_context(staff.slot_operation(identity, identity, join=False))
        state = staff.confirm_retired_copy_cleanup(request)
        if state is not staff.CopyCleanupState.CURRENT:
            return state
        try:
            copies.remove_trees(request.owner, retirement=request)
        except scratch.ScratchError as error:
            raise copies.CopyError(str(error)) from error
        return staff.finish_retired_copy_cleanup(request)


def report_missing_retirement_record(identity: staff.StaffId) -> None:
    if not any(item.staff_id == identity for item in retired_units.read_records().records):
        print(f"{identity}: no retirement record. The old cleanup data has no unit names. Build folders stay.")


def resume_retired_copy_cleanup(identity: staff.StaffId, receipt: staff.RetiredUnitCopyCleanup) -> RetirementResult:
    request = staff.RetiredCopyCleanupRequest(identity, receipt.token, receipt.machine)
    try:
        if unit_retirement.unit_machine_is_local(request.machine):
            state = cleanup_retired_copies_here(request)
        else:
            if request.machine != other_machine():
                raise RetirementDeferred(f"no route to {request.machine}")
            status, output = run_remote(["_retired-copy-cleanup", identity, request.token, request.machine])
            if status:
                raise RetirementDeferred(output or f"{request.machine}: copy cleanup result is not confirmed")
            progress, _, result = output.rstrip("\n").rpartition("\n")
            if not result.startswith(COPY_CLEANUP_RESULT):
                raise RetirementDeferred(f"{request.machine}: copy cleanup result is not confirmed")
            try:
                state = staff.CopyCleanupState(result.removeprefix(COPY_CLEANUP_RESULT))
            except ValueError as error:
                raise RetirementDeferred(f"{request.machine}: copy cleanup result is not confirmed") from error
            if progress:
                print(progress)
        if state is staff.CopyCleanupState.COMPLETE:
            return RetirementResult.COMPLETE
        if state is staff.CopyCleanupState.SUPERSEDED:
            print(f"{identity}: copy cleanup request superseded. Run agents retire {identity} again.")
            return RetirementResult.SUPERSEDED
        raise RetirementDeferred(f"{request.machine}: copy cleanup result is not confirmed")
    except (RetirementDeferred, *RETIREMENT_IO_ERRORS) as error:
        detail = " ".join(str(error).splitlines()).rstrip(".")
        print(f"{identity}: cleanup pending. {detail}. Run agents retire {identity} again.")
        return RetirementResult.PENDING


def require_retired_record_unchanged(identity: staff.StaffId, branch: staff.ParkedBranch, checked: staff.RetiredUnitOrigin,
                                     location: staff.RemovedWorktree) -> None:
    try:
        _ = unit_retirement.retirement_seconds_remaining()
        if unit_retirement.unit_machine_is_local(location.machine):
            check_retired_checkout(location)
        else:
            _ = retired_remote_read(location.machine, ["_retired-checkout-absent", location.machine, str(location.path)])
        _ = unit_retirement.retirement_seconds_remaining()
    except (worker_lifecycle.OperationDeadlineExpired, subprocess.TimeoutExpired) as error:
        raise retired_check_timeout(identity, "Checkout absence check") from error
    except (OSError, ValueError, RetirementRefused, subprocess.SubprocessError) as error:
        raise staff.StaffRefused(f"cannot confirm checkout absence: {error}. Run agents retire {identity} again.") from error
    try:
        if unit_retirement.unit_machine_is_local(checked.machine):
            tip = retired_origin_tip_at(checked.checkout, branch.value)
        else:
            output = retired_remote_read(checked.machine, ["_retired-origin-tip", str(checked.checkout), branch.value])
            advertised = cast(object, json.loads(output))
            if advertised is not None and not isinstance(advertised, str):
                raise ValueError(f"invalid origin tip from {checked.machine}")
            tip = staff.OriginBranchAbsent() if advertised is None else advertised
        _ = unit_retirement.retirement_seconds_remaining()
    except (worker_lifecycle.OperationDeadlineExpired, subprocess.TimeoutExpired) as error:
        raise retired_check_timeout(identity, f"Origin branch {branch.value} check") from error
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise staff.StaffRefused(f"cannot recheck origin branch {branch.value}: {error}. Run agents retire {identity} again.") from error
    if tip != checked.tip:
        raise staff.StaffRefused(f"origin branch {branch.value} changed before record removal. Run agents retire {identity} again.")


def retired_branch_refusals(unit: unit_retirement.RetiringUnit, tips: merged_branch.BranchTips, targets: merged_branch.BranchTips,
                           *, settings: conf.ConfigRead, proof: merged_branch.RetirementTargets) -> list[str]:
    unreadable = [f"cannot read {source} branch {unit.branch}: {reason}"
                  for source, reason in tips.failures()]
    if commits := tips.commits():
        target = unit.production.merge_branch
        target_commits = tuple(dict.fromkeys(tip for _, tip in targets.commits()))
        for source, tip in commits:
            try:
                if merged_branch.is_merged(proof.run, tip, proof.with_main(target_commits), allow_unchanged=True):
                    continue
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                unreadable.append(f"cannot check {source} branch {unit.branch}: {error}")
                continue
            if not target_commits and not proof.main:
                reasons = ", ".join(f"{name}: {reason}" for name, reason in targets.failures())
                return [*unreadable, f"cannot check branch {unit.branch} against {target}: {reasons or 'merge branch is absent'}"]
            return [f"unmerged commits on {unit.branch} ({source})"]
    if unreadable:
        return unreadable
    if (rebasing := unit_retirement.retirement_rebase(unit, settings=settings)) is not None:
        return [f"branch {unit.branch} is rebasing in {rebasing}"]
    return []


def retirement_dirty_paths(worktree: Path, *, settings: conf.ConfigRead,
                           include_all_untracked: bool = True) -> tuple[list[str], bool]:
    untracked = ["--untracked-files=all"] if include_all_untracked else []
    status = unit_retirement.retirement_run(["git", "-C", str(worktree), "status", "--short", *untracked], settings=settings)
    if status.returncode:
        raise OSError(f"cannot read {worktree}: {unit_retirement.retirement_failure(status)}")
    paths = [line[3:] for line in status.stdout.splitlines()
             if not (line[:2] == " M" and retirement_recorder_line_only(worktree, line[3:], settings=settings))]
    return paths, bool(status.stdout)


def retirement_check(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead) -> RetirementCheck:
    """Keep uncommitted work and work absent from both the merge branch and origin main."""
    present = unit.worktree.is_dir()
    tips = merged_branch.BranchTips()
    detached_commit = ""
    if unit.branch and (rebasing := unit_retirement.retirement_rebase(unit, settings=settings)) is not None:
        return RetirementCheck([f"branch {unit.branch} is rebasing in {rebasing}"], tips, detached_commit)
    if not present and not unit.branch:
        return RetirementCheck([], tips, detached_commit)
    found: list[str] = []
    kept_work = ""
    protection = None
    if present:
        head = retirement_checkout_head(unit)
        if isinstance(head, git_files.DetachedHead):
            detached_commit = head.commit
        paths, _ = retirement_dirty_paths(unit.worktree, settings=settings)
        if paths:
            reason = f"uncommitted work in {unit.worktree}: {', '.join(paths)}"
            main_paths, _ = retirement_dirty_paths(unit.worktree, settings=settings, include_all_untracked=False)
            if main_paths:
                found.append(reason)
            else:
                kept_work = reason
    if unit.branch:
        protection = (unit.origin_check if isinstance(unit.origin_check, origin_deletion.ProtectedRef)
                      else origin_deletion.protected_ref(f"refs/heads/{unit.branch}"))
        tips = (retirement_branch_tips(unit, unit.branch, settings=settings, origin_protected=True) if protection
                else retirement_branch_tips(unit, unit.branch, settings=settings))
        if present and isinstance(tips.local, merged_branch.AbsentTip):
            raise retirement_race(unit.staff_member, "The local branch was missing before the merge check",
                                  retirement_checkout_retained(unit.worktree))
    refs = [tip for _, tip in tips.commits()]
    if detached_commit:
        refs.append(detached_commit)
    merge_branch = unit.production.merge_branch
    merge_tips = retirement_branch_tips(unit, merge_branch, settings=settings)
    merge_refs = [tip for _, tip in merge_tips.commits()]
    run_git = partial(unit_retirement.retirement_git, unit, settings=settings)
    proof = merged_branch.RetirementTargets(merged_branch.main_proof_git(run_git))
    if not merge_refs and not (refs and proof.main):
        raise OSError(f"merge branch {merge_branch} is absent from origin and this clone")

    def missing_commit(run: git_merge_tree.GitRunner, tip: str, targets: list[str], *options: str) -> str:
        commits = run("rev-list", "--max-count=1", *options, tip, "--not", *targets)
        if commits.returncode:
            raise OSError(unit_retirement.retirement_failure(commits))
        merge_ref = f"refs/heads/{merge_branch}"
        if (isinstance(merge_tips.local, merged_branch.PresentTip)
                and unit_retirement.retirement_local_tip(unit, merge_ref, settings=settings) != merge_tips.local):
            raise retirement_race(unit.staff_member, "The production changed before retirement",
                                  retirement_checkout_retained(unit.worktree))
        return commits.stdout.strip()

    for tip in dict.fromkeys(refs):
        missing = missing_commit(run_git, tip, merge_refs)
        if not missing:
            continue
        if merge_refs and git_merge_tree.leaves_target_unchanged(run_git, tip, merge_refs[-1], failure=unit_retirement.retirement_failure):
            continue
        targets = merge_refs
        if proof.main:
            if merged_branch.is_merged(proof.run, tip, (proof.main,), allow_unchanged=True):
                continue
            targets = [*merge_refs, proof.main]
            missing = missing_commit(proof.run, tip, targets)
            if not missing:
                continue
        reason = f"unmerged commits on {unit.branch or 'HEAD'}: {missing}"
        if missing_commit(proof.run, tip, targets, "--no-merges"):
            found.append(reason)
            break
        kept_work = kept_work or reason
    return RetirementCheck(found, tips, detached_commit, kept_work, protection)


def retirement_refusals(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead) -> list[str]:
    result = retirement_check(unit, settings=settings)
    return result.refusals + ([result.kept_work] if result.kept_work else [])


def retirement_checkout_head(unit: unit_retirement.RetiringUnit) -> git_files.OnBranch | git_files.DetachedHead:
    try:
        checkout = git_files.at(unit.worktree)
        head = git_files.head(checkout)
        production = git_files.locate(unit.production.checkout)
    except git_files.GitFilesError as error:
        raise RetirementKeptWork(str(error)) from error
    branch = head.name if isinstance(head, git_files.OnBranch) else ""
    if branch != unit.branch:
        raise retirement_branch_race(unit, "local")
    if (unit.worktree.is_symlink() or checkout.git_dir == checkout.common_dir
            or checkout.common_dir != production.common_dir):
        raise RetirementKeptWork(f"{unit.worktree}: the Git worktree identity changed")
    return head

def retirement_members(unit: unit_retirement.RetiringUnit, record: staff.StaffSnapshot) -> list[staff.StaffRow]:
    return [unit.staff_member, *record.children(unit.staff_member.id, "worker")]

def retirement_remove(unit: unit_retirement.RetiringUnit, checked: RetirementCheck, *,
                      close_tabs: Callable[[], str], settings: conf.ConfigRead) -> list[str]:
    if checked.refusals:
        return checked.refusals
    if not unit.branch and not os.path.lexists(unit.worktree):
        return []
    try:
        require_removable_checkout(unit.worktree, unit.production.checkout, unit.branch)
    except ProductionPathsError as error:
        if str(error).startswith("cannot read the staff record: "):
            return [str(error)]
        raise RetirementKeptWork(str(error)) from error
    try:
        origin = unit_retirement.retirement_origin(unit, settings=settings)
    except unit_retirement.RetirementOriginMismatch as error:
        raise RetirementKeptWork(str(error)) from error
    checkout_removed = False
    try:
        with build_folders.collector_lease(unit.worktree, wait=False) as available:
            if not available:
                raise RetirementDeferred(f"{unit.worktree}: the worktree lock is held")
            if unit.worktree.is_symlink() or os.path.lexists(unit.worktree) and not unit.worktree.is_dir():
                raise RetirementKeptWork(f"{unit.worktree}: expected a Git worktree directory")
            listed = unit_retirement.retirement_git(unit, "worktree", "list", "--porcelain", "-z", settings=settings)
            if listed.returncode:
                raise RetirementKeptWork(unit_retirement.retirement_failure(listed))
            registered = {Path(field.removeprefix("worktree ")).resolve() for field in listed.stdout.split("\0")
                          if field.startswith("worktree ")}
            path = unit.worktree.resolve()
            force: list[str] = []
            if unit.worktree.is_dir():
                if path not in registered:
                    raise RetirementKeptWork(f"{unit.worktree}: the Git worktree identity changed")
                dirty, recorder_only = retirement_dirty_paths(unit.worktree, settings=settings)
                if dirty:
                    raise RetirementKeptWork(f"uncommitted work in {unit.worktree}: {', '.join(dirty)}")
                if recorder_only:
                    force = ["--force"]
            if unit.branch:
                require_retirement_branch_tips(unit, checked.branch, settings=settings,
                                               origin_protected=checked.origin_protection is not None)
                saved = worktrees.save_tips_off_main(unit.production.checkout, unit.branch,
                                                     tuple(tip for _, tip in checked.branch.commits()), origin.push_url)
                if saved:
                    print(f"Saved the commits of {unit.branch} that origin main does not contain.{saved}")
            if unit.worktree.is_dir() or path in registered:
                if isinstance(unit.staff_member.worktree, staff.RemovedWorktree):
                    raise RetirementDeferred(f"{unit.worktree}: the recorded worktree was removed")
                if unit.worktree.is_dir():
                    head = retirement_checkout_head(unit)
                    if isinstance(head, git_files.DetachedHead) and head.commit != checked.detached_commit:
                        raise retirement_branch_race(unit, "local")
                if reason := close_tabs():
                    return [reason]
                result = unit_retirement.retirement_git(unit, "worktree", "remove", *force, str(unit.worktree), settings=settings)
                if result.returncode:
                    return [unit_retirement.retirement_failure(result)]
                checkout_removed = True
        worktrees.release_worktree_pair(unit.worktree)
        worktrees.record_file(unit.worktree).unlink(missing_ok=True)
    except (OSError, ValueError, worktree_records.Refused, git_files.GitFilesError) as error:
        return [str(error)]
    if os.path.lexists(unit.worktree):
        raise RetirementDeferred(f"{unit.worktree}: the worktree still exists")
    finished_output.submit_unused_folder_sweep(unit.production.checkout)
    if not unit.branch:
        return []
    if (rebasing := unit_retirement.retirement_rebase(unit, settings=settings)) is not None:
        return [f"branch {unit.branch} is rebasing in {rebasing}"]
    ref = f"refs/heads/{unit.branch}"
    if owner := next((path for path, branch in worktree_records.worktree_branches(unit.production.checkout).items()
                      if branch == unit.branch), None):
        return [f"cannot delete branch '{unit.branch}' used by worktree at '{owner}'"]
    require_retirement_branch_tips(unit, checked.branch, settings=settings,
                                   origin_protected=checked.origin_protection is not None)
    try:
        current_origin = unit_retirement.retirement_origin(unit, settings=settings)
    except unit_retirement.RetirementOriginMismatch as error:
        raise RetirementKeptWork(str(error)) from error
    if current_origin != origin:
        raise RetirementKeptWork(f"Origin mismatch between {origin.push_url!r} and {current_origin.push_url!r}")
    if isinstance(local_tip := checked.branch.local, merged_branch.PresentTip):
        result = unit_retirement.retirement_git(unit, "update-ref", "-d", ref, local_tip.commit, settings=settings)
        if result.returncode:
            if unit_retirement.retirement_local_tip(unit, ref, settings=settings) != local_tip:
                raise retirement_branch_race(unit, "local")
            return [unit_retirement.retirement_failure(result)]
    if protection := checked.origin_protection or origin_deletion.protected_ref(ref):
        print(f"Kept origin ref {ref}: {protection.reason}")
        return []
    observed = retirement_origin_tip(unit, ref, settings=settings)
    if isinstance(observed, merged_branch.AbsentTip):
        return []
    origin_tip = checked.branch.origin
    if not isinstance(origin_tip, merged_branch.PresentTip) or observed != origin_tip:
        raise retirement_race(unit.staff_member, f"{ref} on origin changed after the retirement check; retirement is pending",
                              "The checkout is absent. The origin ref was kept")
    limit = min(settings.number("retire_command_timeout_seconds"),
                worker_lifecycle.effective_deadline() - time.monotonic())
    result = origin_deletion.delete_checked(unit.production.checkout, "origin", ref, origin_tip.commit, timeout=limit)
    if isinstance(result, origin_deletion.StaleLease):
        checkout = "This attempt removed the checkout" if checkout_removed else "The checkout was already absent"
        local = ("This attempt removed the local ref" if isinstance(local_tip, merged_branch.PresentTip)
                 else "The local ref was already absent")
        raise retirement_race(unit.staff_member, "The origin branch changed after the merge check",
                              f"{checkout}. {local}. Git rejected the origin lease")
    if isinstance(result, origin_deletion.Kept):
        if result.cause is origin_deletion.RetentionCause.GIT_FAILURE:
            reason = result.reason.removeprefix("delete failed or branch moved; ")
            return [f"Kept origin ref {ref}: {reason}"]
        print(f"Kept origin ref {ref}: {result.reason}")
    return []


def retirement_checkout_retained(path: Path) -> str:
    checkout = "present" if os.path.lexists(path) else "absent"
    return f"The checkout is {checkout}. This attempt removed no branch refs"


def retirement_branch_race(unit: unit_retirement.RetiringUnit, side: Literal["local", "origin"]) -> RetirementRace:
    return retirement_race(unit.staff_member, f"The {side} branch changed after the merge check",
                           retirement_checkout_retained(unit.worktree))


def require_retirement_branch_tips(unit: unit_retirement.RetiringUnit, tips: merged_branch.BranchTips, *, settings: conf.ConfigRead,
                                   origin_protected: bool = False) -> None:
    ref = f"refs/heads/{unit.branch}"
    if unit_retirement.retirement_local_tip(unit, ref, settings=settings) != tips.local:
        raise retirement_branch_race(unit, "local")
    if not origin_protected and retirement_origin_tip(unit, ref, settings=settings) != tips.origin:
        raise retirement_branch_race(unit, "origin")


def retirement_release_reservations(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead) -> None:
    """End the unit's reservations, and name each one that stays open with the command that ends it (List 3093)."""
    folder = retirement_berth_folder(unit)
    held = retirement_reservations(unit)
    if isinstance(held, berth_board.BoardUnavailable):
        reason = " ".join(held.reason.split()).rstrip(".")
        print(f"The cargo-berth board of {folder} is not readable: {reason}. The retire cannot name the open reservations of this unit.")
        return
    for reservation in held:
        result = unit_retirement.retirement_run(["cargo-berth", "release", reservation.reservation_id, "--json"], cwd=folder, settings=settings)
        if result.returncode == 0 or berth_release.ended_before(result.returncode, result.stdout, result.stderr):
            continue
        expected = result.returncode in (berth_release.RELEASE_OPEN, berth_release.RELEASE_BLOCKED)
        opening = "Reservation" if expected else "anomaly: Reservation"
        print(f"{opening} {reservation.reservation_id} stays open after this retire. cargo-berth: {retirement_open_reason(result)}")
        if command := retirement_resolve_command(folder, reservation, settings=settings):
            print(f"When the work is on {reservation.target.removeprefix('refs/heads/')}, end it on {remote.local_machine()} with: {command}")


BERTH_COMMAND = r"`(?:cargo-berth|git) [^`]*`"
# These sentences tell a person to do work in the checkout.
BERTH_ACTION = re.compile(r"(?:\d+\. )?(?:Abandon|Compare|Confirm|Correct|Create|Install|Integrate|On a new branch|"
                          + r"Put|Register|Restore|Run|Separate)\b")
# This text and the rest of its line only introduce the numbered commands on the next lines.
BERTH_STEPS_INTRODUCTION = re.compile(r"\bRun the commands\b.*")
# A period inside a command or a file name does not end a sentence. A step number belongs to its step.
BERTH_SENTENCE = re.compile(rf"(?:\d+\. )?(?=\S)(?:{BERTH_COMMAND}|.)+?(?:(?<=\.)(?=\s)|$)", re.MULTILINE)
BERTH_COMMAND_NOTE = re.compile(r"(?:This|That|The) command\b|.*\bthe command\.$")


def retirement_open_reason(result: subprocess.CompletedProcess[str]) -> str:
    """Berth's reason without its next steps: they need the checkout that the retire removes.

    Drop each sentence that gives a command or an action, the next sentence when it only explains that command,
    and the introduction of numbered commands."""
    message = berth_release.read_reply(result.stdout).get("message")
    reason = message if isinstance(message, str) and message else unit_retirement.retirement_failure(result)
    kept: list[str] = []
    after_command = False
    for sentence in cast(list[str], BERTH_SENTENCE.findall(BERTH_STEPS_INTRODUCTION.sub("", reason))):
        gives_command = re.search(BERTH_COMMAND, sentence) is not None
        if not (gives_command or BERTH_ACTION.match(sentence)
                or after_command and BERTH_COMMAND_NOTE.match(sentence)):
            kept.append(sentence)
        after_command = gives_command
    return " ".join(" ".join(kept).split())


def retirement_resolve_command(folder: Path, reservation: berth_board.Reservation, *, settings: conf.ConfigRead) -> str:
    """The command that ends the reservation after the merge, or empty when Git cannot read its target.

    `cargo-berth release` cannot judge a reservation whose checkout is gone. This command refuses a commit
    without the work. It runs in the main checkout of the repository, which no retire removes."""
    try:
        checkout = worktree_records.main_checkout(folder)
    except (OSError, worktree_records.Refused):
        return ""
    if unit_retirement.retirement_run(["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet", "--end-of-options",
                                       f"{reservation.target}^{{commit}}"], settings=settings).returncode:
        return ""
    here = shlex.quote(str(checkout))
    commit = f'"$(git -C {here} rev-parse {shlex.quote(reservation.target)})"'
    return f"env -C {here} cargo-berth resolve {reservation.reservation_id} --integrated-as {commit}"

class LocalUnitOutcome(TypedDict):
    code: int
    identity: str
    session: str
    machine: str
    worktree: str
    output: str
    cleanup_pending: NotRequired[bool]
    retirement_started: NotRequired[bool]
    retirement_reply_error: NotRequired[str]
    cleanup_refused: NotRequired[bool]
    work_kept: NotRequired[bool]
    active_retry: NotRequired[bool]
    publication_required: NotRequired[bool]
    copy_cleanup_required: NotRequired[bool]
    retirement_protocol: NotRequired[int]
    host_moves_duties: NotRequired[bool]
    retirement_removal: NotRequired[object]


def retirement_legacy_merge_branch(owner: staff.StaffRow) -> str:
    if isinstance(owner.doc, staff.DocUnfilled) or not unit_retirement.unit_machine_is_local(owner.doc.machine):
        raise RetirementBeforeRemoval(f"{owner.name}: cannot read the production document on this machine")
    document = owner.doc.path.resolve(strict=True)
    return production_merge_git(document, document.read_text(encoding="utf-8").splitlines()).branch


def retirement_production_command(identity: staff.StaffId, *, legacy: bool = False) -> int:
    try:
        owner = staff.authority_snapshot().by_id(identity)
        if (owner is None or owner.kind != "showrunner" or isinstance(owner.doc, staff.DocUnfilled)
                or not unit_retirement.unit_machine_is_local(owner.doc.machine)):
            return 1
        branch = retirement_legacy_merge_branch(owner) if legacy else read_production(owner).merge_branch
        print(json.dumps(branch))
        return 0
    except (OSError, ValueError, Refusal, conf.Unusable, subprocess.SubprocessError):
        return 1


def unit_remote_command(action: str, row: staff.StaffRow, record: staff.StaffSnapshot,
                        *, merge_branch: str = "", finish_step: bool = False,
                        why: str | None = None, merge_tips: tuple[str, ...] = (),
                        origin: staff.RetiredUnitOrigin | None = None, duty_to: Sequence[str] = ()) -> LocalUnitOutcome:
    """Run machine-bound work and require an attributed remote answer."""
    location = row.worktree
    assert not isinstance(location, staff.WorktreeUnfilled)
    result = LocalUnitOutcome(code=1, identity=str(row.id), session=row.current_session,
                              machine=location.machine, worktree=str(location.path), output="")
    try:
        if unit_retirement.unit_machine_is_local(location.machine):
            raise ValueError(f"worktree belongs to this machine: {location.machine}")
        payload: dict[str, object] = {"action": action, "identity": str(row.id),
                                      "finish_step": finish_step, "merge_branch": merge_branch,
                   "merge_tips": merge_tips, "rows": [member.to_json() for member in record.rows]}
        if why is not None:
            payload["why"] = why
        if action in (RetirementRun.CHECK.value, RetirementRun.RETIRE.value):
            payload["duty_to"] = list(duty_to)
        if origin is not None:
            payload["origin"] = {"machine": origin.machine, "checkout": str(origin.checkout),
                                 "tip": origin.tip if isinstance(origin.tip, str) else None}
        status, output = run_remote(["_unit-local"], stdin=json.dumps(payload), limit=remote.WhileLinkAlive(kind="while link alive"))
        if status == 255 and action == RetirementRun.CHECK.value:
            print(f"Retirement checks are incomplete. Run agents retire {row.id} again.")
            return result
        if status == 255:
            raise ValueError(f"cannot reach {location.machine} or read its command status")
        raw = cast(object, json.loads(output))
        if not isinstance(raw, dict):
            raise ValueError("remote command returned no unit result")
        fields = cast(dict[str, object], raw)
        expected = {"identity": str(row.id), "session": row.current_session,
                    "machine": location.machine, "worktree": str(location.path)}
        if (type(fields.get("code")) is not int or fields["code"] not in (0, 1) or fields["code"] != status
                or any(not isinstance(fields.get(key), str) for key in ("identity", "session", "machine", "worktree", "output"))
                or any(fields.get(key) != value for key, value in expected.items())):
            raise ValueError("remote unit result does not match the request")
        if action == RetirementRun.CHECK.value:
            result["host_moves_duties"] = fields.get("retirement_protocol") == RETIREMENT_PROTOCOL
        result["output"] = cast(str, fields["output"])
        result["cleanup_pending"] = fields.get("cleanup_pending") is True
        if isinstance(started := fields.get("retirement_started"), bool):
            result["retirement_started"] = started
        result["work_kept"] = fields.get("work_kept") is True
        if action == "retired-retry" and status == 0:
            active_retry = fields.get("active_retry")
            if not isinstance(active_retry, bool):
                raise ValueError("remote command did not classify the retirement journal")
            result["active_retry"] = active_retry
        if action == "retired-check" and status == 0:
            required = fields.get("publication_required")
            if not isinstance(required, bool):
                raise ValueError("remote command did not classify the checkout publication")
            result["publication_required"] = required
        if action == RetirementRun.CHECK.value and "copy_cleanup_required" in fields:
            copy_cleanup_required = fields["copy_cleanup_required"]
            if not isinstance(copy_cleanup_required, bool):
                raise ValueError("remote command did not classify copy cleanup")
            result["copy_cleanup_required"] = copy_cleanup_required
        if action == "retired-remove" and status == 0:
            result["retirement_removal"] = fields.get("retirement_removal")
        result["code"] = status
        if action == "retire-complete" and status and fields.get("cleanup_refused") is not True:
            report_retirement_cleanup(row, "Remote cleanup is incomplete", result["output"] or "the worktree host returned an error")
            result["code"] = 0
            result["cleanup_pending"] = True
        elif result["output"]:
            print(result["output"], end="" if result["output"].endswith("\n") else "\n")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if action == "retire-complete":
            report_retirement_cleanup(row, "Remote cleanup is incomplete", str(error))
            result["code"] = 0
            result["cleanup_pending"] = True
        elif action == RetirementRun.RETIRE.value:
            result["retirement_reply_error"] = str(error)
            try:
                current = staff.authority_snapshot()
            except RETIREMENT_IO_ERRORS as authority_error:
                result["retirement_reply_error"] = f"{error}. Cannot read staff authority: {authority_error}"
                return result
            receipt = current.retirement_cleanup.get(row.id)
            alias = remote.machine_alias(location.machine)
            machine = alias.alias if isinstance(alias, remote.MachineAlias) else location.machine.split(".", 1)[0].casefold()
            if (current.by_id(row.id) is None and isinstance(receipt, staff.RetirementCheckoutClaim)
                    and receipt.machine == machine and receipt.recorded_path == location.path):
                result["code"] = 0
                result["cleanup_pending"] = True
                result["retirement_started"] = True
        elif action == RetirementRun.CHECK.value:
            raise RetirementBeforeRemoval(str(error)) from error
        else:
            print(f"anomaly: {row.name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return result


def retirement_staff(row: staff.StaffRow, expected: staff.StaffSnapshot, *,
                     before_publish: bool = False, retained: str = NO_RETIREMENT_CHANGES) -> staff.StaffSnapshot:
    record = staff.authority_snapshot()
    current = record.by_id(row.id)
    if current is None or base_kind(current.kind) != "unit" or current.to_json() != row.to_json():
        subject = "The unit or its production" if before_publish else "The unit"
        raise retirement_race(row, f"{subject} changed before retirement", retained)
    parent = record.parent_of(current)
    previous_parent = expected.parent_of(row)
    if (parent is None or base_kind(parent.kind) != "showrunner" or previous_parent is None
            or parent.to_json() != previous_parent.to_json()):
        subject = "The unit or its production" if before_publish else "The production"
        raise retirement_race(row, f"{subject} changed before retirement", retained)
    if {worker.id: worker.to_json() for worker in record.children(row.id, "worker")} != {
            worker.id: worker.to_json() for worker in expected.children(row.id, "worker")}:
        raise retirement_race(row, "The unit's workers changed before retirement", retained)
    if row.id in record.retirement_cleanup:
        raise retirement_race(row, "The staff record does not confirm retirement", retained)
    return record


@contextmanager
def retirement_member_locks(row: staff.StaffRow, record: staff.StaffSnapshot) -> Generator[None]:
    with ExitStack() as locks:
        try:
            location = row.worktree
            if not isinstance(location, staff.WorktreeUnfilled):
                _ = locks.enter_context(build_folders.hold_checkout_publication(location.path))
            _ = locks.enter_context(staff.slot_operation(row.id, row.name))
            for worker in record.children(row.id, "worker"):
                _ = locks.enter_context(staff.slot_operation(worker.id, worker.name))
        except (OSError, ValueError, staff.StaffRefused) as error:
            raise RetirementDeferred(str(error)) from error
        yield


def require_retirement_production(row: staff.StaffRow, parent: staff.StaffRow, merge_branch: str, *,
                                  pane_only: bool = False) -> None:
    try:
        if not isinstance(parent.doc, staff.DocUnfilled) and unit_retirement.unit_machine_is_local(parent.doc.machine):
            actual: object = (retirement_legacy_merge_branch(parent) if pane_only
                              else read_production(parent).merge_branch)
        else:
            arguments = ["_retire-production", parent.id]
            if pane_only:
                arguments.append("--legacy")
            code, response = run_remote(arguments)
            if code:
                raise RetirementBeforeRemoval("cannot read the production merge branch on its document host")
            actual = cast(object, json.loads(response))
    except (OSError, ValueError, Refusal, subprocess.SubprocessError) as error:
        raise RetirementBeforeRemoval(f"cannot read the production merge branch: {error}") from error
    if not isinstance(actual, str) or not actual:
        raise RetirementBeforeRemoval("the production document host did not return a merge branch")
    if actual != merge_branch:
        raise retirement_race(row, "The production changed before retirement")


def retire_remote_unit(row: staff.StaffRow, record: staff.StaffSnapshot, fields: dict[str, object],
                       *, run: RetirementRun, mark_started: Callable[[], None]) -> tuple[RetirementResult, bool]:
    settings = conf.read("production")
    location = row.worktree
    if isinstance(location, staff.WorktreeUnfilled):
        raise RetirementBeforeRemoval("the unit has no current worktree")
    if isinstance(location, staff.RemovedWorktree):
        retry = retired_record_retry(row, record)
        if not isinstance(retry, ActiveRetirementJournal):
            raise RetirementBeforeRemoval("the active retirement journal is absent")
        saved = retry.facts
    else:
        saved = active_retirement(row, record)
    parent = record.parent_of(row)
    assert parent is not None
    merge_branch = fields.get("merge_branch")
    if not isinstance(merge_branch, str) or not merge_branch:
        raise ValueError("the retirement request has no merge branch")
    require_retirement_production(row, parent, merge_branch, pane_only=saved.get("pane_only") is True)
    kept_work = ""
    if saved:
        checkout, branch = Path(str(saved["checkout"])), str(saved["branch"])
    elif location.path.is_dir():
        try:
            checkout = worktree_records.main_checkout(location.path)
            branch = git_files.current_branch(location.path)
        except (OSError, ValueError, worktree_records.Refused) as error:
            checkout, branch = location.path.parent, ""
            kept_work = f"cannot read the Git worktree identity: {error}"
    elif os.path.lexists(location.path):
        checkout, branch = location.path.parent, ""
        kept_work = f"{location.path}: expected a Git worktree directory"
    else:
        raise RetirementDeferred("worktree and retirement journal are absent; branch is unknown")
    production = Production(Path(), parent.name, merge_branch, checkout, Path(), ZoneInfo("UTC"), parent)
    unit = unit_retirement.RetiringUnit(production, row.name, location.path, branch, row)
    duty_to = fields.get("duty_to", [])
    if not isinstance(duty_to, list) or not all(isinstance(value, str) for value in cast(list[object], duty_to)):
        raise ValueError("invalid retirement duty recipients")
    copy_cleanup_required = retirement_removes_copies(saved)
    retirement = retire_local_unit(unit, settings=settings, record=record, saved=saved, kept_work=kept_work,
                                   run=run, duty_to=cast(list[str], duty_to), mark_started=mark_started)
    return retirement, copy_cleanup_required


def unit_local_command() -> int:
    """Run private lifecycle work on the machine that owns the worktree."""
    fields = cast(dict[str, object], json.loads(sys.stdin.read()))
    raw_rows = cast(list[object], fields["rows"])
    record = staff.StaffSnapshot(tuple(staff.StaffRow.from_json(value) for value in raw_rows))
    row = record.by_id(staff.StaffId(str(fields["identity"])))
    if row is None or isinstance(row.worktree, staff.WorktreeUnfilled):
        raise ValueError("remote unit has no recorded worktree")
    location = row.worktree
    result = LocalUnitOutcome(code=1, identity=str(row.id), session=row.current_session,
                              machine=location.machine, worktree=str(location.path), output="")
    if fields["action"] in (RetirementRun.CHECK.value, RetirementRun.RETIRE.value):
        result.update(retirement_protocol=RETIREMENT_PROTOCOL, cleanup_pending=False, retirement_started=False)

    def mark_started() -> None:
        result["retirement_started"] = True

    output = StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        try:
            if not unit_retirement.unit_machine_is_local(location.machine):
                raise ValueError(f"worktree belongs to {location.machine}")
            if fields["action"] == "exit-producer" and base_kind(row.kind) == "producer":
                with staff.row_operation(str(row.id)):
                    current = staff.initial_snapshot().rows_by_id.get(row.id)
                    if current is None or current.current_session != row.current_session or current.worktree != location:
                        raise ValueError("the producer changed before the stop")
                    stopped = stop_resume.stop_producer(row.id, str(fields["why"]),
                        deadline=worker_lifecycle.effective_deadline(), save_exit_after_stop=True)
                result["code"] = int(bool(_result_code(stopped)))
            elif fields["action"] == "stop":
                if fields.get("finish_step"):
                    _finish_tasks(row, record)
                reasons = stop_resume.stop_unit_workers(row.id, record)
                for reason in reasons:
                    print(f"anomaly: {reason}")
                stopped = stop_resume.stop(row.current_session, deadline=worker_lifecycle.effective_deadline())
                result["code"] = int(bool(max(_result_code(stopped), int(bool(reasons)))))
            elif fields["action"] == "retired-retry":
                if not isinstance(location, staff.RemovedWorktree):
                    raise ValueError("retirement journal requires a retired staff row")
                retry = retired_record_retry(row, record)
                result["active_retry"] = isinstance(retry, ActiveRetirementJournal)
                result["code"] = 0
            elif fields["action"] in ("retired-check", "retired-forget-journal"):
                if not isinstance(location, staff.RemovedWorktree):
                    raise ValueError("retirement journal requires a retired staff row")
                saved = read_legacy_retirement_journal(row, location)
                if fields["action"] == "retired-check":
                    check_retired_checkout(location)
                    check_peer_retired_branch(location, saved, cast(list[str], fields["merge_tips"]))
                    names = build_folders.checkout_publication_names(location.path)
                    with build_folders.hold_publication_names(names):
                        if isinstance(saved, LegacyRetirementJournal) and not complete_legacy_retirement(row, record, saved):
                            raise RetirementRefused("pane cleanup is incomplete")
                    result["publication_required"] = bool(names) or isinstance(saved, LegacyRetirementJournal)
                elif isinstance(saved, LegacyRetirementJournal):
                    _ = forget_retirement_journal(row.id, row.name)
                result["code"] = 0
            elif fields["action"] == "retired-remove":
                if not isinstance(location, staff.RemovedWorktree):
                    raise ValueError("retirement requires a retired staff row")
                raw_origin = fields["origin"]
                match raw_origin:
                    case {"machine": str(machine), "checkout": str(checkout), "tip": str(tip)}:
                        origin = staff.RetiredUnitOrigin(machine, Path(checkout), tip)
                    case {"machine": str(machine), "checkout": str(checkout), "tip": None}:
                        origin = staff.RetiredUnitOrigin(machine, Path(checkout), staff.OriginBranchAbsent())
                    case _:
                        raise ValueError("invalid retired unit origin")
                if not origin.checkout.is_absolute():
                    raise ValueError("the retirement origin checkout must be absolute")
                merge_tips = cast(list[str], fields["merge_tips"])
                with build_folders.hold_checkout_publication(location.path):
                    check_retired_checkout(location)
                    saved = read_legacy_retirement_journal(row, location)
                    check_peer_retired_branch(location, saved, merge_tips)
                    retired_units.record_legacy_retirement(row)
                    result["retirement_removal"] = staff.remove_retired_unit(row, origin).to_json()
                result["code"] = 0
            elif fields["action"] == "retire-complete":
                retirement = finish_retirement_on_worktree_host(row)
                result["code"] = retirement.code
                result["cleanup_pending"] = retirement is RetirementResult.PENDING
                result["cleanup_refused"] = retirement is RetirementResult.REFUSED
                result["work_kept"] = retirement is RetirementResult.KEPT
            elif fields["action"] in (RetirementRun.CHECK.value, RetirementRun.RETIRE.value):
                run = RetirementRun(fields["action"])
                with retirement_member_locks(row, record):
                    retirement, copy_cleanup_required = retire_remote_unit(
                        row, retirement_staff(row, record), fields, run=run, mark_started=mark_started)
                if run is RetirementRun.CHECK:
                    result["copy_cleanup_required"] = copy_cleanup_required
                result["code"] = retirement.code
                result["cleanup_pending"] = retirement is RetirementResult.PENDING
            else:
                raise ValueError("unknown remote lifecycle action")
        except RetirementRace as error:
            result["code"] = 1
            result["cleanup_refused"] = True
            print(error)
        except RetirementDeferred as error:
            result["code"] = 0
            result["cleanup_pending"] = True
            if fields["action"] == "retire-complete":
                report_retirement_cleanup(row, "Journal cleanup is incomplete", str(error))
            else:
                report_retirement_deferred(row, str(error))
        except (RetirementBeforeRemoval, RetirementRefused, *RETIREMENT_IO_ERRORS, staff.StaffNotFound) as error:
            if result.get("retirement_started"):
                report_retirement_deferred(row, str(error))
            elif "retirement_started" in result or isinstance(error, RetirementBeforeRemoval):
                report_retirement_before_removal(row.id, str(error))
            elif fields["action"] == "retire-complete":
                result["code"] = 0
                result["cleanup_pending"] = True
                report_retirement_cleanup(row, "Remote cleanup is incomplete", str(error))
            else:
                print(f"anomaly: {row.name}: {' '.join(str(error).splitlines())}")
    result["output"] = output.getvalue()
    print(json.dumps(result))
    return result["code"]


def retirement_stop_members(row: staff.StaffRow, record: staff.StaffSnapshot) -> tuple[list[worker_panes.WorkerPane], list[str]]:
    reasons: list[str] = []
    owned = [row, *record.children(row.id, "worker")]
    pane_workers = worker_panes.observe(row.id, record)
    pane_ids = {item.row.id for item in pane_workers}
    for member in owned:
        if member.id in pane_ids or (base_kind(member.kind) == "worker" and isinstance(record.backends.get(member.id), staff.CodexBackend)):
            continue
        try:
            outcome = stop_resume.stop(member.current_session, deadline=worker_lifecycle.effective_deadline())
            if isinstance(outcome, stop_resume.StopFailed):
                reasons.append(f"{member.name}: {outcome.reason}")
            elif isinstance(outcome, stop_resume.SessionNotFound) and not isinstance(row.worktree, staff.RemovedWorktree):
                reasons.append(f"{member.name}: no session on this machine")
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            reasons.append(f"{member.name}: {' '.join(str(error).splitlines())}")
    stop_reasons = stop_resume.stop_unit_workers(row.id, record, report_read_failure=False)
    reasons.extend(stop_reasons)
    return pane_workers, reasons

class UnprovedShell(NamedTuple):
    """No process start identifies the saved pane shell."""


class RetirementShell(NamedTuple):
    pid: int
    start: str


class RetiringPane(NamedTuple):
    session: str
    pane: str
    terminal: str
    shell: RetirementShell | UnprovedShell = UnprovedShell()


@dataclass(frozen=True)
class NoRetirementPublication:
    """The proved pane has no saved publication."""


class RetirementAgentProcess(NamedTuple):
    pid: int
    start: str


@dataclass(frozen=True)
class UnprovedRetirementAgent:
    """The saved terminal has no agent generation for publication changes."""


@dataclass(frozen=True)
class ShowrunnerTerminalCleanup:
    member: staff.StaffId
    place: herdr.HerdrPlace
    terminal: str
    shell: RetirementShell
    publication: pane_launch.PaneLaunch | NoRetirementPublication
    agent: RetirementAgentProcess | UnprovedRetirementAgent = UnprovedRetirementAgent()
    stop_publications: tuple[pane_launch.PaneLaunch, ...] = ()

    def accepts_publication(self, entry: pane_launch.PaneLaunch) -> bool:
        return entry == self.publication or entry in self.stop_publications


class RetirementPaneCleanup(Enum):
    ACTIVE = "active"
    OLD_RECORD = "old record"


def retirement_pane(row: staff.StaffRow, record: staff.StaffSnapshot) -> RetiringPane | pane_reader.NoPane:
    try:
        publication = pane_record.publication_for_session(row.current_session, record=record)
        session = publication.path.stem if publication is not None else herdr.shared_session()
        client = herdr.Herdr(session)
        entries = {publication.entry["pane_id"]: publication.entry} if publication is not None else {}
        matches = pane_launch.reference_panes(pane_launch.StaffLaunchReference(row.id), record, client, entries)
        if matches:
            pane = matches[0]
            identity = str(pane["pane_id"])
            terminal = str(pane.get("terminal_id", ""))
            if not terminal:
                raise ValueError(f"{session}:{identity}: terminal identity is unavailable")
            shell: RetirementShell | UnprovedShell = UnprovedShell()
            try:
                pid = pane_record.pane_shell_pid(herdr.HerdrPlace(session, identity))
                started = process_start.process_start(pid)
                if isinstance(started, process_start.Started) and any(
                        current["pane_id"] == identity and current.get("terminal_id") == terminal
                        for current in client.panes()):
                    shell = RetirementShell(pid, started.start)
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                pass
            return RetiringPane(session, identity, terminal, shell)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"anomaly: {row.name}: cannot read its pane: {error}")
    return pane_reader.NoPane(row.name)


def retirement_pane_facts(pane: RetiringPane | pane_reader.NoPane) -> dict[str, object]:
    return {
        "pane_session": pane.session if isinstance(pane, RetiringPane) else "",
        "pane_id": pane.pane if isinstance(pane, RetiringPane) else "",
        "pane_terminal": pane.terminal if isinstance(pane, RetiringPane) else "",
        **({"shell_pid": pane.shell.pid, "shell_start": pane.shell.start}
           if isinstance(pane, RetiringPane) and isinstance(pane.shell, RetirementShell) else {}),
    }


def showrunner_pane_info(client: herdr.Herdr, pane: str) -> dict[str, object]:
    return pane_reader.json_object(client.result("pane", "process-info", "--pane", pane).get("process_info"),
                             "showrunner pane process info")


def showrunner_shell(info: dict[str, object]) -> RetirementShell:
    pid = info.get("shell_pid")
    if type(pid) is not int or pid <= 0:
        raise ValueError("the pane shell PID is unavailable")
    started = process_start.process_start(pid)
    if not isinstance(started, process_start.Started):
        raise ValueError("the pane shell start is unavailable")
    return RetirementShell(pid, started.start)


def showrunner_pane_inventory(client: herdr.Herdr) -> dict[str, pane_reader.PaneIdentity]:
    panes = client.panes()
    addresses = {pane["pane_id"]: pane for pane in panes}
    terminals = {pane.get("terminal_id", "") for pane in panes}
    if "" in addresses or "" in terminals or len(addresses) != len(panes) or len(terminals) != len(panes):
        raise ValueError(f"{client.session}: pane inventory has missing or duplicate identities")
    return addresses


def prove_showrunner_terminal(client: herdr.Herdr, pane: pane_reader.PaneIdentity, member: staff.StaffRow,
                             publication: pane_launch.PaneLaunch | NoRetirementPublication
                             ) -> ShowrunnerTerminalCleanup:
    identity, terminal = pane["pane_id"], pane.get("terminal_id", "")
    info = showrunner_pane_info(client, identity)
    shell = showrunner_shell(info)
    foreground = herdr.foreground_pane_conversation(info, pane)
    if (not isinstance(foreground, pane_launch.ProvedPaneConversation)
            or foreground.identity != member.current_session):
        raise ValueError("the member's live session is unavailable")
    started = process_start.process_start(foreground.pid)
    if base_kind(member.kind) == "worker":
        if isinstance(publication, NoRetirementPublication) or publication.get("pid") != foreground.pid:
            raise ValueError("the publication does not identify the live worker process")
        if not isinstance(started, process_start.Started) or publication.get("proc_start") != started.start:
            raise ValueError("the publication does not identify the live worker process start")
    current_shell = showrunner_shell(showrunner_pane_info(client, identity))
    current = client.pane_row(identity)
    if not terminal or isinstance(current, pane_reader.NoPane) or current.get("terminal_id") != terminal or current_shell != shell:
        raise ValueError("the pane terminal or shell changed during ownership proof")
    agent = (RetirementAgentProcess(foreground.pid, started.start) if isinstance(started, process_start.Started)
             else UnprovedRetirementAgent())
    return ShowrunnerTerminalCleanup(member.id, herdr.HerdrPlace(client.session, identity), terminal, shell,
                                     publication, agent)


def retiring_showrunner_terminals(row: staff.StaffRow, workers: Sequence[staff.StaffRow],
                                  record: staff.StaffSnapshot) -> tuple[ShowrunnerTerminalCleanup, ...]:
    members = {member.id: member for member in (row, *workers)}
    publications: dict[str, dict[str, pane_launch.PaneLaunch]] = {}
    for path in sorted(pane_record.record_directory().glob("*.json")):
        entries = pane_record.read_strict(path.stem)
        if any(isinstance(reference := pane_launch.launch_reference(entry, record), pane_launch.StaffLaunchReference)
               and reference.id in members for entry in entries.values()):
            publications[path.stem] = entries
    _ = publications.setdefault(herdr.shared_session(), {})
    targets: list[ShowrunnerTerminalCleanup] = []
    refusals: list[str] = []
    for session, entries in publications.items():
        client = herdr.Herdr(session)
        panes = client.panes()
        scan = client.scan_row_panes(record, [dict(pane) for pane in panes])
        live = {pane["pane_id"]: member for member, matches in scan.found.items() for pane in matches}
        for pane in panes:
            identity = pane["pane_id"]
            entry = entries.get(identity)
            reference = pane_launch.launch_reference(entry, record) if entry is not None else None
            claimed = members.get(reference.id) if isinstance(reference, pane_launch.StaffLaunchReference) else None
            current = live.get(identity)
            member = claimed or (members.get(current) if current is not None else None)
            if member is None:
                continue
            try:
                terminal = pane.get("terminal_id")
                if not terminal or sum(item.get("terminal_id") == terminal for item in panes) != 1:
                    raise ValueError("the terminal identity is missing or shared")
                if reference is not None and reference != pane_launch.StaffLaunchReference(member.id):
                    raise ValueError("the publication names another member")
                if current is not None and current != member.id:
                    raise ValueError("the live pane belongs to another member")
                targets.append(prove_showrunner_terminal(client, pane, member,
                    entry if entry is not None else NoRetirementPublication()))
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                refusals.append(f"{session}:{identity} ({error})")
    if refusals:
        raise ValueError(f"Cannot prove pane ownership for {', '.join(refusals)}. Close these panes, then retire again.")
    return tuple(targets)


def retirement_pane_from_journal(row: staff.StaffRow, saved: dict[str, object]) -> RetiringPane | pane_reader.NoPane:
    if not saved.get("pane_id"):
        return pane_reader.NoPane(row.name)
    if not saved.get("pane_terminal"):
        raise ValueError("the journal has no saved terminal identity")
    pid, start = saved.get("shell_pid"), saved.get("shell_start")
    shell = (RetirementShell(pid, start) if type(pid) is int and pid > 0 and isinstance(start, str) and start
             else UnprovedShell())
    return RetiringPane(str(saved["pane_session"]), str(saved["pane_id"]), str(saved["pane_terminal"]), shell)


def retirement_idle_shell(place: RetiringPane | pane_reader.NoPane, pid: int) -> bool:
    if isinstance(place, pane_reader.NoPane):
        return False
    try:
        return (pane_record.pane_shell_pid(herdr.HerdrPlace(place.session, place.pane)) == pid
                and isinstance(herdr.Herdr(place.session).pane_activity(place.pane), herdr.PaneAtShell))
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
        return False


def retirement_close_idle_shell(place: RetiringPane | pane_reader.NoPane,
                                owner: staff.StaffRow, record: staff.StaffSnapshot, *,
                                mode: RetirementPaneCleanup) -> bool:
    owners = {owner.id, *(member.id for member in record.children(owner.id, "worker"))}
    retained: dict[str, set[str]] = {}
    publications: dict[str, dict[str, pane_launch.PaneLaunch]] = {}
    try:
        for path in pane_record.record_directory().glob("*.json"):
            entries = pane_record.read_strict(path.stem)
            publications[path.stem] = entries
            owned = {pane for pane, entry in entries.items()
                     if isinstance(reference := pane_launch.launch_reference(entry, record), pane_launch.StaffLaunchReference)
                     and reference.id in owners}
            if owned:
                retained[path.stem] = owned
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        report_retirement_cleanup(owner, "Pane cleanup is unconfirmed", f"cannot read retained panes: {error}")
        return False
    if isinstance(place, RetiringPane):
        retained.setdefault(place.session, set()).add(place.pane)
        _ = publications.setdefault(place.session, {})
    for session, identities in retained.items():
        try:
            client = herdr.Herdr(session)
            panes = {pane["pane_id"]: pane for pane in client.panes()}
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            report_retirement_cleanup(owner, "Pane cleanup is unconfirmed", f"{session}: {error}")
            return False
        for identity in sorted(identities, key=lambda identity: (
                isinstance(place, RetiringPane) and session == place.session and identity == place.pane, identity)):
            try:
                pane = panes.get(identity)
                launch = publications[session].get(identity)
                reference = pane_launch.launch_reference(launch, record) if launch is not None else None
                if isinstance(place, RetiringPane) and session == place.session and identity == place.pane:
                    terminal = place.terminal
                else:
                    terminal = str(pane.get("terminal_id", "")) if pane is not None else ""
                if pane is not None and pane.get("terminal_id") != terminal and isinstance(place, RetiringPane):
                    if mode is RetirementPaneCleanup.OLD_RECORD and pane.get("terminal_id"):
                        print(f"anomaly: {session}:{identity}: pane close failed: terminal identity changed")
                        continue
                    shell = place.shell
                    if isinstance(shell, RetirementShell) and not any(
                            current.get("terminal_id") == terminal for current in panes.values()):
                        started = process_start.process_start(shell.pid)
                        if (isinstance(started, (process_start.Gone, process_start.Zombie))
                                or isinstance(started, process_start.Started) and started.start != shell.start):
                            if (launch is not None
                                    and isinstance(reference, pane_launch.StaffLaunchReference)
                                    and reference.id in owners):
                                pane_launch.retire_launch(pane_record.record_directory() / f"{session}.json", identity, launch)
                            continue
                    reason = f"{identity}: terminal identity changed"
                    if isinstance(shell, UnprovedShell):
                        reason += ". The journal has no shell identity"
                    raise herdr_types.HerdrFailure(reason, "wrong_target")
                if pane is None or pane.get("terminal_id") != terminal:
                    if not client.close_retained_pane(identity, terminal=terminal):
                        report_retirement_cleanup(owner, "Pane cleanup is unconfirmed", f"{session}:{identity}")
                        return False
                    continue
                if reference is not None and (not isinstance(reference, pane_launch.StaffLaunchReference)
                                               or reference.id not in owners):
                    continue
                if (not isinstance(client.pane_activity(identity), herdr.PaneAtShell)
                        or pane_launch.native_sessions(client, pane)):
                    report_retirement_cleanup(owner, "Foreground work remains", f"pane {session}:{identity} stays open")
                    return False
                if not client.close_retained_pane(identity, terminal=terminal):
                    report_retirement_cleanup(owner, "Pane cleanup is unconfirmed", f"{session}:{identity}")
                    return False
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                report_retirement_cleanup(owner, "Pane cleanup is unconfirmed", f"{session}:{identity}: {error}")
                return False
    return True


def retire_showrunner_pane_publication(target: ShowrunnerTerminalCleanup) -> None:
    session, pane = target.place.session, target.place.pane
    accepted = pane_record.read_strict(session).get(pane)
    if accepted is None or not target.accepts_publication(accepted):
        return
    try:
        pane_launch.retire_launch(pane_record.record_path(session), pane, accepted)
    except ValueError:
        if pane_record.read_strict(session).get(pane) == accepted:
            raise


def close_showrunner_terminals(owner: staff.StaffRow, targets: tuple[ShowrunnerTerminalCleanup, ...]) -> bool:
    for target in sorted(targets, key=lambda target: target.member == owner.id):
        place = target.place
        address = f"{place.session}:{place.pane}"
        try:
            client = herdr.Herdr(place.session)
            inventory = showrunner_pane_inventory(client)
            original = inventory.get(place.pane)
            if original is not None and original.get("terminal_id") != target.terminal:
                print(f"{address}: terminal identity changed. The replacement terminal stays open.")
            pane = next((pane for pane in inventory.values() if pane.get("terminal_id") == target.terminal), None)
            if pane is not None:
                identity = pane["pane_id"]
                address = f"{place.session}:{identity}"
                info = showrunner_pane_info(client, identity)
                if showrunner_shell(info) != target.shell:
                    raise ValueError("the saved shell identity changed")
                foreground = herdr.foreground_pane_conversation(info, pane)
                if (info.get("foreground_process_group_id") != target.shell.pid
                        or foreground is not pane_launch.NoForegroundConversation.FOUND):
                    raise ValueError("foreground work remains")
                if (not client.close_tab_confirmed(identity, terminal=target.terminal)
                        or any(current.get("terminal_id") == target.terminal
                               for current in showrunner_pane_inventory(client).values())):
                    raise ValueError("terminal closure is unconfirmed")
            retire_showrunner_pane_publication(target)
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            report_retirement_cleanup(owner, "Pane cleanup is incomplete", f"{address}: {error}")
            return False
    return True


@dataclass(frozen=True)
class LegacyRetirementJournal:
    facts: dict[str, str]


@dataclass(frozen=True)
class ActiveRetirementJournal:
    facts: dict[str, object]


type RetiredRecordJournal = unit_retirement.NoRetirementJournal | LegacyRetirementJournal | ActiveRetirementJournal


RETIREMENT_JOURNAL_SHARED_FIELDS = frozenset({
    "session", "worktree", "pane_session", "pane_id", "pane_terminal", "checkout", "branch", "merge_branch",
})
LEGACY_RETIREMENT_JOURNAL_FIELDS = RETIREMENT_JOURNAL_SHARED_FIELDS | {"config", "date"}
ACTIVE_RETIREMENT_REQUIRED_FIELDS = (RETIREMENT_JOURNAL_SHARED_FIELDS - {"pane_terminal"}) | {
    "cleanup_token", "completed_row", "qualified_name", "parent", "workers",
}
ACTIVE_RETIREMENT_FLAGS = frozenset({"pane_only", "checkout_cleanup_complete", "cleanup_complete"})
ACTIVE_RETIREMENT_TEXT_FIELDS = LEGACY_RETIREMENT_JOURNAL_FIELDS | {
    "qualified_name", "shell_start", "kept_work", "build_output",
}
ACTIVE_RETIREMENT_JOURNAL_FIELDS = ACTIVE_RETIREMENT_REQUIRED_FIELDS | ACTIVE_RETIREMENT_FLAGS | ACTIVE_RETIREMENT_TEXT_FIELDS | {
    "shell_pid",
}


def classify_retired_record_journal(journal: Path) -> RetiredRecordJournal:
    facts = unit_retirement.read_retirement_journal(journal)
    if isinstance(facts, unit_retirement.NoRetirementJournal):
        return facts
    fields = facts.keys()
    if fields == LEGACY_RETIREMENT_JOURNAL_FIELDS and all(isinstance(value, str) for value in facts.values()):
        legacy = cast(dict[str, str], facts)
        if (all(legacy[key] for key in ("session", "branch", "date", "merge_branch"))
                and all(Path(legacy[key]).is_absolute() for key in ("checkout", "worktree"))):
            return LegacyRetirementJournal(legacy)
    token = facts.get("cleanup_token")
    if (ACTIVE_RETIREMENT_REQUIRED_FIELDS <= fields <= ACTIVE_RETIREMENT_JOURNAL_FIELDS
            and all(isinstance(facts[key], str) for key in ACTIVE_RETIREMENT_TEXT_FIELDS & fields)
            and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token)
            and isinstance(facts["completed_row"], dict) and isinstance(facts["parent"], dict)
            and isinstance(facts["workers"], list)
            and all(type(facts[key]) is bool for key in ACTIVE_RETIREMENT_FLAGS & fields)
            and ("shell_pid" not in fields or type(facts["shell_pid"]) is int)):
        return ActiveRetirementJournal(facts)
    raise ValueError(f"{journal}: invalid retirement journal")


def read_legacy_retirement_journal(
    row: staff.StaffRow, location: staff.RemovedWorktree,
) -> unit_retirement.NoRetirementJournal | LegacyRetirementJournal:
    saved = classify_retired_record_journal(unit_retirement.retirement_journal(row))
    if isinstance(saved, unit_retirement.NoRetirementJournal):
        return saved
    if isinstance(saved, ActiveRetirementJournal):
        raise ValueError("the retirement journal already has a staff cleanup receipt")
    if saved.facts["session"] != row.current_session or saved.facts["worktree"] != str(location.path):
        raise ValueError("the retirement journal names another conversation or worktree")
    return saved


def complete_legacy_retirement(row: staff.StaffRow, record: staff.StaffSnapshot,
                               journal: LegacyRetirementJournal) -> bool:
    saved = journal.facts
    if saved["pane_id"]:
        if not saved["pane_terminal"]:
            print(f"anomaly: {saved['pane_session']}:{saved['pane_id']}: saved terminal identity is unavailable")
            return False
        pane = RetiringPane(saved["pane_session"], saved["pane_id"], saved["pane_terminal"])
    else:
        pane = retirement_pane(row, record)
    return retirement_close_idle_shell(pane, row, record, mode=RetirementPaneCleanup.OLD_RECORD)


def forget_retirement_journal(identity: staff.StaffId, name: str) -> bool:
    journal = retirement_journal_folder() / f"{identity}.json"
    try:
        saved = classify_retired_record_journal(journal)
        if isinstance(saved, unit_retirement.NoRetirementJournal):
            return False
        if not isinstance(saved, LegacyRetirementJournal):
            raise ValueError("the journal does not contain old retirement facts")
        report_missing_retirement_record(identity)
        journal.unlink()
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as error:
        reason = " ".join(str(error).splitlines()).rstrip(".")
        print(f"Journal cleanup is incomplete: {name}: {reason}. Run agents retire {identity} again.")
        return False
    return True


def retry_retirement_journal_here(name: str) -> int:
    try:
        if not staff_record.valid_staff_id(name):
            raise staff.StaffRefused(f"invalid staff ID: {name!r}")
        identity = staff.StaffId(name)
        record = staff.authority_snapshot()
        if record.by_id(identity) is not None:
            raise staff.StaffRefused(f"{identity}: the staff row still exists")
        claim = record.retirement_cleanup.get(identity)
        completed = retirement_receipt(identity, record)
        if not isinstance(completed, NoRetirementReceipt):
            if base_kind(completed.kind) == "showrunner":
                return retire_showrunner_here(completed)
            if isinstance(completed.worktree, staff.WorktreeUnfilled) or not unit_retirement.unit_machine_is_local(completed.worktree.machine):
                raise RetirementDeferred("the retirement journal belongs to another machine")
            return retirement_complete(completed)
        if isinstance(claim, staff.RetirementCheckoutClaim):
            return missing_retirement_journal(identity, record).code
        if forget_retirement_journal(identity, identity):
            print(f"{identity}: retirement journal removed")
        return 0
    except RetirementRace as error:
        print(error)
        return 1
    except (RetirementDeferred, *RETIREMENT_IO_ERRORS, staff.StaffNotFound) as error:
        print(f"anomaly: {name}: cannot retry retirement journal: {error}")
        return 1


def check_retired_checkout(location: staff.RemovedWorktree) -> None:
    try:
        _ = location.path.lstat()
    except FileNotFoundError:
        return
    raise RetirementRefused(f"checkout {location.path} still exists on {location.machine}")


def check_peer_retired_branch(location: staff.RemovedWorktree, saved: unit_retirement.NoRetirementJournal | LegacyRetirementJournal,
                              merge_tips: Sequence[str]) -> None:
    assert isinstance(location.branch, staff.ParkedBranch)
    branch = location.branch.value
    if isinstance(saved, LegacyRetirementJournal) and (checkout := Path(saved.facts["checkout"])).is_absolute():
        repository = checkout
    elif (record := worktree_records.checkout_record(location.path)) is not None and Path(record.repo).is_absolute():
        repository = Path(record.repo)
    else:
        raise RetirementRefused(f"no recorded repository for checkout {location.path} on {location.machine}")

    settings = conf.read("production")

    def peer_git(*arguments: str) -> subprocess.CompletedProcess[str]:
        return unit_retirement.retirement_run(["git", "-C", str(repository), *arguments], settings=settings)

    run = merged_branch.main_proof_git(peer_git)
    ref = f"refs/heads/{branch}"
    if run("check-ref-format", ref).returncode:
        raise ValueError(f"invalid branch name {branch!r}")
    tip = merged_branch.local_tip(run, ref)
    if not tip:
        return
    errors: list[str] = []
    for target in merge_tips:
        try:
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", target):
                raise ValueError("invalid merge commit")
            merged_branch.require_commit(run, target)
            if merged_branch.is_merged(run, tip, (target,), allow_unchanged=True):
                return
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(str(error))
    if errors or not merge_tips:
        reason = errors[0] if errors else "no readable merge branch tip"
        raise RetirementRefused(f"cannot check branch {branch} on {location.machine}: {reason}")
    raise RetirementRefused(f"unmerged commits on {branch} ({location.machine})")

def retirement_empty_tabs(unit: unit_retirement.RetiringUnit, pane: RetiringPane | pane_reader.NoPane) -> list[CheckoutTab] | str:
    """Return the current empty tabs or the reason to keep the checkout."""
    inside = unit_move.processes_inside(unit.worktree) if unit.worktree.exists() else []
    processes = {pid for pid in inside if not retirement_idle_shell(pane, pid)}
    tabs, unknown = retirement_checkout_tabs(processes, pane)
    for tab in tabs.values():
        if tab.refusal:
            return " ".join([tab.retained(unit.staff_member), *unknown])
    if processes.difference(tabs):
        return " ".join([f"live processes remain in {unit.worktree}", *unknown])
    return list(tabs.values())


def retirement_clear_worktree(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead, record: staff.StaffSnapshot,
                             pane_workers: list[worker_panes.WorkerPane], pane: RetiringPane | pane_reader.NoPane,
                             cleanup_token: str) -> RetirementResult:
    row = unit.staff_member
    owned = retirement_members(unit, record)
    for key in retirement_holds({member.id for member in owned}):
        hold_script = override_guard.helper_root(Path(__file__)) / "build_hold/build_hold.py"
        result = unit_retirement.retirement_run([sys.executable, str(hold_script), "release", "--holder", key], settings=settings)
        if result.returncode:
            print(f"anomaly: {unit_retirement.retirement_failure(result)}")
    claims = retirement_live_claims(retirement_mac_claims(unit.worktree))
    for reason in retirement_terminate([claim.pid for claim in claims], {claim.pid: claim.what for claim in claims}, settings=settings):
        print(f"anomaly: {reason}")
    inside = unit_move.processes_inside(unit.worktree) if unit.worktree.exists() else []
    classified = retirement_run_processes(row, inside, record=record, settings=settings)
    for reason in retirement_terminate(list(classified), classified, settings=settings):
        print(f"anomaly: {reason}")
    unexplained = {pid for pid in inside if pid != os.getpid() and pid not in classified
                   and not retirement_idle_shell(pane, pid)}
    tabs, unknown = retirement_checkout_tabs(unexplained, pane)
    if not unknown:
        for pid in unexplained.difference(tabs):
            for reason in retirement_stop_orphan(unit, pid, row.current_session, settings=settings):
                print(f"anomaly: {reason}")
    current = retirement_empty_tabs(unit, pane)
    if isinstance(current, str):
        report_retirement_cleanup(row, "Checkout retained", current)
        return RetirementResult.PENDING
    if retirement_holds({member.id for member in owned}) or retirement_live_claims(retirement_mac_claims(unit.worktree)):
        report_retirement_cleanup(row, "Checkout retained", f"live holds or claims remain in {unit.worktree}")
        return RetirementResult.PENDING
    # Check the work again after the sessions stop.
    checked = retirement_check(unit, settings=settings)
    if checked.refusals:
        report_retirement_cleanup(row, "Checkout cleanup is incomplete", ". ".join(checked.refusals))
        return RetirementResult.PENDING
    if checked.kept_work:
        raise RetirementKeptWork(checked.kept_work)
    if (unit.origin_check is not None and isinstance(checked.branch.origin, merged_branch.PresentTip)
            and checked.branch.origin != unit.origin_check):
        raise retirement_branch_race(unit, "origin")
    remaining = worker_panes.observe(row.id, record) if pane_workers else []
    for item in remaining:
        if isinstance(item, (worker_panes.UncertainWorker, worker_panes.ProcessUnknownWorker, worker_panes.OpenWorker)):
            reason = "worker pane may still be active" if isinstance(item, worker_panes.OpenWorker) else item.reason
            report_retirement_cleanup(row, "Session cleanup is incomplete", f"{item.row.name}: {reason}")
            return RetirementResult.PENDING
    try:
        copies.remove_trees(str(row.id))
    except copies.RemoteMirrorKept as error:
        report_retirement_cleanup(row, "Copy cleanup is incomplete", str(error))
        return RetirementResult.PENDING
    except admission_records.CopyError as error:
        report_retirement_cleanup(row, "Copy cleanup is incomplete", str(error))
        return RetirementResult.PENDING
    require_retirement_receipt(row, cleanup_token)
    for member in owned:
        try:
            staff.require_stopped(member.id)
        except (staff.StaffRefused, staff.StaffUnreadable) as error:
            report_retirement_cleanup(row, "Session cleanup is incomplete", str(error))
            return RetirementResult.PENDING

    def close_tabs() -> str:
        empty = retirement_empty_tabs(unit, pane)
        if isinstance(empty, str):
            return empty
        for tab in empty:
            try:
                path = pane_launch.record_directory() / f"{tab.client.session}.json"
                original = pane_launch.read_strict(path).get(tab.pane)
                tab.client.require_empty_shell_close(tab.pane, terminal=tab.terminal)
            except RETIREMENT_IO_ERRORS as error:
                return tab.retained(row, str(error))
            print(f"closed the empty {tab.description()}")
            if original is not None:
                try:
                    pane_launch.retire_launch(path, tab.pane, original)
                except RETIREMENT_IO_ERRORS as error:
                    reason = " ".join(str(error).splitlines())
                    print(f"anomaly: {tab.client.session}:{tab.pane}: {reason}")
        return ""

    failed = retirement_remove(unit, checked, close_tabs=close_tabs, settings=settings)
    if failed:
        report_retirement_cleanup(row, "Checkout cleanup is incomplete", ". ".join(failed))
        return RetirementResult.PENDING
    return RetirementResult.COMPLETE

def retirement_journal_matches_staff(row: staff.StaffRow, record: staff.StaffSnapshot,
                                     saved: dict[str, object]) -> bool:
    parent = record.parent_of(row)
    workers = record.children(row.id, "worker")
    return (saved.get("completed_row") == row.to_json() and parent is not None
            and saved.get("parent") == parent.to_json()
            and saved.get("workers") == [worker.to_json() for worker in workers])


def active_retirement(row: staff.StaffRow, record: staff.StaffSnapshot) -> dict[str, object]:
    saved = cleanup_journal(row)
    if "cleanup_token" not in saved:
        return saved
    if retirement_journal_matches_staff(row, record, saved):
        return saved
    return {}


def retired_record_retry(row: staff.StaffRow, record: staff.StaffSnapshot) -> RetiredRecordJournal:
    journal = classify_retired_record_journal(unit_retirement.retirement_journal(row))
    if isinstance(journal, ActiveRetirementJournal):
        unit_retirement.require_retirement_journal_location(row, journal.facts)
        if not retirement_journal_matches_staff(row, record, journal.facts):
            raise RetirementBeforeRemoval("the active retirement journal does not match the staff rows")
    return journal


def retirement_move_list_items(previous: staff.StaffId, owner: staff.StaffId) -> None:
    """Move the retiring unit's List items and change-review rows on natedev."""
    retirement_list_ownership(previous, owner, write=True)


@admitted
def retirement_list_ownership(previous: staff.StaffId, owner: staff.StaffId, *, write: bool) -> None:
    if sys.platform == "darwin":
        arguments = ["_retire-list-owner", previous, owner]
        if not write:
            arguments.append("--check")
        status, output = run_remote(arguments)
        if status:
            if write:
                raise RetirementBeforeRemoval(output.strip() or "Cannot move the unit's List items and review rows on natedev.")
            raise RetirementBeforeRemoval(output.strip() or "Cannot check the unit's List items and review rows on natedev.")
        return
    from scripts.production import change_review, the_list

    entries = list_records.scan_list_records()
    try:
        _ = change_review.move_producer(previous, owner, write=write)
    except (change_review.ChangeReviewError, OSError, ValueError) as error:
        raise RetirementBeforeRemoval(str(error)) from error
    if write:
        for entry in entries:
            if entry.item.owner == previous:
                _ = the_list.move_owner(entry.keeper, entry.item.id, previous, owner, source=producer_lifecycle.RETIRE_SOURCE)


def read_peer_retirement_mirrors(identity: staff.StaffId) -> tuple[int, str]:
    seconds = min(remote.STANDARD_TIME_LIMIT["seconds"], unit_retirement.retirement_seconds_remaining())
    return run_remote(["_retire-check-mirrors", identity], limit={"kind": "time limit", "seconds": seconds})


@contextmanager
def check_retirement_registries(identity: staff.StaffId, registries: RetirementRegistries, *,
                               copy_cleanup_required: bool = True
                               ) -> Generator[RetirementResult]:
    """Check the selected registries and hold the local mirror leases."""
    if not copy_cleanup_required:
        yield RetirementResult.COMPLETE
        return
    with ExitStack() as locks:
        checked = RetirementResult.COMPLETE
        try:
            mirrors = locks.enter_context(copies.hold_retirement_mirror_leases(str(identity)))
            if registries is RetirementRegistries.BOTH and (
                    other_machine() != "mac"
                    or any(remote.machine_alias(mirror.host) == remote.MachineAlias("mac") for mirror in mirrors)):
                status, output = read_peer_retirement_mirrors(identity)
                if status in (MIRROR_CHECK_PENDING, 255):
                    raise copies.RemoteHostUnreachable("the peer mirror check is incomplete")
                if status:
                    raise copies.RemoteMirrorKept(output.strip().removeprefix("refused: ")
                                                  or "the peer mirror check failed")
        except copies.RemoteHostUnreachable as error:
            detail = " ".join(str(error).splitlines()).rstrip(".")
            print(f"Retirement checks are incomplete: {detail}. Run agents retire {identity} again.")
            checked = RetirementResult.PENDING
        except copies.RemoteMirrorKept as error:
            print(f"refused: {error}")
            checked = RetirementResult.REFUSED
        yield checked


def retirement_removes_copies(saved: dict[str, object]) -> bool:
    return saved.get("pane_only") is not True and saved.get("checkout_cleanup_complete") is not True


def retirement_duty_targets(recipients: dict[staff.Duty, staff.StaffId]) -> tuple[str, ...]:
    return tuple(f"{duty}={target}" for duty, target in recipients.items())


def move_unit_retirement_duties(record: staff.StaffSnapshot, row: staff.StaffRow,
                                 recipients: dict[staff.Duty, staff.StaffId]) -> tuple[staff.StaffRow, staff.StaffSnapshot]:
    parent = record.parent_of(row)
    assert parent is not None
    _ = staff.hand_over_retirement_duties(record, row, retirement_duty_targets(recipients))
    completed = retirement_completed_row(row)
    received = tuple(duty for duty, target in recipients.items() if target == parent.id)
    parent = replace(parent, duties=parent.duties + received)
    expected = replace(record, rows=tuple(
        completed if member.id == row.id else parent if member.id == parent.id else member
        for member in record.rows))
    return completed, retirement_staff(completed, expected, before_publish=True, retained=RETIREMENT_DUTIES_MOVED)


def retire_local_unit(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead,
                      record: staff.StaffSnapshot, saved: dict[str, object],
                      kept_work: str = "", run: RetirementRun = RetirementRun.RETIRE,
                      registries: RetirementRegistries = RetirementRegistries.HERE,
                      duty_to: Sequence[str] = (), mark_started: Callable[[], None] | None = None) -> RetirementResult:
    row = unit.staff_member
    pane_only = saved.get("pane_only") is True
    if not pane_only and isinstance(row.worktree, staff.RemovedWorktree) and os.path.lexists(unit.worktree):
        raise RetirementDeferred(f"{unit.worktree}: the recorded worktree was removed")
    if not pane_only and not kept_work:
        if saved:
            unit = replace(unit, production=replace(unit.production, checkout=Path(str(saved["checkout"]))),
                           branch=str(saved["branch"]))
        try:
            checked = retirement_check(unit, settings=settings)
            if checked.refusals:
                print("\n".join(f"refused: {reason}" for reason in checked.refusals))
                return RetirementResult.REFUSED
            kept_work = checked.kept_work
            unit = replace(unit, origin_check=checked.origin_protection or checked.branch.origin)
            if not kept_work and (unit.branch or os.path.lexists(unit.worktree)):
                require_removable_checkout(unit.worktree, unit.production.checkout, unit.branch)
                with build_folders.collector_lease(unit.worktree, wait=False) as available:
                    if not available:
                        raise RetirementDeferred(f"{unit.worktree}: the worktree lock is held")
        except (RetirementKeptWork, ProductionPathsError, git_files.GitFilesError) as error:
            if isinstance(error, ProductionPathsError) and str(error).startswith("cannot read the staff record: "):
                raise RetirementBeforeRemoval(str(error)) from error
            kept_work = str(error)
    pane = retirement_pane_from_journal(row, saved) if saved else retirement_pane(row, record)
    if not pane_only and not kept_work:
        check_retirement_processes(unit, record, pane, settings=settings)
    parent = record.parent_of(row)
    assert parent is not None
    retirement_list_ownership(row.id, parent.id, write=False)
    with check_retirement_registries(
            row.id, registries, copy_cleanup_required=retirement_removes_copies(saved)) as checked_mirrors:
        if checked_mirrors is not RetirementResult.COMPLETE:
            return checked_mirrors
        record = retirement_staff(row, record, before_publish=True)
        recipients = staff.retirement_duty_recipients(record, row, duty_to)
        if run is RetirementRun.CHECK:
            return RetirementResult.COMPLETE
        if mark_started is not None:
            mark_started()
        if recipients:
            completed, record = move_unit_retirement_duties(record, row, recipients)
            unit = replace(unit, staff_member=completed)
        if not saved:
            saved = {
                "session": row.current_session, "worktree": str(unit.worktree),
                "checkout": str(unit.production.checkout), "branch": unit.branch,
                **retirement_pane_facts(pane),
            }
        return retirement_retire(unit, settings=settings, record=record, saved=saved, kept_work=kept_work,
                                 retained=RETIREMENT_DUTIES_MOVED if recipients else "Retirement is incomplete")


def retirement_retire(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead, record: staff.StaffSnapshot,
                      saved: dict[str, object], kept_work: str, retained: str) -> RetirementResult:
    row = unit.staff_member
    parent = record.parent_of(row)
    assert parent is not None
    previous_token = saved.get("cleanup_token")
    token = previous_token if isinstance(previous_token, str) else uuid4().hex
    workers = record.children(row.id, "worker")
    if kept_work:
        saved["kept_work"] = kept_work
    if row.kind == "test_unit":
        try:
            layout = worktrees.worktree_output(unit.worktree)
            if isinstance(layout, worktrees.RecordedWorktreeOutput):
                saved["build_output"] = str(worktrees.checked_output(layout))
        except (ValueError, OSError) as error:
            _ = saved.pop("build_output", None)
            reason = " ".join(str(error).splitlines()).rstrip(".")
            print(f"{row.name}: {reason}. The build output stays.")
    saved.update(cleanup_token=token, merge_branch=unit.production.merge_branch,
                 parent=parent.to_json(), workers=[worker.to_json() for worker in workers])
    save_retirement_completion(unit, saved)
    retirement_move_list_items(row.id, parent.id)
    try:
        staff.remove_unit_for_retirement(row, parent, workers, token)
    except staff.StaffNotFound as error:
        raise retirement_race(row, "The unit changed before retirement", retained) from error
    except RETIREMENT_IO_ERRORS as error:
        reason = str(error)
        if reason.endswith("the unit or its production changed before retirement"):
            raise retirement_race(row, "The unit or its production changed before retirement", retained) from error
        if reason.endswith("the unit's workers changed before retirement"):
            raise retirement_race(row, "The unit's workers changed before retirement", retained) from error
        if reason.endswith("a retirement cleanup receipt already exists"):
            raise retirement_race(row, "The staff record does not confirm retirement", retained) from error
        try:
            current = staff.authority_snapshot()
        except RETIREMENT_IO_ERRORS as authority_error:
            raise RetirementBeforeRemoval(f"{reason}. Cannot read staff authority: {authority_error}") from error
        claim = current.retirement_cleanup.get(row.id)
        if (current.by_id(row.id) is None and isinstance(claim, staff.RetirementCheckoutClaim)
                and claim.token == token):
            report_retirement_cleanup(row, "Staff removal response failed", reason)
            return RetirementResult.PENDING
        raise RetirementBeforeRemoval(reason) from error
    return run_retirement_cleanup(unit, record, saved, token, settings=settings)


def require_retirement_receipt(row: staff.StaffRow, token: str) -> None:
    current = staff.authority_snapshot()
    claim = current.retirement_cleanup.get(row.id)
    location = row.worktree
    if (current.by_id(row.id) is not None or not isinstance(claim, staff.RetirementCheckoutClaim)
            or claim.token != token or isinstance(location, staff.WorktreeUnfilled)
            or location.path.resolve() != claim.path):
        raise retirement_race(row, "The staff record does not confirm retirement",
                              retirement_checkout_retained(location.path) if not isinstance(location, staff.WorktreeUnfilled)
                              else "This attempt removed no branch refs")
    if any(isinstance(member.worktree, staff.PresentWorktree) and unit_retirement.unit_machine_is_local(member.worktree.machine)
           and member.worktree.path.resolve() == claim.path for member in current.rows):
        raise retirement_race(row, "The staff record does not confirm retirement",
                              "Another member holds the checkout. This attempt removed no branch refs")


def report_retirement_deferred(row: staff.StaffRow, reason: str) -> None:
    detail = " ".join(reason.splitlines()).rstrip(".")
    print(f"Retirement is incomplete: {detail}. Run agents retire {row.id} again.")


def report_retirement_before_removal(identity: str, reason: str) -> None:
    detail = " ".join(reason.splitlines()).rstrip(".")
    print(f"Retirement failed: {detail}. Retirement removed nothing. Run agents retire {identity} again.")


def report_retirement_cleanup(row: staff.StaffRow, summary: str, reason: str) -> None:
    report_retirement_journal(row.id, summary, reason)


def report_retirement_journal(identity: staff.StaffId, summary: str, reason: str, *, remote_retry: bool = False) -> None:
    detail = " ".join(reason.splitlines()).rstrip(".")
    if os.path.lexists(retirement_journal_folder() / f"{identity}.json"):
        print(f"{summary}: {detail}. Cleanup journal retained. Run agents retire {identity} again.")
    elif remote_retry:
        print(f"{summary}: {detail}. Run agents retire {identity} again.")
    else:
        print(f"{summary}: {detail}. The cleanup journal is unavailable.")


def run_retirement_cleanup(unit: unit_retirement.RetiringUnit, record: staff.StaffSnapshot, saved: dict[str, object],
                           token: str, *, settings: conf.ConfigRead) -> RetirementResult:
    row = unit.staff_member
    try:
        require_retirement_receipt(row, token)
        groups_delivered = release_retirement_groups(row)
        with staff.supplied_snapshot(record), worker_panes.defer_worker_anomalies():
            result = clean_retired_unit(unit, record, saved, token, settings=settings)
        if result is RetirementResult.COMPLETE:
            if not groups_delivered:
                return RetirementResult.PENDING
            cleanup_retired_test_state((row, *record.children(row.id, "worker")))
            save_retirement_completion(unit, {**saved, "cleanup_complete": True})
        return result
    except RetirementDeferred as error:
        report_retirement_cleanup(row, "Checkout cleanup is incomplete", str(error))
        return RetirementResult.PENDING
    except RETIREMENT_IO_ERRORS as error:
        report_retirement_cleanup(row, "Cleanup is incomplete", str(error))
        return RetirementResult.PENDING


def release_retirement_groups(row: staff.StaffRow) -> bool:
    from scripts.message import send

    try:
        send.release_retired_director_groups(row)
    except RETIREMENT_IO_ERRORS as error:
        report_retirement_cleanup(row, "Saved group delivery is incomplete", str(error))
        return False
    return True


def report_unowned_group(target: str, receipt: str, reason: str, saved: Path, record: staff.StaffSnapshot) -> None:
    from scripts.message import send

    key = f"missing-recipient:owner:director-group:{target}:{receipt}"
    if send.once_accepted(key):
        return
    reader = send.message_notice_holder(record)
    _ = send.queue_reader_notice(reader, record, key, target, "director group scan", reason,
                                 f"Check the saved group in {saved} and restore its delivery route.")
    print(f"director group scan: {target}: {reason}", file=sys.stderr, flush=True)


def release_saved_retirement_groups(identity: staff.StaffId, record: staff.StaffSnapshot) -> int:
    """Retry only the group delivery from a local retirement journal."""
    from scripts.message import send

    try:
        row = retirement_receipt(identity, record)
        if isinstance(row, NoRetirementReceipt) or row.id != identity:
            return report_missing_journal(identity, record)
        if not send.retired_director_groups_pending(identity, str(row.current_session)):
            return 0
        if base_kind(row.kind) == "showrunner":
            saved = read_showrunner_retirement(row)
            host = showrunner_retirement_machine(row)
            receipt = record.retirement_cleanup.get(identity)
            if (not isinstance(saved, (PendingShowrunnerCleanup, CompletedShowrunnerCleanup))
                    or not unit_retirement.unit_machine_is_local(host)
                    or not isinstance(receipt, staff.ShowrunnerRetirementReceipt)
                    or not receipt.matches(saved.members.token, host)):
                raise ValueError("the staff record does not confirm showrunner retirement")
        else:
            token = cleanup_journal(row).get("cleanup_token")
            claim = record.retirement_cleanup.get(identity)
            if (not isinstance(token, str) or _worktree_is_remote(row)
                    or not isinstance(claim, staff.RetirementCheckoutClaim) or not unit_retirement.unit_machine_is_local(claim.machine)):
                raise ValueError("the local retirement journal has no staff receipt")
            require_retirement_receipt(row, token)
        send.release_retired_director_groups(row)
        return 0
    except (RetirementDeferred, RetirementRace) as error:
        raise ValueError(str(error)) from error


def report_unowned_session(session: str, record: staff.StaffSnapshot) -> int:
    key = review_hold.BatchRecipientKey.director(session)
    saved = review_hold.reservation_snapshot(key).saved
    if not saved:
        return 0
    first = saved[0]
    report_unowned_group(f"session:{session}", first.message_id or str(first.sent),
                         "No current director owns this group.", key.state_path, record)
    return 1


def report_missing_journal(identity: staff.StaffId, record: staff.StaffSnapshot) -> int:
    from scripts.message import send

    groups = review_hold.scan_director_batches()
    groups.require_complete()
    pending = 0
    for session in groups.conversations_for(identity, ""):
        pending |= report_unowned_session(session, record)
    mailbox = send.retired_director_mailbox(identity)
    if mailbox:
        target = send.staff_queue_key(identity)
        report_unowned_group(target, mailbox[0][0], "The director's retirement journal is unavailable.",
                             send.queue_path(target), record)
        return 1
    return pending


def retry_waiting_mail() -> int:
    """Do the cargo-courier work first, then scan the director groups. The time limit of the groups starts with their scan."""
    courier_failed = False
    try:
        staff.check_courier_work()
    except Exception as error:
        # A cargo-courier fault must not stop the director groups.
        courier_failed = True
        print(f"cargo-courier scan: {error}", file=sys.stderr, flush=True)
    return scan_director_group_recovery() or int(courier_failed)


def scan_director_group_recovery() -> int:
    from scripts.message import send

    deadline = worker_lifecycle.effective_deadline(time.monotonic() + review_hold.batch_retry_seconds())
    failed = False

    def report(message: str) -> None:
        nonlocal failed
        failed = True
        print(f"director group scan: {message}", file=sys.stderr, flush=True)

    try:
        with send.recipient_release_budget(deadline):
            scan = review_hold.scan_director_batches()
            try:
                scan.require_complete()
            except review_hold.DirectorBatchScanIncomplete as error:
                report(str(error))
            record = staff.authority_snapshot()
        owners: set[staff.StaffId] = set()
        for session, owner in scan.groups.items():
            if isinstance(owner, review_hold.NoDirectorBatchOwner):
                row = record.by_current_session(session)
                if row is not None and row.kind in ("unit", "showrunner"):
                    owners.add(row.id)
                    continue
                try:
                    with send.recipient_release_budget(deadline):
                        if report_unowned_session(session, record):
                            failed = True
                except Exception as error:
                    # One bad notice must not stop the scan for the other directors.
                    report(f"{session}: {error}")
            else:
                owners.add(owner)
        for folder, pattern, prefix in ((retirement_journal_folder(), "*.json", ""),
                                        (send.STATE / "queue", "staff_*.jsonl", "staff_")):
            try:
                for path in review_hold.recovery_files(folder, pattern):
                    identity = staff.StaffId(path.stem.removeprefix(prefix))
                    if record.by_id(identity) is None:
                        owners.add(identity)
            except OSError as error:
                report(f"{folder}: {error}")
    except RETIREMENT_IO_ERRORS as error:
        report(str(error))
        return 1

    def retry(identity: staff.StaffId) -> None:
        nonlocal failed
        try:
            with send.recipient_release_budget(deadline):
                if recover_director_groups(identity, record):
                    failed = True
        except Exception as error:
            report(f"{identity}: {error}")

    jobs: dict[staff.StaffId, Thread] = {}
    for identity in sorted(owners):
        try:
            job = Thread(target=copy_context().run, args=(retry, identity))
            job.start()
            jobs[identity] = job
        except (RuntimeError, OSError) as error:
            report(f"{identity}: {error}")
    for identity, job in jobs.items():
        job.join(max(0.0, deadline - time.monotonic()))
        if job.is_alive():
            report(f"{identity}: the retry is still running at the deadline")
    for job in jobs.values():
        job.join()
    return int(failed)


def recover_director_groups(identity: staff.StaffId, record: staff.StaffSnapshot) -> int:
    from scripts.message import send

    try:
        row = record.by_id(identity)
        if row is not None:
            return _release_live_director(row)
        if identity in record.retirement_cleanup:
            return release_saved_retirement_groups(identity, record)
        journal = unit_retirement.read_retirement_journal(retirement_journal_folder() / f"{identity}.json")
        if isinstance(journal, unit_retirement.NoRetirementJournal):
            return report_missing_journal(identity, record)
        retired = staff.StaffRow.from_json(journal.get("completed_row"))
        if retired.id != identity:
            raise ValueError("the director's retirement journal names another owner")
        if send.retired_director_groups_pending(identity, str(retired.current_session)):
            raise OSError("the staff record does not confirm retirement for the saved groups")
    except RETIREMENT_IO_ERRORS as error:
        print(f"director group for {identity}: {error}", file=sys.stderr, flush=True)
        return 1
    return 0


def clean_retired_unit(unit: unit_retirement.RetiringUnit, record: staff.StaffSnapshot, saved: dict[str, object],
                       token: str, *, settings: conf.ConfigRead) -> RetirementResult:
    row = unit.staff_member
    try:
        pane = retirement_pane_from_journal(row, saved)
    except ValueError as error:
        report_retirement_cleanup(row, "Pane cleanup is unconfirmed", str(error))
        return RetirementResult.PENDING
    if retirement_removes_copies(saved):
        pane_workers, reasons = retirement_stop_members(row, record)
        if reasons:
            report_retirement_cleanup(row, "Session cleanup is incomplete", ". ".join(dict.fromkeys(reasons)))
            return RetirementResult.PENDING
        retirement_release_reservations(unit, settings=settings)
        if saved.get("kept_work"):
            copies.remove_trees(str(row.id))
        else:
            try:
                result = retirement_clear_worktree(unit, settings=settings, record=record, pane_workers=pane_workers,
                                                   pane=pane, cleanup_token=token)
            except RetirementKeptWork as error:
                saved["kept_work"] = str(error)
            else:
                if result is not RetirementResult.COMPLETE:
                    return result
        saved["checkout_cleanup_complete"] = True
        save_retirement_completion(unit, saved)
    else:
        # An earlier run removed the checkout. Its lines can be lost, so name the open reservations again.
        retirement_release_reservations(unit, settings=settings)
    if not retirement_close_idle_shell(pane, row, record, mode=RetirementPaneCleanup.ACTIVE):
        return RetirementResult.PENDING
    unit_config.discard_parked(row.id)
    return RetirementResult.COMPLETE


@contextmanager
def forwarding_lock(identity: staff.StaffId, name: str) -> Generator[bool]:
    """Hold the caller's lock for remote retirement. Tell the caller if it waited."""
    lock = retirement_journal_folder() / f"{identity}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as held:
        waited = held.enter_context(exclusive(lock, wait=False)) is LockResult.BUSY
        if waited:
            print(f"Another retirement of {name} is in progress. This command waits for it.", flush=True)
            # A fresh context excludes any outer lock wait limit.
            _ = Context().run(held.enter_context, exclusive(lock))
        try:
            yield waited
        finally:
            with suppress(OSError):
                lock.unlink(missing_ok=True)


def start_unit_retirement(unit: unit_retirement.RetiringUnit, *, settings: conf.ConfigRead,
                          mark_started: Callable[[], None], record: staff.StaffSnapshot | None = None,
                          duty_to: Sequence[str] = ()) -> int:
    record = staff.snapshot() if record is None else record
    row = unit.staff_member
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise ValueError(f"{row.id}: staff worktree is unfilled")
    location = row.worktree
    local = unit_retirement.unit_machine_is_local(location.machine)
    if isinstance(location, staff.RemovedWorktree):
        _ = staff.retirement_duty_recipients(record, row, duty_to)
        if local:
            if not isinstance(retired_record_retry(row, record), ActiveRetirementJournal):
                return remove_retired_record(unit, location, record, settings=settings).code
        else:
            retry = unit_remote_command("retired-retry", row, record)
            if retry["code"]:
                return retry["code"]
            if not retry.get("active_retry"):
                return remove_retired_record(unit, location, record, settings=settings).code
    if local:
        with retirement_member_locks(row, record):
            current = retirement_staff(row, record)
            production = retirement_production_of(unit.production.name, record=current)
            if production != unit.production or current.parent_of(row) != production.owner:
                raise retirement_race(row, "The production changed before retirement")
            if isinstance(location, staff.RemovedWorktree):
                retry_journal = retired_record_retry(row, current)
                if not isinstance(retry_journal, ActiveRetirementJournal):
                    raise RetirementBeforeRemoval("the active retirement journal is absent")
                saved = retry_journal.facts
            else:
                saved = active_retirement(row, current)
            retirement = retire_local_unit(unit, settings=settings, record=current, saved=saved,
                                           registries=RetirementRegistries.BOTH, duty_to=duty_to, mark_started=mark_started)
            if retirement is not RetirementResult.COMPLETE:
                return retirement.code
    else:
        return retire_forwarded_unit(unit, record, duty_to=duty_to, mark_started=mark_started)
    return retirement_complete(retirement_completed_row(row))


def retirement_completed_row(row: staff.StaffRow) -> staff.StaffRow:
    if staff.retirement_duties(row):
        return staff.without_duties(row)
    return row


def retire_forwarded_unit(unit: unit_retirement.RetiringUnit, record: staff.StaffSnapshot, *,
                          duty_to: Sequence[str], mark_started: Callable[[], None]) -> int:
    row = unit.staff_member
    recipients = staff.retirement_duty_recipients(record, row, duty_to)
    duty_to = retirement_duty_targets(recipients)
    checked = unit_remote_command(RetirementRun.CHECK.value, row, record,
                                  merge_branch=unit.production.merge_branch, duty_to=duty_to)
    if checked["code"] or checked.get("cleanup_pending"):
        return checked["code"]
    journal = unit_retirement.retirement_journal(row)
    with check_retirement_registries(
            row.id, RetirementRegistries.HERE,
            copy_cleanup_required=checked.get("copy_cleanup_required", True)) as checked_mirrors:
        if checked_mirrors is not RetirementResult.COMPLETE:
            return checked_mirrors.code
        return forward_checked_retirement(unit, record, journal, duty_to=duty_to, mark_started=mark_started,
                                          caller_recipients={} if checked.get("host_moves_duties") else recipients)


def forward_checked_retirement(unit: unit_retirement.RetiringUnit, record: staff.StaffSnapshot, journal: Path, *,
                               duty_to: Sequence[str], mark_started: Callable[[], None],
                               caller_recipients: dict[staff.Duty, staff.StaffId]) -> int:
    row = unit.staff_member
    record = retirement_staff(row, record)
    try:
        previous_journal = journal.read_bytes()
    except FileNotFoundError:
        previous_journal = unit_retirement.NoRetirementJournal()
    if caller_recipients:
        mark_started()
        row, record = move_unit_retirement_duties(record, row, caller_recipients)
        duty_to = ()
    completed = retirement_completed_row(row)
    save_retirement_completion(replace(unit, staff_member=completed), {})
    outcome = unit_remote_command(RetirementRun.RETIRE.value, row, record,
                                  merge_branch=unit.production.merge_branch, duty_to=duty_to)
    if error := outcome.get("retirement_reply_error"):
        summary = "Cannot confirm retirement on the worktree host" if outcome["code"] else "Remote cleanup is incomplete"
        report_retirement_cleanup(row, summary, error)
        return outcome["code"]
    if outcome["code"] or outcome.get("cleanup_pending"):
        if not outcome.get("retirement_started") and staff.authority_snapshot().by_id(row.id) is not None:
            restore_forwarding_journal(journal, previous_journal)
        return outcome["code"]
    return retirement_complete(completed)


def restore_forwarding_journal(journal: Path, previous: bytes | unit_retirement.NoRetirementJournal) -> None:
    if isinstance(previous, unit_retirement.NoRetirementJournal):
        journal.unlink(missing_ok=True)
    else:
        write_bytes_atomic(journal, previous)


def save_retirement_completion(unit: unit_retirement.RetiringUnit, saved: dict[str, object]) -> None:
    row = unit.staff_member
    journal = unit_retirement.retirement_journal(row)
    journal.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(journal, json.dumps({
        **saved, "completed_row": row.to_json(), "qualified_name": f"{unit.production.name}/{row.name}",
    }) + "\n")


def finish_forwarded_retirement(identity: staff.StaffId) -> RetirementResult:
    try:
        journal = retirement_journal_folder() / f"{identity}.json"
        saved = unit_retirement.read_retirement_journal(journal)
        if isinstance(saved, unit_retirement.NoRetirementJournal):
            return RetirementResult.COMPLETE
        row = staff.StaffRow.from_json(saved.get("completed_row"))
        if row.id != identity or base_kind(row.kind) != "unit" or isinstance(row.worktree, staff.WorktreeUnfilled):
            raise ValueError(f"{identity}: invalid retirement journal")
        outcome = unit_remote_command("retire-complete", row, staff.StaffSnapshot((row,)))
        if outcome["code"]:
            return RetirementResult.REFUSED
        if outcome.get("cleanup_pending"):
            return RetirementResult.PENDING
        retired_units.record_retirement(row)
        journal.unlink(missing_ok=True)
    except (OSError, ValueError, staff.StaffRefused) as error:
        report_retirement_journal(identity, "Journal cleanup is incomplete", str(error))
        return RetirementResult.PENDING
    return RetirementResult.KEPT if outcome.get("work_kept") else RetirementResult.COMPLETE


def retirement_complete(row: staff.StaffRow) -> int:
    location = row.worktree
    assert not isinstance(location, staff.WorktreeUnfilled)
    if unit_retirement.unit_machine_is_local(location.machine):
        retirement = finish_retirement_on_worktree_host(row)
    else:
        retirement = finish_forwarded_retirement(row.id)
    if retirement is not RetirementResult.COMPLETE:
        return retirement.code
    print(f"{row.name} retired")
    return 0


def cleanup_journal(row: staff.StaffRow) -> dict[str, object]:
    try:
        return unit_retirement.saved_retirement(row)
    except (OSError, ValueError) as error:
        raise RetirementDeferred(str(error)) from error


def finish_retirement_on_worktree_host(row: staff.StaffRow) -> RetirementResult:
    try:
        return finish_retirement_from_journal(row)
    except (RetirementDeferred, *RETIREMENT_IO_ERRORS) as error:
        report_retirement_cleanup(row, "Cleanup is incomplete", str(error))
        return RetirementResult.PENDING


def retirement_journal_problem(identity: staff.StaffId, record: staff.StaffSnapshot) -> str:
    """Check the claimed journal again before reporting missing facts."""
    journal = retirement_journal_folder() / f"{identity}.json"
    try:
        _ = journal.lstat()
    except FileNotFoundError:
        return f"the staff claim for {identity} remains, but the cleanup facts are missing"
    except OSError as error:
        return f"cannot inspect the retirement journal for {identity}: {error}"
    try:
        saved = unit_retirement.read_retirement_journal(journal)
        if isinstance(saved, unit_retirement.NoRetirementJournal):
            return f"cannot open the retirement journal for {identity}"
        if saved.get("completed_row") is None:
            return f"the retirement journal for {identity} has no completed staff row"
        row = staff.StaffRow.from_json(saved["completed_row"])
    except (OSError, ValueError, staff.StaffRefused) as error:
        return f"cannot read the retirement journal for {identity}: {error}"
    if row.id != identity:
        return f"the retirement journal for {identity} has a different staff ID ({row.id})"
    owner_claim = isinstance(record.retirement_cleanup.get(identity), staff.ShowrunnerRetirementReceipt)
    kind = base_kind(row.kind)
    if (owner_claim and kind != "showrunner") or (not owner_claim and kind != "unit"):
        loaded = display_names.runtime_names()
        expected = "the role in the staff claim"
        if isinstance(loaded, display_names.Names):
            expected = loaded.job("showrunner") if owner_claim else loaded.job("unit_director")
        return f"the retirement journal for {identity} contains {row.kind}, expected {expected}"
    if kind == "unit" and isinstance(row.worktree, staff.WorktreeUnfilled):
        return f"the retirement journal for {identity} has no unit worktree"
    if record.by_id(identity) is not None:
        return f"the staff row for {identity} still exists"
    return f"the retirement journal for {identity} is now present. Retry retirement"


def missing_retirement_journal(identity: staff.StaffId, record: staff.StaffSnapshot) -> RetirementResult:
    if identity in record.retirement_cleanup:
        print(f"Cleanup is incomplete: {retirement_journal_problem(identity, record)}.")
        return RetirementResult.PENDING
    return RetirementResult.COMPLETE


def report_kept_folder(folder: Path, reason: str | Exception) -> None:
    detail = reason if isinstance(reason, str) else " ".join(str(reason).splitlines()).rstrip(".")
    print(f"Keeping {folder}. {detail}. It stays.")


def unit_workspace_use(folder: Path, names: tuple[build_folders.PublicationName, ...]) -> str:
    from scripts.agents import staff_folders

    if reason := build_folders.publication_removal_use(names):
        return reason
    resolved = folder.resolve()
    published = staff_folders.authority_published_folders()
    for home in published.homes:
        if home.is_relative_to(folder) or home.resolve().is_relative_to(resolved):
            return "an active staff home uses this folder"
    for checkout in published.retirements:
        if checkout.is_relative_to(folder) or checkout.resolve().is_relative_to(resolved):
            return "an open retirement holds this folder"
    return ""


def hold_retired_output_lock(output: Path, held: ExitStack) -> tuple[frozenset[str], Callable[[], None]]:
    from scripts.lib import build_folder_lock, session_move

    root = build_folders.build_root()
    name = output.name + ".lock"
    try:
        directory = held.enter_context(build_folder_lock.open_folder_parent(output, root, create=False))
        inode = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return frozenset(), lambda: None
    if inode.st_nlink != 1 or not build_folder_lock.is_marked_lock(name, directory, inode):
        return frozenset(), lambda: None

    changed = session_move.UnexpectedEntry("the build folder lock changed")
    descriptor = held.enter_context(build_folder_lock.hold_named_lock(
        output, root, mode=fcntl.LOCK_EX, create=False,
        busy=BlockingIOError("another process holds the build folder lock"), changed=changed))
    if descriptor is None:
        raise changed

    def check_lock() -> None:
        inode = os.fstat(descriptor)
        if not (build_folder_lock.parent_current(output, directory)
                and build_folder_lock.lock_current(output, directory, descriptor)
                and inode.st_nlink == 1
                and build_folder_lock.is_marked_lock(name, directory, inode)):
            raise changed

    return frozenset({name}), check_lock


def remove_test_unit_folders(folders: tuple[Path, ...], *, kind: Literal["output", "workspace"]) -> None:
    from scripts.lib import session_move

    names = build_folders.publication_names(folders)
    with build_folders.hold_publication_names(names), ExitStack() as held:
        allowed: frozenset[str] = frozenset()
        before_remove: Callable[[], None] = lambda: None
        if kind == "output":
            try:
                allowed, before_remove = hold_retired_output_lock(folders[0], held)
            except (BlockingIOError, session_move.UnexpectedEntry) as error:
                report_kept_folder(folders[0], error)
                return
        for folder in folders:
            try:
                reason = (build_folders.staff_home_output_use(folder, build_folders.build_root())
                          if kind == "output" else unit_workspace_use(folder, names))
                if not reason:
                    session_move.remove_retired_folder(
                        folder.parent, folder.name, allowed=allowed if folder == folders[0].parent else frozenset(),
                        before_remove=before_remove)
                    continue
            except session_move.UnexpectedEntry as error:
                reason = error
            report_kept_folder(folder, reason)
            return


def remove_test_unit_output(output: Path) -> None:
    checked = worktrees.checked_output(worktrees.RecordedWorktreeOutput(output.parent.name, output.name, output))
    remove_test_unit_folders((checked, checked.parent), kind="output")


def remove_test_unit_workspace(checkout: Path, unit: str, folder: Path) -> None:
    try:
        managed = build_folders.worktree_path(build_folders.repo_word(checkout), unit, worktrees.UNIT_WORKTREE_NAME).parent
    except (OSError, ValueError) as error:
        report_kept_folder(folder, error)
        return
    # The removal helper refuses a linked parent, and the workspace root can be a link.
    managed = managed.parent.resolve() / managed.name
    if folder.resolve() == managed:
        remove_test_unit_folders((managed,), kind="workspace")


def finish_retirement_from_journal(row: staff.StaffRow) -> RetirementResult:
    saved = cleanup_journal(row)
    if not saved:
        return missing_retirement_journal(row.id, staff.authority_snapshot())
    token = saved.get("cleanup_token")
    if not isinstance(token, str):
        raise RetirementDeferred("the retirement cleanup journal has no staff receipt token")
    parent = staff.StaffRow.from_json(saved.get("parent"))
    raw_workers = saved.get("workers")
    if not isinstance(raw_workers, list) or staff.StaffRow.from_json(saved.get("completed_row")) != row:
        raise RetirementDeferred("the retirement cleanup journal does not match the unit")
    workers = [staff.StaffRow.from_json(raw) for raw in cast(list[object], raw_workers)]
    if (not row.reports_to(parent.id) or base_kind(parent.kind) != "showrunner"
            or any(base_kind(worker.kind) != "worker" or not worker.reports_to(row.id) for worker in workers)):
        raise RetirementDeferred("invalid staff rows in the retirement cleanup journal")
    location = row.worktree
    assert not isinstance(location, staff.WorktreeUnfilled)
    members = staff.StaffSnapshot((row, parent, *workers))
    with retirement_member_locks(row, members):
        saved = cleanup_journal(row)
        if not saved:
            return missing_retirement_journal(row.id, staff.authority_snapshot())
        if saved.get("cleanup_token") != token:
            raise RetirementDeferred("the retirement journal changed before cleanup")
        if saved.get("cleanup_complete") is not True:
            current = staff.authority_snapshot()
            if current.retirement_cleanup.get(row.id) == token:
                staff.remove_unit_for_retirement(row, parent, workers, token)
            checkout = Path(str(saved["checkout"]))
            merge_branch = saved.get("merge_branch")
            if not checkout.is_absolute() or not isinstance(merge_branch, str) or not merge_branch:
                raise RetirementDeferred("the retirement journal has no production checkout or merge branch")
            known = {member.id for member in members.rows}
            record = staff.StaffSnapshot((*members.rows, *(member for member in current.rows if member.id not in known)))
            production = Production(Path(), parent.name, merge_branch, checkout, Path(), ZoneInfo("UTC"), parent)
            unit = unit_retirement.RetiringUnit(production, row.name, location.path, str(saved["branch"]), row)
            settings = conf.read("production")
            result = run_retirement_cleanup(unit, record, saved, token, settings=settings)
            if result is not RetirementResult.COMPLETE:
                return result
        elif row.id in staff.authority_snapshot().retirement_cleanup and not release_retirement_groups(row):
            return RetirementResult.PENDING
        try:
            staff.finish_unit_retirement(row.id, token)
        except (OSError, staff.StaffRefused) as error:
            report_retirement_cleanup(row, "Journal cleanup is incomplete", str(error))
            return RetirementResult.PENDING
    try:
        if row.kind == "test_unit" and not saved.get("kept_work"):
            if "build_output" in saved:
                remove_test_unit_output(Path(str(saved["build_output"])))
            remove_test_unit_workspace(Path(str(saved["checkout"])), row.name, location.path.parent)
        retired_units.record_retirement(row)
        unit_retirement.retirement_journal(row).unlink(missing_ok=True)
    except (OSError, ValueError, staff.StaffRefused) as error:
        report_retirement_cleanup(row, "Journal cleanup is incomplete", str(error))
        return RetirementResult.PENDING
    if isinstance(reason := saved.get("kept_work"), str) and reason:
        detail = " ".join(reason.splitlines()).rstrip(".")
        print(f"Retirement kept {location.path} and its branch refs: {detail}.")
        return RetirementResult.KEPT
    return RetirementResult.COMPLETE


@dataclass(frozen=True)
class NoRetirementReceipt:
    """No local journal matches the retirement reference."""


def retirement_receipt(reference: str, record: staff.StaffSnapshot, *,
                       kind: Literal["unit", "showrunner", "either"] = "either") -> staff.StaffRow | NoRetirementReceipt:
    matches: list[staff.StaffRow] = []
    for journal in retirement_journal_folder().glob("*.json"):
        saved = retirement_json(journal)
        raw = saved.get("completed_row")
        if raw is None:
            continue
        try:
            row = staff.StaffRow.from_json(raw)
        except (ValueError, staff.StaffUnreadable) as error:
            if reference in (journal.stem, saved.get("qualified_name")):
                raise RetirementDeferred(f"cannot read the saved staff row for {journal.stem}: {error}") from error
            continue
        role = base_kind(row.kind)
        if role not in ("unit", "showrunner") or (kind != "either" and role != kind):
            continue
        if role == "unit" and isinstance(row.worktree, staff.WorktreeUnfilled):
            continue
        parent = record.parent_of(row)
        qualified = f"{parent.name}/{row.name}" if role == "unit" and parent is not None else saved.get("qualified_name")
        if (journal == unit_retirement.retirement_journal(row)
                and record.by_id(row.id) is None and reference in (row.id, row.name, row.current_session, qualified)):
            matches.append(row)
    if len(matches) > 1:
        raise RetirementDeferred(f"{reference}: several retirement receipts match. Use a staff id")
    return matches[0] if matches else NoRetirementReceipt()


@dataclass(frozen=True)
class ForwardedShowrunnerRetirement:
    owner: staff.StaffRow


@dataclass(frozen=True)
class ShowrunnerCleanupMembers:
    owner: staff.StaffRow
    token: str
    workers: tuple[staff.StaffRow, ...]


@dataclass(frozen=True)
class PendingShowrunnerCleanup:
    members: ShowrunnerCleanupMembers
    terminals: tuple[ShowrunnerTerminalCleanup, ...]


@dataclass(frozen=True)
class CompletedShowrunnerCleanup:
    members: ShowrunnerCleanupMembers


type ShowrunnerRetirementJournal = ForwardedShowrunnerRetirement | PendingShowrunnerCleanup | CompletedShowrunnerCleanup


def read_showrunner_retirement(row: staff.StaffRow) -> ShowrunnerRetirementJournal | unit_retirement.NoRetirementJournal:
    saved = unit_retirement.read_retirement_journal(unit_retirement.retirement_journal(row))
    if isinstance(saved, unit_retirement.NoRetirementJournal):
        return saved
    if saved.get("completed_row") != row.to_json():
        raise ValueError("the cleanup journal does not match the showrunner")
    if saved.keys() == {"completed_row"}:
        return ForwardedShowrunnerRetirement(row)
    token = saved.get("cleanup_token")
    raw_workers = saved.get("workers")
    complete = saved.get("cleanup_complete", False)
    if (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
            or not isinstance(raw_workers, list) or type(complete) is not bool):
        raise ValueError("invalid showrunner cleanup journal")
    workers: list[staff.StaffRow] = []
    for raw in cast(list[object], raw_workers):
        if not isinstance(raw, dict):
            raise ValueError("invalid showrunner worker cleanup facts")
        worker_facts = cast(dict[str, object], raw)
        worker = staff.StaffRow.from_json(worker_facts.get("row"))
        if base_kind(worker.kind) != "worker" or not worker.reports_to(row.id):
            raise ValueError("the cleanup journal names another showrunner's worker")
        workers.append(worker)
    members = ShowrunnerCleanupMembers(row, token, tuple(workers))
    if complete:
        return CompletedShowrunnerCleanup(members)
    raw_panes = saved.get("panes")
    if not isinstance(raw_panes, list):
        raise ValueError("the showrunner cleanup journal has no saved terminals")
    member_ids = {member.id for member in (row, *workers)}
    terminals = tuple(showrunner_terminal_from_journal(raw, member_ids) for raw in cast(list[object], raw_panes))
    if len({(target.place.session, target.terminal) for target in terminals}) != len(terminals):
        raise ValueError("the cleanup journal names the same terminal twice")
    return PendingShowrunnerCleanup(members, terminals)


def showrunner_terminal_from_journal(raw: object, members: set[staff.StaffId]) -> ShowrunnerTerminalCleanup:
    if not isinstance(raw, dict):
        raise ValueError("invalid showrunner terminal cleanup facts")
    facts = cast(dict[str, object], raw)
    member = staff.StaffId(pane_reader.json_text(facts.get("staff_id"), "cleanup staff ID"))
    session = pane_reader.json_text(facts.get("pane_session"), "cleanup pane session")
    pane = pane_reader.json_text(facts.get("pane_id"), "cleanup pane ID")
    terminal = pane_reader.json_text(facts.get("pane_terminal"), "cleanup terminal ID")
    pid, start = facts.get("shell_pid"), facts.get("shell_start")
    if member not in members or not session or not pane or not terminal:
        raise ValueError("invalid showrunner terminal identity in the cleanup journal")
    if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start:
        raise ValueError(f"{session}:{pane}: the cleanup journal has no saved shell identity")
    publication = facts.get("publication")
    original = (NoRetirementPublication() if publication is None
                else retirement_publication_from_journal(publication, pane))
    agent_pid, agent_start = facts.get("agent_pid"), facts.get("agent_start")
    if agent_pid is None and agent_start is None:
        agent = UnprovedRetirementAgent()
    elif type(agent_pid) is int and agent_pid > 0 and isinstance(agent_start, str) and agent_start:
        agent = RetirementAgentProcess(agent_pid, agent_start)
    else:
        raise ValueError(f"{session}:{pane}: invalid saved agent identity")
    raw_stop_publications = facts.get("stop_publications", [])
    if not isinstance(raw_stop_publications, list):
        raise ValueError(f"{session}:{pane}: invalid saved stop publications")
    stop_publications = tuple(retirement_publication_from_journal(entry, pane)
                              for entry in cast(list[object], raw_stop_publications))
    if stop_publications and (isinstance(agent, UnprovedRetirementAgent) or any(
            not entry.get("retirement_write_id") or entry.get("pid") != agent.pid or entry.get("proc_start") != agent.start
            for entry in stop_publications)):
        raise ValueError(f"{session}:{pane}: saved stop publication has a different agent")
    return ShowrunnerTerminalCleanup(member, herdr.HerdrPlace(session, pane), terminal,
                                     RetirementShell(pid, start), original, agent, stop_publications)


def retirement_publication_from_journal(raw: object, pane: str) -> pane_launch.PaneLaunch:
    if not isinstance(raw, dict) or cast(dict[str, object], raw).get("pane_id") != pane:
        raise ValueError(f"{pane}: invalid saved pane publication")
    return cast(pane_launch.PaneLaunch, cast(object, raw))


def save_showrunner_retirement(saved: ShowrunnerRetirementJournal) -> None:
    if isinstance(saved, ForwardedShowrunnerRetirement):
        row = saved.owner
        facts: dict[str, object] = {}
    else:
        members = saved.members
        row = members.owner
        facts = {"cleanup_token": members.token,
                 "cleanup_complete": isinstance(saved, CompletedShowrunnerCleanup),
                 "workers": [{"row": worker.to_json()} for worker in members.workers]}
        if isinstance(saved, PendingShowrunnerCleanup):
            facts["panes"] = [
                {"staff_id": target.member, "pane_session": target.place.session, "pane_id": target.place.pane,
                 "pane_terminal": target.terminal, "shell_pid": target.shell.pid, "shell_start": target.shell.start,
                 "publication": None if isinstance(target.publication, NoRetirementPublication) else target.publication,
                 "stop_publications": target.stop_publications,
                 **({"agent_pid": target.agent.pid, "agent_start": target.agent.start}
                    if isinstance(target.agent, RetirementAgentProcess) else {})}
                for target in saved.terminals]
    journal = unit_retirement.retirement_journal(row)
    journal.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(journal, json.dumps({**facts, "completed_row": row.to_json()}) + "\n")


def remove_showrunner_retired_units(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    retired = [(member, member.worktree) for member in record.find(kind="unit", parent=row.id)
               if isinstance(member.worktree, staff.RemovedWorktree)]
    for identity, receipt in record.retirement_cleanup.items():
        if isinstance(receipt, staff.RetiredUnitCopyCleanup) and receipt.parent == row.id:
            if resume_retired_copy_cleanup(identity, receipt) is not RetirementResult.COMPLETE:
                print(f"{row.name}: cannot complete cleanup for retired unit {identity}.")
                return False
            report_missing_retirement_record(identity)
    if not retired:
        return True
    settings = conf.read("production")
    for member, location in retired:
        try:
            unit = retirement_find_unit(row.name, str(member.id), record=record)
            if remove_retired_record(unit, location, record, settings=settings) is RetirementResult.COMPLETE:
                continue
        except (RetirementRace, RetirementRefused, RetirementBeforeRemoval, RetirementDeferred, staff.StaffNotFound,
                *RETIREMENT_IO_ERRORS) as error:
            print(f"{row.name}: cannot remove retired unit {member.name} ({member.id}). {error}")
            return False
        print(f"{row.name}: cannot remove retired unit {member.name} ({member.id}).")
        return False
    return True


def showrunner_retirement_machine(row: staff.StaffRow) -> str:
    machine = stop_resume.member_machine(row)
    if not machine:
        raise ValueError(f"{row.name}: the showrunner's session machine is unknown")
    return machine


def retire_showrunner_here(row: staff.StaffRow, *, duty_to: Sequence[str] = ()) -> int:
    machine = showrunner_retirement_machine(row)
    if not unit_retirement.unit_machine_is_local(machine):
        raise ValueError(f"{row.name}: the showrunner belongs to {machine}")
    with staff.slot_operation(row.id, row.name):
        authority = staff.authority_snapshot()
        current = authority.by_id(row.id)
        if current is not None:
            if current.to_json() != row.to_json():
                raise staff.StaffRefused(f"{row.name}: the showrunner changed before retirement")
            staff.require_showrunner_retirable(row, authority.rows)
            if staff.hand_over_retirement_duties(authority, row, duty_to):
                row = staff.without_duties(row)
                authority = staff.authority_snapshot()
            workers = authority.children(row.id, "worker")
            record = authority
            with retirement_member_locks(row, record):
                terminals = retiring_showrunner_terminals(row, workers, record)
                if not remove_showrunner_retired_units(row, record):
                    return 1
                members = ShowrunnerCleanupMembers(row, uuid4().hex, tuple(workers))
                saved = PendingShowrunnerCleanup(members, terminals)
                save_showrunner_retirement(saved)
                staff.remove_showrunner_for_retirement(row, workers, members.token)
                if not finish_showrunner_retirement(saved, record):
                    return 1
        else:
            saved = read_showrunner_retirement(row)
            if isinstance(saved, unit_retirement.NoRetirementJournal):
                return int(missing_retirement_journal(row.id, authority) is RetirementResult.PENDING)
            if isinstance(saved, ForwardedShowrunnerRetirement):
                raise ValueError("the session host has no showrunner cleanup facts")
            workers = saved.members.workers
            member_ids = {row.id, *(worker.id for worker in workers)}
            record = staff.StaffSnapshot((row, *workers, *(member for member in authority.rows if member.id not in member_ids)))
            with retirement_member_locks(row, record):
                if not finish_showrunner_retirement(saved, record):
                    return 1
    print(f"{row.name} retired")
    return 0


def prove_showrunner_stop_publication(target: ShowrunnerTerminalCleanup, member: staff.StaffRow,
                                      action: pane_launch.StopPublicationAction, entry: pane_launch.PaneLaunch,
                                      record: staff.StaffSnapshot) -> bool:
    agent = target.agent
    if (isinstance(agent, UnprovedRetirementAgent) or entry.get("pid") != agent.pid
            or entry.get("proc_start") != agent.start
            or pane_launch.launch_reference(entry, record) != pane_launch.StaffLaunchReference(member.id)):
        return False
    try:
        client = herdr.Herdr(target.place.session)
        address = target.place.pane
        pane = client.pane_row(address)
        if isinstance(pane, pane_reader.NoPane) or pane.get("terminal_id") != target.terminal:
            return False
        info = showrunner_pane_info(client, address)
        if showrunner_shell(info) != target.shell:
            return False
        if action is pane_launch.StopPublicationAction.SEED:
            foreground = herdr.foreground_pane_conversation(info, pane)
            started = process_start.process_start(agent.pid)
            if (not isinstance(foreground, pane_launch.ProvedPaneConversation)
                    or (foreground.identity, foreground.pid) != (member.current_session, agent.pid)
                    or not isinstance(started, process_start.Started) or started.start != agent.start):
                return False
        current = client.pane_row(address)
        return not isinstance(current, pane_reader.NoPane) and current.get("terminal_id") == target.terminal
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
        return False


def stop_showrunner_members(saved: PendingShowrunnerCleanup, record: staff.StaffSnapshot
                            ) -> tuple[PendingShowrunnerCleanup, list[str]]:
    pending = saved
    indices = {(target.place.session, target.place.pane): index for index, target in enumerate(saved.terminals)}

    def capture(path: Path, edit: pane_launch.StopPublicationEdit,
                previous: pane_launch.PaneLaunch | pane_launch.UnpublishedStopPane,
                entry: pane_launch.PaneLaunch) -> bool:
        nonlocal pending
        index = indices.get((path.stem, edit.pane))
        if index is None:
            return False
        target = pending.terminals[index]
        member = record.by_id(target.member)
        if member is None:
            return False
        if isinstance(previous, pane_launch.UnpublishedStopPane):
            if not isinstance(target.publication, NoRetirementPublication):
                return False
        elif not target.accepts_publication(previous):
            return False
        if not prove_showrunner_stop_publication(target, member, edit.action, entry, record):
            return False
        # Save the new value while the pane publication lock is held.
        # Keep the previous values for a failure before publication.
        updated = replace(target, stop_publications=(*target.stop_publications, entry))
        journal = replace(pending, terminals=(*pending.terminals[:index], updated, *pending.terminals[index + 1:]))
        save_showrunner_retirement(journal)
        pending = journal
        return True

    with pane_launch.capture_stop_publications(capture):
        _, reasons = retirement_stop_members(saved.members.owner, record)
    return pending, reasons


def finish_showrunner_retirement(saved: PendingShowrunnerCleanup | CompletedShowrunnerCleanup,
                                 record: staff.StaffSnapshot) -> bool:
    members = saved.members
    row = members.owner
    authority = staff.authority_snapshot()
    receipt = authority.retirement_cleanup.get(row.id)
    confirmed = isinstance(receipt, staff.ShowrunnerRetirementReceipt) and receipt.matches(
        members.token, showrunner_retirement_machine(row))
    if authority.by_id(row.id) is not None or (
            not confirmed and not (isinstance(saved, CompletedShowrunnerCleanup) and receipt is None)):
        raise ValueError("the staff record does not confirm showrunner retirement")
    if isinstance(receipt, staff.ShowrunnerRetirementReceipt) and (
            (row.kind == "test_showrunner") != bool(receipt.test_names)
            or (receipt.test_names and row.name not in receipt.test_names)):
        raise ValueError("the showrunner kind or name does not match the retirement receipt")
    groups_delivered = receipt is None or release_retirement_groups(row)
    if isinstance(saved, PendingShowrunnerCleanup):
        with staff.supplied_snapshot(record), worker_panes.defer_worker_anomalies():
            pending, reasons = stop_showrunner_members(saved, record)
            if reasons:
                report_retirement_cleanup(row, "Session cleanup is incomplete", ". ".join(dict.fromkeys(reasons)))
                return False
            if not close_showrunner_terminals(row, pending.terminals):
                return False
        save_showrunner_retirement(CompletedShowrunnerCleanup(members))
    if not groups_delivered:
        return False
    cleanup_retired_test_state((row, *members.workers))
    _ = shutdown_failures.forget([member.current_session for member in (row, *members.workers)])
    restart_members = [row.id, *(worker.id for worker in members.workers)]
    if not staff.is_owner():
        shutdown_record.forget([str(member) for member in restart_members])
    notifier = SCRIPTS / "message/notifier.sh"
    timer = showrunners.timer_name(row.id, record)
    removed = unit_retirement.retirement_run([str(notifier), "remove", timer])
    if removed.returncode:
        raise ValueError(f"cannot remove update timer {timer}: {unit_retirement.retirement_failure(removed)}")
    if row.kind == "test_showrunner":
        from scripts.lib import session_move, showrunner_state

        identity = staff.native_id(row.id)
        if authority.completeness is not staff.StaffCompleteness.COMPLETE or not unit_retirement.unit_machine_is_local(
                showrunner_retirement_machine(row)):
            raise ValueError("cannot verify the test showrunner retirement on this machine")

        def require_receipt() -> None:
            if not confirmed:
                raise ValueError("the test showrunner state has no retirement receipt")

        session_move.remove_retired_folder(showrunner_state.state_root(), identity, allowed=None, before_remove=require_receipt)
    staff.finish_unit_retirement(row.id, members.token, restart_members=restart_members)
    if row.id in staff.authority_snapshot().retirement_cleanup:
        raise ValueError("the showrunner cleanup receipt remains")
    unit_retirement.retirement_journal(row).unlink(missing_ok=True)
    return True


def retire_showrunner(row: staff.StaffRow, *, duty_to: Sequence[str] = ()) -> int:
    try:
        record = staff.authority_snapshot()
        if record.by_id(row.id) is not None:
            staff.require_showrunner_retirable(row, record.rows)
        machine = showrunner_retirement_machine(row)
        if unit_retirement.unit_machine_is_local(machine):
            return retire_showrunner_here(row, duty_to=duty_to)
        require_showrunner_retirement_route(machine)
        with staff.slot_operation(row.id, row.name):
            if staff.hand_over_retirement_duties(record, row, duty_to):
                row = staff.without_duties(row)
            save_showrunner_retirement(ForwardedShowrunnerRetirement(row))
            code = request_remote_showrunner_retirement(row.id, machine, ["_retire-showrunner"],
                                                        stdin=json.dumps(row.to_json()))
            if not code:
                unit_retirement.retirement_journal(row).unlink(missing_ok=True)
            return code
    except (RetirementDeferred, staff.StaffNotFound, *RETIREMENT_IO_ERRORS) as error:
        if os.path.lexists(unit_retirement.retirement_journal(row)):
            report_retirement_cleanup(row, "Retirement is incomplete", str(error))
        else:
            report_retirement_before_removal(row.id, str(error))
        return 1


def require_showrunner_retirement_route(machine: str) -> None:
    route = remote.machine_alias(machine)
    if isinstance(route, remote.MachineNameRefused):
        raise ValueError(route.reason)
    if route.alias != other_machine():
        raise ValueError(f"no retirement route to {machine}")


def request_remote_showrunner_retirement(identity: staff.StaffId, machine: str, arguments: list[str],
                                         *, stdin: str = "") -> int:
    code, output = run_remote(arguments, stdin=stdin, limit=remote.WhileLinkAlive(kind="while link alive"))
    if output:
        print(output)
    if code == 255:
        raise ValueError(f"cannot confirm retirement on {machine}")
    if not code and identity in staff.authority_snapshot().retirement_cleanup:
        raise ValueError("the showrunner cleanup receipt remains")
    return code


def retry_showrunner_retirement_here(identity: staff.StaffId) -> int:
    record = staff.authority_snapshot()
    if record.by_id(identity) is not None:
        raise ValueError("the showrunner staff row still exists")
    receipt = record.retirement_cleanup.get(identity)
    if isinstance(receipt, staff.ShowrunnerRetirementReceipt) and not unit_retirement.unit_machine_is_local(receipt.machine):
        raise ValueError(f"the showrunner cleanup belongs to {receipt.machine}")
    completed = retirement_receipt(identity, record, kind="showrunner")
    if isinstance(completed, NoRetirementReceipt):
        return int(missing_retirement_journal(identity, record) is RetirementResult.PENDING)
    return retire_showrunner_here(completed)


def retirement_showrunner_command(arguments: list[str]) -> int:
    try:
        if arguments:
            return retry_showrunner_retirement_here(staff.native_id(arguments[0]))
        row = staff.StaffRow.from_json(cast(object, json.load(sys.stdin)))
        if base_kind(row.kind) != "showrunner":
            raise ValueError("the retirement request requires a showrunner")
        return retire_showrunner_here(row)
    except (RetirementDeferred, staff.StaffNotFound, *RETIREMENT_IO_ERRORS) as error:
        print(f"Retire showrunner: {error}")
        return 1


def remove_retired_record(unit: unit_retirement.RetiringUnit, location: staff.RemovedWorktree, record: staff.StaffSnapshot,
                          *, settings: conf.ConfigRead) -> RetirementResult:
    row = unit.staff_member
    if not isinstance(location.branch, staff.ParkedBranch):
        raise RetirementRefused(f"{unit.name}: the retired record has no branch")
    local = unit_retirement.unit_machine_is_local(location.machine)
    with ExitStack() as publication:
        saved = unit_retirement.NoRetirementJournal()
        if local:
            _ = publication.enter_context(build_folders.hold_checkout_publication(location.path))
            check_retired_checkout(location)
            saved = read_legacy_retirement_journal(row, location)
            if isinstance(saved, LegacyRetirementJournal) and not complete_legacy_retirement(row, record, saved):
                return RetirementResult.REFUSED

        run = partial(unit_retirement.retirement_git, unit, settings=settings)
        tips = merged_branch.read_tips(run, unit.branch)
        branch = unit.production.merge_branch
        # A peer can have the only copy of the unit branch. Send both targets in one request.
        heads = merged_branch.AdvertisedHeads() if not local else None
        proof = merged_branch.RetirementTargets(merged_branch.main_proof_git(run), heads=heads)
        targets = (merged_branch.read_tips(proof.run, branch, heads=heads)
                   if tips.commits() or not local else merged_branch.BranchTips())
        merge_tips = tuple(dict.fromkeys(tip for _, tip in targets.commits()))
        if heads:
            main = heads.known_tip("refs/heads/main", "origin")
            if main and main not in merge_tips:
                merge_tips += (main,)
        peer = (unit_remote_command("retired-check", row, record, merge_tips=merge_tips) if not local else None)
        refused = retired_branch_refusals(unit, tips, targets, settings=settings, proof=proof)
        if refused:
            print("\n".join(f"refused: {reason}" for reason in refused))
        if refused or (peer is not None and peer["code"]):
            return RetirementResult.REFUSED
        origin = staff.RetiredUnitOrigin(local_machine(), unit.production.checkout,
                                        tips.origin.commit if isinstance(tips.origin, merged_branch.PresentTip)
                                        else staff.OriginBranchAbsent())
        retired_units.record_legacy_retirement(row)
        if peer is not None and peer.get("publication_required"):
            outcome = unit_remote_command("retired-remove", row, record, origin=origin, merge_tips=merge_tips)
            if outcome["code"]:
                return RetirementResult.REFUSED
            removal = staff.read_retired_unit_removal(row.id, outcome.get("retirement_removal"))
        else:
            removal = staff.remove_retired_unit(row, origin)
        if isinstance(removal, staff.RetiredUnitRemovalRefused):
            match removal.reason:
                case staff.RetiredUnitRemovalFailure.MEMBERS_CHANGED:
                    raise retirement_race(row, "The unit changed before retirement")
                case staff.RetiredUnitRemovalFailure.MEMBER_BUSY:
                    report_retirement_deferred(row, removal.detail)
                    return RetirementResult.PENDING
                case staff.RetiredUnitRemovalFailure.CHECK_FAILED:
                    raise staff.StaffRefused(removal.detail)
                case staff.RetiredUnitRemovalFailure.WRITE_UNCONFIRMED:
                    print(f"{unit.name}: {removal.detail}. Run agents retire {row.id} again.")
                    return RetirementResult.REFUSED
        if not local:
            _ = unit_remote_command("retired-forget-journal", row, record)
        elif isinstance(saved, LegacyRetirementJournal):
            _ = forget_retirement_journal(row.id, row.name)
    if isinstance(removal, staff.RetiredUnitRemoved):
        print(f"{unit.name}: retired record removed")
        result = resume_retired_copy_cleanup(row.id, removal.cleanup)
        cleanup_without_retirement_journal((row, *record.children(row.id, "worker")))
        return result
    print(f"{unit.name}: staff record is absent")
    return RetirementResult.COMPLETE


@dataclass(frozen=True)
class AbsentStaffRecord:
    identity: staff.StaffId


def named_staff_unit(name: str, record: staff.StaffSnapshot) -> staff.StaffRow | AbsentStaffRecord:
    matches = [member for member in record.rows if base_kind(member.kind) == "unit" and member.name == name]
    row = (record.by_member_reference(name)
           or (matches[0] if len(matches) == 1 else record.by_path(name)))
    if row is None and record.by_id(staff.StaffId(name)) is None:
        try:
            return AbsentStaffRecord(staff.native_id(name))
        except staff.StaffRefused:
            pass
    if row is None or base_kind(row.kind) != "unit":
        raise ValueError(f"{name}: no unique unit staff row")
    return row


def unit_production_name(row: staff.StaffRow, record: staff.StaffSnapshot) -> str:
    parent = record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
    if parent is None:
        raise ValueError(f"{row.name}: no showrunner staff row")
    return parent.name


def retirement_completion_for_reference(name: str, record: staff.StaffSnapshot) -> int | None:
    identity = staff.StaffId(name)
    receipt = record.retirement_cleanup.get(identity)
    if isinstance(receipt, staff.RetiredUnitCopyCleanup):
        result = resume_retired_copy_cleanup(identity, receipt)
        if result is RetirementResult.COMPLETE:
            report_missing_retirement_record(identity)
            print(f"{identity}: copy cleanup complete. The staff record is absent.")
        return result.code
    if isinstance(receipt, staff.ShowrunnerRetirementReceipt):
        try:
            if unit_retirement.unit_machine_is_local(receipt.machine):
                return retry_showrunner_retirement_here(identity)
            require_showrunner_retirement_route(receipt.machine)
            code = request_remote_showrunner_retirement(identity, receipt.machine, ["_retire-showrunner", identity])
            if not code:
                (retirement_journal_folder() / f"{identity}.json").unlink(missing_ok=True)
            return code
        except (RetirementDeferred, staff.StaffNotFound, *RETIREMENT_IO_ERRORS) as error:
            print(f"{identity}: showrunner cleanup is incomplete. {error}")
            print(f"Run agents retire {identity} again.")
            return 1
    if isinstance(receipt, staff.RetirementCheckoutClaim) and not unit_retirement.unit_machine_is_local(receipt.machine):
        status, output = run_remote(["_retired-retry-journal", identity], limit=remote.WhileLinkAlive(kind="while link alive"))
        if status == 0:
            if output:
                print(output, end="" if output.endswith("\n") else "\n")
            try:
                current = staff.authority_snapshot()
            except RETIREMENT_IO_ERRORS as error:
                report_retirement_journal(identity, "Remote cleanup is incomplete", str(error), remote_retry=True)
                return 0
            claim_gone = identity not in current.retirement_cleanup
            if claim_gone and current.by_id(identity) is None:
                completion = StringIO()
                try:
                    with redirect_stdout(completion):
                        return finish_forwarded_retirement(identity).code
                finally:
                    # The host can report the same facts to both requests.
                    reported = set(output.splitlines())
                    for line in completion.getvalue().splitlines():
                        if line not in reported:
                            print(line)
            if claim_gone or output:
                return 0
        result = complete_from_retirement_receipt(name, record)
        if isinstance(result, int):
            return result
        if status not in (0, 1):
            reason = output or f"Cannot read the cleanup result from {receipt.machine}"
            report_retirement_journal(identity, "Remote cleanup is incomplete", reason, remote_retry=True)
            return 0
        if output:
            print(output, end="" if output.endswith("\n") else "\n")
        return status
    result = complete_from_retirement_receipt(name, record)
    if isinstance(result, int):
        return result
    if receipt is not None:
        return missing_retirement_journal(identity, record).code
    return None


def complete_from_retirement_receipt(name: str, record: staff.StaffSnapshot) -> int | NoRetirementReceipt:
    try:
        completed = retirement_receipt(name, record)
    except RetirementDeferred as error:
        reason = " ".join(str(error).splitlines()).rstrip(".")
        print(f"Cleanup is incomplete: {reason}.")
        return 0
    if isinstance(completed, NoRetirementReceipt):
        return completed
    if base_kind(completed.kind) == "showrunner":
        return retire_showrunner(completed)
    return retirement_complete(completed)


def complete_already_retired_unit(identity: staff.StaffId, name: str, record: staff.StaffSnapshot) -> int:
    print(f"{name} is already retired.")
    try:
        _ = retirement_completion_for_reference(identity, record)
    except RetirementRace as error:
        print(error)
    except RETIREMENT_IO_ERRORS as error:
        report_retirement_journal(identity, "Cleanup is incomplete", str(error), remote_retry=True)
    return 0


def complete_missing_unit(name: str, record: staff.StaffSnapshot) -> int | None:
    identity = staff.StaffId(name)
    receipt = record.retirement_cleanup.get(identity)
    if isinstance(receipt, staff.RetirementCheckoutClaim) and not unit_retirement.unit_machine_is_local(receipt.machine):
        try:
            with forwarding_lock(identity, name) as waited:
                if waited:
                    return complete_already_retired_unit(identity, name, staff.authority_snapshot())
                return retirement_completion_for_reference(name, record)
        except RETIREMENT_IO_ERRORS as error:
            report_retirement_journal(identity, "Cleanup is incomplete", str(error), remote_retry=True)
            return 0
    return retirement_completion_for_reference(name, record)


def retire_named_unit(name: str, *, duty_to: Sequence[str] = ()) -> int:
    def apply() -> int:
        try:
            try:
                settings = conf.read("production")
                record = staff.snapshot()
            except RETIREMENT_IO_ERRORS as error:
                report_retirement_before_removal(name, str(error))
                return 1
            try:
                row = named_staff_unit(name, record)
            except ValueError:
                if any(name in (member.name, member.id, member.current_session) for member in record.all_rows):
                    raise
                completed = complete_missing_unit(name, record)
                if isinstance(completed, int):
                    return completed
                raise
            if isinstance(row, AbsentStaffRecord):
                completed = complete_missing_unit(name, record)
                if isinstance(completed, int):
                    return completed
                identity = row.identity
                if forget_retirement_journal(identity, identity):
                    print(f"{identity}: retirement journal removed")
                else:
                    status, output = run_remote(["_retired-retry-journal", identity])
                    if output:
                        print(output)
                    elif status:
                        print(f"anomaly: {identity}: cannot check the retirement journal on {other_machine()}")
                print(f"{identity}: staff record is absent")
                return 0
            started = False

            def mark_started() -> None:
                nonlocal started
                started = True

            try:
                with ExitStack() as held:
                    if _worktree_is_remote(row):
                        _ = held.enter_context(forwarding_lock(row.id, row.name))
                        record = staff.authority_snapshot()
                        current = record.by_id(row.id)
                        if current is None:
                            return complete_already_retired_unit(row.id, row.name, record)
                        row = current
                    unit = retirement_find_unit(unit_production_name(row, record), str(row.id), record=record)
                    return start_unit_retirement(unit, settings=settings, record=record, duty_to=duty_to,
                                                 mark_started=mark_started)
            except RetirementDeferred as error:
                report_retirement_deferred(row, str(error))
                return 0
            except (RetirementBeforeRemoval, *RETIREMENT_IO_ERRORS) as error:
                if started:
                    report_retirement_deferred(row, str(error))
                    return 1
                if isinstance(row.worktree, staff.RemovedWorktree) and isinstance(error, staff.StaffRefused):
                    raise
                report_retirement_before_removal(row.id, str(error))
                return 1
        except RetirementRace as error:
            print(error)
            return 1
        except (RetirementRefused, Refusal, ValueError, OSError, admission_records.CopyError, conf.Unusable,
                unit_config.ConfigRefused, subprocess.SubprocessError) as error:
            print(f"retire: {error}")
            return 1
    return staff.cli_result(apply)


@dataclass(frozen=True)
class KeepDocBranch:
    """The request changes no document path or branch."""


@dataclass(frozen=True)
class StagedDocumentBlob:
    mode: str
    object_id: str


@dataclass(frozen=True)
class NoStagedDocumentBlob:
    """The Git index has no staged document content to restore."""


@dataclass(frozen=True)
class DocBranchMove:
    source: Path
    destination: Path
    checkout: Path
    old_branch: str
    branch: str
    tracked: bool
    staged_blob: StagedDocumentBlob | NoStagedDocumentBlob


@dataclass(frozen=True)
class LiveDocBranchMove(DocBranchMove):
    integration: Path


@dataclass(frozen=True)
class UnitBranchMove:
    old_branch: str
    branch: str


@dataclass(frozen=True)
class RenamePlan:
    member: staff.StaffRow
    name: str
    move: KeepDocBranch | DocBranchMove | UnitBranchMove


@dataclass(frozen=True)
class SuggestedName:
    label: str
    option: str
    value: str


class RenameConfirmationRequired(Exception):
    def __init__(self, targets: tuple[SuggestedName, ...]) -> None:
        super().__init__(targets)
        self.targets: tuple[SuggestedName, ...] = targets


def rename_member(old: str, new: str, record: staff.StaffSnapshot) -> staff.StaffRow:
    references = (old, f"{old.rpartition('/')[0]}/{new}" if "/" in old else new)
    for reference in references:
        row = record.by_member_reference(reference)
        if row is None and "/" in reference:
            row = record.by_path(reference) or record.by_path(reference.removesuffix("-unit"))
        if row is not None:
            return row
    rows = [row for row in record.rows if base_kind(row.kind) in {"showrunner", "unit", "worker"}]
    caller = record.by_current_session(staff.lead_identity(record=record))
    local = ([row for row in rows if row.id == caller.id or row.parent == staff.ReportsTo(caller.id)]
             if caller is not None and base_kind(caller.kind) in {"showrunner", "unit"} else [])
    for scope in (local, rows):
        for reference in references:
            matches = [row for row in scope if row.name == reference or
                       base_kind(row.kind) == "unit" and row.name == reference.removesuffix("-unit")]
            if len(matches) > 1:
                raise staff.StaffRefused(f"{old}: several rows match; use showrunner/name or the staff id")
            if matches:
                return matches[0]
    raise staff.StaffRefused(f"{old}: no showrunner, unit, or worker staff row")


def rename_check_branch(checkout: Path, target: str) -> str:
    _ = unit_move.git(checkout, "check-ref-format", "--branch", target)
    branch = unit_move.checked_out_branch(checkout)
    if not branch:
        raise RenameRefused(f"{checkout}: the checkout has no current branch")
    if branch != target and unit_move.branch_tip(checkout, target):
        raise RenameRefused(f"branch already exists: {target}")
    return branch


def _live_rename(source: Path, destination: Path, branch: str, row: staff.StaffRow) -> LiveDocBranchMove | KeepDocBranch:
    if source != destination and source.exists() and unit_move.exists(destination):
        raise RenameRefused(f"destination already exists: {destination}")
    path = source if source.exists() else destination
    try:
        production = read_new_production(path, row.name, log=row.showrunner_log)
    except Refusal as error:
        raise RenameRefused(str(error)) from error
    main = production.enrolled_main
    assert isinstance(main, Path)
    _ = source.relative_to(main)
    _ = destination.relative_to(main)
    branch = branch or production.merge_branch
    actual = rename_check_branch(production.checkout, branch)
    if actual != production.merge_branch:
        raise RenameRefused(f"{production.checkout}: the current branch changed during the move")
    if source == destination and actual == branch:
        return KeepDocBranch()
    return LiveDocBranchMove(source, destination, main, actual, branch, False, NoStagedDocumentBlob(),
                             production.checkout)


def _has_merge_checkout(document: Path) -> bool:
    return document.is_file() and isinstance(optional_field(
        document.read_text(encoding="utf-8").splitlines(), MERGE_CHECKOUT_FIELD), FieldPresent)


def _require_rename_confirmation(row: staff.StaffRow, name: str) -> None:
    doc = row.doc
    if row.name == name or isinstance(doc, staff.DocUnfilled):
        return
    if doc.machine != remote.local_machine():
        raise RenameRefused(f"{row.name}: run rename on {doc.machine}")
    source = production_admission.canonical_document_path(doc.path)
    part = re.compile(rf"(^|[-_.]){re.escape(row.name)}(?=$|[-_.])")
    filename = part.sub(lambda match: match[1] + name, source.name)
    if isinstance(doc, staff.LiveDoc) and _has_merge_checkout(source):
        branch = read_new_production(source, row.name, log=row.showrunner_log).merge_branch
    else:
        try:
            branch = git_files.current_branch(source.parent)
        except git_files.NotACheckout:
            branch = ""
    target_branch = part.sub(lambda match: match[1] + name, branch)
    if filename == source.name and target_branch == branch:
        return
    if not branch:
        raise RenameRefused(f"{source}: no current branch. Check out the document branch and run rename again.")
    raise RenameConfirmationRequired((
        SuggestedName(label="document", option="--to-doc", value=str(source.with_name(filename))),
        SuggestedName(label="branch", option="--to-branch", value=target_branch),
    ))


def rename_plan(old: str, new: str, *, to_doc: str = "", to_branch: str = "") -> RenamePlan:
    """Read the row and any explicit move without changing files."""
    record = staff.snapshot()
    row = rename_member(old, new, record)
    if base_kind(row.kind) == "worker":
        staff.validate_name(row.kind, new)
        return RenamePlan(row, new, KeepDocBranch())
    if base_kind(row.kind) not in {"showrunner", "unit"}:
        raise staff.StaffRefused(f"{old}: the staff row is a {row.kind}, not a showrunner")
    if base_kind(row.kind) == "unit":
        if to_doc:
            raise RenameRefused("--to-doc is only for showrunners; the staff row is a unit, not a showrunner")
        name = row.name if new == row.name + "-unit" else unit_names.name(new)
        if name != row.name:
            staff.validate_unit_name_for_write(name)
        staff.validate_name(row.kind, name)
        if any(other.id != row.id and other.name == name and other.parent == row.parent
               for other in record.find(kind="unit")):
            raise staff.StaffRefused(f"unit name already exists: {name}")
        if ((row.name != name or to_branch) and not isinstance(row.worktree, staff.WorktreeUnfilled)
                and row.worktree.machine != remote.local_machine()):
            raise ValueError(f"{old}: run rename on {row.worktree.machine}")
        pending = unit_move.pending_rename(row.id)
        if pending is not None and (pending.name != name or to_branch and pending.branch != to_branch):
            current = unit_move.current_rename(row, pending)
            relocated = current != pending
            if not unit_move.rename_unstarted(record, row, current, relocated=relocated) and (
                    not relocated or not unit_move.rename_complete(record, row, current)):
                raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
        if to_branch:
            if isinstance(row.worktree, staff.WorktreeUnfilled):
                raise RenameRefused(f"{old}: no unit worktree")
            checkout = unit_move.move_checkout(record, row)
            if pending is not None and pending.branch == to_branch and not checkout.exists():
                # A stopped move can leave Git with the former path. The apply step repairs it and checks the branch.
                return RenamePlan(row, name, UnitBranchMove(pending.source_branch, to_branch))
            return RenamePlan(row, name, UnitBranchMove(rename_check_branch(checkout, to_branch), to_branch))
        return RenamePlan(row, name, KeepDocBranch())
    staff.validate_name(row.kind, new)
    if any(other.id != row.id and other.name == new
           for other in record.find(kind="showrunner")):
        raise staff.StaffRefused(f"{new}: a showrunner already has this name")
    if not to_doc and not to_branch:
        _require_rename_confirmation(row, new)
        return RenamePlan(row, new, KeepDocBranch())
    doc = row.doc
    if isinstance(doc, staff.DocUnfilled):
        if bool(to_doc) != bool(to_branch):
            raise RenameRefused("--to-doc and --to-branch are required together")
        raise RenameRefused(f"{row.name}: the staff document is unfilled")
    if doc.machine != remote.local_machine():
        raise RenameRefused(f"{row.name}: run the document move on {doc.machine}")
    source = production_admission.canonical_document_path(doc.path)
    destination = production_admission.canonical_document_path(Path(to_doc).expanduser()) if to_doc else source
    if isinstance(doc, staff.LiveDoc):
        document = source if source.exists() else destination
        if _has_merge_checkout(document):
            return RenamePlan(row, new, _live_rename(source, destination, to_branch, row))
    if bool(to_doc) != bool(to_branch):
        raise RenameRefused("--to-doc and --to-branch are required together")
    checkout = unit_move.checkout_folders(source.parent).toplevel
    _ = destination.relative_to(checkout)
    branch = rename_check_branch(checkout, to_branch)
    if source != destination and source.exists() and unit_move.exists(destination):
        raise RenameRefused(f"destination already exists: {destination}")
    if source == destination and branch == to_branch:
        return RenamePlan(row, new, KeepDocBranch())
    relative_source = str(source.relative_to(checkout))
    target = str(destination.relative_to(checkout))
    entry = unit_move.git(checkout, "ls-files", "-s", "--", relative_source)
    if source != destination and not source.exists() and unit_move.exists(destination):
        target_entry = unit_move.git(checkout, "ls-files", "-s", "--", target)
        if unit_move.git(checkout, "ls-tree", "HEAD", "--", target):
            raise RenameRefused(f"destination already exists: {destination}")
        if entry and target_entry:
            if entry.split(maxsplit=3)[:3] != target_entry.split(maxsplit=3)[:3]:
                raise RenameRefused(f"destination already exists: {destination}")
        elif not entry:
            changes = unit_move.git(checkout, "diff", "--cached", "--name-status", "-z", "--find-renames",
                                    "--", relative_source, target).split("\0")
            if len(changes) != 4 or not changes[0].startswith("R") or changes[1:3] != [relative_source, target]:
                raise RenameRefused(f"destination already exists: {destination}")
        entry = entry or target_entry
    staged_blob: StagedDocumentBlob | NoStagedDocumentBlob = NoStagedDocumentBlob()
    parts = entry.split(maxsplit=3)
    if len(entry.splitlines()) == 1 and len(parts) == 4 and parts[2] == "0":
        staged_blob = StagedDocumentBlob(parts[0], parts[1])
    return RenamePlan(row, new, DocBranchMove(source, destination, checkout, branch, to_branch, bool(entry), staged_blob))


def rename_move_doc(request: RenamePlan, move: DocBranchMove) -> bool:
    if isinstance(move, LiveDocBranchMove):
        with exclusive(live_paths_lock_file(move.checkout)), waiting_rows.locked_journal(waiting_rows.journal_path()):
            return _rename_move_doc(request, move)
    return _rename_move_doc(request, move)


def _rename_move_doc(request: RenamePlan, move: DocBranchMove) -> bool:
    changed = False
    row = staff.by_id(request.member.id)
    if row is None or isinstance(row.doc, staff.DocUnfilled):
        raise RenameRefused(f"{request.member.id}: the staff document is unavailable")
    if production_admission.canonical_document_path(row.doc.path) not in (move.source, move.destination):
        raise RenameRefused(f"{row.id}: the staff document changed during the move")
    source = str(move.source.relative_to(move.checkout))
    destination = str(move.destination.relative_to(move.checkout))
    document = move.source if move.source.exists() else move.destination
    if not document.is_file():
        raise RenameRefused(f"{document}: the document is unavailable")
    binding = replace(row.doc, path=move.destination)
    production_admission.prepare_document_rebind(row, binding)
    if isinstance(move, LiveDocBranchMove):
        notes = f"{NOTES_DIRECTORY}/{request.member.id}/"
        log = session_staff.showrunner_log(document, row.showrunner_log, move.checkout)
        for relative in dict.fromkeys((source, destination, log.relative_to(move.checkout).as_posix(), notes)):
            git_exclude.ensure_exact_excluded(move.checkout, relative)
        if source != destination:
            remember_document_rename(move.checkout, row.id, move.source, move.destination)
    if move.source != move.destination and move.source.exists():
        if unit_move.exists(move.destination):
            raise RenameRefused(f"destination already exists: {move.destination}")
        move.destination.parent.mkdir(parents=True, exist_ok=True)
        if move.tracked:
            _ = unit_move.git(move.checkout, "mv", "--", source, destination)
        else:
            # The session move module loads the disk page; load it only for an untracked rename.
            from scripts.lib import session_move

            with ExitStack() as folders:
                source_fd = os.open(move.source.parent, session_move.DIRECTORY_OPEN)
                _ = folders.callback(os.close, source_fd)
                destination_fd = os.open(move.destination.parent, session_move.DIRECTORY_OPEN)
                _ = folders.callback(os.close, destination_fd)
                session_move.rename_exclusive(source_fd, move.source.name, destination_fd, move.destination.name)
        changed = True
    if not move.destination.is_file():
        raise RenameRefused(f"{move.destination}: the moved document is unavailable")
    if move.tracked and move.source != move.destination:
        if not unit_move.git(move.checkout, "ls-files", "--", destination):
            if isinstance(move.staged_blob, StagedDocumentBlob):
                _ = unit_move.git(move.checkout, "update-index", "--add", "--cacheinfo",
                                  f"{move.staged_blob.mode},{move.staged_blob.object_id},{destination}")
            else:
                _ = unit_move.git(move.checkout, "add", "--", destination)
            changed = True
        if unit_move.git(move.checkout, "ls-files", "--", source):
            _ = unit_move.git(move.checkout, "rm", "--cached", "--quiet", "--", source)
            changed = True
    if isinstance(move, LiveDocBranchMove) and source != destination:
        git_exclude.remove_exact_exclusion(move.checkout, source)
    _ = production_admission.complete_document_rebind(row, binding)
    return changed or row.doc != binding


def rename_move_branch(move: DocBranchMove) -> bool:
    checkout = move.integration if isinstance(move, LiveDocBranchMove) else move.checkout
    branch = rename_check_branch(checkout, move.branch)
    if branch not in (move.old_branch, move.branch):
        raise RenameRefused(f"{checkout}: the current branch changed during the move")
    changed = branch != move.branch
    if changed:
        _ = unit_move.git(checkout, "branch", "-m", move.branch)
    return changed


def rename_qualified_workers(owner: staff.StaffRow) -> bool:
    """Migrate one owner's old worker names without removing retained work."""
    changed = False
    unchanged = 0
    # Staff rows retain no former names. Session formerNames are process-specific.
    client = herdr.Herdr(herdr.shared_session())
    for row in staff.snapshot().children(owner.id, "worker"):
        prefix, separator, bare = row.name.rpartition("-")
        stem = row.name.rstrip("0123456789")
        for role in staff.WORKER_ROLES:
            if "-" in role and (stem == role or stem.endswith("-" + role)):
                bare = role + row.name[len(stem):]
                prefix = row.name[:-len(bare)].removesuffix("-")
                break
        if (not prefix or not separator
                or prefix != owner.name and not prefix.endswith("-" + owner.name)):
            unchanged += 1
            continue
        name = staff.WorkerName.parse(row.name)
        with worker_panes.worker_lock(owner.id, name, blocking=True) as hold:
            record = staff.snapshot()
            twins = [other for other in record.children(owner.id, "worker") if other.name == bare]
            pair = (f"{row.name} ({row.id}) and {twins[0].name} ({twins[0].id}): kept; "
                    if twins else f"{row.name} ({row.id}): kept; ")
            if isinstance(hold, worker_panes.Kept):
                print(pair + hold.blocker, file=sys.stderr)
                continue
            observed = worker_panes.observe_worker(owner.id, row, record)
            if not twins:
                if not isinstance(observed, (worker_panes.OpenWorker, worker_panes.StoppedWorker, worker_panes.ClosedWorker)):
                    reason = observed.value if isinstance(observed, worker_panes.WorkerNotObserved) else observed.reason
                    print(pair + " ".join(reason.splitlines()), file=sys.stderr)
                    continue
                if isinstance(observed, (worker_panes.OpenWorker, worker_panes.StoppedWorker)):
                    title = worker_panes.agent_name(owner, bare)
                    if isinstance(observed, worker_panes.OpenWorker):
                        _ = client.run("agent", "rename", observed.pane, title)
                    _ = client.retitle(observed.pane, title, tab=False)
                _ = staff.rename(row.id, bare)
                changed = True
                continue
            if not isinstance(observed, worker_panes.ClosedWorker):
                print(pair + "the old pane is not closed", file=sys.stderr)
                continue
            try:
                entries = pane_launch.read(pane_launch.record_directory() / f"{client.session}.json")
                retained = pane_launch.reference_panes(pane_launch.StaffLaunchReference(row.id), record, client, entries)
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                print(pair + " ".join(str(error).splitlines()), file=sys.stderr)
                continue
            if retained:
                print(pair + "the old pane is not closed", file=sys.stderr)
                continue
            runs = [Path(run) for run in unit_runs.held(str(owner.current_session),
                                                       os.environ.get("ROSTER_RUN_ROOT"), record=record)]
            runs.append(worker_panes.worker_run(row, record=record))
            for run in dict.fromkeys(runs):
                dispatch = progress_history.active_dispatch(row.id, run)
                if isinstance(dispatch, progress_history.ActiveDispatch):
                    print(pair + f"active dispatch {dispatch.instance_id}", file=sys.stderr)
                    break
                if isinstance(dispatch, progress_history.ActiveDispatchUnavailable):
                    print(pair + dispatch.reason, file=sys.stderr)
                    break
            else:
                try:
                    if worker.end(owner.id, name, lock=hold) == worker.ExitCode.OK:
                        changed = True
                    else:
                        print(pair + "worker end is incomplete", file=sys.stderr)
                except staff.StaffRefused as error:
                    print(pair + " ".join(str(error).splitlines()), file=sys.stderr)
    if unchanged:
        worker_names = "worker name" if unchanged == 1 else "worker names"
        print(f"{unchanged} {worker_names} unchanged: no qualified prefix for {owner.name}", file=sys.stderr)
    return changed


def rename_showrunner_log(row: staff.StaffRow, name: str, document: Path) -> staff.StaffRow:
    """Keep the original log accessible until the staff row points to its new name."""
    folder = session_staff.showrunner_folder(document)
    with ExitStack() as locks:
        _ = locks.enter_context(exclusive(live_paths_lock_file(folder)))
        record = staff.snapshot()
        current = record.by_id(row.id)
        if current is None or (current.name, current.showrunner_log, current.doc) != (row.name, row.showrunner_log, row.doc):
            raise RenameRefused(f"{row.id}: the staff name, log, or document changed during rename")
        source = session_staff.showrunner_log(document, row.showrunner_log, folder)
        if source.parent.is_dir():
            locks.enter_context(production_log.log_lock(source))
        part = re.compile(rf"(^|[-_.]){re.escape(row.name)}(?=$|[-_.])")
        filename, replacements = part.subn(lambda match: match[1] + name, source.name)
        if not replacements or row.name == name:
            filename = f"{name}-log{source.suffix}"
        target = source.with_name(filename)
        binding = staff.ShowrunnerLog(target.relative_to(folder))
        move_profile = row.name != name and _test_profile_rename(row, record)
        if target == source:
            if move_profile:
                locks.close()
            return staff.rename(row.id, name, showrunner_log=binding)
        if session_staff.showrunner_log(document, binding, folder) != target:
            raise RenameRefused(f"{target}: the new log path is a symbolic link")
        relative = binding.path.as_posix()
        linked = False
        if target.exists():
            if not source.is_file() or not target.samefile(source):
                raise RenameRefused(f"destination already exists: {target}")
        git_exclude.ensure_exact_excluded(folder, relative)
        if source.exists() and not target.exists():
            if not source.is_file():
                raise RenameRefused(f"{source}: the log must be a regular file")
            os.link(source, target)
            linked = True
            sync_folder(source.parent)
        if move_profile:
            locks.close()
            return _rename_test_showrunner_log(row, name, binding, linked=linked)
        try:
            renamed = staff.rename(row.id, name, showrunner_log=binding)
        except BaseException:
            saved = staff.by_id(row.id)
            if saved is not None:
                if saved.showrunner_log == binding:
                    source.unlink(missing_ok=True)
                elif linked and saved.showrunner_log == row.showrunner_log:
                    target.unlink()
            raise
        if source.exists():
            source.unlink()
            sync_folder(source.parent)
        return renamed


def _rename_test_showrunner_log(row: staff.StaffRow, name: str, binding: staff.ShowrunnerLog, *,
                                linked: bool) -> staff.StaffRow:
    try:
        renamed = staff.rename(row.id, name, showrunner_log=binding)
    except BaseException:
        saved = staff.by_id(row.id)
        if saved is not None and saved.showrunner_log == binding:
            _finish_renamed_log(row, saved)
        elif (linked and saved is not None and saved.showrunner_log == row.showrunner_log
              and staff.pending_profile_rename(row.id, name) is None):
            _finish_renamed_log(replace(row, showrunner_log=binding), saved)
        raise
    _finish_renamed_log(row, renamed)
    return renamed


def log_name_differs(log: staff.ShowrunnerLog | staff.ShowrunnerLogUnfilled, name: str) -> bool:
    """Say if a <name>-log.md log carries another name. A log with another file name, such as a handoff, stays."""
    return (isinstance(log, staff.ShowrunnerLog) and log.path.name.endswith("-log.md")
            and log.path.name != f"{name}-log.md")


def rename_owner(row: staff.StaffRow, name: str) -> staff.StaffRow:
    """Keep the old owner name until every worker pane has its new name."""
    client = herdr.Herdr(herdr.shared_session())
    if row.name != name:
        client.mark_tab_rename(row.id)
    worker_panes.rename_workers(replace(row, name=name), client)
    if (base_kind(row.kind) == "showrunner" and not isinstance(row.doc, staff.DocUnfilled)
            and (row.name != name or log_name_differs(row.showrunner_log, name))):
        if row.doc.machine != remote.local_machine():
            raise RenameRefused(f"{row.name}: the staff document must be on this machine to rename its log")
        return rename_showrunner_log(row, name, row.doc.path)
    return staff.rename(row.id, name) if row.name != name else row


def rename_repair_displays(row: staff.StaffRow) -> bool:
    """Repair the current session name and its pane, tab, and workspace labels."""
    changed = False
    for session in sessions.running_sessions():
        if session["sessionId"] != row.current_session or session["name"] == row.name:
            continue
        path = sessions.sessions_dir() / f"{session['pid']}.json"
        raw = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        current = sessions.parse_session(raw)
        if (isinstance(current, sessions.UnreadableSessionRecord)
                or current["sessionId"] != row.current_session or current["pid"] != session["pid"]
                or current.get("procStart") != session.get("procStart") or not sessions.running_session(current)):
            raise ValueError(f"{row.name}: the session changed during rename")
        if current["name"] == row.name:
            continue
        raw["name"] = row.name
        raw["formerNames"] = list(dict.fromkeys([*current["formerNames"], current["name"]]))
        write_text_atomic(path, json.dumps(raw, indent=2) + "\n")
        changed = True
    client = herdr.Herdr(herdr.shared_session())
    if base_kind(row.kind) == "producer":
        panes = restart.read_row_panes([row], client)
        if isinstance(panes, restart.RowPanesUnreadable):
            raise ValueError(f"{row.name}: cannot read producer panes: {panes.reason}")
        for _, pane in panes:
            changed = client.retitle(pane, row.name) or changed
        return changed
    spaces: set[str] = set()
    for pane in client.panes():
        native_sessions: set[str] = set()
        for kind in ("claude", "codex"):
            try:
                native_sessions.add(client.native_session(pane["pane_id"], kind, pane_reader.PROGRAM_TIMEOUT_SECONDS))
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                continue
        if native_sessions != {row.current_session}:
            if pane.get("session_id") == row.current_session:
                print(f"anomaly: pane {pane['pane_id']} does not run session {row.current_session}", file=sys.stderr)
                changed = True
            continue
        changed = client.retitle(pane["pane_id"], row.name) or changed
        spaces.add(pane["workspace_id"])
    if base_kind(row.kind) == "showrunner" and spaces:
        for space in client.listed("workspace"):
            if space.get("workspace_id") in spaces and space.get("label") != row.name:
                _ = client.run("workspace", "rename", str(space["workspace_id"]), row.name)
                changed = True
        if changed:
            client.save_layout()
    return changed


def _finish_renamed_log(previous: staff.StaffRow, current: staff.StaffRow) -> None:
    """Remove the old log link after the staff row points to the new link."""
    if (isinstance(previous.doc, staff.DocUnfilled) or previous.doc != current.doc
            or not isinstance(previous.showrunner_log, staff.ShowrunnerLog)
            or not isinstance(current.showrunner_log, staff.ShowrunnerLog)
            or previous.showrunner_log == current.showrunner_log):
        return
    document = previous.doc.path
    folder = session_staff.showrunner_folder(document)
    source = folder / previous.showrunner_log.path
    target = folder / current.showrunner_log.path
    with exclusive(live_paths_lock_file(folder)):
        if not source.is_file() or not target.is_file() or source.is_symlink() or target.is_symlink():
            return
        if (session_staff.showrunner_log(document, previous.showrunner_log, folder) != source
                or session_staff.showrunner_log(document, current.showrunner_log, folder) != target):
            return
        with production_log.log_lock(source):
            if source.samefile(target):
                source.unlink()
                sync_folder(source.parent)
            else:
                print(f"anomaly: {source} and {target} contain separate log files", file=sys.stderr)


def _test_profile_rename(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    if row.kind not in ("test_producer", "test_showrunner", "test_unit"):
        return False
    parent = record.parent_of(row)
    return ((parent is None or is_test_kind(parent.kind))
            and (base_kind(row.kind) != "showrunner" or all(is_test_kind(child.kind) for child in record.rows
                                                if base_kind(child.kind) == "unit" and child.parent == staff.ReportsTo(row.id))))


def rename_review_list(old: str, new: str, *, check: bool = False) -> bool:
    """Rename the change list on natedev, or check that it can have the new name. Return false when a check finds no list."""
    if not staff.is_owner():
        if staff.record_command(__file__, [RENAME_REVIEW_LIST, old, new, *(["--check"] if check else [])], main):
            raise RenameRefused(f"natedev did not {'check' if check else 'rename'} the change list of {old}. "
                                + "Run the rename again.")
        return True
    from scripts.production import change_review, change_routing

    try:
        if not check:
            change_review.rename_list(old, new, lambda: None)
            return True
        folder = change_routing.lists_directory_if_configured()
        if folder is None or not folder.is_dir():
            return False
        source = change_review.list_file(old)
        if not source.exists() and not source.is_symlink():
            return False
        _ = change_review.join_lists(old, new, dry_run=True)
        return True
    except change_review.ChangeReviewError as error:
        raise RenameRefused(str(error)) from error


def _review_rename_path(identity: staff.StaffId) -> Path:
    return rename_notice_path(identity).with_name("rename-review.json")


@admitted
def _finish_review_rename(row: staff.StaffRow) -> bool:
    receipt = _review_rename_path(row.id)
    if not receipt.exists():
        return False
    saved = unit_move.json_object(read_json(receipt))
    old, new = saved.get("old"), saved.get("new")
    if staff.is_owner() and row.kind != "test_showrunner" or not isinstance(old, str) or not isinstance(new, str):
        raise RenameRefused(f"{receipt}: expected a test showrunner and a valid new name")
    staff.validate_name(row.kind, new)
    if row.name == old:
        return False
    if row.name != new:
        raise RenameRefused(f"{receipt}: the review rename does not match {row.name}")
    _ = rename_review_list(old, new)
    receipt.unlink()
    sync_folder(receipt.parent)
    return True


def _prepare_review_rename(row: staff.StaffRow, new: str) -> None:
    """Save the review list names before the staff name changes."""
    if rename_review_list(row.name, new, check=True):
        receipt = _review_rename_path(row.id)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        write_json(receipt, {"old": row.name, "new": new})


def _recover_named_profile_rename(old: str, new: str) -> staff.StaffRow | None:
    """Recover a profile rename for the selected staff ID."""
    identity = staff.StaffId(old)
    if (previous := staff.pending_profile_rename(identity, new)) is None:
        return None
    if base_kind(previous.kind) != "showrunner":
        with staff.row_operation(identity):
            return staff.recover_profile_rename(identity, new)
    if not isinstance(previous.doc, staff.DocUnfilled) and previous.doc.machine != remote.local_machine():
        raise RenameRefused(f"{previous.name}: run rename on {previous.doc.machine}")

    with staff.operation():
        _prepare_review_rename(previous, new)
        recovered = staff.recover_profile_rename(identity, new)
        current = staff.by_id(identity)
        if current is not None and current.name == new:
            _finish_renamed_log(previous, current)
            _ = _finish_review_rename(current)
        return recovered


def rename_apply(old: str, new: str, *, to_doc: str = "", to_branch: str = "") -> RenamePlan:
    """Rename worker panes before the owner, then repair the other displays."""
    recovered = None
    record = staff.snapshot()
    with staff.supplied_snapshot(record):
        request = rename_plan(old, new, to_doc=to_doc, to_branch=to_branch)
    row = request.member
    move_profile = _test_profile_rename(row, record)
    if move_profile:
        recovered = _recover_named_profile_rename(row.id, request.name)
        if recovered is not None:
            request = rename_plan(recovered.id, new, to_doc=to_doc, to_branch=to_branch)
    if base_kind(request.member.kind) == "unit":
        return rename_apply_unit(request)
    with staff.operation():
        if base_kind(request.member.kind) == "worker":
            _ = staff.rename(request.member.id, request.name)
            print("done" if request.member.name != request.name else "unchanged")
            return request
        move = request.move
        row = staff.by_id(request.member.id)
        if row is None:
            raise staff.StaffNotFound(request.member.id)
        if row.name not in {request.member.name, request.name}:
            raise RenameRefused(f"{request.member.name} is now named {row.name}. Run the rename again.")
        if isinstance(move, DocBranchMove) or to_doc:
            production_admission.require_document_receipt(row.id)
        changed = row.name != request.name or recovered is not None
        if not changed:
            changed = rename_qualified_workers(row)
        # The staff rename and the change list rename are two steps when natedev holds the list.
        two_steps = move_profile or not staff.is_owner()
        if two_steps:
            changed = _finish_review_rename(row) or changed
        if row.name != request.name:
            from scripts.production import change_review

            previous = row
            try:
                if two_steps:
                    _prepare_review_rename(row, request.name)
                    row = rename_owner(row, request.name)
                    _ = _finish_review_rename(row)
                else:
                    row = change_review.rename_list(previous.name, request.name, lambda: rename_owner(previous, request.name))
            except change_review.ChangeReviewError as error:
                raise RenameRefused(str(error)) from error
        else:
            row = rename_owner(row, request.name)
        try:
            if isinstance(move, DocBranchMove):
                changed = rename_move_doc(request, move) or changed
                changed = rename_move_branch(move) or changed
            elif to_doc and isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
                _ = production_admission.complete_document_rebind(row, row.doc)
        except (OSError, ValueError, Refusal, staff.StaffRefused, staff.StaffNotFound) as error:
            print(f"anomaly: document_move: {error}", file=sys.stderr)
            changed = True
        try:
            changed = rename_repair_displays(row) or changed
        except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound, herdr_types.HerdrFailure) as error:
            print(f"anomaly: set_displays: {error}", file=sys.stderr)
            changed = True
        print("done" if changed else "unchanged")
        return request


def _unit_rename_target(value: str, old_name: str, new_name: str) -> str | None:
    """Replace a matching old suffix or keep a matching new suffix."""
    return (unit_names.swap_stem(value, old_name, new_name)
            or unit_names.swap_stem(value, new_name, new_name))


def _unit_rename_folder(row: staff.StaffRow, name: str) -> tuple[Path, Path]:
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        raise RenameRefused(f"{row.name}: the staff worktree is unfilled")
    folder = row.worktree.path.expanduser().resolve()
    layout = worktrees.unit_rename_destination(folder, row.name, name)
    target = _unit_rename_target(folder.name, row.name, name) if row.name != name else folder.name
    return folder, layout or (folder.with_name(target) if target is not None else folder)


def _unit_rename_names(row: staff.StaffRow, name: str,
                       pending: unit_move.PendingRename | None) -> frozenset[build_folders.PublicationName]:
    names = () if pending is None else unit_move.folder_publication_names(pending.source, pending.destination)
    if isinstance(row.worktree, staff.WorktreeUnfilled):
        return frozenset(names)
    if row.worktree.machine != remote.local_machine():
        raise RenameRefused(f"{row.name}: run rename on {row.worktree.machine}")
    return frozenset((*names, *unit_move.folder_publication_names(*_unit_rename_folder(row, name))))


def rename_apply_unit(request: RenamePlan) -> RenamePlan:
    names = _unit_rename_names(request.member, request.name, unit_move.pending_rename(request.member.id))
    with build_folders.hold_publication_names(names, wait=True), staff.row_operation(str(request.member.id)):
        record = staff.snapshot()
        if (row := record.by_id(request.member.id)) is None:
            raise ValueError(f"{request.member.id}: no unit staff row")
        pending = unit_move.pending_rename(row.id)
        if _unit_rename_names(row, request.name, pending) != names:
            raise RenameRefused(f"{row.name}: the unit location changed during rename lock acquisition")
        changed = row.name != request.name
        if changed:
            staff.validate_unit_name_for_write(request.name)
        replaced_pending = False
        saved = pending
        if pending is not None:
            unit_move.repair_interrupted_move(row.id, pending.source, pending.destination)
            pending = unit_move.current_rename(row, pending)
        if pending is not None and (pending.name != request.name or isinstance(request.move, UnitBranchMove)
                                    and request.move.branch != pending.branch):
            if unit_move.rename_unstarted(record, row, pending, relocated=pending != saved):
                unit_move.rename_move_path(row.id).unlink()
            elif pending == saved or not unit_move.finish_rename(row, pending):
                raise RenameRefused(f"{row.name}: finish the pending rename to {pending.name}")
            pending = None
            replaced_pending = True
        if pending is not None:
            _ = unit_move.rename_observation(record, row, pending)
            if pending != saved:
                unit_move.save_rename(row.id, pending)
        elif changed or (isinstance(request.move, UnitBranchMove) and request.move.old_branch != request.move.branch):
            if isinstance(row.worktree, staff.WorktreeUnfilled):
                print(f"anomaly: {request.name}: the staff worktree is unfilled", file=sys.stderr)
            else:
                if row.worktree.machine != remote.local_machine():
                    raise ValueError(f"{row.name}: run rename on {row.worktree.machine}")
                folder, destination = _unit_rename_folder(row, request.name)
                layout_destination = worktrees.unit_rename_destination(folder, row.name, request.name)
                target = _unit_rename_target(folder.name, row.name, request.name) if changed else folder.name
                unit_move.require_move_destination(record, row, destination)
                checkout = unit_move.move_checkout(record, row)
                branch = unit_move.checked_out_branch(checkout) if checkout.exists() else ""
                # A main working tree keeps its branch: no new unit gets one, and Git cannot lock it.
                if branch and git_files.at(checkout).git_dir == git_files.at(checkout).common_dir:
                    branch = ""
                # The staff row's folder is the unit's home; nate's --to-branch wins over the rule branch.
                renamed_branch: str | unit_move.KeepBranch = (
                    request.move.branch if isinstance(request.move, UnitBranchMove)
                    else worktrees.unit_rule_branch(request.name, folder.name, home=True) if branch
                    else unit_move.KeepBranch.CURRENT)
                if changed and target is None and layout_destination is None:
                    print(f"anomaly: folder {folder} does not end with -{row.name}", file=sys.stderr)
                if (destination != folder or isinstance(renamed_branch, str) and renamed_branch != branch
                        or checkout.exists() and unit_move.move_locked(row.id, checkout)):
                    pending = unit_move.prepare_rename(row, destination, renamed_branch, request.name)
        if changed:
            _ = repair_unit_name_references(row, record)
        worker_names_changed = rename_qualified_workers(row) if not changed else False
        rename_prepare_notice(row, request.name)
        row = rename_owner(row, request.name)
        changed = repair_unit_name_references(row, record) or changed
        try:
            changed = rename_repair_displays(row) or changed
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            print(f"anomaly: display: {error}", file=sys.stderr)
            changed = True

        try:
            if pending is None and isinstance(request.move, UnitBranchMove):
                if not isinstance(row.worktree, staff.WorktreeUnfilled):
                    changed = unit_move.move_idle_folder(row.id, row.worktree.path, branch=request.move.branch) or changed
            if pending is not None:
                changed = unit_move.continue_rename(row, pending) or changed
        except Exception:
            try:
                _ = rename_notify_unit(row)
            except Exception as error:
                detail = " ".join(str(error).splitlines())
                print(f"anomaly: rename notice: {detail}", file=sys.stderr)
            raise
        changed = rename_notify_unit(row) or changed
        notice = rename_notice_path(row.id)
        if notice.exists() and unit_move.pending_rename(row.id) is None:
            fields = unit_move.json_object(read_json(notice))
            if not fields.get("pending"):
                notice.unlink()
        print("done" if changed or worker_names_changed or replaced_pending else "unchanged")
        return request


def rename_prepare_notice(row: staff.StaffRow, name: str) -> None:
    """Retain the recipients before the staff name changes."""
    if row.name == name:
        return
    path = rename_notice_path(row.id)
    record = staff.snapshot()
    members = [row, *record.children(row.id, "worker")]
    write_json(path, {"key": f"rename:{row.id}:{time.time_ns()}", "old_name": row.name, "name": name,
                      "pending": [str(member.id) for member in members]})


def repair_unit_name_references(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    """Repair saved unit names before clearing the rename notice."""
    path = rename_notice_path(row.id)
    if not path.exists():
        return False
    fields = unit_move.json_object(read_json(path))
    old = fields.get("old_name")
    if not isinstance(old, str) or fields.get("name") != row.name:
        return False
    unique = _only_named(row.id, old, record)
    parent = record.parent_of(row)
    names: set[str] = {f"{parent.name}/{old}"} if parent is not None else set()
    if unique:
        names.add(old)
    rename_queued_unit_addresses(row.id, names, old)
    # The notice keeps the old name until natedev has the new one, so the next rename run can finish.
    if staff.is_owner():
        rename_unit_records(row.id, old, row.name, record)
    elif staff.record_command(__file__, [RENAME_UNIT_RECORDS, row.id, old, row.name], main):
        raise RenameRefused(f"natedev did not rename {old} in the List and the queues. Run the rename again.")
    del fields["old_name"], fields["name"]
    write_json(path, fields)
    return True


def _only_named(identity: staff.StaffId, name: str, record: staff.StaffSnapshot) -> bool:
    return not any(member.id != identity and member.name == name for member in record.rows)


def rename_unit_records(identity: staff.StaffId, old: str, new: str, record: staff.StaffSnapshot) -> None:
    """Change the unit name in the List and in the old queues of natedev."""
    from scripts.production import the_list, unit_queue

    unique = _only_named(identity, old, record)
    _ = the_list.rename_unit_references(identity, old, new, unique=unique)
    if unique:
        _ = unit_queue.rename_dependencies(identity, old, new)


def rename_queued_unit_addresses(identity: staff.StaffId, names: set[str], old: str) -> None:
    """Bind queued name addresses to the unit's fixed staff ID."""
    from scripts.message import send

    directory = review_hold.message_state_directory()
    queues = directory / "queue"
    if not queues.is_dir():
        return
    target = send.staff_queue_key(identity)
    owned = queues / f"{send.file_name(target)}.jsonl"
    paths = {owned, *(queues / f"{send.file_name(name)}.jsonl" for name in names)}
    with review_hold.lock_message_state(directory):
        for path in sorted(paths):
            try:
                before = path.read_bytes()
            except FileNotFoundError:
                continue
            after: list[bytes] = []
            for line in before.splitlines(keepends=True):
                try:
                    entry = send.as_dict(send.loads(line.decode("utf-8")))
                except UnicodeError:
                    after.append(line)
                    continue
                to = entry.get("to")
                if (isinstance(to, str) and (to in names or path == owned and to == old)
                        and "claude_recipient" not in entry and entry.get("stable_recipient", target) == target):
                    entry["to"] = target
                    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
                after.append(line)
            if (updated := b"".join(after)) != before:
                write_bytes_atomic(path, updated)


def rename_notify_unit(row: staff.StaffRow) -> bool:
    """Send one rename notice to each retained recipient through the shared send path."""
    path = rename_notice_path(row.id)
    if not path.exists():
        return False
    saved = unit_move.json_object(read_json(path))
    fields = {key: saved[key] for key in ("key", "pending", "old_name", "name", "moved_text") if key in saved}
    changed = fields != saved
    if changed:
        write_json(path, fields)
    pending = fields.get("pending")
    if not isinstance(pending, list):
        return False
    recipients = [recipient for recipient in cast(list[object], pending) if isinstance(recipient, str)]
    text = fields.get("moved_text")
    if not isinstance(text, str):
        text = f"The unit director is now named {row.name}. Continue the current work."
    for recipient in recipients.copy():
        try:
            rename_send_notice(recipient, str(fields["key"]), text)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            detail = " ".join(str(error).splitlines())
            print(f"anomaly: {row.name}: rename message to {recipient}: {detail}", file=sys.stderr)
            changed = True
            continue
        recipients.remove(recipient)
        fields["pending"] = recipients
        write_json(path, fields)
        changed = True
    return changed


def rename_send_notice(recipient: str, key: str, text: str) -> None:
    """Use the shared transport with a sender that does not request shutdown."""
    result = subprocess.run(session_send.send_argv("--to", recipient, "--from", "agents rename",
        "--summary", "Unit director renamed", "--key", key,
        "--repeat-minutes", str(100 * 365 * 24 * 60), urgent=False),
        input=text, capture_output=True, text=True, check=False, timeout=send_budget.seconds())
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if (not isinstance(outcome, send_result.ConfirmedSendOutcome)
            or outcome.header.outcome not in {"sent", "queued", "skipped", "kept", "replaced"}):
        lines = (result.stderr or result.stdout).splitlines()
        raise RuntimeError(lines[0] if lines else "rename message has no confirmed send result")


def rename_named_member(old: str, new: str, *, to_doc: str = "", to_branch: str = "") -> int:
    def run() -> int:
        try:
            _ = rename_apply(old, new, to_doc=to_doc, to_branch=to_branch)
        except RenameConfirmationRequired as suggestion:
            arguments = [old, new]
            for target in suggestion.targets:
                print(f"Suggested {target.label} {target.value}")
                arguments.extend((target.option, target.value))
            print("agents rename " + shlex.join(arguments))
            return 3
        except worker_lifecycle.OperationDeadlineExpired as error:
            print(f"rename: anomaly: {error}", file=sys.stderr)
            return 0
        except subprocess.TimeoutExpired as error:
            print(f"rename: error: {str(error).splitlines()[0]}", file=sys.stderr)
            return 1
        except (ValueError, OSError, UnicodeError, Refusal, RenameRefused, herdr_types.HerdrFailure, worktree_records.Refused) as error:
            print(f"rename: {error}", file=sys.stderr)
            return 1
        return 0
    return staff.cli_result(run)


def _rename_command(options: CommandLine) -> int:
    if options.log is not None:
        with options.log.open("ab", buffering=0) as log:
            _ = sys.stdout.flush(), sys.stderr.flush()
            _ = os.dup2(log.fileno(), 1), os.dup2(log.fileno(), 2)
    old, new = options.old, options.new
    journal_reference = old
    if not (producer_lifecycle.pending_rename(old) or producer_lifecycle.pending_admission(old)):
        record = staff.initial_snapshot()
        if producer_lifecycle.lookup(old, record) is None:
            pending = producer_lifecycle.pending_test_rename_reference(old, new, record)
            if pending is None:
                return rename_named_member(old, new, to_doc=options.to_doc or "", to_branch=options.to_branch or "")
            journal_reference = pending
    if options.to_doc or options.to_branch:
        raise ValueError("producer rename moves the document folder to the new name; it takes no --to-doc or --to-branch")

    def repair_producer_displays(row: staff.StaffRow, previous: str) -> bool:
        if previous != row.name and is_test_kind(row.kind):
            _ = staff.recover_profile_rename(row.id, row.name)
        return rename_repair_displays(row)

    return producer_lifecycle.rename(old, new, repair_producer_displays, journal_reference=journal_reference)


if __name__ == "__main__":
    raise SystemExit(main())
