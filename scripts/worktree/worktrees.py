"""Record worktrees and end them during the production merge."""
from __future__ import annotations

import os
import sys

if __name__ == "__main__" and ("--dry-run" in sys.argv or sys.argv[1:2] == ["next-flat"]):
    sys.dont_write_bytecode = True
    _ = os.environ.pop("CONF_READ_LOG", None)

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Collection, Generator, Sequence
import errno
import fcntl
import hashlib
import json
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import AbstractContextManager, ExitStack, chdir, contextmanager, nullcontext, redirect_stdout, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from functools import cached_property, partial
from importlib import import_module
from itertools import chain
from pathlib import Path
from typing import IO, TYPE_CHECKING, Literal, Protocol, TypedDict, cast
from uuid import uuid4

from scripts.buildlog.repository import checkout_git_environment
from scripts.lib import (
    build_folder_lock, build_folders, cancellation, checkout_safety, conf, conf_reads, copy_record, equal_changes,
    file_lock, finished_output, git_exclude, git_files, merged_branch, origin_branches, process_group, session_folder,
)
from scripts.lib.atomic_file import create_text_atomic, write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.production.production_names import CARGO_LINER_PRODUCTION
from scripts.worktree import worktree_links
from scripts.worktree.worktree_records import (
    FolderIdentity as FolderIdentity,
    MoveJournal as MoveJournal,
    MoveOutput as MoveOutput,
    MoveStage as MoveStage,
    WorktreeMove as WorktreeMove,
    existing_move as _existing_move,
    move_file as move_file,
    move_folder as move_folder,
    moved_destination as _moved_destination,
    moved_launch_folder as moved_launch_folder,
    read_move as read_move,
    write_move as _write_move,
    MakeStage as MakeStage,
    RecordedWorktreeOutput as RecordedWorktreeOutput,
    Refused as Refused,
    UnassignedOutput as UnassignedOutput,
    WorktreeRecord as WorktreeRecord,
    checkout_record as checkout_record,
    main_checkout as main_checkout,
    main_checkout_for_word as _shared_main_checkout_for_word,
    configured_main_checkouts,
    main_checkout_path,
    read_record as read_record,
    record_file as record_file,
    registered_checkout,
    state_folder,
    worktree_branches,
    worktree_list,
)

if TYPE_CHECKING:
    from scripts.lib import git_merge_tree, land_main, removal_guard, scratch
    from scripts.lint import tmp_sweep
    from scripts.mac_test import mac_transport
    from scripts.production import staff


@dataclass(frozen=True)
class Landed:
    """Every commit and changed path satisfies the landing rule."""


@dataclass(frozen=True)
class NotLanded:
    """The first commit, or the first changed path, that is not on the target."""

    commits: tuple[str, ...]
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ended:
    path: Path
    branch: str
    origin_kept: bool = False
    saved: tuple[str, ...] = ()


@dataclass(frozen=True)
class Kept:
    path: Path
    reason: str


class CleanupTipsUnread(Kept):
    """Git could not read the tips of the branch, for example because origin gave no answer."""


class OriginTimedOut(CleanupTipsUnread):
    """A read of origin reached the time limit, so each other branch of the repository would wait too."""


@dataclass(frozen=True)
class NotOnMain:
    """Main lacks a branch tip; pushed tells if origin has the branch."""

    path: Path
    reason: str
    pushed: bool


@dataclass(frozen=True)
class PendingWorktreeEnd:
    record: WorktreeRecord
    record_path: Path
    revision: tuple[int, int, int]
    discard_line: str = ""
    accept_equal_changes: bool = False

    def record_change(self) -> str:
        try:
            if worktree_record_revision(self.record_path) != self.revision:
                return "the worktree record changed during cleanup"
        except FileNotFoundError:
            return "the worktree record disappeared during cleanup"
        return ""


@dataclass(frozen=True)
class Clean:
    """The check found no unsaved work in the checkout."""


@dataclass(frozen=True)
class OriginBranchAbsent:
    """Origin has no branch to delete."""


@dataclass(frozen=True)
class OriginBranchRetained:
    reason: str


@dataclass(frozen=True)
class CheckedOriginTip:
    """The origin tip is contained in the local branch or the target."""

    sha: str
    push_url: str


@dataclass(frozen=True)
class LocalBranchAbsent:
    """The local branch is already absent."""


@dataclass(frozen=True)
class CheckedLocalTip:
    sha: str


@dataclass(frozen=True)
class CleanupReady:
    local: CheckedLocalTip
    origin: OriginBranchAbsent | OriginBranchRetained | CheckedOriginTip


