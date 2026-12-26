"""Make a worktree after checking for finished worktrees."""

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from enum import Enum
import fcntl
from functools import cache
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import time
from typing import Protocol, cast

from scripts.agents.remote import local_machine
from scripts.lib import build_folder_lock, build_folders, checkout_safety, conf, copy_record, finished_output, git_files, merged_branch, removal_guard
from scripts.lib.checkout_safety import WorktreeKeepReason as WorktreeKeepReason
from scripts.mac_test import fix_return
from scripts.production import production_doc, staff
from scripts.production.development_roles import base_kind
from scripts.worktree import settings_template, worktree_records, worktrees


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


def repository_fault(path: Path, common_dir: Path) -> str:
    """Give the reason that the path is not a readable worktree of the repository, or an empty text."""
    try:
        found = git_files.at(path).common_dir
    except (OSError, ValueError, RuntimeError) as error:
        return f"cannot read the Git data of the worktree: {removal_guard.single_line(error)}"
    return "" if found == common_dir else f"the folder belongs to a different repository: {found}"


def unclaimed_reason(path: Path, unit_folder: Path, snapshot: staff.StaffSnapshot) -> str:
    """Give the reason that no unit gets a worktree in this unit folder, or an empty text if another unit gets it."""
    try:
        record = worktree_records.checkout_record(path)
    except (OSError, ValueError) as error:
        return f"cannot read the worktree record: {removal_guard.single_line(error)}"
    if record is None:
        return "the worktree record is a link that names no file"
    for row in snapshot.rows:
        folder = unit_folder.parent / row.name
        if row.kind == "unit" and removal_guard.is_real_directory(folder) and belongs_to_unit(path, folder, row.name, snapshot):
            return ""
    owner = record.layout.unit if isinstance(record.layout, worktree_records.RecordedWorktreeOutput) else record.owner
    return f"the worktree record names {owner!r}, and no unit with this name has a folder in {unit_folder.parent}"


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
                       read_directories: checkout_safety.ProcessDirectoryScan
                       = checkout_safety.process_directories) -> tuple[Path, ...]:
    """Return each finished worktree that prevents creation at the destination."""
    paths = tuple(tree.path for tree in worktrees.linked_trees(source))
    if not paths:
        return ()
    common_dir = git_files.at(source).common_dir
    if destination in paths and not repository_fault(destination, common_dir):
        # A retry for a registered checkout creates no new worktree.
        return ()
    return finished_unit_worktrees(source, destination.parent, unit, snapshot, read_directories=read_directories,
                                   paths=paths)


@dataclass(frozen=True)
class OpenPhase:
    """An open phase whose folder names no checkout. It is also the reason that a worktree of these units stays."""

    owner: str
    phase: str
    units: frozenset[str]

    @property
    def value(self) -> str:
        return removal_guard.single_line(f"open phase {self.phase} of {self.owner} names no worktree")


@dataclass(frozen=True)
class OpenWork:
    folders: frozenset[Path]
    phases: tuple[OpenPhase, ...] = ()


@dataclass(frozen=True)
class WorkRecordsUnreadable:
    """The sweep must keep every candidate."""


@dataclass(frozen=True)
class SkipOpenWorkCheck:
    """Make checks for idle worktrees without the extra sweep rules."""


UnfinishedWorkCheck = OpenWork | WorkRecordsUnreadable | SkipOpenWorkCheck
SKIP_OPEN_WORK = SkipOpenWorkCheck()


