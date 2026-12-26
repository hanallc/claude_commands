#!/usr/bin/env python3
"""Print a showrunner's unit blocks or style ticket table.

Usage: unit_phases.py [--production <staff name>]

Without `--production`, the caller's staff row names the production.
The phase and task come from the unit's run records.
"""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from scripts.direct import pass_record as pass_recorder

import hashlib
import json
import sys
import subprocess
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from collections.abc import Callable, Collection, Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NamedTuple, TypedDict, cast
from enum import Enum

from scripts.production import census, live_units
from scripts.production import session_staff, showrunners, staff, staff_sources, unit_lookup
from scripts.production.production_doc import (
    FieldPresent, Refusal, cell_value, optional_field, production_field, read_production,
)
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.agents import remote
from scripts.lib import conf, git_files, ssh_command
from scripts.lib.user_zone import user_zone
from scripts.production import unit_config
from scripts.message import session_send
from scripts.herdr import herdr
from scripts.lib.process_failure import failure_detail

from scripts.style import style_config
from scripts.direct import phase_table, phase_waits
from scripts.direct import plan_history, recorder_state

from scripts.production import checkpoint_store, display_cells, land_queue, land_runs, stranded_checkpoints
from scripts.production.stall_watch_config import stall_watch_state_dir
from scripts.production import unit_queue, unit_queue_map, waits_on

from scripts.lib import unit_runs
from scripts.whoami import quota_state
from scripts.worktree.worktree_records import resolve_saved_path


if TYPE_CHECKING:
    from scripts.production.list_records import ListSummary
    from scripts.production.work_read import WorkRow


def single_spaced(text: str) -> str:
    """Join the words of text with one space each."""
    return " ".join(text.split())


class BoardPlanPhase(TypedDict, total=False):
    phase: str
    title: str
    status: str


class BoardPlanRecord(TypedDict, total=False):
    plan: str
    phases: list[BoardPlanPhase]
    unavailable: str


def record_fields(record: object) -> BoardPlanRecord:
    """Read the board's plan fields from a built plan or its JSON form."""
    if isinstance(record, phase_table.PhaseRecord):
        return {"plan": str(record.plan),
                "phases": [{"phase": row.phase, "title": row.title,
                            "status": ("done" if isinstance(row, phase_table.DonePhase) else
                                       "running" if isinstance(row, phase_table.OpenPhase) else "todo")}
                           for row in record.phases]}
    return cast(BoardPlanRecord, cast(object, record)) if isinstance(record, dict) else {}


def elapsed_text(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def short_time(moment: datetime, *, now: float, zone: ZoneInfo) -> str:
    local = moment.astimezone(zone)
    today = datetime.fromtimestamp(now, zone).date()
    return local.strftime("%H:%M" if local.date() == today else "%Y-%m-%d %H:%M")


class ProgressState(NamedTuple):
    square: str
    label: str


PROGRESS_DONE = ProgressState("🟩", "done")
PROGRESS_OPEN = ProgressState("🟨", "open")
PROGRESS_NOT_STARTED = ProgressState("⬜", "not started")


def progress_cell(record: object) -> str:
    """Show phase states as a colored bar."""
    rows = plan_phase_rows(record_fields(record))
    if not rows:
        return display_cells.NONE
    size = min(20, len(rows))
    cells: list[str] = []
    for index in range(size):
        states = {row.get("status") for row in rows[index * len(rows) // size:(index + 1) * len(rows) // size]}
        progress = PROGRESS_OPEN if states & {"running", "open"} else PROGRESS_NOT_STARTED if "todo" in states else PROGRESS_DONE
        cells.append(progress.square)
    return "".join(cells)


def progress_legend() -> str:
    """Describe the squares in the Progress bar."""
    return "Progress: " + " · ".join(f"{state.square} {state.label}" for state in (
        PROGRESS_DONE, PROGRESS_OPEN, PROGRESS_NOT_STARTED))



def phase_cell(record: object) -> str:
    """Show the completed phase count and total."""
    rows = plan_phase_rows(record_fields(record))
    return f"{sum(row.get('status') == 'done' for row in rows)}/{len(rows)}" if rows else display_cells.NONE



def phase_eta_cell(phase: phase_table.OpenPhase | phase_table.TodoPhase, *, now: float, zone: ZoneInfo) -> str:
    """Show the latest promise for one phase, including its delay."""
    if not phase.eta_trail:
        return "no ETA stated"
    promise = phase.eta_trail[-1][0]
    text = short_time(promise, now=now, zone=zone)
    if now > promise.timestamp():
        text += " · late " + elapsed_text(now - promise.timestamp())
    return text


def running_plan(record: object) -> bool:
    """Return whether the record has unfinished plan phases."""
    return any(phase.get("status") != "done" for phase in plan_phase_rows(record_fields(record)))


def eta_plan_cell(record: object, *, now: float, zone: ZoneInfo) -> str:
    """Show the predicted finish of an unfinished plan."""
    if (running_plan(record) and isinstance(record, phase_table.PhaseRecord)
            and isinstance(record.plan_finish, phase_table.PredictedFinish)):
        return short_time(record.plan_finish.at, now=now, zone=zone)
    return display_cells.NONE


class _PendingEta(NamedTuple):
    at: datetime
    stated: float
    instance: str

    def has_competing_attempt(self, instance: str, finished: set[str]) -> bool:
        if self.instance:
            return bool(instance) and instance != self.instance
        return instance in finished


def pending_eta_cell(events: list[dict[str, object]], open_phase_ids: tuple[str, ...], land: land_queue.LandView, *,
                     unit: str, now: float, zone: ZoneInfo, completed_phase_ids: tuple[str, ...] = ()) -> str:
    """Name promises with no later finish, sent work, or open row."""
    targets: dict[str, _PendingEta] = {}
    instances: dict[str, str] = {}
    checkpoints: dict[str, dict[str, set[str]]] = {}
    finished: set[str] = set()
    for event in events:
        kind = event.get("event_type")
        instance = pass_recorder.string(event.get("phase_instance_id"))
        phase_id = str(event.get("phase_id") or instances.get(instance, ""))
        if kind == "phase_started":
            instances[instance] = phase_id
            if (promise := targets.get(phase_id)) is not None and not promise.instance:
                targets[phase_id] = promise._replace(instance=instance)
        elif kind in ("phase_finished", "checkpoint"):
            if kind == "checkpoint" and (commit := pass_recorder.string(event.get("checkpoint_commit"))):
                checkpoints.setdefault(phase_id, {}).setdefault(instance, set()).add(commit.lower())
            promise = targets.get(phase_id)
            if promise is not None and not promise.has_competing_attempt(instance, finished):
                del targets[phase_id]
            if kind == "phase_finished" and instance:
                finished.add(instance)
        elif kind == "eta_stated":
            target = str(event.get("eta_phase_id", phase_id))
            at, stated = event.get("eta_at"), event.get("timestamp_epoch")
            if (target and target not in open_phase_ids and target not in completed_phase_ids
                    and isinstance(at, int | float)):
                targets[target] = _PendingEta(datetime.fromtimestamp(at, UTC),
                                              float(stated) if isinstance(stated, int | float) else 0.0,
                                              instance if target == phase_id else "")
    for result in land.results.values():
        owner, phase_id, commit = checkpoint_result_key(result)
        promise = targets.get(phase_id)
        if owner != unit or promise is None:
            continue
        if any(promise.has_competing_attempt(instance, finished) and land_runs.holds(commits, commit)
               for instance, commits in checkpoints.get(phase_id, {}).items()):
            continue
        try:
            at = datetime.fromisoformat(result["time"]).timestamp()
        except ValueError:
            continue
        if at > promise.stated:
            del targets[phase_id]
    parts: list[str] = []
    for phase_id, promise in targets.items():
        text = f"phase {phase_id}: {short_time(promise.at, now=now, zone=zone)}"
        if now > promise.at.timestamp():
            text += " · late " + elapsed_text(now - promise.at.timestamp())
        parts.append(text)
    return " · ".join(parts) or display_cells.NONE




def eta_cell(record: object, *, now: float, zone: ZoneInfo,
             open_run_phases: tuple[phase_table.OpenPhase, ...] = ()) -> str:
    """Show the promise for open work or the next promised plan phase."""
    phases = record.phases if isinstance(record, phase_table.PhaseRecord) else []
    phase_ids = {phase.phase for phase in phases}
    opened = [phase for phase in open_run_phases if phase.phase in phase_ids]
    if not opened:
        opened = [phase for phase in phases if isinstance(phase, phase_table.OpenPhase)]
    current = record.current if isinstance(record, phase_table.PhaseRecord) else phase_table.NoOpenPhase()
    selected: phase_table.OpenPhase | phase_table.TodoPhase | phase_table.NoOpenPhase
    if opened:
        selected = (current if isinstance(current, phase_table.OpenPhase)
                    and any(phase.phase == current.phase for phase in opened) else opened[-1])
    elif open_run_phases:
        selected = open_run_phases[-1]
    elif isinstance(current, phase_table.OpenPhase):
        selected = current
    else:
        selected = next((phase for phase in phases if isinstance(phase, phase_table.TodoPhase) and phase.eta_trail),
                        phase_table.NoOpenPhase())
    if isinstance(selected, phase_table.NoOpenPhase):
        return display_cells.NONE
    return phase_eta_cell(selected, now=now, zone=zone)


def status_rows(unit: str, status: str, machine: tuple[str, ...], record: object, run_events: list[dict[str, object]],
                phases: tuple[phase_table.OpenPhase, ...], land: land_queue.LandView, *,
                now: float, zone: ZoneInfo) -> tuple[tuple[tuple[str, ...], ...], bool]:
    """Build the unit's status table rows and whether they show a plan ETA."""
    eta_record = (phase_table.with_run_promises(record, run_events)
                  if run_events and isinstance(record, phase_table.PhaseRecord) else record)
    show_plan_eta = running_plan(record)
    plan_eta = eta_plan_cell(eta_record, now=now, zone=zone)
    open_ids = tuple(phase.phase for phase in phases)
    done_ids = {phase.get("phase", "") for phase in plan_phase_rows(record_fields(record)) if phase.get("status") == "done"}
    for event in run_events:
        if event.get("event_type") != "phase_finished":
            continue
        phase_id = str(event.get("phase_id", ""))
        if event.get("status") == "completed":
            done_ids.add(phase_id)
        else:
            done_ids.discard(phase_id)
    if run_events and not run_is_finished(run_events):
        pending = pending_eta_cell(run_events, open_ids, land, unit=unit, now=now, zone=zone,
                                   completed_phase_ids=tuple(done_ids))
        if pending != display_cells.NONE:
            plan_eta = " · ".join(cell for cell in (plan_eta, pending) if cell != display_cells.NONE)
            show_plan_eta = True
    if not phases:
        return ((unit, status, *machine, progress_cell(record), phase_cell(record),
                 eta_cell(eta_record, now=now, zone=zone, open_run_phases=phases), plan_eta),), show_plan_eta
    blank = (display_cells.NONE,) * len(machine)
    return tuple((unit, status if index == 0 else display_cells.NONE, *(machine if index == 0 else blank),
                  progress_cell(record) if index == 0 else display_cells.NONE,
                  f"{phase.phase} · {elapsed_text(now - phase.started.timestamp())} elapsed",
                  phase_eta_cell(phase, now=now, zone=zone), plan_eta if index == 0 else display_cells.NONE)
                 for index, phase in enumerate(phases)), show_plan_eta


def status_table(rows: list[tuple[str, ...]], *, machines: bool, show_plan_eta: bool, columns: int | None) -> str:
    """Render the status table and its Progress legend."""
    headers: tuple[str, ...] = ("Unit", "Director", *(("Machine",) if machines else ()), "Progress", "Phase",
                                "ETA Next", "ETA Plan")
    if not show_plan_eta:
        headers = headers[:-1]
        rows = [cells[:-1] for cells in rows]
    progress_column = 3 if machines else 2
    show_progress = any(cells[progress_column] != display_cells.NONE for cells in rows)
    headers, rows = display_cells.wrapped(headers, rows, columns)
    lines = ["| " + " | ".join(display_cells.escaped(header) for header in headers) + " |",
             "| " + " | ".join(("---",) * len(headers)) + " |",
             *("| " + " | ".join(display_cells.escaped(cell) for cell in cells) + " |" for cells in rows)]
    if show_progress:
        lines.extend(("", progress_legend()))
    return "\n".join(lines)


class CensusView(NamedTuple):
    """Worker and session rows with machine reachability from one census."""

    workers: dict[staff.StaffId, tuple[census.CensusWorker, ...]]
    sessions: dict[str, list[census.CensusSession]]
    unreached_machines: frozenset[str]


def census_view(read: census.Census | census.CensusFailed) -> CensusView | census.CensusFailed:
    if isinstance(read, census.CensusFailed):
        return read
    workers: dict[staff.StaffId, list[census.CensusWorker]] = {}
    for worker in read.workers:
        workers.setdefault(worker.parent_staff_id, []).append(worker)
    sessions: dict[str, list[census.CensusSession]] = {}
    for row in read.sessions:
        sessions.setdefault(row.session, []).append(row)
    unreached_machines = frozenset(row.name for row in read.machines
                                  if row.reachability is census.CensusMachineReachability.NOT_REACHED)
    return CensusView({parent: tuple(rows) for parent, rows in workers.items()}, sessions, unreached_machines)


def _checked_activity(unit: live_units.LiveUnit) -> str:
    match unit.owner:
        case (unit_lookup.ProvedLiveUnit(owner=unit_lookup.LiveClaude(activity=activity))
              | unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(
                  claude=unit_lookup.LiveClaude(activity=activity)))):
            return activity
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(process=session_staff.ProvedCodexPaneProcess())):
            return unit.codex_activity
        case _:
            return ""


class UnprovedDirectorShellWork(NamedTuple):
    """The evidence cannot confirm the director's shell work."""


def _director_shells(view: CensusView | census.CensusFailed, unit: live_units.LiveUnit,
                     machine: str) -> tuple[census.CensusShell, ...] | UnprovedDirectorShellWork:
    if isinstance(view, census.CensusFailed):
        return UnprovedDirectorShellWork() if isinstance(unit.owner, unit_lookup.ProvedLiveUnit) else ()
    if machine in view.unreached_machines and (unit.machine == machine or isinstance(unit.owner, unit_lookup.ProvedLiveUnit)):
        return UnprovedDirectorShellWork()

    match unit.owner:
        case (unit_lookup.ProvedLiveUnit(owner=unit_lookup.LiveClaude(session_id=conversation))
              | unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(
                  identity=unit_lookup.LiveSession(id=conversation)))):
            generation = unit.owner.generation
        case _:
            conversation = unit.member.current_session if isinstance(unit.member, staff.StaffRow) else ""
            generation = session_staff.NoProvedProcessGeneration()

    candidates = view.sessions.get(conversation, [])
    if isinstance(generation, session_staff.ProvedProcessGeneration):
        matches = [row for row in candidates
                   if row.machine == machine and row.pid == generation.pid and row.process_start == generation.started]
        if matches:
            shells = tuple(shell for row in matches for shell in row.shells)
            if shells or _checked_activity(unit) != "shell":
                return shells
    if candidates or _checked_activity(unit) == "shell":
        return UnprovedDirectorShellWork()
    return ()


