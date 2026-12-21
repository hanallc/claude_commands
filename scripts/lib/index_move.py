"""Move a checkout with Git's index lock held, so no process reads a new index with an old HEAD (List 5889).

A move takes `index.lock`, lets Git write a private index beside the live index, moves the ref, and then puts the
private index in place. Git commands and lock-aware hooks wait while the lock is held.
"""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
from typing import TypedDict

from scripts.lib import git_index


class IndexLock(TypedDict):
    device: int
    inode: int


def _git_path(checkout: Path, name: str) -> Path:
    shown = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--path-format=absolute", "--git-path", name],
                           capture_output=True, text=True, check=True)
    return Path(shown.stdout.strip())


def index_path(checkout: Path) -> Path:
    return _git_path(checkout, "index")


def private_index(checkout: Path) -> Path:
    """The index that a move writes before the ref moves; it replaces the live index after the ref moves."""
    return _git_path(checkout, "waiting-rows.index")


def take(checkout: Path) -> IndexLock:
    """Hold Git's index lock for the whole move."""
    lock = index_path(checkout).with_suffix(".lock")
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise OSError(f"{lock} exists: another Git command changes the index. Move again after it ends") from None
    try:
        state = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    return IndexLock(device=state.st_dev, inode=state.st_ino)


def private_environment(checkout: Path) -> dict[str, str]:
    """Copy the live index to the private index and name it for Git."""
    private = private_index(checkout)
    git_index.private_copy(index_path(checkout), private)
    return {**os.environ, "GIT_INDEX_FILE": str(private)}


def end(checkout: Path, held: IndexLock, *, moved: bool) -> None:
    """Put the private index in place when the ref moved, or drop it, then remove the move's own lock."""
    private = private_index(checkout)
    if moved and private.exists():
        os.replace(private, index_path(checkout))
    else:
        private.unlink(missing_ok=True)
    lock = index_path(checkout).with_suffix(".lock")
    try:
        state = lock.lstat()
    except FileNotFoundError:
        return
    if (state.st_dev, state.st_ino) == (held["device"], held["inode"]):
        lock.unlink()


@contextmanager
def one_lock_move(checkout: Path) -> Generator[dict[str, str]]:
    """Give Git an environment with the private index; the ref must move inside the block.

    When the block ends without an error, the private index replaces the live index. After an error, the live index
    stays and the private index is dropped.
    """
    held = take(checkout)
    moved = False
    try:
        environment = private_environment(checkout)
        yield environment
        moved = True
    finally:
        end(checkout, held, moved=moved)
