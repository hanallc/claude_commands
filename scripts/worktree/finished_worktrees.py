"""Make a worktree after checking for finished worktrees."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
import errno
from enum import Enum
import fcntl
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys

from scripts.agents.remote import local_machine
from scripts.lib import build_folder_lock, build_folders, finished_output, git_files, merged_branch, process_start, removal_guard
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


def matches_repository(path: Path, common_dir: Path) -> bool:
    try:
        return git_files.at(path).common_dir == common_dir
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
                            keep_unstarted: bool = False) -> tuple[Path, ...]:
    """Return each finished worktree of the unit."""
    return tuple(row.path for row in assess_unit_worktrees(
        source, unit_folder, unit, snapshot, read_directories=read_directories, paths=paths,
        keep_unstarted=keep_unstarted) if isinstance(row, FinishedWorktree))


class WorktreeKeepReason(Enum):
    UNIT_HOME = "the worktree is a unit home"
    MERGE_GATE = "the worktree is the gate checkout of a merge checkpoint"
    LOCK_HELD = "a process holds the checkout lock"
    UNSTARTED = "the worktree has no recorded commit of its own"
    AWAITING_MAIN = "the worktree has commits outside origin/main"
    ANCESTRY_UNAVAILABLE = "Git could not check whether the worktree is on origin/main"
    DIRTY = "the worktree has tracked or untracked changes"
    IGNORED_FILES = "the worktree has ignored files that no build or tool makes again"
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
                          keep_unstarted: bool = False,
                          ) -> tuple[FinishedWorktree | KeptWorktree, ...]:
    """Run the finished-worktree checks and retain each reason a worktree stays."""
    unit_folder = unit_folder.resolve()
    if paths is None:
        paths = tuple(tree.path for tree in worktrees.linked_trees(source))
    if not paths:
        return ()
    common_dir = git_files.at(source).common_dir
    homes = {path.resolve() for path in snapshot.published_folders(local_machine())}
    rows: list[FinishedWorktree | KeptWorktree] = []
    clean_landed: list[Path] = []
    for path in paths:
        path = path.resolve()
        if not matches_repository(path, common_dir):
            continue
        if not belongs_to_unit(path, unit_folder, unit, snapshot):
            continue
        if any(home.is_relative_to(path) for home in homes):
            rows.append(KeptWorktree(path, WorktreeKeepReason.UNIT_HOME))
            continue
        if (in_use := gate_or_lock_keep(path)) is not None:
            rows.append(KeptWorktree(path, in_use))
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
        elif isinstance(worktrees.ignored_files_check(path), worktrees.Kept):
            rows.append(KeptWorktree(path, WorktreeKeepReason.IGNORED_FILES))
        else:
            clean_landed.append(path)
    if not clean_landed:
        return tuple(rows)
    directories = read_directories()
    if isinstance(directories, ProcessDirectoriesUnreadable):
        return (*rows, *(KeptWorktree(path, WorktreeKeepReason.PROCESS_SCAN_UNAVAILABLE) for path in clean_landed))
    rows.extend(KeptWorktree(path, WorktreeKeepReason.IN_USE) if occupied(path, directories) else FinishedWorktree(path)
                for path in clean_landed)
    return tuple(rows)


def gate_or_lock_keep(path: Path) -> WorktreeKeepReason | None:
    """Keep the gate checkout of a merge checkpoint and a checkout whose lock a process holds."""
    if (git_files.at(path).git_dir / worktrees.CHECKPOINT_GATE_OWNER).exists():
        return WorktreeKeepReason.MERGE_GATE
    if checkout_lock_held(path):
        return WorktreeKeepReason.LOCK_HELD
    return None


@contextmanager
def hold_checkout_lock(path: Path) -> Generator[None]:
    """Hold the lock beside the checkout through its removal; raise BlockingIOError when a process holds it.

    A checkout with no lock file gets one, so a process that opens the lock later waits for the removal.
    """
    with build_folder_lock.hold_named_lock(path, path.parent, mode=fcntl.LOCK_EX, create=True,
                                           busy=BlockingIOError(WorktreeKeepReason.LOCK_HELD.value),
                                           changed=BlockingIOError(WorktreeKeepReason.LOCK_HELD.value)):
        yield


def checkout_lock_held(path: Path) -> bool:
    """Tell if a process holds the lock beside the checkout; a lock that cannot be read counts as held."""
    try:
        return build_folder_lock.probe(path, path.parent, lambda: build_folder_lock.NO_WAIT) == "held"
    except (OSError, ValueError):
        return True


def occupied(path: Path, directories: ProcessDirectoriesRead) -> bool:
    """Tell if a process works in the checkout; a removed working folder reads "<path> (deleted)"."""
    deleted_paths = tuple(Path(str(cwd).removesuffix(" (deleted)"))
                          for cwd in directories.paths if cwd.name.endswith(" (deleted)"))
    return any(cwd.is_relative_to(path) for cwd in (*directories.paths, *deleted_paths))


@dataclass(frozen=True)
class UncommittedWork:
    """The checkout holds uncommitted, untracked or kept ignored files; the producer and the showrunner decide."""

    path: Path
    reason: str


class FinishExit(Enum):
    """The exit codes of `worktrees.py finish`."""

    FINISHED = 0
    KEPT = 1
    PUSHED_NOT_ON_MAIN = 3
    UNCOMMITTED_WORK = 4


def output_folder(record: worktree_records.WorktreeRecord) -> Path | None:
    """The build output of the worktree when it exists."""
    if not isinstance(record.layout, worktree_records.RecordedWorktreeOutput):
        return None
    output = worktrees.checked_output(record.layout)
    return output if os.path.lexists(output) else None


def output_lease_use(output: Path) -> str:
    """Probe the locks of the build output that its removal takes later."""
    with (build_folders.authorized_removal_parent(output) as parent,
          finished_output.form_folder_locks(output, parent=parent) as lease):
        return lease if isinstance(lease, str) else ""


def check_finish(path: Path, record: worktree_records.WorktreeRecord, *, discard: bool = False,
                 ) -> worktrees.Kept | worktrees.NotOnMain | UncommittedWork | None:
    """Run every check before the first removal, so a refusal changes nothing.

    Discard skips the checks of the work: uncommitted files and commits that are not on main.
    """
    if not discard:
        dirty = worktrees.dirty_check(path, all_untracked=True)
        if isinstance(dirty, worktrees.Kept):
            return UncommittedWork(path, dirty.reason)
        if isinstance(ignored := worktrees.ignored_files_check(path), worktrees.Kept):
            return UncommittedWork(path, ignored.reason)
    repo = Path(record.repo)
    snapshot = worktrees.staff_record()
    if kept := worktrees.check_landed_record(record, snapshot, worktree_records.worktree_branches(repo),
                                             keep_without_own_work=False, discard=discard):
        return kept
    if (in_use := gate_or_lock_keep(path)) is not None:
        return worktrees.Kept(path, in_use.value)
    heads = merged_branch.AdvertisedHeads()
    found = worktrees.discard_cleanup_tips(record, heads) if discard else worktrees.main_cleanup_tips(record, heads)
    if isinstance(found, (worktrees.Kept, worktrees.NotOnMain)):
        return found
    if reason := (worktrees.origin_retention(f"refs/heads/{record.branch}")
                  or worktrees.branch_keep_reason(repo, record.branch, snapshot, removing=path)):
        return worktrees.Kept(path, reason)
    directories = process_directories()
    if isinstance(directories, ProcessDirectoriesUnreadable):
        return worktrees.Kept(path, WorktreeKeepReason.PROCESS_SCAN_UNAVAILABLE.value)
    if occupied(path, directories):
        return worktrees.Kept(path, WorktreeKeepReason.IN_USE.value)
    if (output := output_folder(record)) is not None and (reason := output_lease_use(output)):
        return worktrees.Kept(path, f"the build output {output} is in use: {reason}")
    return None


def remove_checkout(path: Path, record: worktree_records.WorktreeRecord, *,
                    discard: bool = False) -> worktrees.Kept | None:
    """Remove the checkout under its publication names; Git refuses a checkout with changes unless discard."""
    names = worktrees.checkout_publication_names(path, record.layout)
    with build_folders.hold_publication_names(names), worktrees.move_lock():
        if reason := build_folders.publication_removal_use(names):
            return worktrees.Kept(path, reason)
        try:
            with hold_checkout_lock(path):
                result = worktrees.git(Path(record.repo), "worktree", "remove", *(("--force",) if discard else ()),
                                       str(path), check=False)
        except BlockingIOError:
            return worktrees.Kept(path, WorktreeKeepReason.LOCK_HELD.value)
        if result.returncode:
            return worktrees.Kept(path, "git worktree remove: " + removal_guard.single_line(
                result.stderr or result.stdout or f"exit {result.returncode}"))
    return None


def remove_output(output: Path) -> str:
    """Remove the build output of a removed checkout; return the reason it stays."""
    with build_folders.authorized_removal_parent(output) as parent:
        result = finished_output.remove_finished_output(output, parent=parent)
    return result.reason if isinstance(result, removal_guard.Kept) else ""


def finish(path: Path, *, discard: bool = False,
           ) -> worktrees.Ended | worktrees.Kept | worktrees.NotOnMain | UncommittedWork:
    """Remove a finished worktree, its build output, its local branch and its origin branch.

    Discard also drops uncommitted work and branch commits that are not on main.
    A rerun after a stop continues from the first part that is still present.
    """
    record_path = worktree_records.record_file(path)
    try:
        revision = worktrees.worktree_record_revision(record_path)
        record = worktree_records.read_record(record_path)
    except FileNotFoundError:
        return worktrees.Kept(path, "the worktree has no record from worktrees.py make")
    if Path(record.path).resolve() != path:
        return worktrees.Kept(path, f"the worktree record names {record.path}")
    if os.path.lexists(path):
        if (refusal := check_finish(path, record, discard=discard)) is not None:
            return refusal
        if (kept := remove_checkout(path, record, discard=discard)) is not None:
            return kept
    if (output := output_folder(record)) is not None and (reason := remove_output(output)):
        return worktrees.Kept(output, f"the checkout is removed; its build output stays: {reason}")
    return worktrees.finish_absent_record(worktrees.PendingWorktreeEnd(record, record_path, revision),
                                          merged_branch.AdvertisedHeads(), keep_without_own_work=False,
                                          discard=discard)


def finish_command(path: Path, *, discard: bool = False) -> int:
    """Run `worktrees.py finish`: print one line and return its exit code."""
    try:
        result = finish(path.expanduser().resolve(), discard=discard)
    except (worktree_records.Refused, OSError, ValueError, KeyError, TypeError, staff.StaffRefused,
            subprocess.SubprocessError) as error:
        print(f"{path} kept: {removal_guard.single_line(error)}", file=sys.stderr)
        return FinishExit.KEPT.value
    match result:
        case worktrees.Ended(path=ended, branch=branch):
            print(f"finished {ended}: removed the checkout, its build output and branch {branch} here and on origin")
            return FinishExit.FINISHED.value
        case UncommittedWork(path=kept, reason=reason):
            print(f"{kept} kept: {reason}. The producer and the showrunner decide; "
                  + "finish --discard drops the work and both branches.")
            return FinishExit.UNCOMMITTED_WORK.value
        case worktrees.NotOnMain(path=kept, reason=reason, pushed=True):
            print(f"{kept} kept: the branch is on origin and not on main: {reason}. Send this line to bob.")
            return FinishExit.PUSHED_NOT_ON_MAIN.value
        case worktrees.NotOnMain(path=kept, reason=reason) | worktrees.Kept(path=kept, reason=reason):
            print(f"{kept} kept: {reason}")
            return FinishExit.KEPT.value


def main(arguments: list[str]) -> int:
    if len(arguments) != 3:
        print("usage: make_worktree.sh <repo-word> <unit> <short-name>", file=sys.stderr)
        return 2
    repo, unit, short_name = arguments
    try:
        checkout = build_folders.worktree_path(repo, unit, short_name)
        source = build_folders.verified_main_checkouts().get(repo)
        if source is None:
            raise worktrees.UnknownRepoWord(f"repo name is not approved: {repo}")
        snapshot = worktrees.staff_record()
        finished = finished_worktrees(source, checkout.resolve(), unit, snapshot)
        if not finished:
            root = build_folders.build_root()
            with build_folders.use_build_root(root):
                layout = worktrees.output_record(repo, unit, short_name)
            guard = removal_guard.read(build_top=root, allow_missing_root=True)
            if guard.match_planned_path(layout.output) is not removal_guard.Form.SHORT:
                raise removal_guard.Refused(removal_guard.RefusalReason.UNMATCHED_FORM, str(layout.output))
            paths = worktrees.CheckedWorktreePaths(checkout, layout, guard.build_root)
            print(worktrees.make(repo, unit, short_name, snapshot, checked_paths=paths))
            return 0
    except worktree_records.Refused as error:
        print(error, file=sys.stderr)
        return error.code
    except (OSError, ValueError, KeyError, staff.StaffRefused, removal_guard.Refused,
            subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1
    print(idle_refusal(unit, finished), file=sys.stderr)
    return 1


def idle_refusal(unit: str, finished: tuple[Path, ...]) -> str:
    """Name each idle worktree of the unit with its finish command."""
    return "\n".join((f"{unit} has an idle worktree. Finish it before you make a new one:",
                      *(f"~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish {shlex.quote(str(path))}"
                        for path in finished)))


def make_refusal(repo: str, unit: str, short_name: str, snapshot: staff.StaffSnapshot) -> str:
    """The refusal of `worktrees.py make` while the unit has an idle worktree, or nothing."""
    source = build_folders.verified_main_checkouts().get(repo)
    if source is None:
        return ""
    finished = finished_worktrees(source, build_folders.worktree_path(repo, unit, short_name).resolve(), unit, snapshot,
                                  read_directories=process_directories)
    return idle_refusal(unit, finished) if finished else ""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