def director_status(unit: live_units.LiveUnit) -> str:
    """Use the checked owner for director presence and activity."""
    if isinstance(unit.owner, unit_lookup.UnknownUnit):
        return "unknown"
    if isinstance(unit.owner, unit_lookup.ProvedAbsentUnit):
        return "paused" if unit.lifecycle == "paused" else "exited"
    activity = _checked_activity(unit)
    if activity in ("idle", "busy"):
        return activity
    if unit.status in ("busy", "paused"):
        return unit.status
    return "unknown"


def plan_phase_rows(fields: BoardPlanRecord) -> list[BoardPlanPhase]:
    return fields.get("phases", [])


# The repository whose local origin/main a queued item's wait is checked against; no fetch.
REPOSITORY = Path(__file__).resolve().parents[2]

WORK_STARTS = frozenset({"phase_started", "pass_started", "activity_started"})


def ordinal(number: int) -> str:
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def try_text(result: land_runs.LandResult, *, now: float, zone: ZoneInfo) -> str:
    """Describe a merge result with its recorded time."""
    try:
        when = short_time(datetime.fromisoformat(result["time"]), now=now, zone=zone)
    except (ValueError, TypeError):
        when = "time not recorded"
    if result["landed"]:
        return single_spaced(f"merged {when}")
    if conflicts := re.findall(r"Merge conflict in (\S+)", result["detail"]):
        return f"merge conflict in {', '.join(dict.fromkeys(conflicts))}; {when}"
    detail = single_spaced(result["detail"].splitlines()[0]) if result["detail"].strip() else ""
    failure = f"{result['state']} at {result['step']}" + (f": {detail}" if detail else "")
    return f"{failure}; {when}"


def land_text(state: land_queue.LandState, *, now: float, zone: ZoneInfo) -> str:
    """Describe the merge state of a submitted commit."""
    match state:
        case land_queue.LandRunning():
            return "merging now"
        case land_queue.InLine(place, _, carried):
            text = (f"merges with {place.carrier_name}; " if carried else "")
            text += f"{ordinal(place.number)} in the merge line"
            return text
        case land_queue.LandEnded(result) if result["landed"]:
            return try_text(result, now=now, zone=zone)
        case land_queue.LandEnded(result):
            return f"did not merge: {try_text(result, now=now, zone=zone)}"
        case land_queue.NotInLine():
            return "not in the merge line"
        case land_queue.LineUnused():
            return "merge position not recorded"


class CheckpointTimeUnrecorded(NamedTuple):
    """The checkpoint event has no recorded time."""


class SentCommit(NamedTuple):
    """The commit and checkpoint time after the phase's last work start."""

    commit: str
    timestamp_epoch: float | CheckpointTimeUnrecorded = CheckpointTimeUnrecorded()


class SentCommitUnrecorded(NamedTuple):
    """The phase sent work without a recorded commit."""


class NoSentWork(NamedTuple):
    """The phase has no sent work after its last work start."""


PhaseSentWork = SentCommit | SentCommitUnrecorded | NoSentWork


def phase_sent_work(events: list[dict[str, object]]) -> PhaseSentWork:
    """Find the sent commit after the phase's last work start."""
    for event in reversed(events):
        kind = event.get("event_type")
        if kind == "checkpoint":
            commit = event.get("checkpoint_commit")
            at = event.get("timestamp_epoch")
            recorded = float(at) if isinstance(at, int | float) and not isinstance(at, bool) else CheckpointTimeUnrecorded()
            return SentCommit(commit, recorded) if isinstance(commit, str) and commit else SentCommitUnrecorded()
        if kind in WORK_STARTS:
            return NoSentWork()
    return NoSentWork()


class WorkItem(NamedTuple):
    """One work name and its separate display state."""

    work: str
    state_text: str


class UnitMergeNotes(NamedTuple):
    """The unit's merge entries and unresolved merge evidence."""

    grouped_phases: frozenset[str]
    entries: tuple[WorkItem, ...]
    pending: bool
    wait_targets: frozenset[str]
    reported_checkpoints: tuple[WorkItem, ...] = ()


def merge_state_text(state: land_queue.LandState, production: str) -> str:
    """Describe the live merge action without copying its command log."""
    actor = production or "The production"
    if isinstance(state, land_queue.LandRunning):
        return f"{actor} merges it now"
    if isinstance(state, land_queue.InLine):
        return f"{ordinal(state.place.number)} in {actor}'s merge line"
    if isinstance(state, land_queue.LandEnded) and not state.result["landed"]:
        actor = state.result.get("production") or actor
        detail = state.result["detail"].strip()
        conflicts = re.findall(r"Merge conflict in (\S+)", detail)
        cause = ("merge conflict in " + ", ".join(dict.fromkeys(conflicts)) if conflicts else
                 single_spaced(detail.splitlines()[0].split("; log ", 1)[0]) if detail else "failure cause not recorded")
        return f"{actor} cannot merge it: {cause}"
    return "Merge position not recorded"


def checkpoint_result_key(result: land_runs.LandResult) -> tuple[str, str, str]:
    return result["unit"], result["phase"], result["commit"].lower()


def pending_checkpoint_land(land: land_queue.LandView, commit: str) -> land_queue.LandState:
    """Show merge progress after the checkpoint decision leaves the phase pending."""
    state = land_queue.land_state(land, commit)
    if isinstance(state, land_queue.LandEnded) and state.result["landed"]:
        return land_queue.LineUnused() if isinstance(land.line, land_queue.NoLine) else land_queue.NotInLine()
    return state


class RecordedDestinationLand(NamedTuple):
    """Merge queue evidence from a checkpoint's recorded destination."""

    production: str
    view: land_queue.LandView


NO_RECORDED_DESTINATION_LANDS: Mapping[str, RecordedDestinationLand] = MappingProxyType({})


