#!/usr/bin/env python3
"""Write work.json for the work folders that are older than work records (List 1103).

Each folder with no record gets the first answer that fits:
1. The phase history of its run gives the start and the end. An open phase gets an empty end.
2. A List item with no phase history gives an item record.
3. A merge order whose commits are all on a main branch ended when the last one arrived there.
4. Nothing proves what the work is or when it ended: the folder gets no record and stays.

The item comes from the phase state, the phase id, the phase title or the one List line of its prompts.
The item must be older than the work. An id such as `i377` names an investigation, not an item.
The folder of an edit with no phase is not work and gets no record.

The command removes no file and replaces no record. --dry-run prints each answer and writes nothing.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from math import inf
from pathlib import Path
from typing import cast

from scripts.direct import phase_paths, plan_history, recorder_state, work_record
from scripts.direct.work_record import WorkKind, WorkRecord
from scripts.lib import conf
from scripts.worktree import worktree_records

MAIN_REF = "refs/remotes/origin/main"
# The history can start an hour before the item was filed.
ITEM_TOLERANCE_SECONDS = 3600
_STARTS = frozenset({"phase_started", "reopened"})
_ENDS = frozenset({"phase_finished", "phase_dropped"})
_TITLE_ITEM = re.compile(r"\b(?:List |L)(\d{2,})\b")
_INVESTIGATION = re.compile(r"[iI](\d+)(?!\d)")
_STYLE_TITLE = re.compile(r"style-\d+")
_MERGE_ORDER = re.compile(r"merge_checkpoint\.py|land_queue\.py|linus order")
_COMMIT = re.compile(r"\b[0-9a-f]{40}\b")


@dataclass(frozen=True)
class Phase:
    """What the recorder saved about one phase. `end` is 0 when the history has no end after the last start."""

    id: str
    title: str
    planned: bool
    item: str
    start: float
    end: float
    open: bool


@dataclass(frozen=True)
class OldFolder:
    """A work folder with no record."""

    path: Path
    name: str
    phase: Phase | None
    # The items that the folder can belong to, the best evidence first.
    items: tuple[str, ...]
    changed: float


@dataclass(frozen=True)
class NoProof:
    reason: str


@dataclass(frozen=True)
class ItemTimes:
    """When each List item was filed, and the items that the List could not read."""

    opened: Mapping[str, float]
    unreadable: frozenset[str]


def _phases(run: Path) -> dict[str, Phase]:
    """Read each phase of a run, by its folder name."""
    opened = {phase_paths.phase_directory_name(str(phase.get("id"))): phase for phase in recorder_state.read_open_phases(run)}
    events: dict[str, list[dict[str, object]]] = {}
    for event in plan_history.read_run_events(recorder_state.run_events_path(run)):
        phase = event.get("phase_id")
        if isinstance(phase, str) and phase and event.get("event_type") in _STARTS | _ENDS:
            events.setdefault(phase_paths.phase_directory_name(phase), []).append(event)
    phases: dict[str, Phase] = {}
    for name, rows in events.items():
        rows.sort(key=_time)
        last, state = rows[-1], opened.get(name, {})
        phases[name] = Phase(
            str(last["phase_id"]), _text(last, "phase_title"), any(_text(row, "plan_doc") for row in rows), _text(state, "item"),
            min(_time(row) for row in rows), _time(last) if last["event_type"] in _ENDS else 0, name in opened)
    return phases


def _time(event: Mapping[str, object]) -> float:
    value = event.get("timestamp_epoch")
    return float(value) if isinstance(value, (int, float)) else 0


def _text(fields: Mapping[str, object], key: str) -> str:
    value = fields.get(key)
    return value if isinstance(value, str) else ""


def old_folders(run: Path) -> Iterator[OldFolder]:
    """Give each work folder of a run that has no record."""
    phases = _phases(run)
    names = {folder: phase for phase, folder in recorder_state.work_names(run).items()}
    for path in phase_paths.work_directories(run):
        name = names.get(str(path.relative_to(run.parent)), path.name)
        if name.startswith(phase_paths.EDIT_WORK_PREFIX) or not isinstance(work_record.read(path), work_record.NoWorkRecord):
            continue
        phase = phases.get(name)
        files = tuple(path.iterdir())
        changed = max(file.lstat().st_mtime for file in (path, *files))
        yield OldFolder(path, name, phase, tuple(_items(name, phase, files)), changed)


def _items(name: str, phase: Phase | None, files: Iterable[Path]) -> Iterator[str]:
    title = phase.title if phase else ""
    if phase and phase.item:
        yield phase.item
    if item := work_record.inferred_item(phase.id if phase else name, ""):
        yield item
    if len(listed := set(cast(list[str], _TITLE_ITEM.findall(title)))) == 1:
        yield f"L{listed.pop()}"
    if (named := _INVESTIGATION.match(name)) and re.search(rf"\bItem {named[1]}\b", title):
        yield f"L{named[1]}"
    if item := work_record.inferred_item("", _read(file for file in files if file.suffix == ".md")):
        yield item


def _read(files: Iterable[Path]) -> str:
    return "\n".join(file.read_text(encoding="utf-8", errors="replace") for file in files if file.is_file())


def item_times(items: Iterable[str]) -> ItemTimes:
    from scripts.production import list_records

    unreadable: set[str] = set()

    def skip(_keeper: object, identity: str) -> bool:
        unreadable.add(identity)
        return True

    rows = list_records.scan_list_records(only_items=frozenset(items), skip_unreadable=skip)
    return ItemTimes({row.item.id: row.item.opened.timestamp() for row in rows if isinstance(row.item.opened, datetime)},
                     frozenset(unreadable))


def main_arrivals(repository: Path) -> dict[str, float]:
    """Say when each commit arrived on the main branch: the time of the first main commit that holds it."""
    log = subprocess.run(["git", "-C", str(repository), "log", "--topo-order", "--format=%H %ct %P", MAIN_REF],
                         capture_output=True, text=True, check=True).stdout
    arrivals: dict[str, float] = {}
    on_main = ""
    # Git gives each commit before its parents.
    for line in log.splitlines():
        commit, time, *parents = line.split()
        if commit == on_main or not arrivals:
            arrivals[commit] = float(time)
            on_main = parents[0] if parents else ""
        for parent in parents:
            arrivals[parent] = min(arrivals.get(parent, inf), arrivals[commit])
    return arrivals


@cache
def _all_arrivals() -> Mapping[str, float]:
    arrivals: dict[str, float] = {}
    for name in conf.read_or_repository("build_targets").text("repositories").split():
        # The build lanes use the GitHub name of this repository. Its checkout has the word `claude`.
        word = "claude" if name == "claude_commands" else name
        try:
            arrivals |= main_arrivals(worktree_records.main_checkout_for_word(word))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"record_old_work: {word}: {error}", file=sys.stderr)
    return arrivals


def _merge_answer(folder: OldFolder) -> WorkRecord | NoProof:
    order = folder.path / "prompt.md"
    text = _read((order, folder.path / "run.sh", *sorted(folder.path.glob("batch*"))))
    if not _MERGE_ORDER.search(text):
        return NoProof("no phase history and no List item")
    commits = set(cast(list[str], _COMMIT.findall(text)))
    arrivals = _all_arrivals()
    if not commits or not commits <= arrivals.keys():
        return NoProof("a merge order with no proof that each commit is on main")
    end = max(arrivals[commit] for commit in commits)
    start = order.lstat().st_mtime if order.is_file() else folder.changed
    return WorkRecord(WorkKind.MERGE, folder.name, "", _iso(min(start, end)), _iso(end))


def answer(folder: OldFolder, times: ItemTimes) -> WorkRecord | NoProof:
    """Say what the work of a folder is, or why nothing proves it."""
    phase = folder.phase
    start = phase.start if phase else folder.changed
    if unread := next((item for item in folder.items if item in times.unreadable), ""):
        return NoProof(f"{unread} cannot be read")
    item = next((item for item in folder.items if times.opened.get(item, inf) <= start + ITEM_TOLERANCE_SECONDS), "")
    if phase is None:
        return WorkRecord(WorkKind.ITEM, folder.name, item, _iso(start)) if item else _merge_answer(folder)
    if not (phase.end or phase.open or item):
        return NoProof("its phase started, has no end and is not open")
    if _STYLE_TITLE.fullmatch(phase.title) or phase.id.isdigit() and phase.title == phase.id and not phase.planned:
        kind = WorkKind.STYLE
    elif phase.planned:
        kind = WorkKind.PHASE
    else:
        kind = WorkKind.ITEM if item else WorkKind.TASK
    return WorkRecord(kind, phase.id, item, _iso(start), "" if phase.open or not phase.end else _iso(phase.end))


def _iso(time: float) -> str:
    return datetime.fromtimestamp(time, UTC).isoformat()


def every_run() -> list[Path]:
    """Give each run folder on this machine: the open, ended and retired runs, and the unit folders."""
    from scripts.lint import tmp_sweep

    roots = tmp_sweep.default_roots()
    return [*(Path(entry.path) for root in roots.runs for entry in tmp_sweep.listing(root) if entry.is_dir(follow_symlinks=False)),
            *map(Path, roots.units)]


def record_runs(runs: Sequence[Path], *, dry_run: bool) -> bool:
    """Answer for each old folder of these runs, print the list, and write the records. Return False when a run failed."""
    complete = True
    folders: list[OldFolder] = []
    for run in runs:
        try:
            folders += old_folders(run)
        except (OSError, ValueError, recorder_state.OldRecorderState) as error:
            print(f"record_old_work: {run}: {error}", file=sys.stderr)
            complete = False
    times = item_times(item for folder in folders for item in folder.items)
    totals: Counter[str] = Counter()
    for folder in folders:
        try:
            given = answer(folder, times)
            written = isinstance(given, WorkRecord) and (dry_run or work_record.create(folder.path, given))
        except OSError as error:
            print(f"record_old_work: {folder.path}: {error}", file=sys.stderr)
            complete = False
            continue
        if isinstance(given, NoProof):
            print(f"{folder.path}  no record: {given.reason}")
            totals["no record"] += 1
        elif written:
            print(f"{folder.path}  {given.kind}  {given.item or 'no item'}  {given.end or 'no end'}")
            totals["record"] += 1
    print(f"{totals['record']} get a record; {totals['no record']} have no proof and stay")
    return complete


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Write work.json for the work folders that are older than work records.")
    _ = parser.add_argument("run", nargs="*", type=Path, help="a run folder; with none, each run folder on this machine")
    _ = parser.add_argument("--dry-run", action="store_true", help="print each answer and write nothing")
    args = parser.parse_args(argv)
    return 0 if record_runs(cast(list[Path], args.run) or every_run(), dry_run=cast(bool, args.dry_run)) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