def run_work(run: Path) -> tuple[set[Path], set[str]]:
    """Return the folders that the open work of the run names, and each open phase that has no record of its checkout."""
    from scripts.direct import pass_record, phase_paths, phase_reservation, recorder_state
    from scripts.lib import session_folder

    # Without a usable session root, a missing recorder file does not show that the run has no open work.
    if run.name == session_folder.UNIT and (session_folder.session_root() is None or not session_folder.is_unit_folder(run)):
        raise ValueError("Cannot identify the session root for the unit folder")

    path = run / recorder_state.STATE_FILENAME
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return set(), set()
    if not stat.S_ISREG(mode):
        raise ValueError("Invalid recorder file")
    state = recorder_state.read_state(path)
    names = pass_record.object_dict(state.get(recorder_state.WORK_NAMES_KEY, {}))
    if names is None or any(not isinstance(name, str) or not name for name in names.values()):
        raise ValueError("Invalid work_names")
    folders = pass_record.open_worker_folders(state)
    phases = recorder_state.open_phase_ids(state)
    records = state.get(recorder_state.OPEN_PHASES_KEY, [])
    if not isinstance(records, list) or len(cast(list[object], records)) != len(phases):
        raise ValueError("Invalid open phases")
    unnamed: set[str] = set()
    for phase in phases:
        if not phase_paths.phase_directory_name(phase):
            raise ValueError("Invalid phase name")
        directory = phase_paths.phase_directory(run, phase)
        try:
            mode = directory.lstat().st_mode
        except FileNotFoundError:
            unnamed.add(phase)
            continue
        if not stat.S_ISDIR(mode) or not os.access(directory, os.R_OK | os.X_OK):
            raise ValueError(f"Unreadable phase folder {directory}")
        try:
            mode = (directory / phase_paths.WORKTREE_FILE).lstat().st_mode
        except FileNotFoundError:
            # A claim in the home worktree saves the baseline and no worktree file. The sweep never removes a home.
            if not phase_reservation.read_baseline_file(directory / phase_reservation.BASELINE_FILE):
                unnamed.add(phase)
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f"Invalid phase checkout file in {directory}")
        checkout = phase_reservation.phase_worktree_override(directory)
        if checkout is None or not checkout.is_absolute():
            raise ValueError(f"Invalid phase checkout in {directory}")
        folders.add(checkout)
    return folders, unnamed


def units_below(owner: staff.StaffRow | None, snapshot: staff.StaffSnapshot) -> frozenset[str]:
    """Name the owner if it is a unit, and each unit that reports to it at any depth.

    An unknown owner gives every unit. A producer does too, because no staff row names the producer of a showrunner.
    """
    if owner is not None and base_kind(owner.kind) == "producer":
        owner = None
    names: set[str] = set()
    for unit in snapshot.all_rows:
        if unit.kind != "unit":
            continue
        row: staff.StaffRow | None = unit
        while row is not None and owner is not None and row.id != owner.id:
            row = snapshot.parent_of(row)
        if row is not None:
            names.add(unit.name)
    return frozenset(names)


def open_work(snapshot: staff.StaffSnapshot) -> OpenWork | WorkRecordsUnreadable:
    """Check all open runs once per listing and again before each removal."""
    if snapshot.completeness is staff.StaffCompleteness.INCOMPLETE:
        print("cannot check open work because the staff record is incomplete")
        return WorkRecordsUnreadable()
    folders: set[Path] = set()
    phases: set[OpenPhase] = set()
    runs: dict[Path, set[tuple[str, frozenset[str]]]] = {}
    for row in snapshot.all_rows:
        if isinstance(row.run, staff.OpenRun):
            owner = snapshot.owner_of(row.id)
            runs.setdefault(row.run.path, set()).add(
                (row.name if owner is None else owner.name, units_below(owner, snapshot)))
    for run, owners in runs.items():
        try:
            named, unnamed = run_work(run.resolve())
            phases.update(OpenPhase(owner, phase, units) for owner, units in owners for phase in unnamed)
            for folder in named:
                for saved in {folder, folder.resolve()}:
                    folders.add(worktree_records.resolve_saved_path(saved).resolve())
        except (OSError, RuntimeError, ValueError) as error:
            print(removal_guard.single_line(f"cannot read the phase and worker task records of {run}: {error}"))
            return WorkRecordsUnreadable()
    return OpenWork(frozenset(folders), tuple(sorted(phases, key=lambda phase: (phase.owner, phase.phase))))


def open_work_keep_reason(path: Path, unit: str, work: UnfinishedWorkCheck) -> WorktreeKeepReason | OpenPhase | None:
    """Return the open work that keeps a worktree of the unit.

    An open phase that names no worktree can use each worktree of its unit, or of each unit below its showrunner. A
    phase of a producer can use each worktree. Nothing proves which one, so all of them stay.
    """
    if isinstance(work, WorkRecordsUnreadable):
        return WorktreeKeepReason.WORK_UNREADABLE
    if isinstance(work, SkipOpenWorkCheck):
        return None
    if any(folder.is_relative_to(path) for folder in work.folders):
        return WorktreeKeepReason.OPEN_WORK
    return next((phase for phase in work.phases if unit in phase.units), None)


def worktree_lint_copy_keep(path: Path) -> str:
    """Give the reason that a lint copy in a worktree or in its build output keeps the worktree."""
    try:
        record = worktree_records.checkout_record(path)
        output = None if record is None else worktrees.output_folder(record)
    except (OSError, ValueError, worktree_records.Refused) as error:
        return f"cannot read the build output of the worktree: {removal_guard.single_line(error)}"
    return finished_output.checkout_lint_copy_keep(path) or ("" if output is None else finished_output.lint_copy_keep(output))


