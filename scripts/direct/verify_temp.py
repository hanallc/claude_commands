"""Prepare and remove the temporary folder for local Verify steps."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time
from types import FrameType

from scripts.lib import build_folder_lock, build_folders, testing_folders
from scripts.lib.process_group import send_process_group


def stop_verify_temp(signum: int, _frame: FrameType | None) -> None:
    """Stop allocation and give cleanup three seconds."""
    _ = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    _ = signal.alarm(3)
    raise SystemExit(128 + signum)


def restore_output(source: Path) -> bool:
    """Make a removed build folder again when the checkout's record still names it."""
    target = source / "target"
    if not target.is_symlink() or target.exists():
        return False
    # worktrees costs most of a start, and only a removed folder needs it.
    from scripts.worktree import worktrees
    layout = worktrees.worktree_output(source)
    if not isinstance(layout, worktrees.RecordedWorktreeOutput):
        return False
    output = worktrees.checked_output(layout)
    if target.readlink() != output:
        return False
    names = build_folders.checkout_publication_names(source, output)
    with build_folders.hold_publication_names(names):
        if worktrees.worktree_output(source) != layout:
            raise ValueError(f"{source}: the Verify assignment changed during publication lock acquisition")
        if not target.is_symlink() or target.readlink() != output or target.exists():
            return False
        worktrees.ensure_target_link(source, output)
    return True


def allocate(source: Path) -> int:
    """Hold the new folder until Verify takes its own lock."""
    _ = signal.signal(signal.SIGTERM, stop_verify_temp)
    if os.getpgrp() != os.getpid():
        os.setsid()
    with ExitStack() as held:
        try:
            source = source.resolve(strict=True)
            target = source / "target"
            # The folder can be removed while the step waits in the queue.
            _ = restore_output(source)
            if isinstance(build_folders.parse_form(source), build_folders.BuildCopy):
                lease = held.enter_context(build_folders.numbered_copy_use_lease(source))
                if isinstance(lease, build_folders.NumberedCopyUseRefused):
                    raise ValueError(lease.reason)
                if target.is_symlink():
                    raise ValueError(f"{target}: a numbered copy requires its own target directory")
            elif not (target.is_symlink() and target.is_dir()
                      and isinstance(build_folders.parse_form(target), (build_folders.WorktreeOutput, build_folders.MainOutput))):
                raise ValueError(f"{source}: no assigned build output")
            parent = testing_folders.prepare_test_runs_parent(source)
            request = build_folders.UniqueBuildFolder("r", build_folders.ExplicitBuildParent(parent))
            temporary = held.enter_context(build_folders.leased_build_folder(request))
            fcntl.flock(build_folders.build_folder_lock_fd(temporary), fcntl.LOCK_SH)
        except (OSError, ValueError, RuntimeError) as error:
            held.close()
            print("fallback " + " ".join(str(error).split()), flush=True)
            _ = sys.stdin.read(1)
            return 2
        print(f"ready {temporary}", flush=True)
        _ = sys.stdin.read(1)
    return 0


def claim(path: Path) -> None:
    """Lock the descriptor that Verify opened."""
    with build_folder_lock.folder_parent(path, path.parent, create=False) as directory:
        fcntl.flock(0, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if (not build_folder_lock.lock_current(path, directory, 0)
                or not stat.S_ISDIR(os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mode)):
            raise ValueError(f"{path}: the temporary folder changed")


def remove(path: Path) -> None:
    """Release Verify's flock and remove the folder when its locks are free."""
    with build_folders.authorized_removal_parent(path) as parent:
        if not build_folder_lock.lock_current(path, parent.directory, 0):
            raise ValueError(f"{path}: the temporary folder lock changed")
        expected = parent.check_entry(path.name)
        fcntl.flock(0, fcntl.LOCK_UN)
        _ = build_folders.remove_build_folder(path, parent=parent, expected=expected, wait=False, repair_access=True)


def wait_step_group(group: int) -> None:
    """Wait for the remaining live members of a step group."""
    while True:
        try:
            send_process_group(group, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        try:
            rows = subprocess.check_output(["ps", "-A", "-o", "pgid=", "-o", "stat="], text=True)
        except (OSError, subprocess.CalledProcessError):
            rows = f"{group} ?"
        if not any(parts[0] == str(group) and not parts[1].startswith("Z")
                   for line in rows.splitlines() if len(parts := line.split()) == 2):
            return
        time.sleep(0.05)


def main(words: list[str]) -> int:
    try:
        match words:
            case ["allocate", checkout]:
                return allocate(Path(checkout))
            case ["restore-output", checkout]:
                if restore_output(Path(checkout).resolve()):
                    print(f"verify.sh: made the removed build folder again for {checkout}", file=sys.stderr)
            case ["claim", folder]:
                claim(Path(folder))
            case ["remove", folder]:
                remove(Path(folder))
            case ["wait-group", group]:
                wait_step_group(int(group))
            case _:
                return 2
    except (OSError, ValueError, RuntimeError) as error:
        print(f"verify_temp: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