def git(repo: Path, *arguments: str, check: bool = True, env: dict[str, str] | None = None,
        input_text: str | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    changing_checkout = len(arguments) >= 2 and arguments[0] == "worktree" and arguments[1] in {
        "add", "remove", "repair",
    }
    with build_folders.child_publication_descriptors(
        (), repository=repo if changing_checkout else None, git_changes=(),
    ) as descriptors:
        result = subprocess.run(["git", "-C", str(repo), *arguments], input=input_text, env=env,
                                capture_output=True, text=True, check=False, pass_fds=descriptors, timeout=timeout)
    if check and result.returncode:
        raise Refused(1, failure_detail(result))
    return result


def _worktree_record(fields: dict[str, object], path: Path) -> WorktreeRecord:
    def text_field(name: str) -> str:
        value = fields.get(name)
        if not isinstance(value, str):
            raise ValueError(f"{path}: worktree record field {name!r} must be text")
        return value

    version = fields.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise ValueError(f"{path}: worktree record field 'version' must be an integer")
    try:
        stage = MakeStage(fields.get("stage", MakeStage.DONE.value))
    except ValueError as error:
        raise ValueError(f"{path}: invalid worktree record field 'stage'") from error
    layout: RecordedWorktreeOutput | UnassignedOutput = UnassignedOutput()
    if {"unit", "short_name", "output"} & fields.keys():
        unit, short_name, output = fields.get("unit"), fields.get("short_name"), fields.get("output")
        if not isinstance(unit, str) or not isinstance(short_name, str) or not isinstance(output, str):
            raise ValueError(f"{path}: incomplete worktree output record")
        layout = RecordedWorktreeOutput(unit, short_name, Path(output))
    return WorktreeRecord(
        version=version, path=text_field("path"), branch=text_field("branch"), repo=text_field("repo"),
        base=text_field("base"), merge_branch=text_field("merge_branch"), owner=text_field("owner"),
        made_at=text_field("made_at"), layout=layout, stage=stage)


def write_record(record: WorktreeRecord) -> None:
    path = record_file(Path(record.path))
    write_text_atomic(path, json.dumps(_record_fields(record), indent=2) + "\n")


def _record_fields(record: WorktreeRecord) -> dict[str, object]:
    fields = cast(dict[str, object], asdict(record))
    _ = fields.pop("layout")
    fields["stage"] = record.stage.value
    if isinstance(record.layout, RecordedWorktreeOutput):
        fields.update(unit=record.layout.unit, short_name=record.layout.short_name, output=str(record.layout.output))
    return fields


def cargo_liner_main(repository: Path) -> Path:
    """Require the main checkout of the local cargo-liner production."""
    from scripts.production import production_doc, session_staff, staff

    owners = [row for row in production_doc.local_production_documents() if row.name == CARGO_LINER_PRODUCTION]
    if len(owners) != 1 or not isinstance(owners[0].doc, staff.LiveDoc):
        raise Refused(1, "cargo-liner must have one local live production document")
    document = owners[0].doc.path
    route = session_staff.showrunner_git(document)
    if main_checkout(repository) != route.repository:
        raise Refused(1, f"{repository}: expected {route.repository}, the repository of {document}")
    return route.repository


def retarget_cargo_liner_records(repository: Path, integration_branch: str, receipt: Path,
                                *, reverse: bool = False) -> int:
    """Save the original records before retargeting them. Reverse only those edits."""
    expected = f"{CARGO_LINER_PRODUCTION}-merges-integration"
    if integration_branch != expected:
        raise Refused(1, f"the cargo-liner integration branch must be {expected}")
    main = cargo_liner_main(repository)
    if not reverse and not receipt.exists():
        originals: list[WorktreeRecord] = []
        for path in sorted(state_folder().glob("*.json")):
            record = read_record(path)
            if Path(record.repo).resolve() == main and record.merge_branch == "main":
                originals.append(record)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        _ = create_text_atomic(receipt, json.dumps({
            "version": 1, "repository": str(main), "integration_branch": integration_branch,
            "records": [_record_fields(record) for record in originals],
        }, indent=2) + "\n")
    saved = cast(dict[str, object], json.loads(receipt.read_text()))
    if saved["version"] != 1 or saved["repository"] != str(main) or saved["integration_branch"] != integration_branch:
        raise Refused(1, f"{receipt}: does not describe this cargo-liner move")
    original_records = tuple(_worktree_record(fields, receipt)
                             for fields in cast(list[dict[str, object]], saved["records"]))
    if any(Path(record.repo).resolve() != main or record.merge_branch != "main" for record in original_records):
        raise Refused(1, f"{receipt}: contains a record outside the cargo-liner main target")
    changed = 0
    for original in original_records:
        updated = replace(original, merge_branch=integration_branch)
        before, after = (updated, original) if reverse else (original, updated)
        path = Path(original.path)
        saved_path = record_file(path)
        try:
            revision = worktree_record_revision(saved_path)
        except FileNotFoundError:
            continue
        names = checkout_publication_names(path, before.layout)
        with build_folders.hold_publication_names(names), move_lock():
            try:
                current = read_record(saved_path)
                current_revision = worktree_record_revision(saved_path)
            except FileNotFoundError:
                continue
            if current_revision == revision and current == before:
                write_record(after)
                changed += 1
    return changed

def enforce_build_folders() -> bool:
    """Read whether the migration permits refusal of legacy paths."""
    mode = conf.read_or_repository("build_folders").text("folders.check")
    if mode not in ("report", "enforce"):
        raise ValueError("folders.check must be report or enforce")
    return mode == "enforce"


def output_record(repo: str, unit: str, short_name: str) -> RecordedWorktreeOutput:
    """Assign the worktree output from its three names."""
    return RecordedWorktreeOutput(unit, short_name, build_folders.output_path(repo, unit, short_name))


UNIT_WORKTREE_NAME = "worktree"
# A merge checkpoint writes this file in the Git directory of the gate checkout that it keeps between merges.
CHECKPOINT_GATE_OWNER = "checkpoint-gate-owner"


def main_unit_branch(unit: str) -> str:
    """Name a unit's main branch."""
    return unit


def extra_unit_branch(unit: str, short_name: str) -> str:
    """Name a branch for an extra unit worktree."""
    return f"{unit}-{short_name}"


def unit_rule_branch(unit: str, short_name: str, *, home: bool) -> str:
    """Name the rule branch of a unit folder; the staff row's home folder takes the unit name."""
    return main_unit_branch(unit) if home else extra_unit_branch(unit, short_name)


def unit_checkout_output(path: Path, repo: str, unit: str) -> RecordedWorktreeOutput:
    """Use the checkout's short name or the default for a legacy path."""
    default = build_folders.worktree_path(repo, unit, UNIT_WORKTREE_NAME)
    record = checkout_record(path)
    if path.parent == default.parent:
        name = path.name
    elif record is not None and isinstance(record.layout, RecordedWorktreeOutput):
        name = record.layout.short_name
    else:
        name = UNIT_WORKTREE_NAME
    return output_record(repo, unit, name)


def checked_output(layout: RecordedWorktreeOutput) -> Path:
    """Confirm that the recorded output still names its own build folder."""
    output = layout.output
    form = build_folders.parse_form(output)
    if isinstance(form, build_folders.UnverifiedFolderPath):
        raise form.error
    if (not isinstance(form, build_folders.WorktreeOutput)
            or (form.unit, form.short_name) != (layout.unit, layout.short_name)
            or output != build_folders.output_path(form.repo, form.unit, form.short_name)):
        raise ValueError(f"{output}: invalid worktree output in the record")
    return output


def output_folder(record: WorktreeRecord) -> Path | None:
    """The build output of the worktree when it exists."""
    if not isinstance(record.layout, RecordedWorktreeOutput):
        return None
    output = checked_output(record.layout)
    return output if os.path.lexists(output) else None


def _target_matches(target: Path, output: Path) -> bool:
    return target.is_symlink() and target.readlink() == output


def ensure_target_link(checkout: Path, output: Path, *, save_existing: bool = True,
                       output_parent: int | None = None,
                       saved_target: Path | None = None,
                       checked_root: removal_guard.CheckedBuildRoot | None = None) -> None:
    """Create the output and repair the checkout's target link."""
    names = build_folders.checkout_publication_names(checkout, output)
    with build_folders.hold_publication_names(names, wait=output_parent is None):
        if build_folders.checkout_publication_names(checkout, output) != names:
            raise ValueError(f"{checkout}: the target changed during publication lock acquisition")
        _ensure_target_link(checkout, output, save_existing=save_existing, output_parent=output_parent,
                            checked_root=checked_root, saved_target=saved_target)


def _ensure_target_link(checkout: Path, output: Path, *, save_existing: bool,
                        output_parent: int | None, checked_root: removal_guard.CheckedBuildRoot | None,
                        saved_target: Path | None = None) -> None:
    target = checkout / "target"
    if save_existing and not target.is_symlink() and target.exists():
        _link_with_previous_target(checkout, output, target, checked_root=checked_root, saved_target=saved_target)
        return
    if output_parent is None:
        ensure_output_folder(output, checked_root=checked_root)
    else:
        _mkdir_output(output, output_parent)
    if _target_matches(target, output):
        return
    git_exclude.ensure_excluded(checkout, "/target")
    if target.is_symlink():
        with tempfile.TemporaryDirectory(prefix=".target-link-", dir=checkout) as directory:
            replacement = Path(directory) / "target"
            replacement.symlink_to(output, target_is_directory=True)
            if not target.is_symlink():
                raise ValueError(f"{target}: changed during link repair")
            _ = replacement.replace(target)
        return
    if not target.exists():
        target.symlink_to(output, target_is_directory=True)
        return
    raise ValueError(f"{target}: expected a link to {output}; retain the existing path")


_EARLIER_CARGO_TARGET = "the checkout's earlier Cargo target"
_MAIN_STAYS = "main checkout stays in place"
_ALREADY_MOVED = "already moved"
_AT_DESTINATION = "already at the destination"
# Keeps that need no further work.
_DEFERRED_OUTPUT = "already moved; defer output: archive the old build root first"
_SETTLED_KEEPS = frozenset((_MAIN_STAYS, _ALREADY_MOVED, _AT_DESTINATION, _DEFERRED_OUTPUT))


class TargetReappeared(FileExistsError):
    """A new target appeared after the move, so the link failed; `kept` holds the earlier target."""

    def __init__(self, error: OSError, kept: Path) -> None:
        super().__init__(error.errno, error.strerror, cast(object, error.filename), None, cast(object, error.filename2))
        self.kept: Path = kept


def _saved_target_prefix(checkout: Path) -> str:
    return f".saved-target-{checkout.name}-"


# Older migrations named no checkout, so such a folder can belong to any checkout beside it.
_UNNAMED_SAVED_TARGET = re.compile(r"\.saved-target-[a-z0-9_]{8}")


def _report_saved_targets(checkout: Path, reported: set[Path]) -> None:
    """Report each saved-target folder beside the checkout once in a run."""
    for saved in _saved_targets(checkout):
        if saved not in reported:
            reported.add(saved)
            report_retained_folder(saved, _EARLIER_CARGO_TARGET)


def _saved_targets(checkout: Path) -> tuple[Path, ...]:
    """Find the folders beside the checkout that can hold its earlier target."""
    name = re.compile(re.escape(_saved_target_prefix(checkout)) + r"[a-z0-9_]{8}")
    with suppress(FileNotFoundError):
        return tuple(sorted(entry for entry in checkout.parent.iterdir()
                            if name.fullmatch(entry.name) or _UNNAMED_SAVED_TARGET.fullmatch(entry.name)))
    return ()


def _new_saved_target(checkout: Path) -> Path:
    return checkout.with_name(_saved_target_prefix(checkout) + uuid4().hex[:8])


def _link_with_previous_target(checkout: Path, output: Path, previous: Path, *,
                               checked_root: removal_guard.CheckedBuildRoot | None = None,
                               saved_target: Path | None = None) -> None:
    """Use or retain the previous target while holding the output lock."""
    target = checkout / "target"
    saved = (saved_target or _new_saved_target(checkout)) if previous == target else None
    paths = (checkout, output, previous) if saved is None else (checkout, output, saved)
    with build_folders.hold_path_changes(paths):
        _link_with_held_target(checkout, output, previous, saved, checked_root)


def _link_with_held_target(checkout: Path, output: Path, previous: Path, saved: Path | None,
                           checked_root: removal_guard.CheckedBuildRoot | None) -> None:
    target = checkout / "target"
    if checked_root is not None:
        checked_root.recheck()
    git_exclude.ensure_excluded(checkout, "/target")
    with _output_parent(output, checked_root) as parent, ExitStack() as locks:
        try:
            descriptor = build_folders.build_folder_lock_fd(output)
        except StopIteration:
            descriptor = build_folder_lock.open_lock(output, parent, create=True)
            _ = locks.callback(os.close, descriptor)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(f"{output}: the build folder lock is held. Rerun when idle") from error
        if not build_folder_lock.lock_current(output, parent, descriptor):
            raise ValueError(f"{output}: the build folder lock changed. Rerun when idle")
        build_folder_lock.mark_lock(descriptor)
        if not build_folders.allocation_parent_current(output, parent):
            raise ValueError(f"{output}: the build folder parent changed. Rerun when idle")
        if checked_root is not None:
            checked_root.recheck()
        _mkdir_output(output, parent)
        if stat.S_ISDIR(previous.lstat().st_mode):
            # A stop between the rename and the link leaves the checkout with no target.
            with cancellation.defer_cleanup_signals():
                try:
                    os.rename(previous, output.name, dst_dir_fd=parent)
                except OSError as error:
                    if error.errno not in (errno.EXDEV, errno.EEXIST, errno.ENOTEMPTY, errno.EBUSY):
                        raise
                else:
                    try:
                        target.symlink_to(output, target_is_directory=True)
                    except OSError as error:
                        if os.path.lexists(target):
                            raise TargetReappeared(error, output) from error
                        os.rename(output.name, previous, src_dir_fd=parent)
                        raise
                    return
        if saved is not None:
            _save_target_and_link(target, output, saved)
        else:
            report_retained_folder(previous, _EARLIER_CARGO_TARGET)
            target.symlink_to(output, target_is_directory=True)


def _save_target_and_link(target: Path, output: Path, folder: Path) -> None:
    saved = folder / "target"
    with cancellation.defer_cleanup_signals():
        folder.mkdir(mode=0o700)
        try:
            _ = target.rename(saved)
        except OSError:
            report_retained_folder(folder, "target move failed")
            raise
        try:
            target.symlink_to(output, target_is_directory=True)
        except OSError as error:
            if not os.path.lexists(target):
                _ = saved.rename(target)
                report_retained_folder(folder, "target link creation failed")
            else:
                report_retained_folder(folder, _EARLIER_CARGO_TARGET)
                if isinstance(error, FileExistsError):
                    raise TargetReappeared(error, saved) from error
            raise
        report_retained_folder(folder, _EARLIER_CARGO_TARGET)


def _mkdir_output(output: Path, parent: int) -> None:
    try:
        os.mkdir(output.name, dir_fd=parent)
    except FileExistsError:
        mode = os.stat(output.name, dir_fd=parent, follow_symlinks=False).st_mode
        if not stat.S_ISDIR(mode):
            raise ValueError(f"{output}: expected a real output folder") from None


def ensure_output_folder(output: Path, *, checked_root: removal_guard.CheckedBuildRoot | None = None) -> None:
    """Create the output under the current parent without following links."""
    for _attempt in range(2):
        if checked_root is not None:
            checked_root.recheck()
        with _output_parent(output, checked_root) as parent:
            if checked_root is not None:
                checked_root.recheck()
                if not build_folder_lock.parent_current(output, parent):
                    raise FileNotFoundError(f"{output}: the build folder parent changed")
            try:
                _mkdir_output(output, parent)
            except FileNotFoundError:
                if build_folder_lock.parent_current(output, parent):
                    raise
                continue
            if checked_root is not None:
                checked_root.recheck()
            if build_folder_lock.parent_current(output, parent):
                return
    raise FileNotFoundError(f"{output}: the build folder parent changed")


@contextmanager
def _output_parent(output: Path, checked_root: removal_guard.CheckedBuildRoot | None) -> Generator[int]:
    if checked_root is None:
        with build_folder_lock.folder_parent(output, build_folders.build_root(), create=True) as parent:
            yield parent
    else:
        with build_folders.authorized_removal_parent(output, root=checked_root.path, create=True) as parent:
            yield parent.directory


def worktree_output(path: Path, *, require_record: bool = False) -> RecordedWorktreeOutput | UnassignedOutput:
    """Read the output assignment for this exact checkout."""
    try:
        record = read_record(record_file(path))
    except FileNotFoundError:
        if require_record:
            raise
        return UnassignedOutput()
    if Path(record.path) != path:
        raise ValueError(f"{path}: worktree record names a different path")
    if record.stage is MakeStage.MAKING:
        raise ValueError(f"{path}: worktree creation is incomplete")
    return record.layout


def report_retained_folder(path: Path, reason: str) -> None:
    print(f"kept for a manual removal list: {path} (worktrees, {reason})", file=sys.stderr)


def _review_rename_copies(folder: Path) -> None:
    if folder.is_dir():
        for name in (*map(str, sorted(build_folders.copy_numbers(folder))), *sorted(_unit_clones(folder))):
            report_retained_folder(folder / name, "the unit name changed")


def _unit_clones(folder: Path) -> frozenset[str]:
    """Name the clones in a unit folder. Other records hold a clone's path, so a unit rename leaves it in place.

    A folder with .git at its top is a clone too: its task record can be missing or unreadable.
    """
    return frozenset(path.name for path in folder.iterdir()
                     if not (path.name.isascii() and path.name.isdecimal())
                     and (copy_record.is_build_clone(path) or os.path.lexists(path / ".git")))


def _belongs_to_clone(name: str, clones: Collection[str]) -> bool:
    """Match a clone, its lock and lease files, and its hidden record files, which have the clone's name in their names."""
    return (build_folders.metadata_folder_name(name) in clones
            or name.startswith(".") and any(clone in name for clone in clones))


def retire(unit: str) -> None:
    """Report the retired unit's output and copies for manual review."""
    root = build_folders.build_root()
    _ = build_folders.unit_folder("validation", unit)
    if not root.is_dir():
        return
    excluded = build_folders.copy_exclusions()
    for repo in sorted(root.iterdir()):
        if excluded(repo.name) or repo.is_symlink() or not repo.is_dir():
            continue
        folder = build_folders.unit_folder(repo.name, unit, root=root)
        if folder.is_dir() and not folder.is_symlink():
            report_retained_folder(folder, "the unit retired")


def staff_record() -> staff.StaffSnapshot:
    from scripts.production import staff

    try:
        return staff.snapshot()
    except staff.StaffAbsent:
        return staff.StaffSnapshot(())


def make_staff_record() -> staff.StaffSnapshot:
    from scripts.production import staff

    try:
        return staff.local_snapshot()
    except staff.StaffAbsent:
        return staff.StaffSnapshot(())


class NoStaffCaller(Enum):
    """The caller session has no staff row: make takes the typed unit, as it did before the staff check."""
    SESSION = "no staff row"


def require_make_owner(unit: str, snapshot: staff.StaffSnapshot) -> staff.StaffRow | NoStaffCaller:
    """The caller session's row decides the unit. The working directory cannot change it."""
    from scripts.agents import remote
    from scripts.production import staff

    owner = snapshot.owner_of(staff.caller_identity())
    if owner is None:
        return NoStaffCaller.SESSION
    folder = snapshot.by_worktree(remote.local_machine(), Path.cwd())
    folder_owner = snapshot.owner_of(folder.id) if folder is not None else None
    if folder_owner is not None and folder_owner.id != owner.id:
        raise Refused(1, f"make: the working directory belongs to {folder_owner.name!r}, "
                      + f"not to the caller {owner.name!r}")
    if unit != owner.name:
        raise Refused(1, f"make: unit {unit!r} differs from the caller's current name {owner.name!r}")
    return owner


def folder_branch(repo: Path, caller: Path, snapshot: staff.StaffSnapshot) -> tuple[str, str]:
    """The owner and merge branch of the staff row whose worktree holds the caller's folder."""
    from scripts.agents import remote
    from scripts.production import session_staff

    resolver = session_staff.RowResolver(snapshot)
    member = resolver.member_by_folder(remote.local_machine(), caller)
    if isinstance(member, session_staff.MemberFound):
        branch = resolver.merge_branch(member.row)
        if isinstance(branch, session_staff.Branch):
            return member.row.name, branch.name
    # With no merge branch, no production merge ends the tree: it stays.
    head = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return "", head.stdout.strip().removeprefix("origin/") if head.returncode == 0 else ""


def caller_branch(repo: Path, owner: staff.StaffRow, snapshot: staff.StaffSnapshot) -> str:
    from scripts.production import session_staff

    branch = session_staff.RowResolver(snapshot).merge_branch(owner)
    if isinstance(branch, session_staff.Branch):
        return branch.name
    head = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return head.stdout.strip().removeprefix("origin/") if head.returncode == 0 else ""


def has_branch(repo: Path, branch: str) -> bool:
    result = git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if result.returncode not in (0, 1):
        raise Refused(1, result.stderr.strip())
    return result.returncode == 0


def plan_path(path: str) -> bool:
    return path.startswith("docs/plans/")


def only_target_merges(record: WorktreeRecord) -> bool:
    repo = Path(record.repo)
    target = f"refs/remotes/origin/{record.merge_branch}"
    branch = f"refs/heads/{record.branch}"
    # An absent record can name a merge branch that origin no longer has.
    known = git(repo, "show-ref", "--verify", "--quiet", target, check=False)
    if known.returncode not in (0, 1):
        raise Refused(1, known.stderr.strip())
    if known.returncode == 1:
        return False
    commits = git(repo, "rev-list", f"{target}..{branch}").stdout.splitlines()
    if not commits:
        return False
    for commit in commits:
        parents = git(repo, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
        if len(parents) < 2:
            return False
        for parent in parents[1:]:
            ancestor = git(repo, "merge-base", "--is-ancestor", parent, target, check=False)
            if ancestor.returncode == 0:
                break
            if ancestor.returncode != 1:
                raise Refused(1, ancestor.stderr.strip())
        else:
            return False
    return True


def landed(record: WorktreeRecord, target: str) -> Landed | NotLanded:
    repo = Path(record.repo)
    if not has_branch(repo, record.branch):
        return Landed()
    branch = f"refs/heads/{record.branch}"
    ancestor = git(repo, "merge-base", "--is-ancestor", branch, target, check=False)
    if ancestor.returncode == 0:
        return Landed()
    if ancestor.returncode != 1:
        raise Refused(1, ancestor.stderr.strip())
    equivalent = {line[2:] for line in git(repo, "cherry", target, branch).stdout.splitlines()
                  if line.startswith("- ")}
    for line in git(repo, "rev-list", "--parents", f"{target}..{branch}").stdout.splitlines():
        commit, *parents = line.split()
        if commit in equivalent or len(parents) > 1:
            continue
        paths = git(repo, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", commit).stdout
        if all(plan_path(path) for path in paths.split("\0") if path):
            continue
        return NotLanded((commit,))
    # One comparison serves every path. A path that is a folder on one side differs when a file inside it differs.
    different: set[str] = set()
    for path in git(repo, "diff", "--name-only", "--no-renames", "-z", target, branch).stdout.split("\0"):
        if path:
            different.update((path, *(str(folder) for folder in Path(path).parents)))
    changed = git(repo, "diff", "--name-only", "--no-renames", "-z", record.base, branch).stdout
    last_commit = int(git(repo, "log", "-1", "--format=%ct", branch).stdout.strip())
    for path in changed.split("\0"):
        if not path or plan_path(path) or path not in different:
            continue
        last_change = git(repo, "log", "-1", "--format=%ct", target, "--", path).stdout.strip()
        if not last_change or int(last_change) <= last_commit:
            return NotLanded((), (path,))
    return Landed()


def new_record(path: Path, branch: str, repo: Path, base: str,
               owner: str, merge_branch: str) -> WorktreeRecord:
    return WorktreeRecord(1, str(path), branch, str(repo), base, merge_branch, owner,
                          datetime.now(timezone.utc).isoformat())


def local_branch_tip(repo: Path, branch: str) -> LocalBranchAbsent | CheckedLocalTip:
    if not has_branch(repo, branch):
        return LocalBranchAbsent()
    return CheckedLocalTip(git(repo, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip())


def origin_push_urls(repo: Path) -> tuple[str, ...]:
    if "origin" not in git(repo, "remote").stdout.splitlines():
        return ()
    urls = tuple(git(repo, "remote", "get-url", "--push", "--all", "origin").stdout.splitlines())
    if not urls or any(not url for url in urls):
        raise Refused(1, "origin has no usable push destination")
    return urls


def single_push_url(urls: tuple[str, ...]) -> str:
    if len(urls) != 1:
        raise Refused(1, "origin deletion requires one push destination")
    return urls[0]


def origin_retention(ref: str) -> str:
    from scripts.production import production_doc

    try:
        return production_doc.origin_ref_protection(ref)
    except production_doc.ProductionPathsError as error:
        return str(error)


def check_push_destination(repo: Path, url: str) -> None:
    if git(repo, "ls-remote", "--get-url", "--", url).stdout.rstrip("\n") != url:
        raise Refused(1, "Git rewrites the resolved push destination")


def push_destination_heads(repo: Path, url: str, *patterns: str) -> dict[str, str]:
    check_push_destination(repo, url)
    heads = git(repo, "ls-remote", "--heads", "--", url, *patterns).stdout.splitlines()
    return {name: tip for tip, name in (line.split("\t", 1) for line in heads)}


class OriginHeads:
    """The heads of each push destination, read once for a scan of many worktrees."""

    def __init__(self) -> None:
        self._heads: dict[tuple[Path, str], dict[str, str]] = {}

    def tip(self, repo: Path, url: str, ref: str) -> str | None:
        key = (repo.resolve(), url)
        if key not in self._heads:
            self._heads[key] = push_destination_heads(repo, url)
        return self._heads[key].get(ref)


def origin_branch_state(record: WorktreeRecord, heads: OriginHeads | None = None,
                        ) -> OriginBranchAbsent | OriginBranchRetained | CheckedOriginTip | Kept:
    repo = Path(record.repo)
    ref = f"refs/heads/{record.branch}"
    if reason := origin_retention(ref):
        return OriginBranchRetained(reason)
    urls = origin_push_urls(repo)
    if not urls:
        return OriginBranchAbsent()
    url = single_push_url(urls)
    tip = heads.tip(repo, url, ref) if heads else push_destination_heads(repo, url, ref).get(ref)
    if tip is None:
        return OriginBranchAbsent()
    return check_origin_landing(record, CheckedOriginTip(tip, url))


def check_origin_landing(record: WorktreeRecord, origin: CheckedOriginTip) -> CheckedOriginTip | Kept:
    repo, tip = Path(record.repo), origin.sha
    reason = f"origin has commits that the local branch lacks: {tip}"
    commit = git(repo, "cat-file", "-e", f"{tip}^{{commit}}", check=False)
    if commit.returncode in (1, 128):
        return Kept(Path(record.path), reason)
    if commit.returncode:
        raise Refused(1, commit.stderr.strip())
    branch = f"refs/heads/{record.branch}"
    if not has_branch(repo, record.branch):
        branch = f"refs/remotes/origin/{record.merge_branch}"
        reason = f"origin has commits that the merge branch lacks: {tip}"
    ancestor = git(repo, "merge-base", "--is-ancestor", tip, branch, check=False)
    if ancestor.returncode == 1:
        return Kept(Path(record.path), reason)
    if ancestor.returncode:
        raise Refused(1, ancestor.stderr.strip())
    return origin


def ignored_files_check(path: Path, *, generated: tuple[str, ...] = ()) -> Kept | Clean:
    """Keep a checkout with ignored files that no build or tool makes again; a removal would delete them.

    The caller names more files that do not keep the checkout in generated.
    """
    entries = git(path, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--ignored=matching",
                  "--untracked-files=all").stdout.split("\0")
    kept = checkout_safety.kept_ignored_files(entries, generated=generated)
    return Kept(path, "ignored files that only the worktree holds: " + " ".join(kept)) if kept else Clean()


def dirty_check(path: Path, *, all_untracked: bool = False) -> Kept | Clean:
    """Keep a checkout with uncommitted changes and list them on one line."""
    options = ("--untracked-files=all",) if all_untracked else ()
    dirty = git(path, "--no-optional-locks", "status", "--porcelain", *options).stdout
    if dirty:
        return Kept(path, "dirty worktree: " + " ".join(dirty.splitlines()))
    files = git(path, "ls-files", "-v", "-z").stdout
    registration = os.open(git_files.at(path).git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        reason = checkout_safety.hidden_work_reason(os.fsencode(files), registration)
    finally:
        os.close(registration)
    return Kept(path, "dirty worktree: " + reason) if reason else Clean()


def origin_cleanup_tip(repo: Path, branch: str | land_main.RemoteDefaultBranch) -> land_main.AdvertisedBranchTip:
    from scripts.lib import land_main

    try:
        return land_main.remote_branch_tip(repo, "origin", branch)
    except land_main.RemoteBranchMissing as error:
        reason = (f"refs/heads/{branch}: origin branch is missing" if isinstance(branch, str)
                  else "origin default branch is missing")
        raise Refused(1, reason) from error
    except land_main.LandError as error:
        raise Refused(1, str(error)) from error


def check_local_cleanup(path: Path) -> tuple[CheckedLocalTip, WorktreeRecord] | Kept:
    from scripts.production import production_doc

    head = git(path, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if head.returncode not in (0, 1):
        raise Refused(1, head.stderr.strip())
    branch = head.stdout.strip()
    try:
        production_doc.require_removable_checkout(path, path, branch)
    except production_doc.ProductionPathsError as error:
        return Kept(path, str(error))
    if isinstance(dirty := dirty_check(path), Kept):
        return dirty
    if head.returncode == 1:
        return Kept(path, "HEAD is detached")
    repo = main_checkout(path)
    local = local_branch_tip(repo, branch)
    if isinstance(local, LocalBranchAbsent):
        return Kept(path, "the local branch is absent")
    try:
        record = read_record(record_file(path))
    except FileNotFoundError:
        record = None
    if record is not None:
        if Path(record.repo).resolve() != repo or Path(record.path).resolve() != path or record.branch != branch:
            return Kept(path, "the worktree does not match its record")
        if record.stage is MakeStage.MAKING:
            return Kept(path, "worktree creation is incomplete")
    if record is None or not record.merge_branch:
        from scripts.lib import land_main

        target = origin_cleanup_tip(repo, land_main.RemoteDefaultBranch.HEAD)
        base = git(repo, "merge-base", f"refs/heads/{branch}", target.commit).stdout.strip()
        record = new_record(path, branch, repo, base, "", target.branch)
    else:
        target = origin_cleanup_tip(repo, record.merge_branch)
    result = landed(record, target.commit)
    if isinstance(result, NotLanded):
        return Kept(path, "work has not landed: " + " ".join((*result.commits, *result.paths)))
    if local_branch_tip(repo, branch) != local:
        return Kept(path, "the local branch changed during the cleanup check")
    return local, record


def cleanup(path: Path) -> CleanupReady | Kept:
    local_check = check_local_cleanup(path)
    if isinstance(local_check, Kept):
        return local_check
    local, record = local_check
    origin = origin_branch_state(record)
    if isinstance(origin, Kept):
        return origin
    return CleanupReady(local, origin)


def release_worktree_pair(path: Path) -> None:
    try:
        with build_folders.authorized_removal_parent(path) as parent:
            result = build_folders.release_removed_folder(path, parent=parent)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        print(f"Worktree pair kept for {str(path)!r}: {str(error)!r}", file=sys.stderr)
        return
    if result is build_folders.FolderPairRelease.PARTIAL:
        print(f"Worktree pair partially released for {str(path)!r}", file=sys.stderr)
    elif result not in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
        print(f"Worktree pair kept for {str(path)!r}: {result.value}", file=sys.stderr)


def recorded_worktree_change(path: Path, repo: Path, branch: str, *, discard: bool = False) -> str:
    if path.exists():
        if git_files.at(path).common_dir != git_files.at(repo).common_dir:
            return "the worktree belongs to a different repository"
        if not discard and isinstance(dirty := dirty_check(path, all_untracked=True), Kept):
            return dirty.reason
        return head_branch_change(path, branch)
    return ""


def head_branch_change(path: Path, branch: str) -> str:
    """Tell if HEAD of the checkout is detached or on another branch than the record names."""
    head = git(path, "symbolic-ref", "-q", "HEAD", check=False)
    expected = f"refs/heads/{branch}"
    if head.returncode or head.stdout.strip() != expected:
        return head.stderr.strip() or f"HEAD is {head.stdout.strip() or 'detached'}; expected {expected}"
    return ""


def adopt_head_branch(path: Path, record: WorktreeRecord, *, accept_equal_changes: bool,
                      discard: bool = False) -> WorktreeRecord | Kept:
    """Return the proposed record for a clean checkout without writing it.

    An explicit discard can adopt a round branch with work outside main.
    """
    head = git(path, "symbolic-ref", "-q", "HEAD", check=False)
    ref = head.stdout.strip()
    if head.returncode or not ref.startswith("refs/heads/") or ref == f"refs/heads/{record.branch}":
        return record
    if isinstance(dirty_check(path, all_untracked=True), Kept) or isinstance(ignored_files_check(path), Kept):
        return record
    branch = ref.removeprefix("refs/heads/")
    prefix = f"{record.branch}-"
    if discard and (not branch.startswith(prefix) or branch == prefix):
        return record
    if git_files.at(path).common_dir != git_files.at(Path(record.repo)).common_dir:
        return record
    adopted = replace(record, branch=branch)
    if discard:
        log = git(path, "reflog", "show", "--format=%gs", "HEAD", check=False)
        move = f"checkout: moving from {record.branch} to {branch}"
        if log.returncode or move not in log.stdout.splitlines():
            return record
    else:
        found = main_cleanup_tips(adopted, merged_branch.AdvertisedHeads(), accept_equal_changes=accept_equal_changes)
        if isinstance(found, (NotOnMain, Kept)):
            return Kept(path, f"HEAD is {ref}, not the recorded branch {record.branch}: {found.reason}")
    return adopted


def remote_saved_branches(machine: str, paths: list[Path]) -> list[str]:
    """Read the saved branches from the machine that holds the worktrees."""
    from scripts.agents import remote
    from scripts.lib import peer_reach

    if machine != remote.other_machine():
        raise OSError(f"machine {machine} has no configured connection")
    code = (
        "import json, sys; from pathlib import Path; "
        "from scripts.worktree.worktree_records import checkout_record; "
        "print(json.dumps([record.branch if (record := checkout_record(Path(path))) else '' "
        "for path in json.load(sys.stdin)]))"
    )
    result = peer_reach.confirmed_process(
        machine, ("ssh", "-o", "BatchMode=yes", machine), "~/.claude/scripts/lib/py -B -c " + shlex.quote(code),
        lambda argv: subprocess.run(argv, input=json.dumps([str(path) for path in paths]), capture_output=True,
                                    text=True, check=False, timeout=30))
    if result.returncode:
        raise OSError(failure_detail(result))
    branches = cast(object, json.loads(result.stdout))
    if (not isinstance(branches, list) or len(cast(list[object], branches)) != len(paths)
            or not all(isinstance(name, str) for name in cast(list[object], branches))):
        raise ValueError("invalid saved branch reply")
    return cast(list[str], branches)


def branch_keep_reason(checkout: Path, branch: str, snapshot: staff.StaffSnapshot, *,
                       retiring: staff.StaffId | None = None, removing: Path | None = None,
                       local_only: bool = False) -> str:
    """Check staff and Git for worktrees that use the branch."""
    for name, reason in branch_holds(checkout, snapshot, retiring=retiring, removing=removing, local_only=local_only):
        if not name or name == branch:
            return reason
    return ""


def branch_holds(checkout: Path, snapshot: staff.StaffSnapshot, *,
                 retiring: staff.StaffId | None = None, removing: Path | None = None,
                 local_only: bool = False) -> Generator[tuple[str, str]]:
    """Yield checks in order. An empty name protects all branches."""
    from scripts.agents import remote
    from scripts.production import development_roles, session_staff, staff

    yield "main", "main is long-lived"
    resolver = session_staff.RowResolver(snapshot)
    local_machine = remote.local_machine()
    remote_units: dict[str, list[tuple[str, Path]]] = {}
    for row in snapshot.rows:
        if row.id == retiring:
            continue
        # A producer's worktree is its launch folder; it holds no branch of this repository.
        # A test producer is a producer here too.
        kind = development_roles.base_kind(row.kind)
        if kind != "producer" and isinstance(row.worktree, staff.PresentWorktree):
            if local_only:
                owner_tree = resolver.unit_worktree(row)
                if isinstance(owner_tree, staff.PresentWorktree) and owner_tree.machine != local_machine:
                    continue
            owner_branch = resolver.unit_branch(row)
            if not isinstance(owner_branch, session_staff.Branch):
                yield "", f"{row.name}: owner branch is unreadable"
                return
            if owner_branch.name:
                yield owner_branch.name, f"{row.name} has a present worktree on this branch"
            if kind == "unit":
                if row.worktree.machine == local_machine:
                    saved = checkout_record(row.worktree.path)
                    if saved is not None and saved.branch:
                        yield saved.branch, f"{row.name} uses this unit branch"
                else:
                    remote_units.setdefault(row.worktree.machine, []).append((row.name, row.worktree.path))
        if (kind == "unit" and isinstance(row.worktree, staff.RemovedWorktree)
                and isinstance(row.worktree.branch, staff.ParkedBranch) and row.worktree.branch.value):
            yield row.worktree.branch.value, f"{row.name} uses this unit branch"
    for path, name in worktree_branches(checkout).items():
        if path != removing:
            yield name, f"worktree {path} uses this branch"
    yield from operation_branches(git_files.at(checkout).common_dir)
    for machine, units in remote_units.items():
        try:
            saved = remote_saved_branches(machine, [path for _, path in units])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            yield "", f"{machine}: cannot read saved unit branches: {error}"
            return
        for (name, _), saved_branch in zip(units, saved, strict=True):
            if saved_branch:
                yield saved_branch, f"{name} uses this unit branch"


def check_landed_record(record: WorktreeRecord, snapshot: staff.StaffSnapshot,
                        registered: dict[Path, str], *, keep_without_own_work: bool = True,
                        discard: bool = False) -> Kept | None:
    """Check the worktree and its branch before landing cleanup.

    A scan keeps a tree with no work of its own, because a unit can use it before its first commit.
    An explicit finish passes keep_without_own_work=False: its process check proves the tree unused.
    """
    from scripts.agents import remote
    from scripts.production import production_doc, session_staff

    path, repo = Path(record.path), Path(record.repo)
    try:
        production_doc.require_removable_checkout(path, repo, record.branch)
    except production_doc.ProductionPathsError as error:
        return Kept(path, str(error))

    if record.stage is MakeStage.MAKING:
        return Kept(path, "worktree creation is incomplete")
    resolver = session_staff.RowResolver(snapshot)
    member = resolver.member_by_folder(remote.local_machine(), path)
    if isinstance(member, session_staff.MemberFound):
        return Kept(path, f"staff member {member.row.name} holds this worktree")
    if reason := recorded_worktree_change(path, repo, record.branch, discard=discard):
        return Kept(path, reason)
    holder = next((peer for peer, name in registered.items()
                   if peer != path and name == record.branch), None)
    if holder is not None:
        return Kept(path, f"Git registers branch {record.branch} at {holder}")
    if not keep_without_own_work:
        return None
    if has_branch(repo, record.branch) and not git(
            repo, "rev-list", "-n", "1", f"{record.base}..refs/heads/{record.branch}").stdout.strip():
        # A tree with no commit of its own can be in use before its first commit.
        return Kept(path, "no commit of its own")
    if has_branch(repo, record.branch) and only_target_merges(record):
        return Kept(path, "only merges of the target outside it")
    return None


def review_present_record(record: WorktreeRecord, heads: OriginHeads | None = None) -> Kept:
    path, repo = Path(record.path), Path(record.repo)
    local = local_branch_tip(repo, record.branch)
    result = landed(record, f"refs/remotes/origin/{record.merge_branch}")
    if isinstance(result, NotLanded):
        detail = " ".join((*result.commits, *result.paths))
        return Kept(path, f"work has not landed: {detail}")
    origin = origin_branch_state(record, heads)
    if isinstance(origin, Kept):
        return origin
    if local_branch_tip(repo, record.branch) != local:
        return Kept(path, "the local branch changed after the cleanup check")
    if (output := output_folder(record)) is not None:
        report_retained_folder(output, "the checkout landed")
    reason = "the checkout landed and requires manual review"
    report_retained_folder(path, reason)
    return Kept(path, reason)


def worktree_record_revision(path: Path) -> tuple[int, int, int]:
    status = path.stat()
    return status.st_dev, status.st_ino, status.st_ctime_ns


def tips_git(repo: Path, heads: merged_branch.AdvertisedHeads) -> git_merge_tree.GitRunner:
    """Run the Git commands of the branch checks. At the time limit, Git and its helper programs stop."""
    if (timeout := heads.timeout) is None:
        return partial(git, repo, "--no-replace-objects", check=False)

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        with build_folders.child_publication_descriptors((), repository=None, git_changes=()) as descriptors:
            try:
                return process_group.run_process_group(["git", "-C", str(repo), "--no-replace-objects", *arguments],
                                                       timeout=timeout, pass_fds=descriptors)
            except subprocess.TimeoutExpired:
                # The tip readers turn the error into text, so the heads keep its cause.
                heads.timed_out |= arguments[0] == "fetch" or arguments[:2] == ("ls-remote", "--heads")
                raise

    return run


def main_cleanup_tips(record: WorktreeRecord, heads: merged_branch.AdvertisedHeads, *, accept_equal_changes: bool,
                      ) -> tuple[git_merge_tree.GitRunner, merged_branch.CleanupTips] | NotOnMain | Kept:
    """Read the local and origin tips of the branch and require each one on main.

    The end of a finished worktree also accepts a tip whose changes are on main in other commits.
    """
    path, branch = Path(record.path), record.branch
    run = tips_git(Path(record.repo), heads)
    try:
        evidence = merged_branch.read_cleanup_tips(run, branch, heads)
        try:
            merged_branch.require_on_main(run, evidence, heads=heads)
        except merged_branch.NotReached as error:
            proved = {tip for tip in dict(error.tips).values()
                      if accept_equal_changes and equal_changes.on_main(Path(record.repo), tip, error.target)}
            if tips := [(side, tip) for side, tip in error.tips if tip not in proved]:
                left = merged_branch.NotReached(error.label, tips, error.target)
                return NotOnMain(path, f"{branch}: {left}", isinstance(evidence.push_tip, merged_branch.PresentTip))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        unread = OriginTimedOut if heads.timed_out else CleanupTipsUnread
        return unread(path, f"{branch}: {' '.join(str(error).splitlines())}")
    return run, evidence


def discard_cleanup_tips(record: WorktreeRecord, heads: merged_branch.AdvertisedHeads,
                         ) -> tuple[git_merge_tree.GitRunner, merged_branch.CleanupTips] | Kept:
    """Read the local and origin tips of a branch whose work the producer and the showrunner drop."""
    run = partial(git, Path(record.repo), "--no-replace-objects", check=False)
    try:
        return run, merged_branch.read_cleanup_tips(run, record.branch, heads)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return Kept(Path(record.path), f"{record.branch}: {' '.join(str(error).splitlines())}")


DISCARD_LOG = "discarded.log"


def discard_log() -> Path:
    """The file that keeps one line per discarded branch, so each branch can be made again."""
    return state_folder().parent / DISCARD_LOG


def discard_tips(branch: str, local: str, origin: str) -> str:
    return f"branch={branch} local={local or '-'} origin={origin or '-'}"


def discard_line(branch: str, local: str, origin: str) -> str:
    """Use the same evidence for Berth and the branch log."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return f"{stamp} {discard_tips(branch, local, origin)}"


def save_discard(record: WorktreeRecord, evidence: merged_branch.CleanupTips) -> str:
    """Save the local tip and the origin tip under hidden refs, then return their line for the discard log."""
    local, origin = discard_commits(evidence)
    save_discard_tips(Path(record.repo), record.branch, distinct_tips(local, origin), evidence.push_url)
    return discard_line(record.branch, local, origin)


def discard_commits(evidence: merged_branch.CleanupTips) -> tuple[str, str]:
    """The commits of the local branch and of the origin branch that a deletion removes; empty for no branch."""
    local, origin = evidence.branches.local, evidence.push_tip
    return (local.commit if isinstance(local, merged_branch.PresentTip) else "",
            origin.commit if isinstance(origin, merged_branch.PresentTip) else "")


def distinct_tips(*commits: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(commit for commit in commits if commit))


def record_discard(branch: str, local: str, origin: str) -> None:
    write_discard_line(discard_line(branch, local, origin))


def write_discard_line(line: str) -> None:
    path = discard_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    _append_branch_log(path, line + "\n")


def _append_branch_log(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as log:
        _ = log.write(line)
        log.flush()
        os.fsync(log.fileno())


def end_absent_record(pending: PendingWorktreeEnd, heads: merged_branch.AdvertisedHeads, *,
                      keep_without_own_work: bool = True, discard: bool = False) -> Ended | Kept:
    from scripts.lib import origin_deletion

    record = pending.record
    path, repo = Path(record.path), Path(record.repo)
    if (output := output_folder(record)) is not None:
        return Kept(path, f"{output} stays: run worktrees.py finish {shlex.quote(str(path))}")
    registered = worktree_branches(repo)
    if os.path.lexists(path) or path in registered:
        return Kept(path, "the worktree returned during cleanup")
    if kept := check_landed_record(record, staff_record(), registered, keep_without_own_work=keep_without_own_work):
        return kept
    branch = record.branch
    ref = f"refs/heads/{branch}"
    found = discard_cleanup_tips(record, heads) if discard else main_cleanup_tips(
        record, heads, accept_equal_changes=pending.accept_equal_changes)
    if isinstance(found, NotOnMain):
        return Kept(path, found.reason)
    if isinstance(found, Kept):
        return found
    run, evidence = found

    def protection(snapshot: staff.StaffSnapshot, *, local_only: bool = False) -> str:
        if reason := pending.record_change():
            return reason
        if os.path.lexists(path) or path in worktree_branches(repo):
            return "the worktree returned during cleanup"
        if not local_only and (reason := origin_retention(ref)):
            return reason
        return branch_keep_reason(repo, branch, snapshot, local_only=local_only)

    snapshot = staff_record()
    if reason := protection(snapshot):
        return Kept(path, reason)
    local, origin = discard_commits(evidence)
    origin_kept = False
    saved: tuple[str, ...] = ()
    if discard:
        if pending.discard_line.partition(" ")[2] != discard_tips(branch, local, origin):
            return Kept(path, "the branch tips changed after the discard check")
        saved = distinct_tips(local, origin)
        write_discard_line(pending.discard_line)
        origin_kept = bool(origin) and (not local or not merged_branch.is_ancestor(run, origin, local))
        if origin_kept:
            saved = distinct_tips(local)
    if not origin_kept and isinstance(evidence.push_tip, merged_branch.PresentTip):
        if merged_branch.local_tip(run, ref) != local:
            return Kept(path, "the local branch changed after the cleanup check")
        deletion = origin_deletion.delete(repo, "origin", ref, evidence.push_tip.commit,
                                          expected_push_url=evidence.push_url)
        if isinstance(deletion, origin_deletion.Kept):
            return Kept(path, " ".join(deletion.reason.splitlines()))
        snapshot = staff_record()
        if reason := protection(snapshot):
            return Kept(path, reason)
    with move_lock():
        if reason := protection(snapshot, local_only=True):
            return Kept(path, reason)
        if local:
            deletion = run("update-ref", "--no-deref", "-d", ref, local)
            if deletion.returncode:
                return Kept(path, "the local branch stays: " + " ".join(failure_detail(deletion).splitlines()))
        _remove_branch_config(repo, branch)
        release_worktree_pair(path)
        pending.record_path.unlink()
    return Ended(path, branch, origin_kept, saved)


def _remove_branch_config(repo: Path, branch: str) -> None:
    section = f"branch.{branch}"
    config = subprocess.run(["git", "-C", str(repo), "config", "--local", "--remove-section", section],
                            capture_output=True, text=True, check=False, env={**os.environ, "LC_ALL": "C"})
    if config.returncode and not (config.returncode == 128
                                  and config.stderr == f"fatal: no such section: {section}\n"):
        raise Refused(1, failure_detail(config))


def end_landed(repo: Path, merge_branch: str) -> list[Ended | Kept]:
    """Scan current records and handle each worktree.

    A present worktree needs this run's merge branch. An absent one with a merge branch ends on any run of
    its repository, because its merge branch can stop running checkpoints; cleanup still proves its tips are
    on main. A record with an empty merge branch needs a run with an empty merge branch.
    """
    from scripts.production.staff import StaffRefused

    folder = state_folder()
    try:
        records = sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError as error:
        return [Kept(folder, str(error))]
    try:
        main_repo = main_checkout(repo)
        snapshot = staff_record()
    except (Refused, OSError, ValueError, StaffRefused) as error:
        return [Kept(folder, str(error))]
    results: list[Ended | Kept] = []
    registered: dict[Path, str] | None = None
    # One read of the origin heads serves every present worktree; the review only keeps or reports them.
    heads = OriginHeads()
    # One read per origin URL serves the tips of every absent record; the deletion lease guards a moved tip.
    absent_heads = merged_branch.AdvertisedHeads()
    for path in records:
        if path.suffix != ".json":
            continue
        tree_path = path
        try:
            revision = worktree_record_revision(path)
            record = read_record(path)
            tree_path = Path(record.path)
            # An empty merge branch means no production merge ends this tree.
            if Path(record.repo).resolve() != main_repo or not record.merge_branch and merge_branch:
                continue
            if registered is None:
                registered = worktree_branches(main_repo)
            if os.path.lexists(tree_path) or tree_path in registered:
                if record.merge_branch != merge_branch:
                    continue
                results.append(check_landed_record(record, snapshot, registered) or review_present_record(record, heads))
            else:
                # A gone tree has no user, so a branch with no work of its own ends too.
                results.append(finish_absent_record(PendingWorktreeEnd(record, path, revision), absent_heads,
                                                    keep_without_own_work=False))
        except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as record_error:
            results.append(Kept(tree_path, " ".join(str(record_error).splitlines())))
    return results


def finish_absent_record(pending: PendingWorktreeEnd, heads: merged_branch.AdvertisedHeads, *,
                         keep_without_own_work: bool = True, discard: bool = False) -> Ended | Kept:
    """Keep a failed record for the next scan; discard ends a branch with work that is not on main."""
    from scripts.production import staff

    path = Path(pending.record.path)
    try:
        names = checkout_publication_names(path, pending.record.layout)
        with build_folders.hold_publication_names(names):
            if reason := build_folders.publication_removal_use(names):
                return Kept(path, reason)
            record = staff.authority_snapshot()
            if record.completeness is staff.StaffCompleteness.INCOMPLETE:
                return Kept(path, "the staff authority snapshot is incomplete")
            return end_absent_record(pending, heads, keep_without_own_work=keep_without_own_work, discard=discard)
    except WorktreeMoveLockHeld:
        # end_landed reports this refusal. Only the finish command retries it.
        raise
    except (Refused, OSError, ValueError, KeyError, TypeError, staff.StaffRefused, subprocess.SubprocessError) as error:
        return Kept(path, " ".join(str(error).splitlines()))


def checkout_publication_names(path: Path, layout: RecordedWorktreeOutput | UnassignedOutput,
                               ) -> tuple[build_folders.PublicationName, ...]:
    saved = checkout_record(path)
    outputs = tuple(assignment.output for assignment in (layout, saved.layout if saved else UnassignedOutput())
                    if isinstance(assignment, RecordedWorktreeOutput))
    return build_folders.checkout_publication_names(path, *outputs)


def check_output_repository(repo: Path, layout: RecordedWorktreeOutput, *, root: Path) -> None:
    """Check repo approval and the output parent before allocation."""
    word = build_folders.repo_word(repo)
    if word not in build_folders.verified_main_checkouts():
        raise UnknownRepoWord(f"repo name is not approved: {word}")
    if layout.output.parent != build_folders.unit_folder(word, layout.unit, root=root):
        raise ValueError(f"{layout.output}: invalid worktree output in the record")


def create_checkout(path: Path, source: Path,
                    branch: build_folders.NewWorktreeBranch | build_folders.ExistingWorktreeBranch,
                    layout: RecordedWorktreeOutput | UnassignedOutput, *,
                    owner: str = "", merge_branch: str = "", allow_empty: bool = False,
                    allow_existing: bool = False, fixed_base: bool = False,
                    use_recorded_branch: bool = False, record_adoption: bool = False,
                    carry_envrc_permission: bool = False,
                    planned_root: removal_guard.CheckedBuildRoot | removal_guard.MissingBuildRoot | None = None) -> Path:
    """Finish a recorded checkout or make one through the shared allocator.

    Unit admission opts in to setting up and recording an existing checkout.
    """
    path = path.absolute()
    repo = main_checkout(source)
    if isinstance(layout, RecordedWorktreeOutput):
        root = planned_root.path if planned_root is not None else build_folders.build_root()
        check_output_repository(repo, layout, root=root)
    from scripts.lib.removal_guard import ChangedEntry, CheckedBuildRoot, MissingBuildRoot

    with ExitStack() as allocation:
        if isinstance(planned_root, CheckedBuildRoot):
            planned_root.recheck()
        elif isinstance(planned_root, MissingBuildRoot):
            if planned_root.path.resolve() != planned_root.path or os.path.lexists(planned_root.path):
                raise ChangedEntry("the build root changed")
        if planned_root is not None:
            _ = allocation.enter_context(build_folders.use_build_root(planned_root.path))
        names = checkout_publication_names(path, layout)
        _ = allocation.enter_context(build_folders.hold_publication_names(names, wait=True))
        _ = allocation.enter_context(move_lock())
        if checkout_publication_names(path, layout) != names:
            raise ValueError(f"{path}: the worktree output changed during publication lock acquisition")
        checked_root = planned_root.create() if isinstance(planned_root, MissingBuildRoot) else planned_root
        if checked_root is not None:
            descriptor = allocation.enter_context(checked_root.open())
            _ = allocation.enter_context(build_folders.hold_checked_build_root(checked_root.path, descriptor))
        if isinstance(layout, RecordedWorktreeOutput) and copy_record.is_build_clone(layout.output):
            raise FileExistsError(f"{layout.output}: a task clone has this name")
        record = checkout_record(path)
        exists = os.path.lexists(path)
        if record is not None:
            if (exists and isinstance(record.layout, UnassignedOutput) and isinstance(layout, RecordedWorktreeOutput)
                    and _unfinished_move_at(path.resolve())):
                raise FileExistsError(f"{path}: editable repository destination is occupied")
            if Path(record.repo).resolve() != repo or (
                    isinstance(record.layout, RecordedWorktreeOutput) and isinstance(layout, RecordedWorktreeOutput)
                    and (record.layout.unit, record.layout.short_name) != (layout.unit, layout.short_name)):
                raise FileExistsError(f"{path}: the saved worktree does not match this make")
            if use_recorded_branch and record.stage is MakeStage.DONE and isinstance(branch, build_folders.NewWorktreeBranch):
                branch = replace(branch, name=record.branch)
            if record.branch != branch.name:
                raise FileExistsError(f"{path}: the saved worktree branch does not match this make")
        registered = registered_checkout(path, repo, branch.name) if exists else False
        start = branch.start_point if isinstance(branch, build_folders.NewWorktreeBranch) else f"refs/heads/{branch.name}"
        if record is None:
            if registered and allow_existing:
                if record_adoption:
                    if not isinstance(layout, RecordedWorktreeOutput):
                        raise ValueError(f"{path}: adoption requires a worktree output assignment")
                    output = checked_output(layout)
                    base = checkout_base(path, "HEAD")
                    ensure_target_link(path, output, checked_root=checked_root)
                    record = new_record(path, branch.name, repo, base, owner, merge_branch)
                    write_record(replace(record, layout=layout))
                return path
            if exists and not (allow_empty and empty_checkout_path(path)):
                raise FileExistsError(f"{path}: editable repository destination is occupied")
            if isinstance(branch, build_folders.NewWorktreeBranch) and has_branch(repo, branch.name):
                raise FileExistsError(f"{path}: worktree branch {branch.name} already exists")
        elif record.stage is MakeStage.DONE and registered:
            updated = replace(record, repo=str(repo), owner=owner, merge_branch=merge_branch, layout=layout)
            if isinstance(layout, RecordedWorktreeOutput) and record.layout != layout:
                output = checked_output(layout)
                ensure_target_link(path, output, checked_root=checked_root)
            if updated != record:
                write_record(updated)
            return path
        if fixed_base and record is not None and record.base != checkout_base(source, start):
            raise FileExistsError(f"{path}: the saved worktree has a different base")
        if record is not None and record.stage is MakeStage.MAKING and record.layout != layout:
            raise FileExistsError(f"{path}: the saved make has a different output")
        if isinstance(layout, RecordedWorktreeOutput):
            _ = checked_output(layout)
        if record is None:
            base = checkout_base(source, start)
            record = replace(new_record(path, branch.name, repo, base, owner, merge_branch), layout=layout)
        elif record.stage is MakeStage.DONE:
            if exists:
                raise FileExistsError(f"{path}: editable repository destination is occupied")
            if fixed_base:
                base = record.base
            else:
                # A make again after removal keeps the branch work.
                tip = local_branch_tip(repo, record.branch)
                base = tip.sha if isinstance(tip, CheckedLocalTip) else checkout_base(source, start)
            record = replace(record, base=base, repo=str(repo), owner=owner, merge_branch=merge_branch, layout=layout)
        if record.stage is MakeStage.DONE:
            record = replace(record, stage=MakeStage.MAKING)
            write_record(record)
        _finish_checkout(path, source, branch, replace(record, owner=owner, merge_branch=merge_branch),
                         registered=registered, checked_root=checked_root)
    if carry_envrc_permission:
        _allow_copied_envrc(source, path)
    return path


def checkout_base(source: Path, start: str) -> str:
    return git(source, "rev-parse", "--verify", "--end-of-options", f"{start}^{{commit}}").stdout.strip()


def empty_checkout_path(path: Path) -> bool:
    return not path.is_symlink() and path.is_dir() and not any(path.iterdir())


def pending_checkout(path: Path, source: Path, branch: str) -> bool:
    """Identify an interrupted make before Git registers its checkout."""
    record = checkout_record(path)
    return (record is not None and record.stage is MakeStage.MAKING and record.branch == branch
            and record.repo == str(main_checkout(source))
            and (not os.path.lexists(path) or empty_checkout_path(path)))


def _finish_checkout(path: Path, source: Path,
                     branch: build_folders.NewWorktreeBranch | build_folders.ExistingWorktreeBranch,
                     record: WorktreeRecord, *, registered: bool,
                     checked_root: removal_guard.CheckedBuildRoot | None = None) -> None:
    """Finish a saved make without replacing its checkout."""
    repo = Path(record.repo)
    try:
        if registered:
            if git(path, "rev-parse", "HEAD").stdout.strip() != record.base:
                raise ValueError(f"{path}: cannot verify the checkout from the interrupted make")
        else:
            tip = local_branch_tip(repo, record.branch)
            if isinstance(tip, CheckedLocalTip):
                if tip.sha != record.base:
                    raise ValueError(f"{path}: the saved worktree branch changed")
                branch = build_folders.ExistingWorktreeBranch(record.branch)
            elif isinstance(branch, build_folders.NewWorktreeBranch):
                branch = replace(branch, start_point=record.base)
            if checked_root is not None:
                checked_root.recheck()
            _ = build_folders.create_build_folder(
                build_folders.LinkedEditableRepository(path, source, branch, allow_empty=os.path.lexists(path)))
        layout = record.layout
        if isinstance(layout, RecordedWorktreeOutput):
            ensure_target_link(path, layout.output, checked_root=checked_root)
        write_record(replace(record, stage=MakeStage.DONE))
    except (OSError, ValueError, Refused):
        if os.path.lexists(path):
            report_retained_folder(path, "checkout setup failed")
        raise


class UnknownRepoWord(ValueError):
    """No main checkout matches the repo word."""


def main_checkout_for_word(repo: str) -> Path:
    """Verify the main checkout selected by the repo word."""
    try:
        return _shared_main_checkout_for_word(repo)
    except (build_folders.InvalidFolderForm, conf.Unusable):
        raise
    except ValueError as error:
        raise UnknownRepoWord(str(error)) from error


@dataclass(frozen=True)
class FrozenWorktreeSource:
    """Use a specific source and commit for a tool worktree."""

    checkout: Path
    commit: str


def _allow_copied_envrc(source: Path, checkout: Path) -> None:
    """Allow the new checkout's .envrc when the source has the same allowed bytes."""
    new_rc = checkout / ".envrc"
    try:
        if not (new_rc.is_symlink() or new_rc.is_file()) or (direnv := shutil.which("direnv")) is None:
            return
        direnv = os.path.realpath(direnv)
        source_rc = source / ".envrc"
        if (
            not new_rc.is_symlink() and not source_rc.is_symlink() and source_rc.is_file()
            and (contents := new_rc.read_bytes()) == source_rc.read_bytes()
        ):
            status = subprocess.run([direnv, "status", "--json"], cwd=source,
                                    capture_output=True, check=True, timeout=5)
            match cast(object, json.loads(status.stdout)):
                case {"state": {"foundRC": {"path": str(found), "allowed": int(allowed)}}} if (
                    found == str(source_rc) and type(allowed) is int and allowed == 0
                    and not source_rc.is_symlink() and not new_rc.is_symlink()
                    and source_rc.read_bytes() == contents == new_rc.read_bytes()
                ):
                    _ = subprocess.run([direnv, "allow", str(checkout)],
                                       capture_output=True, check=True, timeout=5)
                    try:
                        if not new_rc.is_symlink() and new_rc.read_bytes() == contents:
                            return
                    except OSError:
                        pass
                    # A missing .envrc makes direnv search parent folders.
                    if new_rc.is_file():
                        _ = subprocess.run([direnv, "deny", str(checkout)],
                                           capture_output=True, check=True, timeout=5)
                case _:
                    pass
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    print(f"make: .envrc not allowed. Run direnv allow {shlex.quote(str(checkout))}", file=sys.stderr)


@dataclass(frozen=True)
class CheckedWorktreePaths:
    checkout: Path
    layout: RecordedWorktreeOutput
    build_root: removal_guard.CheckedBuildRoot | removal_guard.MissingBuildRoot


def make(repo: str, unit: str, short_name: str, snapshot: staff.StaffSnapshot | FrozenWorktreeSource, *,
         checked_paths: CheckedWorktreePaths | None = None) -> Path:
    """Make a named worktree from the selected source."""
    configured = build_folders.verified_main_checkouts().get(repo)
    if configured is None:
        raise UnknownRepoWord(f"repo name is not approved: {repo}")
    if isinstance(snapshot, FrozenWorktreeSource):
        source = main_checkout(snapshot.checkout)
        if build_folders.repo_word(source) != repo:
            raise ValueError(f"{source}: the repo word {repo!r} differs from origin")
        owner, merge_branch, start, fixed_base = unit, "", snapshot.commit, True
    else:
        source = configured
        row = require_make_owner(unit, snapshot)
        start, fixed_base = "HEAD", False
        if isinstance(row, NoStaffCaller):
            owner, merge_branch = folder_branch(source, Path.cwd(), snapshot)
        else:
            owner, merge_branch = row.name, caller_branch(source, row, snapshot)
    # A caller with a staff row has the typed unit as its current name.
    path = checked_paths.checkout if checked_paths is not None else build_folders.worktree_path(repo, unit, short_name)
    branch = extra_unit_branch(unit, short_name)
    # A first make names a new branch; a recorded make keeps its branch.
    if checkout_record(path) is None:
        refusal = origin_branches.taken_refusal(source, branch, start, origin_branches.deadline())
        if refusal:
            raise Refused(1, f"make_worktree: {refusal}")
    layout = checked_paths.layout if checked_paths is not None else output_record(repo, unit, short_name)
    return create_checkout(path, source, build_folders.NewWorktreeBranch(branch, start),
                           layout, owner=owner, merge_branch=merge_branch,
                           fixed_base=fixed_base, use_recorded_branch=True,
                           carry_envrc_permission=True,
                           planned_root=checked_paths.build_root if checked_paths is not None else None)


def remove_git_checkout(path: Path, repository: Path, *, force: bool = False, retain_record: bool = False,
                        before_report: Callable[[], None] | None = None) -> None:
    """Report the checkout and its output for manual review.

    Call before_report after all checks and before the first notice.
    """
    from scripts.production import production_doc

    _ = force
    if path.exists():
        checkout = git_files.at(path)
        if checkout.common_dir != git_files.locate(repository).common_dir:
            raise ValueError(f"{path}: worktree belongs to another repository")
        is_main = checkout.git_dir == checkout.common_dir
    else:
        is_main = path == main_checkout(repository)
    if is_main:
        raise ValueError(f"{path}: cannot remove the main checkout")
    layout = worktree_output(path)
    reason = "the checkout is selected for removal"
    output = checked_output(layout) if isinstance(layout, RecordedWorktreeOutput) else None
    present_output = output is not None and os.path.lexists(output)

    def report_output() -> None:
        if output is not None and present_output:
            report_retained_folder(output, reason)

    registered = worktree_branches(repository)
    try:
        production_doc.require_removable_checkout(path, repository, registered.get(path, ""))
    except production_doc.ProductionPathsError as error:
        raise Refused(1, str(error)) from error
    from scripts.direct import phase_reservation

    _ = phase_reservation.release_before_removal(path, repository, staff_record())
    retain_checkout = os.path.lexists(path) or _is_registered_worktree(path, repository)
    if before_report is None:
        report_output()
    if before_report is not None and (present_output or retain_checkout):
        before_report()
        report_output()
    if retain_checkout:
        report_retained_folder(path, reason)
    elif not retain_record:
        names = checkout_publication_names(path, layout)
        with build_folders.hold_publication_names(names):
            if reason := build_folders.publication_removal_use(names):
                raise Refused(1, f"{path}: {reason}")
            if os.path.lexists(path) or _is_registered_worktree(path, repository):
                raise Refused(1, f"{path}: the checkout returned during removal")
            release_worktree_pair(path)
            record_file(path).unlink(missing_ok=True)


def unsaved_work(path: Path) -> Kept | Clean:
    """Keep a checkout with uncommitted changes or with commits that are on no remote."""
    dirty = dirty_check(path)
    if isinstance(dirty, Clean) and git(path, "rev-list", "-n1", "HEAD", "--not", "--remotes").stdout.strip():
        return Kept(path, "commits that are on no remote")
    return dirty


def remove_named(unit: str, short_name: str) -> list[str]:
    """Remove each recorded worktree of `unit` called `short_name`, and keep its branch.

    A worktree with unsaved work stays, and its line names the command to run after the work is saved.
    A worktree that an error stops stays, and its line names the first line of the error.
    """
    lines: list[str] = []
    for record_path in sorted(state_folder().glob("*.json")):
        try:
            record = read_record(record_path)
        except (OSError, ValueError):
            continue
        if not isinstance(record.layout, RecordedWorktreeOutput) or (
                record.layout.unit, record.layout.short_name) != (unit, short_name):
            continue
        path, repo = Path(record.path), Path(record.repo)
        try:
            state = unsaved_work(path) if path.exists() else Clean()
            if isinstance(state, Clean):
                remove_git_checkout(path, repo)
                continue
        except (Refused, OSError, ValueError) as error:
            first_line = str(error).partition("\n")[0]
            lines.append(f"{path} not removed: {first_line}")
            continue
        command = shlex.join([str(Path.home() / ".claude/scripts/lib/py"),
                              str(Path.home() / ".claude/scripts/worktree/worktrees.py"), "remove", str(path)])
        lines.append(f"{path} kept: {state.reason}. Save the work, then run: {command}")
    return lines


@dataclass(frozen=True)
class UnitFolderRename:
    repo: str
    old_unit: str
    new_unit: str
    source: Path
    destination: Path

    @property
    def old_build(self) -> Path:
        return build_folders.unit_folder(self.repo, self.old_unit)

    @property
    def new_build(self) -> Path:
        return build_folders.unit_folder(self.repo, self.new_unit)

    def check_available(self) -> None:
        for folder in (self.destination, self.new_build):
            if os.path.lexists(folder):
                raise FileExistsError(f"{folder}: the unit rename destination is occupied")

    @contextmanager
    def hold_copy_allocations(self) -> Generator[None]:
        """Exclude copy allocation through the unit rename."""
        names = build_folders.publication_names((self.source, self.destination, self.old_build, self.new_build))
        with (build_folders.hold_publication_names(names),
              build_folders.hold_publication_names(self._transcript_names(), extend=True),
              build_folders.unit_allocation_lock(self.old_build, exclusive=True)):
            yield

    @contextmanager
    def hold_outputs(self, *, journal: Path | None = None) -> Generator[None]:
        """Hold both names for each named output during the move."""
        old, new = self.old_build, self.new_build
        if old.is_symlink() or new.is_symlink():
            raise ValueError(f"{old}: expected real unit output folders")
        _review_rename_copies(old)
        names: set[str] = set()
        for folder in (old, new):
            if folder.is_symlink():
                raise ValueError(f"{folder}: expected a real unit folder")
            if not folder.is_dir():
                continue
            clones = _unit_clones(folder)
            for entry in folder.iterdir():
                name = build_folders.metadata_folder_name(entry.name)
                if name.isascii() and name.isdecimal() or _belongs_to_clone(name, clones):
                    continue
                form = build_folders.parse_form(folder / name)
                if isinstance(form, build_folders.UnverifiedFolderPath):
                    raise form.error
                if (not isinstance(form, build_folders.WorktreeOutput) or entry.is_symlink()
                        or (name == entry.name and not entry.is_dir())):
                    raise ValueError(f"{entry}: cannot verify the output for the unit rename")
                names.add(name)
        fields, identities = self._output_move_evidence(journal)
        former = self._former_folders(journal, fields)
        names.update(identities)
        old_leases: dict[str, tuple[build_folders.HeldFolderRemovalLease, dict[str, build_folders.SidecarIdentity]]] = {}
        destinations: dict[str, build_folders.HeldFolderRemovalLease] = {}
        with ExitStack() as locks:
            for folder in (old, new):
                for name in sorted(names):
                    path = folder / name
                    if folder == old:
                        lease = locks.enter_context(build_folders.hold_move_name(path, build_folders.build_root()))
                        if isinstance(lease, build_folders.HeldFolderRemovalLease):
                            old_leases[name] = lease, lease.idle_sidecars()
                        continue
                    lease = locks.enter_context(build_folders.folder_removal_lease(
                        path, root=build_folders.build_root(), create=True, wait=False))
                    if not isinstance(lease, build_folders.HeldFolderRemovalLease):
                        raise ValueError(f"{path}: the build folder lock is held. Rerun when idle")
                    destinations[name] = lease
            initial = identities.copy()
            observed: set[str] = set()
            for name, (lease, sidecars) in old_leases.items():
                if os.path.lexists(lease.folder):
                    found = FolderIdentity.read(lease.folder)
                    if identities.setdefault(name, found) != found:
                        raise ValueError(f"{lease.folder}: the output differs from the rename journal")
                    observed.add(name)
                elif name not in identities and (not lease.created or len(sidecars) > 1):
                    raise ValueError(f"{lease.folder}: the old output has no move evidence")
            for name, identity in initial.items():
                if not os.path.lexists(old / name):
                    _check_moved_output(destinations[name], identity)
            if journal is not None and identities != initial:
                fields["outputs"] = {name: [identity.device, identity.inode] for name, identity in identities.items()}
                write_text_atomic(journal, json.dumps(fields, indent=2, sort_keys=True) + "\n")
            yield
            for name, (lease, sidecars) in old_leases.items():
                if name in identities and not os.path.lexists(lease.folder):
                    _check_moved_output(destinations[name], identities[name])
                    if name in observed:
                        lease.release_moved_sidecars(sidecars)
        for folder in (old, self.source):
            self._remove_former_folder(folder, former.get(str(folder)))

    def _former_folders(self, journal: Path | None, fields: dict[str, object]) -> dict[str, FolderIdentity]:
        """Return the identity of each old unit folder at the first try of this rename."""
        saved = fields.get("folders")
        if saved is None:
            found = {str(folder): FolderIdentity.read(folder)
                     for folder in (self.old_build, self.source) if os.path.lexists(folder)}
            if journal is not None:
                fields["folders"] = {name: [identity.device, identity.inode] for name, identity in found.items()}
                write_text_atomic(journal, json.dumps(fields, indent=2, sort_keys=True) + "\n")
            return found
        if not isinstance(saved, dict):
            raise ValueError(f"{journal}: invalid unit rename journal")
        return {str(name): _journal_identity(value, f"{journal}: invalid former unit folder")
                for name, value in cast(dict[object, object], saved).items()}

    @staticmethod
    def _remove_former_folder(folder: Path, moved: FolderIdentity | None) -> None:
        """Remove the empty folder that this rename moved. Keep and report every other folder."""
        if not folder.is_dir():
            return
        if moved is not None and moved.matches(folder):
            with suppress(OSError):
                os.rmdir(folder)
                return
        report_retained_folder(folder, "the unit name changed")

    def _output_move_evidence(self, journal: Path | None) -> tuple[dict[str, object], dict[str, FolderIdentity]]:
        if journal is None:
            return {}, {}
        fields = cast(object, json.loads(journal.read_text()))
        if not isinstance(fields, dict):
            raise ValueError(f"{journal}: invalid unit rename journal")
        record = cast(dict[str, object], fields)
        source, destination = record.get("source"), record.get("destination")
        outputs = record.get("outputs", {})
        if (record.get("kind") != "rename" or not isinstance(source, str) or not isinstance(destination, str)
                or Path(source).parent != self.source or Path(destination).parent != self.destination
                or not isinstance(outputs, dict)):
            raise ValueError(f"{journal}: invalid unit rename journal")
        identities: dict[str, FolderIdentity] = {}
        for name, value in cast(dict[object, object], outputs).items():
            if not isinstance(name, str):
                raise ValueError(f"{journal}: invalid moved output")
            path = self.new_build / name
            if path.parent != self.new_build or path.name != name or name in (".", ".."):
                raise ValueError(f"{journal}: invalid moved output")
            identities[name] = _journal_identity(value, f"{journal}: invalid moved output")
        return record, identities

    def _checkout_names(self, sources: tuple[Path, ...]) -> set[str]:
        checkouts = {item.name for item in sources if not item.is_symlink() and (item / ".git").is_file()}
        if self.destination.is_dir():
            for item in self.destination.iterdir():
                old = self.source / item.name
                journal = _existing_move(old)
                if (journal is not None and journal.move.new == item and not os.path.lexists(old)
                        and journal.destination.matches(item)):
                    checkouts.add(item.name)
        return checkouts

    def _checkout_transcripts(self, checkout: str) -> worktree_links.TranscriptMoves:
        return worktree_links.transcript_moves(self.source / checkout, self.destination / checkout,
                                               existing=worktree_links.ExistingProjectFolder.KEEP_BOTH)

    def _transcript_names(self) -> tuple[build_folders.PublicationName, ...]:
        sources = tuple(self.source.iterdir()) if self.source.is_dir() else ()
        return tuple(name for checkout in sorted(self._checkout_names(sources))
                     for name in self._checkout_transcripts(checkout).publication_names())

    def finish(self, *, director_pids: frozenset[int] = worktree_links.NO_LIVE_DIRECTOR) -> None:
        """Move the remaining source folders and repair the new output paths."""
        if self.source.is_symlink() or self.destination.is_symlink():
            raise ValueError(f"{self.source}: expected real unit folders")
        with (build_folders.hold_publication_names(self._transcript_names(), extend=True),
              move_lock(), ExitStack() as locks, ExitStack() as transcript_changes):
            sources = tuple(sorted(self.source.iterdir())) if self.source.is_dir() else ()
            observed = {item: item.lstat() for item in sources}
            checkouts = self._checkout_names(sources)
            transcripts = [self._checkout_transcripts(name) for name in sorted(checkouts)]
            transcript_names = tuple(name for change in transcripts for name in change.publication_names())
            _ = locks.enter_context(build_folders.hold_publication_names(transcript_names, extend=True))
            if any(change.folders for change in transcripts):
                starts = worktree_links.live_session_starts()
                for change in transcripts:
                    change.keep_director_folders(starts, director_pids)
            leases: dict[str, tuple[build_folders.HeldFolderRemovalLease, dict[str, build_folders.SidecarIdentity]]] = {}
            for name in sorted(checkouts):
                old = self.source / name
                if not os.path.lexists(old):
                    continue
                lease = locks.enter_context(build_folders.hold_move_name(old, Path(old.anchor)))
                if isinstance(lease, build_folders.HeldFolderRemovalLease):
                    leases[name] = lease, lease.idle_sidecars()
            sidecar_names = {name + suffix for name in checkouts for suffix in (".lease.json", ".lock")}
            self._move_build_folder()
            legacy_links: list[MoveJournal] = []
            if self.source.is_dir():
                self.destination.mkdir(parents=True, exist_ok=True)
                for item in sources:
                    if item.name in sidecar_names:
                        continue
                    prior = _existing_move(item) if item.is_symlink() else None
                    if prior is not None and prior.move.old == item and item.readlink() == prior.move.new:
                        legacy_links.append(prior)
                        continue
                    target = self.destination / item.name
                    if os.path.lexists(target):
                        raise FileExistsError(f"{target}: the unit rename destination is occupied")
                    entry = observed[item]
                    if (item / ".git").is_file() and not item.is_symlink():
                        move = WorktreeMove(item, target, self.repo, self.new_unit, item.name, MoveOutput.LIVE_UNIT)
                        journal = _open_move(move, existing=worktree_links.ExistingProjectFolder.KEEP_BOTH)
                        _check_linked_move(item, target, journal.git_entry)
                        _rename_copy_directory(item, target, FolderIdentity(entry.st_dev, entry.st_ino))
                        _repair_linked_checkout(journal.git_entry, target)
                    else:
                        build_folders.rename_checked(item, target, (entry.st_dev, entry.st_ino))
            for change in transcripts:
                _ = transcript_changes.enter_context(change.renaming())
            if self.destination.is_dir():
                for item in sorted(self.destination.iterdir()):
                    if not item.is_symlink() and (item / ".git").is_file():
                        if item.name in leases:
                            lease, sidecars = leases[item.name]
                            lease.release_moved_sidecars(sidecars)
                        self._publish_checkout(self.source / item.name, item)
            for journal in legacy_links:
                old, target = journal.move.old, journal.move.new
                relocated = replace(journal, stage=MoveStage.RELOCATED) if journal.stage is MoveStage.PLANNED else journal
                current = _moved_destination(old, relocated)
                if current is None:
                    raise ValueError(f"{old}: cannot verify the legacy worktree destination")
                if current != target:
                    relocated = replace(relocated, stage=MoveStage.FINISHED)
                if relocated != journal:
                    _ = _advance_move(journal, relocated.stage)
                if old.is_symlink() and old.readlink() == target:
                    old.unlink()
                elif os.path.lexists(old):
                    raise ValueError(f"{old}: the legacy worktree link changed")

    def _move_build_folder(self) -> None:
        from scripts.lib.session_move import rename_exclusive

        old, new = self.old_build, self.new_build
        if not old.is_dir():
            return
        _review_rename_copies(old)
        if not new.is_dir():
            return
        rules = build_folders.FixedFolderRemovalRules.read()
        root = old.parent.parent
        with (build_folder_lock.folder_parent(old / "output", root, create=False) as old_fd,
              build_folder_lock.folder_parent(new / "output", root, create=False) as new_fd):
            clones = _unit_clones(old)
            for path in sorted(old.iterdir()):
                if (build_folders.metadata_folder_name(path.name) != path.name
                        or path.name.isascii() and path.name.isdecimal() or _belongs_to_clone(path.name, clones)):
                    continue
                form = build_folders.parse_form(path)
                if isinstance(form, build_folders.UnverifiedFolderPath):
                    raise form.error
                if (not isinstance(form, build_folders.WorktreeOutput)
                        or not path.is_dir() or path.is_symlink()):
                    raise ValueError(f"{path}: cannot verify the output for the unit rename")
                destination = new / path.name
                try:
                    source_lock = build_folders.build_folder_lock_fd(path)
                    destination_lock = build_folders.build_folder_lock_fd(destination)
                except StopIteration:
                    raise ValueError(f"{path}: the output changed. Rerun when idle") from None
                if (not build_folder_lock.lock_current(path, old_fd, source_lock)
                        or not build_folder_lock.lock_current(destination, new_fd, destination_lock)):
                    raise ValueError(f"{path}: the output lock changed. Rerun when idle")
                if not build_folders.may_remove_folder_tree(path):
                    raise ValueError(f"{path}: a mount prevents the unit rename")
                with ExitStack() as children:
                    if build_folders.hold_child_leases(path, children, rules=rules, wait=False) is not None:
                        raise ValueError(f"{path}: a child build folder prevents the unit rename")
                    identity = os.stat(path.name, dir_fd=old_fd, follow_symlinks=False)
                    rename_exclusive(old_fd, path.name, new_fd, path.name)
                    if not os.path.samestat(identity, os.stat(path.name, dir_fd=new_fd, follow_symlinks=False)):
                        raise ValueError(f"{destination}: the moved output changed")

    def _publish_checkout(self, old: Path, new: Path) -> None:
        journal = _existing_move(old)
        if journal is not None and journal.stage is MoveStage.PLANNED and journal.move.new == new:
            if os.path.lexists(old) or not journal.destination.matches(new):
                raise ValueError(f"{old}: cannot verify the unit rename to {new}")
            # A stop between the rename and the repair leaves the former path in Git.
            _repair_linked_checkout(journal.git_entry, new)
        else:
            journal = None
        record = checkout_record(old) or checkout_record(new)
        target = new / "target"
        if ((record is not None and isinstance(record.layout, RecordedWorktreeOutput))
                or (target.is_symlink() and target.readlink() == self.old_build / new.name)):
            layout: RecordedWorktreeOutput | UnassignedOutput = output_record(self.repo, self.new_unit, new.name)
            ensure_target_link(new, checked_output(layout))
        else:
            layout = UnassignedOutput()
        _ = _update_worktree_staff(old, new)
        if record is not None:
            head = git_files.head(git_files.at(new))
            owner = self.new_unit if record.owner == self.old_unit else record.owner
            branch = head.name if isinstance(head, git_files.OnBranch) else record.branch
            updated = replace(record, path=str(new), branch=branch, owner=owner, layout=layout)
            if updated != record:
                write_record(updated)
            record_file(old).unlink(missing_ok=True)
        if journal is not None:
            _ = _advance_move(journal, MoveStage.FINISHED)


def _journal_identity(value: object, problem: str) -> FolderIdentity:
    pair = cast(list[object], value) if isinstance(value, list) else []
    if len(pair) != 2 or type(pair[0]) is not int or type(pair[1]) is not int:
        raise ValueError(problem)
    return FolderIdentity(pair[0], pair[1])


def _check_moved_output(lease: build_folders.HeldFolderRemovalLease, identity: FolderIdentity) -> None:
    path = lease.folder
    try:
        current = os.stat(path.name, dir_fd=lease.directory, follow_symlinks=False)
    except FileNotFoundError:
        raise ValueError(f"{path}: the output from the rename journal is missing") from None
    if (not build_folder_lock.parent_current(path, lease.directory)
            or not build_folder_lock.lock_current(path, lease.directory, lease.descriptor)
            or not stat.S_ISDIR(current.st_mode) or identity != FolderIdentity(current.st_dev, current.st_ino)):
        raise ValueError(f"{path}: the output differs from the rename journal")


class WorktreeBranchRequired(ValueError):
    """The checkout requires a branch."""


def _required_branch(checkout: git_files.Checkout) -> str:
    """Read the branch from the checkout's own Git state."""
    head = git_files.head(checkout)
    if not isinstance(head, git_files.OnBranch) or not head.name:
        raise WorktreeBranchRequired(f"{checkout.toplevel}: the checkout has no branch (detached HEAD)")
    return head.name


def _refresh_branch(record: WorktreeRecord, checkout: git_files.Checkout, branch: str) -> None:
    if checkout.common_dir != git_files.at(Path(record.repo)).common_dir:
        raise ValueError(f"{checkout.toplevel}: checkout does not belong to the recorded repository {record.repo}")
    if branch != record.branch:
        write_record(replace(record, branch=branch))


def sync_worktree_branch(checkout: Path, expected: str) -> None:
    """Publish the expected branch after a unit rename."""
    names = checkout_publication_names(checkout, UnassignedOutput())
    with build_folders.hold_publication_names(names), move_lock():
        record = checkout_record(checkout)
        if record is None:
            return
        entry = git_files.at(checkout)
        branch = _required_branch(entry)
        if branch != expected:
            raise ValueError(f"{checkout}: expected branch {expected!r}, found {branch!r}")
        _refresh_branch(record, entry, branch)


def record_branch(checkout: Path) -> tuple[str, str]:
    """Read the old branch and record the checkout's current branch."""
    checkout = checkout.expanduser().resolve()
    names = checkout_publication_names(checkout, UnassignedOutput())
    with build_folders.hold_publication_names(names), move_lock():
        record = checkout_record(checkout)
        if record is None:
            raise ValueError(f"{checkout}: no worktree record for this checkout")
        entry = git_files.at(checkout)
        branch = _required_branch(entry)
        _refresh_branch(record, entry, branch)
        return record.branch, branch


@dataclass(frozen=True)
class WorktreePathNames:
    repo: str
    unit: str
    short_name: str

    def checked_path(self) -> Path:
        return build_folders.worktree_path(self.repo, self.unit, self.short_name)


class OutsideWorktreeLayout(Enum):
    PATH = "outside the worktree layout"


def _worktree_path_names(path: Path, root: Path) -> WorktreePathNames | OutsideWorktreeLayout:
    if path.is_relative_to(root):
        match path.relative_to(root).parts:
            case (repo, unit, short_name):
                return WorktreePathNames(repo, unit, short_name)
            case _:
                pass
    return OutsideWorktreeLayout.PATH


def _expected_branch(path: Path, snapshot: staff.StaffSnapshot) -> str:
    from scripts.agents import remote
    from scripts.production import staff

    owner = snapshot.unit_by_worktree(remote.local_machine(), path)
    if owner and isinstance(owner.worktree, staff.PresentWorktree):
        return main_unit_branch(owner.name)
    layout = _worktree_path_names(path, copy_record.worktree_root())
    if not isinstance(layout, WorktreePathNames):
        raise ValueError(f"{path}: outside the unit worktree layout")
    return extra_unit_branch(layout.unit, layout.short_name)


class _QueuedCommit(Protocol):
    @property
    def commit(self) -> str: ...


class _LandQueue(Protocol):
    HASH: re.Pattern[str]

    def line_path(self) -> Path: ...

    def edited(self, *, skip_unchanged: bool = False) -> AbstractContextManager[object]: ...

    def batch_commits(self, batch: str, *, require_all: bool = False) -> Sequence[_QueuedCommit]: ...


def _land_queue() -> _LandQueue:
    """Load land_queue at the time of use: its merge step imports this module."""
    return cast(_LandQueue, cast(object, import_module("scripts.production.land_queue")))


def _check_land_queue(path: Path, tip: str, main: str, items: object) -> None:
    land_queue = _land_queue()
    if not isinstance(items, list):
        raise ValueError("invalid land queue")
    if not items:
        return
    pending = git(path, "--no-replace-objects", "rev-list", tip, "--not", main).stdout.splitlines()
    for item in cast(list[object], items):
        if not isinstance(item, dict):
            raise ValueError("invalid land queue row")
        row = cast(dict[str, object], item)
        if row.get("kept_for"):
            continue
        label, commits, batch = row.get("label"), row.get("commits"), row.get("batch", "")
        if (not isinstance(label, str) or not label or not isinstance(commits, list)
                or not isinstance(batch, str) or not (commits or batch)):
            raise ValueError("invalid land queue row")
        if batch and not Path(batch).is_file():
            raise ValueError(f"land queue row {label}: unreadable or invalid batch {batch}")
        entries = land_queue.batch_commits(batch, require_all=True)
        if batch and not entries:
            raise ValueError(f"land queue row {label}: unreadable or invalid batch {batch}")
        for commit in (*cast(list[object], commits), *(entry.commit for entry in entries)):
            if not isinstance(commit, str) or not land_queue.HASH.fullmatch(commit):
                raise ValueError(f"land queue row {label}: invalid commit")
            if any(sha.startswith(commit) for sha in pending):
                raise ValueError(f"{path}: land queue row {label} holds {commit}")


@dataclass(frozen=True)
class _OriginRename:
    old: str
    new: str
    tip: str
    remote_old: str
    remote_new: str
    destination: str
    made_at: str
    log_line: str = ""
    replaced_tip: str = ""
    origin_old: str = ""

    def old_action(self, path: Path, old_tip: str, *, fresh: bool = False) -> Literal["delete", "keep", "-"]:
        if not old_tip:
            return "-"
        if old_tip != self.remote_old or self.origin_old not in ("", "delete"):
            return "keep"
        if old_tip == self.tip:
            return "delete"
        if not fresh and not self.origin_old:
            return "keep"
        result = git(path, "--no-replace-objects", "merge-base", "--is-ancestor", old_tip, self.tip,
                     check=False, env={**os.environ, "GIT_GRAFT_FILE": os.devnull})
        return "delete" if result.returncode == 0 else "keep"

    def complete(self, path: Path, pending: Path, url: str, old_tip: str, new_tip: str) -> str:
        log = discard_log().with_name("renamed.log")
        if self.log_line:
            try:
                with log.open(encoding="utf-8") as rows:
                    logged = self.log_line in rows
            except FileNotFoundError:
                logged = False
            if not logged:
                _append_branch_log(log, self.log_line)
        outcome = self.publish(path, url, old_tip, new_tip) if self.remote_old else ""
        pending.unlink()
        return outcome

    def check_target(self, path: Path, old_tip: str, new_tip: str) -> None:
        if not new_tip or new_tip == self.tip:
            return
        if new_tip == self.remote_new and not git(
            path, "--no-replace-objects", "merge-base", "--is-ancestor", new_tip, self.tip, check=False,
        ).returncode:
            return
        kept = f"; kept origin/{self.old} ({old_tip})" if old_tip else ""
        raise ValueError(f"{path}: rename is pending{kept}: "
                         + f"origin/{self.new} changed since the rename plan")

    def publish(self, path: Path, url: str, old_tip: str, new_tip: str) -> str:
        from scripts.lib import origin_deletion

        self.check_target(path, old_tip, new_tip)
        run = partial(git, path, "--no-replace-objects", check=False)
        old_ref, new_ref = f"refs/heads/{self.old}", f"refs/heads/{self.new}"
        outcome = f"; kept origin/{self.old} ({old_tip})" if old_tip else ""
        try:
            if not new_tip:
                created = origin_deletion.create_branch(run, url, new_ref, self.tip)
                if created.returncode:
                    raise OSError(failure_detail(created))
            elif new_tip != self.tip:
                destination = f"branch-tips-origin-{uuid4().hex}"
                pushed = run(
                    "-c", f"remote.{destination}.url={url}", "-c", f"remote.{destination}.pushurl={url}",
                    "-c", f"remote.{destination}.mirror=false",
                    "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
                    destination, f"{self.tip}:{new_ref}",
                )
                if pushed.returncode:
                    raise OSError(failure_detail(pushed))
            action = self.old_action(path, old_tip)
            if origin_deletion.exact_tip(run, new_ref, url) == self.tip:
                if action == "delete":
                    result = origin_deletion.delete_checked(path, "origin", old_ref, old_tip, expected_push_url=url)
                    if isinstance(result, (origin_deletion.Kept, origin_deletion.StaleLease)):
                        raise OSError(result.reason)
                    outcome = f"; deleted origin/{self.old} ({old_tip})" if isinstance(result, origin_deletion.Deleted) else ""
                _ = git(path, "update-ref", "--no-deref", f"refs/remotes/origin/{self.new}", self.tip)
                _ = git(path, "branch", "--set-upstream-to", f"origin/{self.new}", "--", self.new)
            else:
                outcome += f"; origin/{self.new} does not hold {self.tip}"
            return outcome
        except (OSError, Refused, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(f"{path}: local rename is done, origin step is pending{outcome}: {error}") from error


def _rename_branch(path: Path, expected: str, *, check: bool) -> None:
    land_queue = _land_queue()
    names = checkout_publication_names(path, UnassignedOutput())
    busy = BlockingIOError(f"{path}: checkout lock is held")
    lock = build_folder_lock.hold_named_lock(path, path.parent, mode=fcntl.LOCK_EX, create=not check,
                                              busy=busy, changed=busy)
    with build_folders.hold_publication_names(names, check_only=check), move_lock(create=not check), lock:
        record = checkout_record(path)
        if record is None:
            raise ValueError(f"{path}: no worktree record for this checkout")
        entry = git_files.at(path)
        old = _required_branch(entry)
        if not registered_checkout(path, Path(record.repo), old):
            raise ValueError(f"{path}: checkout does not belong to the recorded repository {record.repo}")
        if os.path.lexists(entry.git_dir / CHECKPOINT_GATE_OWNER):
            raise ValueError(f"{path}: the checkpoint gate owns this checkout")
        pending = record_file(path).with_suffix(".rename")
        current = old
        saved = None
        if os.path.lexists(pending):
            saved = _OriginRename(**cast(dict[str, str], json.loads(pending.read_text())))
            if (current not in (saved.old, expected) or saved.new != expected or saved.old == expected
                    or saved.made_at != record.made_at):
                raise ValueError(f"{path}: another origin rename is pending")
            old = saved.old
        elif current == expected:
            print(f"unchanged {path}: {current}")
            return
        if isinstance(dirty := dirty_check(path, all_untracked=True), Kept):
            raise ValueError(f"{path}: {dirty.reason}")
        old_ref, new_ref = f"refs/heads/{old}", f"refs/heads/{expected}"
        for ref in (old_ref, new_ref):
            if git(path, "symbolic-ref", "-q", ref, check=False).returncode == 0:
                raise ValueError(f"{ref} is a symbolic ref")
            if reason := origin_retention(ref):
                raise ValueError(f"{ref}: {reason}")
        _ = git(path, "check-ref-format", "--branch", expected)
        run = partial(git, path, "--no-replace-objects", check=False)
        tip = merged_branch.local_tip(run, f"refs/heads/{current}")
        if not tip:
            raise ValueError(f"{path}: missing local tip for {current}")
        urls = origin_push_urls(path)
        url = single_push_url(urls) if urls else ""
        heads = push_destination_heads(path, url, old_ref, new_ref, "refs/heads/main") if url else {}
        destination = hashlib.sha256(url.encode()).hexdigest()
        remote_old, remote_new = heads.get(old_ref, ""), heads.get(new_ref, "")
        plan = saved or _OriginRename(old, expected, tip, remote_old, remote_new, destination, record.made_at)
        if plan.tip != tip or plan.destination != destination:
            raise ValueError(f"{path}: local tip or origin changed during the pending rename")
        queue = land_queue.line_path()
        if os.path.lexists(queue) and not queue.is_file():
            raise ValueError(f"unreadable land queue: {queue}")
        if current == expected:
            kind = "origin" if plan.remote_old else "local"
            with land_queue.edited(skip_unchanged=True) as items:
                _check_land_queue(path, tip, heads.get("refs/heads/main", "refs/heads/main"), items)
                if check:
                    if plan.remote_old:
                        plan.check_target(path, remote_old, remote_new)
                    action = plan.old_action(path, remote_old)
                    detail = f"; {action} origin/{old} ({remote_old})" if remote_old else ""
                    print(f"pending {kind} rename {path}: {old} -> {expected}{detail}")
                    return
                _refresh_branch(record, entry, expected)
                outcome = plan.complete(path, pending, url, remote_old, remote_new)
            print(f"completed {kind} rename {path}: {old} -> {expected}{outcome}")
            return
        if saved is not None and plan.remote_old:
            plan.check_target(path, remote_old, remote_new)
        replaced = merged_branch.local_tip(run, new_ref)
        action = "replace" if check else "replaced"
        details = ""
        for name, sha in ((expected, replaced), (f"origin/{expected}", remote_new)):
            if not sha:
                continue
            if run("merge-base", "--is-ancestor", sha, tip).returncode:
                raise ValueError(f"{name} ({sha}) is not a known ancestor of {old} ({tip})")
            if name == expected:
                details += f"; {action} {name} ({sha})"
            elif remote_old:
                if sha != tip:
                    action_origin = "fast-forward" if check else "fast-forwarded"
                else:
                    action_origin = "keep" if check else "kept"
                details += f"; {action_origin} {name} ({sha})"
        registered = worktree_branches(path)
        if any(peer != path and branch == old for peer, branch in registered.items()):
            raise ValueError(f"{old} is in use by another worktree")
        if expected in registered.values():
            raise ValueError(f"{expected} is in use by another worktree")
        reject_branch_in_use(entry.common_dir, expected)
        with land_queue.edited(skip_unchanged=True) as items:
            _check_land_queue(path, tip, heads.get("refs/heads/main", "refs/heads/main"), items)
            origin_old = plan.old_action(path, remote_old, fresh=saved is None)
            if check:
                if remote_old:
                    details += f"; {origin_old} origin/{old} ({remote_old})"
                print(f"rename {path}: {old} -> {expected}{details}")
                return
            if (_required_branch(entry) != old or merged_branch.local_tip(run, old_ref) != tip
                    or merged_branch.local_tip(run, new_ref) != replaced):
                raise ValueError(f"{path}: branch changed during the check")
            if saved is None:
                stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                line = (f"{stamp} old={old} new={expected} local={tip} origin={remote_old or '-'}"
                        + f" replaced={expected if replaced else '-'} tip={replaced or '-'}"
                        + f" origin_target={remote_new or '-'} origin_old={origin_old}\n")
                plan = replace(plan, log_line=line, replaced_tip=replaced or "", origin_old=origin_old)
                write_text_atomic(pending, json.dumps(asdict(plan)))
            if replaced:
                _ = git(path, "update-ref", "--no-deref", "-d", new_ref, replaced)
            if replaced or plan.replaced_tip:
                _remove_branch_config(path, expected)
            _ = git(path, "branch", "-m", "--", old, expected)
            _refresh_branch(record, entry, expected)
            details += plan.complete(path, pending, url, remote_old, remote_new)
        print(f"renamed {path}: {old} -> {expected}{details}")


def rename_branch(path: Path | None, *, check: bool) -> int:
    from scripts.production import staff

    if path is None and not check:
        raise ValueError("rename-branch needs a path or --check")
    snapshot = staff.snapshot()
    paths = worktree_branches(Path.cwd()) if path is None else {path.expanduser().resolve(): ""}
    status = 0
    for checkout, branch in paths.items():
        try:
            if path is None and not checkout.is_relative_to(copy_record.worktree_root()):
                continue
            expected = _expected_branch(checkout, snapshot)
            if expected != branch or os.path.lexists(record_file(checkout).with_suffix(".rename")):
                _rename_branch(checkout, expected, check=check)
        except (Refused, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(" ".join(str(error).splitlines()), file=sys.stderr)
            status = 1
    return status


def unit_folder_rename(old: Path, new: Path) -> UnitFolderRename | None:
    """Read the unit folders from two paths in the current worktree layout."""
    root = copy_record.worktree_root()
    source, destination = _worktree_path_names(old, root), _worktree_path_names(new, root)
    if not isinstance(source, WorktreePathNames) or not isinstance(destination, WorktreePathNames):
        return None
    if (source.repo != destination.repo or source.short_name != destination.short_name
            or source.unit == destination.unit):
        return None
    _ = source.checked_path()
    _ = destination.checked_path()
    return UnitFolderRename(source.repo, source.unit, destination.unit, old.parent, new.parent)


def unit_rename_destination(folder: Path, old_unit: str, new_unit: str) -> Path | None:
    """Keep the short name when the unit owns a folder in the layout."""
    if folder.parent.name != old_unit or old_unit == new_unit:
        return None
    destination = folder.parent.with_name(new_unit) / folder.name
    rename = unit_folder_rename(folder, destination)
    return _move_destination(rename.repo, new_unit, folder.name) if rename is not None else None


class MigrationInUse(Exception):
    """The migration must keep a source until its use ends."""


class MigrationPlanChanged(Exception):
    """The source no longer matches the migration plan."""


class WorktreeMoveLockHeld(Refused):
    def __init__(self, lock: Path) -> None:
        super().__init__(1, "another worktree move is in progress")
        self.lock: Path = lock


_held_move_file: ContextVar[tuple[Path, int] | None] = ContextVar("held_move_file", default=None)


@contextmanager
def _move_file_lock(*, create: bool) -> Generator[None]:
    path = move_folder() / "move.lock"
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock = path.open("a" if create else "r")
    except FileNotFoundError:
        if create:
            raise
        yield
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise WorktreeMoveLockHeld(path) from error
        token = _held_move_file.set((path, lock.fileno()))
        try:
            yield
        finally:
            _held_move_file.reset(token)


@contextmanager
def move_lock(*, create: bool = True) -> Generator[None]:
    with _move_file_lock(create=create):
        yield


@contextmanager
def _migration_write_lock() -> Generator[None]:
    """Check the operation lock after the caller acquires the mutation prefixes."""
    held = _held_move_file.get()
    path = move_folder() / "move.lock"
    if held is None or held[0] != path or not os.path.samestat(path.stat(), os.fstat(held[1])):
        raise WorktreeMoveLockHeld(path)
    yield


def _move_source(path: Path) -> Path:
    path = path.expanduser().absolute()
    return path.parent.resolve() / path.name


def _unfinished_move_at(path: Path) -> bool:
    for file in move_folder().glob("*.json"):
        journal = read_move(file)
        if journal.stage is not MoveStage.FINISHED and journal.move.new == path:
            return True
    return False


def _move_destination(repo: str, unit: str, short_name: str) -> Path:
    destination = build_folders.worktree_path(repo, unit, short_name)
    for parent in (destination.parent, destination.parent.parent):
        if parent.is_symlink():
            raise ValueError(f"{parent}: a worktree parent must be a real folder")
    return destination.parent.resolve() / destination.name


_LEGACY_SCRATCH = Path("claude/scratch")


def _scratch_root() -> Path:
    return build_folders.build_root().resolve() / _LEGACY_SCRATCH


def _legacy_claude_present() -> bool:
    return _scratch_root().exists()


def _check_move_lock(checkout: git_files.Checkout) -> None:
    if checkout.git_dir != checkout.common_dir:
        _check_linked_move_lock(checkout.git_dir)


def _check_linked_move_lock(entry: Path) -> None:
    """Refuse a Git worktree lock that names no staff row."""
    lock = entry / "locked"
    try:
        reason = lock.read_text().strip()
    except FileNotFoundError:
        return
    if not reason.startswith("staff:"):
        raise ValueError(f"kept: {lock} held")


def _check_linked_move(old: Path, new: Path, git_entry: Path, *, timeout: float | None = None) -> None:
    """Make the checks of `git worktree move` before the checked rename of a linked checkout."""
    if git_files.at(old).git_dir != git_entry:
        raise ValueError(f"{old}: the Git worktree entry changed")
    _check_linked_move_lock(git_entry)
    if not git_files.registration_names(git_entry, old):
        raise ValueError(f"{old}: Git does not register this linked worktree")
    if any(git_files.registration_names(entry, new) for entry in git_entry.parent.iterdir()):
        raise FileExistsError(f"{new}: Git already registers the move destination")
    modes = git(old, "ls-files", "--format=%(objectmode)", timeout=timeout).stdout.split()
    if (git_entry / "modules").is_dir() or "160000" in modes:
        raise ValueError(f"{old}: cannot move a worktree that contains submodules")


def _linked_checkout_complete(git_entry: Path, checkout: Path) -> bool:
    """Check that the Git entry and the checkout point to each other."""
    try:
        return git_files.registration_names(git_entry, checkout) and git_files.at(checkout).git_dir == git_entry
    except git_files.GitFilesError:
        return False


def _repair_linked_checkout(git_entry: Path, checkout: Path, *, timeout: float | None = None) -> None:
    """Point Git to the checkout. Start from the saved Git entry because the checkout pointer can be relative.

    The exit code of Git also covers other worktrees, so only this checkout decides the result.
    """
    if _linked_checkout_complete(git_entry, checkout):
        return
    result = git(git_entry, "worktree", "repair", str(checkout), check=False, timeout=timeout)
    if not _linked_checkout_complete(git_entry, checkout):
        raise Refused(1, f"{checkout}: Git did not repair this linked worktree: {failure_detail(result)}")


def relocate_linked_checkout(old: Path, new: Path, identity: FolderIdentity, *, timeout: float) -> None:
    """Move the checked linked checkout without a move journal. The timeout limits each Git command."""
    git_entry = git_files.at(old).git_dir
    _check_linked_move(old, new, git_entry, timeout=timeout)
    new.parent.mkdir(parents=True, exist_ok=True)
    try:
        _rename_copy_directory(old, new, identity)
        _repair_linked_checkout(git_entry, new, timeout=timeout)
    except BaseException as error:
        if identity.matches(new):
            try:
                _rename_copy_directory(new, old, identity)
                _repair_linked_checkout(git_entry, old, timeout=timeout)
            except Exception as failure:
                folder, other = (old, new) if identity.matches(old) else (new, old)
                raise Refused(1, f"{error}; the checkout is at {folder}, but its Git registration is wrong. "
                              + f"Run the same move again to repair it. {other} must be absent: {failure}") from error
        raise


def repair_interrupted_move(old: Path, new: Path, lock_reason: str, *, timeout: float) -> None:
    """Point Git to the linked checkout of a move that stopped before its Git repair.

    The Git lock proves that a checkout at the new path belongs to the caller's move.
    """
    moved = git_files.moved_checkout(old, new)
    if moved is None:
        return
    lock = moved.registration / "locked"
    if moved.folder == new.resolve() and (not lock.is_file() or lock.read_text().strip() != lock_reason):
        return
    _repair_linked_checkout(moved.registration, moved.folder, timeout=timeout)


def _worktree_copy_required(source: Path, destination: Path) -> bool:
    """Check the mounts of the source and the nearest existing destination parent."""
    from scripts.lib.session_move import mount_identity

    ancestor = next(folder for folder in destination.parents if folder.is_dir())
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as directories:
        old = os.open(source, flags)
        _ = directories.callback(os.close, old)
        new = os.open(ancestor, flags)
        _ = directories.callback(os.close, new)
        return os.fstat(old).st_dev != os.fstat(new).st_dev or mount_identity(old) != mount_identity(new)


def _open_move(move: WorktreeMove, *, clone_members: tuple[Path, ...] = (), require_branch: bool = False,
               names: ExitStack | None = None,
               existing: worktree_links.ExistingProjectFolder = worktree_links.ExistingProjectFolder.REFUSE) -> MoveJournal:
    journal = _plan_move(move, clone_members=clone_members, require_branch=require_branch, existing=existing)
    hold = build_folders.hold_publication_names(move_journal_names(journal), extend=True)
    with ExitStack() as local:
        _ = (local if names is None else names).enter_context(hold)
        write_move(journal)
    return journal


def _plan_move(move: WorktreeMove, *, clone_members: tuple[Path, ...], require_branch: bool = False,
               existing: worktree_links.ExistingProjectFolder = worktree_links.ExistingProjectFolder.REFUSE) -> MoveJournal:
    if move.new == move.old or move.new.is_relative_to(move.old) or move.old.is_relative_to(move.new):
        raise ValueError(f"{move.old}: invalid move destination {move.new}")
    if os.path.lexists(move.new):
        raise FileExistsError(f"{move.new}: worktree destination already exists")
    _ = worktree_links.transcript_moves(move.old, move.new, existing=existing)
    before = FolderIdentity.read(move.old)
    entry = git_files.at(move.old)
    _check_move_lock(entry)
    copy_tag = uuid4().hex if _worktree_copy_required(move.old, move.new) else ""
    return MoveJournal(move, before, before, copy_tag,
                       entry.git_dir if entry.git_dir != entry.common_dir else Path(".git"), clone_members,
                       require_branch=require_branch)


type MoveNameLease = build_folders.HeldFolderRemovalLease | build_folders.UnreservedRemovalFolder
type RenameGuard = Callable[[Path, MoveJournal, MoveNameLease], AbstractContextManager[Callable[[], None]]]
type RelocatedNames = Callable[[MoveJournal], None]

UNRESERVED_MOVE_NAME = build_folders.UnreservedRemovalFolder()


@contextmanager
def _check_direct_rename(path: Path) -> Generator[Callable[[], None]]:
    yield lambda: build_folders.require_no_fixed_build_folders(path)


def _source_signature(source: Path) -> dict[Path, tuple[int, int, int]]:
    """Read the size and change times of each entry without following links."""
    def unreadable(error: OSError) -> None:
        raise error

    paths = (Path(top) / name for top, folders, files in os.walk(source, onerror=unreadable)
             for name in (*folders, *files))
    signature: dict[Path, tuple[int, int, int]] = {}
    try:
        for path in chain((source,), paths):
            status = path.lstat()
            signature[path] = (status.st_size, status.st_mtime_ns, status.st_ctime_ns)
    except OSError as error:
        raise MigrationInUse(f"source signature unavailable: {error}") from error
    return signature


def _discard_changed_stage(journal: MoveJournal) -> None:
    stage = journal.staging
    try:
        status = stage.lstat()
        if not stat.S_ISDIR(status.st_mode) or journal.destination != FolderIdentity(status.st_dev, status.st_ino):
            raise ValueError("the stage identity changed")
        if not build_folders.remove_build_folder(stage, wait=False, expected=status):
            report_retained_folder(stage, "cannot discard the stage after the source changed")
    except (OSError, ValueError):
        report_retained_folder(stage, "cannot discard the stage after the source changed")


def _is_real_target(target: Path) -> bool:
    return not target.is_symlink() and target.is_dir()


def _tracked_target_paths(checkout: Path) -> frozenset[Path]:
    result = subprocess.run(["git", "-C", str(checkout), "ls-files", "-z", "--", "target"],
                            capture_output=True, check=True)
    return frozenset(Path(os.fsdecode(name)) for name in result.stdout.split(b"\0") if name)


def _copy_worktree_source(source: Path, stage: Path) -> FolderIdentity:
    """Make the stage, copy the checkout into it, and return its identity."""
    source = source.absolute()
    with ExitStack() as held:
        with build_folders.authorized_removal_parent(stage, root=stage.parent) as parent:
            os.mkdir(stage.name, 0o700, dir_fd=parent.directory)
            made = held.enter_context(parent.open_child(stage.name, parent.check_entry(stage.name)))
        _copy_checkout_into(source, stage, made.directory)
        status = os.fstat(made.directory)
        return FolderIdentity(status.st_dev, status.st_ino)


def _copy_checkout_into(source: Path, stage: Path, directory: int) -> None:
    """Copy into the open stage and leave untracked Cargo artifacts at the source.

    Each copy writes to "." with the open stage as its working folder. rsync refuses a /proc path as destination.
    On the Mac, the working folder of this process changes. The callers of a move run no other thread.
    """
    if not _is_real_target(source / "target"):
        if sys.platform == "linux":
            with build_folders.child_publication_descriptors((source, stage)) as descriptors:
                _ = subprocess.run(["cp", "-a", "--reflink=auto", "--", f"{source}/.", "."],
                                   check=True, cwd=git_files.descriptor_path(directory), pass_fds=descriptors)
        else:
            with chdir(directory):
                _ = shutil.copytree(source, ".", symlinks=True, dirs_exist_ok=True)
        return

    tracked = _tracked_target_paths(source)
    entries = tracked.union(parent for path in tracked for parent in path.parents if parent != Path("."))
    if sys.platform == "linux":
        def include_pattern(entry: Path) -> bytes:
            name = entry.as_posix()
            if any(character in name for character in "*?["):
                name = re.sub(r"([\\*?\[])", r"\\\1", name)
            return b"/" + os.fsencode(name) + b"\0"

        includes = b"".join(map(include_pattern, entries))
        with build_folders.child_publication_descriptors((source, stage)) as descriptors:
            _ = subprocess.run(["rsync", "-aHAXS", "--from0", "--include-from=-", "--exclude=/target/***", "--",
                                f"{source}/", "."], input=includes, check=True,
                               cwd=git_files.descriptor_path(directory), pass_fds=descriptors)
        return

    def ignore(folder: str, names: list[str]) -> set[str]:
        relative = Path(folder).relative_to(source)
        return {name for name in names if (entry := relative / name).is_relative_to("target") and entry not in entries}

    with chdir(directory):
        _ = shutil.copytree(source, ".", symlinks=True, ignore=ignore, dirs_exist_ok=True)


def _rename_copy_directory(source: Path, destination: Path, identity: FolderIdentity) -> None:
    try:
        build_folders.rename_checked(source, destination, (identity.device, identity.inode))
    except (OSError, ValueError) as error:
        if identity.matches(destination):
            # The rename is complete. The caller continues, because a stop here leaves Git with the former path.
            return
        if isinstance(error, FileExistsError):
            raise FileExistsError(f"{destination}: worktree destination already exists") from None
        if not isinstance(error, OSError) or error.errno != errno.EXDEV:
            raise
        # A mount can appear after the mount check. A managed move keeps its plan, so a rerun copies the folder.
        raise Refused(1, f"{source} -> {destination}: {error.strerror}") from error


def _copy_across_filesystems(journal: MoveJournal, protect: RenameGuard, source_lease: MoveNameLease,
                             names: ExitStack, *, retry_tag: str = "") -> MoveJournal:
    save_plan = not journal.copy_tag
    if save_plan:
        journal = replace(journal, copy_tag=retry_tag or uuid4().hex)
    _ = names.enter_context(build_folders.hold_publication_names(
        build_folders.path_change_names((journal.backup, journal.staging)), extend=True))
    if save_plan:
        write_move(journal)
    old, new = journal.move.old, journal.move.new
    stage = journal.staging
    published = os.path.lexists(new)
    source_present = journal.source.matches(old)
    if not source_present and not journal.source.matches(journal.backup):
        raise ValueError(f"{old}: source identity changed during the move")
    if published and not journal.destination.matches(new):
        raise FileExistsError(f"{new}: worktree destination already exists")
    if source_present:
        entry = git_files.at(old)
        _check_move_lock(entry)
        if entry.git_dir != (old / ".git" if journal.git_entry == Path(".git") else journal.git_entry):
            raise ValueError(f"{old}: the Git worktree entry changed")
        if published:
            # An older journal can publish the copy before renaming the source.
            if os.path.lexists(stage):
                raise ValueError(f"{new}: cannot verify the prior move destination")
            with protect(new, journal, source_lease) as final_check:
                final_check()
                if not journal.destination.matches(new):
                    raise ValueError(f"{new}: cannot verify the prior move destination")
                _rename_copy_directory(new, stage, journal.destination)
            published = False
        if os.path.lexists(stage):
            if journal.destination == journal.source or not journal.destination.matches(stage):
                reason = "a prior move left an unverified stage"
            else:
                reason = "the prior stage can differ from the current source"
            report_retained_folder(stage, reason)
            if retry_tag and journal.copy_tag == retry_tag:
                raise MigrationPlanChanged(f"{stage}: the reserved stage became occupied")
            journal = replace(journal, destination=journal.source, copy_tag=retry_tag or uuid4().hex)
            _ = names.enter_context(build_folders.hold_publication_names(
                build_folders.path_change_names((journal.backup, journal.staging)), extend=True))
            write_move(journal)
            stage = journal.staging
        with protect(old, journal, source_lease) as final_check:
            final_check()
            original = _source_signature(old)
            journal = replace(journal, destination=_copy_worktree_source(old, stage))
            write_move(journal)
            if os.path.lexists(journal.backup):
                raise FileExistsError(f"{journal.backup}: move backup already exists")
            try:
                final_check()
            finally:
                try:
                    unchanged = _source_signature(old) == original
                except MigrationInUse:
                    unchanged = False
                if not unchanged:
                    _discard_changed_stage(journal)
                    raise MigrationInUse("changed during copy") from None
            if not journal.destination.matches(stage):
                raise MigrationInUse("cannot verify the staged copy")
            _check_planned_clone_members(journal)
            if os.path.lexists(new):
                raise FileExistsError(f"{new}: worktree destination already exists")
            _rename_copy_directory(old, journal.backup, journal.source)
    prepared = new if published else stage
    if not journal.destination.matches(prepared):
        raise ValueError(f"{prepared}: prepared worktree identity changed")
    if not published:
        _rename_copy_directory(stage, new, journal.destination)
    return journal


def _relocated_clone_member(move: WorktreeMove, member: Path) -> Path:
    if member.is_relative_to(move.old):
        return move.new / member.relative_to(move.old)
    return member


def _check_former_worktree_path(old: Path, new: Path) -> None:
    if old.is_symlink():
        if old.resolve() != new:
            raise ValueError(f"{old}: the former path does not point to {new}")
    elif os.path.lexists(old):
        raise FileExistsError(f"{old}: the former worktree path is occupied")


def _publish_move_source(journal: MoveJournal, protect: RenameGuard, source_lease: MoveNameLease,
                          cleanup_names: RelocatedNames, names: ExitStack, *, retry_tag: str = "") -> MoveJournal:
    old, new = journal.move.old, journal.move.new
    new.parent.mkdir(parents=True, exist_ok=True)
    destination_exists = os.path.lexists(new)
    copy_required = bool(journal.copy_tag)
    if not copy_required and not destination_exists:
        if not journal.source.matches(old):
            raise ValueError(f"{old}: source identity changed during the move")
        copy_required = _worktree_copy_required(old, new)
    with ExitStack() as relocation:
        if copy_required:
            journal = _copy_across_filesystems(journal, protect, source_lease, names, retry_tag=retry_tag)
        elif not destination_exists:
            final_check = relocation.enter_context(protect(old, journal, source_lease))
            final_check()
            if journal.git_entry == Path(".git"):
                _check_planned_clone_members(journal)
            else:
                _check_linked_move(old, new, journal.git_entry)
            _rename_copy_directory(old, new, journal.source)
        if not journal.destination.matches(new):
            raise ValueError(f"{new}: destination identity changed during the move")
        members = tuple(_relocated_clone_member(journal.move, member) for member in journal.clone_members)
        if journal.git_entry != Path(".git"):
            _repair_linked_checkout(journal.git_entry, new)
        else:
            result = git(new, "worktree", "repair", *map(str, members), check=False)
            for member in members:
                if not any(_linked_checkout_complete(entry, member) for entry in (new / ".git/worktrees").iterdir()):
                    raise ValueError(f"{member}: Git still points to the old clone store: {failure_detail(result)}")
        _check_former_worktree_path(old, new)
        cleanup_names(journal)
    return journal


def _update_worktree_staff(old: Path, new: Path) -> str:
    from scripts.agents.remote import local_machine
    from scripts.production import staff

    machine = local_machine()
    owner = ""
    for row in staff_record().rows:
        current = row.worktree
        if not isinstance(current, (staff.PresentWorktree, staff.RemovedWorktree)) or current.machine != machine:
            continue
        if _move_source(current.path) == old:
            _ = staff.set_worktree(row.id, replace(current, path=new), expected=current)
        elif current.path != new:
            continue
        owner = str(row.id)
    return owner


def _relocate_worktree_records(journal: MoveJournal) -> WorktreeRecord:
    move = journal.move
    repo = main_checkout(move.new)
    at_destination = checkout_record(move.new)
    previous = checkout_record(move.old)
    if previous is not None:
        record = replace(previous, path=str(move.new), repo=str(repo), layout=UnassignedOutput())
    elif at_destination is not None:
        record = replace(at_destination, repo=str(repo))
    else:
        head = git_files.head(git_files.at(move.new))
        branch = head.name if isinstance(head, git_files.OnBranch) else ""
        record = new_record(move.new, branch, repo, git(move.new, "rev-parse", "HEAD").stdout.strip(),
                            _update_worktree_staff(move.old, move.new), "")
    if journal.require_branch:
        record = replace(record, branch=_required_branch(git_files.at(move.new)))
    if record != at_destination:
        write_record(record)
    for member in journal.clone_members:
        relocated = _relocated_clone_member(move, member)
        recorded = checkout_record(member) or checkout_record(relocated)
        if recorded is None:
            continue
        write_record(replace(recorded, repo=str(repo), path=str(relocated)))
        if member != relocated:
            record_file(member).unlink(missing_ok=True)
    record_file(move.old).unlink(missing_ok=True)
    return record


def _finish_worktree_move(journal: MoveJournal, transcripts: worktree_links.TranscriptMoves, *, protect: RenameGuard,
                          source_lease: MoveNameLease = UNRESERVED_MOVE_NAME,
                          cleanup_names: RelocatedNames = lambda _: None, retry_tag: str = "",
                          saved_target: Path | None = None) -> MoveJournal:
    with build_folders.hold_publication_names(move_journal_names(journal), extend=True), ExitStack() as names:
        return _finish_held_worktree_move(journal, transcripts, names, protect=protect, source_lease=source_lease,
                                          cleanup_names=cleanup_names, retry_tag=retry_tag, saved_target=saved_target)


def move_journal_names(journal: MoveJournal) -> tuple[build_folders.PublicationName, ...]:
    """Include the checkout, its outputs and any saved copy names."""
    move = journal.move
    layout = output_record(move.repo, move.unit, move.short_name) if move.output is MoveOutput.LIVE_UNIT else UnassignedOutput()
    stages = (journal.staging, journal.backup) if journal.copy_tag else ()
    git_entry = (journal.git_entry,) if journal.git_entry != Path(".git") else ()
    return (*checkout_publication_names(move.old, UnassignedOutput()), *checkout_publication_names(move.new, layout),
            *build_folders.path_change_names((move.old, move.new, *journal.clone_members, *stages, *git_entry)))


def _finish_held_worktree_move(journal: MoveJournal, transcripts: worktree_links.TranscriptMoves, names: ExitStack, *,
                               protect: RenameGuard, source_lease: MoveNameLease,
                               cleanup_names: RelocatedNames, retry_tag: str = "",
                               saved_target: Path | None = None) -> MoveJournal:
    move = journal.move
    if journal.stage is not MoveStage.PLANNED:
        _check_former_worktree_path(move.old, move.new)
    if journal.stage is MoveStage.FINISHED:
        return journal
    transcripts.require_idle()
    if journal.stage is MoveStage.PLANNED:
        journal = _publish_move_source(journal, protect, source_lease, cleanup_names, names, retry_tag=retry_tag)
    elif journal.destination.matches(move.new):
        cleanup_names(journal)
    else:
        raise ValueError(f"{move.new}: destination identity changed during the move")
    with transcripts.renaming():
        if journal.stage is MoveStage.PLANNED:
            _ = _update_worktree_staff(move.old, move.new)
        # An older journal can record the relocation before it moves the checkout record.
        record = _relocate_worktree_records(journal)
        if journal.stage is MoveStage.PLANNED:
            journal = _advance_move(journal, MoveStage.RELOCATED)
        return _finish_move_output(journal, record, saved_target=saved_target)


def _advance_move(journal: MoveJournal, stage: MoveStage) -> MoveJournal:
    updated = replace(journal, stage=stage)
    write_move(updated)
    return updated


def write_move(journal: MoveJournal) -> None:
    """Retain output retirement evidence when the journal advances."""
    if journal.stage is not MoveStage.PLANNED:
        path = move_file(journal.source_key)
        try:
            fields = cast(dict[str, object], json.loads(path.read_text()))
        except FileNotFoundError:
            pass
        else:
            if "output_retirement" in fields:
                if replace(read_move(path), stage=journal.stage) != journal:
                    raise ValueError(f"{path}: the move journal changed before the stage update")
                fields["stage"] = journal.stage.value
                write_text_atomic(path, json.dumps(fields, indent=2) + "\n")
                return
    _write_move(journal)


def _finish_move_output(journal: MoveJournal, record: WorktreeRecord, *, saved_target: Path | None = None) -> MoveJournal:
    move = journal.move
    retained_copy = bool(journal.copy_tag) and journal.source.matches(journal.backup)
    if retained_copy:
        report_retained_folder(journal.backup, "the worktree moved to a new filesystem")
    if move.output is MoveOutput.LIVE_UNIT and move.repo == "claude" and _legacy_claude_present():
        print(f"defer output {move.new}: archive the old build root first")
        return journal

    backup_target = journal.backup / "target"
    target = move.new / "target"
    has_backup_target = retained_copy and _is_real_target(backup_target)
    tracked_target = bool(_tracked_target_paths(move.new))
    layout: RecordedWorktreeOutput | UnassignedOutput = UnassignedOutput()
    if tracked_target:
        if has_backup_target:
            report_retained_folder(backup_target, _EARLIER_CARGO_TARGET)
        if os.path.lexists(target):
            report_retained_folder(target, "Git tracks the checkout's target")
    elif move.output is MoveOutput.LIVE_UNIT:
        layout = output_record(move.repo, move.unit, move.short_name)
        output = checked_output(layout)
        if has_backup_target and not os.path.lexists(target):
            _link_with_previous_target(move.new, output, backup_target)
        else:
            ensure_target_link(move.new, output, saved_target=saved_target)
    else:
        if has_backup_target:
            report_retained_folder(backup_target, _EARLIER_CARGO_TARGET)
        if target.is_symlink():
            git_exclude.require_untracked(move.new, "target")
            target.unlink()
    if record.layout != layout:
        write_record(replace(record, layout=layout))
    return _advance_move(journal, MoveStage.FINISHED)


class MoveRepository(Enum):
    FROM_ORIGIN = "read the checkout's repository word"


def _former_move_output(move: WorktreeMove) -> Path | UnassignedOutput:
    record = checkout_record(move.old)
    if record is not None and isinstance(record.layout, RecordedWorktreeOutput):
        layout = record.layout
        output = build_folders.output_path(move.repo, layout.unit, layout.short_name)
        if layout.output != output:
            raise ValueError(f"{layout.output}: invalid former worktree output in the record")
        return output
    names = _worktree_path_names(move.old, copy_record.worktree_root())
    if isinstance(names, WorktreePathNames) and names.repo == move.repo:
        try:
            return build_folders.output_path(names.repo, names.unit, names.short_name)
        except build_folders.InvalidFolderForm:
            pass
    return UnassignedOutput()


def _move_old_output(lease: build_folders.HeldFolderRemovalLease,
                     expected: dict[str, build_folders.SidecarIdentity], journal: MoveJournal, output: Path) -> None:
    from scripts.lib.session_move import rename_exclusive

    old = lease.folder
    if expected != lease.idle_sidecars():
        raise ValueError(f"{old}: the build folder lock is held. Rerun when idle")
    record_path = move_file(journal.source_key)
    fields = cast(dict[str, object], json.loads(record_path.read_text()))
    value = fields.get("output_retirement")
    saved = cast(list[object], value) if isinstance(value, list) else []
    occupied = os.path.lexists(old)
    if saved == [str(old), "empty"]:
        if occupied:
            report_retained_folder(old, "the move journal cannot verify the current output")
        return
    if len(saved) == 4 and saved[:2] == [str(old), str(output)]:
        device, inode = saved[2:]
        if type(device) is not int or type(inode) is not int:
            raise ValueError(f"{record_path}: invalid moved output")
        identity = FolderIdentity(device, inode)
        if not identity.matches(old) or os.path.lexists(output):
            with build_folders.hold_move_name(output, build_folders.build_root()) as destination:
                if not isinstance(destination, build_folders.HeldFolderRemovalLease):
                    raise ValueError(f"{output}: the output from the move journal is missing")
                _check_moved_output(destination, identity)
            if occupied:
                report_retained_folder(old, "the move journal cannot verify the current output")
            return
    if not occupied:
        if not lease.created or len(expected) > 1:
            report_retained_folder(old, "the move journal cannot verify the old output sidecars")
        return

    def record_retirement(evidence: list[str | int]) -> None:
        fields["output_retirement"] = evidence
        write_text_atomic(record_path, json.dumps(fields, indent=2) + "\n")

    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(old.name, flags, dir_fd=lease.directory)
        try:
            if not os.listdir(descriptor):
                record_retirement([str(old), "empty"])
                if not os.path.samestat(os.fstat(descriptor),
                                        os.stat(old.name, dir_fd=lease.directory, follow_symlinks=False)):
                    raise ValueError(f"{old}: the old output changed")
                os.rmdir(old.name, dir_fd=lease.directory)
                lease.release_moved_sidecars(expected)
                return
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        raise ValueError(f"{old}: the old output changed") from None
    except OSError as error:
        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY, errno.ENOTDIR):
            raise
        if error.errno in (errno.EBUSY, errno.ENOTDIR):
            report_retained_folder(old, "the move could not take the old build folder")
            return
    target = journal.move.new / "target"
    if (_target_matches(target, old) and not _tracked_target_paths(journal.move.new)
            and not (journal.move.repo == "claude" and _legacy_claude_present())
            and not os.path.lexists(output) and build_folders.may_remove_folder_tree(old)):
        with (build_folders.folder_removal_lease(output, root=build_folders.build_root(), create=True,
                                                 wait=False, transient_lock=True) as destination,
              ExitStack() as children):
            if not isinstance(destination, build_folders.HeldFolderRemovalLease):
                raise ValueError(f"{output}: the build folder lock is held. Rerun when idle")
            _ = destination.idle_sidecars()
            rules = build_folders.FixedFolderRemovalRules.read()
            layout = build_folders.FixedFolderRemovalLayout.from_open_parent(old, lease.directory, rules)
            if build_folders.hold_child_leases_at(old, lease.directory, children, layout, wait=False) is not None:
                raise ValueError(f"{old}: a child build folder prevents the move")
            identity = os.stat(old.name, dir_fd=lease.directory, follow_symlinks=False)
            record_retirement([str(old), str(output), identity.st_dev, identity.st_ino])
            try:
                rename_exclusive(lease.directory, old.name, destination.directory, output.name)
            except OSError as error:
                if error.errno not in (errno.EXDEV, errno.EEXIST, errno.ENOTEMPTY, errno.EBUSY):
                    raise
            else:
                _check_moved_output(destination, FolderIdentity(identity.st_dev, identity.st_ino))
                lease.release_moved_sidecars(expected)
                return
    report_retained_folder(old, "the move could not take the old build folder")


def _finish_managed_move(journal: MoveJournal, transcripts: worktree_links.TranscriptMoves, *,
                         protect: RenameGuard, retry_tag: str = "",
                         saved_target: Path | None = None) -> MoveJournal:
    if journal.stage is MoveStage.FINISHED:
        return _finish_worktree_move(journal, transcripts, protect=protect)
    move = journal.move
    with (build_folders.hold_publication_names(
              (*move_journal_names(journal), *transcripts.publication_names()), extend=True),
          ExitStack() as names):
        if worktree_links.transcript_moves(move.old, move.new) != transcripts:
            raise MigrationPlanChanged(f"{move.old}: the transcript paths changed before the source lease")
        source = (names.enter_context(build_folders.hold_move_name(move.old, Path(move.old.anchor)))
                  if journal.source.matches(move.old) else UNRESERVED_MOVE_NAME)
        source_sidecars = source.idle_sidecars() if isinstance(source, build_folders.HeldFolderRemovalLease) else {}
        old_output = _former_move_output(move)
        output = build_folders.output_path(move.repo, move.unit, move.short_name)
        root = build_folders.build_root()
        former = (names.enter_context(build_folders.hold_move_name(old_output, root))
                  if isinstance(old_output, Path) and old_output != output and old_output != move.old
                  else UNRESERVED_MOVE_NAME)
        old_sidecars = former.idle_sidecars() if isinstance(former, build_folders.HeldFolderRemovalLease) else {}

        def cleanup(relocated: MoveJournal) -> None:
            if isinstance(source, build_folders.HeldFolderRemovalLease) and not os.path.lexists(move.old):
                source.release_moved_sidecars(source_sidecars)
            if isinstance(former, build_folders.HeldFolderRemovalLease):
                _move_old_output(former, old_sidecars, relocated, output)

        return _finish_worktree_move(journal, transcripts, protect=protect, source_lease=source, cleanup_names=cleanup,
                                     retry_tag=retry_tag, saved_target=saved_target)


def move_worktree(old: Path, repo: str | MoveRepository, unit: str, short_name: str) -> Path:
    """Move a linked checkout and resume any interrupted publication."""
    old = _move_source(old)
    if _is_numbered_build_copy(old, build_folders.build_root().resolve()):
        raise ValueError(f"{old}: cannot move numbered build copy")
    saved = _existing_move(old)
    word = (saved.move.repo if saved is not None else build_folders.repo_word(main_checkout(old)))
    planned = _move_destination(word, unit, short_name)
    output = output_record(word, unit, short_name)
    def move_names() -> tuple[build_folders.PublicationName, ...]:
        return (*checkout_publication_names(old, UnassignedOutput()), *checkout_publication_names(planned, output),
                *build_folders.path_change_names((old, planned)))

    names = move_names()
    with build_folders.hold_publication_names(names, wait=True), move_lock(), ExitStack() as stages:
        current = move_names()
        if current != names:
            raise ValueError(f"{old}: the output changed during move lock acquisition")
        journal = _existing_move(old)
        if journal != saved:
            raise ValueError(f"{old}: the worktree move changed during publication lock acquisition")
        if journal is None:
            checkout = git_files.at(old)
            if checkout.git_dir == checkout.common_dir:
                raise ValueError(f"{old}: expected a linked Git worktree")
            _ = _required_branch(checkout)
            origin_repo = build_folders.repo_word(main_checkout(old))
            if origin_repo != word:
                raise ValueError(f"{old}: origin changed during publication lock acquisition")
            if isinstance(repo, str) and origin_repo != repo:
                raise ValueError(f"{old}: the repo word differs from origin")
            new = _move_destination(origin_repo, unit, short_name)
            move = WorktreeMove(old, new, origin_repo, unit, short_name, MoveOutput.LIVE_UNIT)
            journal = _open_move(move, require_branch=True, names=stages)
        else:
            request = journal.move
            repo = request.repo if isinstance(repo, MoveRepository) else repo
            new = _move_destination(repo, unit, short_name)
            if (request.new, request.repo, request.unit, request.short_name) != (new, repo, unit, short_name):
                raise ValueError(f"{old}: this request differs from the saved move")
            if journal.stage is MoveStage.FINISHED and not journal.destination.matches(new):
                raise ValueError(f"{new}: the recorded destination has changed")
            if journal.require_branch and journal.stage is MoveStage.PLANNED and journal.source.matches(old):
                _ = _required_branch(git_files.at(old))
        try:
            transcripts = (worktree_links.TranscriptMoves(()) if journal.stage is MoveStage.FINISHED
                           else worktree_links.transcript_moves(journal.move.old, journal.move.new))
            _ = _finish_managed_move(journal, transcripts, protect=_direct_move_guard)
        except (MigrationInUse, MigrationPlanChanged) as error:
            raise Refused(1, f"{old}: {error}") from error
    return new


@dataclass(frozen=True)
class OldWorktreeLink:
    old: Path
    new: Path
    sessions: tuple[worktree_links.SessionStart, ...]
    unreadable: tuple[str, ...]
    removed: bool


@dataclass(frozen=True)
class AllOldLinks:
    """Inspect every recorded old path."""


@dataclass(frozen=True)
class RestartedWorktrees:
    """Inspect old paths only for worktrees with a confirmed restart."""

    destinations: frozenset[Path]


ALL_OLD_LINKS = AllOldLinks()


def old_worktree_links(*, remove_unused: bool = False,
                       scope: AllOldLinks | RestartedWorktrees = ALL_OLD_LINKS) -> tuple[OldWorktreeLink, ...]:
    """List old links and remove only links with no possible live session user."""
    return _old_worktree_links(scope, remove_unused=remove_unused)


def _old_worktree_links(scope: AllOldLinks | RestartedWorktrees, *,
                        remove_unused: bool) -> tuple[OldWorktreeLink, ...]:
    journals = [read_move(path) for path in sorted(move_folder().glob("*.json"))]
    links = {journal.move.old: journal for journal in journals if journal.stage is not MoveStage.PLANNED
             and journal.move.old.is_symlink() and journal.move.old.readlink() == journal.move.new}
    destinations = {old: _moved_destination(old, journal) for old, journal in links.items()}
    selected = tuple(journal for old, journal in links.items()
                     if isinstance(scope, AllOldLinks) or destinations[old] in scope.destinations)
    if not selected:
        return ()
    evidence = worktree_links.live_session_starts()
    result: list[OldWorktreeLink] = []
    for journal in selected:
        move = journal.move
        dependent_paths = {move.old}
        while True:
            incoming = {old for old, entry in links.items() if entry.move.new in dependent_paths}
            if incoming <= dependent_paths:
                break
            dependent_paths.update(incoming)
        using = tuple(session for session in evidence.sessions if any(
            path.is_relative_to(old) for path in session.paths for old in dependent_paths))
        removed = False
        if (remove_unused and journal.stage is MoveStage.FINISHED and not using and not evidence.unreadable
                and destinations[move.old] is not None and dependent_paths == {move.old}):
            with suppress(build_folders.PublicationNameHeld):
                with build_folders.hold_path_changes((move.old, move.new)), move_lock():
                    current = [read_move(path) for path in sorted(move_folder().glob("*.json"))]
                    if (current == journals and _moved_destination(move.old, journal) is not None
                            and move.old.is_symlink() and move.old.readlink() == move.new):
                        move.old.unlink()
                        removed = True
        result.append(OldWorktreeLink(move.old, move.new, using, evidence.unreadable, removed))
    return tuple(result)


@dataclass(frozen=True)
class RegisteredTree:
    store: Path
    path: Path
    branch: str


def linked_trees(repo: Path) -> tuple[RegisteredTree, ...]:
    """Read each linked entry, including detached and missing worktrees."""
    sections = worktree_list(repo).split("\0\0")
    entries: list[RegisteredTree] = []
    for section in sections[1:]:
        fields = section.split("\0")
        if fields[0].startswith("worktree "):
            path = Path(fields[0].removeprefix("worktree "))
            branch = next((field.removeprefix("branch refs/heads/") for field in fields[1:]
                           if field.startswith("branch refs/heads/")), "")
            entries.append(RegisteredTree(repo, path, branch))
    return tuple(entries)


def _is_registered_worktree(path: Path, repository: Path) -> bool:
    return any(tree.path.resolve() == path for tree in linked_trees(repository))


@dataclass(frozen=True)
class StaffUnitName:
    name: str


@dataclass(frozen=True)
class NoStaffUnitOwner:
    """Staff and the worktree record name no owning unit."""


def _staff_unit_owner(snapshot: staff.StaffSnapshot, machine: str, path: Path,
                      record: WorktreeRecord | None) -> StaffUnitName | NoStaffUnitOwner:
    row = snapshot.unit_by_worktree(machine, path)
    if row is not None:
        return StaffUnitName(row.name)
    if record is not None and record.owner:
        owner = snapshot.by_member_reference(record.owner)
        if owner is None:
            owner = next((row for row in snapshot.rows if row.kind in ("unit", "producer")
                          and row.name == record.owner), None)
        elif owner.kind not in ("unit", "producer"):
            owner = snapshot.parent_of(owner)
        if owner is not None and owner.kind in ("unit", "producer"):
            return StaffUnitName(owner.name)
    return NoStaffUnitOwner()


@dataclass(frozen=True)
class UnrecognizedUnitName:
    entered: str


def _resolve_migration_unit(entered: str, staff_names: frozenset[str], *,
                            prefixes: frozenset[str]) -> StaffUnitName | UnrecognizedUnitName:
    if entered in staff_names:
        return StaffUnitName(entered)
    words = sorted(filter(None, prefixes), key=lambda name: (-len(name), name))
    name = entered
    while name not in staff_names:
        for word in words:
            match = re.match(rf"{re.escape(word)}[-/]", name, re.IGNORECASE)
            if match is not None:
                name = name[match.end():]
                break
        else:
            return UnrecognizedUnitName(entered)
    return StaffUnitName(name)


@dataclass(frozen=True)
class ListedWorktree:
    unit: StaffUnitName
    short_name: str


class MigrationScope(Enum):
    LISTED = "listed worktrees"
    ALL = "all worktrees"
    REPOSITORY = "one repository"


@dataclass(frozen=True)
class MigrationSelection:
    scope: MigrationScope
    listed: dict[Path, ListedWorktree]
    repo: str = ""
    members: frozenset[Path] = frozenset()

    def includes(self, path: Path) -> bool:
        match self.scope:
            case MigrationScope.ALL:
                return True
            case MigrationScope.LISTED:
                return path in self.listed
            case MigrationScope.REPOSITORY:
                return path in self.members

    def plans_main(self, repo: str) -> bool:
        return self.scope is MigrationScope.ALL or (self.scope is MigrationScope.REPOSITORY and repo == self.repo)

    def includes_journal(self, journal: MoveJournal) -> bool:
        return any(self.includes(path) for path in (journal.move.old, journal.move.new, journal.source_key))


def repository_selection(repo: str, listed: dict[Path, ListedWorktree],
                         folders: MigrationFolders) -> MigrationSelection:
    """Select the main checkout of one repository, its worktrees, its scratch clones, and its saved moves."""
    main = main_checkout_for_word(repo)
    members = {main, *(tree.path for tree in linked_trees(main))}
    for clone in _scratch_checkouts(folders.scratch):
        try:
            if _repository_names(clone, follow_local_origin=True).word == repo:
                members.update((clone, *(tree.path for tree in linked_trees(clone))))
        except (build_folders.InvalidFolderForm, Refused, git_files.GitFilesError, OSError, UnicodeError):
            continue
    for path in sorted(move_folder().glob("*.json")):
        journal = read_move(path)
        if journal.move.repo == repo:
            members.update((journal.move.old, journal.move.new, journal.source_key))
    return MigrationSelection(MigrationScope.REPOSITORY, listed, repo, frozenset(members))


def listed_worktrees(path: Path, folders: MigrationFolders, snapshot: staff.StaffSnapshot) -> dict[Path, ListedWorktree]:
    from scripts.agents.remote import local_machine

    machine = local_machine()
    staff_names = frozenset(row.name for row in snapshot.rows if row.kind == "unit")
    listed: dict[Path, ListedWorktree] = {}
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        fields = shlex.split(line, comments=True)
        if not fields:
            continue
        if len(fields) != 3:
            raise ValueError(f"{path}:{line_number}: expected a path, a unit, and a short name")
        old = _move_source(Path(fields[0]))
        if old in listed:
            raise ValueError(f"{path}:{line_number}: duplicate path {old}")
        if _is_numbered_build_copy(old, folders.build_root):
            raise ValueError(f"{path}:{line_number}: cannot migrate numbered build copy {old}")
        current = moved_launch_folder(old).resolve()
        saved = checkout_record(old) or checkout_record(current)
        owner = _staff_unit_owner(snapshot, machine, current, saved)
        unit = _resolve_migration_unit(fields[1], staff_names, prefixes=frozenset())
        if isinstance(unit, UnrecognizedUnitName):
            suggested = owner.name if isinstance(owner, StaffUnitName) else max(
                (name for name in staff_names if unit.entered.endswith((f"-{name}", f"/{name}"))),
                key=len, default="")
            action = f"use {suggested}" if suggested else "use the exact unit name from staff"
            raise ValueError(f"{path}:{line_number}: {unit.entered} is not a staff unit; {action}")
        if isinstance(owner, StaffUnitName) and unit != owner:
            raise ValueError(f"{path}:{line_number}: {old} belongs to staff unit {owner.name}; use {owner.name}")
        listed[old] = ListedWorktree(unit, fields[2])
    return listed


def _without_name(path_name: str, word: str) -> str:
    return re.sub(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", "", path_name, flags=re.IGNORECASE)


def _subject_unit(path: Path) -> str:
    subject = git(path, "log", "-1", "--format=%s", "--grep=^checkpoint(", "--grep=^shrink(", "HEAD").stdout
    match = re.match(r"^(?:checkpoint|shrink)\(([^)]+)\)", subject)
    return match[1] if match else ""


@dataclass(frozen=True)
class RepositoryNames:
    word: str
    origin: str


@dataclass(frozen=True)
class MigrationShortNames:
    machines: frozenset[str]
    productions: frozenset[str]
    checkouts: dict[str, set[str]]

    def unit_prefixes(self, repo: RepositoryNames) -> frozenset[str]:
        return self.machines | self.productions | {repo.word, repo.origin}

    def for_tree(self, tree: RegisteredTree, repo: RepositoryNames, unit: str) -> str:
        checkout_words = self.checkouts.get(repo.word, set()) | {repo.word, repo.origin}
        if tree.store != tree.path:
            checkout_words.add(tree.store.name)

        words = sorted(checkout_words | self.productions | self.machines | {unit},
                       key=lambda token: (-len(token), token))

        def remove_words(value: str) -> str:
            value = value.removeprefix("init/")
            for word in words:
                value = _without_name(value, word)
            return re.sub(r"[-_/]{2,}|/", "-", value).strip("-_.")

        name = remove_words(tree.path.name)
        if not name:
            return UNIT_WORKTREE_NAME
        if name.isdecimal():
            name = remove_words(tree.branch) or name
            if name.isdecimal():
                return "p" + name
        return name


@dataclass(frozen=True)
class ArchivedShowrunnerCheckout:
    name: str


class NoFlatOwner(Enum):
    NONE = "none"


@dataclass(frozen=True)
class FlatFixCommand:
    command: str


@dataclass(frozen=True)
class FlatFixUnavailable:
    reason: str


@dataclass(frozen=True)
class ShowrunnerMoveAdvice:
    owner: staff.StaffRow | NoFlatOwner
    fix: FlatFixCommand | FlatFixUnavailable


class ShowrunnerAlreadyPlaced(Enum):
    CHECKOUT = "showrunner checkout at its model path"


def _migration_names(trees: list[RegisteredTree], repos: dict[Path, RepositoryNames], mains: tuple[Path, ...],
                     snapshot: staff.StaffSnapshot, machine: str
                     ) -> tuple[MigrationShortNames, dict[Path, staff.StaffRow | ArchivedShowrunnerCheckout]]:
    from scripts.production import development_roles, production_doc, session_staff, staff

    machines = conf.read_or_repository("machines")
    aliases = machines.words("aliases")
    machine_words = {machine, *aliases, *(host for alias in aliases for host in machines.words(f"{alias}.hosts"))}
    # Tool-based UI was a Hana production before the current staff records.
    production_words = {"tool-based-ui"}
    checkout_words: dict[str, set[str]] = {}
    for root in mains:
        if (repo := repos.get(root)) is not None:
            checkout_words.setdefault(repo.word, set()).add(root.name)
    by_path = {tree.path: tree for tree in trees}
    showrunners: dict[Path, staff.StaffRow | ArchivedShowrunnerCheckout] = {}
    for row in snapshot.rows:
        if development_roles.base_kind(row.kind) != "showrunner":
            continue
        production_words.add(row.name)
        if not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
            continue
        if row.doc.machine != machine:
            continue
        doc = row.doc.path
        try:
            lines = doc.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            lines = []
        formerly = production_doc.optional_field(lines, "Formerly")
        if isinstance(formerly, production_doc.FieldPresent):
            name = production_doc.cell_value(formerly.text)
            if name:
                production_words.add(name)
        try:
            checkout = session_staff.showrunner_folder(doc)
        except production_doc.Refusal:
            continue
        showrunners[checkout] = row if isinstance(row.doc, staff.LiveDoc) else ArchivedShowrunnerCheckout(row.name)
        if (tree := by_path.get(checkout)) is not None:
            if (repo := repos.get(tree.store)) is not None:
                checkout_words.setdefault(repo.word, set()).add(tree.path.name)
            if tree.branch.startswith("init/"):
                production_words.add(tree.branch.split("/")[1])
    names = MigrationShortNames(frozenset(machine_words), frozenset(production_words), checkout_words)
    return names, showrunners


def _migration_maker_roots(scratch: Path, settings: conf.ConfigRead) -> tuple[Path, ...]:
    # The base setting names the former scratch root, even when the host uses the build drive.
    former_scratch = copy_record.FORMER_ROOT
    values = settings.settings
    if isinstance(values, dict) and (setting := values.get("roots.scratch")) is not None and setting.value:
        former_scratch = Path(setting.value).expanduser()
    user_roots = tuple(scratch.parents[1] / name for name in sorted(build_folders.USER_REMOVAL_ROOTS))
    roots = (Path("/tmp/claude/unit"), Path("/tmp/claude/delegate"), *user_roots,
             session_folder.configured_root().resolve(), Path.home() / ".local")
    former_scratch = former_scratch.resolve()
    return roots if former_scratch == scratch else (*roots, former_scratch)


@dataclass(frozen=True)
class MigrationFolders:
    build_root: Path
    maker_roots: tuple[Path, ...]

    @property
    def scratch(self) -> Path:
        return self.build_root / _LEGACY_SCRATCH

    @classmethod
    def configured(cls) -> MigrationFolders:
        settings = conf.read_or_repository("build_folders")
        root = build_folders.build_root(settings=settings).resolve()
        return cls(root, _migration_maker_roots(root / _LEGACY_SCRATCH, settings))


def _worktree_build_form(path: Path, build_root: Path) -> build_folders.ParsedFolder:
    # Numbered names in legacy scratch can name worktrees.
    if path.is_relative_to(build_root / _LEGACY_SCRATCH):
        return build_folders.OutsideFolderLayout()
    return build_folders.parse_resolved_form(path, build_root)


def _is_numbered_build_copy(path: Path, build_root: Path) -> bool:
    return (isinstance(_worktree_build_form(path, build_root), build_folders.BuildCopy)
            or isinstance(_worktree_build_form(path.resolve(), build_root), build_folders.BuildCopy))


_NUMBERED_BUILD_COPY = "a numbered build copy; the build folder model owns it"


def _migration_build_keep(path: Path, folders: MigrationFolders) -> str:
    try:
        try:
            resolved = path.resolve(strict=True)
        except FileNotFoundError:
            resolved = path.resolve()
    except (OSError, RuntimeError) as error:
        return f"cannot verify the checkout path ({error})"
    if folders.build_root.is_relative_to(resolved) or resolved.parent == folders.build_root:
        return "contains the build root or a build repository folder"
    form = _worktree_build_form(resolved, folders.build_root)
    if isinstance(form, build_folders.BuildCopy):
        return _NUMBERED_BUILD_COPY
    if isinstance(form, build_folders.CiOutput):
        return "a CI runner folder; the build folder model owns it"
    if isinstance(form, build_folders.MainOutput):
        return "a main output; the build folder model owns it"
    if resolved != folders.scratch and resolved.parent.parent == folders.build_root:
        try:
            _ = build_folders.unit_folder(resolved.parent.name, resolved.name, root=folders.build_root)
        except build_folders.InvalidFolderForm:
            pass
        else:
            return "a build unit folder; the build folder model owns it"
    try:
        build_folders.require_no_fixed_build_folders(resolved)
    except (OSError, ValueError) as error:
        return str(error)
    return ""


def _migration_path_keep(path: Path, folders: MigrationFolders) -> str:
    if reason := _migration_build_keep(path, folders):
        return reason
    scratch_root = folders.scratch
    home = Path.home()
    if any(parts == (".claude", "worktrees") for parts in zip(path.parts, path.parts[1:])):
        return "Claude Code owns this worktree"
    if path == home / "worktrees/nate_style-message-clarity":
        return "the user's worktree"
    if path == scratch_root / "sessionmove-bbf204":
        return "queue moves the session-folder checkout before the switch"
    if (any(path.is_relative_to(root) for root in folders.maker_roots)
            or (path.is_relative_to(scratch_root) and path != scratch_root
                and path.relative_to(scratch_root).parts[0].startswith("gate-"))
            or any(part.startswith("b44doc-") for part in path.parts)):
        return "the maker owns this worktree"
    return ""


@dataclass(frozen=True)
class PlannedWorktree:
    tree: RegisteredTree
    move: WorktreeMove
    source: str


@dataclass(frozen=True)
class MainOutputPlan:
    checkout: Path
    repo: str


@dataclass(frozen=True)
class WorktreeMigration:
    moves: tuple[PlannedWorktree, ...]
    missing: tuple[RegisteredTree, ...]
    main: tuple[MainOutputPlan, ...]
    clone_members: dict[Path, tuple[Path, ...]]
    skipped: dict[Path, str]
    # Moved checkouts whose target is a real folder or missing, so it still needs the link to the recorded output.
    moved: tuple[Path, ...] = ()
    # Other moved checkouts that have a folder with an earlier target.
    saved: tuple[Path, ...] = ()
    showrunners: dict[Path, ShowrunnerMoveAdvice] = field(default_factory=dict[Path, ShowrunnerMoveAdvice])
    unused: dict[Path, RegisteredTree] = field(default_factory=dict[Path, RegisteredTree])
    protected_showrunners: frozenset[Path] = frozenset()


@dataclass(frozen=True)
class MigrationJournalView:
    relocated: tuple[MoveJournal, ...]
    kept: dict[Path, str]
    closed: tuple[WorktreeMove, ...] = ()
    orphaned_links: frozenset[Path] = frozenset()


class MigrationLocationUnverified(ValueError):
    """The member has no verified current checkout path."""


@dataclass
class MigrationLocations:
    """Resolve the current directory behind a logical member path."""

    journals_by_destination: dict[Path, MoveJournal]

    def record_publication(self, journal: MoveJournal) -> None:
        self.journals_by_destination[journal.move.new] = journal

    def current(self, member: Path) -> Path:
        journal = self.journals_by_destination.get(member)
        if journal is None:
            status = member.lstat()
            if stat.S_ISLNK(status.st_mode):
                raise MigrationLocationUnverified("Git names a symbolic link")
            if not stat.S_ISDIR(status.st_mode):
                raise MigrationLocationUnverified("Git names a path that is not a directory")
            return member.resolve(strict=True)

        checkout = journal.move.new
        try:
            if (journal.stage is MoveStage.PLANNED and journal.copy_tag
                    and not os.path.lexists(checkout) and journal.source.matches(journal.backup)):
                checkout = journal.staging
            if journal.destination.matches(checkout):
                return checkout.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise MigrationLocationUnverified(f"cannot verify the saved checkout at {checkout} ({error})") from error
        raise MigrationLocationUnverified(f"cannot verify the saved checkout at {checkout}")


def _migration_linked_trees(repo: Path, repairs: dict[Path, MoveJournal]) -> tuple[RegisteredTree, ...]:
    trees = linked_trees(repo)
    if not repairs:
        return trees
    entries = git_files.at(repo).common_dir / "worktrees"
    paths = {old: journal.move.new for old, journal in repairs.items() if journal.git_entry.parent == entries}
    return tuple(replace(tree, path=paths[tree.path]) if tree.path in paths else tree for tree in trees)


def _migration_main_checkouts(home: Path) -> tuple[Path, ...]:
    """Find ~/.claude, each checkout under ~/rust, and each checkout that a main_checkout key names."""
    candidates = [home / ".claude", *configured_main_checkouts()]
    if (home / "rust").is_dir():
        candidates.extend((home / "rust").iterdir())
    return tuple(sorted({path.resolve() for path in candidates
                         if not path.is_symlink() and (path / ".git").is_dir()}))


def _repository_names(checkout: Path, *, follow_local_origin: bool) -> RepositoryNames:
    """Find the upstream repository when a scratch clone uses a local origin."""
    current = checkout
    visited: set[Path] = set()
    while current not in visited:
        visited.add(current)
        origin = git(current, "remote", "get-url", "origin", check=False).stdout.strip()
        local = (current / origin).resolve()
        if not follow_local_origin or not origin or not os.path.lexists(local / ".git"):
            word = build_folders.repo_word(current)
            origin_word = origin.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")
            return RepositoryNames(word, origin_word)
        current = main_checkout(local)
    raise build_folders.InvalidFolderForm(f"{checkout}: local Git origins form a loop")


_UNVERIFIED_SCRATCH = "no verified Git registration"
_ARCHIVED_SCRATCH = "no origin; moves with the build root to old-claude"


def _scratch_checkouts(scratch: Path) -> tuple[Path, ...]:
    if scratch.is_symlink():
        raise ValueError(f"{scratch}: expected a real scratch directory")
    if not scratch.is_dir():
        return ()
    return tuple(sorted(path for path in scratch.iterdir() if not path.is_symlink()
                        and not path.name.startswith(".worktree-move-") and os.path.lexists(path / ".git")))


def _live_migration_repos(units: list[staff.StaffRow], repos: dict[Path, RepositoryNames],
                          machine: str, relocated_repos: dict[Path, str]) -> dict[staff.StaffId, str]:
    from scripts.production import staff

    by_git_dir: dict[Path, str] = {}
    for path, repo in repos.items():
        try:
            by_git_dir[git_files.at(path).common_dir] = repo.word
        except git_files.GitFilesError:
            continue
    confirmed: dict[staff.StaffId, str] = {}
    for row in units:
        location = row.worktree
        if not isinstance(location, staff.PresentWorktree) or location.machine != machine:
            continue
        if relocated_repo := relocated_repos.get(location.path):
            confirmed[row.id] = relocated_repo
            continue
        try:
            checkout = git_files.at(location.path)
            repo_word = by_git_dir.get(checkout.common_dir)
            confirmed[row.id] = repo_word if repo_word is not None else build_folders.repo_word(checkout.toplevel)
        except (git_files.GitFilesError, build_folders.InvalidFolderForm):
            continue
    return confirmed


def _branch_worktree_names(tree: RegisteredTree, repo: RepositoryNames, short_names: MigrationShortNames,
                           homes: frozenset[Path]) -> WorktreePathNames | UnrecognizedUnitName:
    model = _worktree_path_names(tree.path, copy_record.worktree_root())
    if isinstance(model, WorktreePathNames) and model.repo == repo.word:
        if tree.branch == unit_rule_branch(model.unit, model.short_name, home=tree.path in homes):
            return model
    short_name = short_names.for_tree(tree, repo, "")
    suffix = f"-{short_name}"
    if tree.branch.endswith(suffix) and (unit := tree.branch.removesuffix(suffix)):
        inferred = WorktreePathNames(repo.word, unit, short_name)
        try:
            _ = inferred.checked_path()
        except build_folders.InvalidFolderForm:
            pass
        else:
            return inferred
    return UnrecognizedUnitName(tree.branch)


def _unused_occupied_worktree(tree: RegisteredTree, occupant: Path) -> bool:
    if tree.path == tree.store or not tree.branch or occupant.is_symlink():
        return False
    try:
        checkout = git_files.at(tree.path)
        occupied = git_files.at(occupant)
        if occupied.toplevel != occupant or occupied.common_dir != checkout.common_dir:
            return False
        occupied_head = git_files.head(occupied)
    except (git_files.GitFilesError, OSError):
        return False
    if not isinstance(occupied_head, git_files.OnBranch) or occupied_head.name == tree.branch:
        return False
    for ref in ("refs/remotes/origin/main", f"refs/heads/{occupied_head.name}"):
        if git(tree.path, "merge-base", "--is-ancestor", "HEAD", ref, check=False).returncode == 0:
            status = git(tree.path, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all",
                         "--ignore-submodules=none", check=False)
            return status.returncode == 0 and not status.stdout
    return False


class OccupiedNameAwaitsNate(Enum):
    NO_NAME = "the new name waits for nate"


def _free_short_name(_destination: Path) -> str | OccupiedNameAwaitsNate:
    return OccupiedNameAwaitsNate.NO_NAME


def plan_worktree_migration(selection: MigrationSelection, snapshot: staff.StaffSnapshot,
                            folders: MigrationFolders, journals: MigrationJournalView,
                            locations: MigrationLocations) -> WorktreeMigration:
    """Read Git, staff, and the supplied list without changing them."""
    from scripts.agents.remote import local_machine
    from scripts.production import staff

    listed = selection.listed
    machine = local_machine()
    scratch_root = folders.scratch
    mains = _migration_main_checkouts(Path.home())
    repairs = {journal.move.old: journal for journal in journals.relocated
               if journal.stage is MoveStage.PLANNED and journal.git_entry != Path(".git")}
    repaired_entries = {journal.move.new: journal for journal in repairs.values()}
    clones: dict[Path, tuple[RegisteredTree, ...]] = {}
    skipped = {path: _MAIN_STAYS for path in mains} | journals.kept
    trees: list[RegisteredTree] = []
    for path in _scratch_checkouts(scratch_root):
        reason = _migration_path_keep(path, folders)
        if reason:
            skipped[path] = reason
            continue
        try:
            if not (path / ".git").is_dir():
                continue
            entries = _migration_linked_trees(path, repairs)
            if (path.name == "crprof-8a8cbf" and not entries
                    and git(path, "config", "--get", "remote.origin.url", check=False).returncode == 1):
                skipped[path] = _ARCHIVED_SCRATCH
                continue
            clones[path] = entries
            branch = git_files.head(git_files.at(path))
        except (Refused, git_files.GitFilesError, OSError, UnicodeError) as error:
            skipped[path] = journals.kept.get(path, f"cannot read the clone's Git metadata ({error})")
            continue
        trees.append(RegisteredTree(path, path, branch.name if isinstance(branch, git_files.OnBranch) else ""))
    for main in mains:
        trees.extend(_migration_linked_trees(main, repairs))
    for entries in clones.values():
        trees.extend(entries)

    repos: dict[Path, RepositoryNames] = {}
    main_plans: list[MainOutputPlan] = []
    for repo in (*mains, *clones):
        try:
            names = _repository_names(repo, follow_local_origin=repo in clones)
        except (build_folders.InvalidFolderForm, Refused, git_files.GitFilesError, OSError, UnicodeError) as error:
            if repo in mains:
                if not isinstance(error, (build_folders.InvalidFolderForm, Refused)):
                    raise
                skipped[repo] = str(error)
            else:
                _ = skipped.setdefault(repo, f"cannot read the clone's origin ({error})")
            continue
        repos[repo] = names
        if repo in mains:
            primary = main_checkout_path(names.word)
            if not primary.is_symlink() and repo == primary.resolve():
                if selection.plans_main(names.word):
                    main_plans.append(MainOutputPlan(repo, names.word))
            else:
                skipped[repo] = f"keeps its current output; {primary} is the main checkout for {names.word}"

    for path in _scratch_checkouts(scratch_root):
        if path not in skipped and all(tree.path != path for tree in trees):
            skipped[path] = _UNVERIFIED_SCRATCH

    short_names, showrunners = _migration_names(trees, repos, mains, snapshot, machine)
    protected_showrunners = frozenset(showrunners)
    showrunner_moves: dict[Path, ShowrunnerMoveAdvice] = {}
    archived_sessions: worktree_links.SessionStarts | None = None
    missing: list[RegisteredTree] = []
    validated: list[RegisteredTree] = []
    for tree in trees:
        path = tree.path
        if not selection.includes(path) and (tree.store not in clones or not selection.includes(tree.store)):
            continue
        if (showrunner := showrunners.get(path)) is not None:
            if isinstance(showrunner, ArchivedShowrunnerCheckout) and archived_sessions is None:
                archived_sessions = worktree_links.live_session_starts()
            advice = _showrunner_move_advice(path, repos.get(tree.store), showrunner, archived_sessions)
            if isinstance(advice, ShowrunnerAlreadyPlaced):
                skipped[path] = _AT_DESTINATION
            else:
                showrunner_moves[path] = advice
                skipped[path] = (f"Nate's go required; {advice.fix.command}" if isinstance(advice.fix, FlatFixCommand)
                                 else advice.fix.reason)
            continue
        try:
            physical = locations.current(path)
        except FileNotFoundError:
            if reason := _migration_path_keep(path, folders):
                skipped[path] = reason
            else:
                missing.append(tree)
            continue
        except MigrationLocationUnverified as error:
            skipped[path] = str(error)
            continue
        except (OSError, RuntimeError) as error:
            skipped[path] = f"cannot read the checkout path ({error})"
            continue
        if reason := (
            _migration_path_keep(path, folders)
            or _migration_path_keep(physical, folders)
        ):
            skipped[path] = reason
        elif tree.store not in repos:
            _ = skipped.setdefault(path, "the repository has no usable origin name")
        else:
            repair = repaired_entries.get(path)
            clone_member = tree.store in clones and path != tree.store
            try:
                if repair is None or clone_member:
                    checkout = git_files.at(physical)
                    if clone_member:
                        _check_clone_member_store(checkout, git_files.at(tree.store).common_dir)
                    if repair is None:
                        _check_move_lock(checkout)
                if repair is not None:
                    _check_linked_move_lock(repair.git_entry)
            except (OSError, ValueError, MigrationPlanChanged) as error:
                skipped[path] = str(error)
            else:
                validated.append(tree)

    recovering = {journal.move.new for journal in journals.relocated if journal.stage is not MoveStage.FINISHED}
    placed_destinations = recovering.copy()
    finished_destinations: dict[Path, list[FolderIdentity]] = {}
    for journal in journals.relocated:
        path = journal.move.new
        if journal.stage is MoveStage.FINISHED and path not in placed_destinations:
            finished_destinations.setdefault(path, []).append(journal.destination)
    registered_paths = {tree.path for tree in trees}
    for path in registered_paths & finished_destinations.keys():
        try:
            _ = path.lstat()
            if any(identity.matches(path) for identity in finished_destinations[path]):
                placed_destinations.add(path)
            else:
                skipped[path] = "the finished move destination has changed"
        except FileNotFoundError:
            continue
        except OSError as error:
            skipped[path] = f"cannot verify the finished move destination ({error})"
    skipped.update((path, reason) for path, reason in journals.kept.items() if path not in protected_showrunners)
    stale = [tree for tree in missing if tree.path not in skipped]
    already_placed: set[Path] = set()
    candidates: list[RegisteredTree] = []
    for tree in validated:
        path = tree.path
        if path in skipped:
            continue
        if path in placed_destinations:
            already_placed.add(path)
            skipped[path] = _ALREADY_MOVED
        elif selection.includes(path):
            candidates.append(tree)

    units = [row for row in snapshot.rows if row.kind == "unit"]
    producers = {row.name for row in snapshot.rows if row.kind == "producer"}
    staff_names = frozenset(row.name for row in units) | producers
    relocated_repos = {path: journal.move.repo for journal in journals.relocated
                       if journal.stage is not MoveStage.FINISHED
                       for path in (journal.move.old, journal.move.new, journal.source_key)}
    live_repos = _live_migration_repos(units, repos, machine, relocated_repos)
    live_names = {row.name for row in units if isinstance(row.worktree, staff.PresentWorktree)}
    homes = frozenset(row.worktree.path for row in units
                      if isinstance(row.worktree, staff.PresentWorktree) and row.worktree.machine == machine)
    live = {(live_repos[row.id], row.name) for row in units if row.id in live_repos}
    retired = {row.name for row in units if isinstance(row.worktree, staff.RemovedWorktree)}
    known_by_repo: dict[str, dict[str, str]] = {repo.word: {} for repo in repos.values()}
    for row in units:
        parent = snapshot.parent_of(row)
        for repo, known in known_by_repo.items():
            if isinstance(row.worktree, staff.PresentWorktree) and live_repos.get(row.id) != repo:
                continue
            known[row.name] = row.name
            if parent is not None:
                _ = known.setdefault(f"{parent.name}-{row.name}", row.name)
    for tree in candidates:
        supplied = listed.get(tree.path)
        if supplied is not None:
            known_by_repo[repos[tree.store].word][supplied.unit.name] = supplied.unit.name
    unit_words = {repo: sorted(known, key=lambda word: (-len(word), word))
                  for repo, known in known_by_repo.items()}
    moves: list[PlannedWorktree] = []
    unused: dict[Path, RegisteredTree] = {}
    destinations: dict[Path, Path] = {}
    collisions: set[Path] = set()
    for tree in candidates:
        path, repo = tree.path, repos[tree.store]
        supplied = listed.get(path)
        if supplied is not None:
            resolved, source = supplied.unit, "list"
            short_name = supplied.short_name
        else:
            saved = checkout_record(path)
            owner = _staff_unit_owner(snapshot, machine, path, saved)
            model = _worktree_path_names(path, copy_record.worktree_root())
            word = next((name for name in unit_words[repo.word] if _without_name(path.name, name) != path.name), "")
            if isinstance(owner, StaffUnitName):
                name, source = owner.name, "staff row"
            elif isinstance(model, WorktreePathNames) and model.repo == repo.word and model.unit in producers:
                name, source = model.unit, "producer folder"
            elif word:
                name, source = known_by_repo[repo.word][word], "folder name"
            elif saved is not None and isinstance(saved.layout, RecordedWorktreeOutput):
                name, source = saved.layout.unit, "worktree record"
            else:
                name, source = "", ""
            prefixes = short_names.unit_prefixes(repo)
            resolved = _resolve_migration_unit(name, staff_names, prefixes=prefixes)
            if isinstance(resolved, UnrecognizedUnitName):
                try:
                    name = _subject_unit(path)
                except (Refused, git_files.GitFilesError, OSError, UnicodeError) as error:
                    if tree.store not in clones:
                        raise
                    skipped[path] = f"cannot read the Git commit subject ({error})"
                    continue
                resolved, source = _resolve_migration_unit(name, staff_names, prefixes=prefixes), "commit subject"
                if isinstance(resolved, StaffUnitName) and (
                    resolved.name.casefold() in (repo.word.casefold(), repo.origin.casefold())
                    or (resolved.name in live_names and (repo.word, resolved.name) not in live)
                ):
                    resolved = UnrecognizedUnitName(resolved.name)
            if isinstance(resolved, UnrecognizedUnitName):
                inferred = _branch_worktree_names(tree, repo, short_names, homes)
                if isinstance(inferred, UnrecognizedUnitName):
                    skipped[path] = "unit unknown"
                    continue
                resolved, short_name, source = StaffUnitName(inferred.unit), inferred.short_name, "branch name"
            elif source == "producer folder" and isinstance(model, WorktreePathNames):
                short_name = model.short_name
            else:
                short_name = short_names.for_tree(tree, repo, resolved.name)
        unit = resolved.name
        if not short_name:
            skipped[path] = "the short name is empty"
            continue
        try:
            new = _move_destination(repo.word, unit, short_name)
        except ValueError as error:
            skipped[path] = str(error)
            continue
        if new == path:
            skipped[path] = _AT_DESTINATION
            continue
        if os.path.lexists(new):
            if _unused_occupied_worktree(tree, new):
                unused[path] = tree
                continue
            proposed = _free_short_name(new)
            if isinstance(proposed, OccupiedNameAwaitsNate):
                skipped[path] = f"short name occupied at {new}; {proposed.value}"
                continue
            short_name = proposed
            new = _move_destination(repo.word, unit, short_name)
        prior = destinations.setdefault(new, path)
        if prior != path:
            collisions.add(new)
        live_output = (repo.word, unit) in live or (
            supplied is not None and unit not in retired and unit not in live_names)
        output = MoveOutput.LIVE_UNIT if live_output else MoveOutput.RETIRED_UNIT
        move = WorktreeMove(path, new, repo.word, unit, short_name, output)
        moves.append(PlannedWorktree(tree, move, source))

    selected = {plan.tree.path: plan for plan in moves if plan.move.new not in collisions}
    clone_members: dict[Path, tuple[Path, ...]] = {}
    for clone, members in clones.items():
        members = tuple(member for member in members if member not in stale)
        blocked = next((member.path for member in members
                        if member.path not in selected and member.path not in already_placed), None)
        if clone not in selected or blocked is not None:
            reason = f"{clone}: the clone and every linked worktree need move names"
            if blocked is not None and blocked in skipped:
                reason = f"{clone}: linked worktree {blocked} stays ({skipped[blocked]})"
            elif blocked is not None and blocked in unused:
                reason = f"{clone}: linked worktree {blocked} is unused and stays for removal with Nate's go"
            for path in (clone, *(member.path for member in members)):
                if path in selected:
                    del selected[path]
                    skipped[path] = reason
            continue
        clone_members[clone] = tuple(selected[member.path].move.new if member.path in selected else member.path
                                     for member in members)
    for plan in moves:
        if plan.move.new in collisions:
            skipped[plan.tree.path] = f"short name shared by multiple worktrees at {plan.move.new}"
    former = {path for journal in journals.relocated for path in (journal.move.old, journal.source_key)}
    for path in listed.keys() - registered_paths - skipped.keys() - former:
        skipped[path] = "no registered worktree at this path"
    ordered = tuple(sorted(selected.values(), key=lambda plan: (plan.tree.path in clones, plan.tree.path)))
    placed = sorted(path for path in already_placed if selection.includes(path))
    # Journal recovery handles the output for each unfinished move.
    moved = tuple(path for path in placed if path not in recovering
                  and (_is_real_target(path / "target") or not os.path.lexists(path / "target")))
    # A document can still name an absent scratch clone after the source reaches its backup.
    registered_showrunners = protected_showrunners & (registered_paths | repairs.keys())
    return WorktreeMigration(ordered, tuple(tree for tree in stale if selection.includes(tree.path)),
                             tuple(main_plans), clone_members,
                             {path: reason for path, reason in skipped.items() if selection.includes(path)},
                             moved, tuple(path for path in placed if path not in moved and _saved_targets(path)),
                             showrunner_moves, unused, frozenset(registered_showrunners))


_NO_PROBE_FDS: frozenset[int] = frozenset()


def _linux_checkout_spellings(paths: tuple[Path, ...]) -> dict[Path, tuple[str, ...]]:
    from scripts.lib.session_move import mount_identity, open_directory

    mounts = {mount.mount_id: mount for mount in build_folders.linux_mounts()}
    spellings: dict[Path, tuple[str, ...]] = {}
    for path in paths:
        with open_directory(path) as fd:
            mount = mounts[mount_identity(fd)]
        source = mount.root / path.relative_to(mount.point)
        aliases = {path}
        for other in mounts.values():
            if other.device != mount.device:
                continue
            if source.is_relative_to(other.root):
                aliases.add(other.point / source.relative_to(other.root))
            elif other.root.is_relative_to(source):
                # The bind mount exposes only part of the checkout.
                aliases.add(other.point)
        spellings[path] = tuple(map(str, sorted(aliases)))
    return spellings


def _migration_processes(paths: tuple[Path, ...], *, ignored_fds: frozenset[int] = _NO_PROBE_FDS
                         ) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
    from scripts.lint import tmp_sweep

    if not paths:
        return tmp_sweep.ProcessUsesKnown([])
    if sys.platform == "linux":
        try:
            spellings = _linux_checkout_spellings(paths)
        except (OSError, ValueError, KeyError):
            return tmp_sweep.ProcessUsesIncomplete()
        prefixes = tuple(dict.fromkeys(chain.from_iterable(spellings.values())))

        def scan_linux() -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
            return tmp_sweep.process_paths(tmp_sweep.PROC_DIR, prefixes, require_readable_user_processes=True,
                                          ignored_self_fds=ignored_fds)

        uses = scan_linux()
        if isinstance(uses, tmp_sweep.ProcessUsesKnown) and uses.unreadable_process_pids:
            uses = scan_linux()
    else:
        spellings = {path: (str(path),) for path in paths}
        uses = tmp_sweep.lsof_paths(tuple(map(str, paths)), require_complete=True, ignored_self_fds=ignored_fds,
                                   same_user_only=True)
    if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
        return uses
    paths_in_use: set[tuple[str, int, str]] = set()
    for name, pid, how in uses.paths:
        live_name = name.removesuffix(tmp_sweep.DELETED_SUFFIX)
        for path, aliases in spellings.items():
            if any(alias in (name, live_name) or name.startswith(alias + os.sep) for alias in aliases):
                paths_in_use.add((str(path), pid, how))
    unreadable = uses.unreadable_process_pids
    if sys.platform == "linux" and unreadable:
        unreadable = tuple(pid for pid in unreadable if _unreadable_process_remains(tmp_sweep.PROC_DIR, pid))
    return replace(uses, paths=sorted(paths_in_use), unreadable_process_pids=unreadable)


def _unreadable_process_remains(proc: str, pid: int) -> bool:
    try:
        _ = (Path(proc) / str(pid)).stat()
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        pass
    return True


def _stopped_pane_shell(proc: Path, pid: int, checkout: Path, scanned: tmp_sweep.CwdOnlyProcess) -> bool:
    """Check the stopped pane and confirm that its shell can stay in the checkout."""
    from scripts.herdr import herdr, herdr_types, pane_launch
    from scripts.lint import tmp_sweep
    from scripts.production import staff

    process = proc / str(pid)
    try:
        observed = tmp_sweep.linux_process_stat(process)
        if observed.state in {"Z", "X"} or observed.start_ticks != scanned.start_ticks:
            return False
        parent = observed.parent
        command = (proc / str(parent) / "cmdline").read_bytes().removesuffix(b"\0").split(b"\0")
        match [os.fsdecode(argument) for argument in command]:
            case [executable, "--session", server, "server"] if (
                Path(executable).name == "herdr" and re.fullmatch(r"[A-Za-z0-9_.-]+", server)
                and server not in {".", ".."}
            ):
                pass
            case _:
                return False
        marks = (process / "environ").read_bytes().split(b"\0")
        panes = [part.removeprefix(b"HERDR_PANE_ID=") for part in marks if part.startswith(b"HERDR_PANE_ID=")]
        if len(panes) != 1 or not panes[0]:
            return False
        pane = os.fsdecode(panes[0])
        directory = pane_launch.record_directory()
        # Read the atomic record without a publication lock that can write during a dry run.
        if os.path.lexists(directory / ".producer-publication"):
            return False
        entries = cast(object, json.loads((directory / f"{server}.json").read_text()))
        saved = cast(dict[str, object], entries).get(pane) if isinstance(entries, dict) else None
        if not isinstance(saved, dict):
            return False
        entry = cast(dict[str, object], saved)
        if entry.get("ended") is not True or entry.get("pane_id") != pane:
            return False
        owner = staff_record().by_member_reference(pane_launch.reference_id(entry))
        if owner is None or not isinstance(herdr.read_conversation(owner.current_session), herdr.StoppedConversation):
            return False
        info = herdr.Herdr(server).result("pane", "process-info", "--pane", pane).get("process_info")
        if not isinstance(info, dict):
            return False
        shell_pid = cast(dict[str, object], info).get("shell_pid")
        if type(shell_pid) is not int or shell_pid != pid:
            return False
        folders = _linux_checkout_spellings((checkout,))[checkout]
        for candidate in proc.iterdir():
            if not candidate.name.isdecimal():
                continue
            try:
                state = (candidate / "stat").read_text().rpartition(")")[2].split(maxsplit=2)
            except FileNotFoundError:
                if candidate.exists():
                    return False
                continue
            if int(state[1]) == pid:
                return False
        if not tmp_sweep.process_clear_beyond_cwd(process, pid, folders):
            return False
        if ((process / "comm").read_text().rstrip("\n") not in {"zsh", "bash", "sh"}
                or os.readlink(process / "exe") != scanned.executable):
            return False
        current = tmp_sweep.linux_process_stat(process)
        return (current.state not in {"Z", "X"} and current.parent == parent
                and current.start_ticks == scanned.start_ticks)
    except (OSError, ValueError, IndexError, KeyError, staff.StaffRefused, herdr_types.HerdrFailure,
            subprocess.SubprocessError):
        return False


def _migration_process_use(path: Path, uses: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable, *,
                           ignore_stopped_pane_shells: bool) -> str:
    from scripts.lint import tmp_sweep

    if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
        return "process paths unavailable"
    if uses.unreadable_process_pids:
        return f"unreadable process {min(uses.unreadable_process_pids)}"
    by_pid: dict[int, set[str]] = {}
    for name, pid, how in uses.paths:
        if name == str(path):
            by_pid.setdefault(pid, set()).add(how)
    unchecked = set(uses.unreadable_cwd_pids) | {process.pid for process in uses.kernel_hidden}
    pids = [pid for pid, modes in by_pid.items()
            if (not ignore_stopped_pane_shells or sys.platform != "linux"
                or pid in unchecked or modes != {tmp_sweep.WORKS_IN}
                or pid not in uses.cwd_only_processes
                or not _stopped_pane_shell(Path(tmp_sweep.PROC_DIR), pid, path, uses.cwd_only_processes[pid]))]
    if pids:
        return "pids " + ", ".join(map(str, sorted(pids)))
    return ""


def _paths_overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


class FlatPathKind(Enum):
    LINK = "old link"
    CHECKOUT = "old flat checkout"
    UNUSED = "unused folder"


@dataclass(frozen=True)
class FlatPath:
    path: Path
    kind: FlatPathKind


class FlatStaffLocationKind(Enum):
    WORKTREE = "worktree"
    DOCUMENT = "document"
    LAUNCH = "launch folder"


@dataclass(frozen=True)
class FlatStaffLocation:
    row: staff.StaffRow
    path: Path
    resolved: Path
    kind: FlatStaffLocationKind


def _flat_staff_locations(snapshot: staff.StaffSnapshot, machine: str) -> tuple[FlatStaffLocation, ...]:
    from scripts.production import staff

    locations: list[FlatStaffLocation] = []
    for row in snapshot.all_rows:
        for kind, location in ((FlatStaffLocationKind.WORKTREE, row.worktree),
                               (FlatStaffLocationKind.DOCUMENT, row.doc),
                               (FlatStaffLocationKind.LAUNCH, row.launch_folder)):
            if (isinstance(location, (staff.PresentWorktree, staff.RemovedWorktree,
                                      staff.LiveDoc, staff.WrappedDoc, staff.SessionLaunchFolder))
                    and location.machine == machine):
                locations.append(FlatStaffLocation(row, location.path, location.path.resolve(), kind))
    return tuple(locations)


def _is_model_worktree(path: Path, root: Path) -> bool:
    names = _worktree_path_names(path, root)
    if not isinstance(names, WorktreePathNames):
        return False
    try:
        _ = names.checked_path()
    except build_folders.InvalidFolderForm:
        return False
    return True


def _flat_candidates(root: Path, staff_locations: tuple[FlatStaffLocation, ...],
                     migration: WorktreeMigration, orphaned_links: frozenset[Path]) -> list[FlatPath]:
    links = set(orphaned_links)
    checkouts = {path for path in migration.showrunners if path.is_dir() and not path.is_symlink()}
    folders: list[Path] = []
    protected: set[Path] = set()
    pending = [root]
    while pending:
        folder = pending.pop()
        if folder != root:
            try:
                _ = git_files.at(folder)
            except git_files.NotACheckout:
                folders.append(folder)
            except git_files.GitFilesError:
                protected.add(folder)
                continue
            else:
                if folder not in migration.unused:
                    checkouts.add(folder)
                protected.add(folder)
                continue
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if _is_model_worktree(path, root):
                        protected.add(path)
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif (folder == root or folder.parent == root) and entry.is_symlink():
                        links.add(path)
        except FileNotFoundError:
            protected.add(folder)
        except OSError:
            if folder == root:
                raise
            protected.add(folder)

    candidates = [FlatPath(path, FlatPathKind.LINK) for path in sorted(links, key=str)]
    candidates.extend(FlatPath(path, FlatPathKind.CHECKOUT) for path in sorted(checkouts, key=str))
    if not folders and not migration.unused:
        return candidates
    sessions = worktree_links.live_session_starts()
    if sessions.unreadable:
        return candidates
    occupied = {path for location in staff_locations for path in (location.path, location.resolved)}
    for session in sessions.sessions:
        occupied.update(path for start in session.paths for path in (start, start.resolve()))
    kept_parents = {parent for path in (*protected, *links, *occupied) for parent in (path, *path.parents)}
    unused = {path for path in migration.unused if not any(
        other.is_relative_to(path) or path.is_relative_to(other) for other in occupied)}
    for folder in sorted(folders, key=str):
        if (folder not in kept_parents and not any(parent in unused or parent in occupied for parent in folder.parents)):
            unused.add(folder)
    candidates.extend(FlatPath(path, FlatPathKind.UNUSED) for path in sorted(unused, key=str))
    return candidates


def _flat_owner(item: FlatPath, locations: tuple[FlatStaffLocation, ...]) -> staff.StaffRow | NoFlatOwner:
    matches: dict[staff.StaffId, staff.StaffRow] = {}
    for location in locations:
        paths = (location.path, location.resolved) if item.kind is FlatPathKind.CHECKOUT else (location.path,)
        if location.kind is FlatStaffLocationKind.WORKTREE and item.path in paths:
            matches[location.row.id] = location.row
        if location.kind is FlatStaffLocationKind.DOCUMENT and any(path.is_relative_to(item.path) for path in paths):
            matches[location.row.id] = location.row
    return min(matches.values(), key=lambda row: (row.kind not in ("unit", "showrunner"), row.id),
               default=NoFlatOwner.NONE)


def _worktree_move_command(path: Path, unit: str, short_name: str) -> FlatFixCommand:
    scripts = Path.home() / ".claude/scripts"
    return FlatFixCommand(shlex.join([str(scripts / "lib/py"), str(scripts / "worktree/worktrees.py"),
                                     "move", str(path), unit, short_name]))


def _staff_folder_move_command(row: staff.StaffRow, destination: Path) -> FlatFixCommand:
    scripts = Path.home() / ".claude/scripts"
    return FlatFixCommand(shlex.join([str(scripts / "lib/py"), str(scripts / "production/unit_move.py"),
                                     "move-folder", "--unit", str(row.id), "--to", str(destination)]))


def _showrunner_move_advice(path: Path, repo: RepositoryNames | None,
                            showrunner: staff.StaffRow | ArchivedShowrunnerCheckout,
                            sessions: worktree_links.SessionStarts | None) -> ShowrunnerMoveAdvice | ShowrunnerAlreadyPlaced:
    from scripts.production import staff

    owner = showrunner if isinstance(showrunner, staff.StaffRow) else NoFlatOwner.NONE
    if repo is None:
        return ShowrunnerMoveAdvice(owner, FlatFixUnavailable("showrunner checkout has no usable origin name"))
    try:
        destination = _move_destination(repo.word, showrunner.name, UNIT_WORKTREE_NAME)
    except ValueError as error:
        return ShowrunnerMoveAdvice(owner, FlatFixUnavailable(str(error)))
    if destination == path:
        return ShowrunnerAlreadyPlaced.CHECKOUT
    if isinstance(showrunner, staff.StaffRow):
        return ShowrunnerMoveAdvice(showrunner, _staff_folder_move_command(showrunner, destination))
    if sessions is None or sessions.unreadable:
        fix = FlatFixUnavailable("cannot verify live sessions for the archived showrunner checkout")
    elif any(start.is_relative_to(path) or start.resolve().is_relative_to(path)
             for session in sessions.sessions for start in session.paths):
        fix = FlatFixUnavailable("a live session uses the archived showrunner checkout")
    else:
        return ShowrunnerMoveAdvice(owner, _worktree_move_command(path, showrunner.name, UNIT_WORKTREE_NAME))
    return ShowrunnerMoveAdvice(owner, fix)


def _flat_fix(item: FlatPath, owner: staff.StaffRow | NoFlatOwner,
              snapshot: staff.StaffSnapshot, machine: str,
              migration: WorktreeMigration) -> FlatFixCommand | FlatFixUnavailable:
    path = item.path
    if item.kind is FlatPathKind.LINK:
        return FlatFixCommand(shlex.join(["rm", str(path)]))
    if item.kind is FlatPathKind.UNUSED:
        if (tree := migration.unused.get(path)) is not None:
            return FlatFixCommand(shlex.join(["git", "-C", str(tree.store), "worktree", "remove", "--", str(path)]))
        return FlatFixCommand(shlex.join(["rm", "-r", "--", str(path)]))
    if (advice := migration.showrunners.get(path)) is not None:
        return advice.fix

    from scripts.production import staff

    checkout = git_files.at(path)
    if checkout.git_dir == checkout.common_dir:
        return FlatFixUnavailable("move requires a linked Git worktree")
    try:
        store = main_checkout(path)
        repo = _repository_names(store, follow_local_origin=False)
    except (build_folders.InvalidFolderForm, Refused):
        return FlatFixUnavailable("missing repository word")
    if isinstance(owner, staff.StaffRow) and owner.kind != "producer":
        if owner.kind not in ("unit", "showrunner"):
            return FlatFixUnavailable(f"move-folder cannot move a {owner.kind} row")
        try:
            destination = _move_destination(repo.word, owner.name, UNIT_WORKTREE_NAME)
        except ValueError as error:
            return FlatFixUnavailable(str(error))
        return _staff_folder_move_command(owner, destination)

    saved = checkout_record(path)
    known_owner = _staff_unit_owner(snapshot, machine, path, saved)
    if isinstance(known_owner, StaffUnitName):
        unit = known_owner.name
    elif isinstance(owner, staff.StaffRow) and owner.kind == "producer":
        unit = owner.name
    elif saved is not None and isinstance(saved.layout, RecordedWorktreeOutput):
        unit = saved.layout.unit
    else:
        unit = max((row.name for row in snapshot.rows if row.kind == "unit"
                    and _without_name(path.name, row.name) != path.name), key=lambda name: (len(name), name), default="")
        if not unit:
            return FlatFixUnavailable("missing unit word")
    head = git_files.head(checkout)
    tree = RegisteredTree(store, path, head.name if isinstance(head, git_files.OnBranch) else "")
    names, _ = _migration_names([tree], {store: repo}, (store,), snapshot, machine)
    short_name = names.for_tree(tree, repo, unit)
    try:
        _ = WorktreePathNames(repo.word, unit, short_name).checked_path()
    except build_folders.InvalidFolderForm as error:
        return FlatFixUnavailable(f"cannot use the proposed unit or short name. {error}")
    return _worktree_move_command(path, unit, short_name)


def next_flat(*, as_json: bool) -> None:
    from scripts.agents.remote import local_machine

    with conf_reads.without_recording():
        snapshot = staff_record()
        machine = local_machine()
        locations = _flat_staff_locations(snapshot, machine)
        folders = MigrationFolders.configured()
        selection = MigrationSelection(MigrationScope.ALL, {})
        journals = _migration_journals(selection, folders, dry_run=True)
        migration = plan_worktree_migration(selection, snapshot, folders, journals, _migration_locations(journals))
        items = _flat_candidates(copy_record.worktree_root(), locations, migration, journals.orphaned_links)
        if not items:
            print('{"left": 0}' if as_json else "No old flat paths.")
            return
        item = items[0]
        advice = migration.showrunners.get(item.path)
        owner = advice.owner if advice is not None else _flat_owner(item, locations)
        fix = _flat_fix(item, owner, snapshot, machine, migration)
    owner_name = owner.value if isinstance(owner, NoFlatOwner) else str(owner.id)
    left = len(items) - 1
    if as_json:
        fields: dict[str, object] = {
            "path": str(item.path), "kind": item.kind.value, "owner": owner_name,
            "fix": fix.command if isinstance(fix, FlatFixCommand) else None, "left": left,
        }
        if isinstance(fix, FlatFixUnavailable):
            fields["reason"] = fix.reason
        print(json.dumps(fields))
    else:
        print(f"Path: {item.path}\nKind: {item.kind.value}\nOwner: {owner_name}")
        print(f"Fix: {fix.command}" if isinstance(fix, FlatFixCommand) else f"Fix unavailable: {fix.reason}")
        print(f"Items left: {left}")


def _migration_leases(folders: MigrationFolders, paths: tuple[Path, ...]) -> tuple[build_folders.HeldFolderLease, ...]:
    if not any(_paths_overlap(path, folders.build_root) for path in paths):
        return ()
    return tuple(lease for lease in build_folders.held_folder_leases()
                 if not lease.path.resolve().is_relative_to(folders.scratch))


def _migration_lease_use(path: Path, leases: tuple[build_folders.HeldFolderLease, ...]) -> str:
    for lease in leases:
        if _paths_overlap(path, lease.path.resolve()):
            if isinstance(lease, build_folders.KnownFolderLease):
                return f"kept: {lease.path.with_name(lease.path.name + '.lock')} held"
            return f"copy lease unverified at {lease.path}"
    return ""


def _check_clone_member_store(member: git_files.Checkout, common_dir: Path) -> None:
    if member.common_dir != common_dir:
        raise MigrationPlanChanged(f"linked worktree {member.toplevel} now uses a different Git store")


def _check_planned_clone_members(journal: MoveJournal) -> None:
    if journal.git_entry != Path(".git"):
        return
    current: set[Path] = set()
    try:
        for tree in linked_trees(journal.move.old):
            try:
                _ = tree.path.lstat()
            except FileNotFoundError:
                continue
            current.add(tree.path)
        if current != set(journal.clone_members):
            raise MigrationPlanChanged("linked checkouts changed since the plan")
        common_dir = git_files.at(journal.move.old).common_dir
        for member in sorted(current):
            _check_clone_member_store(git_files.at(member), common_dir)
    except (OSError, Refused, git_files.GitFilesError) as error:
        raise MigrationInUse(f"cannot verify linked worktrees: {error}") from error


def _take_migration_locks(source: Path, folders: MigrationFolders, locks: ExitStack,
                          marks: scratch.BusyMarkScope, leased: set[Path], fds: list[int], *, create: bool) -> None:
    from scripts.lib import scratch

    covered = _paths_overlap(source, folders.build_root) and not source.is_relative_to(folders.scratch)
    copy = copy_record.numbered_copy_checkout(source) if covered else copy_record.OutsideNumberedCopy()
    lease_path = copy.resolve() if isinstance(copy, Path) else source
    if lease_path not in leased:
        leased.add(lease_path)
        lease = locks.enter_context(build_folders.folder_removal_lease(
            lease_path, children=covered and not isinstance(copy, Path), wait=False,
            create=create and isinstance(copy, Path), root=folders.build_root if isinstance(copy, Path) else None,
            probe_fds=fds))
        if isinstance(lease, build_folders.RemovalLockHeld):
            raise MigrationInUse(f"kept: {lease.lock} held")
        if isinstance(lease, build_folders.RefusedRemovalLease):
            raise MigrationInUse(f"copy lease unavailable at {source}")
    try:
        idle = locks.enter_context(scratch.busy_locks(
            source, create=create, scope=marks, inherited_fds=fds, raise_if_held=True))
    except scratch.BusyMarkHeld as error:
        raise MigrationInUse(f"kept: {error.lock} held") from error
    if not idle:
        raise MigrationInUse(f"busy claim unavailable at {source}")


def _probe_migration_locks(source: Path, folders: MigrationFolders) -> str:
    from scripts.lib import scratch

    try:
        with ExitStack() as locks:
            _take_migration_locks(source, folders, locks, scratch.BusyMarkScope(), set(), [], create=False)
    except MigrationInUse as error:
        return str(error)
    return ""


def _migration_lock_use(lock: Path) -> str:
    try:
        if file_lock.probe_existing_exclusive(lock) is file_lock.LockAvailability.HELD:
            return f"kept: {lock} held"
    except OSError as error:
        return f"cannot verify lock {lock} ({error})"
    return ""


def _migration_target_lock(checkout: Path, common_dir: Path, output: Path) -> str:
    if _target_matches(checkout / "target", output):
        return ""
    return _migration_lock_use(git_exclude.exclude_lock_path(common_dir))


@dataclass(frozen=True)
class MigrationPublication:
    staff_sources: frozenset[Path]
    legacy_claude: bool

    @classmethod
    def read(cls, snapshot: staff.StaffSnapshot, folders: MigrationFolders) -> MigrationPublication:
        from scripts.agents.remote import local_machine
        from scripts.production import staff

        machine = local_machine()
        sources = frozenset(_move_source(row.worktree.path) for row in snapshot.rows
                            if isinstance(row.worktree, (staff.PresentWorktree, staff.RemovedWorktree))
                            and row.worktree.machine == machine)
        return cls(sources, folders.scratch.exists())

    @cached_property
    def staff_lock_use(self) -> str:
        from scripts.production import staff

        status = staff.worktree_write_lock_status()
        if isinstance(status, staff.StaffWorktreeWriteLockHeld):
            return f"kept: {status.lock} held"
        return ""

    def lock_use(self, move: WorktreeMove, checkout: Path, common_dir: Path, *, update_staff: bool = True) -> str:
        if update_staff and move.old in self.staff_sources:
            if reason := self.staff_lock_use:
                return reason
        if move.output is MoveOutput.LIVE_UNIT and self.places_output(move.repo):
            output = build_folders.output_path(move.repo, move.unit, move.short_name)
            return _migration_target_lock(checkout, common_dir, output)
        return ""

    def places_output(self, repo: str) -> bool:
        return repo != "claude" or not self.legacy_claude


@contextmanager
def _hold_worktree_relocation(
    path: Path, journal: MoveJournal, locations: MigrationLocations, folders: MigrationFolders, *,
    source_lease: MoveNameLease,
    ignore_stopped_pane_shells: bool = False,
    record_process_scan: Callable[[tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable], None] = lambda _: None,
) -> Generator[Callable[[], None]]:
    from scripts.lib import scratch

    _check_planned_clone_members(journal)
    try:
        current = {member: locations.current(member) for member in dict.fromkeys((path, *journal.clone_members))}
    except (OSError, RuntimeError, MigrationLocationUnverified) as error:
        raise MigrationInUse(f"cannot verify move sources: {error}") from error
    paths = tuple(dict.fromkeys(current.values()))
    fds: list[int] = []
    with ExitStack() as locks:
        leases = _migration_leases(folders, paths)
        leased: set[Path] = set()
        if isinstance(source_lease, build_folders.HeldFolderRemovalLease):
            leased.add(source_lease.folder)
            fds.extend((source_lease.directory, source_lease.descriptor))
        marks = scratch.BusyMarkScope()
        for source in paths:
            if reason := _migration_build_keep(source, folders):
                raise MigrationPlanChanged(reason)
            _take_migration_locks(source, folders, locks, marks, leased, fds, create=True)
            if reason := _migration_lease_use(source, leases):
                raise MigrationInUse(reason)

        def final_check() -> None:
            # A process can enter the source between this scan and the rename.
            uses = _migration_processes(paths, ignored_fds=frozenset(fds))
            record_process_scan(uses)
            for member, source in current.items():
                if reason := _migration_build_keep(source, folders):
                    raise MigrationPlanChanged(reason)
                if reason := _migration_process_use(source, uses, ignore_stopped_pane_shells=ignore_stopped_pane_shells):
                    if member != path and not reason.startswith("unreadable process "):
                        reason = f"linked worktree {member}: {reason}"
                    raise MigrationInUse(reason)

        yield final_check


def _direct_move_guard(path: Path, journal: MoveJournal,
                       source_lease: MoveNameLease) -> AbstractContextManager[Callable[[], None]]:
    if journal.copy_tag:
        return _hold_worktree_relocation(path, journal, MigrationLocations({}), MigrationFolders.configured(),
                                         source_lease=source_lease)
    return _check_direct_rename(path)


@dataclass
class MigrationProgress:
    kept: dict[Path, str]
    in_use: dict[Path, str]
    kernel_hidden: dict[int, str]
    moved: int = 0
    reported_saved_targets: set[Path] = field(default_factory=set[Path])

    def record_process_scan(self, uses: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable) -> None:
        from scripts.lint import tmp_sweep

        if isinstance(uses, tmp_sweep.ProcessUsesKnown):
            for process in uses.kernel_hidden:
                _ = self.kernel_hidden.setdefault(process.pid, process.comm)

    def print_keeps(self, *, dry_run: bool) -> None:
        for pid, comm in sorted(self.kernel_hidden.items()):
            print(f"not checked (hidden by the kernel): {pid} {comm}")
        reasons = self.kept.copy()
        for path, reason in self.in_use.items():
            if reason.startswith("kept: "):
                reasons[path] = reason
            elif reason.startswith("unreadable process ") or reason == "changed during copy":
                reasons[path] = f"in use: {reason}"
            else:
                reasons[path] = f"in use ({reason})"
        for path, reason in sorted(reasons.items()):
            print(f"keep {path}: {reason}")
        verb = "would move" if dry_run else "moved"
        print(f"{verb} {self.moved}, kept in use {len(self.in_use)}, kept {len(reasons) - len(self.in_use)}")


class MigrationJournalState(Enum):
    RELOCATED = "relocated"
    UNMOVED = "unmoved"
    PUBLISHED_COPY = "published copy"
    OCCUPIED_COPY_DESTINATION = "occupied copy destination"
    BOTH_PATHS_ABSENT = "both paths are absent"
    UNVERIFIED = "unverified"


def _move_path_absent(path: Path) -> bool:
    try:
        _ = path.lstat()
    except FileNotFoundError:
        return True
    return False


def _migration_journal_state(journal: MoveJournal, *, orphaned_link: bool) -> MigrationJournalState:
    if journal.stage is MoveStage.FINISHED:
        return MigrationJournalState.RELOCATED
    if ((orphaned_link or _move_path_absent(journal.move.old)) and _move_path_absent(journal.move.new)
            and (not journal.copy_tag or (_move_path_absent(journal.backup) and _move_path_absent(journal.staging)))):
        return MigrationJournalState.BOTH_PATHS_ABSENT
    if journal.stage is MoveStage.RELOCATED:
        if journal.destination.matches(journal.move.new):
            return MigrationJournalState.RELOCATED
        return MigrationJournalState.UNVERIFIED
    if journal.copy_tag and journal.source.matches(journal.backup):
        if os.path.lexists(journal.move.new) and not journal.destination.matches(journal.move.new):
            return MigrationJournalState.OCCUPIED_COPY_DESTINATION
        return MigrationJournalState.RELOCATED
    if journal.source.matches(journal.move.old):
        if journal.copy_tag and os.path.lexists(journal.move.new):
            if journal.destination.matches(journal.move.new):
                return MigrationJournalState.PUBLISHED_COPY
            return MigrationJournalState.OCCUPIED_COPY_DESTINATION
        return MigrationJournalState.UNMOVED
    if not journal.copy_tag and journal.source.matches(journal.move.new):
        return MigrationJournalState.RELOCATED
    return MigrationJournalState.UNVERIFIED


def _migration_journals(selection: MigrationSelection, folders: MigrationFolders, *, dry_run: bool) -> MigrationJournalView:
    relocated: list[MoveJournal] = []
    kept: dict[Path, str] = {}
    closed: list[WorktreeMove] = []
    orphaned_links: set[Path] = set()
    for path in sorted(move_folder().glob("*.json")):
        journal = read_move(path)
        move = journal.move
        try:
            orphaned_link = (journal.stage is not MoveStage.PLANNED and move.old.is_symlink()
                             and move.old.readlink() == move.new and _move_path_absent(move.new))
            state = _migration_journal_state(journal, orphaned_link=orphaned_link)
        except OSError as error:
            kept[move.old] = kept[move.new] = f"cannot verify the saved move ({error})"
            continue
        match state:
            case MigrationJournalState.RELOCATED:
                if isinstance(_worktree_build_form(move.old, folders.build_root), build_folders.BuildCopy):
                    kept[move.old] = kept[move.new] = _NUMBERED_BUILD_COPY
                else:
                    relocated.append(journal)
                    if orphaned_link:
                        orphaned_links.add(move.old)
            case MigrationJournalState.UNMOVED:
                if journal.require_branch:
                    kept[move.old] = kept[move.new] = "resume the pending managed move with worktrees.py move"
                elif not dry_run and selection.includes(move.old):
                    try:
                        with (build_folders.hold_publication_names(move_journal_names(journal), extend=True),
                              _migration_write_lock()):
                            if (read_move(path) != journal
                                    or _migration_journal_state(journal, orphaned_link=False) != state):
                                raise ValueError("the saved move changed")
                            if journal.copy_tag and os.path.lexists(journal.staging):
                                report_retained_folder(journal.staging, "a discarded move left a staged copy")
                            path.unlink()
                    except (OSError, ValueError) as error:
                        kept[move.old] = kept[move.new] = str(error)
            case MigrationJournalState.PUBLISHED_COPY:
                kept[move.old] = f"review the previously published copy at {move.new} before retry"
                kept[move.new] = f"the saved copy of {move.old} needs review"
            case MigrationJournalState.OCCUPIED_COPY_DESTINATION:
                kept[move.old] = f"review the occupied copy destination at {move.new} before retry"
                kept[move.new] = f"the saved move from {move.old} names this path"
            case MigrationJournalState.BOTH_PATHS_ABSENT:
                if selection.includes_journal(journal):
                    finished = replace(journal, stage=MoveStage.FINISHED)
                    if not dry_run:
                        try:
                            with (build_folders.hold_publication_names(move_journal_names(journal), extend=True),
                                  _migration_write_lock()):
                                current_link = orphaned_link and move.old.is_symlink() and move.old.readlink() == move.new
                                if (read_move(path) != journal
                                        or _migration_journal_state(journal, orphaned_link=current_link) != state):
                                    raise ValueError("the saved move changed")
                                _ = _advance_move(journal, MoveStage.FINISHED)
                        except (OSError, ValueError) as error:
                            kept[move.old] = kept[move.new] = str(error)
                            continue
                    relocated.append(finished)
                    closed.append(move)
                    if orphaned_link:
                        orphaned_links.add(move.old)
            case MigrationJournalState.UNVERIFIED:
                kept[move.old] = kept[move.new] = "cannot verify the source identity in the saved move"
    return MigrationJournalView(tuple(relocated), kept, tuple(closed), frozenset(orphaned_links))


def _print_migration_resume(journal: MoveJournal) -> None:
    move = journal.move
    print(f"resume {move.old} -> {move.new} | {move.unit} | {move.short_name} | move record")


def _migration_recovery_locks(journals: MigrationJournalView, publication: MigrationPublication,
                              locations: MigrationLocations, selection: MigrationSelection) -> MigrationJournalView:
    kept = journals.kept.copy()
    for journal in journals.relocated:
        if journal.stage is MoveStage.FINISHED or not selection.includes_journal(journal):
            continue
        try:
            checkout = locations.current(journal.move.new)
        except (OSError, RuntimeError, MigrationLocationUnverified) as error:
            reason = str(error)
        else:
            common = checkout / ".git" if journal.git_entry == Path(".git") else journal.git_entry.parent.parent
            reason = publication.lock_use(journal.move, checkout, common, update_staff=journal.stage is MoveStage.PLANNED)
        if reason:
            kept[journal.move.old] = kept[journal.move.new] = reason
    return replace(journals, kept=kept)


def _migration_clone_keep(plan: WorktreeMigration, progress: MigrationProgress,
                          sources: dict[Path, Path], clone: Path) -> str:
    for member in plan.clone_members.get(clone, ()):
        if (source := sources.get(member)) is not None:
            if source in progress.in_use or source in progress.kept:
                return f"linked worktree {source} stays in place"
    return ""


def _scratch_backups_needing_recovery(scratch: Path, selection: MigrationSelection) -> Generator[Path]:
    for path in sorted(move_folder().glob("*.json")):
        journal = read_move(path)
        if not journal.copy_tag or journal.stage is MoveStage.FINISHED or not selection.includes_journal(journal):
            continue
        backup = journal.backup
        if not backup.is_relative_to(scratch) or not journal.source.matches(backup):
            continue
        if journal.stage is MoveStage.RELOCATED and journal.destination.matches(journal.move.new):
            continue
        yield backup


def migrate_worktrees(list_file: Path | None, *, dry_run: bool, scope: MigrationScope = MigrationScope.LISTED,
                      repo: str = "") -> int:
    try:
        with ExitStack() as locks:
            if dry_run:
                _ = locks.enter_context(conf_reads.record_reads(""))
            folders = MigrationFolders.configured()
            snapshot = staff_record()
            listed = listed_worktrees(list_file, folders, snapshot) if list_file is not None else {}
            if scope is MigrationScope.REPOSITORY:
                try:
                    selection = repository_selection(repo, listed, folders)
                except UnknownRepoWord as error:
                    return _unknown_repo(repo, error)
            else:
                selection = MigrationSelection(scope, listed)
            _ = locks.enter_context(_move_file_lock(create=not dry_run))
            try:
                status = _apply_migration(selection, snapshot, folders, dry_run=dry_run)
            finally:
                backups = (tuple(_scratch_backups_needing_recovery(folders.scratch, selection))
                           if not dry_run and scope is not MigrationScope.LISTED else ())
                for backup in backups:
                    print(f"{backup}: keep the old build root until the move can resume from this backup", file=sys.stderr)
            return 1 if backups else status
    except WorktreeMoveLockHeld as error:
        print(f"kept: {error.lock} held")
        return error.code


def _unknown_repo(repo: str, error: UnknownRepoWord) -> int:
    print(f"migrate --repo {repo}: {error}", file=sys.stderr)
    return 2


# The Mac copy of this script runs the guarded switch for one repository.
_MAC_MIGRATE = "~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py migrate --repo"


def migrate_on_mac(repo: str, *, dry_run: bool) -> int:
    """Hold the repository's Mac claim on natedev while the Mac switches that repository's outputs."""
    from scripts.build_queue import mac_run
    from scripts.mac_test import mac_test

    command = f"{_MAC_MIGRATE} {shlex.quote(repo)}" + (" --dry-run" if dry_run else "")
    if dry_run:
        return _run_on_mac(command)
    try:
        checkout = main_checkout_for_word(repo)
    except UnknownRepoWord as error:
        return _unknown_repo(repo, error)
    try:
        with mac_run.repository_claim(checkout, "mac", f"migrate --repo {repo}", mac_test.MacClaimKind.MIRROR):
            return _run_on_mac(command)
    except mac_run.MacRunRefused as error:
        print(f"kept: {repo}: {error}")
    return 1


def _run_on_mac(command: str) -> int:
    """Run the command on the Mac with the configured SSH keepalive."""
    from scripts.build_targets import gate_targets, target_config
    from scripts.mac_test import eligibility, mac_transport

    connection = eligibility.read_connection_settings(target_config.configured_ssh_target("mac").settings)
    ssh = ("ssh", *gate_targets.SSH_OPTIONS, "-o", f"ConnectTimeout={gate_targets.SSH_CONNECT_TIMEOUT_SECONDS}",
           *eligibility.server_alive_options(connection.unreachable_wait_s), connection.host)
    result = mac_transport.run_mac_command(ssh, command, _run_ssh)
    if isinstance(result, mac_transport.MacCommandExited):
        return result.status
    print(f"migrate on {connection.host}: {mac_transport.failure_line(result)}", file=sys.stderr)
    return result.ssh_status or 1


def _run_ssh(command: Sequence[str]) -> mac_transport.CommandOutput:
    """Run ssh with stops deferred until it ends, so the claim lasts while the Mac command runs.

    Print each line at once, but not the exit code and the empty line before it.
    """
    from scripts.mac_test import mac_transport

    lines: list[str] = []
    empty = ""
    # ssh runs in its own session, so a terminal or pane signal reaches only this process, which waits.
    with (cancellation.defer_cleanup_signals(),
          subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True,
                           text=True, errors="replace") as process):
        assert process.stdout is not None
        for line in cast(IO[str], process.stdout):
            lines.append(line)
            if line == "\n" and not empty:
                empty = line
                continue
            if not line.startswith(mac_transport.MacStatusMarker.RC.value):
                print(empty + line, end="", flush=True)
            empty = ""
        status = process.wait()
    return mac_transport.CommandOutput(status, "".join(lines), "")


def _switch_output(checkout: Path, output: Path, progress: MigrationProgress, *, dry_run: bool,
                   read_output: Callable[[], Path | str]) -> bool:
    """Link the checkout's target to the output when no lock or process holds the target."""
    if dry_run:
        return _switch_held_output(checkout, output, progress, dry_run=True)
    try:
        names = build_folders.checkout_publication_names(checkout, output)
        common = git_files.at(checkout).common_dir
        saved = _new_saved_target(checkout)
        extra = build_folders.path_change_names((common, saved))
        with build_folders.hold_publication_names((*names, *extra), extend=True), _migration_write_lock():
            if (read_output() != output or build_folders.checkout_publication_names(checkout, output) != names
                    or git_files.at(checkout).common_dir != common):
                raise MigrationPlanChanged(f"{checkout}: the output names changed")
            return _switch_held_output(checkout, output, progress, dry_run=False, saved_target=saved)
    except (OSError, ValueError, MigrationPlanChanged) as error:
        progress.kept[checkout] = str(error)
        return False


def _switch_held_output(checkout: Path, output: Path, progress: MigrationProgress, *, dry_run: bool,
                        saved_target: Path | None = None) -> bool:
    common = git_files.at(checkout).common_dir
    if reason := _migration_target_lock(checkout, common, output):
        progress.kept[checkout] = reason
        return False
    target = checkout / "target"
    real = _is_real_target(target)
    with ExitStack() as held:
        if real:
            # The flocks come first: a cargo that waits on one keeps the lock file open, so the scan finds it.
            locks = finished_output.hold_idle_target(target, held)
            if isinstance(locks, str):
                progress.kept[checkout] = locks
                return False
            # The scan skips this process's own lock descriptors.
            uses = _migration_processes((target,), ignored_fds=locks)
            progress.record_process_scan(uses)
            if reason := _migration_process_use(target, uses, ignore_stopped_pane_shells=False):
                progress.kept[checkout] = f"target in use ({reason})"
                return False
        # A target that appears after this check is not moved; the link refuses it and keeps the checkout.
        if not dry_run and (reason := _link_output(checkout, output, save_existing=real, saved_target=saved_target)):
            progress.kept[checkout] = reason
            return False
    return True


def _moved_output(checkout: Path, publication: MigrationPublication) -> Path | str:
    """Give the recorded output of a moved checkout, or the reason its target stays."""
    try:
        layout = worktree_output(checkout, require_record=True)
        if isinstance(layout, UnassignedOutput):
            return _ALREADY_MOVED
        output = checked_output(layout)
        form = build_folders.parse_form(output)
        if not isinstance(form, build_folders.WorktreeOutput):
            return f"already moved; {output} is not a worktree output"
        if _tracked_target_paths(checkout):
            return "already moved; Git tracks the checkout's target"
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"already moved; cannot read the recorded output ({error})"
    if not publication.places_output(form.repo):
        return _DEFERRED_OUTPUT
    return output


def _link_output(checkout: Path, output: Path, *, save_existing: bool, saved_target: Path | None) -> str:
    """Move the target to the output and link it, or give the reason to keep the checkout."""
    try:
        ensure_target_link(checkout, output, save_existing=save_existing, saved_target=saved_target)
    except TargetReappeared as error:
        return f"rerun: a new {checkout / 'target'} appeared after the move; the earlier target is in {error.kept}"
    except (OSError, ValueError) as error:
        # The target is unchanged or back in place.
        # If the move back failed, the target is in the output, and a rerun links it.
        return f"kept: {error}"
    return ""


def _migration_locations(journals: MigrationJournalView) -> MigrationLocations:
    active_journals: dict[Path, MoveJournal] = {}
    for journal in journals.relocated:
        if journal.stage is MoveStage.FINISHED:
            continue
        destination = journal.move.new
        if destination in active_journals:
            raise ValueError(f"{destination}: multiple unfinished move journals")
        active_journals[destination] = journal
    return MigrationLocations(active_journals)


def _finish_migration_move(journal: MoveJournal, protect: RenameGuard, *, new: bool) -> MoveJournal:
    move = journal.move
    saved_target = _new_saved_target(move.new)
    retry = replace(journal, copy_tag=uuid4().hex)
    transcripts = worktree_links.transcript_moves(move.old, move.new)
    if journal.git_entry == Path(".git"):
        stores = (move.old / ".git", move.new / ".git")
    else:
        stores = (journal.git_entry.parent.parent,)
    former = _former_move_output(move) if journal.require_branch else UnassignedOutput()
    extra = (former,) if isinstance(former, Path) else ()
    paths = (*stores, saved_target, retry.staging, retry.backup, *extra)
    names = (*move_journal_names(journal), *transcripts.publication_names(), *build_folders.path_change_names(paths))
    with build_folders.hold_publication_names(names, extend=True), _migration_write_lock():
        current = _existing_move(journal.source_key)
        if current != (None if new else journal) or (new and not journal.source.matches(move.old)):
            raise MigrationPlanChanged(f"{move.old}: the move changed during publication lock acquisition")
        if new:
            if os.path.lexists(move.new):
                raise MigrationPlanChanged(f"{move.new}: worktree destination already exists")
            write_move(journal)
        if not journal.require_branch and worktree_links.transcript_moves(move.old, move.new) != transcripts:
            raise MigrationPlanChanged(f"{move.old}: the transcript paths changed before the source lease")
        finish = _finish_managed_move if journal.require_branch else _finish_worktree_move
        return finish(journal, transcripts, protect=protect, retry_tag=retry.copy_tag, saved_target=saved_target)


def _apply_migration(selection: MigrationSelection, snapshot: staff.StaffSnapshot,
                     folders: MigrationFolders, *, dry_run: bool) -> int:
    from scripts.lint import tmp_sweep

    publication = MigrationPublication.read(snapshot, folders)
    journals = _migration_journals(selection, folders, dry_run=dry_run)
    locations = _migration_locations(journals)
    journals = _migration_recovery_locks(journals, publication, locations, selection)
    progress = MigrationProgress({}, {}, {})

    def protect(path: Path, journal: MoveJournal,
                source_lease: MoveNameLease) -> AbstractContextManager[Callable[[], None]]:
        return _hold_worktree_relocation(path, journal, locations, folders,
                                         source_lease=source_lease,
                                         ignore_stopped_pane_shells=not journal.copy_tag,
                                         record_process_scan=progress.record_process_scan)

    plan = plan_worktree_migration(selection, snapshot, folders, journals, locations)
    progress.kept.update(plan.skipped)
    sources = {move.move.new: move.move.old for move in plan.moves}
    destinations = {source: destination for destination, source in sources.items()}
    groups = {clone: (clone, *(sources.get(member, member) for member in members))
              for clone, members in plan.clone_members.items()}
    paths: dict[Path, Path] = {}
    busy_paths: dict[Path, str] = {}
    for source in dict.fromkeys(chain(sources.values(), chain.from_iterable(groups.values()))):
        try:
            paths[source] = locations.current(source)
        except (OSError, RuntimeError, MigrationLocationUnverified) as error:
            busy_paths[source] = f"cannot verify the checkout at {source} ({error})"
    lock_paths = {source: [path] for source, path in paths.items()}
    for member in chain.from_iterable(plan.clone_members.values()):
        source = sources.get(member, member)
        if source in lock_paths and member not in lock_paths[source]:
            lock_paths[source].append(member)
    leases = _migration_leases(folders, tuple(chain.from_iterable(lock_paths.values())))
    uses = _migration_processes(tuple(paths.values()))
    progress.record_process_scan(uses)
    idle_shell_candidates: set[str] = set()
    if isinstance(uses, tmp_sweep.ProcessUsesKnown):
        idle_shell_candidates = {name for name, pid, _ in uses.paths if pid in uses.cwd_only_processes}
    for source, path in paths.items():
        reason = ""
        for lock_path in lock_paths[source]:
            reason = _probe_migration_locks(lock_path, folders) or _migration_lease_use(lock_path, leases)
            if reason:
                break
        if not reason:
            rename = False
            if str(path) in idle_shell_candidates and source in destinations:
                with suppress(OSError, ValueError, StopIteration):
                    rename = not _worktree_copy_required(path, destinations[source])
            reason = _migration_process_use(path, uses, ignore_stopped_pane_shells=rename)
        if reason:
            busy_paths[source] = reason
    for planned in plan.moves:
        source = planned.move.old
        if source not in busy_paths:
            common = git_files.at(planned.tree.store).common_dir
            if reason := publication.lock_use(planned.move, paths[source], common):
                busy_paths[source] = reason
    for source in sources.values():
        if reason := busy_paths.get(source):
            progress.in_use[source] = reason
    for clone, group in groups.items():
        if busy := next((path for path in group if path in busy_paths), None):
            for path in group:
                if path in sources.values() and path not in progress.in_use:
                    progress.kept[path] = f"{clone}: {busy} stays in use ({busy_paths[busy]})"

    branch_blocked: set[Path] = set()
    for journal in journals.relocated:
        if (journal.stage is not MoveStage.FINISHED and selection.includes_journal(journal)
                and journal.move.new not in journals.kept
                and plan.protected_showrunners.isdisjoint((journal.move.old, journal.move.new, journal.source_key))):
            if not dry_run:
                try:
                    locations.record_publication(_finish_migration_move(journal, protect, new=False))
                except build_folders.PublicationNameHeld as error:
                    progress.in_use[journal.move.new] = str(error)
                    continue
                except MigrationPlanChanged as error:
                    progress.kept[journal.move.new] = str(error)
                    continue
                except WorktreeBranchRequired as error:
                    branch_blocked.add(journal.move.new)
                    print(str(error), file=sys.stderr)
                    continue
            _print_migration_resume(journal)
    for move in journals.closed:
        reason = ("both checkout paths are absent; next-flat reports the old link"
                  if move.old in journals.orphaned_links else "both paths are absent")
        print(f"finish saved move {move.old} -> {move.new}: {reason}")
    for path in sorted(plan.unused):
        print(f"unused {path}: clean and merged; removal needs Nate's go")
    for tree in plan.missing:
        print(f"review {tree.path}: missing registration path")
        if not dry_run:
            report_retained_folder(tree.store, f"Git still records the missing checkout {tree.path}")
    for planned in plan.moves:
        layout = planned.move
        source = layout.old
        if source in progress.kept or source in progress.in_use:
            continue
        if reason := _migration_clone_keep(plan, progress, sources, source):
            progress.kept[source] = reason
            continue
        if member := next((member for member in plan.clone_members.get(source, ()) if member in branch_blocked), None):
            progress.kept[source] = f"linked worktree {member} requires a branch"
            continue
        if not dry_run:
            try:
                members = plan.clone_members.get(source, ())
                journal = _plan_move(layout, clone_members=members)
                completed = _finish_migration_move(journal, protect, new=True)
            except MigrationPlanChanged as error:
                progress.kept[source] = str(error)
                continue
            except (MigrationInUse, build_folders.PublicationNameHeld) as error:
                progress.in_use[source] = str(error)
                continue
            locations.record_publication(completed)
        progress.moved += 1
        names = f"{layout.unit} | {layout.short_name} | {planned.source} | {layout.output.value}"
        print(f"move {layout.old} -> {layout.new} | {names}")
    # The report comes before any defer or keep, so each saved folder is reported in each run.
    for checkout in (*(main.checkout for main in plan.main), *plan.moved, *plan.saved):
        _report_saved_targets(checkout, progress.reported_saved_targets)
    for main in plan.main:
        output = build_folders.main_output_path(main.repo)
        if not publication.places_output(main.repo):
            print(f"defer main output {main.checkout} -> {output}")
            continue
        if _switch_output(main.checkout, output, progress, dry_run=dry_run,
                          read_output=partial(build_folders.main_output_path, main.repo)):
            print(f"main output {main.checkout} -> {output}")
    for checkout in plan.moved:
        recorded = _moved_output(checkout, publication)
        if isinstance(recorded, str):
            # A missing target with no output to link stays as it is.
            if _is_real_target(checkout / "target"):
                progress.kept[checkout] = recorded
        elif _switch_output(checkout, recorded, progress, dry_run=dry_run,
                            read_output=partial(_moved_output, checkout, publication)):
            _ = progress.kept.pop(checkout, None)
            print(f"output {checkout} -> {recorded}")
    progress.print_keeps(dry_run=dry_run)
    if not dry_run and any(selection.includes(path)
                           and progress.kept.get(path) not in (_UNVERIFIED_SCRATCH, _ARCHIVED_SCRATCH)
                           for path in _scratch_checkouts(folders.scratch)):
        print("keep the old build root until all remaining scratch checkouts have a confirmed location", file=sys.stderr)
        return 1
    # A repository run reports failure if a checkout still needs work.
    kept = progress.in_use.keys() | {path for path, reason in progress.kept.items() if reason not in _SETTLED_KEEPS}
    return int(bool(branch_blocked or (selection.scope is MigrationScope.REPOSITORY and kept)))



class DeletionTarget(TypedDict):
    worktree_path: str
    repository: str
    common_dir: str
    branch_ref: str


class DeletionLocalIdentity(DeletionTarget):
    local_commit: str


class BranchWithoutLocalRef(DeletionTarget):
    local_status: Literal["absent"]


class DeletionApproval(TypedDict):
    created_at: int
    expires_at: int


class WorktreeDeletionPreview(DeletionApproval):
    local: DeletionLocalIdentity
    scope: Literal["worktree"]
    push_urls: list[str]
    remote_ref: str
    origin_action: Literal["keep", "absent", "delete"]
    origin_commit: str
    retention_reason: str
    has_uncommitted: bool
    cleanup: bool


class BranchOnlyDeletionPreview(DeletionApproval):
    local: DeletionLocalIdentity | BranchWithoutLocalRef
    scope: Literal["branch-only"]
    push_url: str
    origin_commit: str


DeletionPreview = WorktreeDeletionPreview | BranchOnlyDeletionPreview


def deletion_local_identity(path: Path, repository: Path, branch: str) -> DeletionLocalIdentity:
    path = path.resolve(strict=True)
    repository = main_checkout(repository)
    local = git_files.at(path)
    if local.common_dir != git_files.at(repository).common_dir:
        raise Refused(1, "the worktree belongs to a different repository")
    if path == repository or Path.cwd().resolve().is_relative_to(path):
        raise Refused(1, "cannot delete the main or current worktree")
    if branch == "main":
        raise Refused(1, "cannot delete main")
    if git_files.head(local) != git_files.OnBranch(branch) or worktree_branches(repository).get(path) != branch:
        raise Refused(1, f"the worktree branch does not match {branch}")
    ref = f"refs/heads/{branch}"
    tip = git(repository, "rev-parse", "--verify", ref).stdout.strip()
    return DeletionLocalIdentity(worktree_path=str(path), repository=str(repository),
                                 common_dir=str(local.common_dir), branch_ref=ref, local_commit=tip)


def branch_only_identity(path: Path | None, repository: Path, ref: str) -> DeletionLocalIdentity | BranchWithoutLocalRef:
    from scripts.production import production_doc

    if path is not None:
        try:
            _ = path.lstat()
        except FileNotFoundError:
            path = path.resolve()
        else:
            raise Refused(1, f"{path}: the worktree path still exists")
    if not ref.startswith("refs/heads/"):
        raise Refused(1, "give the full local ref under refs/heads/")
    repository = main_checkout(git_files.at(repository.resolve(strict=True)).toplevel)
    _ = git(repository, "check-ref-format", ref)
    branch = ref.removeprefix("refs/heads/")
    default = git(repository, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if branch == "main" or default.stdout.strip() == f"refs/remotes/origin/{branch}":
        raise Refused(1, f"{ref}: protected branch")
    if path is not None:
        production_doc.require_removable_checkout(path, repository, branch)
    else:
        folder = state_folder()
        try:
            files = list(folder.iterdir())
        except FileNotFoundError:
            files = []
        for file in files:
            if file.suffix == ".json":
                record = read_record(file)
                if record.branch != branch or Path(record.repo).resolve() != repository:
                    continue
                if (record.stage is MakeStage.MAKING or os.path.lexists(record.path)
                        or _is_registered_worktree(Path(record.path).resolve(), repository)):
                    raise Refused(1, f"{ref}: a worktree record holds this branch")
    if branch in worktree_branches(repository).values():
        raise Refused(1, f"{ref}: a registered worktree holds this branch")
    common = git_files.at(repository).common_dir
    reject_branch_in_use(common, branch)
    target = DeletionTarget(worktree_path=str(path) if path is not None else "", repository=str(repository),
                            common_dir=str(common), branch_ref=ref)
    result = git(repository, "show-ref", "--verify", "--hash", ref, check=False)
    if result.returncode == 0:
        return DeletionLocalIdentity(**target, local_commit=result.stdout.strip())
    if path is None and git(repository, "show-ref", "--exists", ref, check=False).returncode == 2:
        return BranchWithoutLocalRef(**target, local_status="absent")
    raise Refused(1, failure_detail(result))


def reject_branch_in_use(common: Path, branch: str) -> None:
    for name, reason in operation_branches(common):
        if name == branch:
            raise Refused(1, reason)


def operation_branches(common: Path) -> Generator[tuple[str, str]]:
    """Check Git operations that detach HEAD while they hold a branch."""
    try:
        linked = tuple((common / "worktrees").iterdir())
    except FileNotFoundError:
        linked = ()
    for git_dir in (common, *(path for path in linked if path.is_dir())):
        try:
            updates = (git_dir / "rebase-merge/update-refs").read_text().splitlines()
        except FileNotFoundError:
            updates = []
        for ref in updates[::3]:
            if ref.startswith("refs/heads/"):
                branch = ref.removeprefix("refs/heads/")
                yield branch, f"{branch}: a Git operation holds this branch for rebase --update-refs"
        for marker in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
            try:
                saved_branch = (git_dir / marker).read_text().strip().removeprefix("refs/heads/")
            except FileNotFoundError:
                continue
            if saved_branch:
                yield saved_branch, f"{saved_branch}: a registered worktree holds this branch for a Git operation"


def preview_origin(repo: Path, urls: tuple[str, ...], ref: str) -> tuple[
    OriginBranchAbsent | OriginBranchRetained | CheckedOriginTip, tuple[str, ...]
]:
    if reason := origin_retention(ref):
        return OriginBranchRetained(reason), ()
    if not urls:
        return OriginBranchAbsent(), ()
    url = single_push_url(urls)
    refs = push_destination_heads(repo, url)
    other_tips = sorted({sha for name, sha in refs.items() if name != ref})
    objects = git(repo, "cat-file", "--batch-check", input_text="".join(f"{sha}\n" for sha in other_tips)).stdout
    local_heads = tuple(sha for sha, kind, *_ in (line.split() for line in objects.splitlines())
                        if kind == "commit")
    tip = refs.get(ref)
    if tip is None:
        return OriginBranchAbsent(), local_heads
    # Count loss from the exact commit that the deletion lease will use.
    if git(repo, "cat-file", "-e", f"{tip}^{{commit}}", check=False).returncode != 0:
        _ = git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--", url, tip)
    return CheckedOriginTip(tip, url), local_heads


def deletion_preview(path: Path, directory: Path, ttl: int) -> dict[str, object]:
    from scripts.production import production_doc

    path = path.resolve(strict=True)
    head = git_files.head(git_files.at(path))
    if not isinstance(head, git_files.OnBranch):
        raise Refused(1, "the worktree HEAD is detached")
    identity = deletion_local_identity(path, Path.cwd(), head.name)
    repo, ref = Path(identity["repository"]), identity["branch_ref"]
    production_doc.require_removable_checkout(path, repo, head.name)
    dirty = bool(git(path, "status", "--porcelain", "--untracked-files=all").stdout)
    try:
        local_check = check_local_cleanup(path)
    except (Refused, OSError, ValueError, KeyError, TypeError) as error:
        local_check = Kept(path, str(error))
    urls = origin_push_urls(repo)
    origin, other_heads = preview_origin(repo, urls, ref)
    retained = isinstance(origin, OriginBranchRetained)
    deletes = isinstance(origin, CheckedOriginTip)
    origin_tip = origin.sha if deletes else ""
    if urls:
        # Use known origin heads as exclusions. An unknown head cannot hide loss.
        exclusions = (*other_heads, origin_tip) if deletes else other_heads
        unpushed = int(git(repo, "rev-list", "--count", identity["local_commit"], "--not", *exclusions).stdout)
    else:
        unpushed = int(git(repo, "rev-list", "--count", identity["local_commit"], "--not",
                           f"--exclude={ref.removeprefix('refs/heads/')}", "--branches").stdout)
    remote_only = int(git(repo, "rev-list", "--count", origin_tip, "--not", *other_heads).stdout) if deletes else 0
    if deletion_local_identity(path, repo, head.name) != identity:
        raise Refused(1, "the local worktree changed during preview")
    cleanup_reason = "cleanup: all work is on the target branch"
    can_clean = not dirty and not isinstance(local_check, Kept) and local_check[0].sha == identity["local_commit"]
    if isinstance(local_check, Kept):
        cleanup_reason = local_check.reason
    elif deletes and isinstance(checked := check_origin_landing(local_check[1], origin), Kept):
        can_clean = False
        cleanup_reason = checked.reason
    now = int(time.time())
    record = WorktreeDeletionPreview(
        local=identity, scope="worktree", push_urls=list(urls), remote_ref=ref,
        origin_action="delete" if deletes else "keep" if retained else "absent",
        origin_commit=origin_tip, retention_reason=origin.reason if retained else "",
        has_uncommitted=dirty, cleanup=can_clean, created_at=now, expires_at=now + ttl,
    )
    return {
        "status": "success", "preview_id": save_deletion_preview(directory, record), "worktree_path": str(path),
        "target_branch": head.name, "has_uncommitted": dirty, "has_unpushed": unpushed > 0,
        "branch_ref": ref, "local_commit": identity["local_commit"],
        "unpushed_count": unpushed, "has_remote_branch": deletes, "keep_origin": retained,
        "origin_action": record["origin_action"], "origin_commit": origin_tip,
        "retention_reason": record["retention_reason"], "has_remote_only": remote_only > 0,
        "remote_only_count": remote_only, "cleanup": can_clean, "cleanup_reason": cleanup_reason,
    }


@dataclass(frozen=True)
class BranchOrigin:
    push_url: str
    tip: str
    default_ref: str
    heads: dict[str, str]

    def require_holder(self, repo: Path, ref: str) -> dict[str, str]:
        """Prove that another branch on the push destination contains the tip."""
        if not self.tip:
            raise Refused(1, f"{ref}: no local or origin branch")
        environment = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull,
                       "GIT_NO_LAZY_FETCH": "1"}
        tips = sorted(set(self.heads.values()))
        objects = git(repo, "cat-file", "--batch-check", input_text="".join(f"{tip}\n" for tip in tips),
                      env=environment).stdout
        missing = [tip for tip, line in zip(tips, objects.splitlines(), strict=True) if line == f"{tip} missing"]
        if missing:
            _ = git(repo, "-c", "fetch.bundleURI=", "fetch", "--stdin", "--no-tags", "--no-prune",
                    "--no-prune-tags", "--no-write-fetch-head", "--refmap=", "--no-recurse-submodules",
                    "--no-auto-gc", "-q", "--", self.push_url, env=environment,
                    input_text="".join(f"{tip}\n" for tip in missing))
        others = sorted(self.heads.keys() - {ref}, key=lambda name: (name != self.default_ref, name))
        checked: set[str] = set()
        for name in others:
            tip = self.heads[name]
            if tip in checked:
                continue
            result = git(repo, "merge-base", "--is-ancestor", self.tip, tip, check=False, env=environment)
            if result.returncode == 0:
                return {"branch": name.removeprefix("refs/heads/"), "tip": tip}
            if result.returncode != 1:
                raise Refused(1, failure_detail(result))
            checked.add(tip)
        exclusions = "".join(f"^{tip}\n" for tip in checked)
        count = int(git(repo, "rev-list", "--count", self.tip, "--stdin",
                        input_text=exclusions, env=environment).stdout)
        unit = "commit" if count == 1 else "commits"
        raise Refused(1, f"{ref}: no other origin branch holds {count} {unit} from this branch")


def branch_only_origin(repo: Path, ref: str, *, all_heads: bool) -> BranchOrigin:
    if reason := origin_retention(ref):
        raise Refused(1, reason)
    urls = origin_push_urls(repo)
    if not urls:
        return BranchOrigin("", "", "", {})
    url = single_push_url(urls)
    check_push_destination(repo, url)
    # A server that falls back to v0 hides symbolic refs other than HEAD.
    output = git(repo, "-c", "protocol.version=2", "ls-remote", "--symref", "--", url,
                 "HEAD", "refs/heads/*").stdout
    return parse_branch_origin(url, ref, output, all_heads=all_heads)


def parse_branch_origin(url: str, ref: str, output: str, *, all_heads: bool) -> BranchOrigin:
    heads: dict[str, str] = {}
    links: dict[str, str] = {}
    for line in output.split("\n"):
        if not line:
            continue
        value, name = line.split("\t", 1)
        if value.startswith("ref: "):
            links[name] = value.removeprefix("ref: ")
        elif name.startswith("refs/heads/") and (all_heads or name == ref):
            heads[name] = value

    default_ref = ""
    for start in links:
        name = start
        seen: set[str] = set()
        while name in links:
            if name in seen:
                raise Refused(1, f"{name}: origin symbolic ref cycle")
            seen.add(name)
            name = links[name]
            if start == "HEAD" and name == ref:
                raise Refused(1, f"{ref}: protected origin default branch")
        if start == "HEAD":
            if not name.startswith("refs/heads/"):
                raise Refused(1, f"{ref}: the origin default branch chain leaves refs/heads")
            default_ref = name
        elif all_heads:
            _ = heads.pop(start, None)
    return BranchOrigin(url, heads.get(ref, ""), default_ref, heads)


def branch_only_preview(path: Path | None, repo: Path, ref: str, directory: Path, ttl: int) -> dict[str, object]:
    identity = branch_only_identity(path, repo, ref)
    repo = Path(identity["repository"])
    branch = ref.removeprefix("refs/heads/")
    origin = (branch_only_origin(repo, ref, all_heads="local_status" in identity)
              if path is None else BranchOrigin("", "", "", {}))
    details: dict[str, object]
    if "local_commit" in identity:
        local = identity["local_commit"]
        local_only = int(git(repo, "rev-list", "--count", local, "--not", f"--exclude={branch}", "--branches").stdout)
        details = {"local_commit": local, "local_only_count": local_only}
    else:
        details = {"local_status": "absent", "held_by": origin.require_holder(repo, ref)}
    now = int(time.time())
    record = BranchOnlyDeletionPreview(
        push_url=origin.push_url, origin_commit=origin.tip,
        local=identity, scope="branch-only", created_at=now, expires_at=now + ttl,
    )
    return {
        "status": "success", "preview_id": save_deletion_preview(directory, record),
        "worktree_path": identity["worktree_path"], "repository": identity["repository"],
        "branch_ref": ref, **details,
        **({"origin_commit": origin.tip, "origin_action": "delete" if origin.tip else "absent"} if path is None else {}),
    }


def save_deletion_preview(directory: Path, preview: DeletionPreview) -> str:
    preview_id = uuid4().hex
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not create_text_atomic(deletion_record(directory, preview_id, "preview"), json.dumps(preview)):
        raise Refused(1, "the preview identifier already exists")
    return preview_id


def deletion_record(directory: Path, preview_id: str, state: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", preview_id):
        raise Refused(1, "invalid deletion preview identifier")
    metadata = directory.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise Refused(1, "the deletion preview directory is not private to the current user")
    return directory / f"{preview_id}.{state}"


def read_deletion_preview(file: Path) -> DeletionPreview:
    try:
        decoded = cast(object, json.loads(file.read_text()))
    except FileNotFoundError as error:
        raise Refused(1, "the deletion preview is missing or already used; create a new preview") from error
    if not isinstance(decoded, dict):
        raise Refused(1, "invalid deletion preview")
    fields = cast(dict[str, object], decoded)
    if fields.get("scope") not in ("worktree", "branch-only"):
        raise Refused(1, "create and confirm a new deletion preview")
    preview = cast(DeletionPreview, cast(object, fields))
    if not preview["created_at"] <= int(time.time()) < preview["expires_at"]:
        raise Refused(1, "the deletion preview expired; create a new preview")
    return preview


def confirm_deletion(directory: Path, preview_id: str) -> None:
    file = deletion_record(directory, preview_id, "preview")
    preview = read_deletion_preview(file)
    if preview["scope"] == "worktree" and preview["has_uncommitted"]:
        raise Refused(1, "the preview shows uncommitted changes")
    _ = file.rename(deletion_record(directory, preview_id, "confirmed"))


def take_deletion_preview(directory: Path, preview_id: str, *, automatic: bool) -> DeletionPreview:
    file = deletion_record(directory, preview_id, "preview" if automatic else "confirmed")
    used = deletion_record(directory, preview_id, "used")
    try:
        _ = file.rename(used)
    except FileNotFoundError as error:
        raise Refused(1, "the deletion preview is missing or already used; create a new preview") from error
    try:
        return read_deletion_preview(used)
    finally:
        used.unlink()


def require_unused_branch(repo: Path, branch: str, tips: tuple[str, ...]) -> None:
    """Protect unit branches even when the checkout has gone."""
    from scripts.production import merge_group_record, staff

    try:
        snapshot = staff.authority_snapshot()
        if snapshot.completeness is staff.StaffCompleteness.INCOMPLETE:
            raise Refused(1, "the staff authority snapshot is incomplete")
        if reason := branch_keep_reason(repo, branch, snapshot):
            raise Refused(1, f"{branch}: {reason}")
    except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        raise Refused(1, f"cannot check staff: {error}") from error

    try:
        for group in merge_group_record.active().values():
            if group.step is merge_group_record.Step.DONE:
                continue
            for member in group.members:
                unit = member.row.unit
                if (branch == main_unit_branch(unit) or branch.startswith(f"{unit}-")
                        or member.row.commit in tips):
                    raise Refused(1, f"{branch}: {unit} has a row in unfinished merge group {group.group_id}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise Refused(1, f"cannot read the merge group: {error}") from error


def discarded_ref(branch: str, tip: str) -> str:
    return f"refs/rescue/discarded/{branch}/{tip[:12]}"


def restore_line(branch: str, tip: str, *, origin_kept: bool = False) -> str:
    """Name the hidden copy of a tip and the command that makes its branch again: on origin, or here if origin stays."""
    command = ["git", "branch", branch, tip] if origin_kept else ["git", "push", "origin", f"{tip}:refs/heads/{branch}"]
    return f"{discarded_ref(branch, tip)}: " + shlex.join(command)


def rescue_git(repo: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Keep rescue refs and object checks in the selected repository."""
    environment = checkout_git_environment()
    environment.update(GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE=os.devnull, GIT_NO_LAZY_FETCH="1")
    return git(repo, *arguments, check=check, env=environment)


def check_discard_ref(repo: Path, branch: str, tip: str) -> None:
    ref = discarded_ref(branch, tip)
    if (rescue_git(repo, "symbolic-ref", "-q", ref, check=False).returncode != 1
            or rescue_git(repo, "show-ref", "--verify", "--hash", ref).stdout.strip() != tip):
        raise Refused(1, f"{ref} does not hold {tip}")
    if rescue_git(repo, "cat-file", "-t", tip).stdout.strip() != "commit":
        raise Refused(1, f"{tip} is not a commit")
    _ = rescue_git(repo, "rev-list", "--objects", "--quiet", "--missing=error", tip, "--")


def restore_lines(branch: str, tips: tuple[str, ...], *, origin_kept: bool = False) -> str:
    """The restore line of each saved tip, to add after the line of the removal."""
    return "".join(f"\n{restore_line(branch, tip, origin_kept=origin_kept)}" for tip in tips)


def save_discard_tips(repo: Path, branch: str, tips: tuple[str, ...], url: str) -> None:
    """Keep each tip and its history under a hidden ref, and read each one back. Refuse if a tip is not saved."""
    from scripts.lib import origin_deletion

    if not tips:
        return
    require_complete_store(repo)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return rescue_git(repo, *args)

    for tip in tips:
        if rescue_git(repo, "--no-lazy-fetch", "cat-file", "-e", tip, check=False).returncode:
            if not url:
                raise Refused(1, f"the repository lacks commit {tip}")
            _ = origin_deletion.fetch_without_refs(run, url, tip)
    for tip in tips:
        ref = discarded_ref(branch, tip)
        if not ref_exists(repo, ref):
            _ = rescue_git(repo, "update-ref", "--no-deref", ref, tip, "0" * len(tip))
        check_discard_ref(repo, branch, tip)


def save_tips_off_main(repo: Path, branch: str, tips: tuple[str, ...], url: str) -> str:
    """Save each tip that origin main, as this repository last read it, does not contain; return the restore lines."""
    off_main = tuple(tip for tip in distinct_tips(*tips)
                     if rescue_git(repo, "merge-base", "--is-ancestor", tip, "refs/remotes/origin/main",
                                   check=False).returncode)
    save_discard_tips(repo, branch, off_main, url)
    return restore_lines(branch, off_main)


def ref_exists(repo: Path, ref: str) -> bool:
    result = rescue_git(repo, "show-ref", "--exists", ref, check=False)
    if result.returncode not in (0, 2):
        raise Refused(1, failure_detail(result))
    return result.returncode == 0


def require_complete_store(repo: Path) -> None:
    if rescue_git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        raise Refused(1, "cannot verify the full history in a shallow repository")
    if os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES") or any(
            line.startswith("alternate:") for line in rescue_git(repo, "count-objects", "-v").stdout.splitlines()):
        raise Refused(1, "cannot preserve the commits in a repository with an alternate object store")


def discard_branch(word: str, branch: str, approved: set[str]) -> None:
    from scripts.lib import origin_deletion

    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", word):
        raise Refused(1, "give a repository word")
    repo = main_checkout_for_word(word)
    length = 64 if git(repo, "rev-parse", "--show-object-format").stdout.strip() == "sha256" else 40
    if not approved or any(not re.fullmatch(rf"[0-9a-f]{{{length}}}", tip) or not tip.strip("0") for tip in approved):
        raise Refused(1, "--tip needs a full commit id")
    ref = f"refs/heads/{branch}"
    with move_lock():
        identity = branch_only_identity(None, repo, ref)
        origin = branch_only_origin(repo, ref, all_heads=False)
        local = identity.get("local_commit", "")
        for place, commit in (("local", local), ("origin", origin.tip)):
            if commit and commit not in approved:
                raise Refused(1, f"{branch}: the {place} tip {commit} is not approved")
        tips = distinct_tips(local, origin.tip)
        require_unused_branch(repo, branch, tips)
        require_complete_store(repo)
        saved: list[str] = []
        for tip in sorted(approved.difference(tips)):
            if ref_exists(repo, discarded_ref(branch, tip)):
                check_discard_ref(repo, branch, tip)
                saved.append(tip)
            elif not tips:
                raise Refused(1, f"{branch}: no local or origin branch and no rescue ref for {tip}")
        if not tips:
            print(f"{branch}: no local or origin branch remains")
        else:
            save_discard_tips(repo, branch, tips, origin.push_url)
            if branch_only_identity(None, repo, ref) != identity:
                raise Refused(1, f"{branch}: the local branch changed before removal")
            require_unused_branch(repo, branch, tips)
            record_discard(branch, local, origin.tip)
            if origin.tip:
                result = origin_deletion.delete(repo, "origin", ref, origin.tip, expected_push_url=origin.push_url)
                if isinstance(result, origin_deletion.Kept):
                    raise Refused(1, result.reason)
            if local:
                if branch_only_identity(None, repo, ref) != identity:
                    raise Refused(1, f"{branch}: the local branch changed during removal")
                if origin.tip:
                    require_unused_branch(repo, branch, tips)
                check_discard_ref(repo, branch, local)
                _ = git(repo, "update-ref", "--no-deref", "-d", ref, local)
            print(f"Removed branch {branch}")
        if not ref_exists(repo, ref):
            _remove_branch_config(repo, branch)
        for tip in (*tips, *saved):
            print(restore_line(branch, tip))


def delete_branch_only(directory: Path, preview_id: str, path: Path | None, repo: Path, ref: str) -> None:
    from scripts.production import production_doc

    if path is not None:
        production_doc.require_removable_checkout(path, repo, ref.removeprefix("refs/heads/"))
    preview = take_deletion_preview(directory, preview_id, automatic=False)
    if preview["scope"] != "branch-only":
        raise Refused(1, "create and confirm a branch-only preview")
    identity = branch_only_identity(path, repo, ref)
    if preview["local"] != identity:
        raise Refused(1, "the local branch identity changed after preview")
    repo = Path(identity["repository"])
    with move_lock() if path is None else nullcontext():
        branch = ref.removeprefix("refs/heads/")
        tips = distinct_tips(identity.get("local_commit", ""), preview["origin_commit"])
        require_unused_branch(repo, branch, tips)
        saved = f"Saved the commits of {branch}." + restore_lines(branch, tips)
        if path is not None:
            save_discard_tips(repo, branch, tips, preview["push_url"])
            print(saved)
        else:
            from scripts.lib import origin_deletion

            origin = branch_only_origin(repo, ref, all_heads="local_status" in identity)
            if (origin.push_url, origin.tip) != (preview["push_url"], preview["origin_commit"]):
                raise Refused(1, "the origin branch or push destination changed after preview")
            if "local_status" in identity:
                _ = origin.require_holder(repo, ref)
            if branch_only_identity(None, repo, ref) != identity:
                raise Refused(1, "the local branch identity changed after preview")
            save_discard_tips(repo, branch, tips, origin.push_url)
            print(saved)
            # A dash in discarded.log means that the local branch was absent.
            record_discard(branch, identity.get("local_commit", "-"), origin.tip)
            if origin.tip:
                result = origin_deletion.delete(repo, "origin", ref, origin.tip, expected_push_url=origin.push_url)
                if isinstance(result, origin_deletion.Kept):
                    raise Refused(1, result.reason)
                if "local_status" in identity:
                    print(f"Deleted origin ref {ref}.")
                    return
                require_unused_branch(repo, branch, tips)
                if branch_only_identity(None, repo, ref) != identity:
                    raise Refused(1, "the local branch changed during origin deletion")
        if "local_commit" in identity:
            _ = git(repo, "update-ref", "--no-deref", "-d", ref, identity["local_commit"])
    print(f"Deleted local ref {ref}.")


def consume_deletion(directory: Path, preview_id: str, path: Path, repo: Path, branch: str, *,
                     automatic: bool) -> tuple[CheckedLocalTip, OriginBranchAbsent | OriginBranchRetained | CheckedOriginTip]:
    preview = take_deletion_preview(directory, preview_id, automatic=automatic)
    if preview["scope"] == "branch-only":
        raise Refused(1, "use the branch-only deletion command")
    identity = deletion_local_identity(path, repo, branch)
    if preview["local"] != identity or preview["remote_ref"] != identity["branch_ref"]:
        raise Refused(1, "the local worktree identity changed after preview")
    if preview["has_uncommitted"] or git(path, "status", "--porcelain", "--untracked-files=all").stdout:
        raise Refused(1, "the worktree has uncommitted changes; create a new preview")
    local = CheckedLocalTip(identity["local_commit"])
    if automatic:
        if not preview["cleanup"]:
            raise Refused(1, "the preview requires confirmation")
        checked = check_local_cleanup(path.resolve())
        if isinstance(checked, Kept):
            raise Refused(1, checked.reason)
        if checked[0] != local:
            raise Refused(1, "the local branch changed after preview")
    action = preview["origin_action"]
    if action == "keep":
        return local, OriginBranchRetained(preview["retention_reason"])
    if action == "absent":
        return local, OriginBranchAbsent()
    if action != "delete":
        raise Refused(1, "invalid origin action in deletion preview")
    url = single_push_url(tuple(preview["push_urls"]))
    return local, CheckedOriginTip(preview["origin_commit"], url)


def print_retirement(local: CheckedLocalTip, origin: OriginBranchAbsent | OriginBranchRetained | CheckedOriginTip) -> None:
    print(local.sha)
    if isinstance(origin, CheckedOriginTip):
        print("delete", origin.sha, origin.push_url, sep="\n")
    elif isinstance(origin, OriginBranchRetained):
        print("keep", " ".join(origin.reason.splitlines()), sep="\n")
    else:
        print("absent")

class _FinishedWorktrees(Protocol):
    def make_refusal(self, repo: str, unit: str, short_name: str, snapshot: staff.StaffSnapshot) -> str: ...

    def finish_command(self, path: Path, *, discard: bool = False) -> int: ...


def _finished_worktrees() -> _FinishedWorktrees:
    """Load finished_worktrees at the time of use: it imports this module."""
    return cast(_FinishedWorktrees, cast(object, import_module("scripts.worktree.finished_worktrees")))


def main() -> int:
    from scripts.agents import remote
    from scripts.production import staff

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("make")
    _ = create.add_argument("repo")
    _ = create.add_argument("unit")
    _ = create.add_argument("short_name", metavar="short-name")
    move = commands.add_parser("move")
    _ = move.add_argument("path", type=Path)
    _ = move.add_argument("unit")
    _ = move.add_argument("short_name", metavar="short-name")
    flat = commands.add_parser("next-flat", help="show one old worktree path and its fix")
    _ = flat.add_argument("--json", action="store_true")
    rename = commands.add_parser("rename-branch")
    _ = rename.add_argument("path", nargs="?", type=Path)
    _ = rename.add_argument("--check", action="store_true")
    repair_branch = commands.add_parser("record-branch")
    _ = repair_branch.add_argument("path", type=Path)
    finish = commands.add_parser("finish", help="remove a finished worktree, its build output and its branches")
    _ = finish.add_argument("path", type=Path, nargs="?")
    _ = finish.add_argument("--repo", metavar="WORD")
    _ = finish.add_argument("--branch", metavar="NAME")
    _ = finish.add_argument("--tip", metavar="COMMIT", action="append")
    _ = finish.add_argument("--discard", action="store_true",
                            help="drop the uncommitted work and the branch work that is not on main")
    remove = commands.add_parser("remove")
    _ = remove.add_argument("path", type=Path)
    _ = remove.add_argument("--repo", metavar="WORD", help="select the repository by name (default: use the path)")
    _ = remove.add_argument("--force", action="store_true")
    retire_unit = commands.add_parser("retire")
    _ = retire_unit.add_argument("unit")
    migration = commands.add_parser("migrate")
    selection = migration.add_mutually_exclusive_group()
    _ = selection.add_argument("--all", dest="scope", action="store_const", const=MigrationScope.ALL,
                               default=MigrationScope.LISTED, help="select all worktrees")
    _ = selection.add_argument("--repo", help="select one repository by its repo word: its main checkout, worktrees, scratch clones and saved moves")
    _ = migration.add_argument("--host", choices=("mac",),
                               help="hold the Mac claim on natedev and run migrate --repo on the Mac")
    _ = migration.add_argument("--list", type=Path, help="select worktrees or supply names for --all or --repo")
    _ = migration.add_argument("--dry-run", action="store_true")
    links = commands.add_parser("old-links")
    _ = links.add_argument("--remove-unused", action="store_true")
    check_cleanup = commands.add_parser("cleanup")
    _ = check_cleanup.add_argument("path")
    _ = check_cleanup.add_argument("--checked-tips", action="store_true")
    protection = commands.add_parser("protect-deletion")
    _ = protection.add_argument("path")
    _ = protection.add_argument("branch")
    _ = protection.add_argument("repository")
    preview = commands.add_parser("deletion-preview")
    _ = preview.add_argument("path", type=Path)
    _ = preview.add_argument("directory", type=Path)
    _ = preview.add_argument("ttl", type=int)
    path_help = "Omit the path to discard both local and origin refs."
    branch_preview = commands.add_parser("branch-only-preview")
    _ = branch_preview.add_argument("path", type=Path, nargs="?", help=path_help)
    _ = branch_preview.add_argument("repository", type=Path)
    _ = branch_preview.add_argument("ref")
    _ = branch_preview.add_argument("directory", type=Path)
    _ = branch_preview.add_argument("ttl", type=int)
    branch_delete = commands.add_parser("delete-branch-only")
    _ = branch_delete.add_argument("directory", type=Path)
    _ = branch_delete.add_argument("preview_id")
    _ = branch_delete.add_argument("path", type=Path, nargs="?", help=path_help)
    _ = branch_delete.add_argument("repository", type=Path)
    _ = branch_delete.add_argument("ref")
    confirm = commands.add_parser("confirm-deletion")
    _ = confirm.add_argument("directory", type=Path)
    _ = confirm.add_argument("preview_id")
    consume = commands.add_parser("consume-deletion")
    _ = consume.add_argument("directory", type=Path)
    _ = consume.add_argument("preview_id")
    _ = consume.add_argument("path", type=Path)
    _ = consume.add_argument("repository", type=Path)
    _ = consume.add_argument("branch")
    _ = consume.add_argument("--automatic", action="store_true")
    release = commands.add_parser("release-pair")
    _ = release.add_argument("path")
    retarget = commands.add_parser("cargo-liner-target")
    _ = retarget.add_argument("repository")
    _ = retarget.add_argument("integration_branch")
    _ = retarget.add_argument("receipt")
    _ = retarget.add_argument("--reverse", action="store_true")
    arguments = parser.parse_args()
    command = cast(str, arguments.command)
    if command in ("deletion-preview", "branch-only-preview", "confirm-deletion", "consume-deletion", "delete-branch-only"):
        from scripts.production import production_doc

        try:
            directory = cast(Path, arguments.directory)
            if command == "deletion-preview":
                print(json.dumps(deletion_preview(cast(Path, arguments.path), directory, cast(int, arguments.ttl))))
            elif command == "branch-only-preview":
                print(json.dumps(branch_only_preview(cast(Path | None, arguments.path), cast(Path, arguments.repository),
                                                     cast(str, arguments.ref), directory, cast(int, arguments.ttl))))
            elif command == "delete-branch-only":
                delete_branch_only(directory, cast(str, arguments.preview_id), cast(Path | None, arguments.path),
                                   cast(Path, arguments.repository), cast(str, arguments.ref))
            elif command == "confirm-deletion":
                confirm_deletion(directory, cast(str, arguments.preview_id))
                print("Confirmation recorded.")
            else:
                local, origin = consume_deletion(directory, cast(str, arguments.preview_id),
                                                 cast(Path, arguments.path), cast(Path, arguments.repository),
                                                 cast(str, arguments.branch), automatic=cast(bool, arguments.automatic))
                print_retirement(local, origin)
        except (Refused, production_doc.ProductionPathsError, OSError, ValueError, KeyError, TypeError) as error:
            if command in ("deletion-preview", "branch-only-preview"):
                print(json.dumps({"status": "error", "message": str(error)}))
            else:
                print(str(error), file=sys.stderr)
            return 1
        return 0
    if cast(str, arguments.command) == "cargo-liner-target":
        from scripts.production import production_doc

        try:
            count = retarget_cargo_liner_records(
                Path(cast(str, arguments.repository)).expanduser(), cast(str, arguments.integration_branch),
                Path(cast(str, arguments.receipt)).expanduser(), reverse=cast(bool, arguments.reverse))
        except (Refused, production_doc.Refusal, OSError, ValueError, KeyError, TypeError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print(f"updated {count} cargo-liner worktree records")
        return 0
    if cast(str, arguments.command) == "protect-deletion":
        from scripts.production import production_doc

        try:
            branch = cast(str, arguments.branch)
            production_doc.require_removable_checkout(
                Path(cast(str, arguments.path)), Path(cast(str, arguments.repository)), branch)
        except production_doc.ProductionPathsError as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0
    if cast(str, arguments.command) == "release-pair":
        release_worktree_pair(Path(cast(str, arguments.path)).absolute())
        return 0
    if cast(str, arguments.command) == "cleanup":
        from scripts.production import production_doc

        try:
            result = cleanup(Path(cast(str, arguments.path)).expanduser().resolve())
        except (Refused, production_doc.ProductionPathsError, OSError, ValueError, KeyError, TypeError) as error:
            print(str(error), file=sys.stderr)
            return 2
        if isinstance(result, Kept):
            print(result.reason)
            return 1
        if cast(bool, arguments.checked_tips):
            print_retirement(result.local, result.origin)
        else:
            print("cleanup: all work is on the target branch")
        return 0
    try:
        match cast(str, arguments.command):
            case "next-flat":
                next_flat(as_json=cast(bool, arguments.json))
            case "migrate":
                scope = cast(MigrationScope, arguments.scope)
                list_file = cast(Path | None, arguments.list)
                repo = cast(str | None, arguments.repo)
                if cast(str | None, arguments.host) is not None:
                    if repo is None or list_file is not None:
                        migration.error("--host needs --repo WORD and takes no --list")
                    if remote.local_machine() != staff.OWNER_MACHINE:
                        migration.error("--host runs on natedev only")
                    return migrate_on_mac(repo, dry_run=cast(bool, arguments.dry_run))
                if repo is not None:
                    scope = MigrationScope.REPOSITORY
                elif scope is MigrationScope.LISTED and list_file is None:
                    migration.error("specify --list FILE, --all or --repo WORD")
                return migrate_worktrees(list_file, scope=scope, repo=repo or "", dry_run=cast(bool, arguments.dry_run))
            case "old-links":
                for link in old_worktree_links(remove_unused=cast(bool, arguments.remove_unused)):
                    users = ", ".join(session.identity for session in link.sessions) or "no known sessions"
                    status = "removed" if link.removed else "kept"
                    uncertainty = f"; unreadable: {', '.join(link.unreadable)}" if link.unreadable else ""
                    print(f"{status} {link.old} -> {link.new} | {users}{uncertainty}")
            case "remove":
                path = cast(Path, arguments.path).expanduser().resolve()
                repo = cast(str | None, arguments.repo)
                if repo is None and not path.exists() and (record := checkout_record(path)) is not None:
                    repository = Path(record.repo).resolve()
                elif repo is None:
                    try:
                        checkout = git_files.at(path)
                    except git_files.GitFilesError as error:
                        raise ValueError(
                            f"{path}: not a Git checkout root. Give the checkout root, or use --repo WORD.") from error
                    repository = checkout.toplevel
                else:
                    repository = main_checkout_for_word(repo)
                    if not path.exists():
                        record = checkout_record(path)
                        if record is None:
                            if not _is_registered_worktree(path, repository):
                                raise ValueError(f"{path}: worktree is not registered in {repository}")
                        elif Path(record.repo).resolve() != repository:
                            raise ValueError(f"{path}: worktree belongs to another repository")
                remove_git_checkout(path, repository, force=cast(bool, arguments.force))
            case "retire":
                retire(cast(str, arguments.unit))
            case "make":
                repo, unit, short_name = cast(str, arguments.repo), cast(str, arguments.unit), cast(str, arguments.short_name)
                snapshot = make_staff_record()
                _ = require_make_owner(unit, snapshot)
                if refusal := _finished_worktrees().make_refusal(repo, unit, short_name, snapshot):
                    print(refusal, file=sys.stderr)
                    return 1
                print(make(repo, unit, short_name, snapshot))
            case "finish":
                finish_path = cast(Path | None, arguments.path)
                discard = cast(bool, arguments.discard)
                word = cast(str | None, arguments.repo)
                name = cast(str | None, arguments.branch)
                tips = cast(list[str] | None, arguments.tip)
                if finish_path is not None and word is None and name is None and tips is None:
                    return _finished_worktrees().finish_command(finish_path, discard=discard)
                if finish_path is not None or not discard or not word or not name or not tips:
                    finish.error("give a path or --discard --repo WORD --branch NAME --tip COMMIT")
                try:
                    discard_branch(word, name, {tip.lower() for tip in tips})
                except (Refused, OSError, ValueError, KeyError, TypeError, staff.StaffRefused,
                        subprocess.SubprocessError) as error:
                    print(" ".join(str(error).splitlines()), file=sys.stderr)
                    return 1
            case "move":
                with redirect_stdout(sys.stderr):
                    path = move_worktree(cast(Path, arguments.path), MoveRepository.FROM_ORIGIN,
                                         cast(str, arguments.unit), cast(str, arguments.short_name))
                print(path)
            case "rename-branch":
                return rename_branch(cast(Path | None, arguments.path), check=cast(bool, arguments.check))
            case "record-branch":
                old, new = record_branch(cast(Path, arguments.path))
                print(f"branch {old!r} -> {new!r}")
            case _:
                raise AssertionError("unknown worktree command")
    except Refused as error:
        print(str(error), file=sys.stderr)
        return error.code
    except (OSError, ValueError, KeyError, staff.StaffRefused, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
