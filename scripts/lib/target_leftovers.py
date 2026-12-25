"""List the parts of a Cargo target folder that no later build reads (List 2798).

Kind 1 is the old layout of a profile folder: deps/ and .fingerprint/. Cargo with
build-dir set writes build/<package>/<hash>/ instead. The parts are listed only when the
newest old-layout entry is older than the newest new-layout unit, so no build with an
older toolchain still writes them. examples/ stays: Cargo still copies example binaries there.
Kind 2 is each finished incremental session older than the newest finished session of its crate folder.
Kind 3 is each incremental crate folder and each build/<package>/<hash> unit whose newest mtime is older than the
sweep cutoff (folders.unused_days). The newest crate folder of each crate name and the newest unit of each package stay.
A crate name is the crate folder name without its last "-<hash>".
Cargo does not change a unit that a build uses again, so an old unit can be a part of the last build (List 6129).
A unit goes only when Cargo must build it again in any case; target_units holds that rule.
The unused-folder sweep lists each part through the removal guard. With removal.mode=remove it removes
each listed kind 1 and kind 2 part under the lease and Cargo locks of its output. A kind 3 part goes only with its
proof record (OLD_UNIT_RULE), under the Cargo locks of its profile.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import os
from pathlib import Path

from scripts.lib import finished_output, removal_guard, removal_proof
from scripts.lib.target_units import (
    FINGERPRINT_DIR, NEW_LAYOUT_DIR, UNIT_HASH, dependency_units, fingerprints, folders, must_build_again, new_layout_units,
    old_members, older_than, package_units, present_hashes, profile_folders,
)

OLD_LAYOUT_DIRS = ("deps", ".fingerprint")
SESSION_PREFIX = "s-"
WORKING_SESSION_SUFFIX = "-working"


class Kind(Enum):
    OLD_LAYOUT = "kind 1: old Cargo layout; the newest build wrote build/<package>/<hash>"
    OLDER_SESSION = "kind 2: an older incremental session; a newer finished session replaces it"
    OLD_UNIT = "kind 3: an unused crate folder or build unit; a newer one of the same name stays"


OLD_UNIT_RULE = removal_proof.RemovalProof("old-unit", "old-unit-removal-proof.json", frozenset({Kind.OLD_UNIT.value}))


@dataclass(frozen=True)
class Leftover:
    """One part of a target folder that no later build reads, with the walk that measured it."""

    path: Path
    kind: Kind
    size: int
    survey: removal_guard.Survey | None = None


# The walks of one sweep run, so a removal walks no sibling a second time (List 2901). None outside a sweep run.
WALKS: ContextVar[dict[Path, removal_guard.Survey] | None] = ContextVar("WALKS", default=None)


@dataclass
class Judgment:
    """What one judgment of a target folder found.

    waiting is the newest change time, in nanoseconds, of the kind 3 member that becomes older than the cutoff first.
    complete is False when a read failed or a stop signal ended a walk, so another judgment can find more.
    """

    parts: list[Leftover] = field(default_factory=list)
    waiting: int | None = None
    complete: bool = True

    def wait_for(self, newest: int) -> None:
        self.waiting = newest if self.waiting is None else min(self.waiting, newest)


def leftovers(target: Path, cutoff: float) -> tuple[Leftover, ...] | str:
    """Give the parts of one target folder that no later build reads, or the reason that it gives none.

    The cutoff is the sweep cutoff in seconds since the epoch.
    """
    found = judge(target, cutoff)
    return found if isinstance(found, str) else tuple(found.parts)


def judge(target: Path, cutoff: float) -> Judgment | str:
    """Judge one target folder, or give the reason that a build keeps it from a judgment."""
    judgment = Judgment()
    for profile in profile_folders(target):
        if busy := busy_lock(profile):
            return busy
        judgment.parts.extend(old_layout(profile, judgment))
        unused = old_units(profile, cutoff, judgment)
        judgment.parts.extend(unused)
        # A kind 3 crate folder goes whole, so its sessions get no row of their own.
        gone = {part.path for part in unused}
        for crate in folders(profile / finished_output.INCREMENTAL_DIR):
            if crate not in gone:
                judgment.parts.extend(older_sessions(crate, judgment))
    return judgment


def folder_times(target: Path) -> str:
    """Give a digest of the folder times that a build changes, or an empty string when a read fails or no profile exists.

    A build that adds, replaces or removes a unit, a crate session or a final file changes the time of its package
    folder, its crate folder or its profile folder. The read is short: it opens no unit and no session (List 2901).
    A build that writes only into a unit that exists can stay hidden here, so the daily cleanup does not use this.
    """
    times: list[object] = []
    profiles = list(profile_folders(target))
    try:
        for profile in profiles:
            _add_times(times, profile)
            for name in OLD_LAYOUT_DIRS:
                _add_times(times, profile / name)
            for name in (NEW_LAYOUT_DIR, finished_output.INCREMENTAL_DIR):
                _add_times(times, profile / name)
                for child in _present_folders(profile / name):
                    _add_times(times, child)
    except OSError:
        return ""
    return _digest(times) if profiles else ""


def member_times(path: Path) -> str:
    """Give a digest of the change times that the rule of one part reads: the part, its siblings and the Cargo records.

    The caller reads it before the rule runs without a Cargo lock, and again under the lock (List 2901). An equal digest
    proves that no build changed the part, a sibling or a Cargo record in between. It opens no file.
    """
    times: list[object] = []
    match part_kind(path):
        case Kind.OLD_LAYOUT:
            for name in OLD_LAYOUT_DIRS:
                _add_tree(times, path.with_name(name))
            for unit in new_layout_units(path.parent):
                _add_times(times, unit)
                for name in sorted(os.listdir(unit)):
                    _add_times(times, unit / name)
        case Kind.OLDER_SESSION:
            _add_tree(times, path)
            for session in _present_folders(path.parent):
                _add_times(times, session)
        case Kind.OLD_UNIT | None:
            _add_tree(times, path)
            for sibling in same_name(path):
                _add_times(times, sibling)
            if path.parent.parent.name == NEW_LAYOUT_DIR:
                for unit in dependency_units(part_profile(path)):
                    _add_tree(times, unit / FINGERPRINT_DIR)
    return _digest(times)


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


def locked_leftover(path: Path, cutoff: float, found: removal_guard.Survey | None = None) -> Leftover | str:
    """Give the leftover that a typed path names.

    The caller holds the Cargo locks of its profile, or compares member_times under them before it removes the part.
    found is the walk of the path that the caller made; with it, the rule does not walk the path.
    """
    match part_kind(path):
        case Kind.OLD_LAYOUT:
            parts = old_layout(path.parent, Judgment())
        case Kind.OLDER_SESSION:
            # The rule reads only folder times; a caller with its own walk needs no session sizes.
            parts = older_sessions(path.parent, Judgment(), measured=found is None)
        case Kind.OLD_UNIT:
            return unused_member(path, cutoff, found)
        case None:
            return "the path is no target folder part"
    return next((part for part in parts if part.path == path), "the newest build still reads this part")


def busy_lock(profile: Path) -> str:
    """Give the busy Cargo lock of a profile folder, or an empty string."""
    locks = finished_output.lock_trees([str(profile)])
    if isinstance(locks, finished_output.TargetLockBusy):
        return f"a build holds {locks.path}"
    finished_output.release(locks.held)
    return ""


def old_layout(profile: Path, judgment: Judgment) -> tuple[Leftover, ...]:
    """Give the old-layout parts of a profile folder when the newest build wrote the new layout."""
    try:
        newest_unit = max((_newest_entry(unit) for unit in new_layout_units(profile)), default=None)
        if newest_unit is None:
            return ()
        parts = [(profile / name, _survey(profile / name)) for name in OLD_LAYOUT_DIRS
                 if (profile / name).is_dir() and not (profile / name).is_symlink()]
    except OSError:
        # A part or a unit that changes during the walk keeps both parts.
        judgment.complete = False
        return ()
    if not parts or max(found.newest for _, found in parts) >= newest_unit:
        return ()
    return tuple(Leftover(path, Kind.OLD_LAYOUT, found.size, found) for path, found in parts)


def older_sessions(crate: Path, judgment: Judgment, *, measured: bool = True) -> tuple[Leftover, ...]:
    """Give the finished sessions of a crate folder that are older than its newest finished session.

    With measured=False, no session is walked and each size is 0.
    """
    try:
        finished = sorted(((folder.lstat().st_mtime_ns, folder) for folder in folders(crate)
                           if folder.name.startswith(SESSION_PREFIX) and not folder.name.endswith(WORKING_SESSION_SUFFIX)))
    except OSError:
        # A session that goes during the read keeps each session.
        judgment.complete = False
        return ()
    if not finished:
        return ()
    newest = finished[-1][0]
    older = [folder for modified, folder in finished if modified < newest]
    if not measured:
        return tuple(Leftover(folder, Kind.OLDER_SESSION, 0) for folder in older)
    found: list[Leftover] = []
    for folder in older:
        try:
            walked = _survey(folder)
        except OSError:
            # A session that changes during the walk stays.
            judgment.complete = False
            continue
        found.append(Leftover(folder, Kind.OLDER_SESSION, walked.size, walked))
    return tuple(found)


def crate_name(crate: Path) -> str:
    """Give the crate name of an incremental crate folder: its name without the last "-<hash>"."""
    return crate.name.rpartition("-")[0]


def old_units(profile: Path, cutoff: float, judgment: Judgment) -> tuple[Leftover, ...]:
    """Give the crate folders of a profile folder unused since the cutoff, and its old units that Cargo must build again.

    The newest of each name stays.
    """
    groups: dict[str, list[Path]] = {}
    for crate in folders(profile / finished_output.INCREMENTAL_DIR):
        if name := crate_name(crate):
            groups.setdefault(name, []).append(crate)
    found = [part for members in groups.values() for part in unused_members(members, cutoff, judgment)]
    units = [part for package in folders(profile / NEW_LAYOUT_DIR)
             for part in unused_members(package_units(package), cutoff, judgment)]
    if units:
        try:
            present = present_hashes(profile)
            found.extend(part for part in units if must_build_again(fingerprints(part.path), present))
        except (OSError, ValueError):
            # A record that changes during the read, or that the rule cannot read, keeps each unit.
            judgment.complete = False
    return tuple(found)


def same_name(path: Path) -> list[Path]:
    """Give the other kind 3 folders that share the crate name or the package of a kind 3 path."""
    if path.parent.name == finished_output.INCREMENTAL_DIR:
        name = crate_name(path)
        siblings = [crate for crate in folders(path.parent) if crate_name(crate) == name]
    else:
        siblings = package_units(path.parent)
    return [sibling for sibling in siblings if sibling != path]


def unused_members(members: list[Path], cutoff: float, judgment: Judgment) -> tuple[Leftover, ...]:
    """Give each member whose newest mtime is older than the cutoff and than the newest member. A tie stays."""
    if len(members) < 2:
        return ()
    try:
        measured = {path: _survey(path) for path in members}
    except OSError:
        # A member that changes during the walk keeps the whole group.
        judgment.complete = False
        return ()
    changed = {path: found.newest for path, found in measured.items()}
    last = max(changed.values())
    for newest in changed.values():
        if newest < last and not older_than(newest, cutoff):
            judgment.wait_for(newest)
    return tuple(Leftover(path, Kind.OLD_UNIT, measured[path].size, measured[path]) for path in old_members(changed, cutoff))


def unused_member(path: Path, cutoff: float, found: removal_guard.Survey | None = None) -> Leftover | str:
    """Give the kind 3 leftover of one path, or the reason that it stays. The walk stops at the first newer sibling.

    found is the caller's walk of the path; without it, the path is walked here.
    """
    try:
        walked = found if found is not None else _survey(path)
        if not older_than(walked.newest, cutoff):
            return "a build used this part within folders.unused_days"
        # The sibling with the newest folder mtime is most often the newest one, so it is read first.
        for sibling in sorted(same_name(path), key=lambda folder: folder.lstat().st_mtime_ns, reverse=True):
            if _sibling_newest(sibling) > walked.newest:
                # The records are read again here: a build can restore a dependency after the list.
                if path.parent.parent.name == NEW_LAYOUT_DIR:
                    present = present_hashes(part_profile(path))
                    if not must_build_again(fingerprints(path), present):
                        return "a kept build can still use this part"
                return Leftover(path, Kind.OLD_UNIT, walked.size, walked)
    except OSError as error:
        return f"cannot read the part or a sibling: {error.strerror or error}"
    except ValueError as error:
        return f"cannot read a Cargo record: {error}"
    return "the newest build still reads this part"


def _survey(folder: Path) -> removal_guard.Survey:
    """Walk a folder tree once, and keep the walk for the rest of the sweep run."""
    found = removal_guard.survey(folder)
    if (walks := WALKS.get()) is not None:
        walks[folder] = found
    return found


def _sibling_newest(sibling: Path) -> int:
    """Give the newest change time of a sibling, from this sweep run's walk when the sibling kept its inode.

    The newest time of a folder tree does not go back while the folder keeps its inode: a new, changed or removed entry
    sets a change time of now. So an earlier walk can only say the sibling is older than it is, and the rule keeps the
    part in that case.
    """
    walks = WALKS.get()
    known = walks.get(sibling) if walks is not None else None
    if known is not None:
        info = sibling.lstat()
        if (info.st_dev, info.st_ino) == (known.root[0], known.root[1]):
            return known.newest
    return _survey(sibling).newest


def _present_folders(path: Path) -> list[Path]:
    """Give the folders of a path in name order, none for a missing path. A failed read raises OSError."""
    try:
        with os.scandir(path) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return []


def _digest(times: list[object]) -> str:
    return hashlib.sha256(json.dumps(times).encode()).hexdigest()


def _add_times(times: list[object], path: Path) -> None:
    """Add the identity, size and change times of one path, or its absence."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        stamp = None
    else:
        stamp = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    times.append((os.fsencode(path).hex(), stamp))


def _add_tree(times: list[object], path: Path) -> None:
    """Add the times of a path and of each entry below it, with no link followed."""
    _add_times(times, path)
    if path.is_symlink() or not path.is_dir():
        return
    for folder, children, files in os.walk(path, onerror=_raise):
        children.sort()
        for name in (*children, *sorted(files)):
            _add_times(times, Path(folder, name))


def _raise(error: OSError) -> None:
    raise error


def _newest_entry(folder: Path) -> int:
    """Give the newest change time of a folder and its direct entries, in nanoseconds."""
    newest = folder.lstat().st_mtime_ns
    with os.scandir(folder) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime_ns)
    return newest

