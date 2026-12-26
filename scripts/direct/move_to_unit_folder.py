#!/usr/bin/env python3
"""Move the open run of one unit to the tree with no run level (List 5699).

The run files go to `unit` in the owner's session folder. Each open work folder goes beside it under its work name.
Finished work and temporary files stay in the old run folder. The history file keeps its path.
The command refuses while a worker or a command uses the run, or a repository outside a moved folder uses its Git objects.
File claims move with their work folder.
A journal is the first write. After a stop, the same command completes the move.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from itertools import count
from pathlib import Path
from typing import TypedDict, cast

from scripts.direct import pass_record, phase_paths, phase_reservation, progress_history, recorder_state, work_names, work_record
from scripts.lib import scratch, session_folder, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff
from scripts.production.development_roles import is_test_kind
from scripts.style import style_ledger

JOURNAL = "move_to_unit_folder.json"
# These stay in the old run folder. The state file goes last, after its new copy exists.
_STAY = frozenset({phase_paths.PHASES_DIR, session_folder.TEMP, recorder_state.STATE_FILENAME, ".progress_history.lock"})


class MoveRefused(ValueError):
    pass


class Journal(TypedDict):
    old: str
    unit: str
    folders: dict[str, str]
    records: dict[str, dict[str, str]]
    state: dict[str, object]


@dataclass(frozen=True)
class Move:
    """One complete move. `folders` maps a phase folder name to its new path in the session folder.

    `records` holds the work record of each folder that has none. `state` is the complete new recorder state.
    """

    old: str
    unit: str
    folders: dict[str, str]
    records: dict[str, dict[str, str]]
    state: dict[str, object]


def _new_paths(value: object, old: Path, unit: Path, folders: Mapping[str, str]) -> object:
    """Change each saved path of a moved file. A path to finished work stays."""
    if isinstance(value, dict):
        return {key: _new_paths(item, old, unit, folders) for key, item in cast(dict[str, object], value).items()}
    if isinstance(value, list):
        return [_new_paths(item, old, unit, folders) for item in cast(list[object], value)]
    if not isinstance(value, str) or not f"{value}/".startswith(f"{old}/"):
        return value
    inside = Path(value).relative_to(old)
    match inside.parts:
        case (phase_paths.PHASES_DIR, name, *rest) if name in folders:
            return str(unit.parent.joinpath(folders[name], *rest))
        case (phase_paths.PHASES_DIR | session_folder.TEMP, *_):
            return value
        case _:
            return str(unit / inside)


def _work_record(work: work_names.Work, phase: Mapping[str, object], folder: Path, *, is_open: bool) -> work_record.WorkRecord:
    start = pass_record.number(phase.get("started_at"), folder.stat().st_mtime)
    return work_record.WorkRecord(work.kind, work.phase, work.item, pass_record.iso_time(start),
                                  "" if is_open else pass_record.iso_time(pass_record.now_epoch()))


def plan_move(old: Path, unit: Path, state: dict[str, object]) -> Move:
    """Choose the new name of each phase folder that is open or holds a claim record."""
    opened = {phase_paths.phase_directory_name(pass_record.string(phase.get("id"))): phase
              for phase in recorder_state.open_phases(state)}
    # An existing folder of the session is never the new folder of other work.
    taken = {f"existing/{path.name}": path.name for path in unit.parent.iterdir()} if unit.parent.is_dir() else {}
    names: dict[str, str] = {}
    records: dict[str, dict[str, str]] = {}
    for folder in phase_paths.work_directories(old):
        name = folder.name
        if name not in opened and not (folder / phase_reservation.STATE_FILE).is_file():
            continue
        if name.startswith(phase_paths.EDIT_WORK_PREFIX):
            names[name] = f"{unit.name}/{phase_paths.EDITS_DIR}/{name}"
            continue
        phase = opened.get(name, {"id": name})
        work = progress_history.recorded_work(state, phase, folder / "implementation_prompt.md")
        names[name] = work_names.free_name(unit.parent, {**taken, **names}, work)
        # A file of this folder is never the new folder of a second work of the item.
        taken.update({f"existing/{path}": f"{names[name]}/{path.name}" for path in folder.iterdir()})
        if isinstance(work_record.read(folder), work_record.NoWorkRecord):
            records[name] = asdict(_work_record(work, phase, folder, is_open=name in opened))
    moved = cast(dict[str, object], _new_paths(state, old, unit, names))
    moved["run_id"] = recorder_state.run_id(old)
    moved[recorder_state.WORK_NAMES_KEY] = {
        phase: name for phase, name in names.items() if not phase.startswith(phase_paths.EDIT_WORK_PREFIX)}
    return Move(str(old), str(unit), names, records, moved)


def _run_files(old: Path) -> list[Path]:
    return sorted(path for path in old.iterdir() if path.name not in _STAY)


def _refuse_borrowed(move: Move) -> None:
    """Refuse a move that breaks a repository: a borrower keeps the absolute path of the Git objects."""
    old = Path(move.old)
    folders = [old / phase_paths.PHASES_DIR / name for name, _ in _parents_first(move.folders)]
    folders += [path for path in _run_files(old) if path.is_dir()]
    if borrowed := [f"{folder}: {reason}" for folder in folders if (reason := scratch.borrower_reason(folder))]:
        raise MoveRefused("; ".join(borrowed))


def _rename(source: Path, target: Path) -> None:
    """Move one path. A path that moved before the stop is complete."""
    if not os.path.lexists(source):
        return
    if os.path.lexists(target):
        raise MoveRefused(f"{target} already exists")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ = source.rename(target)


def _parents_first(folders: Mapping[str, str]) -> Iterable[tuple[str, str]]:
    """A second work folder of an item is inside the first one."""
    return sorted(folders.items(), key=lambda pair: (pair[1].count("/"), pair[1]))


def _with_new_start(value: object, start: str, new_start: str) -> object:
    """Change the start of each saved path at or below `start`."""
    if isinstance(value, dict):
        return {key: _with_new_start(item, start, new_start) for key, item in cast(dict[str, object], value).items()}
    if isinstance(value, list):
        return [_with_new_start(item, start, new_start) for item in cast(list[object], value)]
    if isinstance(value, str) and f"{value}/".startswith(f"{start}/"):
        return new_start + value.removeprefix(start)
    return value


def _give_free_names(journal: Path, move: Move) -> Move:
    """Give a new name to each folder that still waits for the move while its name is in use. Save the new names first."""
    session = Path(move.unit).parent
    changed = move
    for name, _ in _parents_first(move.folders):
        target = changed.folders[name]
        if not (os.path.lexists(Path(move.old) / phase_paths.PHASES_DIR / name) and os.path.lexists(session / target)):
            continue
        used = set(changed.folders.values())
        free = next(other for number in count(2)
                    if (other := f"{target}-{number}") not in used and not os.path.lexists(session / other))
        state = cast(dict[str, object], _with_new_start(changed.state, str(session / target), str(session / free)))
        state[recorder_state.WORK_NAMES_KEY] = _with_new_start(state[recorder_state.WORK_NAMES_KEY], target, free)
        changed = replace(changed, state=state,
                          folders=cast(dict[str, str], _with_new_start(changed.folders, target, free)))
    if changed is not move:
        write_text_atomic(journal, json.dumps(asdict(changed), ensure_ascii=False) + "\n")
    return changed


def _read_journal(journal: Path) -> Move:
    return Move(**cast(Journal, json.loads(journal.read_text(encoding="utf-8"))))


def complete(journal: Path) -> Path:
    """Do each step that remains. Each step has no effect when it is already done."""
    move = _read_journal(journal)
    old, unit = Path(move.old), Path(move.unit)
    old_state = old / recorder_state.STATE_FILENAME
    if os.path.lexists(old_state):
        move = _give_free_names(journal, move)
        for name, target in _parents_first(move.folders):
            folder = unit.parent / target
            _rename(old / phase_paths.PHASES_DIR / name, folder)
            if (fields := move.records.get(name)) is not None:
                write_text_atomic(folder / work_record.FILE, json.dumps(fields, ensure_ascii=False) + "\n")
        for path in _run_files(old):
            _rename(path, unit / path.name)
        write_text_atomic(unit / recorder_state.STATE_FILENAME, json.dumps(move.state, indent=2, sort_keys=True) + "\n")
        for row in staff.initial_snapshot().rows:
            if unit_runs.points_to_run(row, old):
                _ = staff.set_run(row.id, staff.OpenRun(unit))
        progress_history.move_dispatch_links(old, unit)
        old_state.unlink()
    journal.unlink()
    return unit


def _unit_folder(row: staff.StaffRow, run: Path) -> Path:
    """Return `unit` in the owner's session folder, which the next run start also uses."""
    root = session_folder.session_root()
    if root is None:
        raise MoveRefused("this machine has no session root")
    folder = session_folder.folder_for(root, str(row.current_session))
    if folder is None:
        if run.parent.name != session_folder.RUN or run.parent.parent.parent != root:
            raise MoveRefused(f"{row.name} has no session folder")
        folder = run.parent.parent
    return folder / session_folder.UNIT


