#!/usr/bin/env python3
"""Find phase files without loading reservation or worktree code.

A run folder under a `run` folder keeps its phases in `phases`.
A unit with no run level has its run folder at <session folder>/unit and its work folders beside it.
The recorder saves the work folder name of each phase.
The claim of an edit with no phase is in the `edits` folder of that run folder.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from pathlib import Path

from scripts.direct import recorder_state, work_names
from scripts.direct.work_names import phase_directory_name as phase_directory_name
from scripts.lib import session_folder, unit_runs

PHASES_DIR = "phases"
WORKTREE_FILE = "worktree"
# The folder of a unit that has no run level keeps the claims of edits with no phase here.
EDITS_DIR = "edits"
EDIT_WORK_PREFIX = "adhoc-edit-"


def phase_directory(session_dir: Path, phase: str) -> Path:
    """Return the folder of a phase. It does not have to exist."""
    name = phase_directory_name(phase)
    if not session_folder.is_unit_folder(session_dir):
        return session_dir / PHASES_DIR / name
    if not name:
        raise ValueError(f"phase {phase!r} gives no folder name")
    if name.startswith(EDIT_WORK_PREFIX):
        return session_dir / EDITS_DIR / name
    names = recorder_state.work_names(session_dir)
    unit = session_dir.parent
    return unit / (names.get(name) or work_names.free_name(unit, names, work_names.unnamed_work(name)))


def run_directory(directory: Path) -> Path:
    """Return the run folder that holds a phase folder. The run folder of a unit with no run level gives itself."""
    if session_folder.is_unit_folder(directory):
        return directory
    root = session_folder.session_root()
    if root is not None and directory.is_relative_to(root):
        match directory.relative_to(root).parts:
            case (unit, name) | (unit, name, _) if name not in (session_folder.RUN, session_folder.UNIT, PHASES_DIR):
                return root / unit / session_folder.UNIT
            case _:
                pass
    return directory.parent.parent


def phase_name(directory: Path) -> str:
    """Return the phase name of a phase folder, as phase_directory_name gives it."""
    run = run_directory(directory)
    if not session_folder.is_unit_folder(run):
        return directory.name
    folder = str(directory.relative_to(run.parent))
    return next((phase for phase, name in recorder_state.work_names(run).items() if name == folder), directory.name)


def current_path(run: Path, saved: str) -> str:
    """Return the present path of a work file of this run. The history keeps the path from before a unit move."""
    parts = Path(saved).parts
    if not session_folder.is_unit_folder(run) or (run_id := recorder_state.run_id(run)) not in parts:
        return saved
    match parts[parts.index(run_id) + 1:]:
        case (folder, phase, *rest) if folder == PHASES_DIR and (name := recorder_state.work_names(run).get(phase)):
            return str(run.parent.joinpath(name, *rest))
        case _:
            return saved


def work_directories(run: Path) -> tuple[Path, ...]:
    """List the phase folders of a run that exist."""
    if not session_folder.is_unit_folder(run):
        return unit_runs.directory_children(run / PHASES_DIR)
    folders = {run.parent / name for name in recorder_state.work_names(run).values()}
    return (*sorted(folder for folder in folders if folder.is_dir()), *unit_runs.directory_children(run / EDITS_DIR))


def phase_files(run: Path, pattern: str) -> list[Path]:
    """List the files in the phase folders of a run whose names match the pattern."""
    if not session_folder.is_unit_folder(run):
        return sorted(run.glob(f"{PHASES_DIR}/*/{pattern}"))
    return sorted(path for folder in work_directories(run) for path in folder.glob(pattern))


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print("usage: phase_paths.py <run folder> [<phase id>]", file=sys.stderr)
        return 2
    if len(argv) == 2 and not phase_directory_name(argv[1]):
        print(f"ERROR: phase id names no directory: {argv[1]}", file=sys.stderr)
        return 2
    try:
        run = Path(argv[0])
        for folder in (phase_directory(run, argv[1]),) if len(argv) == 2 else work_directories(run):
            print(folder)
    except (OSError, ValueError, recorder_state.OldRecorderState) as error:
        print(f"phase_paths: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