def unit_lands(unit: str, land: land_queue.LandView, *, open_sent: dict[str, PhaseSentWork], now: float, zone: ZoneInfo,
               on_main: Callable[[str], bool], unit_waits: Sequence[phase_waits.UnitWait] = (),
               done_ids: tuple[str, ...] = (), phase_titles: tuple[tuple[str, str], ...] = (),
               production: str = "", merged_ids: Collection[str] = (), dropped_ids: Collection[str] = (),
               repository_available: bool = True,
               destination_lands: Mapping[str, RecordedDestinationLand] = NO_RECORDED_DESTINATION_LANDS,
               checkpoint_merged: Callable[[str, str], bool] | None = None,
               stored: Sequence[checkpoint_store.Checkpoint] = ()) -> UnitMergeNotes:
    """Describe each merge group once and retain failed results without open rows."""
    prefix = f"{unit} "
    stored = tuple(checkpoint for checkpoint in stored if checkpoint.reported is not None)
    stored_phases = {checkpoint.phase for checkpoint in stored}
    hidden = set(merged_ids) | set(dropped_ids) | stored_phases
    titles = dict(phase_titles)
    phase_ids = set(titles) | set(open_sent)
    phase_ids.update(result["phase"] for result in land.results.values() if result["unit"] == unit)
    phase_ids.update(owner.removeprefix(prefix) for owner in land.running.values() if owner.startswith(prefix))
    if not isinstance(land.line, land_queue.NoLine):
        phase_ids.update(place.owner.removeprefix(prefix) for place in land.line.values() if place.owner.startswith(prefix))

    def helper(phase: str) -> bool:
        parent, _, suffix = phase.rpartition("-")
        return suffix in ("shrink", "repair") and parent in phase_ids

    def named(phase: str) -> str:
        return capitalized(work_name(phase, titles.get(phase, "")))

    def own(owner: str) -> str:
        phase = owner.removeprefix(prefix) if owner.startswith(prefix) else ""
        return "" if helper(phase) or phase in hidden else phase

    def phase_land(phase: str) -> land_queue.LandView:
        destination = destination_lands.get(phase)
        return destination.view if destination is not None else land

    def phase_production(phase: str) -> str:
        destination = destination_lands.get(phase)
        return destination.production if destination is not None else production

    def merged(phase: str, commit: str) -> bool:
        return on_main(commit) if checkpoint_merged is None else checkpoint_merged(phase, commit)

    open_sent = {phase: sent for phase, sent in open_sent.items() if not helper(phase) and phase not in hidden}
    merging: list[str] = []
    items: dict[int, list[str]] = {}
    for phase, sent in open_sent.items():
        if not isinstance(sent, SentCommit):
            continue
        state = land_queue.land_state(phase_land(phase), sent.commit)
        if isinstance(state, land_queue.LandRunning):
            merging.append(phase)
        elif isinstance(state, land_queue.InLine):
            items.setdefault(state.place.number, []).append(phase)
    open_merging = frozenset(merging)
    open_items = {number: frozenset(phases) for number, phases in items.items()}
    for owner in land.running.values():
        if (phase := own(owner)) and phase not in merging:
            merging.append(phase)
    for place in ({} if isinstance(land.line, land_queue.NoLine) else land.line).values():
        if (phase := own(place.owner)) and phase not in items.setdefault(place.number, []):
            items[place.number].append(phase)
    queued = {phase for phases in items.values() for phase in phases}
    newest_results: dict[str, land_runs.LandResult] = {}
    for result in land.results.values():
        phase = result["phase"]
        if result["unit"] != unit or helper(phase) or phase in hidden:
            continue
        previous_result = newest_results.get(phase)
        if previous_result is None or result["time"] > previous_result["time"]:
            newest_results[phase] = result
    wait_targets = set(stored_phases)
    holds: dict[str, phase_waits.UnitWait] = {}
    for wait in unit_waits:
        if helper(wait.target) or wait.target in hidden:
            continue
        sent = open_sent.get(wait.target, NoSentWork())
        result = newest_results.get(wait.target)
        if (wait.target not in done_ids and isinstance(sent, NoSentWork)
                and wait.target not in queued and wait.target not in merging and result is None):
            continue
        wait_targets.add(wait.target)
        if (wait.target in queued or wait.target in merging
                or result is not None and (not isinstance(sent, SentCommit) or result["commit"] == sent.commit)):
            continue
        if isinstance(sent, SentCommit) and not isinstance(pending_checkpoint_land(phase_land(wait.target), sent.commit),
                                                          land_queue.NotInLine | land_queue.LineUnused):
            continue
        if isinstance(sent, SentCommit) and merged(wait.target, sent.commit):
            continue
        holds[wait.target] = wait
    parts: list[WorkItem] = []
    grouped: set[str] = set()
    pending = bool(merging or items)
    shown = set(open_merging)
    for phases in open_items.values():
        shown.update(phases)
    running_by_production: dict[str, list[str]] = {}
    for phase in merging:
        running_by_production.setdefault(phase_production(phase), []).append(phase)
    for actor, phases in running_by_production.items():
        for index, phase in enumerate(phases):
            text = (merge_state_text(land_queue.LandRunning(), actor) if index == 0
                    else f"Merges with {phase_reference(phases[0])}")
            parts.append(WorkItem(named(phase), text))
        if len(phases) > 1:
            grouped.update(open_merging.intersection(phases))
    for number, phases in sorted(items.items()):
        for index, phase in enumerate(phases):
            text = (f"{ordinal(number)} in {phase_production(phase) or 'the production'}'s merge line" if index == 0
                    else f"Merges with {phase_reference(phases[0])}")
            parts.append(WorkItem(named(phase), text))
        if len(phases) > 1:
            grouped.update(open_items.get(number, ()))
    for phase, sent in open_sent.items():
        if isinstance(sent, NoSentWork) or phase in shown:
            continue
        state: land_queue.LandState = land_queue.LineUnused()
        if isinstance(sent, SentCommit):
            state = land_queue.land_state(phase_land(phase), sent.commit)
            if isinstance(state, land_queue.LandEnded) and state.result["landed"]:
                if checkpoint_result_key(state.result) == (unit, phase, sent.commit.lower()):
                    continue
                state = pending_checkpoint_land(phase_land(phase), sent.commit)
        if phase in holds:
            text = unit_wait_state(holds[phase], now=now, zone=zone)
        elif isinstance(sent, SentCommit) and isinstance(state, land_queue.NotInLine | land_queue.LineUnused):
            when = event_time({"timestamp_epoch": sent.timestamp_epoch}, now=now, zone=zone)
            if not repository_available and phase not in destination_lands:
                parts.append(WorkItem(named(phase), f"Checkpoint {sent.commit[:9]} at {when}; merge evidence unavailable"))
                continue
            actor = phase_production(phase)
            line = f"{actor}'s merge line" if actor else "the merge line"
            text = f"Checkpoint {sent.commit[:9]} at {when}; not in {line}"
        else:
            text = merge_state_text(state, phase_production(phase))
        parts.append(WorkItem(named(phase), text))
        pending = True
    for phase, wait in holds.items():
        if isinstance(open_sent.get(phase, NoSentWork()), NoSentWork):
            parts.append(WorkItem(named(phase), unit_wait_state(wait, now=now, zone=zone)))
            pending = True
    for phase, result in newest_results.items():
        if (not result["landed"] and phase not in open_sent and phase not in queued and phase not in merging
                and not merged(phase, result["commit"])):
            parts.append(WorkItem(named(phase), merge_state_text(land_queue.LandEnded(result), production)))
            pending = True
    reported_rows: list[WorkItem] = []
    for checkpoint in stored:
        when = event_time({"timestamp_epoch": checkpoint.time}, now=now, zone=zone)
        reported = event_time({"timestamp_epoch": checkpoint.reported}, now=now, zone=zone)
        reported_rows.append(WorkItem(named(checkpoint.phase),
                                      f"Checkpoint {checkpoint.commit[:9]} at {when}; reported {reported}"))
        pending = True
    return UnitMergeNotes(frozenset(grouped), tuple(parts), pending, frozenset(wait_targets), tuple(reported_rows))


def completed_unit_phases(events: Sequence[dict[str, object]]) -> dict[str, PhaseSentWork]:
    """Read completed phases and their sent work from their latest instances."""
    instances: dict[str, str] = {}
    latest: dict[str, str] = {}
    phases: dict[str, list[dict[str, object]]] = {}
    completed: set[str] = set()
    for event in events:
        kind = event.get("event_type")
        instance = str(event.get("phase_instance_id", ""))
        phase = str(event.get("phase_id") or instances.get(instance, ""))
        if kind == "phase_started":
            instances[instance] = phase
            latest[phase] = instance
            phases[phase] = []
            completed.discard(phase)
        if latest.get(phase) == instance and (phase not in completed or kind == "checkpoint"):
            phases[phase].append(event)
            if kind == "phase_finished" and event.get("status") == "completed":
                completed.add(phase)
    return {phase: phase_sent_work(history) for phase, history in phases.items() if phase in completed}


class UnitRunStart(NamedTuple):
    """The recorded start of a unit run."""

    started: float
    path: Path
    start: dict[str, object]


def _open_history(member: staff.StaffRow) -> Path | None:
    """Return the open run's history file. None means no open run or an unreadable run state."""
    if not isinstance(member.run, staff.OpenRun):
        return None
    try:
        return recorder_state.run_events_path(member.run.path)
    except (OSError, ValueError, recorder_state.OldRecorderState):
        return None  # The reader of the open phases reports the bad state.


def unit_run_history(snapshot: staff.StaffSnapshot) -> dict[staff.StaffId, list[UnitRunStart]]:
    """Order each unit's runs with its current staff run first."""
    snapshot = staff.StaffSnapshot(staff.active(snapshot, "unit"))
    runs: dict[staff.StaffId, list[UnitRunStart]] = {}
    for path, started_event in plan_history.run_starts():
        try:
            owner = unit_runs.run_owner(started_event, snapshot)
        except staff.StaffUnreadable:
            continue
        if isinstance(owner, unit_runs.RunOwnerUnrecorded):
            continue
        started = next((float(value) for value in (started_event.get("run_started_at"), started_event.get("timestamp_epoch"))
                        if isinstance(value, int | float) and not isinstance(value, bool)), 0.0)
        runs.setdefault(owner.id, []).append(UnitRunStart(started, path, started_event))
    for owner in snapshot.rows:
        if owner.id in runs:
            current = _open_history(owner)
            runs[owner.id].sort(key=lambda run: (run.path == current, run.started, run.path.name), reverse=True)
    return runs


def run_is_finished(events: list[dict[str, object]]) -> bool:
    """The latest finish or reopen event determines whether the run is finished."""
    for event in reversed(events):
        kind = event.get("event_type")
        if kind in ("run_finished", "reopened"):
            return kind == "run_finished"
    return False


class CheckpointRepositoryUnavailable(NamedTuple):
    """The unit has no readable checkout or recorded merge destination."""


class DependencyHistoryUnavailable(NamedTuple):
    """The dependency history cannot prove which attempt is current."""


DependencyState = waits_on.WaitState | CheckpointRepositoryUnavailable | DependencyHistoryUnavailable


def wait_text(found: DependencyState, land: land_queue.LandView, *, now: float, zone: ZoneInfo) -> str:
    """Describe a dependency from the existing local records."""
    match found:
        case waits_on.OnMain():
            return "on main"
        case waits_on.PhaseSent(commit, wait):
            state = land_queue.land_state(land, commit)
            if (isinstance(wait, phase_waits.UnitWait)
                    and isinstance(state, land_queue.NotInLine | land_queue.LineUnused)):
                return f"done; {in_sentence(wait.by)} keeps it from the merge until {wait.reason.rstrip().rstrip('.')}"
            return land_text(state, now=now, zone=zone)
        case waits_on.NotOnMain(commit):
            state = land_queue.land_state(land, commit)
            if isinstance(state, land_queue.NotInLine | land_queue.LineUnused):
                return "not on main yet"
            if isinstance(state, land_queue.InLine | land_queue.LandRunning):
                return land_text(state, now=now, zone=zone)
            return f"not on main yet; {land_text(state, now=now, zone=zone)}"
        case waits_on.PhaseOpen():
            return "started"
        case waits_on.PhaseNotStarted():
            return "not started"
        case CheckpointRepositoryUnavailable() | DependencyHistoryUnavailable():
            return "merge evidence unavailable"
        case _:
            return "dependency not found locally"


def phase_reference(phase: str) -> str:
    """Name a phase of the same unit by its id; a numeric id reads as `phase <n>`."""
    return f"phase {phase}" if phase.isdecimal() else phase


def dependency_text(reference: str, unit: str, found: DependencyState, *, state: str,
                    phase_ids: Sequence[str] = ()) -> str:
    """Name a local or external dependency with its recorded short state."""
    owner, slash, phase = reference.partition("/")
    hexadecimal = re.fullmatch(r"[0-9a-fA-F]{7,40}", reference) is not None
    if reference not in phase_ids and (isinstance(found, waits_on.OnMain | waits_on.NotOnMain) or hexadecimal):
        if hexadecimal and isinstance(found, waits_on.NotFound):
            state = "not on main yet"
        return f"After commit {reference[:9]}; {state}" if hexadecimal else f"After branch {reference}; {state}"
    if not slash or owner == unit:
        target = phase if slash else reference
        return f"After {phase_reference(target)}; {state}"
    return f"After {owner} phase {phase}; {state}"


def dependency_state_text(reference: str, unit: str, found: DependencyState,
                          land: land_queue.LandView, *, now: float, zone: ZoneInfo,
                          phase_ids: Sequence[str] = ()) -> str:
    """Use the shared dependency state and preserve any recorded merge hold."""
    if isinstance(found, waits_on.PhaseSent) and isinstance(found.wait, phase_waits.UnitWait):
        state = land_queue.land_state(land, found.commit)
        if isinstance(state, land_queue.NotInLine | land_queue.LineUnused):
            return unit_wait_state(found.wait, now=now, zone=zone)
    return dependency_text(reference, unit, found, state=wait_text(found, land, now=now, zone=zone), phase_ids=phase_ids)


def queued_text(item: unit_queue.QueuedItem, found: DependencyState | None,
                land: land_queue.LandView, *, now: float, zone: ZoneInfo, unit: str = "",
                phase_ids: Sequence[str] = ()) -> WorkItem:
    """Separate the queue name from its short dependency state."""
    target, colon, title = item.text.partition(":")
    work = capitalized(work_name(target.strip(), queue_title(title)) if colon else queue_title(item.text))
    if not item.after or isinstance(found, waits_on.OnMain):
        return WorkItem(work, "Ready")
    return WorkItem(work, dependency_state_text(item.after, unit, found if found is not None else waits_on.NotFound(),
                                               land, now=now, zone=zone, phase_ids=phase_ids))


class UnitWorkQueue(NamedTuple):
    """The work items that a unit has not started."""

    items: tuple[unit_queue.QueuedItem, ...]


class UnreadableWorkQueue(NamedTuple):
    """The unit's work queue could not be read."""


class UnitListWork(NamedTuple):
    rows: tuple[WorkRow[ListSummary], ...]
    open_items: frozenset[str] = frozenset()


type UnitWork = UnitWorkQueue | UnitListWork | UnreadableWorkQueue


