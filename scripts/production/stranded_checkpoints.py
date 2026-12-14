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
from scripts.direct import pass_record, plan_history
from scripts.lib import git_files, unit_runs
from scripts.production import checkpoint_store, land_queue, land_runs
from scripts.production.stall_watch_config import finite_timestamp, stall_watch_state_dir
from scripts.worktree.worktree_records import resolve_saved_path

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
    commits: object
    batch: object = ""


def merge_rows() -> list[MergeRow]:
    """Read the merge line before the watcher fetches main."""
    from scripts.production import merge_group_record

    items = land_queue.read_items()
    if not isinstance(items, land_queue.NoLine) and not isinstance(cast(object, items), list):
        raise ValueError("expected a list of merge rows")
    rows = [] if isinstance(items, land_queue.NoLine) else items
    if (bump := land_queue._pending_bump()) is not None:  # pyright: ignore[reportPrivateUsage]
        rows = [*rows, bump]
    evidence: list[MergeRow] = []
    for row in rows:
        if not isinstance(cast(object, row), dict):
            raise ValueError("expected a merge row")
        destination = row.get("destination", "")
        if not isinstance(cast(object, destination), str):
            raise ValueError("invalid merge destination")
        evidence.append(MergeRow(destination, row.get("commits"), row.get("batch", "")))
    for running in land_runs.running_land_records():
        destination = ""
        if group := running.get("group_id"):
            try:
                destination = merge_group_record.load(group).pinned.production
            except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError):
                pass
        evidence.append(MergeRow(destination, running["commits"]))
    return evidence


def row_tips(row: MergeRow) -> tuple[str, ...]:
    if not isinstance(row.commits, list) or not isinstance(row.batch, str):
        raise ValueError("invalid merge row")
    tips = cast(list[object], row.commits).copy()
    if row.batch:
        entries = land_queue.batch_commits(row.batch, require_all=True) if Path(row.batch).is_file() else ()
        if not entries:
            raise ValueError(f"{row.batch}: cannot read merge batch")
        tips.extend(entry.commit for entry in entries)
    if not tips or any(not isinstance(tip, str) or not MERGE_TIP.fullmatch(tip) for tip in tips):
        raise ValueError("invalid merge tip")
    return tuple(sorted(set(cast(list[str], tips))))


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


def _event_repository(event: dict[str, object], start: dict[str, object]) -> Path:
    saved = pass_record.string(event.get("checkpoint_repository"))
    if saved and Path(saved).is_absolute():
        return resolve_saved_path(Path(saved))
    folder = Path(pass_record.string(event.get("working_dir")) or pass_record.string(start.get("working_dir")))
    if not folder.is_absolute():
        raise ValueError("the checkpoint has no saved worktree")
    return git_files.locate(resolve_saved_path(folder)).common_dir


def _history_checkpoints(selection: tuple[str, str, str] | None = None
                         ) -> tuple[list[checkpoint_store.Checkpoint], list[str]]:
    candidates: dict[tuple[str, str, str], checkpoint_store.Checkpoint] = {}
    drops: dict[tuple[str, str], float] = {}
    problems: list[str] = []
    folder = plan_history.history_root() / "runs"
    try:
        paths = sorted(folder.iterdir())
    except FileNotFoundError:
        paths = []
    for path in paths:
        if path.suffix != ".jsonl":
            continue
        history = plan_history.read_run_history(path)
        start = history.events[0] if history.events else {}
        unit = pass_record.string(start.get(unit_runs.OWNER_FIELD))
        if selection is not None and unit != selection[0]:
            continue
        if isinstance(history, plan_history.IncompleteRunHistory):
            problems.append(f"{path}: incomplete history")
            continue
        if not unit:
            continue
        for event in history.events:
            kind = event.get("event_type")
            if kind not in ("checkpoint", "phase_dropped"):
                continue
            try:
                phase = pass_record.string(event.get("phase_id"))
                if selection is not None and (phase != selection[1] or
                        kind == "checkpoint" and event.get("checkpoint_commit") != selection[2]):
                    continue
                if kind == "phase_dropped":
                    when = finite_timestamp(event["timestamp_epoch"])
                    drops[unit, phase] = max(when, drops.get((unit, phase), when))
                    continue
                record = checkpoint_store.from_event(unit, event, _event_repository(event, start))
                key = unit, phase, record.commit
                previous = candidates.get(key)
                if previous is None or (record.time, record.event_id) > (previous.time, previous.event_id):
                    candidates[key] = record
            except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError) as error:
                problems.append(f"{path}: {error}")
    return [record for record in candidates.values()
            if (drop := drops.get((record.unit_id, record.phase))) is None or record.time > drop], problems


def latest_checkpoint(unit: str, phase: str, commit: str) -> checkpoint_store.Checkpoint | None:
    checkpoints, problems = _history_checkpoints((unit, phase, commit))
    if problems:
        raise ValueError(". ".join(problems))
    return next(iter(checkpoints), None)


def seed(state_dir: Path) -> int:
    """Create missing files for checkpoints that the local histories still record."""
    records, problems = _history_checkpoints()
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