def finished_unit_worktrees(source: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                            read_directories: checkout_safety.ProcessDirectoryScan
                            = checkout_safety.process_directories, paths: tuple[Path, ...] | None = None,
                            keep_unfinished_work: UnfinishedWorkCheck = SKIP_OPEN_WORK) -> tuple[Path, ...]:
    """Return each finished worktree of the unit."""
    return tuple(row.path for row in assess_unit_worktrees(
        source, unit_folder, unit, snapshot, read_directories=read_directories, paths=paths,
        keep_unfinished_work=keep_unfinished_work) if isinstance(row, FinishedWorktree))


@dataclass(frozen=True)
class KeptWorktree:
    path: Path
    reason: WorktreeKeepReason | OpenPhase


@dataclass(frozen=True)
class SkippedWorktree:
    """A worktree that gets no check, because the sweep cannot read it or no unit gets it."""

    path: Path
    reason: str


@dataclass(frozen=True)
class FinishedWorktree:
    path: Path
    in_other_commits: bool = False


def assess_unit_worktrees(source: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                          read_directories: checkout_safety.ProcessDirectoryScan
                          = checkout_safety.process_directories, paths: tuple[Path, ...] | None = None,
                          keep_unfinished_work: UnfinishedWorkCheck = SKIP_OPEN_WORK,
                          ) -> tuple[FinishedWorktree | KeptWorktree | SkippedWorktree, ...]:
    """Run the finished-worktree checks and retain each reason a worktree stays."""
    unit_folder = unit_folder.resolve()
    if paths is None:
        paths = tuple(tree.path for tree in worktrees.linked_trees(source))
    if not paths:
        return ()
    common_dir = git_files.at(source).common_dir
    homes = {path.resolve() for path in snapshot.published_folders(local_machine())}
    rows: list[FinishedWorktree | KeptWorktree | SkippedWorktree] = []
    read_once = cache(read_directories)
    for path in paths:
        path = path.resolve()
        if claimed := belongs_to_unit(path, unit_folder, unit, snapshot):
            skipped = repository_fault(path, common_dir)
        else:
            skipped = unclaimed_reason(path, unit_folder, snapshot) if path.parent == unit_folder else ""
        # Git also lists a worktree whose folder is gone.
        if skipped and os.path.lexists(path):
            rows.append(SkippedWorktree(path, skipped))
        if skipped or not claimed:
            continue
        if any(home.is_relative_to(path) for home in homes):
            rows.append(KeptWorktree(path, WorktreeKeepReason.UNIT_HOME))
            continue
        if production_checkout(path):
            rows.append(KeptWorktree(path, WorktreeKeepReason.PRODUCTION_CHECKOUT))
            continue
        if checkpoint_group_head(path):
            rows.append(KeptWorktree(path, WorktreeKeepReason.CHECKPOINT_GROUP))
            continue
        if (in_use := gate_or_lock_keep(path)) is not None:
            rows.append(KeptWorktree(path, in_use))
            continue
        if (reason := open_work_keep_reason(path, unit, keep_unfinished_work)) is not None:
            rows.append(KeptWorktree(path, reason))
            continue
        if isinstance(keep_unfinished_work, OpenWork) and unstarted(path):
            rows.append(KeptWorktree(path, WorktreeKeepReason.UNSTARTED))
            continue
        # Only the sweep ends a worktree here. A settings file still makes a worktree not idle for make.
        generated = () if isinstance(keep_unfinished_work, SkipOpenWorkCheck) else settings_template.template_copies(path)
        reason = checkout_safety.checkout_keep_reason(path, read_directories=read_once, generated=generated)
        in_other_commits = isinstance(keep_unfinished_work, OpenWork) and reason is WorktreeKeepReason.AWAITING_MAIN
        if in_other_commits:
            reason = checkout_safety.checkout_keep_reason(path, read_directories=read_once, generated=generated,
                                                          accept_equal_changes=True)
        if reason is not None:
            rows.append(KeptWorktree(path, reason))
        else:
            rows.append(FinishedWorktree(path, in_other_commits))
    return tuple(rows)


def production_checkout(path: Path) -> bool:
    """Tell if a production registers the checkout or its branch; a check that fails counts as registered.

    A merge integration checkout is clean and on origin/main after each promotion, but it is never finished.
    """
    try:
        head = git_files.head(git_files.at(path))
        branch = head.name if isinstance(head, git_files.OnBranch) else ""
        production_doc.require_removable_checkout(path, path, branch)
    except (production_doc.ProductionPathsError, OSError, ValueError, RuntimeError):
        return True
    return False


