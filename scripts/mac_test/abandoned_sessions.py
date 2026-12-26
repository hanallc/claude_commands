"""Remove abandoned compiler sessions before a Mac build."""

from contextlib import suppress
from pathlib import Path
import fcntl
import os
import shlex
import stat
import subprocess
import sys
import time

from scripts.lib import build_folder_lock, build_folders


_PRUNED_FOLDERS = {"deps", "build", ".fingerprint", "examples"}
_TARGET_ENV = "ABANDONED_SESSION_TARGET"
_RECORD = """
import os, sys, time
from scripts.lib.finished_output import record_sweep_removal

saved = record_sweep_removal(os.environ["ABANDONED_SESSION_TARGET"], "abandoned session",
                             int(sys.argv[1]), "partial", time.time())
sys.exit(0 if saved else 1)
"""
_REMOVE = """
import os, sys
if sys.version_info < (3, 12):
    sys.exit(125)
try:
    from scripts.mac_test.abandoned_sessions import remove_sessions
except ModuleNotFoundError as error:
    if error.name != "scripts":
        raise
    sys.exit(125)

remove_sessions(os.environ["ABANDONED_SESSION_TARGET"], int(sys.argv[1]))
"""


def removal_script(target: str, minutes: int) -> str:
    """Return a silent cleanup command for the caller's quoted target."""
    args = f'-B -c {shlex.quote(_REMOVE)} {minutes}'
    # Use the loaded scripts when the caller already supplied a Python path.
    return (
        f'( {_TARGET_ENV}={target}; export {_TARGET_ENV}; '
        f'if [ -z "${{PYTHONPATH:-}}" ]; then status=125; '
        f'else PYTHONSAFEPATH=1 python3 {args}; status=$?; fi; '
        f'if [ "$status" = 125 ]; then "$HOME/.claude/scripts/lib/py" {args}; fi; '
        ') >/dev/null 2>&1 || :'
    )


def _record_removal(path: Path, minutes: int) -> None:
    try:
        from scripts.lib import limit_stops

        limit_stops.record(limit_stops.ConfigLimit("mac_test", "abandoned_session_minutes"), minutes,
                           f"abandoned compiler session {path}")
    except Exception as error:
        with suppress(OSError, ValueError):
            print(f"limit stop not recorded: {path}: {error}", file=sys.stderr)


def _remove_old_sessions(parent: build_folders.AuthorizedRemovalParent, depth: int, cutoff: float, minutes: int) -> int:
    if not depth:
        return 0
    freed = 0
    for name in os.listdir(parent.directory):
        if name in _PRUNED_FOLDERS:
            continue
        with suppress(OSError):
            info = parent.check_entry(name)
            if not stat.S_ISDIR(info.st_mode):
                continue
            path = parent.path / name
            abandoned = name.startswith("s-") and name.endswith("-working") and info.st_mtime < cutoff
            if not abandoned:
                with parent.open_child(name, info) as child:
                    freed += _remove_old_sessions(child, depth - 1, cutoff, minutes)
                continue
            stem = path.with_name(name.removesuffix("-working"))
            lock = stem.name + ".lock"
            try:
                descriptor = build_folder_lock.open_lock(stem, parent.directory, create=True)
            except ValueError:
                continue
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                original_lock = os.fstat(descriptor)
                with parent.open_child(name, info) as session:
                    size = subprocess.run(["du", "-sk", str(session.path)], capture_output=True, text=True, check=False)
                if not os.path.samestat(original_lock, parent.check_entry(lock)):
                    continue
                tree = build_folders.CheckedRemovalTree(path, parent, info)
                tree.remove()
                _record_removal(path, minutes)
                if size.returncode == 0 and (blocks := size.stdout.split()) and blocks[0].isdecimal():
                    freed += int(blocks[0]) * 1024
                if os.path.samestat(original_lock, parent.check_entry(lock)):
                    os.unlink(lock, dir_fd=parent.directory)
            finally:
                os.close(descriptor)
    return freed


def remove_sessions(target: str, minutes: int) -> None:
    """Keep the target hold through deletion and recording."""
    from scripts.copies import copies

    path = Path(target).absolute()
    tree, boundary = copies.mirror_removal_location(path.parent)
    path = tree / path.name
    names = copies.mirror_publication_names(tree, path) or (build_folders.PublicationName(tree, path),)
    with build_folders.hold_publication_names(names):
        try:
            with build_folders.authorized_removal_parent(path, root=boundary) as parent:
                info = parent.check_entry(path.name)
                with parent.open_child(path.name, info) as directory:
                    # find -mmin +N selects ages of at least N plus one whole minute.
                    freed = _remove_old_sessions(directory, 5, time.time() - (minutes + 1) * 60, minutes)
        except FileNotFoundError:
            return
        if freed:
            # The recorder inherits the target hold. Close the mirror lease and path descriptors.
            shim = Path.home() / ".claude/scripts/lib/py"
            environment = {**os.environ, _TARGET_ENV: target,
                           "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
            _ = subprocess.Popen([str(shim), "-B", "-c", _RECORD, str(freed)],
                                 cwd="/", env=environment, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 pass_fds=build_folders.held_publication_descriptors())
