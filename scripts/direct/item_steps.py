"""Record the step that a unit tool starts on a Working item."""
from __future__ import annotations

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
from scripts.production import list_records, list_settings, staff
from scripts.production.list_records import WorkStep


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
        keeper = staff.list_keeper_id()
        if list_settings.read_model(list_records.folder(keeper)) is list_settings.Model.OLD:
            return True
        with admission.operation(wait=False) as access:
            if access is admission.Admission.STOPPED:
                print(f"{tool}: {identity}: the List is stopped.", file=sys.stderr)
                return False
            item = list_records.load(keeper, identity)
            if item.state is list_records.ItemState.WORKING:
                event = list_records.StepStarted(event_id, item.working_count, tool, worker, step, started)
                record_step = cast(_RecordStep, import_module("scripts.production.the_list").record_step)
                _ = record_step(keeper, identity, event, source=tool)
        return True
    except Exception as error:
        print(f"{tool}: {identity}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return False


def proving(live: Mapping[Path, set[str]], read_rows: Callable[[Path], list[dict[str, str]]]) -> set[Path]:
    """Read each affected change list once, after the scan releases its locks."""
    try:
        if list_settings.read_model(list_records.folder(staff.list_keeper_id())) is list_settings.Model.OLD:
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


def pass_started(run: Path, instance: str) -> None:
    """Use the saved pass on the first launch and on a retry."""
    from scripts.direct import pass_record

    try:
        state = recorder_state.read_state(run / recorder_state.STATE_FILENAME)
        passed = next((p for p in pass_record.pass_slots(state).values() if p.get("instance_id") == instance), None)
        if passed is None:
            return
        phases = recorder_state.open_phases(state)
        phase = next((p for p in phases if p["instance_id"] == pass_record.pass_phase_instance(passed)), None)
        if phase is not None:
            step = WorkStep.REVIEWING if passed["kind"] in ("review", "astra-reviewer") else WorkStep.WRITING
            worker = passed.get("worker_name") or passed.get("team_slot") or passed["kind"]
            record(run, phases, phase, step, instance, pass_record.number(passed["started_at"]), "pass_record", str(worker))
    except Exception as error:
        print(f"pass_record: {instance}: {error}", file=sys.stderr)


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
        copied = build_steps.copies_run_command(command)
        inner = copied.arguments if isinstance(copied, build_steps.CopiesRunCommand) else command
        job = build_steps.command_job(inner)
        if not isinstance(job, build_steps.StepJob) or not any(
                part in ("test", "test-all", "test-modules", "test-affected", "final", "example-test")
                for part in job.step.split(",")):
            return
        try:
            state = recorder_state.read_state(run / recorder_state.STATE_FILENAME)
        except FileNotFoundError:
            return
        phases = recorder_state.open_phases(state)
        if phases and isinstance(phase := _gate_phase(run, phases, phase_id, command, item), dict):
            record(run, phases, phase, WorkStep.TESTING, run_id, started, "detached_runs", director)
    except (Exception, SystemExit) as error:
        print(f"detached_runs: {run_id}: {' '.join(str(error).splitlines())}", file=sys.stderr)
