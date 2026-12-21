#!/usr/bin/env python3
"""Check local checkpoints and seed files from local run histories."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import math
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from enum import IntEnum
from pathlib import Path
from typing import NamedTuple, cast, final
from urllib.parse import unquote, urlsplit

from scripts.agents.remote import local_machine
from scripts.buildlog.repository import remote_identity
from scripts.lib import conf, git_files
from scripts.lib.main_push_lock import MERGE_LOCK_PREFIX
from scripts.lib.process_start import Started, process_start
from scripts.lib.process_stat import PROC_ROOT
from scripts.production import checkpoint_store, land_queue, land_runs, staff
from scripts.production.production_doc import Refusal as ProductionRefusal
from scripts.production.stall_watch_config import stall_watch_state_dir
from scripts.worktree import worktree_records

MERGE_TIP = re.compile(r"[0-9a-f]{7,64}")
MAIN_REF = "refs/remotes/origin/main"


def time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("checkpoint deadline expired")
    return left


def _git(repository: Path, args: list[str], deadline: float, *, stdin: str = "",
         allowed: tuple[int, ...] = (0,), local_only: bool = False) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(["git", "-C", str(repository), *args], input=stdin, capture_output=True,
                                text=True, check=False, timeout=None if deadline == math.inf else time_left(deadline),
                                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"} if local_only else None)
    except (subprocess.TimeoutExpired, TimeoutError) as error:
        raise TimeoutError(f"{repository}: Git {args[0]} exceeded its deadline") from error
    if result.returncode not in allowed:
        raise ValueError(result.stderr.strip() or f"Git {args[0]} exited with status {result.returncode}")
    return result


def refresh_main(repository: Path, deadline: float) -> None:
    _ = _git(repository, ["fetch", "--no-tags", "origin", f"+refs/heads/main:{MAIN_REF}"], deadline)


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


def contains(repository: Path, commit: str, tip: str, deadline: float, *, local_only: bool = False) -> bool:
    return _git(repository, ["merge-base", "--is-ancestor", commit, tip], deadline,
                allowed=(0, 1), local_only=local_only).returncode == 0


def require_checkpoint_commit(repository: Path, commit: str, deadline: float) -> None:
    if not known_tips(repository, (commit,), deadline):
        raise ValueError(f"{repository}: missing checkpoint {commit}")


def git_check_seconds() -> float:
    return conf.read_or_repository("send").number("check_timeout")


class MergeRow(NamedTuple):
    destination: str
    tips: tuple[str, ...]
    problem: str = ""
    published_branch: str = ""


class Carrier(IntEnum):
    NONE = 0
    QUEUED = 1
    PUBLISHED = 2


class MergeLine(NamedTuple):
    rows: list[MergeRow] | None
    unknown_land: bool = False
    problem: str = ""
    deferred_repositories: tuple[Path, ...] = ()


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


def active_land_repository(land: land_runs.LandRecord) -> Path | None:
    """Read the Git directory of the merge lock held by this land."""
    pid = land["pid"]
    repositories: set[Path] = set()
    try:
        for descriptor in (PROC_ROOT / str(pid) / "fd").iterdir():
            try:
                path = descriptor.readlink()
            except FileNotFoundError:
                continue
            if path.is_absolute() and path.name.startswith(MERGE_LOCK_PREFIX) and path.suffix == ".lock":
                repositories.add(path.parent)
    except OSError:
        return None
    if len(repositories) == 1 and process_start(pid) == Started(land["start"]):
        return next(iter(repositories))
    return None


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
        rows = [*items, *land_queue.pending_bumps()]
    except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError) as error:
        rows = []
        problem = str(error)
    evidence: list[MergeRow] = []
    deferred: set[Path] = set()
    for running in land_runs.running_land_records():
        destination = ""
        if group := running.get("group_id"):
            try:
                destination = merge_group_record.load(group).pinned.production
            except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError):
                pass
        if destination:
            evidence.append(_queue_row({"destination": destination, "commits": running["commits"]}, len(evidence) + 1))
        elif (repository := active_land_repository(running)) is not None:
            deferred.add(repository)
        else:
            return MergeLine([], unknown_land=True)
    evidence.extend(_queue_row(row, index) for index, row in enumerate(rows, len(evidence) + 1))
    # Completed rows leave the queue before the merge branch reaches main.
    groups = {group_id for result in land_runs.last_results().values()
              if result.get("landed") and (group_id := result.get("group_id"))}
    branches: set[tuple[str, str]] = set()
    for group_id in groups:
        try:
            pinned = merge_group_record.load(group_id).pinned
            branch = pinned.merge_branch.removeprefix("refs/heads/")
            if branch and pinned.production and f"refs/remotes/origin/{branch}" != MAIN_REF:
                branches.add((pinned.production, branch))
        except (*checkpoint_store.CHECKPOINT_ERRORS, TypeError, AttributeError):
            continue
    evidence.extend(MergeRow(name, (), published_branch=branch) for name, branch in sorted(branches))
    return MergeLine(evidence if not problem else None, problem=problem, deferred_repositories=tuple(sorted(deferred)))


class Repository(NamedTuple):
    common_dir: Path
    origin: str


def repository_identity(path: Path, deadline: float) -> Repository:
    common = _git(path, ["rev-parse", "--path-format=absolute", "--git-common-dir"], deadline)
    common_dir = Path(common.stdout.strip()).resolve()
    origin = _git(path, ["remote", "get-url", "origin"], deadline, allowed=(0, 2)).stdout.strip()
    if origin.startswith("file://"):
        origin = unquote(urlsplit(origin).path)
    if origin and ":" not in origin:
        checkout = common_dir.parent if common_dir.name == ".git" and path.resolve() == common_dir else path
        origin = str((checkout / origin).resolve())
    elif origin:
        origin = remote_identity(origin, str(path))
    return Repository(common_dir, origin)


def same_repository(left: Repository, right: Repository) -> bool:
    return left.common_dir == right.common_dir or bool(left.origin and left.origin == right.origin)


def overdue(checkpoint: checkpoint_store.Checkpoint, now: float, stall_minutes: float) -> bool:
    if checkpoint.gate_active:
        return False
    since = checkpoint.time
    if checkpoint.gate_seen is not None:
        since = max(since, checkpoint.gate_seen)
    return now - since > stall_minutes * 60


class CheckpointScopeUnavailable(ValueError):
    """A merge row may affect any checkpoint repository."""


@final
class MergeEvidence:
    def __init__(self, rows: list[MergeRow], deferred_repositories: tuple[Path, ...],
                 checkout: Callable[[str], Path], diagnostic: Callable[[str], None]) -> None:
        self.rows = rows
        self.deferred_repositories = deferred_repositories
        self.checkout = checkout
        self.diagnostic = diagnostic
        self.exact_tips = {tip for row in rows for tip in row.tips}
        self.destinations: dict[str, Path | None] = {}
        self.identities: dict[Path, Repository | None] = {}

    def identity(self, path: Path, deadline: float) -> Repository | None:
        if path not in self.identities:
            try:
                self.identities[path] = repository_identity(path, deadline)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                self.identities[path] = None
                self.diagnostic(f"{path}: {error}")
        return self.identities[path]

    def deferred(self, repo: Path, deadline: float) -> bool:
        if not self.deferred_repositories:
            return False
        source = self.identity(repo, deadline)
        if source is None:
            raise ValueError(f"{repo}: the repository identity is unavailable")
        for path in self.deferred_repositories:
            destination = self.identity(path, deadline)
            if destination is None:
                raise CheckpointScopeUnavailable(f"{path}: the active land repository is unavailable")
            if same_repository(source, destination):
                return True
        return False

    def carried(self, repo: Path, commit: str, deadline: float, *, on_main: bool = False) -> Carrier:
        if not on_main and commit in self.exact_tips:
            return Carrier.QUEUED
        scoped: list[tuple[MergeRow, Path | None, tuple[str, ...]]] = []
        for row in self.rows:
            if on_main and row.published_branch:
                continue
            if row.destination:
                if row.destination not in self.destinations:
                    try:
                        self.destinations[row.destination] = self.checkout(row.destination)
                    except (ProductionRefusal, staff.StaffRefused, OSError, ValueError,
                            RuntimeError, subprocess.TimeoutExpired) as error:
                        self.destinations[row.destination] = None
                        self.diagnostic(f"{row.destination}: {error}")
                destination = self.destinations[row.destination]
                if destination is None or self.identity(destination, deadline) is None:
                    if row.published_branch:
                        continue
                    raise CheckpointScopeUnavailable(f"{row.destination}: the merge destination is unavailable")
                scoped.append((row, destination, ()))
            else:
                try:
                    known = known_tips(repo, row.tips, deadline)
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                    raise CheckpointScopeUnavailable(str(error)) from error
                if not known or len(known) != len(row.tips):
                    raise CheckpointScopeUnavailable(row.problem or "the merge row has no destination and its tips are unavailable")
                scoped.append((row, None, known))
        if on_main:
            return Carrier.NONE

        carried = Carrier.NONE
        for row, destination, known in scoped:
            if destination is not None:
                source = self.identity(repo, deadline)
                target_repository = self.identities[destination]
                assert target_repository is not None
                if source is None:
                    raise ValueError(f"{repo}: the repository identity is unavailable")
                if not same_repository(source, target_repository):
                    continue
                if row.published_branch:
                    if not carried:
                        ref = f"refs/remotes/origin/{row.published_branch}"
                        try:
                            if contains(destination, commit, ref, deadline, local_only=True):
                                carried = Carrier.PUBLISHED
                        except (OSError, ValueError, subprocess.TimeoutExpired):
                            pass
                    continue
                known = known_tips(repo, row.tips, deadline)
            if row.problem:
                raise ValueError(row.problem)
            target = repo
            if destination is not None and len(known) != len(row.tips):
                target = destination
                known = known_tips(target, row.tips, deadline)
                if len(known) != len(row.tips) or not known_tips(target, (commit,), deadline):
                    raise ValueError(f"{row.destination}: the merge ancestry is unavailable")
            if any(contains(target, commit, tip, deadline) for tip in known):
                carried = Carrier.QUEUED
        return carried


def checkpoint_showrunner(unit: staff.StaffRow | None, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    if unit is None or unit not in staff.active(members, "unit"):
        return None
    parent = members.parent_of(unit)
    return parent if parent in staff.active(members, "showrunner") else None


def local_main(repository: Path, deadline: float) -> str | None:
    result = _git(repository, ["rev-parse", "--verify", "--quiet", f"{MAIN_REF}^{{commit}}"],
                  deadline, allowed=(0, 1), local_only=True)
    main = result.stdout.strip()
    return main if result.returncode == 0 and checkpoint_store.COMMIT.fullmatch(main) else None


def seed_branches(repository: Path, members: staff.StaffSnapshot, deadline: float) -> set[str]:
    machine = local_machine()
    active_paths = {row.id: row.worktree.path.resolve() for row in staff.active(members, "unit")
                    if isinstance(row.worktree, staff.PresentWorktree)
                    and staff.same_worktree_host(row.worktree.machine, machine)}
    if not active_paths:
        return set()
    common = _git(repository, ["rev-parse", "--path-format=absolute", "--git-common-dir"], deadline)
    common_dir = Path(common.stdout.rstrip("\n")).resolve()
    registered = _git(repository, ["worktree", "list", "--porcelain", "-z"], deadline)
    paths = {Path(field.removeprefix("worktree ")).resolve() for field in registered.stdout.split("\0")
             if field.startswith("worktree ")}
    unit_paths = set(active_paths.values())
    branches: set[str] = set()
    for path in paths | unit_paths:
        saved = None
        if path not in unit_paths:
            saved = worktree_records.checkout_record(path)
            if saved is None or saved.stage is not worktree_records.MakeStage.DONE:
                continue
            owner = members.resolve_member_reference(saved.owner)
            if not isinstance(owner, staff.StaffRow) or owner.id not in active_paths:
                continue
        try:
            opened = git_files.at(path)
            if opened.common_dir != common_dir:
                continue
            if saved is not None:
                source = worktree_records.resolve_saved_path(Path(saved.repo)).resolve()
                if source != common_dir and git_files.at(source).common_dir != common_dir:
                    continue
            head = git_files.head(opened)
        except (git_files.NotACheckout, git_files.MissingReferencedGitDirectory):
            continue
        if isinstance(head, git_files.OnBranch):
            branches.add(head.name)
    return branches


def seed_commits(repository: Path, commits: set[str], members: staff.StaffSnapshot,
                 git_seconds: float) -> dict[str, str]:
    deadline = time.monotonic() + git_seconds
    main = local_main(repository, deadline)
    if main is None:
        raise ValueError("origin/main is unavailable")
    branches = seed_branches(repository, members, deadline)
    if not branches:
        return {}
    refs = {f"refs/heads/{branch}": branch for branch in branches}
    result = _git(repository, ["for-each-ref", "--format=%(objectname) %(objecttype) %(refname)",
                               *sorted(refs)], deadline, local_only=True)
    if result.stderr:
        raise ValueError(result.stderr.strip())
    heads: dict[str, str] = {}
    for line in result.stdout.splitlines():
        commit, kind, ref = line.split(" ", 2)
        if commit in commits and kind == "commit" and ref in refs:
            _ = heads.setdefault(commit, refs[ref])
    return {commit: branch for commit, branch in heads.items()
            if not contains(repository, commit, main, time.monotonic() + git_seconds, local_only=True)}


def seed(state_dir: Path, *, dry_run: bool = False) -> int:
    """Recover the newest checkpoints at the heads of active worktrees."""
    git_seconds = git_check_seconds()
    records, problems, skipped = checkpoint_store.history_checkpoints(seed_git_seconds=git_seconds)
    repositories: dict[Path, list[checkpoint_store.Checkpoint]] = defaultdict(list)
    for record in records:
        repositories[record.repository].append(record)
    members = staff.StaffSnapshot(())
    if repositories:
        try:
            members = staff.snapshot()
        except (*checkpoint_store.CHECKPOINT_ERRORS, staff.StaffRefused, RuntimeError) as error:
            problems.append(str(error))
    ready: list[tuple[checkpoint_store.Checkpoint, str]] = []
    for repository, candidates in repositories.items():
        try:
            eligible = seed_commits(repository, {record.commit for record in candidates}, members, git_seconds)
        except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError) as error:
            problems.append(f"{repository}: {error}")
            continue
        ready.extend((record, eligible[record.commit]) for record in candidates if record.commit in eligible)
    if skipped:
        print(f"Skipped {skipped} checkpoints of finished runs.")
    if dry_run:
        missing: list[tuple[str, str, str, str]] = []
        for record, branch in ready:
            path = checkpoint_store.checkpoint_path(state_dir, record.unit_id, record.phase, record.commit)
            try:
                _ = path.lstat()
            except FileNotFoundError:
                missing.append((record.unit_id, record.phase, record.commit, branch))
            except OSError as error:
                problems.append(str(error))
        print(f"Would create {len(missing)} checkpoint files.")
        for row in sorted(missing):
            print("\t".join(row))
    else:
        created, write_problems = checkpoint_store.save_seed(state_dir, [record for record, _ in ready])
        problems.extend(write_problems)
        print(f"Created {created} checkpoint files.")
    for problem in dict.fromkeys(problems):
        print(f"checkpoint seed: {problem}", file=sys.stderr)
    return int(bool(problems))


def main() -> int:
    arguments = sys.argv[1:]
    if arguments not in (["seed"], ["seed", "--dry-run"]):
        print("Usage: stranded_checkpoints.py seed [--dry-run]", file=sys.stderr)
        return 2
    try:
        return seed(stall_watch_state_dir(), dry_run=arguments == ["seed", "--dry-run"])
    except checkpoint_store.CHECKPOINT_ERRORS as error:
        print(f"checkpoint seed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
