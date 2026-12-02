"""Make a worktree after checking for finished worktrees."""

from collections.abc import Callable
from dataclasses import dataclass
import errno
from enum import Enum
import os
from pathlib import Path
import platform
import shlex
import stat
import subprocess
import sys

from scripts.agents.remote import local_machine
from scripts.lib import build_folders, git_files, process_start
from scripts.production import staff
from scripts.worktree import worktree_records, worktrees


MAC_SCAN_SECONDS = 1


@dataclass(frozen=True)
class ProcessDirectoriesRead:
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class ProcessDirectoriesUnreadable:
    """The scan cannot prove that a worktree has no process inside it."""


# The kernel sets PF_EXITING in the task flags at the start of exit, before it frees the cwd.
PF_EXITING = 0x4


def thread_in_exit(stat: Path) -> bool:
    """Read the thread stat again: a missing entry, state Z or X, or the PF_EXITING flag proves exit."""
    try:
        _, separator, rest = stat.read_bytes().rpartition(b")")
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    fields = rest.split()
    if not separator or len(fields) <= 6 or not fields[6].isdigit():
        return False
    return fields[0] in (b"Z", b"X", b"x") or bool(int(fields[6]) & PF_EXITING)


def linux_process_directories(proc: Path) -> ProcessDirectoriesRead | ProcessDirectoriesUnreadable:
    paths: list[Path] = []
    uid = os.getuid()
    try:
        for process in proc.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid != uid:
                    continue
            except (FileNotFoundError, ProcessLookupError):
                continue
            tasks = process / "task"
            try:
                threads = [thread for thread in tasks.iterdir() if thread.name.isdecimal()]
            except (FileNotFoundError, ProcessLookupError):
                threads = []
            if not threads:
                # The task directory can be unavailable after the leader exits.
                if isinstance(process_start.proc_table_start(int(process.name), proc), process_start.Gone):
                    continue
                return ProcessDirectoriesUnreadable()

            before = len(paths)
            permission_denied = False
            for thread in threads:
                try:
                    cwd = (thread / "cwd").readlink()
                except PermissionError:
                    permission_denied = True
                    continue
                except OSError as error:
                    # A thread in exit has no cwd; skip it only when a second read proves the exit.
                    if error.errno == errno.ENOENT and thread_in_exit(thread / "stat"):
                        continue
                    state = process_start.proc_table_start(int(thread.name), tasks)
                    if isinstance(state, (process_start.Gone, process_start.Zombie)):
                        continue
                    return ProcessDirectoriesUnreadable()
                if not cwd.is_absolute():
                    return ProcessDirectoriesUnreadable()
                paths.append(cwd)
            if len(paths) == before and not permission_denied:
                state = process_start.proc_table_start(int(process.name), proc)
                if not isinstance(state, (process_start.Gone, process_start.Zombie)):
                    return ProcessDirectoriesUnreadable()
    except OSError:
        return ProcessDirectoriesUnreadable()
    return ProcessDirectoriesRead(tuple(paths)) if paths else ProcessDirectoriesUnreadable()


def mac_process_directories() -> ProcessDirectoriesRead | ProcessDirectoriesUnreadable:
    try:
        result = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn", "-u", str(os.getuid())], capture_output=True,
                                text=True, errors="surrogateescape", timeout=MAC_SCAN_SECONDS, check=False)
        if result.returncode not in (0, 1) or result.stderr or not result.stdout.startswith("p"):
            return ProcessDirectoriesUnreadable()
        paths: list[Path] = []
        for process in result.stdout[1:].rstrip("\n").split("\np"):
            pid, *fields = process.split("\n")
            if not pid.isdecimal() or not fields or len(fields) % 2:
                return ProcessDirectoriesUnreadable()
            for descriptor, name in zip(fields[::2], fields[1::2], strict=True):
                if descriptor != "fcwd" or not name.startswith("n/") or "\\" in name:
                    return ProcessDirectoriesUnreadable()
                paths.append(Path(name[1:]))
        return ProcessDirectoriesRead(tuple(paths))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ProcessDirectoriesUnreadable()


def process_directories() -> ProcessDirectoriesRead | ProcessDirectoriesUnreadable:
    system = platform.system()
    if system == "Linux":
        return linux_process_directories(Path("/proc"))
    if system == "Darwin":
        return mac_process_directories()
    return ProcessDirectoriesUnreadable()


