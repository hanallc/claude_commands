"""List the units of a Cargo target folder that no build can use again.

This file is the one source of the unit rule. The CI runner accounts start this file alone, so it may import only the
Python standard library. It must run with Python 3.9.

Cargo with build-dir set writes each unit in build/<package>/<hash>/ of a profile folder. Cargo does not change a unit
that a build uses again, so an old unit can be a part of the last build. A unit is of no use only when Cargo must build
it again in any case: each of its fingerprint records names a dependency that no unit of the profile holds now.
The newest unit of each package stays. A unit with no record stays. A record that the rule cannot read keeps each unit.
"""

from __future__ import annotations

import argparse
from collections.abc import Generator, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import cast

LOCK_NAMES = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")
NEW_LAYOUT_DIR = "build"
UNIT_HASH = re.compile(r"[0-9a-f]{16}")
FINGERPRINT_DIR = "fingerprint"
PROFILE_DEPTH = 2
DAY = 86400


@dataclass(frozen=True)
class Fingerprint:
    """One Cargo fingerprint record of a unit: its own hash and the hash of each dependency that it was built with."""

    own: str
    dependencies: frozenset[str]


@dataclass(frozen=True)
class UnusedUnit:
    """A unit that no build can use again.

    size is the allocated bytes that no earlier unit of the list has. newest is the newest change time in nanoseconds.
    """

    path: Path
    size: int
    newest: int


@dataclass(frozen=True)
class UnknownProfile:
    """A profile folder that keeps each unit, because the rule cannot read a part of it or of its host profile."""

    path: Path
    reason: str


@dataclass(frozen=True)
class UnusedUnits:
    units: tuple[UnusedUnit, ...]
    unknown: tuple[UnknownProfile, ...]


@dataclass(frozen=True)
class TargetBusy:
    """A Cargo lock of the target folder that this process cannot take."""

    lock: Path


@dataclass(frozen=True)
class FolderUse:
    """What one walk of a folder found: its newest change time in nanoseconds, and the allocated bytes of each inode."""

    newest: int
    blocks: dict[tuple[int, int], int]


@dataclass(frozen=True)
class ProfileUnits:
    """The records of each unit of a profile folder, and the walk of each old member of its packages."""

    records: dict[Path, tuple[Fingerprint, ...]]
    old: dict[Path, FolderUse]


def folders(path: Path) -> list[Path]:
    """Give the folders of a path in name order, with no link. A failed read gives none."""
    try:
        with os.scandir(path) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    except OSError:
        return []


def profile_folders(target: Path) -> Iterator[Path]:
    """Yield each folder that holds a Cargo lock, to the profile depth under target."""
    level = [target]
    for _ in range(PROFILE_DEPTH):
        level = [child for folder in level for child in folders(folder)]
        for folder in level:
            if any(_is_file(folder / name) for name in LOCK_NAMES):
                yield folder


def package_units(package: Path) -> list[Path]:
    """Give each unit folder of a build/<package> folder."""
    return [unit for unit in folders(package) if UNIT_HASH.fullmatch(unit.name)]


def new_layout_units(profile: Path) -> Iterator[Path]:
    """Yield each build/<package>/<hash> unit folder of a profile folder."""
    for package in folders(profile / NEW_LAYOUT_DIR):
        yield from package_units(package)


def fingerprints(unit: Path) -> tuple[Fingerprint, ...]:
    """Give the Cargo fingerprint records of a unit folder. A record in another form raises ValueError."""
    folder = unit / FINGERPRINT_DIR
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return ()
    found: list[Fingerprint] = []
    for name in sorted(name for name in names if name.endswith(".json")):
        record = cast(object, json.loads((folder / name).read_bytes()))
        dependencies = cast(dict[str, object], record).get("deps") if isinstance(record, dict) else None
        if not isinstance(dependencies, list):
            raise ValueError(f"no dependency list in {folder / name}")
        hashes: set[str] = set()
        for dependency in cast(list[object], dependencies):
            fields = cast(list[object], dependency) if isinstance(dependency, list) else []
            # A dependency is [package, crate name, public, hash].
            if len(fields) != 4 or type(value := fields[3]) is not int:
                raise ValueError(f"unknown dependency form in {folder / name}")
            # Cargo writes the hash of a record as the hexadecimal digits of its little-endian bytes.
            try:
                hashes.add(value.to_bytes(8, "little").hex())
            except OverflowError as error:
                raise ValueError(f"unknown dependency hash in {folder / name}") from error
        try:
            own = (folder / name.removesuffix(".json")).read_text(encoding="ascii")
        except FileNotFoundError:
            own = ""
        # Cargo empties this file while it builds the unit, so an empty one is no part that a build can use.
        if own and not UNIT_HASH.fullmatch(own):
            raise ValueError(f"unknown hash form in {folder / name}")
        found.append(Fingerprint(own, frozenset(hashes)))
    return tuple(found)


