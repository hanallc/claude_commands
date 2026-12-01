#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Find finished build output in the folder model, and remove it when no process uses it."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from scripts.lib import build_folders, conf, copy_record, removal_guard

PROC_ROOT = Path("/proc")
CARGO_LOCK = ".cargo-lock"
# A Cargo target folder holds its lock in <profile>/ or <target triple>/<profile>/.
CARGO_LOCK_DEPTH = 2
# The newest write in these levels of an output folder is its last use.
USE_DEPTH = 2


class Mode(Enum):
    REPORT = "report"
    REMOVE = "remove"


class Finished(Enum):
    """Why no build can use the output folder again."""

    NO_WORKTREE = "its worktree is removed"
    MERGED = "its worktree is clean and each commit is on the default branch"


class Kept(Enum):
    """Why the tool keeps a finished output folder."""

    PROCESS = "a process uses the folder or its worktree"
    MOUNT = "a mount is at or below the folder"
    CARGO_LOCK = "Cargo holds a lock in the folder"
    BUILD_LOCK = "the build folder lock is held"
    RECENT = "a build used it within cleanup.live_hours"
    NOT_REMOVED = "the removal kept the folder"


@dataclass(frozen=True)
class Settings:
    mode: Mode
    live_seconds: int
    state_dir: Path


@dataclass(frozen=True)
class Candidate:
    path: Path
    worktree: Path
    finished: Finished


def settings() -> Settings:
    values = conf.read_or_repository("build_folders")
    return Settings(Mode(values.text("cleanup.enabled")), values.whole("cleanup.live_hours") * 3600,
                    Path(values.text("cleanup.state_dir")).expanduser())


def _git(worktree: Path, *arguments: str) -> str | None:
    result = subprocess.run(["git", "-C", str(worktree), *arguments], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, check=False)
    return result.stdout if result.returncode == 0 else None


def worktree_merged(worktree: Path) -> bool:
    """Check for no change, no untracked file and no commit outside the default branch of origin."""
    default = _git(worktree, "rev-parse", "--abbrev-ref", "origin/HEAD")
    status = _git(worktree, "status", "--porcelain", "--untracked-files=all")
    if default is None or status != "":
        return False
    ahead = _git(worktree, "rev-list", "--count", f"{default.strip()}..HEAD")
    return ahead is not None and ahead.strip() == "0"


def finished(form: build_folders.WorktreeOutput) -> tuple[Path, Finished | None]:
    """Find the worktree of the folder. Only a repository with a worktree folder and a visible unit name counts."""
    repository = copy_record.worktree_root() / form.repo
    worktree = repository / form.unit / form.short_name
    if form.unit.startswith(".") or not removal_guard.is_real_directory(repository):
        return worktree, None
    if not os.path.lexists(worktree):
        return worktree, Finished.NO_WORKTREE
    if worktree.is_dir() and not worktree.is_symlink() and worktree_merged(worktree):
        return worktree, Finished.MERGED
    return worktree, None


def candidates(root: Path) -> Iterator[Candidate]:
    """List each named worktree output folder that no build can use again."""
    if not removal_guard.is_real_directory(root):
        return
    for path, form in build_folders.form_folders(root, removal_guard.PROTECTED_TOP):
        if isinstance(form, build_folders.WorktreeOutput):
            worktree, reason = finished(form)
            if reason is not None:
                yield Candidate(path, worktree, reason)


def _under(link: str, folders: tuple[str, ...]) -> bool:
    return any(link == folder or link.startswith(folder + "/") for folder in folders)


def process_uses(*paths: Path) -> bool:
    """Check each readable process for a working folder, root, open file or mapped file under the paths."""
    folders = tuple(str(path) for path in paths)
    for process in PROC_ROOT.iterdir():
        if not process.name.isdigit():
            continue
        links: list[str] = []
        for name in ("cwd", "root"):
            try:
                links.append(os.readlink(process / name))
            except OSError:
                pass
        try:
            for descriptor in os.listdir(process / "fd"):
                try:
                    links.append(os.readlink(process / "fd" / descriptor))
                except OSError:
                    pass
        except OSError:
            pass
        try:
            with open(process / "maps", encoding="utf-8", errors="replace") as maps:
                links.extend(line.split(maxsplit=5)[5].rstrip("\n") for line in maps if line.count(" ") >= 5
                             and len(line.split(maxsplit=5)) == 6)
        except OSError:
            pass
        if any(_under(link.removesuffix(" (deleted)"), folders) for link in links):
            return True
    return False