def belongs_to_unit(path: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot) -> bool:
    try:
        record = worktree_records.checkout_record(path)
        if record is None:
            return path.parent == unit_folder and not worktree_records.record_file(path).is_symlink()
    except (OSError, ValueError):
        return False
    if isinstance(record.layout, worktree_records.RecordedWorktreeOutput):
        return record.layout.unit == unit
    owner = snapshot.owner_of(record.owner)
    if owner is not None and owner.kind == "unit":
        return owner.name == unit
    if record.owner == unit:
        return True
    if any(row.kind == "unit" and row.name == record.owner for row in snapshot.rows):
        return False
    return path.parent == unit_folder


def matches_repository(path: Path, common_dir: Path, *, require_registration: bool = False) -> bool:
    try:
        checkout = git_files.at(path)
        if checkout.common_dir != common_dir:
            return False
        if not require_registration:
            return True
        registrations = common_dir / "worktrees"
        if checkout.git_dir.parent != registrations:
            return False
        pointer = os.open(checkout.git_dir / "gitdir", os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(pointer).st_mode):
                return False
            with os.fdopen(pointer, encoding="utf-8", errors="surrogateescape", closefd=False) as stream:
                target = stream.read().removesuffix("\n")
        finally:
            os.close(pointer)
        return bool(target) and (checkout.git_dir / target).resolve() == (checkout.toplevel / ".git").resolve()
    except (OSError, ValueError, RuntimeError):
        return False


# HEAD reflog actions that make a commit in the worktree.
COMMIT_ACTIONS = ("commit", "cherry-pick", "revert", "rebase (pick)")


def unstarted(path: Path) -> bool:
    """Check from the HEAD reflog of the worktree that no commit was made in it.

    A unit makes a worktree for its next work. Before its first commit, a fast-forward to main can put
    HEAD on main, but the worktree is not finished. A reflog that cannot be read counts as unstarted.
    """
    log = worktree_records.git(path, "reflog", "--format=%gs", "HEAD", check=False)
    if log.returncode:
        return True
    return not any(line.startswith(COMMIT_ACTIONS) or "Merge made by" in line for line in log.stdout.splitlines())


def finished_worktrees(source: Path, destination: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                       read_directories: Callable[[], ProcessDirectoriesRead | ProcessDirectoriesUnreadable]
                       = process_directories) -> tuple[Path, ...]:
    """Return each finished worktree that prevents creation at the destination."""
    paths = tuple(tree.path for tree in worktrees.linked_trees(source))
    if not paths:
        return ()
    common_dir = git_files.at(source).common_dir
    if destination in paths and matches_repository(destination, common_dir):
        # A retry for a registered checkout creates no new worktree.
        return ()
    return finished_unit_worktrees(source, destination.parent, unit, snapshot, read_directories=read_directories,
                                   paths=paths)


def finished_unit_worktrees(source: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                            read_directories: Callable[[], ProcessDirectoriesRead | ProcessDirectoriesUnreadable]
                            = process_directories, paths: tuple[Path, ...] | None = None,
                            keep_unstarted: bool = False, unit_folder_only: bool = False) -> tuple[Path, ...]:
    """Return each finished worktree of the unit."""
    return tuple(row.path for row in assess_unit_worktrees(
        source, unit_folder, unit, snapshot, read_directories=read_directories, paths=paths,
        keep_unstarted=keep_unstarted, unit_folder_only=unit_folder_only) if isinstance(row, FinishedWorktree))


class WorktreeKeepReason(Enum):
    UNIT_HOME = "the worktree is a unit home"
    UNSTARTED = "the worktree has no recorded commit of its own"
    AWAITING_MAIN = "the worktree has commits outside origin/main"
    ANCESTRY_UNAVAILABLE = "Git could not check whether the worktree is on origin/main"
    DIRTY = "the worktree has tracked or untracked changes"
    STATUS_UNAVAILABLE = "Git could not check the worktree status"
    PROCESS_SCAN_UNAVAILABLE = "the process scan is unavailable"
    IN_USE = "a process works in the checkout"


@dataclass(frozen=True)
class KeptWorktree:
    path: Path
    reason: WorktreeKeepReason


@dataclass(frozen=True)
class FinishedWorktree:
    path: Path


