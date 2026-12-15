#!/usr/bin/env python3
"""Check local checkpoints and seed files from local run histories."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import re
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple, cast
from urllib.parse import unquote, urlsplit

from scripts.buildlog.repository import remote_identity
from scripts.production import checkpoint_store, land_queue, land_runs, staff
from scripts.production.stall_watch_config import stall_watch_state_dir

MERGE_TIP = re.compile(r"[0-9a-f]{7,64}")


def time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("checkpoint deadline expired")
    return left


def _git(repository: Path, args: list[str], deadline: float, *, stdin: str = "",
         allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["git", "-C", str(repository), *args], input=stdin, capture_output=True,
                            text=True, check=False, timeout=time_left(deadline))
    if result.returncode not in allowed:
        raise ValueError(result.stderr.strip() or f"Git {args[0]} exited with status {result.returncode}")
    return result


def refresh_main(repository: Path, deadline: float) -> None:
    _ = _git(repository, ["fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"], deadline)


def known_tips(repository: Path, tips: tuple[str, ...], deadline: float) -> tuple[str, ...]:
    if not tips:
        return ()
    result = _git(repository, ["cat-file", "--batch-check=%(objectname) %(objecttype)"], deadline,
                  stdin="\n".join(tips) + "\n")
    known: list[str] = []
    for tip, line in zip(tips, result.stdout.splitlines(), strict=True):
        if line == f"{tip} missing":
            continue
        commit, _, kind = line.partition(" ")
        if kind != "commit" or not commit.startswith(tip) or not checkpoint_store.COMMIT.fullmatch(commit):
            raise ValueError(f"cannot verify commit {tip}: {line}")
        known.append(commit)
    return tuple(known)


def contains(repository: Path, commit: str, tip: str, deadline: float) -> bool:
    return _git(repository, ["merge-base", "--is-ancestor", commit, tip], deadline, allowed=(0, 1)).returncode == 0


class MergeRow(NamedTuple):
    destination: str
    tips: tuple[str, ...]
    problem: str = ""


class MergeLine(NamedTuple):
    rows: list[MergeRow] | None
    unknown_land: bool = False
    problem: str = ""


def _queue_row(value: object, index: int) -> MergeRow:
    if not isinstance(value, dict):
        return MergeRow("", (), f"merge row {index}: expected an object")
    row = cast(dict[str, object], value)
    destination, commits, batch = row.get("destination", ""), row.get("commits"), row.get("batch", "")
    problems: list[str] = []
    if not isinstance(destination, str):
        problems.append("invalid destination")
        destination = ""
    raw_tips = cast(list[object], commits) if isinstance(commits, list) else []
    valid_tips = [tip for tip in raw_tips if isinstance(tip, str) and MERGE_TIP.fullmatch(tip)]
    tips = set(valid_tips)
    if not isinstance(commits, list) or len(valid_tips) != len(raw_tips):
        problems.append("invalid commits")
    if not isinstance(batch, str):
        problems.append("invalid batch path")
    elif batch:
        try:
            entries = land_queue.batch_commits(batch, require_all=True) if Path(batch).is_file() else ()
        except (OSError, ValueError):
            entries = ()
        if entries:
            tips.update(entry.commit for entry in entries)
        else:
            problems.append(f"{batch}: cannot read merge batch")
    if not tips and not problems:
        problems.append("missing merge tips")
    problem = f"merge row {index}: " + ". ".join(problems) if problems else ""
    return MergeRow(destination, tuple(sorted(tips)), problem)


def merge_rows() -> MergeLine:
    """Read the merge line before the watcher fetches main."""
    from scripts.production import merge_group_record

    problem = ""
    try:
        items = land_queue.read_items()
        if isinstance(items, land_queue.NoLine):
            return MergeLine(None, problem=f"{land_queue.line_path()}: merge line unavailable")
        if not isinstance(cast(object, items), list):
            raise ValueError("expected a list of merge rows")
        rows = items
        if (bump := land_queue._pending_bump()) is not None:  # pyright: ignore[reportPrivateUsage]
            rows = [*rows, bump]
    except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError) as error:
        rows = []
        problem = str(error)
    evidence: list[MergeRow] = []
    for running in land_runs.running_land_records():
        if not (group := running.get("group_id")):
            return MergeLine([], unknown_land=True)
        try:
            destination = merge_group_record.load(group).pinned.production
        except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError):
            return MergeLine([], unknown_land=True)
        if not destination:
            return MergeLine([], unknown_land=True)
        evidence.append(_queue_row({"destination": destination, "commits": running["commits"]}, len(evidence) + 1))
    evidence.extend(_queue_row(row, index) for index, row in enumerate(rows, len(evidence) + 1))
    return MergeLine(evidence if not problem else None, problem=problem)


class Repository(NamedTuple):
    common_dir: Path
    origin: str


def repository_identity(path: Path, deadline: float) -> Repository:
    common = _git(path, ["rev-parse", "--path-format=absolute", "--git-common-dir"], deadline)
    origin = _git(path, ["remote", "get-url", "origin"], deadline, allowed=(0, 2)).stdout.strip()
    if origin.startswith("file://"):
        origin = unquote(urlsplit(origin).path)
    if origin and ":" not in origin:
        origin = str((path / origin).resolve())
    elif origin:
        origin = remote_identity(origin, str(path))
    return Repository(Path(common.stdout.strip()).resolve(), origin)


def same_repository(left: Repository, right: Repository) -> bool:
    return left.common_dir == right.common_dir or bool(left.origin and left.origin == right.origin)


def checkpoint_showrunner(unit: staff.StaffRow | None, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    if unit is None or unit not in staff.active(members, "unit"):
        return None
    parent = members.parent_of(unit)
    return parent if parent in staff.active(members, "showrunner") else None


def seed(state_dir: Path) -> int:
    """Create missing files for checkpoints that the local histories still record."""
    records, problems = checkpoint_store.history_checkpoints()
    for problem in problems:
        print(f"checkpoint seed: {problem}", file=sys.stderr)
    failed = bool(problems)
    created = 0
    for record in records:
        try:
            created += checkpoint_store.save(state_dir, record, only_if_absent=True)
        except checkpoint_store.CHECKPOINT_ERRORS as error:
            print(f"checkpoint seed: {record.unit_id} phase {record.phase}: {error}", file=sys.stderr)
            failed = True
    print(f"Created {created} checkpoint files.")
    return int(failed)


def main() -> int:
    if sys.argv[1:] != ["seed"]:
        print("Usage: stranded_checkpoints.py seed", file=sys.stderr)
        return 2
    try:
        return seed(stall_watch_state_dir())
    except checkpoint_store.CHECKPOINT_ERRORS as error:
        print(f"checkpoint seed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
