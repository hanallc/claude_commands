"""Record the step that a unit tool starts on a Working item."""
from __future__ import annotations

import secrets
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast

from scripts.direct import phase_paths, recorder_state, work_record
from scripts.lib import build_steps
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, staff, step_events
from scripts.production.list_records import WorkStep
from scripts.production.list_workflows import Workflow, workflow


def _item(run: Path, phase: dict[str, object]) -> str:
    # The recorder saves the same item in the phase before it publishes work.json.
    if "item" in phase:
        return str(phase["item"])
    work = work_record.read(phase_paths.phase_directory(run, str(phase["id"])))
    return work.item if isinstance(work, work_record.WorkRecord) and not work.end else ""


def record(run: Path, phases: list[dict[str, object]], phase: dict[str, object], step: WorkStep,
           event_id: str, started: float, tool: str, worker: str) -> None:
    """Skip the event if another open phase of this run names the same item."""
    identity = _item(run, phase)
    if not identity or any(other.get("instance_id") != phase.get("instance_id") and _item(run, other) == identity
                           for other in phases):
        return
    _ = _write(identity, step, event_id, datetime.fromtimestamp(started, UTC), tool, worker)


class _RecordStep(Protocol):
    def __call__(self, keeper: staff.StaffId, identity: str, event: list_records.StepStarted, *,
                 source: str) -> list_records.ListItem: ...