def _list_queues(owners: set[staff.StaffId]) -> dict[staff.StaffId, UnitWork]:
    if not owners:
        return {}
    try:
        from scripts.production import owner_work
        queues: dict[staff.StaffId, UnitWork] = {}
        for owner, rows in owner_work.read_many(owners).by_owner.items():
            if isinstance(rows, owner_work.UnreadableOrder):
                print(f"unit_phases: {owner}: {single_spaced(str(rows.error))}", file=sys.stderr)
                queues[owner] = UnreadableWorkQueue()
            else:
                queues[owner] = UnitListWork(rows)
        return queues
    except Exception as error:
        print(f"unit_phases: List work: {error}", file=sys.stderr)
        return {owner: UnreadableWorkQueue() for owner in owners}


class QueueRead(Enum):
    SINGLE_UNIT = "single unit"


def read_work_queue(staff_id: staff.StaffId, *,
                    list_queues: Mapping[staff.StaffId, UnitWork] | QueueRead = QueueRead.SINGLE_UNIT) -> UnitWork:
    """Use the table's List rows when the caller supplies them."""
    if isinstance(list_queues, QueueRead):
        if unit_queue_map.moved(staff_id):
            return _list_queues({staff_id})[staff_id]
    elif staff_id in list_queues:
        return list_queues[staff_id]
    try:
        return UnitWorkQueue(tuple(unit_queue.read_items(staff_id)))
    except (OSError, ValueError) as error:
        print(f"unit_phases: {unit_queue.state_path(staff_id)}: {error}", file=sys.stderr)
        return UnreadableWorkQueue()


def local_worktree_exists(tree: staff.PresentWorktree) -> bool:
    """Confirm that the worktree folder exists on this machine."""
    try:
        return tree.machine == remote.local_machine() and tree.path.is_dir()
    except OSError:
        return False


def fallback_plan(member: staff.StaffRow, run: UnitRunStart, open_ids: set[str],
                  record: object, *, read_plan: Callable[[Path], list[plan_history.PlanPhase]]) -> BoardPlanRecord:
    """Read unfinished plan headings against the newest run's open phases."""
    if not isinstance(member.worktree, staff.PresentWorktree):
        return record_fields(record)
    value = run.start.get("project_plan_doc") or run.start.get("plan_doc")
    if not isinstance(value, str) or not value:
        return record_fields(record)
    previous = run.start.get("working_dir")
    if isinstance(previous, str) and previous and value.startswith(previous + "/"):
        value = str(Path(value).relative_to(previous))
    path = plan_history.resolve_plan_path(member.worktree.path, value)
    if isinstance(record, phase_table.PhaseRecord) and record.plan == path:
        return record_fields(record)
    return {"plan": str(path), "phases": [
        {"phase": phase["id"], "title": phase["title"],
         "status": "done" if phase["done"] else "running" if phase["id"] in open_ids else "todo"}
        for phase in read_plan(path)]}


class PlanSource(Enum):
    ABSENT = "absent"
    UNAVAILABLE = "unavailable"
    EMPTY = "readable without phases"
    READABLE = "readable with phases"


class TaskAttempt(NamedTuple):
    phase: str
    scope: str
    title: str
    instance: str
    outcome: Literal["current", "stopped", "completed", "dropped"]
    reason: str


class UnitTaskFacts(NamedTuple):
    """The plan and run attempts behind both unit displays."""

    plan_source: PlanSource
    plan_rows: tuple[BoardPlanPhase, ...]
    attempts: tuple[TaskAttempt, ...]


def task_facts(record: object, events: Sequence[dict[str, object]]) -> UnitTaskFacts:
    fields = record_fields(record)
    rows = tuple(plan_phase_rows(fields))
    source = (PlanSource.UNAVAILABLE if "unavailable" in fields else PlanSource.READABLE if rows
              else PlanSource.EMPTY if "phases" in fields else PlanSource.ABSENT)
    attempts: dict[str, TaskAttempt] = {}
    scope = ""
    for event in events:
        kind = event.get("event_type")
        if kind == "run_started":
            scope = str(event.get("project_plan_doc") or event.get("plan_doc") or "")
        if kind not in ("phase_started", "phase_finished", "phase_dropped"):
            continue
        instance = str(event.get("phase_instance_id") or event.get("phase_id") or "")
        previous = attempts.get(instance)
        phase = str(event.get("phase_id") or (previous.phase if previous is not None else ""))
        if not phase:
            continue
        title = str(event.get("phase_title") or (previous.title if previous is not None else ""))
        task_scope = str(event.get("plan_doc") or event.get("project_plan_doc") or scope)
        outcome: Literal["current", "stopped", "completed", "dropped"] = (
            "dropped" if kind == "phase_dropped" else "current" if kind == "phase_started"
            else "completed" if event.get("status") == "completed" else "stopped")
        attempts[instance] = TaskAttempt(phase, task_scope, title, instance, outcome,
                                        single_spaced(str(event.get("reason") or "")))
    return UnitTaskFacts(source, rows, tuple(attempts.values()))


def past_tasks(facts: UnitTaskFacts) -> tuple[WorkItem, ...]:
    """Retain stopped tasks unless a later completion has the same plan scope and phase ID."""
    rows: list[WorkItem] = []
    shown: set[tuple[str, str]] = set()
    for index, attempt in enumerate(facts.attempts):
        key = (attempt.scope, attempt.phase)
        if attempt.outcome != "stopped" or key in shown:
            continue
        if any((other.scope, other.phase) == key and other.outcome == "completed"
               for other in facts.attempts[index + 1:]):
            continue
        shown.add(key)
        rows.append(WorkItem(work_name(attempt.phase, attempt.title),
                             "Stopped; " + (attempt.reason or "reason not recorded")))
    return tuple(rows)


def event_time(event: dict[str, object], *, now: float, zone: ZoneInfo) -> str:
    at = event.get("timestamp_epoch")
    return short_time(datetime.fromtimestamp(at, UTC), now=now, zone=zone) if isinstance(at, int | float) else "time not recorded"


def finished_queue_activity(target: str, events: Sequence[dict[str, object]]) -> dict[str, object]:
    starts: dict[str, str] = {}
    found: dict[str, object] = {}
    for event in events:
        kind = event.get("event_type")
        identity = str(event.get("activity_instance_id", ""))
        label = str(event.get("activity_text") or event.get("activity_label") or starts.get(identity, ""))
        if kind == "activity_started":
            starts[identity] = label
        if (kind == "activity_finished" and target
                and re.match(re.escape(target) + r"(?=$|[\s:—–-])", label)):
            found = event
    return found


class TaskLine(NamedTuple):
    """One current task and its execution state."""

    work: str
    state_text: str
    kind: Literal["running", "own_wait", "waiting", "unit_wait", "unexplained", "result"]


class ReadyNext(NamedTuple):
    """The first next item has no recorded wait."""

    work: str


class BlockedNext(NamedTuple):
    """A recorded dependency prevents the first next item."""

    reason: str
    wait: phase_waits.UnitWait | phase_waits.NoUnitWait = phase_waits.NO_UNIT_WAIT


class NoNextWork(NamedTuple):
    """No queue item or pending plan phase remains."""


class NextUnavailable(NamedTuple):
    """The next item's state is unavailable."""


class NoPlanNext(NamedTuple):
    """The plan has no pending phase to display."""


class NextWork(NamedTuple):
    """The ordered queue, pending plan text, and first next item's state."""

    queue: tuple[WorkItem, ...]
    plan: WorkItem | NoPlanNext
    empty: str
    first: ReadyNext | BlockedNext | NoNextWork | NextUnavailable
    wait_targets: frozenset[str]
    later: tuple[WorkItem, ...] = ()
    plan_complete: bool = False
    from_list: bool = False


class UnitBoardState(NamedTuple):
    """The facts that supply one unit block and one summary count."""

    name: str
    machine: str
    tasks: tuple[TaskLine, ...]
    next_work: NextWork
    merge: UnitMergeNotes
    fallback: str
    held: bool
    busy: bool
    has_open: bool
    readable: bool
    workers_unavailable: bool
    no_workers: bool
    stopped: tuple[WorkItem, ...] = ()
    current_work: str = ""
    owner: unit_lookup.UnitOwner = unit_lookup.ProvedAbsentUnit()
    director_work_unknown: bool = False

    @property
    def nothing_to_do(self) -> bool:
        """Readable sources show no current task, merge, hold, or next work."""
        return (not isinstance(self.owner, unit_lookup.UnknownUnit) and not self.director_work_unknown and self.readable
                and not self.has_open and not self.tasks and not self.merge.entries and not self.merge.reported_checkpoints
                and not self.held and isinstance(self.next_work.first, NoNextWork))

    @property
    def bucket(self) -> str:
        if isinstance(self.owner, unit_lookup.UnknownUnit):
            return "unknown"
        if (any(task.kind in ("running", "own_wait") for task in self.tasks)
                or self.busy and any(task.kind in ("unexplained", "result") for task in self.tasks)):
            return "working"
        if (self.held and not self.director_work_unknown) or self.nothing_to_do:
            return "idle"
        if any(task.kind == "waiting" for task in self.tasks):
            return "waiting on other work"
        if self.merge.pending:
            return "waiting to merge"
        if isinstance(self.next_work.first, BlockedNext) or any(task.kind == "unit_wait" for task in self.tasks):
            return "waiting on other work"
        return "unknown"


def capitalized(text: str) -> str:
    """Capitalize a first word of plain lowercase letters; keep file names and code as written."""
    return text[:1].upper() + text[1:] if re.match(r"[a-z]+(?=\s|$)", text) else text


def queue_title(text: str) -> str:
    """Remove balanced notes and later clauses; preserve the entry when cleanup leaves no title."""
    without_notes = text
    while True:
        cleaned = re.sub(r"\s*\([^()]*\)", "", without_notes)
        if cleaned == without_notes:
            break
        without_notes = cleaned
    title = single_spaced(without_notes.partition(";")[0]).rstrip(" ,.")
    return title or single_spaced(text)


def work_name(phase_id: str, title: str) -> str:
    """Name the complete work title with its phase id once."""
    title = single_spaced(title)
    title = re.sub(rf"(?i)^(?:phase\s+)?{re.escape(phase_id)}\s*[:—–-]\s*", "", title)
    return f"{title} ({phase_id})" if title else phase_id


SENTENCE_START_WORDS = frozenset({"The", "A", "An", "This", "That", "These", "Those", "Each", "Every", "All", "No",
                                  "Some", "One", "Two", "Three", "Four", "Five", "Six"})


def in_sentence(work: str) -> str:
    """Lower a title's first word inside a sentence when it is an article or a number; names keep their capital."""
    first, _, rest = work.partition(" ")
    return f"{first.lower()} {rest}" if rest and first in SENTENCE_START_WORDS else work


def unit_wait_reason(wait: phase_waits.UnitWait, target: str) -> str:
    """Name the actor and the condition that permits the target work."""
    actor = wait.by[:1].upper() + wait.by[1:]
    return f"{actor} keeps {in_sentence(target)} waiting until {wait.reason.rstrip().rstrip('.')}"


def unit_wait_state(wait: phase_waits.UnitWait, *, now: float, zone: ZoneInfo) -> str:
    """Add the wait's original start time to its reason."""
    since = short_time(datetime.fromtimestamp(wait.started, zone), now=now, zone=zone)
    text = unit_wait_reason(wait, 'it')
    return f"{text[:1].upper() + text[1:]}; since {since}"


def wait_state_text(wait: phase_waits.PhaseWait, *, snapshot: staff.StaffSnapshot,
                    now: float, zone: ZoneInfo) -> str:
    """Name the wait's resource, latest holder, and original start."""
    since = short_time(datetime.fromtimestamp(wait.started, UTC), now=now, zone=zone)
    if isinstance(wait.holder, phase_waits.NamedWaitHolder):
        member = snapshot.by_member_reference(wait.holder.label)
        holder = member.name if member is not None else wait.holder.label
        if wait.resource_kind == "memory" or wait.resource == "memory":
            return f"Needs build memory in use by {holder}; since {since}"
        if wait.resource_kind == "slot":
            return f"Waits for the Cargo token used by {holder}; since {since}"
        return f"Waits for {single_spaced(wait.reason)}, in use by {holder}; since {since}"
    return f"Waits for {single_spaced(wait.reason)}; holder not recorded; since {since}"