def checkpoint_group_head(path: Path) -> bool:
    """Tell if a merge checkpoint group ref points at HEAD; a check that fails counts as pointed at.

    A checkpoint group names its merge tips with refs under refs/checkpoint-groups; a checkout on such a tip
    is merge work, not a finished unit worktree.
    """
    result = worktree_records.git(path, "for-each-ref", "--points-at", "HEAD", "--format=%(refname)",
                                  "refs/checkpoint-groups", check=False)
    return bool(result.returncode or result.stdout.strip())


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


def output_lease_use(output: Path) -> str:
    """Probe the locks of the build output that its removal takes later."""
    with (build_folders.authorized_removal_parent(output) as parent,
          finished_output.form_folder_locks(output, parent=parent) as lease):
        return lease if isinstance(lease, str) else ""


@dataclass(frozen=True)
class CheckedFinish:
    snapshot: staff.StaffSnapshot
    discard_line: str = ""


def session_processes(pids: set[int]) -> set[int]:
    """Stop at the nearest agent. Only its descendants count as peers."""
    from scripts.agents import pane_record
    from scripts.lib import agent_program, process_start
    from scripts.message import process_table

    own = {os.getpid()}
    for pid in process_start.running_ancestor_starts():
        own.add(pid)
        if pids <= own:
            break
        try:
            arguments = pane_record.process_arguments(pid)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            continue
        if not (agent_program.is_claude_process(arguments) or agent_program.is_codex_process(arguments)):
            continue
        try:
            rows = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True,
                                           timeout=checkout_safety.MAC_SCAN_SECONDS)
            table = {int(child): process_table.Process(int(child), int(parent), "", "")
                     for child, parent in (line.split() for line in rows.splitlines())}
            own.update(child for child in pids if child in table and
                       process_table.nearest_named(table[child], table, {pid: "agent"}))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        break
    return own


def program_name(pid: int) -> str:
    try:
        name = subprocess.check_output(["ps", "-o", "comm=", "-p", str(pid)], text=True,
                                       stderr=subprocess.DEVNULL, timeout=checkout_safety.MAC_SCAN_SECONDS)
        return removal_guard.single_line(name.strip()) or "a program"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "a program"


def checkout_process_reason(path: Path) -> str:
    directories = checkout_safety.process_directories()
    if isinstance(directories, checkout_safety.ProcessDirectoriesUnreadable):
        return WorktreeKeepReason.PROCESS_SCAN_UNAVAILABLE.value
    # Threads can share a working folder. Count each process once.
    hits: dict[int, Path] = {}
    for entry in directories.paths:
        if entry.inside(path):
            _ = hits.setdefault(entry.pid, entry.path)
    if not hits:
        # A sealed program can mount the checkout and work at a different path.
        return WorktreeKeepReason.IN_USE.value if checkout_safety.occupied(path, directories) else ""
    own = session_processes(set(hits))
    pid = next((pid for pid in hits if pid in own), next(iter(hits)))
    name = program_name(pid)
    who = f"your own session ({name}, pid {pid})" if pid in own else f"{name} (pid {pid})"
    more = f", and {len(hits) - 1} more" if len(hits) > 1 else ""
    return f"{WorktreeKeepReason.IN_USE.value}: {who} in {removal_guard.single_line(str(hits[pid]))}{more}"


def ignored_work(path: Path) -> UncommittedWork | None:
    """Judge the ignored files of a finished worktree. An unchanged copy of the settings template does not keep it."""
    ignored = worktrees.ignored_files_check(path, generated=settings_template.template_copies(path))
    return UncommittedWork(path, ignored.reason) if isinstance(ignored, worktrees.Kept) else None


def finish_lint_copies(path: Path, output: Path | None, *, remove: bool) -> str:
    """Check every copy before a manual finish removes any copy."""
    if reason := finished_output.checkout_lint_copy_keep(path):
        return reason
    if output is None:
        return ""
    if unit_name_approval(path, output) is not finished_output.UnitNameApproval.WORKTREE_RECORD:
        # The record names the output of another worktree, so this checkout cannot prove its copies.
        return finished_output.lint_copy_keep(output)
    try:
        folders = finished_output.lint_copy_folders(output)
    except OSError as error:
        return f"cannot look for a lint copy: {removal_guard.single_line(error)}"
    saved: list[fix_return.SavedLintCopy] = []
    for folder in folders:
        result = fix_return.judge_lint_copy(path, folder)
        if isinstance(result, fix_return.KeptLintCopy):
            return result.reason
        saved.append(result)
    return fix_return.remove_saved_copies(saved) if remove else ""