def _journal_for(old: Path) -> Path | None:
    root = session_folder.session_root()
    for journal in sorted(root.glob(f"[!.]*/{session_folder.UNIT}/{JOURNAL}")) if root is not None else ():
        if _read_journal(journal).old == str(old):
            return journal
    return None


def _show(move: Move) -> None:
    old, unit = Path(move.old), Path(move.unit)
    for name, target in _parents_first(move.folders):
        print(f"{old / phase_paths.PHASES_DIR / name} -> {unit.parent / target}")
    for path in (*_run_files(old), old / recorder_state.STATE_FILENAME):
        print(f"{path} -> {unit / path.name}")
    finished = len(phase_paths.work_directories(old)) - len(move.folders)
    print(f"{finished} finished work folders stay in {old / phase_paths.PHASES_DIR}")


def move_unit(reference: str, *, dry_run: bool) -> None:
    row = staff.initial_snapshot().resolve_member_reference(reference)
    if not isinstance(row, staff.StaffRow):
        raise MoveRefused(f"{reference}: no one staff member has this name")
    if not isinstance(row.run, staff.OpenRun):
        raise MoveRefused(f"{row.name} has no open run")
    if is_test_kind(row.kind):
        raise MoveRefused(f"{row.name} is a test member")
    old = row.run.path
    if session_folder.is_unit_folder(old):
        # A stop after the staff row changed leaves only the last steps.
        if not (old / JOURNAL).exists():
            print(f"{row.name} already uses {old}")
            return
        journal = old / JOURNAL
    else:
        journal = _journal_for(old)
    if journal is not None:
        print(f"a stopped move remains: {journal}" if dry_run else f"{row.name} now uses {complete(journal)}")
        return
    if not old.is_dir():
        raise MoveRefused(f"{old} is not on this machine")
    if tickets := style_ledger.tickets_naming_run(old):
        raise MoveRefused(f"style tickets wait for a step in this run: {', '.join(tickets)}")
    unit = _unit_folder(row, old)
    with progress_history.idle_run(old) as state:
        if clash := [path.name for path in (*_run_files(old), old / recorder_state.STATE_FILENAME)
                     if os.path.lexists(unit / path.name)]:
            raise MoveRefused(f"{unit} already has {', '.join(clash)}")
        move = plan_move(old, unit, state)
        _refuse_borrowed(move)
        if dry_run:
            _show(move)
            return
        unit.mkdir(mode=0o700, exist_ok=True)
        journal = unit / JOURNAL
        write_text_atomic(journal, json.dumps(asdict(move), ensure_ascii=False) + "\n")
        print(f"{row.name} now uses {complete(journal)}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Move the open run of one unit to the tree with no run level.")
    _ = parser.add_argument("unit", help="the staff id, the session id or the name of the unit")
    _ = parser.add_argument("--dry-run", action="store_true", help="print each move and change nothing")
    args = parser.parse_args(argv)
    try:
        move_unit(cast(str, args.unit), dry_run=cast(bool, args.dry_run))
    except (OSError, ValueError, recorder_state.OldRecorderState, staff.StaffRefused, staff.StaffNotFound) as error:
        print(f"move_to_unit_folder: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
