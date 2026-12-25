"""Make the checkouts of one group search, and end them.

Each search has its own random mark, which is the Git lock reason of each checkout that it makes.
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import time

from scripts.lib import build_folders, cancellation, conf, finished_output, git_files, removal_guard, scratch
from scripts.worktree import finished_worktrees, worktrees


def new_mark() -> str:
    return f"checkpoint-gate-level:{os.urandom(16).hex()}"


def make_checkout(path: Path, source: Path, mark: str, commit: str) -> None:
    _ = build_folders.create_build_folder(build_folders.LinkedEditableRepository(
        path, source, build_folders.DetachedWorktreeCommit(commit, mark), allow_empty=True))


def own_record(path: Path, source: Path, mark: str) -> Path:
    """Give the Git record of a checkout with this mark. Refuse a link and each other checkout."""
    if path.is_symlink():
        raise ValueError("the path is a link")
    record = git_files.at(path).git_dir
    if (record.parent != git_files.at(source).common_dir / "worktrees"
            or (record / (record / "gitdir").read_text(encoding="utf-8").strip()).resolve() != path.resolve() / ".git"
            or not (record / "locked").exists() or (record / "locked").read_text(encoding="utf-8").strip() != mark):
        raise ValueError("its Git record does not show that this search made it")
    return record


def end_checkouts(made: Iterable[Path], source: Path, mark: str, rows: frozenset[str], *, wait: bool) -> None:
    """Remove the checkouts at the exact paths that the search made, and report each one that stays.

    The rows are the commits that the group merges. With wait, a worktree move can hold the end for a limited time.
    """
    started = time.monotonic()
    for path in made:
        try:
            kept = _end_after_move(path, source, mark, rows, started, wait)
        except Exception as error:  # A fault in one checkout must not keep the others or change the result of the group.
            kept = str(error) or type(error).__name__
        if kept:
            print(f"kept {path}: {removal_guard.single_line(kept)}", file=sys.stderr)


def _end_after_move(path: Path, source: Path, mark: str, rows: frozenset[str], started: float, wait: bool) -> str:
    """With wait, do all checks again after each worktree move that holds the move lock."""
    while True:
        try:
            return _end_checkout(path, source, mark, rows)
        except worktrees.WorktreeMoveLockHeld:
            deadline = started + conf.read("lint").whole("disk_cleanup.lock_wait_seconds")
            if not wait or not cancellation.interruptible(lambda: finished_worktrees.wait_for_move(deadline)):
                raise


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


def _end_checkout(path: Path, source: Path, mark: str, rows: frozenset[str]) -> str:
    """Remove one checkout with the build output inside it, or give the reason to keep it."""
    if not os.path.lexists(path):
        return ""
    # Check before the locks too: the checkout lock makes a file beside the path.
    _ = own_record(path, source, mark)
    names = worktrees.checkout_publication_names(path, worktrees.UnassignedOutput())
    with build_folders.hold_publication_names(names), ExitStack() as held:
        try:
            _ = held.enter_context(finished_worktrees.hold_checkout_lock(path))
        except BlockingIOError as error:
            return str(error)
        record = own_record(path, source, mark)
        if reason := finished_worktrees.checkout_process_reason(path):
            return reason
        if not held.enter_context(scratch.busy_locks(path, create=False)):
            return "a build uses the checkout"
        if isinstance(locks := finished_output.hold_idle_target(path, held), str):
            return locks.removeprefix("kept: ")
        if commit := _unheld_commit(path, rows):
            return f"no ref that stays holds its commit {commit}"
        _ = worktrees.git(path, "merge", "--abort", check=False)
        _ = worktrees.git(path, "reset", "-q", "--hard")
        with worktrees.move_lock():
            if reason := build_folders.publication_removal_use(names):
                return reason
            if commit := _unheld_commit(path, rows):
                return f"no ref that stays holds its commit {commit}"
            # Git removes ignored files with no check. Cargo writes target/ inside a search checkout.
            ignored = worktrees.ignored_files_check(path, generated=("target/",))
            if isinstance(ignored, worktrees.Kept):
                return ignored.reason
            _ = worktrees.git(source, "worktree", "unlock", str(path))
            try:
                failed = finished_worktrees.git_remove_checkout(path, source, discard=False)
            finally:
                if record.exists():
                    _ = worktrees.git(source, "worktree", "lock", "--reason", mark, str(path), check=False)
            if failed is not None:
                return failed.reason
    with build_folders.authorized_removal_parent(path) as parent:
        released = build_folders.release_removed_folder(path, parent=parent)
    if released not in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
        return f"the checkout is removed; its lock and lease stay: {released.name}"
    return ""