def check_finish(path: Path, record: worktree_records.WorktreeRecord, *, accept_equal_changes: bool,
                 discard: bool = False, timeout: float | None = None, manual: bool = False,
                 ) -> worktrees.Kept | worktrees.NotOnMain | UncommittedWork | CheckedFinish:
    """Run every check before the first removal, so a refusal removes nothing.

    Discard skips the checks of the work: uncommitted files and commits that are not on main.
    It saves the commits under hidden refs as the last step.
    A manual finish accepts a lint copy when each change in it is saved. For the sweep, a lint copy keeps the checkout.
    """
    if not discard:
        dirty = worktrees.dirty_check(path, all_untracked=True)
        if isinstance(dirty, worktrees.Kept):
            return UncommittedWork(path, dirty.reason)
        if (ignored := ignored_work(path)) is not None:
            return ignored
    repo = Path(record.repo)
    snapshot = worktrees.staff_record()
    if kept := worktrees.check_landed_record(record, snapshot, worktree_records.worktree_branches(repo),
                                             keep_without_own_work=False, discard=discard):
        return kept
    if (in_use := gate_or_lock_keep(path)) is not None:
        return worktrees.Kept(path, in_use.value)
    heads = merged_branch.AdvertisedHeads(timeout)
    found = worktrees.discard_cleanup_tips(record, heads) if discard else worktrees.main_cleanup_tips(
        record, heads, accept_equal_changes=accept_equal_changes)
    if isinstance(found, (worktrees.Kept, worktrees.NotOnMain)):
        return found
    if reason := (worktrees.origin_retention(f"refs/heads/{record.branch}")
                  or worktrees.branch_keep_reason(repo, record.branch, snapshot, removing=path)):
        return worktrees.Kept(path, reason)
    if reason := checkout_process_reason(path):
        return worktrees.Kept(path, reason)
    if (output := worktrees.output_folder(record)) is not None and (reason := output_lease_use(output)):
        return worktrees.Kept(path, f"the build output {output} is in use: {reason}")
    copy = finish_lint_copies(path, output, remove=False) if manual and not discard else worktree_lint_copy_keep(path)
    if copy:
        return worktrees.Kept(path, copy)
    if output is not None and (reason := finished_output.unknown_names_keep(output)):
        return worktrees.Kept(path, output_next_step(f"the build output {output} stays: {reason}", path, discard=discard))
    if discard:
        return CheckedFinish(snapshot, worktrees.save_discard(record, found[1]))
    return CheckedFinish(snapshot)


class RemovalRecheck(Protocol):
    """The steps of a caller inside the locks of the checkout removal. A text keeps the checkout."""

    def before_lock(self) -> str:
        """Check the worktree again under its publication names."""
        ...

    def under_lock(self) -> staff.StaffSnapshot | str:
        """Check again under the checkout lock, and give the staff snapshot for the reservation release."""
        ...

    def removed(self) -> None:
        """Record the removal directly after Git removed the checkout."""
        ...


class CheckoutRemovalFailed(worktrees.Kept):
    """Every check passed, but Git did not remove the checkout."""


def remove_checkout(path: Path, record: worktree_records.WorktreeRecord, checked: CheckedFinish, *,
                    discard: bool = False, recheck: RemovalRecheck | None = None,
                    ) -> worktrees.Kept | UncommittedWork | None:
    """Release the reservations and remove the checkout under its publication names and its lock.

    Git refuses a checkout with changes unless discard. The release can wait for Berth, so it holds no move lock.
    """
    from scripts.direct import phase_reservation

    names = worktrees.checkout_publication_names(path, record.layout)
    with build_folders.hold_publication_names(names), ExitStack() as held:
        if recheck is not None and (reason := recheck.before_lock()):
            return worktrees.Kept(path, reason)
        try:
            _ = held.enter_context(hold_checkout_lock(path))
        except BlockingIOError:
            return worktrees.Kept(path, WorktreeKeepReason.LOCK_HELD.value)
        snapshot = checked.snapshot if recheck is None else recheck.under_lock()
        if isinstance(snapshot, str):
            return worktrees.Kept(path, snapshot)
        repository, branch = Path(record.repo), record.branch

        def save_commit(commit: str) -> str:
            worktrees.save_discard_tips(repository, branch, (commit,), "")
            return worktrees.restore_line(branch, commit)

        dropped = phase_reservation.Discard(checked.discard_line, save_commit) if checked.discard_line else None
        try:
            _ = phase_reservation.release_before_removal(path, repository, snapshot, discard=dropped)
        except phase_reservation.StateRefused as error:
            return worktrees.Kept(path, removal_guard.single_line(error))
        with worktrees.move_lock():
            if reason := build_folders.publication_removal_use(names):
                return worktrees.Kept(path, reason)
            # The release can take long. A commit on a detached HEAD would have no ref after the removal.
            if recheck is not None and (reason := worktrees.head_branch_change(path, branch)):
                return worktrees.Kept(path, reason)
            # Git removes ignored files without a check, so read them again directly before the removal.
            if not discard and (ignored := ignored_work(path)) is not None:
                return ignored
            if recheck is None and not discard:
                if reason := finish_lint_copies(path, worktrees.output_folder(record), remove=True):
                    return worktrees.Kept(path, reason)
            failed = git_remove_checkout(path, repository, discard=discard)
            if not os.path.lexists(path):
                if recheck is not None:
                    recheck.removed()
                # The release takes the checkout lock itself, so this lock ends first. The move lock stays held.
                held.close()
                worktrees.release_worktree_pair(path)
            return failed


