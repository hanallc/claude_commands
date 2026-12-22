#!/usr/bin/env python3
"""End the old open phases that nobody ended (List 5699).

An old phase had no event in the last `work_folder.keep_days` days. Without an end, its work folder stays forever.
Each old phase gets the first answer that fits:
1. A pass, a wait or a file claim uses it, or it is the newest open phase of the unit: it stays open.
2. Its List item is not Closed, or the List cannot read it: it stays open.
3. Its last commit is not on the main branch, or Git cannot tell: it stays open.
4. Its item is Closed, or its last commit is on the main branch: it ends as completed.
5. It has no item and no commit: it ends as dropped.

The command removes no file. --dry-run prints each answer and ends nothing.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import math
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from time import time as clock
from typing import cast

from scripts.direct import progress_history, recorder_state
from scripts.lint import ended_work
from scripts.production import staff, stranded_checkpoints
from scripts.production.development_roles import is_test_kind


class Outcome(Enum):
    OPEN = "stays open"
    COMPLETED = "ends as completed"
    DROPPED = "ends as dropped"


@dataclass(frozen=True)
class Answer:
    outcome: Outcome
    reason: str


def answer(phase: progress_history.OldPhase, items: Mapping[str, ended_work.WorkEnd]) -> Answer:
    """Say how one old phase ends, or why it stays open."""
    if phase.use:
        return Answer(Outcome.OPEN, phase.use)
    if phase.item and isinstance(end := items.get(phase.item, ended_work.WorkKeepReason.ITEM_UNKNOWN), ended_work.WorkKeepReason):
        return Answer(Outcome.OPEN, f"{phase.item}: {end.value}")
    if phase.commit:
        commit = phase.commit[:10]
        if not phase.repository:
            return Answer(Outcome.OPEN, f"no folder of its repository exists to check commit {commit}")
        try:
            on_main = stranded_checkpoints.contains(Path(phase.repository), phase.commit, stranded_checkpoints.MAIN_REF,
                                                    math.inf, local_only=True)
        except (OSError, ValueError):
            return Answer(Outcome.OPEN, f"Git cannot tell if commit {commit} is on main")
        if not on_main:
            return Answer(Outcome.OPEN, f"commit {commit} is not on main")
        return Answer(Outcome.COMPLETED, f"commit {commit} is on main")
    if phase.item:
        return Answer(Outcome.COMPLETED, f"{phase.item} is Closed")
    return Answer(Outcome.DROPPED, f"no work in {ended_work.keep_seconds() // ended_work.DAY_SECONDS} days")


def end_phases(units: Mapping[str, Path], now: float, *, dry_run: bool) -> bool:
    """Answer for each old phase of these units, print the list, and end the phases. Return False when a run failed."""
    before = now - ended_work.keep_seconds()
    old: dict[str, list[progress_history.OldPhase]] = {}
    complete = True
    for name, run in units.items():
        try:
            old[name] = progress_history.old_phases(run, before)
        except (OSError, ValueError, SystemExit, recorder_state.OldRecorderState) as error:
            print(f"end_old_phases: {name}: {error}", file=sys.stderr)
            complete = False
    items = ended_work.item_ends(phase.item for phases in old.values() for phase in phases if phase.item)
    totals: Counter[Outcome] = Counter()
    for name, phases in old.items():
        answers = {phase.instance: answer(phase, items) for phase in phases}
        if not dry_run:
            ends = {instance: given.reason if given.outcome is Outcome.DROPPED else ""
                    for instance, given in answers.items() if given.outcome is not Outcome.OPEN}
            try:
                ended = {phase.instance for phase in progress_history.end_old_phases(units[name], ends, before)} if ends else set[str]()
            except (OSError, ValueError, SystemExit, recorder_state.OldRecorderState, staff.StaffRefused) as error:
                print(f"end_old_phases: {name}: {error}", file=sys.stderr)
                complete = False
                continue
            answers |= {instance: Answer(Outcome.OPEN, "new work started") for instance in ends if instance not in ended}
        for phase in phases:
            given = answers[phase.instance]
            print(f"{name}  {phase.id}  {given.outcome.value}: {given.reason}")
            totals[given.outcome] += 1
    print("; ".join(f"{totals[outcome]} {outcome.value}" for outcome in Outcome))
    return complete


def open_runs(record: staff.StaffSnapshot) -> dict[str, Path]:
    """Return the open run of each member whose run folder is on this machine."""
    return {row.name: row.run.path for row in record.rows
            if isinstance(row.run, staff.OpenRun) and not is_test_kind(row.kind) and row.run.path.is_dir()}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="End the old open phases that nobody ended.")
    chosen = parser.add_mutually_exclusive_group(required=True)
    _ = chosen.add_argument("unit", nargs="?", help="the staff id, the session id or the name of the unit")
    _ = chosen.add_argument("--all", action="store_true", help="each member with an open run on this machine")
    _ = parser.add_argument("--dry-run", action="store_true", help="print each answer and end nothing")
    args = parser.parse_args(argv)
    record = staff.initial_snapshot()
    if cast(bool, args.all):
        units = open_runs(record)
    else:
        row = record.resolve_member_reference(cast(str, args.unit))
        if not isinstance(row, staff.StaffRow) or not isinstance(row.run, staff.OpenRun):
            print(f"end_old_phases: {cast(str, args.unit)}: no one staff member with an open run has this name", file=sys.stderr)
            return 2
        units = {row.name: row.run.path}
    return 0 if end_phases(units, clock(), dry_run=cast(bool, args.dry_run)) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
