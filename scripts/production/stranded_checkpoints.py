#!/usr/bin/env python3
"""Check local checkpoints and seed files from local run histories."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import math
import re
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable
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
         allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(["git", "-C", str(repository), *args], input=stdin, capture_output=True,
                                text=True, check=False, timeout=None if deadline == math.inf else time_left(deadline))
    except (subprocess.TimeoutExpired, TimeoutError) as error:
        raise TimeoutError(f"{repository}: Git {args[0]} exceeded its deadline") from error
    if result.returncode not in allowed:
        raise ValueError(result.stderr.strip() or f"Git {args[0]} exited with status {result.returncode}")
    return result


def refresh_main(repository: Path, deadline: float) -> None:
    _ = _git(repository, ["fetch", "--no-tags", "origin", f"+refs/heads/main:{MAIN_REF}"], deadline)


def known_tips(repository: Path, tips: tuple[str, ...], deadline: float, *, strict: bool = False) -> tuple[str, ...]:
    if not tips:
        return ()
    result = _git(repository, ["cat-file", "--batch-check=%(objectname) %(objecttype)"], deadline,
                  stdin="\n".join(tips) + "\n")
    if strict and result.stderr:
        raise ValueError(result.stderr.strip())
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


def require_checkpoint_commit(repository: Path, commit: str, deadline: float) -> None:
    if not known_tips(repository, (commit,), deadline):
        raise ValueError(f"{repository}: missing checkpoint {commit}")


def git_check_seconds() -> float:
    return conf.read_or_repository("send").number("check_timeout")


class MergeRow(NamedTuple):
    destination: str
    tips: tuple[str, ...]
    problem: str = ""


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
        rows = items
        if (bump := land_queue._pending_bump()) is not None:  # pyright: ignore[reportPrivateUsage]
            rows = [*rows, bump]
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
    return now - checkpoint.time > stall_minutes * 60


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

    def carried(self, repo: Path, commit: str, deadline: float, *, on_main: bool = False) -> bool:
        if not on_main and commit in self.exact_tips:
            return True
        scoped: list[tuple[MergeRow, Path | None, tuple[str, ...]]] = []
        for row in self.rows:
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
            return False

        carried = False
        for row, destination, known in scoped:
            if destination is not None:
                source = self.identity(repo, deadline)
                target_repository = self.identities[destination]
                assert target_repository is not None
                if source is None:
                    raise ValueError(f"{repo}: the repository identity is unavailable")
                if not same_repository(source, target_repository):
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
                carried = True
        return carried


def checkpoint_showrunner(unit: staff.StaffRow | None, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    if unit is None or unit not in staff.active(members, "unit"):
        return None
    parent = members.parent_of(unit)
    return parent if parent in staff.active(members, "showrunner") else None


def local_main(repository: Path, deadline: float) -> str | None:
    result = _git(repository, ["rev-parse", "--verify", "--quiet", f"{MAIN_REF}^{{commit}}"],
                  deadline, allowed=(0, 1))
    main = result.stdout.strip()
    return main if result.returncode == 0 and checkpoint_store.COMMIT.fullmatch(main) else None


def fetch_seed_main(repository: Path, git_seconds: float, fetch_seconds: float, *,
                    saved_checkout: Path | None = None) -> tuple[Path, str]:
    candidate = saved_checkout or (repository.parent if repository.name == ".git" else repository)
    try:
        opened = git_files.at(candidate)
    except git_files.GitFilesError as error:
        raise ValueError(f"no verified checkout at {candidate}") from error
    if repository not in (opened.common_dir, opened.toplevel):
        raise ValueError(f"no verified checkout at {candidate}")
    checkout = opened.toplevel
    _ = _git(checkout, ["fetch", "--atomic", "--prune", "--no-tags", "--no-auto-maintenance",
                        "--no-recurse-submodules", "--no-write-fetch-head", "--refmap=",
                        "origin", "+refs/heads/*:refs/remotes/origin/*"], time.monotonic() + fetch_seconds)
    main = local_main(checkout, time.monotonic() + git_seconds)
    if main is None:
        raise ValueError("origin/main is unavailable")
    return checkout, main


def seed_local_refs(checkout: Path, members: staff.StaffSnapshot, deadline: float) -> set[str]:
    active = staff.active(members, "unit")
    if not active:
        return set()
    machine = local_machine()
    active_paths = {row.worktree.path.resolve() for row in active
                    if isinstance(row.worktree, staff.PresentWorktree)
                    and staff.same_worktree_host(row.worktree.machine, machine)}
    active_ids = {row.id for row in active}
    common = repository_identity(checkout, deadline).common_dir
    registered = _git(checkout, ["worktree", "list", "--porcelain", "-z"], deadline)
    refs: set[str] = set()
    for field in registered.stdout.split("\0"):
        if not field.startswith("worktree "):
            continue
        path = Path(field.removeprefix("worktree ")).resolve()
        saved = None
        if path not in active_paths:
            saved = worktree_records.checkout_record(path)
            if saved is None or saved.stage is not worktree_records.MakeStage.DONE:
                continue
            owner = members.resolve_member_reference(saved.owner)
            if not isinstance(owner, staff.StaffRow) or owner.id not in active_ids:
                continue
        try:
            opened = git_files.at(path)
            if opened.common_dir != common:
                continue
            if saved is not None:
                source = worktree_records.resolve_saved_path(Path(saved.repo)).resolve()
                if source != common and git_files.at(source).common_dir != common:
                    continue
            head = git_files.head(opened)
        except (git_files.NotACheckout, git_files.MissingReferencedGitDirectory):
            continue
        if isinstance(head, git_files.OnBranch) and (saved is None or saved.branch == head.name):
            refs.add(f"refs/heads/{head.name}")
    return refs


def seed_commits(checkout: Path, main: str, commits: set[str], members: staff.StaffSnapshot,
                 git_seconds: float) -> set[str]:
    origin_refs = "refs/remotes/origin/"
    heads = "refs/heads/"
    local_refs = seed_local_refs(checkout, members, time.monotonic() + git_seconds)
    live: set[str] = set()
    for commit in known_tips(checkout, tuple(sorted(commits)), time.monotonic() + git_seconds, strict=True):
        deadline = time.monotonic() + git_seconds
        result = _git(checkout, ["for-each-ref", "--contains", commit, "--format=%(refname) %(symref)",
                                 heads, origin_refs], deadline)
        if result.stderr:
            raise ValueError(result.stderr.strip())
        refs = {line.removesuffix(" ") for line in result.stdout.splitlines() if line.endswith(" ")}
        held = not refs.isdisjoint(local_refs) or any(ref.startswith(origin_refs) and ref != MAIN_REF for ref in refs)
        if held and not contains(checkout, commit, main, deadline):
            live.add(commit)
    return live


def seed(state_dir: Path) -> int:
    """Create missing files for checkpoints that a live branch holds outside main."""
    git_seconds = git_check_seconds()
    fetch_seconds = conf.read_or_repository("send").number("delivery_timeout")
    checkouts: dict[Path, Path] = {}
    discovery = checkpoint_store.history_checkpoints(seed_git_seconds=git_seconds, seed_checkouts=checkouts)
    refreshed: dict[Path, tuple[Path, str]] = {}
    problems: list[str] = []
    for repository in dict.fromkeys(record.repository for record in discovery.records):
        try:
            refreshed[repository] = fetch_seed_main(repository, git_seconds, fetch_seconds,
                                                    saved_checkout=checkouts.get(repository))
        except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError) as error:
            problems.append(f"{repository}: {error}")
    records, history_problems, skipped = (checkpoint_store.history_checkpoints(seed_git_seconds=git_seconds)
                                          if refreshed else discovery)
    problems.extend(history_problems)
    repositories: dict[Path, list[checkpoint_store.Checkpoint]] = defaultdict(list)
    for record in records:
        if record.repository in refreshed:
            repositories[record.repository].append(record)
    members = staff.StaffSnapshot(())
    if repositories:
        try:
            members = staff.snapshot()
        except (*checkpoint_store.CHECKPOINT_ERRORS, staff.StaffRefused, RuntimeError) as error:
            problems.append(str(error))
    ready: list[checkpoint_store.Checkpoint] = []
    for repository, candidates in repositories.items():
        checkout, main = refreshed[repository]
        try:
            eligible = seed_commits(checkout, main, {record.commit for record in candidates}, members, git_seconds)
        except (*checkpoint_store.CHECKPOINT_ERRORS, RuntimeError) as error:
            problems.append(f"{repository}: {error}")
            continue
        ready.extend(record for record in candidates if record.commit in eligible)
    created, write_problems = checkpoint_store.save_seed(state_dir, ready)
    for problem in dict.fromkeys([*problems, *write_problems]):
        print(f"checkpoint seed: {problem}", file=sys.stderr)
    if skipped:
        print(f"Skipped {skipped} checkpoints of finished runs.")
    print(f"Created {created} checkpoint files.")
    return int(bool(problems or write_problems))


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