def git_remove_checkout(path: Path, repo: Path, *, discard: bool) -> CheckoutRemovalFailed | None:
    try:
        result = worktrees.git(repo, "worktree", "remove", *(("--force",) if discard else ()), str(path), check=False)
    except (OSError, subprocess.SubprocessError) as error:
        detail = removal_guard.single_line(error)
    else:
        if not result.returncode:
            return None
        detail = removal_guard.single_line(result.stderr or result.stdout or f"exit {result.returncode}")
    return CheckoutRemovalFailed(path, f"git worktree remove: {detail}")


class CheckoutOutputWaitingForMove(worktrees.Kept):
    """The checkout is gone and the move lock kept its output."""


def unit_name_approval(path: Path, output: Path) -> finished_output.UnitNameApproval:
    """Let the record approve the unit name only for the build folder of its own worktree path."""
    form = build_folders.parse_form(output)
    if (isinstance(form, build_folders.WorktreeOutput)
            and build_folders.worktree_path(form.repo, form.unit, form.short_name).resolve() == path):
        return finished_output.UnitNameApproval.WORKTREE_RECORD
    return finished_output.UnitNameApproval.STAFF


def remove_output(output: Path, approval: finished_output.UnitNameApproval = finished_output.UnitNameApproval.STAFF,
                  ) -> str | CheckoutOutputWaitingForMove:
    """Remove the build output of a removed checkout; return the reason it stays."""
    with build_folders.authorized_removal_parent(output) as parent:
        result = finished_output.remove_finished_output(output, parent=parent, approval=approval)
    if isinstance(result, finished_output.OutputWaitingForMove):
        return CheckoutOutputWaitingForMove(output, f"the checkout is removed; its build output stays: {result.reason}")
    return result.reason if isinstance(result, removal_guard.Kept) else ""


def output_next_step(reason: str, path: Path, *, discard: bool = False) -> str:
    """Tell a person what to do about files that keep a build output. The path is the one that finish got."""
    if finished_output.UNKNOWN_NAMES_REASON not in reason:
        return reason
    command = f"worktrees.py finish {'--discard ' if discard else ''}{path}"
    return f"{reason}. Move them out of the build output, then run {command} again."


@dataclass(frozen=True)
class RemovedOutput:
    path: Path


