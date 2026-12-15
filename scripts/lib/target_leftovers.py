"""List the parts of a Cargo target folder that no later build reads (List 2798).

Kind 1 is the old layout of a profile folder: deps/ and .fingerprint/. Cargo with
build-dir set writes build/<package>/<hash>/ instead. The parts are listed only when the
newest old-layout entry is older than the newest new-layout unit, so no build with an
older toolchain still writes them. examples/ stays: Cargo still copies example binaries there.
Kind 2 is each finished incremental session older than the newest finished session of its crate folder.
Kind 3 is each incremental crate folder and each build/<package>/<hash> unit whose newest mtime is older than the
sweep cutoff (folders.unused_days). The newest crate folder of each crate name and the newest unit of each package stay.
A crate name is the crate folder name without its last "-<hash>".
The unused-folder sweep lists each part through the removal guard. With removal.mode=remove it removes
each listed kind 1 and kind 2 part under the lease and Cargo locks of its output. A kind 3 part goes only with its
proof record (OLD_UNIT_RULE), under the Cargo locks of its profile.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re

from scripts.lib import finished_output, removal_proof

OLD_LAYOUT_DIRS = ("deps", ".fingerprint")
NEW_LAYOUT_DIR = "build"
UNIT_HASH = re.compile(r"[0-9a-f]{16}")
SESSION_PREFIX = "s-"
WORKING_SESSION_SUFFIX = "-working"
PROFILE_DEPTH = 2


class Kind(Enum):
    OLD_LAYOUT = "kind 1: old Cargo layout; the newest build wrote build/<package>/<hash>"
    OLDER_SESSION = "kind 2: an older incremental session; a newer finished session replaces it"
    OLD_UNIT = "kind 3: an unused crate folder or build unit; a newer one of the same name stays"


OLD_UNIT_RULE = removal_proof.RemovalProof("old-unit", "old-unit-removal-proof.json", frozenset({Kind.OLD_UNIT.value}))


@dataclass(frozen=True)
class Leftover:
    """One part of a target folder that no later build reads."""

    path: Path
    kind: Kind
    size: int


def leftovers(target: Path, cutoff: float) -> tuple[Leftover, ...] | str:
    """Give the parts of one target folder that no later build reads, or the reason that it gives none.

    The cutoff is the sweep cutoff in seconds since the epoch.
    """
    found: list[Leftover] = []
    for profile in profile_folders(target):
        if busy := busy_lock(profile):
            return busy
        found.extend(old_layout(profile))
        unused = old_units(profile, cutoff)
        found.extend(unused)
        # A kind 3 crate folder goes whole, so its sessions get no row of their own.
        gone = {part.path for part in unused}
        for crate in _folders(profile / finished_output.INCREMENTAL_DIR):
            if crate not in gone:
                found.extend(older_sessions(crate))
    return tuple(found)


def part_kind(path: Path) -> Kind | None:
    """Give the kind whose form a path has, or None."""
    if path.name in OLD_LAYOUT_DIRS:
        return Kind.OLD_LAYOUT
    if path.parent.parent.name == finished_output.INCREMENTAL_DIR:
        return Kind.OLDER_SESSION
    if path.parent.name == finished_output.INCREMENTAL_DIR and crate_name(path):
        return Kind.OLD_UNIT
    if path.parent.parent.name == NEW_LAYOUT_DIR and UNIT_HASH.fullmatch(path.name):
        return Kind.OLD_UNIT
    return None


def names_part(path: Path) -> bool:
    """Tell whether a path has the form of a target folder part."""
    return part_kind(path) is not None


def typed_leftover(path: Path, cutoff: float) -> Leftover | str:
    """Give the leftover that a typed path names, or the reason that the path is not one."""
    if not names_part(path):
        return "the path is no target folder part"
    if busy := busy_lock(part_profile(path)):
        return busy
    return locked_leftover(path, cutoff)


def part_profile(path: Path) -> Path:
    """Give the profile folder of a path that names_part accepts."""
    if path.name in OLD_LAYOUT_DIRS:
        return path.parent
    if path.parent.name == finished_output.INCREMENTAL_DIR:
        return path.parent.parent
    return path.parent.parent.parent


def locked_leftover(path: Path, cutoff: float) -> Leftover | str:
    """Give the leftover that a typed path names while the caller holds the Cargo locks of its profile."""
    match part_kind(path):
        case Kind.OLD_LAYOUT:
            parts = old_layout(path.parent)
        case Kind.OLDER_SESSION:
            parts = older_sessions(path.parent)
        case Kind.OLD_UNIT:
            return unused_member(path, cutoff)
        case None:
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


def crate_name(crate: Path) -> str:
    """Give the crate name of an incremental crate folder: its name without the last "-<hash>"."""
    return crate.name.rpartition("-")[0]


def old_units(profile: Path, cutoff: float) -> tuple[Leftover, ...]:
    """Give the crate folders and build units of a profile folder unused since the cutoff. The newest of each name stays."""
    groups: dict[str, list[Path]] = {}
    for crate in _folders(profile / finished_output.INCREMENTAL_DIR):
        if name := crate_name(crate):
            groups.setdefault(name, []).append(crate)
    found = [part for members in groups.values() for part in unused_members(members, cutoff)]
    for package in _folders(profile / NEW_LAYOUT_DIR):
        found.extend(unused_members([unit for unit in _folders(package) if UNIT_HASH.fullmatch(unit.name)], cutoff))
    return tuple(found)


def same_name(path: Path) -> list[Path]:
    """Give the other kind 3 folders that share the crate name or the package of a kind 3 path."""
    if path.parent.name == finished_output.INCREMENTAL_DIR:
        name = crate_name(path)
        siblings = [crate for crate in _folders(path.parent) if crate_name(crate) == name]
    else:
        siblings = [unit for unit in _folders(path.parent) if UNIT_HASH.fullmatch(unit.name)]
    return [sibling for sibling in siblings if sibling != path]


def unused_members(members: list[Path], cutoff: float) -> tuple[Leftover, ...]:
    """Give each member whose newest mtime is older than the cutoff and than the newest member. A tie stays."""
    if len(members) < 2:
        return ()
    try:
        measured = [(path, *_measure(path)) for path in members]
    except OSError:
        # A member that changes during the walk keeps the whole group.
        return ()
    limit = min(int(cutoff * 1_000_000_000), max(newest for _, _, newest in measured))
    return tuple(Leftover(path, Kind.OLD_UNIT, size) for path, size, newest in measured if newest < limit)


def unused_member(path: Path, cutoff: float) -> Leftover | str:
    """Give the kind 3 leftover of one path, or the reason that it stays. The walk stops at the first newer sibling."""
    try:
        size, newest = _measure(path)
        if newest >= int(cutoff * 1_000_000_000):
            return "a build used this part within folders.unused_days"
        # The sibling with the newest folder mtime is most often the newest one, so it is read first.
        for sibling in sorted(same_name(path), key=lambda folder: folder.lstat().st_mtime_ns, reverse=True):
            if _measure(sibling)[1] > newest:
                return Leftover(path, Kind.OLD_UNIT, size)
    except OSError as error:
        return f"cannot read the part or a sibling: {error.strerror}"
    return "the newest build still reads this part"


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
