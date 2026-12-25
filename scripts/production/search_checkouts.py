"""Name, make and end the checkouts of a group search.

A file in the Git record of a checkout names the checkpoint group that made it. Only that group ends the checkout.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import sys
import time

from scripts.lib import build_folders, cancellation, conf, finished_output, git_files, removal_guard, scratch
from scripts.worktree import finished_worktrees, worktrees

_MAKER_FILE = "checkpoint-search-group"


def checkout_path(folder: Path, gate: str, slot: int) -> Path:
    return folder / f"{gate}-search{slot}"


def _lock_reason(group_id: str) -> str:
    return f"checkpoint-gate-level:{group_id}"


def make_checkout(path: Path, source: Path, group_id: str, commit: str) -> None:
    """Make a checkout at commit and record its maker."""
    _ = build_folders.create_build_folder(build_folders.LinkedEditableRepository(
        path, source, build_folders.DetachedWorktreeCommit(commit, _lock_reason(group_id)), allow_empty=True))
    _ = (git_files.at(path).git_dir / _MAKER_FILE).write_text(group_id, encoding="utf-8")


def end_group_checkouts(folder: Path, gate: str, source: Path, group_id: str, rows: frozenset[str], *, wait: bool) -> None:
    """Remove the idle search checkouts that the group made, and report each one that stays.

    The rows are the commits that the group merges. With wait, a worktree move can hold the removal for a limited time.
    """
    prefix = f"{gate}-search"
    deadline = time.monotonic() + (conf.read("lint").whole("disk_cleanup.lock_wait_seconds") if wait else 0)
    for path in sorted(folder.glob(f"{prefix}*")):
        number = path.name.removeprefix(prefix)
        if not number.isdecimal() or path != checkout_path(folder, gate, int(number)):
            continue
        try:
            kept = _end_after_move(path, source, group_id, rows, deadline)
        except Exception as error:  # A fault in one checkout must not keep the other checkouts.
            kept = str(error) or type(error).__name__
        if kept:
            print(f"kept {path}: {removal_guard.single_line(kept)}", file=sys.stderr)


def _end_after_move(path: Path, source: Path, group_id: str, rows: frozenset[str], deadline: float) -> str:
    """Do all checks again after each worktree move that holds the move lock."""
    while True:
        try:
            return _end_checkout(path, source, group_id, rows)
        except worktrees.WorktreeMoveLockHeld:
            if not cancellation.interruptible(lambda: finished_worktrees.wait_for_move(deadline)):
                raise


def _record(path: Path, source: Path) -> Path:
    """Find the Git record of source that names the checkout."""
    for named in (git_files.at(source).common_dir / "worktrees").glob(f"{path.name}*/gitdir"):
        if (named.parent / named.read_text(encoding="utf-8").strip()).resolve() == path / ".git":
            return named.parent
    raise ValueError(f"no Git record of {source} names it")


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _unheld_commit(path: Path, rows: frozenset[str]) -> str:
    """Give a commit of HEAD that no staying ref holds and that is not a temporary merge of a row, or ""."""
    # A later run deletes a validation ref.
    unheld = worktrees.git(path, "rev-list", "--parents", "HEAD", "--not",
                           "--exclude=refs/checkpoint-groups/*validation*", "--glob=refs/").stdout.splitlines()
    for line in unheld:
        commit, *parents = line.split()
        if len(parents) != 2 or parents[1] not in rows:
            return commit
    return ""


def _end_checkout(path: Path, source: Path, group_id: str, rows: frozenset[str]) -> str:
    """Remove one checkout with the build output inside it, or give the reason to keep it.

    A checkout of another maker stays with no reason.
    """
    record = _record(path, source)
    if _text(record / _MAKER_FILE) != group_id:
        return ""
    names = worktrees.checkout_publication_names(path, worktrees.UnassignedOutput())
    with build_folders.hold_publication_names(names), ExitStack() as held:
        try:
            _ = held.enter_context(finished_worktrees.hold_checkout_lock(path))
        except BlockingIOError as error:
            return str(error)
        if not git_files.at(path).git_dir == record == _record(path, source):
            return f"its .git link does not name {record}"
        if reason := finished_worktrees.checkout_process_reason(path):
            return reason
        if not held.enter_context(scratch.busy_locks(path, create=False)):
            return "a build uses the checkout"
        if isinstance(locks := finished_output.hold_idle_target(path, held), str):
            return locks.removeprefix("kept: ")
        # A removal that a kill stopped leaves no Git lock.
        lock = _text(record / "locked")
        if lock not in ("", _lock_reason(group_id)):
            return f"its Git lock has another purpose: {lock}"
        merged = rows if lock else frozenset[str]()
        if commit := _unheld_commit(path, merged):
            return f"no ref that stays holds its commit {commit}"
        _ = worktrees.git(path, "merge", "--abort", check=False)
        _ = worktrees.git(path, "reset", "-q", "--hard")
        with worktrees.move_lock():
            if reason := build_folders.publication_removal_use(names):
                return reason
            if commit := _unheld_commit(path, merged):
                return f"no ref that stays holds its commit {commit}"
            # Git removes ignored files with no check. Cargo writes target/ inside a search checkout.
            ignored = worktrees.ignored_files_check(path, generated=("target/",))
            if isinstance(ignored, worktrees.Kept):
                return ignored.reason
            if lock:
                _ = worktrees.git(source, "worktree", "unlock", str(path))
            try:
                failed = finished_worktrees.git_remove_checkout(path, source, discard=False)
            finally:
                if lock and record.exists():
                    _ = worktrees.git(source, "worktree", "lock", "--reason", lock, str(path), check=False)
            if failed is not None:
                return failed.reason
    with build_folders.authorized_removal_parent(path) as parent:
        released = build_folders.release_removed_folder(path, parent=parent)
    if released not in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
        return f"the checkout is removed; its lock and lease stay: {released.name}"
    return ""