def used_profiles(profile: Path) -> tuple[Path, Path]:
    """Give the profile folders whose units a build in a profile folder can use: the folder and its host profile.

    A build with --target writes <target>/<triple>/<profile>, and its host units are in <target>/<profile>.
    For <target>/<profile> the second folder is beside the target. A link there also keeps each unit.
    Limit: a host unit that needs a unit of a --target profile (unstable Cargo artifact dependencies) is not seen.
    """
    return profile, profile.parent.parent / profile.name


def dependency_units(profile: Path) -> Iterator[Path]:
    """Yield each unit that a build in a profile folder can use."""
    for folder in used_profiles(profile):
        yield from new_layout_units(folder)


def present_hashes(profile: Path) -> frozenset[str]:
    """Give the fingerprint hash of each unit that a build in a profile folder can use."""
    return frozenset(record.own for unit in dependency_units(profile) for record in fingerprints(unit) if record.own)


def must_build_again(records: tuple[Fingerprint, ...], present: frozenset[str]) -> bool:
    """Tell whether each fingerprint record of a unit names a dependency that is gone. A unit with no record stays."""
    return bool(records) and all(record.dependencies - present for record in records)


def older_than(newest: int, cutoff: float) -> bool:
    """Tell whether a change time in nanoseconds is before a cutoff in seconds."""
    return newest < int(cutoff * 1_000_000_000)


def old_members(newest: Mapping[Path, int], cutoff: float) -> tuple[Path, ...]:
    """Give each member whose newest change time is before the cutoff and before the newest member. A tie stays."""
    last = max(newest.values(), default=0)
    return tuple(path for path, changed in newest.items() if changed < last and older_than(changed, cutoff))


def unused_units(target: Path, cutoff: float) -> UnusedUnits | TargetBusy:
    """Give each unit that no build can use again. The cutoff is in seconds since the epoch.

    A target that this process cannot read raises OSError.
    """
    with held_unused_units(target, cutoff) as found:
        return found


@contextmanager
def held_unused_units(target: Path, cutoff: float) -> Generator[UnusedUnits | TargetBusy]:
    """Give the unused units, and hold the Cargo locks of the target folder until the block ends.

    The block holds each Cargo lock file that exists in the profile folders at its start. A build that needs one of them
    waits, so the caller can remove the units there. A busy target holds no lock.
    A target that this process cannot read raises OSError, so a result with no units never means "not read".
    """
    if target.is_symlink() or not target.is_dir():
        raise NotADirectoryError(f"{target} is not a folder")
    # The "." entry opens only when this process can list the folder and enter it.
    os.scandir(os.path.join(target, ".")).close()
    with ExitStack() as held:
        profiles = tuple(profile_folders(target))
        for lock in (profile / name for profile in profiles for name in LOCK_NAMES):
            if not _take_lock(lock, held):
                held.close()
                yield TargetBusy(lock)
                return
        yield _find_unused(profiles, cutoff)