def open_passes(events: Sequence[dict[str, object]]) -> tuple[dict[str, object], ...]:
    """Retain each pass until its matching finish."""
    opened: dict[str, dict[str, object]] = {}
    for event in events:
        kind = event.get("event_type")
        key = str(event.get("pass_instance_id", ""))
        if kind == "pass_started":
            opened[key] = event
        elif kind == "pass_finished":
            _ = opened.pop(key, None)
    return tuple(opened.values())


def director_activities(events: Sequence[dict[str, object]]) -> tuple[str, ...]:
    """Retain activities that have no worker pass attribution."""
    opened: dict[str, dict[str, object]] = {}
    for event in events:
        key = str(event.get("activity_instance_id", ""))
        if event.get("event_type") == "activity_started":
            opened[key] = event
        elif event.get("event_type") == "activity_finished":
            _ = opened.pop(key, None)
    return tuple(single_spaced(str(event.get("activity_text") or event.get("activity_label") or "works"))
                 for event in opened.values() if not event.get("pass_instance_id") and not event.get("worker_id"))


def role_words(role: str, name: str) -> str:
    """Use a recorded pass role to describe the worker's action."""
    words = {"impl": "Implementation worker", "implement": "Implementation worker", "test": "Test worker",
             "fix": "Fix worker", "review": "Review worker", "astra-designer": "Designer", "astra designer": "Designer",
             "astra-reviewer": "Reviewer"}
    return words.get(role, name)


def finished_step_text(events: Sequence[dict[str, object]], *, now: float, zone: ZoneInfo) -> str:
    """Name the last finished step without claiming a current action."""
    latest = next((event for event in reversed(events)
                   if event.get("event_type") in ("pass_finished", "activity_finished")), dict[str, object]())
    if not latest:
        return "Director's current step not recorded"
    when = event_time(latest, now=now, zone=zone)
    if latest.get("event_type") == "pass_finished":
        role = str(latest.get("pass_kind", ""))
        if not role:
            identity = latest.get("pass_instance_id")
            role = next((str(event.get("pass_kind", "")) for event in reversed(events)
                         if event.get("event_type") == "pass_started" and event.get("pass_instance_id") == identity), "")
        label = role_words(role, "Worker")
    else:
        label = single_spaced(str(latest.get("activity_text") or latest.get("activity_label") or "Director activity"))
    return f"{label} finished at {when}; director's next step not recorded"


def resource_wait_task(work: str, wait: phase_waits.PhaseWait, *, unit: str,
                       snapshot: staff.StaffSnapshot, now: float, zone: ZoneInfo) -> TaskLine:
    """Count a resource held by the same unit as the unit's own work."""
    own = False
    if isinstance(wait.holder, phase_waits.NamedWaitHolder):
        member = snapshot.by_member_reference(wait.holder.label)
        own = (member.name if member is not None else wait.holder.label) == unit
    return TaskLine(work, wait_state_text(wait, snapshot=snapshot, now=now, zone=zone), "own_wait" if own else "waiting")


def worker_tasks(work: str, event: dict[str, object], worker: census.CensusWorker) -> tuple[TaskLine, ...]:
    """Describe the worker's recorded work."""
    role = role_words(str(event.get("pass_kind", "")), worker.name)
    runs = [run for run in worker.runs if run.state == "running"]
    if runs:
        return tuple(TaskLine(work, f"{role} runs {run.label}", "running") for run in runs)
    if any(run.state == "finished_queued" for run in worker.runs):
        return (TaskLine(work, "Worker finished; director has not read the result", "result"),)
    if worker.runs:
        return (TaskLine(work, "Worker activity not recorded", "unexplained"),)
    if worker.status == "busy":
        return (TaskLine(work, f"{role} runs it", "running"),)
    return ()


def as_built_tasks(events: list[dict[str, object]], workers: tuple[census.CensusWorker, ...]) -> tuple[TaskLine, ...]:
    """Show the run's open as-built passes."""
    work = pass_recorder.AS_BUILT_TITLE
    tasks: list[TaskLine] = []
    for event in open_passes(events):
        if event.get("phase_id") != pass_recorder.AS_BUILT_PHASE:
            continue
        worker = next((row for row in workers if row.staff_id == event.get("worker_id")), None)
        observed = worker_tasks(work, event, worker) if worker is not None else ()
        tasks.extend(observed or (TaskLine(work, "Worker activity not recorded", "unexplained"),))
    return tuple(tasks)


def phase_tasks(phase: phase_table.OpenPhase, events: list[dict[str, object]], *, unit: str,
                workers: tuple[census.CensusWorker, ...], snapshot: staff.StaffSnapshot,
                now: float, zone: ZoneInfo) -> tuple[TaskLine, ...]:
    """Join the selected phase's passes, workers, activities, and waits."""
    instance = [event for event in events if event.get("phase_instance_id") == phase.instance_id]
    passes = open_passes(instance)
    waits = phase_waits.phase_waits(events, phase.instance_id)
    work = work_name(phase.phase, phase.title)
    tasks: list[TaskLine] = []
    used_waits: set[int] = set()
    matched: set[staff.StaffId] = set()
    for event in passes:
        worker_id = event.get("worker_id")
        worker = next((row for row in workers if row.staff_id == worker_id), None)
        if worker is None:
            worker = next((row for row in workers if row.staff_id not in matched
                           and isinstance(row.assignment, census.CensusPass)
                           and row.assignment.phase == phase.instance_id), None)
        if worker is None or worker.staff_id in matched:
            continue
        matched.add(worker.staff_id)
        worker_waits = [(index, wait) for index, wait in enumerate(waits)
                        if wait.pass_instance_id and wait.pass_instance_id == event.get("pass_instance_id")]
        if worker_waits:
            for index, wait in worker_waits:
                tasks.append(resource_wait_task(work, wait, unit=unit, snapshot=snapshot, now=now, zone=zone))
                used_waits.add(index)
            continue
        tasks.extend(worker_tasks(work, event, worker))
    for index, wait in enumerate(waits):
        if index not in used_waits:
            tasks.append(resource_wait_task(work, wait, unit=unit, snapshot=snapshot, now=now, zone=zone))
    activities = director_activities(instance)
    director_waits = any(not wait.pass_instance_id for wait in waits)
    if activities and not director_waits:
        for activity in activities:
            action = re.sub(r"^phase " + re.escape(phase.phase) + r" review\b", "reviews it", activity.rstrip("."))
            tasks.append(TaskLine(work, f"Director {action}", "running"))
    if not tasks:
        tasks.append(TaskLine(work, finished_step_text(instance, now=now, zone=zone), "unexplained"))
    tasks = list(dict.fromkeys(tasks))
    if phase.eta_trail:
        promise = phase.eta_trail[-1][0]
        eta = f"; ETA {short_time(promise, now=now, zone=zone)}"
        if now > promise.timestamp():
            eta += f", late {elapsed_text(now - promise.timestamp())}"
        first = next((index for index, task in enumerate(tasks) if task.kind == "running"), 0)
        tasks[first] = TaskLine(tasks[first].work, tasks[first].state_text + eta, tasks[first].kind)
    return tuple(tasks)


def _list_next(queue: UnitListWork, unit_waits: Sequence[phase_waits.UnitWait],
               now: float, zone: ZoneInfo) -> NextWork:
    from scripts.production import owner_work
    from scripts.production.list_records import ItemState
    from scripts.production.work_read import WorkAction, WorkCase

    waits = {wait.target: wait for wait in unit_waits}
    targets: set[str] = set()
    items: list[WorkItem] = []
    first: ReadyNext | BlockedNext | NoNextWork = NoNextWork()
    for row in queue.rows:
        target = str(row.item.number)
        design = row.action in (WorkAction.TAKE_DESIGN, WorkAction.CONTINUE_DESIGN)
        if row.item.id in queue.open_items or (row.state not in (ItemState.WORKING, ItemState.QUEUED) and not design):
            continue
        work = f"{row.item.id} {row.item.title}"
        state = "Ready" if row.case is WorkCase.READY else owner_work.reason_text(row)
        if not state:
            state = owner_work.action_text(row).replace("-", " ").capitalize() if design else row.state.value
        if target in waits:
            wait = waits[target]
            targets.add(target)
            state = unit_wait_state(wait, now=now, zone=zone)
            if isinstance(first, NoNextWork):
                first = BlockedNext(unit_wait_reason(wait, target), wait)
        elif row.action is not WorkAction.NOTHING:
            if not isinstance(first, ReadyNext):
                first = ReadyNext(work)
        elif isinstance(first, NoNextWork):
            first = BlockedNext(state)
        items.append(WorkItem(work, state))
    return NextWork(tuple(items), NoPlanNext(), "Nothing queued", first, frozenset(targets), from_list=True)


def next_work(queue: UnitWork, record: object, *, open_ids: tuple[str, ...],
              read_plan: Callable[[Path], list[plan_history.PlanPhase]],
              wait_state: Callable[[str], DependencyState], dependency_land: Callable[[str], land_queue.LandView],
              now: float, zone: ZoneInfo, unit_waits: Sequence[phase_waits.UnitWait] = (), unit: str = "",
              events: Sequence[dict[str, object]] = (), facts: UnitTaskFacts) -> NextWork:
    """Name every pending task from the cached plan, run, and queue."""
    if isinstance(queue, UnitListWork):
        return _list_next(queue, unit_waits, now, zone)
    fields = record_fields(record)
    rows = facts.plan_rows
    phase_ids = tuple(dict.fromkeys((*open_ids, *(row.get("phase", "") for row in rows))))
    path = fields.get("plan", "")
    has_pending = any(row.get("status") not in ("done", "running", "open")
                      and row.get("phase") not in open_ids for row in rows)
    details = {row["id"]: row for row in read_plan(Path(path))} if path and has_pending else {}
    waits = {wait.target: wait for wait in unit_waits}
    targets: set[str] = set()
    items: list[WorkItem] = []
    queue_ids: set[str] = set()
    first: ReadyNext | BlockedNext | NoNextWork | NextUnavailable = NoNextWork()
    if isinstance(queue, UnitWorkQueue):
        for item in queue.items:
            target = item.text.partition(":")[0]
            colon = ":" in item.text
            target = target.strip()
            if colon and target in open_ids:
                continue
            queue_ids.add(target)
            found = wait_state(item.after) if item.after else None
            entry = queued_text(item, found, dependency_land(item.after), now=now, zone=zone, unit=unit, phase_ids=phase_ids)
            finished = finished_queue_activity(target, events)
            if finished:
                when = event_time(finished, now=now, zone=zone)
                entry = WorkItem("Not recorded", f"The queue still lists {target}, which finished at {when}; the director must clear it")
            if colon and target in waits:
                targets.add(target)
                entry = WorkItem(entry.work, unit_wait_state(waits[target], now=now, zone=zone))
            if not items:
                if target in waits:
                    first = BlockedNext(unit_wait_reason(waits[target], target), waits[target])
                elif isinstance(found, CheckpointRepositoryUnavailable | DependencyHistoryUnavailable):
                    first = NextUnavailable()
                elif item.after and not isinstance(found, waits_on.OnMain):
                    first = BlockedNext(entry.state_text)
                else:
                    first = ReadyNext(entry.work)
            items.append(entry)
    pending: list[WorkItem] = []
    done = {row.get("phase") for row in rows if row.get("status") == "done"}
    for row in rows:
        target = row.get("phase", "")
        if row.get("status") in ("done", "running", "open") or target in open_ids or target in queue_ids:
            continue
        text = "Not started"
        unavailable_dependency = False
        detail = details.get(target)
        if detail is not None:
            dependencies = dict.fromkeys(dependency.removeprefix(unit + "/")
                                         for dependency in detail.get("depends_on", ()))
            dependency_lines: list[str] = []
            for dependency in dependencies:
                if dependency in done:
                    continue
                reference = dependency if "/" in dependency else f"{unit}/{dependency}"
                found = wait_state(reference)
                unavailable_dependency |= isinstance(found, CheckpointRepositoryUnavailable | DependencyHistoryUnavailable)
                if not isinstance(found, waits_on.OnMain):
                    dependency_lines.append(dependency_state_text(dependency, unit, found, dependency_land(reference),
                                                                  now=now, zone=zone, phase_ids=phase_ids))
            if dependency_lines:
                text = "\n".join(dependency_lines)
            elif condition := detail.get("waits_for", ""):
                condition = re.sub(r"\([^)]*\bis met:[^)]*\)\s*", "", condition)
                text = f"Waits for {condition.rstrip().rstrip('.')}"
        if target in waits:
            targets.add(target)
            text = unit_wait_state(waits[target], now=now, zone=zone)
        work = work_name(target, row.get("title", ""))
        if not items and not pending:
            if unavailable_dependency and target not in waits:
                first = NextUnavailable()
            else:
                first = BlockedNext(text, waits.get(target, phase_waits.NO_UNIT_WAIT)) if text != "Not started" else ReadyNext(work)
        pending.append(WorkItem(work, text))
    if isinstance(queue, UnreadableWorkQueue):
        first = NextUnavailable()
    complete = facts.plan_source == PlanSource.READABLE and all(row.get("status") == "done" for row in rows)
    empty = "Nothing queued; the plan is complete" if complete else "The director has not chosen the next task"
    if isinstance(queue, UnreadableWorkQueue):
        empty = "Queue unavailable; next task not recorded"
    return NextWork(tuple(items), pending[0] if pending else NoPlanNext(), empty, first,
                    frozenset(targets), tuple(pending[1:]), complete)



