"""Give a build folder that has no use mark its first mark, with the time of its last recorded build step."""
from __future__ import annotations

from collections.abc import Callable, Collection
from contextlib import ExitStack, closing
import fcntl
import os
from pathlib import Path
import sqlite3

from scripts.buildlog import index, step_outputs, store
from scripts.lib import build_folder_lock, build_folders, cargo_output, copy_record, finished_output, removal_guard
from scripts.lib.atomic_file import prepared_replacement


# The paths in a build folder whose times show a build. The empty name is the folder itself.
DATED_PATHS = ("", finished_output.RUSTC_INFO, "debug", "release")


def unmarked_outputs(root: Path) -> tuple[Path, ...]:
    """List each worktree output and main output with no use mark.

    A Verify output gets its mark only from Verify. Without the mark it stays.
    """
    # A folder in a per-repository folder is a part of that folder, not an output.
    fixed = frozenset(finished_output.fixed_build_folders(root))
    return tuple(path for path, form in build_folders.form_folders(root, removal_guard.PROTECTED_TOP)
                 if isinstance(form, (build_folders.WorktreeOutput, build_folders.MainOutput))
                 and path.parent not in fixed and path.parent.name != build_folder_lock.VERIFY_UNIT
                 and not copy_record.in_build_clone(path)
                 and not build_folders.in_source_checkout(path)
                 and not os.path.lexists(path / build_folders.COPY_USE_STAMP))


def linked_output(target: Path) -> Path:
    """Give the folder that the `target` link of a checkout names now. Give any other path unchanged."""
    if target.name != "target":
        return target
    try:
        return Path(os.readlink(target))
    except OSError:
        return target


def recorded_uses(folders: Collection[Path]) -> dict[Path, float]:
    """Give the end of the last recorded build step in each folder. Omit a folder that no step names."""
    # An old index can miss the last step of a folder, so only an index that is up to date gives a time.
    root = store.root()
    if not index.may_write(root) or not index.reader_update(root):
        raise index.IndexNotReady
    with closing(index.read_only()) as connection:
        ends = step_outputs.last_step_ends(connection, store.host_name())
    uses: dict[Path, float] = {}
    for target, ended in ends.items():
        # A link must name the whole output. A path below the output is a different target.
        output = linked_output(target)
        for folder in (target, *target.parents) if output == target else (output,):
            if folder in folders:
                uses[folder] = max(ended, uses.get(folder, ended))
    return uses


def newest_file_time(folder: Path, recorded: float) -> float:
    """Give the newest of the recorded time and the times of the dated paths."""
    newest = recorded
    for name in DATED_PATHS:
        try:
            newest = max(newest, (folder / name).lstat().st_mtime)
        except FileNotFoundError:
            continue
    return newest


def create_first_mark(folder: Path, modified: float) -> bool:
    """Publish an empty mark that has its time from the start. Return False when the folder has a mark.

    The temporary file is beside the folder, so a stop leaves the times in the folder unchanged. One rename
    publishes the mark, so a stop never leaves a mark with a second link.
    """
    with prepared_replacement(folder, "", mode=0o600) as temporary, ExitStack() as opened:
        os.utime(temporary, (modified, modified))
        parent = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY)
        _ = opened.callback(os.close, parent)
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        _ = opened.callback(os.close, directory)
        try:
            build_folders.rename_exclusive(parent, temporary.name, directory, build_folders.COPY_USE_STAMP)
        except FileExistsError:
            return False
        os.fsync(directory)
        return True


def mark_first_use(folder: Path, root: Path, recorded: float) -> bool:
    """Make the first mark under the folder lock. Return False when the folder has a mark now."""
    # The lock makes a missing parent folder, so a folder that is gone must stop here.
    if not removal_guard.is_real_directory(folder):
        raise FileNotFoundError("the build folder is gone")
    with build_folder_lock.hold_named_lock(
        folder, root, mode=fcntl.LOCK_EX, create=True,
        allocation_check=build_folders.allocation_parent_current,
        busy=BlockingIOError("the build folder is held"),
        changed=ValueError("the build folder lock changed"),
    ):
        # A build that started before this lock holds only the Cargo locks.
        cargo_locks = finished_output.lock_trees([str(folder), *cargo_output.build_trees(str(folder))])
        if isinstance(cargo_locks, finished_output.TargetLockBusy):
            raise BlockingIOError(f"the Cargo lock is busy: {cargo_locks.path}")
        try:
            if not removal_guard.is_real_directory(folder):
                raise FileNotFoundError("the build folder is gone")
            return create_first_mark(folder, newest_file_time(folder, recorded))
        finally:
            finished_output.release(cargo_locks.held)


def give_first_marks(root: Path, stop_requested: Callable[[], bool]) -> None:
    """Mark each unmarked output that the build record names. An output with no record stays unmarked.

    A failure keeps the folder unmarked, and the next full sweep tries again.
    """
    unmarked = unmarked_outputs(root)
    if not unmarked:
        return
    try:
        uses = recorded_uses(frozenset(unmarked))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"first marks: cannot read the build record: {removal_guard.single_line(error)}")
        return
    made = 0
    for folder, recorded in uses.items():
        if stop_requested():
            break
        try:
            made += mark_first_use(folder, root, recorded)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"first marks: {str(folder)!r} stays unmarked: {removal_guard.single_line(error)}")
    print(f"first marks: {made} made, {len(unmarked) - made} folders stay unmarked")