def _write(identity: str, step: WorkStep, event_id: str, started: datetime, tool: str, worker: str) -> bool:
    """Return false only when the tool must retry the write."""
    try:
        return staff.record_command(__file__, [identity, step.value, event_id, started.isoformat(), tool, worker],
                                    main) == 0
    except Exception as error:
        print(f"{tool}: {identity}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return False


def design(identity: str, image_id: str, owner: str) -> None:
    _ = _write(identity, WorkStep.DESIGN, f"images:{image_id}", datetime.now(UTC), "images", owner)


def reporting(identity: str) -> None:
    try:
        session = staff.caller_identity()
        if not session:
            return
        caller = staff.by_current_session(session)
        if caller is not None:
            _ = _write(identity, WorkStep.REPORTING, f"review_link:{secrets.token_hex(16)}",
                       datetime.now(UTC), "review_link", caller.id)
    except staff.StaffAbsent:
        return
    except Exception as error:
        print(f"review_link: {' '.join(str(error).splitlines())}", file=sys.stderr)


def _follows(item: list_records.ListItem | list_records.ListSummary, target: Workflow) -> bool:
    kind = list_records.item_type(item)
    return isinstance(kind, list_records.ItemType) and workflow(kind) is target


def _report_item(keeper: staff.StaffId, worker: str, requested: str) -> str:
    from scripts.production import owner_work

    studies = [row.item.id for row in owner_work.read(staff.StaffId(worker), keeper=keeper)
               if row.state is list_records.ItemState.WORKING and _follows(row.item, Workflow.STUDY)]
    if requested in studies:
        return requested
    if requested or len(studies) > 1:
        print(f"review_link: Use --list-item with one of your Working studies: {', '.join(studies) or 'none'}.", file=sys.stderr)
        return ""
    return studies[0] if studies else ""


def _publication(keeper: staff.StaffId, identity: str, step: WorkStep, event_id: str,
                 started: str, tool: str, worker: str) -> None:
    from scripts.production import the_list

    store = list_records.item_store(keeper)
    with store.locked():
        if list_settings.read_model(store.folder()) is list_settings.Model.OLD:
            return
        if step is WorkStep.REPORTING and tool == "review_link":
            identity = _report_item(keeper, worker, identity)
            if not identity:
                return
        item = list_records.load(keeper, identity)
        if item.state is not list_records.ItemState.WORKING or list_records.is_question_type(item):
            return
        current = list_records.shown_step(item)
        if step is WorkStep.DESIGN:
            if current is not WorkStep.WRITING or not _follows(item, Workflow.CODE):
                return
        elif current is WorkStep.REPORTING or not _follows(item, Workflow.STUDY):
            return
        event = list_records.StepStarted(event_id, item.working_count, tool, worker, step, datetime.fromisoformat(started))
        changed = step_events.record(item, event, source=tool, moment=the_list.now())
        if changed is not item:
            the_list.save_item(store, changed)


def main(argv: list[str]) -> int:
    """Save one step on natedev. The Mac sends the same arguments."""
    identity, step, event_id, started, tool, worker = argv
    try:
        keeper = staff.list_keeper_id()
        if list_settings.read_model(list_records.folder(keeper)) is list_settings.Model.OLD:
            return 0
        with admission.operation(wait=False) as access:
            if access is admission.Admission.STOPPED:
                print(f"{tool}: {identity}: the List is stopped.", file=sys.stderr)
                return 1
            if step in (WorkStep.DESIGN.value, WorkStep.REPORTING.value):
                _publication(keeper, identity, WorkStep(step), event_id, started, tool, worker)
                return 0
            item = list_records.load(keeper, identity)
            if item.state is list_records.ItemState.WORKING:
                event = list_records.StepStarted(event_id, item.working_count, tool, worker, WorkStep(step),
                                                 datetime.fromisoformat(started))
                record_step = cast(_RecordStep, import_module("scripts.production.the_list").record_step)
                _ = record_step(keeper, identity, event, source=tool)
        return 0
    except Exception as error:
        print(f"{tool}: {identity}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return 1


def proving(live: Mapping[Path, set[str]], read_rows: Callable[[Path], list[dict[str, str]]]) -> set[Path]:
    """Read each affected change list once, after the scan releases its locks."""
    try:
        # The Mac has no List. natedev reads the model for each step.
        if staff.is_owner() and list_settings.read_model(
                list_records.folder(staff.list_keeper_id())) is list_settings.Model.OLD:
            return set()
    except Exception as error:
        print(f"change_review: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return set(live)
    failed: set[Path] = set()
    started = datetime.now(UTC)
    for path, numbers in live.items():
        try:
            rows = read_rows(path)
        except Exception as error:
            print(f"change_review: {path}: {' '.join(str(error).splitlines())}", file=sys.stderr)
            failed.add(path)
            continue
        for row in rows:
            identity = row.get("Item", "")
            if not identity or row.get("#") not in numbers:
                continue
            merge = row.get("Merged", "").partition(" · ")[2]
            event_id = f"change:{merge}:{row['#']}"
            if not _write(identity, WorkStep.PROVING, event_id, started, "change_review", row.get("Producer") or "director"):
                failed.add(path)
    return failed


def pass_started(run: Path, phases: list[dict[str, object]], phase: dict[str, object], instance: str,
                 kind: str, started: float, worker: str) -> None:
    step = WorkStep.REVIEWING if kind in ("review", "astra-reviewer") else WorkStep.WRITING
    record(run, phases, phase, step, instance, started, "pass_record", worker)


def checkpoint(run: Path, event: dict[str, object]) -> None:
    """A late checkpoint can name the last finished instance of a phase."""
    from scripts.direct import pass_record

    try:
        phases = recorder_state.open_phases(recorder_state.read_state(run / recorder_state.STATE_FILENAME))
        phase = next((p for p in phases if p["instance_id"] == event["phase_instance_id"]), None)
        if phase is None:
            folder = phase_paths.phase_directory(run, str(event["phase_id"]))
            work = work_record.read(folder)
            if not isinstance(work, work_record.WorkRecord) or work.start != pass_record.iso_time(
                    pass_record.number(event["phase_started_at"])):
                return
            phase = {"item": work.item, "instance_id": event["phase_instance_id"]}
        record(run, phases, phase, WorkStep.MERGING, str(event["event_id"]),
               pass_record.number(event["timestamp_epoch"]), "checkpoint", "director")
    except Exception as error:
        print(f"checkpoint: {event.get('phase_id')}: {error}", file=sys.stderr)


class NoGatePhase(Enum):
    NO_UNIQUE_MATCH = "No single open phase matches the gate."


def _gate_phase(run: Path, phases: list[dict[str, object]], phase_id: str,
                command: Sequence[str], item: str) -> dict[str, object] | NoGatePhase:
    if item:
        owners = [phase for phase in phases if _item(run, phase) == item]
        return owners[0] if len(owners) == 1 else NoGatePhase.NO_UNIQUE_MATCH
    if phase_id:
        return next((p for p in phases if p["id"] == phase_id), NoGatePhase.NO_UNIQUE_MATCH)
    if len(phases) == 1:
        return phases[0]
    from scripts.copies import copies
    from scripts.direct import phase_reservation

    program = build_steps.parse_command_program(command)
    source, revision = Path.cwd(), "HEAD"
    if not isinstance(program, build_steps.OtherCommand) and program[0] == "copies.py":
        options = copies.parse_copy_arguments(list(program[1]))
        source = Path(options.repo or ".").expanduser()
        revision = options.commit if options.action == "run" else "HEAD"
    commit = copies.commit_at(source, revision)
    matches: list[dict[str, object]] = []
    for phase in phases:
        folder = phase_paths.phase_directory(run, str(phase["id"]))
        try:
            tree = phase_reservation.phase_worktree(folder).root
            if copies.commit_at(tree, "HEAD") == commit:
                matches.append(phase)
        except (OSError, copies.GitExit, phase_reservation.StateRefused):
            continue
    return matches[0] if len(matches) == 1 else NoGatePhase.NO_UNIQUE_MATCH


def gate_started(run: Path, command: Sequence[str], phase_id: str, run_id: str, started: float, director: str,
                 *, item: str) -> None:
    """Use one detached run ID for the gate and its copy."""
    try:
        state = recorder_state.read_state(run / recorder_state.STATE_FILENAME)
    except FileNotFoundError:
        return
    phases = recorder_state.open_phases(state)
    if phases and isinstance(phase := _gate_phase(run, phases, phase_id, command, item), dict):
        record(run, phases, phase, WorkStep.TESTING, run_id, started, "detached_runs", director)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