def hold_text(member: staff.StaffRow, *, now: float, zone: ZoneInfo) -> str:
    """Describe a recorded pause or stop."""
    hold = member.paused if isinstance(member.paused, staff.Paused) else member.exited
    if isinstance(hold, staff.Active):
        return ""
    try:
        since = short_time(datetime.fromisoformat(hold.since), now=now, zone=zone)
    except ValueError:
        since = hold.since or "start not recorded"
    verb = "paused" if isinstance(hold, staff.Paused) else "stopped"
    actor = f"{hold.by.strip()} {verb} this unit" if hold.by.strip() else f"The unit is {verb}"
    return f"{actor}: {hold.why.strip() or 'reason not recorded'}; since {since}"


def item_rows(label: str, entries: Sequence[WorkItem | TaskLine], *, numbered: bool = False) -> list[tuple[str, ...]]:
    """Label work entries before the table wraps their cells."""
    if not entries:
        return []
    rows: list[tuple[str, ...]] = []
    for index, entry in enumerate(entries, 1):
        name = f"{label} {index}" if numbered or len(entries) > 1 and label != "Also" else label
        rows.append((name, entry.work, state_sentence(entry.state_text)))
    return rows


def state_sentence(text: str) -> str:
    """Join state lines in one task cell before the approved continuation wrap."""
    parts = [line.strip().rstrip(".") for line in text.splitlines() if line.strip()]
    return "; ".join(parts[:1] + [part[:1].lower() + part[1:] if part[1:2].islower() else part for part in parts[1:]])