def finish(path: Path, *, accept_equal_changes: bool, discard: bool = False,
           recheck: RemovalRecheck | None = None) -> worktrees.Ended | RemovedOutput | worktrees.Kept | worktrees.NotOnMain | UncommittedWork:
    """Remove a finished worktree, its build output, its local branch and its origin branch.

    Discard also drops uncommitted work and branch commits that are not on main.
    A rerun after a stop continues from the first part that is still present.
    A caller that no person started gives a recheck, which finish runs inside its locks. Then finish ends only
    the branch that the record names, and each read of origin has a time limit.
    Main must contain each branch tip itself. With accept_equal_changes, a tip can also have equal changes on main.
    """
    timeout = build_folders.repository_git_timeout() if recheck is not None else None
    discard_line = ""
    requested = path
    path = path.resolve()
    record_path = worktree_records.record_file(path)
    try:
        revision = worktrees.worktree_record_revision(record_path)
        record = worktree_records.read_record(record_path)
    except FileNotFoundError:
        if not requested.is_symlink() and removal_guard.is_real_directory(path):
            form = build_folders.parse_form(path)
            if isinstance(form, build_folders.WorktreeOutput) and build_folders.worktree_removed(
                    form, copy_record.worktree_root()):
                if reason := remove_output(path):
                    if isinstance(reason, CheckoutOutputWaitingForMove):
                        return reason
                    return worktrees.Kept(
                        path, output_next_step(f"the checkout is removed; its build output stays: {reason}", path))
                return RemovedOutput(path)
        return worktrees.Kept(path, "the worktree has no record from worktrees.py make")
    if Path(record.path).resolve() != path:
        return worktrees.Kept(path, f"the worktree record names {record.path}")
    if os.path.lexists(path):
        if recheck is None:
            adopted = worktrees.adopt_head_branch(path, record, discard=discard,
                                                  accept_equal_changes=accept_equal_changes)
            if isinstance(adopted, worktrees.Kept):
                return adopted
        elif reason := worktrees.head_branch_change(path, record.branch):
            return worktrees.Kept(path, reason)
        else:
            adopted = record
        checked = check_finish(path, adopted, discard=discard, timeout=timeout, manual=recheck is None,
                               accept_equal_changes=accept_equal_changes)
        if not isinstance(checked, CheckedFinish):
            return checked
        discard_line = checked.discard_line
        if adopted != record:
            worktrees.write_record(adopted)
            revision = worktrees.worktree_record_revision(record_path)
        kept = None
        try:
            kept = remove_checkout(path, adopted, checked, discard=discard, recheck=recheck)
        finally:
            # An exception keeps the checkout too, so its record names its first branch again.
            if ((kept is not None or os.path.lexists(path)) and adopted != record
                    and worktrees.worktree_record_revision(record_path) == revision):
                worktrees.write_record(record)
        if kept is not None:
            return kept
        if adopted != record:
            print(f"{path}: HEAD is on branch {adopted.branch}, not the recorded branch {record.branch}; "
                  + f"the record now names {adopted.branch}, and branch {record.branch} stays")
            record = adopted
    elif discard:
        found = worktrees.discard_cleanup_tips(record, merged_branch.AdvertisedHeads())
        if isinstance(found, worktrees.Kept):
            return found
        discard_line = worktrees.save_discard(record, found[1])
    if (output := worktrees.output_folder(record)) is not None:
        # A recheck comes from the sweep, which removes only the output of a staff unit.
        approval = (unit_name_approval(path, output) if recheck is None
                    else finished_output.UnitNameApproval.STAFF)
        reason = remove_output(output, approval)
        if isinstance(reason, CheckoutOutputWaitingForMove):
            return reason
        if reason:
            return worktrees.Kept(output, output_next_step(
                f"the checkout is removed; its build output stays: {reason}", path, discard=discard))
    pending = worktrees.PendingWorktreeEnd(record, record_path, revision, discard_line, accept_equal_changes)
    return worktrees.finish_absent_record(pending, merged_branch.AdvertisedHeads(timeout), keep_without_own_work=False,
                                          discard=discard)


def kept_branch_receiver() -> str:
    """Name the holder of the kept-branches duty, who decides about a pushed branch that is not on main."""
    try:
        holder = staff.duty_holder(staff.snapshot(), staff.Duty.KEPT_BRANCHES)
    except (staff.StaffUnreadable, staff.StaffRefused) as error:
        cause = " ".join(str(error).split())
        return (f"Send this line to the showrunner: the {staff.Duty.KEPT_BRANCHES} holder is unknown: {cause}. "
                + "Check it with: agents duty list")
    if isinstance(holder, staff.NoDutyHolder):
        return (f"Send this line to the showrunner: no staff row holds the {staff.Duty.KEPT_BRANCHES} duty. "
                + f"Run: agents duty move {staff.Duty.KEPT_BRANCHES} --to <staff>")
    return f"Send this line to {holder.name} through the showrunner."


class CheckoutWaitingForMove(worktrees.Kept):
    """The move lock kept the checkout or local branch."""


def try_finish(path: Path, discard: bool) -> worktrees.Ended | RemovedOutput | worktrees.Kept | worktrees.NotOnMain | UncommittedWork:
    try:
        return finish(path.expanduser(), discard=discard, accept_equal_changes=True)
    except worktrees.WorktreeMoveLockHeld as error:
        return CheckoutWaitingForMove(path, str(error))


def wait_for_move(deadline: float) -> bool:
    """Wait until no worktree command holds the move lock. Give False at the deadline."""
    remaining = deadline - time.monotonic()
    retry = conf.read("lint").whole("disk_cleanup.lock_retry_seconds")
    with (worktrees.move_folder() / "move.lock").open("a") as lock:
        return remaining > 0 and build_folder_lock.take_lock(
            lock.fileno(), fcntl.LOCK_EX, build_folder_lock.ProbeTiming(remaining, retry))


