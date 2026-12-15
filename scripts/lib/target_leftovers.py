"""List the parts of a Cargo target folder that no later build reads (List 2798).

Kind 1 is the old layout of a profile folder: deps/ and .fingerprint/. Cargo with
build-dir set writes build/<package>/<hash>/ instead. The parts are listed only when the
newest old-layout entry is older than the newest new-layout unit, so no build with an
older toolchain still writes them. examples/ stays: Cargo still copies example binaries there.
Kind 2 is each finished incremental session older than the newest finished session of its crate folder.
The unused-folder sweep lists each part through the removal guard. With removal.mode=remove it removes
each listed part under the Cargo locks of its output.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re

from scripts.lib import finished_output

OLD_LAYOUT_DIRS = ("deps", ".fingerprint")
NEW_LAYOUT_DIR = "build"
UNIT_HASH = re.compile(r"[0-9a-f]{16}")
SESSION_PREFIX = "s-"
WORKING_SESSION_SUFFIX = "-working"
PROFILE_DEPTH = 2


class Kind(Enum):
    OLD_LAYOUT = "kind 1: old Cargo layout; the newest build wrote build/<package>/<hash>"
    OLDER_SESSION = "kind 2: an older incremental session; a newer finished session replaces it"


@dataclass(frozen=True)
class Leftover:
    """One part of a target folder that no later build reads."""

    path: Path
    kind: Kind
    size: int


def leftovers(target: Path) -> tuple[Leftover, ...] | str:
    """Give the parts of one target folder that no later build reads, or the reason that it gives none."""
    found: list[Leftover] = []
    for profile in profile_folders(target):
        if busy := busy_lock(profile):
            return busy
        found.extend(old_layout(profile))
        incremental = profile / finished_output.INCREMENTAL_DIR
        for crate in _folders(incremental):
            found.extend(older_sessions(crate))
    return tuple(found)


def names_part(path: Path) -> bool:
    """Tell whether a path has the form of a kind 1 or kind 2 part."""
    return path.name in OLD_LAYOUT_DIRS or path.parent.parent.name == finished_output.INCREMENTAL_DIR


def typed_leftover(path: Path) -> Leftover | str:
    """Give the leftover that a typed path names, or the reason that the path is not one."""
    if not names_part(path):
        return "the path is no target folder part"
    if busy := busy_lock(part_profile(path)):
        return busy
    return locked_leftover(path)


def part_profile(path: Path) -> Path:
    """Give the profile folder of a path that names_part accepts."""
    return path.parent if path.name in OLD_LAYOUT_DIRS else path.parent.parent.parent


def locked_leftover(path: Path) -> Leftover | str:
    """Give the leftover that a typed path names while the caller holds the Cargo locks of its profile."""
    if path.name in OLD_LAYOUT_DIRS:
        parts = old_layout(path.parent)
    elif path.parent.parent.name == finished_output.INCREMENTAL_DIR:
        parts = older_sessions(path.parent)
    else:
        return "the path is no target folder part"
    return next((part for part in parts if part.path == path), "the newest build still reads this part")


def profile_folders(target: Path) -> Iterator[Path]:
    """Yield each folder that holds a Cargo lock, to the profile depth under target."""
    level = [target]
    for _ in range(PROFILE_DEPTH):
        level = [child for folder in level for child in _folders(folder)]
        for folder in level:
            if any(_is_file(folder / name) for name in finished_output.LOCK_NAMES):
                yield folder


def busy_lock(profile: Path) -> str:
    """Give the busy Cargo lock of a profile folder, or an empty string."""
    locks = finished_output.lock_trees([str(profile)])
    if isinstance(locks, finished_output.TargetLockBusy):
        return f"a build holds {locks.path}"
    finished_output.release(locks.held)
    return ""


def old_layout(profile: Path) -> tuple[Leftover, ...]:
    """Give the old-layout parts of a profile folder when the newest build wrote the new layout."""
    newest_unit = max((_newest_entry(unit) for unit in new_layout_units(profile)), default=None)
    if newest_unit is None:
        return ()
    parts = [(profile / name, *_measure(profile / name)) for name in OLD_LAYOUT_DIRS
             if (profile / name).is_dir() and not (profile / name).is_symlink()]
    if not parts or max(newest for _, _, newest in parts) >= newest_unit:
        return ()
    return tuple(Leftover(path, Kind.OLD_LAYOUT, size) for path, size, _ in parts)


def new_layout_units(profile: Path) -> Iterator[Path]:
    """Yield each build/<package>/<hash> unit folder of a profile folder."""
    for package in _folders(profile / NEW_LAYOUT_DIR):
        yield from (unit for unit in _folders(package) if UNIT_HASH.fullmatch(unit.name))


def older_sessions(crate: Path) -> tuple[Leftover, ...]:
    """Give the finished sessions of a crate folder that are older than its newest finished session."""
    finished = sorted(((folder.lstat().st_mtime_ns, folder) for folder in _folders(crate)
                       if folder.name.startswith(SESSION_PREFIX) and not folder.name.endswith(WORKING_SESSION_SUFFIX)))
    if not finished:
        return ()
    newest = finished[-1][0]
    return tuple(Leftover(folder, Kind.OLDER_SESSION, _measure(folder)[0])
                 for modified, folder in finished if modified < newest)


def _folders(path: Path) -> list[Path]:
    try:
        with os.scandir(path) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    except OSError:
        return []


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _newest_entry(folder: Path) -> int:
    """Give the newest change time of a folder and its direct entries, in nanoseconds."""
    newest = folder.lstat().st_mtime_ns
    with os.scandir(folder) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime_ns)
    return newest


def _measure(folder: Path) -> tuple[int, int]:
    """Give the allocated bytes and the newest change time, in nanoseconds, of a folder tree."""
    size = 0
    newest = folder.lstat().st_mtime_ns
    for parent, children, files in os.walk(folder):
        for name in (*children, *files):
            try:
                status = os.lstat(os.path.join(parent, name))
            except FileNotFoundError:
                continue
            size += status.st_blocks * 512
            newest = max(newest, status.st_mtime_ns)
    return size, newest