def unit_block(state: UnitBoardState, *, columns: int | None) -> str:
    """Render the unit's current tasks, merge groups, and next work."""
    machine = f" ({state.machine})" if state.machine else ""
    running = [task for task in state.tasks if task.kind == "running"]
    other = [task for task in state.tasks if task.kind != "running"]
    current: list[WorkItem | TaskLine] = [*running, *state.merge.entries, *other]
    if state.current_work:
        current.sort(key=lambda entry: entry.work != state.current_work)
    states: dict[str, list[str]] = {}
    for entry in current:
        lines = states.setdefault(entry.work, [])
        for line in entry.state_text.splitlines():
            if line not in lines:
                lines.append(line)
    current = [WorkItem(work, "\n".join(lines)) for work, lines in states.items()]
    current.extend(state.merge.reported_checkpoints)
    next_item = state.next_work
    pending = list(next_item.queue)
    if isinstance(next_item.plan, WorkItem):
        pending.append(next_item.plan)
    pending.extend(next_item.later)
    if (not current and not state.workers_unavailable and pending
            and isinstance(next_item.first, BlockedNext) and state.fallback == next_item.first.reason):
        current.append(pending.pop(0))
    if state.nothing_to_do:
        text = "The plan is complete and the queue is empty" if next_item.plan_complete else "No plan or queued work"
        current = [WorkItem("Nothing to do", next_item.empty if next_item.from_list else text)]
    if not current and not state.workers_unavailable:
        current.append(WorkItem("Not recorded", "Director shell work cannot be verified"
                                if state.director_work_unknown else state.fallback))
    if state.workers_unavailable:
        current.append(WorkItem("Not recorded", "Workers unavailable; who runs cannot be determined"))
    if state.no_workers:
        current.append(WorkItem("Not recorded", "Workers cannot start because no-worker mode is on"))
    rows = item_rows("Now", current[:1])
    rows.extend(item_rows("Also", current[1:]))
    if pending:
        rows.extend(item_rows("Next", pending[:1]))
        rows.extend(item_rows("Later", pending[1:]))
    elif not state.nothing_to_do:
        rows.extend(item_rows("Next", (WorkItem("Not recorded", next_item.empty),)))
    rows.extend(("Stopped", entry.work, entry.state_text) for entry in state.stopped)
    headers, rows = display_cells.wrapped(("Item", "Work", "State"), rows, columns, keep=(0, 1, 2))
    lines = [f"**{state.name}**{machine} — {state.bucket}", "",
             "| " + " | ".join(display_cells.escaped(header) for header in headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    lines.extend("| " + " | ".join(display_cells.escaped(cell) for cell in row) + " |" for row in rows)
    return "\n".join(lines)


class RepositoryEvidence:
    """One repository's merge records and cached checkpoint decisions for this render."""

    def __init__(self, repository: Path) -> None:
        self.repository: Path = repository
        self.land: land_queue.LandView = land_queue.land_view(repository)
        self.phase_merges: dict[tuple[str, str], waits_on.PhaseMerge] = waits_on.landed_phases(repository)
        self.identities: frozenset[waits_on.CommitIdentity] = waits_on.main_commit_identities(repository)
        self.main_states: dict[str, bool] = {}

    def on_main(self, commit: str) -> bool:
        """Share the ancestry and copied-checkpoint decision across all board uses."""
        key = commit.lower()
        if key not in self.main_states:
            self.main_states[key] = (waits_on.on_main(self.repository, commit)
                                     or waits_on.copied_on_main(self.repository, commit, self.identities))
        return self.main_states[key]

    def names_checkpoint(self, unit: str, phase: str, commit: str) -> bool:
        merge = self.phase_merges.get((unit, phase))
        return merge is not None and commit.lower().startswith(merge.checkpoint_commit.lower())


def phase_dependency(events: list[dict[str, object]], phase: str) -> waits_on.PhaseSent | waits_on.PhaseOpen | waits_on.PhaseNotStarted:
    """Read the checkpoint from the latest attempt of the phase."""
    instance = next((event.get("phase_instance_id") for event in reversed(events)
                     if event.get("event_type") == "phase_started" and event.get("phase_id") == phase), None)
    if instance is None:
        return waits_on.PhaseNotStarted()
    attempt: list[dict[str, object]] = []
    completed = False
    for event in events:
        if event.get("phase_instance_id") != instance:
            continue
        kind = event.get("event_type")
        if not completed or kind == "checkpoint":
            attempt.append(event)
        if kind == "phase_finished" and event.get("status") == "completed":
            completed = True
    sent = phase_sent_work(attempt)
    if isinstance(sent, SentCommit):
        hold = next((wait for wait in phase_waits.unit_waits(events) if wait.target == phase), phase_waits.NO_UNIT_WAIT)
        return waits_on.PhaseSent(sent.commit, hold)
    return waits_on.PhaseOpen(None)


def table(units: list[live_units.LiveUnit], records: dict[str, object], *,
          now: float | None = None, zone: ZoneInfo | None = None,
          snapshot: staff.StaffSnapshot | None = None, census_read: census.Census | census.CensusFailed,
          columns: int | None = None, repository: Path = REPOSITORY) -> str:
    """Build each unit's state once for its status row, block and summary bucket."""
    snapshot = plan_history.staff_record() if snapshot is None else snapshot
    now = pass_recorder.now_epoch() if now is None else now
    zone = user_zone() if zone is None else zone
    view = census_view(census_read)
    evidence: dict[Path, RepositoryEvidence] = {}

    def repository_evidence(source: Path) -> RepositoryEvidence:
        if source not in evidence:
            evidence[source] = RepositoryEvidence(source)
        return evidence[source]

    current_evidence = repository_evidence(repository)
    recorded_land = current_evidence.land._replace(carried_running=frozenset(), carried_line={})
    results = {checkpoint_result_key(row): row for row in recorded_land.results.values()}
    landed_checkpoints = {(row["unit"], row["phase"]): row["commit"] for row in results.values() if row["landed"]}
    pending_results = {commit: row for commit, row in recorded_land.results.items() if not row["landed"]}
    run_histories: dict[Path, plan_history.CompleteRunHistory | plan_history.IncompleteRunHistory] = {}
    plans: dict[Path, list[plan_history.PlanPhase]] = {}
    plan_failures: dict[Path, OSError | UnicodeError] = {}
    moved = {unit.member.id for unit in units if isinstance(unit.member, staff.StaffRow)
             and unit_queue_map.moved(unit.member.id)}
    list_queues = _list_queues(moved)
    wait_states: dict[tuple[Path | CheckpointRepositoryUnavailable, str], tuple[DependencyState, land_queue.LandView]] = {}
    dependency_members = {row.name: row for row in staff.active(snapshot, "unit")}
    unit_repositories: dict[staff.StaffId, Path | CheckpointRepositoryUnavailable] = {}
    destination_repositories: dict[str, Path | CheckpointRepositoryUnavailable] = {}
    common_directories: dict[Path, Path] = {}
    try:
        common_directories[git_files.locate(repository).common_dir] = repository
    except (OSError, ValueError, RuntimeError):
        pass

    def checkout_source(path: Path) -> Path | CheckpointRepositoryUnavailable:
        if path == repository:
            return repository
        try:
            checkout = git_files.locate(path)
        except (OSError, ValueError, RuntimeError):
            return CheckpointRepositoryUnavailable()
        return common_directories.setdefault(checkout.common_dir, checkout.toplevel)

    def read_history(path: Path) -> plan_history.CompleteRunHistory | plan_history.IncompleteRunHistory:
        if path not in run_histories:
            run_histories[path] = plan_history.read_run_history(path)
        return run_histories[path]

    def read_plan(path: Path) -> list[plan_history.PlanPhase]:
        if path not in plans:
            try:
                plans[path] = plan_history.plan_phases(path)
            except (OSError, UnicodeError) as error:
                plans[path] = []
                plan_failures[path] = error
        return plans[path]

    def member_repository(member: staff.StaffRow) -> Path | CheckpointRepositoryUnavailable:
        if member.id not in unit_repositories:
            tree = member.worktree
            unit_repositories[member.id] = (checkout_source(tree.path)
                                            if isinstance(tree, staff.PresentWorktree) and local_worktree_exists(tree)
                                            else CheckpointRepositoryUnavailable())
        return unit_repositories[member.id]

    def checkpoint_source(result: land_runs.LandResult | None,
                          source: Path | CheckpointRepositoryUnavailable) -> Path | CheckpointRepositoryUnavailable:
        if isinstance(source, Path) or result is None or not (destination := result.get("production")):
            return source
        if destination not in destination_repositories:
            try:
                destination_repositories[destination] = checkout_source(read_production(destination, record=snapshot).checkout)
            except (OSError, ValueError, Refusal):
                destination_repositories[destination] = CheckpointRepositoryUnavailable()
        return destination_repositories[destination]

    def checkpoint_merged(unit: str, phase: str, commit: str, source: Path | CheckpointRepositoryUnavailable) -> bool:
        result = results.get((unit, phase, commit.lower()))
        if result is not None and result["landed"]:
            return True
        source = checkpoint_source(result, source)
        target = repository_evidence(source) if isinstance(source, Path) else current_evidence
        return target.names_checkpoint(unit, phase, commit) or isinstance(source, Path) and target.on_main(commit)

    def pending_land_at(source: Path | CheckpointRepositoryUnavailable) -> land_queue.LandView:
        land = repository_evidence(source).land if isinstance(source, Path) else recorded_land
        return land._replace(results=pending_results)

    history = unit_run_history(snapshot)
    newest = {unit_id: starts[0] for unit_id, starts in history.items()}

    def latest_attempt(member: staff.StaffRow, phase: str) -> (
            waits_on.PhaseSent | waits_on.PhaseOpen | waits_on.PhaseNotStarted | DependencyHistoryUnavailable):
        starts = history.get(member.id, ())
        if not starts:
            return DependencyHistoryUnavailable() if isinstance(member.run, staff.OpenRun) else waits_on.PhaseNotStarted()
        current = starts[0]
        if isinstance(member.run, staff.OpenRun) and _open_history(member) not in (None, current.path):
            return DependencyHistoryUnavailable()
        for run in starts:
            if run.started > current.started:
                continue
            run_history = read_history(run.path)
            if isinstance(run_history, plan_history.IncompleteRunHistory):
                return DependencyHistoryUnavailable()
            attempt = phase_dependency(run_history.events, phase)
            if not isinstance(attempt, waits_on.PhaseNotStarted):
                return attempt
        return waits_on.PhaseNotStarted()

    def dependency(after: str, source: Path | CheckpointRepositoryUnavailable) -> tuple[DependencyState, land_queue.LandView]:
        unit_name, slash, phase = after.partition("/")
        member = dependency_members.get(unit_name) if slash and phase else None
        if member is not None:
            source = member_repository(member)
        key = (source, after)
        if key not in wait_states:
            land = recorded_land
            found: DependencyState = source if isinstance(source, CheckpointRepositoryUnavailable) else waits_on.NotFound()
            if member is not None:
                observed = latest_attempt(member, phase)
                found = observed
                if isinstance(observed, waits_on.PhaseSent):
                    commit = observed.commit
                    if checkpoint_merged(unit_name, phase, commit, source):
                        found = waits_on.OnMain(commit)
                    else:
                        result = results.get((unit_name, phase, commit.lower()))
                        target = checkpoint_source(result, source)
                        land = pending_land_at(target)
                        if (isinstance(target, CheckpointRepositoryUnavailable)
                                and isinstance(observed.wait, phase_waits.NoUnitWait)
                                and isinstance(land_queue.land_state(land, commit), land_queue.NotInLine | land_queue.LineUnused)):
                            found = target
                elif isinstance(observed, waits_on.PhaseNotStarted):
                    commit = landed_checkpoints.get((unit_name, phase), "")
                    if not commit and isinstance(source, Path):
                        named = repository_evidence(source).phase_merges.get((unit_name, phase))
                        if named is not None:
                            commit = named.checkpoint_commit
                    if commit and checkpoint_merged(unit_name, phase, commit, source):
                        found = waits_on.OnMain(commit)
            elif isinstance(source, Path):
                target = repository_evidence(source)
                land = target.land
                commit = waits_on.commit_of(source, after)
                if commit:
                    found = waits_on.OnMain(commit) if target.on_main(commit) else waits_on.NotOnMain(commit)
            wait_states[key] = found, land
        return wait_states[key]

    checkpoints, problems = checkpoint_store.read_all(stall_watch_state_dir())
    stored_checkpoints: dict[str, list[checkpoint_store.Checkpoint]] = {}
    for problem in problems:
        print(f"unit_phases: checkpoint file: {problem}", file=sys.stderr)
    for checkpoint in checkpoints:
        if checkpoint.reported is not None:
            stored_checkpoints.setdefault(checkpoint.unit_id, []).append(checkpoint)

    machines = display_cells.machine_column([unit.machine for unit in units])
    owner_machine = remote.local_machine()
    no_workers = quota_state.no_worker_mode()
    states: list[UnitBoardState] = []
    unavailable: list[str] = []
    table_rows: list[tuple[str, ...]] = []
    show_plan_eta = False
    for index, unit in sorted(enumerate(units), key=lambda pair: pair[1].unit.casefold()):
        record = records.get(unit.unit)
        progress_record = record
        member = unit.member
        source = member_repository(member) if isinstance(member, staff.StaffRow) else repository
        unit_evidence = repository_evidence(source) if isinstance(source, Path) else current_evidence
        repository_available = isinstance(source, Path)
        land = unit_evidence.land if repository_available else recorded_land
        on_main: Callable[[str], bool] = unit_evidence.on_main if repository_available else lambda _commit: False
        status = director_status(unit)
        busy = status == "busy"
        run_events: list[dict[str, object]] = []
        active_run = False
        phases: tuple[phase_table.OpenPhase, ...] = ()
        queue: UnitWork = UnreadableWorkQueue()
        workers: tuple[census.CensusWorker, ...] = ()
        hold = ""
        if isinstance(member, staff.StaffRow):
            queue = read_work_queue(member.id, list_queues=list_queues)
            if member.id in moved:
                record = progress_record = BoardPlanRecord()
            hold = hold_text(member, now=now, zone=zone)
            run = newest.get(member.id)
            if run is not None:
                history_read = read_history(run.path)
                run_events = history_read.events
                if isinstance(history_read, plan_history.IncompleteRunHistory):
                    unavailable.append(f"run history for {unit.unit}")
                open_phases: list[dict[str, object]] = []
                if (isinstance(member.run, staff.OpenRun) and _open_history(member) in (None, run.path)
                        and not run_is_finished(run_events)):
                    active_run = True
                    try:
                        open_phases = recorder_state.read_open_phases(member.run.path)
                    except (OSError, ValueError) as error:
                        unavailable.append(f"run phases for {unit.unit}")
                        session_staff.report_anomaly(str(error))
                planless = not plan_phase_rows(record_fields(record))
                if planless and member.id not in moved:
                    open_ids = {value for phase in open_phases if isinstance(value := phase.get("id"), str)}
                    record = fallback_plan(member, run, open_ids, record, read_plan=read_plan)
                plan_path = record_fields(record).get("plan", "")
                if Path(plan_path) in plan_failures:
                    error = plan_failures[Path(plan_path)]
                    if (isinstance(error, FileNotFoundError) and isinstance(member.worktree, staff.PresentWorktree)
                            and local_worktree_exists(member.worktree)):
                        record = {"plan": plan_path}
                    else:
                        record = {**record_fields(record), "unavailable": str(error)}
                if open_phases:
                    if isinstance(queue, UnitListWork):
                        queue = UnitListWork(queue.rows, frozenset(
                            item for phase in open_phases if isinstance(item := phase.get("item"), str)))
                    plan_path = record_fields(record).get("plan", "")
                    built = phase_table.build_run(
                        Path(plan_path), run_events, open_instance_ids=recorder_state.open_instance_ids(open_phases),
                    )
                    positions: dict[str, int] = {row.get("phase", ""): position
                                                 for position, row in enumerate(plan_phase_rows(record_fields(record)))}
                    phases = tuple(sorted((phase for phase in built.phases if isinstance(phase, phase_table.OpenPhase)),
                                          key=lambda phase: positions.get(phase.phase, len(positions))))
                    if planless:
                        progress_record = built
            if isinstance(view, CensusView) and member.id in view.workers:
                workers = view.workers[member.id]
        rows, plan_eta = status_rows(unit.unit, status, (machines[index],) if machines else (), progress_record, run_events,
                                     phases, land, now=now, zone=zone)
        table_rows.extend(rows)
        show_plan_eta = show_plan_eta or plan_eta
        facts = task_facts(record, run_events)
        latest_attempts = {attempt.phase: attempt for attempt in facts.attempts}
        dropped = {phase for phase, attempt in latest_attempts.items() if attempt.outcome == "dropped"}
        titles = {row.get("phase", ""): row.get("title", "") for row in facts.plan_rows}
        for attempt in facts.attempts:
            if attempt.phase not in titles or not titles[attempt.phase]:
                titles[attempt.phase] = attempt.title
        owner = snapshot.parent_of(member) if isinstance(member, staff.StaffRow) else None
        production_name = owner.name if owner is not None else ""
        open_sent = {phase.phase: phase_sent_work([
            event for event in run_events if event.get("phase_instance_id") == phase.instance_id])
                     for phase in phases if phase.phase not in dropped}
        waits = [wait for wait in phase_waits.unit_waits(run_events) if wait.target not in dropped]
        done = {phase: sent for phase, sent in completed_unit_phases(run_events).items() if phase not in dropped}
        merged_phases = {phase for phase, sent in (done | open_sent).items() if isinstance(sent, SentCommit)
                         and checkpoint_merged(unit.unit, phase, sent.commit, source)}
        open_sent.update((phase, sent) for phase, sent in done.items()
                         if phase not in open_sent and phase not in merged_phases and isinstance(sent, SentCommit))
        waits = [wait for wait in waits if wait.target not in merged_phases]
        for wait in waits:
            if (wait.target in done and wait.target not in open_sent
                    and not isinstance(done[wait.target], SentCommit)):
                open_sent[wait.target] = done[wait.target]
        destination_lands: dict[str, RecordedDestinationLand] = {}
        if not repository_available:
            for phase, sent in open_sent.items():
                if phase in merged_phases or not isinstance(sent, SentCommit):
                    continue
                result = results.get((unit.unit, phase, sent.commit.lower()))
                if result is not None and isinstance(target := checkpoint_source(result, source), Path):
                    destination_lands[phase] = RecordedDestinationLand(result.get("production", ""), pending_land_at(target))
        merge = unit_lands(unit.unit, land, open_sent=open_sent, now=now, zone=zone, on_main=on_main,
                           unit_waits=waits, done_ids=tuple(done), phase_titles=tuple(titles.items()),
                           production=production_name, merged_ids=frozenset(merged_phases), dropped_ids=dropped,
                           repository_available=repository_available, destination_lands=destination_lands,
                           checkpoint_merged=lambda phase, commit: checkpoint_merged(unit.unit, phase, commit, source),
                           stored=stored_checkpoints.get(member.id, ()) if isinstance(member, staff.StaffRow) else ())
        open_ids = tuple(phase.phase for phase in phases)
        if not isinstance(queue, UnitListWork):
            open_ids = tuple(dict.fromkeys((*open_ids, *(attempt.phase for attempt in facts.attempts))))
        next_item = next_work(queue, record, open_ids=open_ids, read_plan=read_plan,
                              wait_state=lambda after: dependency(after, source)[0],
                              dependency_land=lambda after: dependency(after, source)[1], now=now, zone=zone,
                              unit_waits=tuple(wait for wait in waits if wait.target not in merge.wait_targets),
                              unit=unit.unit, events=run_events, facts=facts)
        tasks = tuple(task for phase in phases if isinstance(open_sent[phase.phase], NoSentWork)
                      for task in phase_tasks(phase, run_events, unit=unit.unit, workers=workers, snapshot=snapshot,
                                               now=now, zone=zone))
        if active_run:
            tasks += as_built_tasks(run_events, workers)
        shells = _director_shells(view, unit, owner_machine)
        shell_work_unproved = isinstance(shells, UnprovedDirectorShellWork)
        if not shell_work_unproved:
            tasks += tuple(TaskLine(shell.name.strip() or "Unnamed background command",
                                    "Runs in the background", "running") for shell in shells)
        tasks += tuple(TaskLine(wait.target, unit_wait_state(wait, now=now, zone=zone), "unit_wait")
                       for wait in waits if wait.target not in merge.wait_targets | next_item.wait_targets)
        open_instances = {phase.instance_id for phase in phases}
        open_events = [event for event in run_events if event.get("phase_instance_id") in open_instances]
        fallback = hold or finished_step_text(open_events, now=now, zone=zone)
        if not hold and isinstance(next_item.first, BlockedNext):
            fallback = next_item.first.reason
        readable = (not isinstance(queue, UnreadableWorkQueue) and "unavailable" not in record_fields(record)
                    and not isinstance(view, census.CensusFailed))
        if "unavailable" in record_fields(record):
            unavailable.append(f"plan for {unit.unit}")
        current = max((phase for phase in phases if isinstance(open_sent[phase.phase], NoSentWork)),
                      key=lambda phase: phase.started, default=None)
        current_work = work_name(current.phase, current.title) if current is not None else ""
        states.append(UnitBoardState(unit.unit, machines[index] if machines else "", tasks, next_item, merge,
                                     fallback, bool(hold), busy, bool(phases), readable,
                                     isinstance(view, census.CensusFailed), no_workers, past_tasks(facts), current_work,
                                     owner=unit.owner, director_work_unknown=shell_work_unproved))
    buckets = ("working", "waiting to merge", "waiting on other work", "idle", "unknown")
    counts = {bucket: sum(state.bucket == bucket for state in states) for bucket in buckets}
    summary = " · ".join(f"{bucket} {counts[bucket]}" for bucket in buckets if bucket != "unknown" or counts[bucket])
    summary += f" · {len(states)} units"
    if unavailable:
        summary += "\nUnavailable sources · " + ", ".join(dict.fromkeys(unavailable)) + "."
    if not states:
        return summary
    return "\n\n".join((summary, status_table(table_rows, machines=bool(machines), show_plan_eta=show_plan_eta,
                                                 columns=columns), *(unit_block(state, columns=columns) for state in states)))


def production_records(doc: Path) -> dict[str, object]:
    """Build phase facts once for each configured unit plan."""
    snapshot = plan_history.staff_record()
    resolver = session_staff.RowResolver(snapshot)
    records: dict[str, object] = {}
    plans: dict[Path, phase_table.PhaseRecord | dict[str, object]] = {}
    for member in unit_lookup.doc_units(doc, snapshot):
        if unit_queue_map.moved(member.id):
            continue
        try:
            tree = resolver.unit_worktree(member)
            config = resolver.unit_config(member)
            if not isinstance(tree, staff.PresentWorktree):
                records[member.name] = {"unavailable": "the worktree is not recorded"}
            elif not isinstance(config, unit_config.UnitConfig):
                records[member.name] = {"unavailable": ("configuration is unavailable"
                                                     if isinstance(config, session_staff.NoUnitConfig) else config.reason)}
            elif isinstance(config.plan, unit_config.PlanFile):
                path = (tree.path / config.plan.path).resolve()
                if path not in plans:
                    try:
                        plans[path] = phase_table.build_plan(path, resolver=resolver)
                    except phase_table.RemovedPlan as error:
                        plans[path] = {"plan": str(path)} if local_worktree_exists(tree) else {"unavailable": str(error)}
                    except phase_table.NoPlan as error:
                        plans[path] = {"unavailable": str(error)}
                records[member.name] = plans[path]
        except (OSError, ValueError) as error:
            records[member.name] = {"unavailable": str(error)}
    return records


def is_style_production(doc: Path) -> bool:
    try:
        return production_field(doc.read_text(encoding="utf-8").splitlines(), "Kind") == "style"
    except Refusal:
        return False


def style_ledger_paths(doc: Path, units: list[live_units.LiveUnit]) -> dict[str, Path]:
    """Resolve ledgers from the staff rows, even when phase records fail."""
    from scripts.style import style_ledger

    try:
        rows = {row.name: row for row in unit_lookup.doc_units(doc, plan_history.staff_record())}
    except (OSError, staff.StaffRefused) as error:
        print(f"unit_phases: {error}", file=sys.stderr)
        return {}
    paths: dict[str, Path] = {}
    for unit in units:
        row = rows.get(unit.unit)
        if (row is None or not isinstance(row.worktree, staff.PresentWorktree)
                or row.worktree.machine != remote.local_machine()):
            continue
        try:
            paths[unit.unit] = style_ledger.ledger_location(row.worktree.path).database
        except (OSError, ValueError) as error:
            print(f"unit_phases: {unit.unit}: {error}", file=sys.stderr)
    return paths


def send_anomalies(lines: tuple[str, ...]) -> None:
    """Send one notice; a delivery failure does not change the table result."""
    if not lines:
        return
    from scripts.production import duty_alert

    try:
        settings = conf.read("production")
        repeat_minutes = settings.number("units_anomaly_repeat_minutes")
        target = duty_alert.configured(settings, "unit_anomalies_to")
        message = "\n".join(lines)
        key = "unit-anomalies:" + hashlib.sha256(message.encode("utf-8")).hexdigest()[:12]
        done = subprocess.run(session_send.send_argv("--to", target.address, "--from", "unit_phases.py",
                               "--text", target.message(message),
                               "--key", key, "--repeat-minutes", f"{repeat_minutes:g}",
                               send_script=showrunners.SEND, urgent=False),
                              capture_output=True, text=True, check=False)
        if done.returncode:
            detail = " ".join(failure_detail(done).splitlines())
            print(f"anomaly: could not send unit anomalies to {target.address}: {detail}")
    except (OSError, conf.Unusable) as error:
        print(f"anomaly: could not send unit anomalies: {' '.join(str(error).splitlines())}")


def checkpoint_merge_checkout(name: str, snapshot: staff.StaffSnapshot) -> Path:
    row = staff.showrunner_owner(name, snapshot)
    if not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
        raise Refusal(f"{name}: no production document")
    doc = row.doc.path.resolve(strict=True)
    declared = optional_field(doc.read_text(encoding="utf-8").splitlines(), MERGE_CHECKOUT_FIELD)
    main = git_files.locate(doc.parent)
    checkout = main
    if isinstance(declared, FieldPresent):
        path = Path(cell_value(declared.text))
        if not path.is_absolute():
            raise Refusal(f"{doc}: the merge checkout must be an absolute path")
        checkout = git_files.at(resolve_saved_path(path))
        if main.git_dir != main.common_dir or git_files.head(main) != git_files.OnBranch("main"):
            raise Refusal(f"{main.toplevel}: expected the main checkout on main")
        if checkout.common_dir != main.common_dir:
            raise Refusal(f"{path}: expected a worktree of {main.toplevel}")
    if not isinstance(git_files.head(checkout), git_files.OnBranch):
        raise Refusal(f"{checkout.toplevel}: the Git checkout has a detached HEAD")
    return checkout.toplevel


def orphan_checkpoint_lines(checkpoints: Sequence[checkpoint_store.Checkpoint], snapshot: staff.StaffSnapshot,
                            *, now: float, zone: ZoneInfo) -> list[str]:
    unassigned: list[tuple[checkpoint_store.Checkpoint, str]] = []
    for checkpoint in checkpoints:
        member = snapshot.by_id(staff.StaffId(checkpoint.unit_id))
        if stranded_checkpoints.checkpoint_showrunner(member, snapshot) is None:
            unassigned.append((checkpoint, member.name if member is not None else checkpoint.unit_id))
    if not unassigned:
        return []
    try:
        stall_minutes = conf.read("showrunners").number("stall_minutes")
        overdue = [(checkpoint, name) for checkpoint, name in unassigned
                   if stranded_checkpoints.overdue(checkpoint, now, stall_minutes)]
        if not overdue:
            return []
        git_seconds = stranded_checkpoints.git_check_seconds()
        line = stranded_checkpoints.merge_rows()
    except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError) as error:
        session_staff.report_anomaly(f"checkpoint merge evidence: {error}")
        return []
    if line.rows is None or line.unknown_land:
        return []
    evidence = stranded_checkpoints.MergeEvidence(
        line.rows, line.deferred_repositories, lambda name: checkpoint_merge_checkout(name, snapshot),
        session_staff.report_anomaly)
    lines: list[str] = []
    for checkpoint, name in overdue:
        try:
            repository = resolve_saved_path(checkpoint.repository)
            deadline = time.monotonic() + git_seconds
            if evidence.deferred(repository, deadline) or evidence.carried(repository, checkpoint.commit, deadline):
                continue
            if checkpoint.reported is None:
                stranded_checkpoints.require_checkpoint_commit(repository, checkpoint.commit, deadline)
                main = stranded_checkpoints.local_main(repository, deadline)
                if main is not None and stranded_checkpoints.contains(repository, checkpoint.commit, main, deadline):
                    continue
        except stranded_checkpoints.CheckpointScopeUnavailable as error:
            session_staff.report_anomaly(f"{checkpoint.repository}: {error}")
            return []
        except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError, TypeError) as error:
            session_staff.report_anomaly(f"{name} phase {checkpoint.phase}: {error}")
            continue
        when = event_time({"timestamp_epoch": checkpoint.time}, now=now, zone=zone)
        reported = event_time({"timestamp_epoch": checkpoint.reported}, now=now, zone=zone)
        status = f"reported {reported}" if checkpoint.reported is not None else "report pending"
        lines.append(f"{name} phase {checkpoint.phase}: checkpoint {checkpoint.commit[:9]} at {when}; {status}")
    return lines