def _take_lock(path: Path, held: ExitStack) -> bool:
    """Take a Cargo lock without a wait, and tell whether it is taken or missing. A missing lock is not made."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    _ = held.callback(os.close, descriptor)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _find_unused(profiles: tuple[Path, ...], cutoff: float) -> UnusedUnits:
    """Make passes until a pass finds no more: a unit that needs an unused unit is also of no use."""
    read: dict[Path, ProfileUnits] = {}
    failed: dict[Path, str] = {}
    for folder in dict.fromkeys(used for profile in profiles for used in used_profiles(profile)):
        try:
            read[folder] = _read_profile(folder, cutoff)
        except (OSError, ValueError) as error:
            failed[folder] = str(error)
    unknown = tuple(UnknownProfile(profile, next(failed[used] for used in used_profiles(profile) if used in failed))
                    for profile in profiles if not failed.keys().isdisjoint(used_profiles(profile)))
    kept = {profile.path for profile in unknown}
    known = [profile for profile in profiles if profile not in kept]
    unused: dict[Path, FolderUse] = {}
    while True:
        found: dict[Path, FolderUse] = {}
        for profile in known:
            present = frozenset(record.own for used in used_profiles(profile)
                                for unit, records in read[used].records.items() if unit not in unused
                                for record in records if record.own)
            found.update((unit, use) for unit, use in read[profile].old.items()
                         if unit not in unused and must_build_again(read[profile].records[unit], present))
        if not found:
            return UnusedUnits(_sized(unused), unknown)
        unused.update(found)


def _sized(unused: dict[Path, FolderUse]) -> tuple[UnusedUnit, ...]:
    """Give the units in path order. A file with a name in two units counts for the first one only."""
    counted: set[tuple[int, int]] = set()
    units: list[UnusedUnit] = []
    for path, use in sorted(unused.items()):
        units.append(UnusedUnit(path, sum(size for inode, size in use.blocks.items() if inode not in counted), use.newest))
        counted.update(use.blocks)
    return tuple(units)


def _read_profile(profile: Path, cutoff: float) -> ProfileUnits:
    """Read each unit of a profile folder. A link or a failed read raises OSError, because it can hide a unit."""
    records: dict[Path, tuple[Fingerprint, ...]] = {}
    old: dict[Path, FolderUse] = {}
    _refuse_link(profile)
    for package in _all_folders(profile / NEW_LAYOUT_DIR):
        units = [unit for unit in _all_folders(package) if UNIT_HASH.fullmatch(unit.name)]
        for unit in units:
            _ = _all_folders(unit / FINGERPRINT_DIR)
            try:
                records[unit] = fingerprints(unit)
            except (ValueError, RecursionError) as error:
                raise ValueError(f"cannot read a Cargo record of {unit}: {error}") from error
        # The only unit of a package is its newest one, so it needs no walk.
        if len(units) > 1:
            uses = {unit: folder_use(unit) for unit in units}
            old.update((unit, uses[unit]) for unit in old_members({unit: use.newest for unit, use in uses.items()}, cutoff))
    return ProfileUnits(records, old)


def _refuse_link(path: Path) -> None:
    if path.is_symlink():
        raise OSError(f"{path} is a symbolic link")


def _all_folders(path: Path) -> list[Path]:
    """Give the folders of a path, none for a missing path. A failed read raises OSError.

    A path or an entry that is a link also raises OSError. The parent folders of the path get no test.
    """
    _refuse_link(path)
    try:
        with os.scandir(path) as entries:
            listed = list(entries)
    except FileNotFoundError:
        return []
    for entry in listed:
        if entry.is_symlink():
            raise OSError(f"{entry.path} is a symbolic link")
    return [Path(entry.path) for entry in listed if entry.is_dir(follow_symlinks=False)]


def folder_use(folder: Path) -> FolderUse:
    """Walk a folder tree with no link followed. A failed read raises OSError."""
    info = folder.lstat()
    newest = info.st_mtime_ns
    blocks = {(info.st_dev, info.st_ino): info.st_blocks * 512}
    waiting = [str(folder)]
    while waiting:
        with os.scandir(waiting.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                newest = max(newest, info.st_mtime_ns)
                blocks[info.st_dev, info.st_ino] = info.st_blocks * 512
                if stat.S_ISDIR(info.st_mode):
                    waiting.append(entry.path)
    return FolderUse(newest, blocks)


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def print_unused(target: Path, unused_days: float) -> None:
    """Print each unused unit, their sum and the size of the target folder, or the reason that there is no list.

    The locks are free before the first line. The complete size is measured with no lock, so a build can change it.
    """
    now = time.time()
    found = unused_units(target, now - unused_days * DAY)
    if isinstance(found, TargetBusy):
        print(f"busy: cannot take the Cargo lock {found.lock}")
        return
    for unit in found.units:
        days = (now - unit.newest / 1_000_000_000) / DAY
        print(f"{_mib(unit.size)}  {days:6.1f} days  {unit.path.relative_to(target)}")
    for profile in found.unknown:
        print(f"unknown: each unit of {profile.path.relative_to(target)} stays: {profile.reason}")
    print(f"{_mib(sum(unit.size for unit in found.units))}  {len(found.units)} unused units")
    try:
        print(f"{_mib(sum(folder_use(target).blocks.values()))}  complete target")
    except OSError as error:
        print(f"unknown: the size of the complete target: {error}")


def _mib(size: int) -> str:
    return f"{size / 2**20:10.1f} MiB"


def _days(text: str) -> float:
    """Read a number of days whose time in nanoseconds is finite."""
    days = float(text)
    if days < 0 or not math.isfinite(days * DAY * 1_000_000_000):
        raise ValueError(text)
    return days


class Arguments(argparse.Namespace):
    target: Path = Path()
    unused_days: float = 0


def main() -> int:
    parser = argparse.ArgumentParser(description="List the units of a Cargo target folder that no build can use again.")
    listing = parser.add_subparsers(required=True, metavar="list").add_parser("list", help="print the units; remove nothing")
    _ = listing.add_argument("target", type=Path)
    _ = listing.add_argument("--unused-days", type=_days, required=True, metavar="N",
                             help="list only units with no change in the last N days")
    arguments = parser.parse_args(namespace=Arguments())
    try:
        print_unused(arguments.target, arguments.unused_days)
    except OSError as error:
        print(error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