def assess_unit_worktrees(source: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                          read_directories: Callable[[], ProcessDirectoriesRead | ProcessDirectoriesUnreadable]
                          = process_directories, paths: tuple[Path, ...] | None = None,
                          keep_unstarted: bool = False, unit_folder_only: bool = False,
                          ) -> tuple[FinishedWorktree | KeptWorktree, ...]:
    """Run the finished-worktree checks and retain each reason a worktree stays."""
    unit_folder = unit_folder.resolve()
    if unit_folder_only:
        with os.scandir(unit_folder) as entries:
            paths = tuple(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    elif paths is None:
        paths = tuple(tree.path for tree in worktrees.linked_trees(source))
    if not paths:
        return ()
    common_dir = git_files.at(source).common_dir
    machine = local_machine()
    homes = {row.worktree.path.resolve() for row in snapshot.rows if row.kind == "unit"
             and isinstance(row.worktree, staff.PresentWorktree) and row.worktree.machine == machine}
    rows: list[FinishedWorktree | KeptWorktree] = []
    clean_landed: list[Path] = []
    for path in paths:
        path = path.resolve()
        if not matches_repository(path, common_dir, require_registration=unit_folder_only):
            continue
        if not belongs_to_unit(path, unit_folder, unit, snapshot):
            continue
        if path in homes:
            rows.append(KeptWorktree(path, WorktreeKeepReason.UNIT_HOME))
            continue
        if keep_unstarted and unstarted(path):
            rows.append(KeptWorktree(path, WorktreeKeepReason.UNSTARTED))
            continue
        ancestor = worktree_records.git(path, "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main",
                                 check=False)
        if ancestor.returncode:
            reason = (WorktreeKeepReason.AWAITING_MAIN if ancestor.returncode == 1
                      else WorktreeKeepReason.ANCESTRY_UNAVAILABLE)
            rows.append(KeptWorktree(path, reason))
            continue
        status = worktree_records.git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                               check=False)
        if status.returncode or status.stderr:
            rows.append(KeptWorktree(path, WorktreeKeepReason.STATUS_UNAVAILABLE))
        elif status.stdout:
            rows.append(KeptWorktree(path, WorktreeKeepReason.DIRTY))
        else:
            clean_landed.append(path)
    if not clean_landed:
        return tuple(rows)
    directories = read_directories()
    if isinstance(directories, ProcessDirectoriesUnreadable):
        return (*rows, *(KeptWorktree(path, WorktreeKeepReason.PROCESS_SCAN_UNAVAILABLE) for path in clean_landed))
    deleted_paths = tuple(Path(str(cwd).removesuffix(" (deleted)"))
                          for cwd in directories.paths if cwd.name.endswith(" (deleted)"))
    occupied_paths = directories.paths + deleted_paths
    rows.extend(KeptWorktree(path, WorktreeKeepReason.IN_USE)
                if any(cwd.is_relative_to(path) for cwd in occupied_paths) else FinishedWorktree(path)
                for path in clean_landed)
    return tuple(rows)


def main(arguments: list[str]) -> int:
    if len(arguments) != 3:
        print("usage: make_worktree.sh <repo-word> <unit> <short-name>", file=sys.stderr)
        return 2
    repo, unit, short_name = arguments
    try:
        destination = build_folders.worktree_path(repo, unit, short_name).resolve()
        source = worktree_records.main_checkout_for_word(repo)
        snapshot = worktrees.staff_record()
        finished = finished_worktrees(source, destination, unit, snapshot)
        if not finished:
            print(worktrees.make(repo, unit, short_name, snapshot))
            return 0
    except worktree_records.Refused as error:
        print(error, file=sys.stderr)
        return error.code
    except (OSError, ValueError, KeyError, staff.StaffRefused, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"{unit} has finished worktrees.", *finished, sep="\n", file=sys.stderr)
    print("1. Get the showrunner's yes for each exact path.", file=sys.stderr)
    print("2. Write each record in ~/.local/state/removal-lists/by-hand.log as " +
          "~/.claude/docs/as-built/removal-by-hand.md specifies.", file=sys.stderr)
    print("3. Run one removal command per path.", file=sys.stderr)
    for path in finished:
        print(shlex.join(["git", "-C", str(source), "worktree", "remove", str(path)]), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