def cargo_locks(path: Path, depth: int = CARGO_LOCK_DEPTH) -> Iterator[Path]:
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    for entry in entries:
        if entry.name == CARGO_LOCK and entry.is_file(follow_symlinks=False):
            yield Path(entry.path)
        elif depth > 0 and entry.is_dir(follow_symlinks=False):
            yield from cargo_locks(Path(entry.path), depth - 1)


def cargo_lock_held(path: Path) -> bool:
    """Try each Cargo lock without a wait. A lock that cannot be opened counts as held."""
    for lock in cargo_locks(path):
        try:
            descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return True
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(descriptor)
    return False


def last_use(path: Path, depth: int = USE_DEPTH) -> float:
    newest = 0.0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return time.time()
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        newest = max(newest, info.st_mtime)
        if depth > 0 and stat.S_ISDIR(info.st_mode):
            newest = max(newest, last_use(Path(entry.path), depth - 1))
    return newest


def size(path: Path) -> int:
    total = 0
    try:
        device = os.lstat(path).st_dev
    except OSError:
        return 0
    stack = [path]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if info.st_dev != device:
                continue
            total += info.st_blocks * 512
            if stat.S_ISDIR(info.st_mode):
                stack.append(Path(entry.path))
    return total


def in_use(candidate: Candidate) -> Kept | None:
    if not build_folders.may_remove_folder_tree(candidate.path):
        return Kept.MOUNT
    if process_uses(candidate.path, candidate.worktree):
        return Kept.PROCESS
    if cargo_lock_held(candidate.path):
        return Kept.CARGO_LOCK
    return None


def check(candidate: Candidate, values: Settings, now: float) -> Kept | None:
    if candidate.finished is Finished.MERGED and now - last_use(candidate.path) < values.live_seconds:
        return Kept.RECENT
    return in_use(candidate)


def remove(candidate: Candidate) -> Kept | None:
    """Remove the folder under the exclusive build folder lock, after the use checks pass again.

    The removal runs the checks only while it holds the lock. No check means it did not get the lock.
    """
    checked: list[Kept | None] = []

    def prepare() -> bool:
        checked.append(in_use(candidate))
        return checked[-1] is None

    if build_folders.remove_build_folder(candidate.path, wait=False, prepare=prepare):
        return None
    if not checked:
        return Kept.BUILD_LOCK
    return checked[-1] or Kept.NOT_REMOVED


def gib(count: int) -> str:
    return f"{count / 2**30:.1f} GiB"


def run(values: Settings, now: float) -> int:
    root = build_folders.build_root()
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
    values.state_dir.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    freed = 0
    for candidate in candidates(root):
        kept = check(candidate, values, now)
        bytes_used = size(candidate.path)
        if kept is None and values.mode is Mode.REMOVE:
            kept = remove(candidate)
            result = "removed" if kept is None else f"kept: {kept.value}"
            freed += bytes_used if kept is None else 0
        else:
            result = "would remove" if kept is None else f"kept: {kept.value}"
        lines.append(f"{candidate.path}\t{gib(bytes_used)}\t{candidate.finished.value}\t{result}")
        print(f"build cleanup: {candidate.path} ({gib(bytes_used)}, {candidate.finished.value}): {result}")
    listing = values.state_dir / f"{stamp}-{values.mode.value}.txt"
    _ = listing.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    with open(values.state_dir / "runs.log", "a", encoding="utf-8") as log:
        _ = log.write(f"{stamp}\t{values.mode.value}\t{len(lines)} folders\t{gib(freed)} removed\t{listing}\n")
    print(f"build cleanup: {values.mode.value}: {len(lines)} finished folders, {gib(freed)} removed; list {listing}")
    return 0


def main(argv: list[str]) -> int:
    if argv:
        print("usage: build_cleanup.py", file=sys.stderr)
        return 2
    return run(settings(), time.time())


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