def _own_production() -> str:
    name = showrunners.own_name()
    if not name:
        print("unit_phases: this session is no production's showrunner; pass --production <staff name>", file=sys.stderr)
    return name


def main(arguments: list[str], columns: int | None = None) -> int:
    match arguments:
        case ["--help"] | ["-h"]:
            print("usage: unit_phases.py [--production <staff name>]")
            return 0
        case ["--production", name]:
            pass
        case []:
            name = _own_production()
            if not name:
                return 1
        case _:
            print("usage: unit_phases.py [--production <staff name>]", file=sys.stderr)
            return 2
    with session_staff.anomalies() as rendering_lines, herdr.observation_snapshot():
        try:
            snapshot = staff.snapshot()
            with plan_history.history_snapshot(snapshot):
                production = read_production(name, record=snapshot)
                doc = production.doc
                style = is_style_production(doc)
                with ThreadPoolExecutor(max_workers=3) as reads:
                    tiles = None if style else reads.submit(copy_context().run, census.read)
                    sessions = reads.submit(copy_context().run, live_units.read_units, name, record=snapshot,
                                            check=staff_sources.CodexProcessThreads().check)
                    records = (cast(dict[str, object], json.loads(phase_table.show_production(doc)))
                               if style else production_records(doc))
                    listing = sessions.result()
                    try:
                        census_read = tiles.result() if tiles is not None else census.CensusFailed("style production")
                    except (OSError, ValueError) as error:
                        census_read = census.CensusFailed(f"Worker census unavailable: {error}")
                    units = sorted(listing.units, key=lambda unit: unit.unit.casefold())
                configured: set[str] = set()
                if not style and style_config.has_style_units(doc.read_text().splitlines()):
                    configured = {assignment.unit for assignment in style_config.read_config(doc).assignments}
                ticket_units = [unit for unit in units if style or unit.unit in configured]
                product_units = [unit for unit in units if unit not in ticket_units]
                paths = style_ledger_paths(doc, ticket_units) if ticket_units else {}
                if not units:
                    output = "no live units"
                else:
                    sections: list[str] = []
                    if product_units:
                        if isinstance(census_read, census.CensusFailed):
                            session_staff.report_anomaly(census_read.reason)
                        sections.append(table(product_units, records, zone=production.zone, census_read=census_read,
                                              columns=columns, repository=production.checkout))
                    if ticket_units:
                        from scripts.production import style_units
                        sections.append(style_units.table(ticket_units, records, doc=doc, ledger_paths=paths))
                    output = "\n\n".join(sections)
                checkpoints, _ = checkpoint_store.read_all(stall_watch_state_dir())
                orphaned = orphan_checkpoint_lines(checkpoints, snapshot, now=pass_recorder.now_epoch(),
                                                  zone=production.zone)
                if orphaned:
                    output += "\n\nCheckpoints without a unit showrunner\n" + "\n".join(orphaned)
        except recorder_state.OldRecorderState as error:
            print(str(error), file=sys.stderr)
            return 1
        except (OSError, ValueError, Refusal) as error:
            print(f"unit_phases: {error}", file=sys.stderr)
            return 1
    print(output)
    lines = tuple(dict.fromkeys((*listing.anomalies, *rendering_lines)))
    for line in lines:
        print(line)
    send_anomalies(lines)
    return 0


def command(arguments: list[str]) -> int:
    """Make the board on natedev, because the queues, the maps and the List are there. The Mac sends its pane width."""
    match arguments:
        case ["--columns", width, *rest] if width.isdecimal():
            return main(rest, int(width))
        case _:
            columns = display_cells.pane_columns()
    if staff.is_owner():
        return main(arguments, columns)
    pane = [] if columns is None else ["--columns", str(columns)]
    try:
        if not arguments:
            # natedev cannot see the Claude process of the Mac that names the production.
            name = _own_production()
            if not name:
                return 1
            arguments = ["--production", name]
        return ssh_command.show(staff.owner_read(__file__, [*pane, *arguments]))
    except (ssh_command.OwnerSilent, staff.StaffUnreadable) as error:
        print(f"unit_phases: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(command(sys.argv[1:]))