def finish_command(path: Path, *, discard: bool = False) -> int:
    """Retry the full check after a move. Never hold the move lock across checks."""
    try:
        started = time.monotonic()
        result = try_finish(path, discard)
        if isinstance(result, (CheckoutWaitingForMove, CheckoutOutputWaitingForMove)):
            limit = conf.read("lint").whole("disk_cleanup.lock_wait_seconds")
            print(f"{removal_guard.single_line(str(path))}: waits for another worktree command, at most {limit} seconds",
                  flush=True)
            while isinstance(result, (CheckoutWaitingForMove, CheckoutOutputWaitingForMove)):
                if not wait_for_move(started + limit):
                    prefix = "the checkout is removed; its build output stays: " if isinstance(result, CheckoutOutputWaitingForMove) else ""
                    result = worktrees.Kept(result.path, f"{prefix}another worktree command held the move lock for {limit} seconds")
                    break
                result = try_finish(path, discard)
    except (worktree_records.Refused, OSError, ValueError, KeyError, TypeError, staff.StaffRefused,
            subprocess.SubprocessError) as error:
        print(f"{path} kept: {removal_guard.single_line(error)}", file=sys.stderr)
        return FinishExit.KEPT.value
    match result:
        case RemovedOutput(path=output):
            print(f"finished {output}: removed the build output")
            return FinishExit.FINISHED.value
        case worktrees.Ended(path=ended, branch=branch, origin_kept=True, saved=saved):
            print(f"finished {ended}: removed the checkout, its build output and local branch {branch}. "
                  + f"Kept origin/{branch} because the local branch did not contain the origin tip."
                  + worktrees.restore_lines(branch, saved, origin_kept=True))
            return FinishExit.FINISHED.value
        case worktrees.Ended(path=ended, branch=branch, saved=saved):
            print(f"finished {ended}: removed the checkout, its build output and branch {branch} here and on origin"
                  + worktrees.restore_lines(branch, saved))
            return FinishExit.FINISHED.value
        case UncommittedWork(path=kept, reason=reason):
            print(f"{kept} kept: {reason}. The producer and the showrunner decide; "
                  + "finish --discard drops the work and both branches.")
            return FinishExit.UNCOMMITTED_WORK.value
        case worktrees.NotOnMain(path=kept, reason=reason, pushed=True):
            print(f"{kept} kept: the branch is on origin and not on main: {reason}. {kept_branch_receiver()}")
            return FinishExit.PUSHED_NOT_ON_MAIN.value
        case worktrees.NotOnMain(path=kept, reason=reason) | worktrees.Kept(path=kept, reason=reason):
            print(f"{removal_guard.single_line(str(kept))} kept: {reason}")
            return FinishExit.KEPT.value


def checked_paths(repo: str, unit: str, short_name: str, approval: finished_output.UnitNameApproval,
                  ) -> worktrees.CheckedWorktreePaths:
    """Ask the removal guard about the output of a new worktree, so that make accepts only what finish can end."""
    checkout = build_folders.worktree_path(repo, unit, short_name)
    root = build_folders.build_root()
    with build_folders.use_build_root(root):
        layout = worktrees.output_record(repo, unit, short_name)
    guard = removal_guard.read(build_top=root, allow_missing_root=True)
    if approval is finished_output.UnitNameApproval.WORKTREE_RECORD:
        guard = replace(guard, recorded_output=layout.output)
    if guard.match_planned_path(layout.output) is not removal_guard.Form.SHORT:
        raise removal_guard.Refused(removal_guard.RefusalReason.UNMATCHED_FORM, str(layout.output))
    return worktrees.CheckedWorktreePaths(checkout, layout, guard.build_root)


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
        snapshot = worktrees.make_staff_record()
        _ = worktrees.require_make_owner(unit, snapshot)
        finished = finished_worktrees(source, checkout.resolve(), unit, snapshot)
        if not finished:
            paths = checked_paths(repo, unit, short_name, finished_output.UnitNameApproval.STAFF)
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
    """The refusal of `worktrees.py make` for an idle worktree or for a name that finish cannot end, or nothing."""
    source = build_folders.verified_main_checkouts().get(repo)
    if source is None:
        return ""
    finished = finished_worktrees(source, build_folders.worktree_path(repo, unit, short_name).resolve(), unit, snapshot,
                                  read_directories=checkout_safety.process_directories)
    if finished:
        return idle_refusal(unit, finished)
    try:
        # A new read of the staff record can need the network.
        with staff.supplied_snapshot(snapshot):
            _ = checked_paths(repo, unit, short_name, finished_output.UnitNameApproval.WORKTREE_RECORD)
    except removal_guard.Refused as error:
        return str(error)
    return ""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
