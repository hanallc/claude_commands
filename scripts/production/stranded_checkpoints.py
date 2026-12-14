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
from typing import cast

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


def merge_tips() -> tuple[str, ...]:
    """Read the queue without treating a failed read as an empty queue."""
    items = land_queue.read_items()
    tips = {commit for row in land_runs.running_land_records() for commit in row["commits"]}
    if not isinstance(items, land_queue.NoLine):
        # The queue reader returns decoded JSON. Validate the fields used here.
        if not isinstance(cast(object, items), list):
            raise ValueError("expected a list of merge rows")
        for row in items:
            commits, batch = row["commits"], row["batch"]
            if not isinstance(cast(object, commits), list) or not isinstance(cast(object, batch), str):
                raise ValueError("invalid merge row")
            if not commits and not batch:
                raise ValueError("merge row has no commits or batch")
            tips.update(commits)
            if batch:
                entries = land_queue.batch_commits(batch, require_all=True)
                if not entries:
                    raise ValueError(f"{batch}: cannot read merge batch")
                tips.update(entry.commit for entry in entries)
    if any(not isinstance(cast(object, tip), str) or not MERGE_TIP.fullmatch(tip) for tip in tips):
        raise ValueError("invalid merge tip")
    return tuple(sorted(tips))


def _event_repository(event: dict[str, object], start: dict[str, object]) -> Path:
    saved = pass_record.string(event.get("checkpoint_repository"))
    if saved and Path(saved).is_absolute():
        return resolve_saved_path(Path(saved))
    folder = Path(pass_record.string(event.get("working_dir")) or pass_record.string(start.get("working_dir")))
    if not folder.is_absolute():
        raise ValueError("the checkpoint has no saved worktree")
    return git_files.locate(resolve_saved_path(folder)).common_dir


def seed(state_dir: Path) -> int:
    """Create missing files for checkpoints that the local histories still record."""
    candidates: dict[tuple[str, str, str], checkpoint_store.Checkpoint] = {}
    drops: dict[tuple[str, str], float] = {}
    failed = False
    folder = plan_history.history_root() / "runs"
    try:
        paths = sorted(folder.iterdir())
    except FileNotFoundError:
        paths = []
    for path in paths:
        if path.suffix != ".jsonl":
            continue
        history = plan_history.read_run_history(path)
        if isinstance(history, plan_history.IncompleteRunHistory):
            print(f"checkpoint seed: {path}: incomplete history", file=sys.stderr)
            failed = True
            continue
        start = history.events[0]
        unit = pass_record.string(start.get(unit_runs.OWNER_FIELD))
        if not unit:
            continue
        for event in history.events:
            kind = event.get("event_type")
            if kind not in ("checkpoint", "phase_dropped"):
                continue
            try:
                phase = pass_record.string(event.get("phase_id"))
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
                print(f"checkpoint seed: {path}: {error}", file=sys.stderr)
                failed = True
    created = 0
    for record in candidates.values():
        drop = drops.get((record.unit_id, record.phase))
        if drop is not None and record.time <= drop:
            continue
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
