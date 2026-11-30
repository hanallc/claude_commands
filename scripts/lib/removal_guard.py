#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Check the path against the approved path templates before removal."""
from __future__ import annotations

if __name__ == "__main__":
    with open(__file__[:__file__.rfind("/") + 1] + "package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})
    from scripts.lib.removal_guard import main as _main

    raise SystemExit(_main())

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, cast, final

from scripts.buildlog.repository import repo_name
from scripts.lib import conf
from scripts.lib.atomic_file import (
    AtomicDurabilityUnconfirmed, TEMPORARY_NAME, remove_abandoned_temporary_file, write_text_atomic,
)
from scripts.lib.build_folder_lock import USER_REMOVAL_ROOTS
from scripts.production import staff

OWNER_MARKER = ".build-folder-owner.json"

PATH_TEMPLATES_KEY = "removal.path_templates"
CARGO_TAG = "CACHEDIR.TAG"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LEGACY_TOP = frozenset(("cargo", "paths", "claude", "hana-ci", "session"))
PROTECTED_TOP = LEGACY_TOP | USER_REMOVAL_ROOTS
RESERVED_UNIT_NAMES = frozenset(("main", "ci"))
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class UnknownMaker(Enum):
    NO_EVIDENCE = "no evidence identifies the maker"


type ManualReviewEvidence = Path | UnknownMaker
type Identity = tuple[int, int]


def identity(info: os.stat_result) -> Identity:
    return info.st_dev, info.st_ino


class RefusalReason(Enum):
    INVALID_ROOT = "unsafe build folder root"
    OUTSIDE_ROOT = "path does not match a removal path template"
    PROTECTED_PATH = "path is or contains the build root or the home folder"
    UNKNOWN_MAKER = UnknownMaker.NO_EVIDENCE.value
    MOUNT = "mount between the build root and the path, at the path, or below it"
    UNVERIFIED_PATH = "cannot verify the path"
    UNAVAILABLE_ROOTS = "cannot read the removal path templates"
    UNAVAILABLE_STAFF = "cannot read the staff record"
    UNAVAILABLE_MOUNTS = "cannot verify the mount table"


class Refused(Exception):
    def __init__(self, reason: RefusalReason, detail: str = "") -> None:
        self.reason: RefusalReason = reason
        detail = " ".join(detail.splitlines())
        super().__init__(f"{reason.value}: {detail}" if detail else reason.value)


class Form(Enum):
    SHORT = ("<repo>", "<unit>", "<short>")
    NUMBER = ("<repo>", "<unit>", "<number>")
    CI = ("<repo>", "ci", "<number>")
    EMPTY_UNIT = ("<repo>", "<unit>")
    EMPTY_REPO = ("<repo>",)
    MAIN = ("<repo>", "main")

    def matches(self, parts: Sequence[str], names: KnownNames) -> bool:
        if (len(parts) != len(self.value) or parts[0].casefold() in PROTECTED_TOP
                or not all(NAME.fullmatch(part) and ".." not in part for part in parts)):
            return False
        for token, part in zip(self.value, parts, strict=True):
            match token:
                case "<repo>":
                    allowed = part in names.repositories
                case "<unit>":
                    allowed = part.casefold() in names.units
                case "<number>":
                    allowed = part.isascii() and part.isdecimal()
                case "<short>":
                    allowed = not part.isdecimal()
                case _:
                    allowed = part.casefold() == token
            if not allowed:
                return False
        return True

    @property
    def empty(self) -> bool:
        return self in (Form.EMPTY_UNIT, Form.EMPTY_REPO)


@dataclass(frozen=True)
class KnownNames:
    repositories: frozenset[str]
    units: frozenset[str]

    def __post_init__(self) -> None:
        names = frozenset(name.casefold() for name in self.units) - RESERVED_UNIT_NAMES
        object.__setattr__(self, "units", names)


def known_names() -> KnownNames:
    try:
        rows = staff.snapshot().all_rows
    except (OSError, staff.StaffRefused) as error:
        raise Refused(RefusalReason.UNAVAILABLE_STAFF, str(error)) from error
    repositories: set[str] = set()
    for row in rows:
        if not isinstance(row.worktree, (staff.PresentWorktree, staff.RemovedWorktree)):
            continue
        if row.kind == "producer":
            repositories.add(row.worktree.path.name.removesuffix("-trunk"))
        if row.kind in ("producer", "unit") and (name := repo_name(str(row.worktree.path))):
            repositories.add(name)
    return KnownNames(frozenset(repositories), frozenset(row.name for row in rows if row.kind == "unit"))


@dataclass(frozen=True)
class Mounts:
    points: frozenset[Identity]
    ancestors: frozenset[Identity]


def mount_snapshot(reader: Callable[[], tuple[Path, ...]]) -> Mounts:
    try:
        paths = tuple(dict.fromkeys(reader()))
        if Path("/") not in paths or any(not point.is_absolute() for point in paths):
            raise ValueError("invalid mount table")
        points: set[Identity] = set()
        ancestors: set[Identity] = set()
        for path in paths:
            try:
                points.add(identity(path.stat()))
            except (PermissionError, FileNotFoundError):
                pass
            for parent in path.parents:
                try:
                    ancestors.add(identity(parent.stat()))
                except (PermissionError, FileNotFoundError):
                    continue
        return Mounts(frozenset(points), frozenset(ancestors))
    except (OSError, RuntimeError, ValueError) as error:
        raise Refused(RefusalReason.UNAVAILABLE_MOUNTS, str(error)) from error


@dataclass(frozen=True)
class CheckedEntry:
    path: Path
    parent: int
    name: str
    info: os.stat_result
    form: Form
    root: Path
    root_identity: Identity
    ancestors: tuple[tuple[int, str, Identity], ...]
    mount: str

    def recheck(self) -> None:
        """Verify the same directory entries below the build root."""
        if identity(self.root.stat()) != self.root_identity:
            raise ChangedEntry("the build root changed")
        for parent, name, expected in self.ancestors:
            require_identity(parent, name, expected)
        require_identity(self.parent, self.name, identity(self.info))


def mount_id(descriptor: int) -> str:
    if sys.platform != "linux":
        return ""
    with Path(f"/proc/self/fdinfo/{descriptor}").open() as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return line.partition(":")[2].strip()
    raise Refused(RefusalReason.UNAVAILABLE_MOUNTS, "the descriptor mount ID is missing")


def require_identity(parent: int, name: str, expected: Identity) -> None:
    if identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != expected:
        raise ChangedEntry(f"entry changed before removal: {name}")


def remove_checked_entry(parent: int, path: Path, expected: os.stat_result, *,
                         compare_stamp: bool = True,
                         staged: Callable[[Path, Path], None] | None = None) -> None:
    """Capture the current name and remove it only if its identity matches."""
    from scripts.lib import session_move

    name = path.name
    hidden = f".removal-{secrets.token_hex(16)}"
    os.mkdir(hidden, mode=0o700, dir_fd=parent)
    try:
        private = os.open(hidden, DIRECTORY_FLAGS, dir_fd=parent)
        try:
            if mount_id(private) != mount_id(parent):
                raise Refused(RefusalReason.MOUNT, str(path))
            if staged is not None:
                staged(path, path.parent / hidden / name)
            os.rename(name, name, src_dir_fd=parent, dst_dir_fd=private)
            try:
                found = os.stat(name, dir_fd=private, follow_symlinks=False)
                # The rename changes ctime.
                if (identity(found) != identity(expected)
                        or compare_stamp and _stamp(found)[:-1] != _stamp(expected)[:-1]):
                    raise ChangedEntry(f"entry changed before removal: {path}")
                if staged is not None:
                    os.fsync(private)
                    os.fsync(parent)
                if stat.S_ISDIR(found.st_mode):
                    os.rmdir(name, dir_fd=private)
                else:
                    os.unlink(name, dir_fd=private)
                if staged is not None:
                    os.fsync(private)
            except BaseException:
                try:
                    session_move.rename_exclusive(private, name, parent, name)
                except FileNotFoundError:
                    pass
                except (OSError, ValueError) as error:
                    raise ChangedEntry(f"{path}: kept at {path.parent / hidden / name}: {error}") from error
                raise
        finally:
            os.close(private)
    finally:
        try:
            os.rmdir(hidden, dir_fd=parent)
        except OSError:
            # A failed restore leaves the captured entry in the private directory.
            pass


def is_real_directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def review_evidence(path: Path) -> ManualReviewEvidence:
    """Find a marker to show on a manual review row."""
    sidecar = path.with_name(f".{path.name}{OWNER_MARKER}")
    for marker in (path / OWNER_MARKER, path / CARGO_TAG, path / ".rustc_info.json", sidecar):
        try:
            info = os.lstat(marker)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISREG(info.st_mode):
            return marker
    return UnknownMaker.NO_EVIDENCE


@dataclass(frozen=True)
class RemovalGuard:
    home: Path
    root: Path
    root_identity: Identity
    protected: frozenset[Identity]
    forms: tuple[Form, ...]
    names: KnownNames
    mounts: Mounts

    def matching_form(self, parts: Sequence[str]) -> Form:
        if form := next((form for form in self.forms if form.matches(parts, self.names)), None):
            return form
        raise Refused(RefusalReason.OUTSIDE_ROOT)

    def checked_location(self, path: Path) -> tuple[Path, Form]:
        if not path.is_absolute() or ".." in path.parts:
            raise Refused(RefusalReason.OUTSIDE_ROOT, str(path))
        if path.is_relative_to(self.root):
            parts = path.relative_to(self.root).parts
            if parts and parts[0].casefold() in USER_REMOVAL_ROOTS:
                raise Refused(RefusalReason.OUTSIDE_ROOT, str(path))
        try:
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(self.root):
                if identity(resolved.stat()) in self.protected:
                    raise Refused(RefusalReason.PROTECTED_PATH)
                raise Refused(RefusalReason.OUTSIDE_ROOT)
            if resolved == self.root:
                raise Refused(RefusalReason.PROTECTED_PATH)
            if path != resolved:
                raise Refused(RefusalReason.UNVERIFIED_PATH, "the requested path has a link or alias")
            return resolved, self.matching_form(resolved.relative_to(self.root).parts)
        except (OSError, RuntimeError, ValueError) as error:
            raise Refused(RefusalReason.UNVERIFIED_PATH, str(error)) from error

    @contextmanager
    def check(self, path: Path) -> Generator[CheckedEntry]:
        """Hold the checked parent until the caller finishes with the entry."""
        resolved, form = self.checked_location(path)
        with ExitStack() as opened:
            root_fd = os.open(self.root, DIRECTORY_FLAGS)
            _ = opened.callback(os.close, root_fd)
            if identity(os.fstat(root_fd)) != self.root_identity:
                raise ChangedEntry("the build root changed")
            parent = root_fd
            root_mount = mount_id(root_fd)
            edges: list[tuple[int, str, Identity]] = []
            parts = resolved.relative_to(self.root).parts
            for index, name in enumerate(parts):
                current = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
                _ = opened.callback(os.close, current)
                info = os.fstat(current)
                key = identity(info)
                if (key[0] != self.root_identity[0] or mount_id(current) != root_mount or key in self.mounts.points
                        or index == len(parts) - 1 and key in self.mounts.ancestors):
                    raise Refused(RefusalReason.MOUNT, str(resolved))
                if key in self.protected:
                    raise Refused(RefusalReason.PROTECTED_PATH)
                if index == len(parts) - 1:
                    break
                edges.append((parent, name, key))
                parent = current
            else:
                raise Refused(RefusalReason.PROTECTED_PATH)
            if form.empty and os.listdir(current):
                raise Refused(RefusalReason.OUTSIDE_ROOT, "the parent folder is not empty")
            yield CheckedEntry(resolved, parent, name, info, form, self.root, self.root_identity,
                               tuple(edges), root_mount)


def _configured_path_templates(value: str) -> tuple[tuple[Path, Form], ...]:
    result: list[tuple[Path, Form]] = []
    for word in value.split():
        path = Path(word).expanduser()
        if not path.is_absolute() or ".." in path.parts or "<repo>" not in path.parts:
            raise ValueError(f"invalid removal path template: {word}")
        prefix = path.parts.index("<repo>")
        result.append((Path(*path.parts[:prefix]), Form(path.parts[prefix:])))
    if not result or len({form for _, form in result}) != len(result):
        raise ValueError("expected distinct removal path templates")
    return tuple(result)


def platform_mount_points() -> tuple[Path, ...]:
    """Read the local mount table."""
    if sys.platform == "darwin":
        return _mac_mount_points()
    if sys.platform == "linux":
        return _linux_mount_points()
    raise Refused(RefusalReason.UNAVAILABLE_MOUNTS, sys.platform)


def read(*, mount_reader: Callable[[], tuple[Path, ...]] | None = None,
         build_top: Path | None = None, names: KnownNames | None = None) -> RemovalGuard:
    """Read the path templates and mount table once."""
    setting = conf.read("build_folders").origin(PATH_TEMPLATES_KEY, _configured_path_templates)
    if not isinstance(setting, conf.UsableLiveValue):
        raise Refused(RefusalReason.UNAVAILABLE_ROOTS, setting.reason)
    home = Path.home().resolve()
    top = build_top if build_top is not None else home / "build" if sys.platform == "darwin" else Path("/build")
    if any(root != top for root, _ in setting.value) or top == Path("/") or home.is_relative_to(top):
        raise Refused(RefusalReason.INVALID_ROOT, str(top))
    try:
        resolved = top.resolve(strict=True)
        protected = frozenset(identity(path.stat()) for path in (home, *home.parents))
        info = resolved.stat()
        if top.is_symlink() or identity(info) in protected or resolved == Path("/"):
            raise Refused(RefusalReason.INVALID_ROOT, str(top))
    except (OSError, RuntimeError, ValueError) as error:
        raise Refused(RefusalReason.UNVERIFIED_PATH, str(error)) from error
    if mount_reader is None:
        if sys.platform == "darwin":
            mount_reader = _mac_mount_points
        elif sys.platform == "linux":
            mount_reader = _linux_mount_points
        else:
            raise Refused(RefusalReason.UNAVAILABLE_MOUNTS, sys.platform)
    return RemovalGuard(home, resolved, identity(info), protected,
                        tuple(form for _, form in setting.value), names or known_names(), mount_snapshot(mount_reader))


class BuildRemoval(Enum):
    BY_FORM = "the build folder matches a removal form"


class CleanupRemoval(Enum):
    PLAIN = "no Git metadata"
    SAVED_CHECKOUT = "one saved Git checkout"


class CheckedCleanupPath(Protocol):
    """Provide the open parent and identity check for one exact path."""

    @property
    def path(self) -> Path: ...
    @property
    def parent(self) -> int: ...
    @property
    def name(self) -> str: ...
    @property
    def info(self) -> os.stat_result: ...
    @property
    def mount(self) -> str: ...
    def recheck(self) -> None: ...


class CheckedCopySource(CheckedCleanupPath, Protocol):
    @property
    def published_copy_path(self) -> Path: ...


class ApprovedCleanupEntry(Protocol):
    @property
    def stamp(self) -> tuple[int, ...]: ...
    @property
    def children(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class RemovalProgress:
    staged: Callable[[Path, Path], None]
    removed: Callable[[Path], None]


@dataclass(frozen=True)
class ApprovedCleanup:
    entries: Mapping[Path, ApprovedCleanupEntry]
    kind: CleanupRemoval



@dataclass(frozen=True)
class ApprovedPurgeCleanup(ApprovedCleanup):
    progress: RemovalProgress | None = None
    hold: Callable[[], None] | None = None


class _CopyEntry(Protocol):
    @property
    def size_bytes(self) -> int: ...
    @property
    def sha256(self) -> str: ...


class _CopyTreeReader(Protocol):
    def SourceRemoval(self, parent: int, path: Path) -> object: ...
    def read_manifest(self, fd: int, identities: dict[Path, os.stat_result], *,
                      removal: object = ...) -> Mapping[Path, _CopyEntry]: ...
    def mount_identity(self, fd: int) -> int: ...
    def tree_entries(self, fd: int, mount: int) -> Iterator[tuple[Path, int, os.stat_result, object]]: ...
    def require_parent_path(self, path: Path, expected: int) -> None: ...


def _copy_tree_reader() -> _CopyTreeReader:
    from importlib import import_module

    # The move module also imports the removal guard through the temporary sweep.
    return cast(_CopyTreeReader, cast(object, import_module("scripts.lib.session_move")))


@dataclass(frozen=True)
class CopyDestination:
    path: Path
    directory: int


@dataclass(frozen=True)
class CheckedGitFile:
    path: Path
    device: int
    inode: int
    mode: int
    size: int
    modified_ns: int

    @classmethod
    def from_stat(cls, path: Path, info: os.stat_result) -> CheckedGitFile:
        return cls(path, info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


NO_CHECKED_GIT_FILES: frozenset[CheckedGitFile] = frozenset()


@dataclass(frozen=True, init=False)
class ProvedCopyCleanup:
    """Approve removal of the source entries that match a verified copy."""

    source: Path
    entries: Mapping[Path, ApprovedCleanupEntry]
    published_path: Path
    destination: CopyDestination
    destination_stamps: Mapping[Path, tuple[int, ...]]
    checked_git_files: frozenset[CheckedGitFile]

    def __init__(self, checked: CheckedCopySource, source: int, destination: CopyDestination,
                 entries: Mapping[Path, ApprovedCleanupEntry], *,
                 checked_git_files: frozenset[CheckedGitFile] = NO_CHECKED_GIT_FILES) -> None:
        reader = _copy_tree_reader()
        if (not destination.path.is_absolute() or ".." in destination.path.parts
                or destination.path.is_relative_to(checked.path) or checked.path.is_relative_to(destination.path)
                or identity(os.fstat(destination.directory)) == identity(checked.info)):
            raise ChangedEntry("the copy destination overlaps the source or has an unsafe path")
        reader.require_parent_path(destination.path, destination.directory)
        if identity(os.fstat(source)) != identity(checked.info):
            raise ChangedEntry("the copy proof names a different source")
        original_ids: dict[Path, os.stat_result] = {}
        copied_ids: dict[Path, os.stat_result] = {}
        original = reader.read_manifest(source, original_ids, removal=reader.SourceRemoval(checked.parent, checked.path))
        copied = reader.read_manifest(destination.directory, copied_ids)
        if original.keys() != copied.keys() or len(original) != len(entries):
            raise ChangedEntry("copy differs from the checked source paths")
        source_links: dict[Identity, Path] = {}
        target_links: dict[Identity, Path] = {}
        for path, entry in original.items():
            before, after = original_ids[path], copied_ids[path]
            approved = entries.get(checked.path / path)
            if approved is None or approved.stamp != _stamp(before):
                raise ChangedEntry(f"entry changed before removal: {checked.path / path}")
            other = copied[path]
            if ((entry.size_bytes, entry.sha256, before.st_mode, before.st_mtime_ns)
                    != (other.size_bytes, other.sha256, after.st_mode, after.st_mtime_ns)):
                raise ChangedEntry(f"copy differs from the checked source: {path}")
            if stat.S_ISREG(before.st_mode) and (source_links.setdefault(identity(before), path)
                                                 != target_links.setdefault(identity(after), path)):
                raise ChangedEntry(f"copy differs in hard links: {path}")
        object.__setattr__(self, "source", checked.path)
        object.__setattr__(self, "entries", MappingProxyType(dict(entries)))
        object.__setattr__(self, "published_path", checked.published_copy_path)
        object.__setattr__(self, "destination", destination)
        object.__setattr__(self, "checked_git_files", checked_git_files)
        object.__setattr__(self, "destination_stamps", MappingProxyType({
            path: _stamp(info) for path, info in copied_ids.items()
        }))

    def require_unchanged_destination(self, approved_target: Path) -> None:
        path, directory = self.destination.path, self.destination.directory
        if self.published_path != approved_target or path != approved_target:
            raise ChangedEntry("the verified copy is not at the approved final target path")
        reader = _copy_tree_reader()
        reader.require_parent_path(path, directory)
        current = {relative: _stamp(info) for relative, _parent, info, _kind
                   in reader.tree_entries(directory, reader.mount_identity(directory))}
        reader.require_parent_path(path, directory)
        current[Path(".")] = _stamp(os.fstat(directory))
        if current != self.destination_stamps:
            raise ChangedEntry("the published copy changed during verification")


@dataclass(frozen=True)
class CleanupTarget:
    checked: CheckedCleanupPath
    approval: ApprovedCleanup


class PartialCleanup(OSError):
    """Keep the completed deletions when a later removal fails."""

    def __init__(self, error: OSError | Refused, deleted: Sequence[Path]) -> None:
        super().__init__(str(error))
        self.deleted: tuple[Path, ...] = tuple(deleted)


class RemovalPass(Enum):
    CHECK = "check without removal"
    DELETE = "check and remove"


def remove(checked: CheckedEntry, *, account: Callable[[str, os.stat_result], None] | None = None) -> None:
    """Remove a checked build folder."""
    _remove(checked, BuildRemoval.BY_FORM, account)


def remove_proved_copy(checked: CheckedCleanupPath, proof: ProvedCopyCleanup, approved_target: Path, *,
                       before_delete: Callable[[], None], after_copy_check: Callable[[], None]) -> None:
    """Remove only the checked source after verifying its approved copy."""
    _remove(checked, proof, None, mode=RemovalPass.CHECK)
    proof.require_unchanged_destination(approved_target)
    before_delete()
    proof.require_unchanged_destination(approved_target)
    after_copy_check()
    _delete_cleanup_entries(checked, proof, ())


def remove_cleanup(checked: CheckedCleanupPath, approval: ApprovedCleanup, *additional: CleanupTarget,
                   before_delete: Callable[[], None] | None = None) -> None:
    """Remove the exact entries approved for cleanup."""
    if any(isinstance(item, ProvedCopyCleanup) for item in (approval, *(target.approval for target in additional))):
        raise ChangedEntry("a copy proof requires removal with an approved move target")
    _remove(checked, approval, None, mode=RemovalPass.CHECK)
    for target in additional:
        _remove(target.checked, target.approval, None, mode=RemovalPass.CHECK)
    if before_delete is not None:
        before_delete()
    _delete_cleanup_entries(checked, approval, additional)



def remove_purge_cleanup(checked: CheckedCleanupPath, approval: ApprovedCleanup, *additional: CleanupTarget,
                   before_delete: Callable[[], None] | None = None) -> None:
    """Remove the exact entries approved for cleanup."""
    if any(isinstance(item, ProvedCopyCleanup) for item in (approval, *(target.approval for target in additional))):
        raise ChangedEntry("a copy proof requires removal with an approved move target")
    check_cleanup(checked, approval, *additional)
    if before_delete is not None:
        before_delete()
    checked.recheck()
    for target in additional:
        target.checked.recheck()
    _delete_purge_entries(checked, approval, additional)


def check_cleanup(checked: CheckedCleanupPath, approval: ApprovedCleanup, *additional: CleanupTarget) -> None:
    """Check every approved entry without removing it."""
    _remove(checked, approval, None, mode=RemovalPass.CHECK)
    for target in additional:
        _remove(target.checked, target.approval, None, mode=RemovalPass.CHECK)


def _delete_cleanup_entries(checked: CheckedCleanupPath, approval: ApprovedCleanup | ProvedCopyCleanup,
                            additional: tuple[CleanupTarget, ...]) -> None:
    deleted: list[Path] = []

    def record(path: str, _info: os.stat_result) -> None:
        deleted.append(Path(path))

    try:
        _remove(checked, approval, record)
        for target in additional:
            _remove(target.checked, target.approval, record)
    except (OSError, Refused) as error:
        if deleted:
            raise PartialCleanup(error, deleted) from error
        raise



def _delete_purge_entries(checked: CheckedCleanupPath, approval: ApprovedCleanup | ProvedCopyCleanup,
                            additional: tuple[CleanupTarget, ...]) -> None:
    deleted: list[Path] = []

    def record(path: str, _info: os.stat_result) -> None:
        deleted.append(Path(path))

    try:
        _remove_for_purge(checked, approval, record)
        for target in additional:
            _remove_for_purge(target.checked, target.approval, record)
    except (OSError, Refused) as error:
        if deleted:
            raise PartialCleanup(error, deleted) from error
        raise


def _matches_cleanup_stamp(expected: tuple[int, ...], info: os.stat_result, unlinked: int) -> bool:
    current = _stamp(info)
    if unlinked:
        # Removing an approved hard link changes the other links' count and ctime.
        current = (*current[:4], current[4] + unlinked, *current[5:-1], expected[-1])
    return current == expected


def _remove(checked: CheckedEntry | CheckedCleanupPath, approval: ApprovedCleanup | ProvedCopyCleanup | BuildRemoval,
            account: Callable[[str, os.stat_result], None] | None, *, mode: RemovalPass = RemovalPass.DELETE) -> None:
    """Remove the checked entry below the held parent descriptor."""
    checked.recheck()
    cleanup = isinstance(approval, (ApprovedCleanup, ProvedCopyCleanup))
    copied = isinstance(approval, ProvedCopyCleanup)
    saved_git = (isinstance(approval, ApprovedCleanup) and approval.kind is CleanupRemoval.SAVED_CHECKOUT)
    if isinstance(approval, ProvedCopyCleanup) and approval.source != checked.path:
        raise ChangedEntry("the copy proof names a different source")
    parents: list[tuple[int, str, Identity]] = []
    unlinked: dict[Identity, int] = {}

    def check_position() -> None:
        checked.recheck()
        for parent, name, key in parents:
            require_identity(parent, name, key)

    def visit(parent: int, name: str, path: Path, before: os.stat_result) -> None:
        key = identity(before)
        if (isinstance(approval, ProvedCopyCleanup) and path.name.casefold() == ".git"
                and not stat.S_ISDIR(before.st_mode)):
            if (not stat.S_ISREG(before.st_mode)
                    or CheckedGitFile.from_stat(path, before) not in approval.checked_git_files):
                raise ChangedEntry("holds Git work")
        if not isinstance(approval, BuildRemoval):
            expected = approval.entries.get(path)
            if expected is None or not _matches_cleanup_stamp(expected.stamp, before, unlinked.get(key, 0)):
                raise ChangedEntry(f"entry changed before removal: {path}")
        if key[0] != checked.info.st_dev:
            raise Refused(RefusalReason.MOUNT, str(path))
        if stat.S_ISDIR(before.st_mode):
            folder = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
            try:
                if mount_id(folder) != checked.mount:
                    raise Refused(RefusalReason.MOUNT, str(path))
                opened = os.fstat(folder)
                if identity(opened) != key or (cleanup and _stamp(opened) != _stamp(before)):
                    raise ChangedEntry(f"folder changed before open: {path}")
                parents.append((parent, name, key))
                try:
                    names = os.listdir(folder)
                    in_saved_git = saved_git and path.is_relative_to(checked.path / ".git")
                    if not (in_saved_git or copied):
                        git_names = {child.casefold() for child in names}
                        if saved_git and path == checked.path and ".git" in names:
                            git_names.discard(".git")
                        if ".git" in git_names or (cleanup and {"head", "objects", "refs"} <= git_names):
                            raise ChangedEntry("holds Git work" if cleanup else "the folder contains Git metadata")
                    if not isinstance(approval, BuildRemoval) and tuple(sorted(names)) != approval.entries[path].children:
                        raise ChangedEntry(f"entries changed before removal: {path}")
                    marker_last = (saved_git or copied) and path == checked.path and ".git" in names
                    if marker_last:
                        names.remove(".git")
                    if cleanup:
                        names.sort()
                    for child in names:
                        info = os.stat(child, dir_fd=folder, follow_symlinks=False)
                        visit(folder, child, path / child, info)
                    if marker_last:
                        if mode is RemovalPass.DELETE and os.listdir(folder) != [".git"]:
                            raise ChangedEntry(f"entries changed before removal: {path}")
                        marker = os.stat(".git", dir_fd=folder, follow_symlinks=False)
                        visit(folder, ".git", path / ".git", marker)
                finally:
                    _ = parents.pop()
                if mode is RemovalPass.CHECK:
                    if _stamp(os.fstat(folder)) != _stamp(before):
                        raise ChangedEntry(f"folder changed before removal: {path}")
                    return
                check_position()
                require_identity(parent, name, key)
                os.rmdir(name, dir_fd=parent)
            finally:
                os.close(folder)
        else:
            if sys.platform == "linux":
                leaf = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if identity(os.fstat(leaf)) != key:
                        raise ChangedEntry(f"entry changed before open: {path}")
                    if mount_id(leaf) != checked.mount:
                        raise Refused(RefusalReason.MOUNT, str(path))
                finally:
                    os.close(leaf)
            if mode is RemovalPass.CHECK:
                return
            check_position()
            if cleanup:
                if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(before):
                    raise ChangedEntry(f"entry changed before removal: {path}")
            else:
                require_identity(parent, name, key)
            os.unlink(name, dir_fd=parent)
            if cleanup and before.st_nlink > 1:
                unlinked[key] = unlinked.get(key, 0) + 1
        if account is not None:
            account(str(path), before)

    if not copied and isinstance(checked, CheckedEntry) and checked.form.empty:
        os.rmdir(checked.name, dir_fd=checked.parent)
        if account is not None:
            account(str(checked.path), checked.info)
    else:
        info = (os.stat(checked.name, dir_fd=checked.parent, follow_symlinks=False) if cleanup else checked.info)
        if identity(info) != identity(checked.info):
            raise ChangedEntry(f"entry changed before removal: {checked.path}")
        visit(checked.parent, checked.name, checked.path, info)



def _remove_for_purge(checked: CheckedEntry | CheckedCleanupPath, approval: ApprovedCleanup | ProvedCopyCleanup | BuildRemoval,
            account: Callable[[str, os.stat_result], None] | None, *, mode: RemovalPass = RemovalPass.DELETE) -> None:
    """Remove the checked entry below the held parent descriptor."""
    checked.recheck()
    if mode is RemovalPass.DELETE and isinstance(approval, ApprovedPurgeCleanup) and approval.hold is not None:
        approval.hold()
        return
    cleanup = isinstance(approval, (ApprovedCleanup, ProvedCopyCleanup))
    copied = isinstance(approval, ProvedCopyCleanup)
    progress = approval.progress if isinstance(approval, ApprovedPurgeCleanup) else None
    staged = progress.staged if progress is not None else None
    saved_git = (isinstance(approval, ApprovedCleanup) and approval.kind is CleanupRemoval.SAVED_CHECKOUT)
    if isinstance(approval, ProvedCopyCleanup) and approval.source != checked.path:
        raise ChangedEntry("the copy proof names a different source")
    parents: list[tuple[int, str, Identity]] = []
    unlinked: dict[Identity, int] = {}

    def check_position() -> None:
        checked.recheck()
        for parent, name, key in parents:
            require_identity(parent, name, key)

    def visit(parent: int, name: str, path: Path, before: os.stat_result) -> None:
        key = identity(before)
        if (isinstance(approval, ProvedCopyCleanup) and path.name.casefold() == ".git"
                and not stat.S_ISDIR(before.st_mode)):
            if (not stat.S_ISREG(before.st_mode)
                    or CheckedGitFile.from_stat(path, before) not in approval.checked_git_files):
                raise ChangedEntry("holds Git work")
        if not isinstance(approval, BuildRemoval):
            expected = approval.entries.get(path)
            if expected is None or not _matches_cleanup_stamp(expected.stamp, before, unlinked.get(key, 0)):
                raise ChangedEntry(f"entry changed before removal: {path}")
        if key[0] != checked.info.st_dev:
            raise Refused(RefusalReason.MOUNT, str(path))
        if stat.S_ISDIR(before.st_mode):
            folder = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
            try:
                if mount_id(folder) != checked.mount:
                    raise Refused(RefusalReason.MOUNT, str(path))
                opened = os.fstat(folder)
                if identity(opened) != key or (cleanup and _stamp(opened) != _stamp(before)):
                    raise ChangedEntry(f"folder changed before open: {path}")
                parents.append((parent, name, key))
                try:
                    names = os.listdir(folder)
                    in_saved_git = saved_git and path.is_relative_to(checked.path / ".git")
                    if not (in_saved_git or copied):
                        git_names = {child.casefold() for child in names}
                        if saved_git and path == checked.path and ".git" in names:
                            git_names.discard(".git")
                        if ".git" in git_names or (cleanup and {"head", "objects", "refs"} <= git_names):
                            raise ChangedEntry("holds Git work" if cleanup else "the folder contains Git metadata")
                    if not isinstance(approval, BuildRemoval) and tuple(sorted(names)) != approval.entries[path].children:
                        raise ChangedEntry(f"entries changed before removal: {path}")
                    marker_last = (saved_git or copied) and path == checked.path and ".git" in names
                    if marker_last:
                        names.remove(".git")
                    if cleanup:
                        names.sort()
                    for child in names:
                        info = os.stat(child, dir_fd=folder, follow_symlinks=False)
                        visit(folder, child, path / child, info)
                    if marker_last:
                        if mode is RemovalPass.DELETE and os.listdir(folder) != [".git"]:
                            raise ChangedEntry(f"entries changed before removal: {path}")
                        marker = os.stat(".git", dir_fd=folder, follow_symlinks=False)
                        visit(folder, ".git", path / ".git", marker)
                finally:
                    _ = parents.pop()
                if mode is RemovalPass.CHECK:
                    if _stamp(os.fstat(folder)) != _stamp(before):
                        raise ChangedEntry(f"folder changed before removal: {path}")
                    return
                check_position()
                remove_checked_entry(parent, path, before, compare_stamp=False, staged=staged)
            finally:
                os.close(folder)
        else:
            if sys.platform == "linux":
                leaf = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if identity(os.fstat(leaf)) != key:
                        raise ChangedEntry(f"entry changed before open: {path}")
                    if mount_id(leaf) != checked.mount:
                        raise Refused(RefusalReason.MOUNT, str(path))
                finally:
                    os.close(leaf)
            if mode is RemovalPass.CHECK:
                return
            check_position()
            if cleanup:
                if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(before):
                    raise ChangedEntry(f"entry changed before removal: {path}")
            else:
                require_identity(parent, name, key)
            remove_checked_entry(parent, path, before, compare_stamp=cleanup, staged=staged)
            if cleanup and before.st_nlink > 1:
                unlinked[key] = unlinked.get(key, 0) + 1
        if account is not None:
            account(str(path), before)
        if progress is not None:
            progress.removed(path)

    if not copied and isinstance(checked, CheckedEntry) and checked.form.empty:
        remove_checked_entry(checked.parent, checked.path, checked.info, compare_stamp=False)
        if account is not None:
            account(str(checked.path), checked.info)
    else:
        info = (os.stat(checked.name, dir_fd=checked.parent, follow_symlinks=False) if cleanup else checked.info)
        if identity(info) != identity(checked.info):
            raise ChangedEntry(f"entry changed before removal: {checked.path}")
        visit(checked.parent, checked.name, checked.path, info)


def _mac_mount_points() -> tuple[Path, ...]:
    import ctypes

    @final
    class _MacMount(ctypes.Structure):
        """The 64-bit macOS statfs structure."""

        _fields_ = [
            ("block_size", ctypes.c_uint32),
            ("io_size", ctypes.c_int32),
            ("blocks", ctypes.c_uint64),
            ("blocks_free", ctypes.c_uint64),
            ("blocks_available", ctypes.c_uint64),
            ("files", ctypes.c_uint64),
            ("files_free", ctypes.c_uint64),
            ("filesystem_id", ctypes.c_int32 * 2),
            ("owner", ctypes.c_uint32),
            ("filesystem_type", ctypes.c_uint32),
            ("flags", ctypes.c_uint32),
            ("subtype", ctypes.c_uint32),
            ("type_name", ctypes.c_char * 16),
            ("mount_point", ctypes.c_char * 1024),
            ("source", ctypes.c_char * 1024),
            ("reserved", ctypes.c_uint32 * 8),
        ]

    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    symbol = "getmntinfo_r_np$INODE64" if os.uname().machine == "x86_64" else "getmntinfo_r_np"
    try:
        read = system[symbol]
    except AttributeError as error:
        raise OSError("the macOS mount table reader is unavailable") from error
    mounts = ctypes.POINTER(_MacMount)()
    read.argtypes = [ctypes.POINTER(type(mounts)), ctypes.c_int]
    read.restype = ctypes.c_int
    count = cast(int, read(ctypes.byref(mounts), 2))  # MNT_NOWAIT
    if count <= 0:
        raise OSError(ctypes.get_errno(), "cannot read the macOS mount table")
    free = system["free"]
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    try:
        return tuple(Path(os.fsdecode(cast(bytes, mounts[index].mount_point))) for index in range(count))
    finally:
        _ = cast(None, free(mounts))


def _linux_mount_points() -> tuple[Path, ...]:
    points: list[Path] = []
    for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
        fields = line.split()
        if len(fields) < 10 or b"-" not in fields[6:]:
            raise ValueError("invalid Linux mount table entry")
        decoded = re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), fields[4])
        points.append(Path(os.fsdecode(decoded)))
    return tuple(points)



class Tool(Enum):
    TEMPORARY = "tmp_sweep"
    DATACLASS = "tmp_sweep:dataclass"
    NEXTEST = "tmp_sweep:nextest"
    BUILD = "sweep"
    DOC = "sweep:rustdoc"
    CARGO = "scratch:cargo"
    RETIRED_GATE = "gate_folders_delete"


LIST_DIRECTORY = Path(".local/state/removal-lists")
LIST_NAME_TOKEN_BYTES = 16
LIST_NAME_TOKEN = re.compile(rf"[0-9a-f]{{{2 * LIST_NAME_TOKEN_BYTES}}}")
LIST_TOOL_NAMES = frozenset(tool.value for tool in Tool)


def remove_abandoned_list_staging(folder: Path) -> None:
    """Remove staged removal lists whose writers have ended."""
    with os.scandir(folder) as entries:
        for entry in entries:
            match = TEMPORARY_NAME.fullmatch(entry.name)
            if match is None or not match["target"].endswith(".jsonl"):
                continue
            tool, _, token = match["target"].removesuffix(".jsonl").rpartition("-")
            if tool not in LIST_TOOL_NAMES or LIST_NAME_TOKEN.fullmatch(token) is None:
                continue
            if entry.is_file(follow_symlinks=False):
                remove_abandoned_temporary_file(Path(entry.path), int(match["pid"]))


class ListMode(Enum):
    PRINT_ONLY = "print assessment without writing a list"


class ListPublication(Enum):
    PENDING = "the list has no published path"


class ChangedEntry(OSError):
    """The selected entry changed after assessment."""


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_nlink,
            info.st_uid, info.st_gid, info.st_mtime_ns, info.st_ctime_ns)


def fingerprint(path: Path, checked: CheckedEntry | None = None) -> str:
    """Record the identity of each entry without following links."""
    digest = hashlib.sha256()

    def visit(parent: int, name: str, relative: str) -> None:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        digest.update(json.dumps((relative, _stamp(info))).encode())
        if stat.S_ISDIR(info.st_mode):
            descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                if checked is not None and (info.st_dev != checked.info.st_dev or mount_id(descriptor) != checked.mount):
                    raise Refused(RefusalReason.MOUNT, str(path / relative))
                if _stamp(os.fstat(descriptor)) != _stamp(info):
                    raise ChangedEntry("folder changed during assessment")
                with os.scandir(descriptor) as entries:
                    names = sorted(entry.name for entry in entries)
                for child in names:
                    if checked is not None and child.casefold() == ".git":
                        raise ChangedEntry("the folder contains Git metadata")
                    visit(descriptor, child, f"{relative}/{child}")
                if _stamp(os.fstat(descriptor)) != _stamp(info):
                    raise ChangedEntry("folder changed during assessment")
            finally:
                os.close(descriptor)
        if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(info):
            raise ChangedEntry("entry changed during assessment")

    if checked is not None:
        if checked.path != path:
            raise ChangedEntry("the list row has a different path")
        checked.recheck()
        visit(checked.parent, checked.name, ".")
    else:
        parent = os.open(path.parent, DIRECTORY_FLAGS)
        try:
            visit(parent, path.name, ".")
        finally:
            os.close(parent)
    return digest.hexdigest()


@dataclass(frozen=True)
class ListedEntry:
    tool: Tool
    path: Path
    anchor: Path
    size: int
    evidence: ManualReviewEvidence
    reason: str
    fingerprint: str
    assessed_ns: int

    def verify(self, checked: CheckedEntry) -> None:
        if fingerprint(self.path, checked) != self.fingerprint:
            raise ChangedEntry("identity or contents changed since the list was written")

    def line(self) -> str:
        fields: dict[str, object] = {
            "tool": self.tool.value, "path": str(self.path), "bytes": self.size,
            "reason": self.reason, "anchor": str(self.anchor),
            "fingerprint": self.fingerprint, "assessed_ns": self.assessed_ns,
        }
        if isinstance(self.evidence, Path):
            fields["maker"] = str(self.evidence)
        return json.dumps(fields, ensure_ascii=True)

    @staticmethod
    def parse(line: str) -> ListedEntry:
        row = cast(object, json.loads(line))
        if not isinstance(row, dict):
            raise ValueError("expected an object on each list line")
        fields = cast(dict[str, object], row)
        tool, path, anchor, size, evidence, reason, stamp, assessed = (
            fields.get(key) for key in ("tool", "path", "anchor", "bytes", "maker", "reason", "fingerprint", "assessed_ns"))
        if (not isinstance(tool, str) or not isinstance(path, str) or not isinstance(anchor, str)
                or evidence is not None and not isinstance(evidence, str) or not isinstance(reason, str)
                or type(size) is not int or size < 0 or type(assessed) is not int or assessed < 0
                or not isinstance(stamp, str)
                or (stamp != "" and not re.fullmatch(r"[0-9a-f]{64}", stamp))):
            raise ValueError("invalid removal list row")
        selected, parent = Path(path), Path(anchor)
        source = Path(evidence) if isinstance(evidence, str) else UnknownMaker.NO_EVIDENCE
        paths = (selected, parent, source) if isinstance(source, Path) else (selected, parent)
        if any(not value.is_absolute() or ".." in value.parts for value in paths):
            raise ValueError("removal list paths must be absolute")
        return ListedEntry(Tool(tool), selected, parent, size,
                           UnknownMaker.NO_EVIDENCE if stamp else source, reason, stamp, assessed)


@dataclass
class RemovalList:
    """Collect verified entries and publish a readable approval file."""

    tool: Tool
    rows: dict[Path, ListedEntry] = field(default_factory=dict, init=False)
    published: Path | ListPublication = field(default=ListPublication.PENDING, init=False)

    def add_checked(self, checked: CheckedEntry, size: int, reason: str, stamp: str) -> bool:
        """Record a folder that passed the removal guard."""
        return self._add(Tool.BUILD, checked.path, checked.path, size, UnknownMaker.NO_EVIDENCE, reason, stamp)

    def add_manual(self, tool: Tool, path: Path, anchor: Path, size: int, reason: str,
                   evidence: ManualReviewEvidence = UnknownMaker.NO_EVIDENCE) -> bool:
        """Record an entry for which the guard grants no removal authority."""
        return self._add(tool, path, anchor, size, evidence, reason, "")

    def _add(self, tool: Tool, path: Path, anchor: Path, size: int, source: ManualReviewEvidence,
             reason: str, stamp: str) -> bool:
        if path not in self.rows:
            self.rows[path] = ListedEntry(tool, path, anchor, size, source, reason, stamp, time.time_ns())
        return True

    def publish(self) -> Path:
        folder = Path.home() / LIST_DIRECTORY
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        remove_abandoned_list_staging(folder)
        path = self.published
        if path is ListPublication.PENDING:
            path = folder / f"{self.tool.value}-{secrets.token_hex(LIST_NAME_TOKEN_BYTES)}.jsonl"
        try:
            write_text_atomic(path, "".join(row.line() + "\n" for row in self.rows.values()), new_file_mode=0o600)
        except AtomicDurabilityUnconfirmed:
            self.published = path
            raise
        self.published = path
        return path

    def report(self) -> None:
        path = self.publish()
        print(f"removal list: {path}")


def single_line(error: BaseException | str) -> str:
    return " ".join(str(error).splitlines())


@dataclass(frozen=True)
class Removed:
    detail: str = ""


@dataclass(frozen=True)
class Kept:
    reason: str


class _BuildRemoval(Protocol):
    def remove_listed_output(self, row: ListedEntry, guard: RemovalGuard) -> Removed | Kept: ...


def _remove_row(row: ListedEntry, guard: RemovalGuard) -> Removed | Kept:
    if row.tool is not Tool.BUILD or not row.fingerprint:
        _ = guard.checked_location(row.path)
        return Kept("the row is for review only")
    from importlib import import_module

    build = cast(_BuildRemoval, cast(object, import_module("scripts.lint.sweep")))
    return build.remove_listed_output(row, guard)


def remove_list(path: Path, approved_hash: str) -> int:
    """Verify the complete list before processing its rows."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("expected a regular removal list file")
            data = stream.read()
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), approved_hash):
            raise ValueError("SHA-256 does not match the list")
        rows = tuple(ListedEntry.parse(line) for line in data.decode().splitlines())
        if len({row.path for row in rows}) != len(rows):
            raise ValueError("duplicate paths in the removal list")
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        print(f"removal list refused: {single_line(error)}", file=sys.stderr)
        return 1

    if not rows:
        return 0
    try:
        guard = read()
    except Refused as error:
        if error.reason is RefusalReason.UNAVAILABLE_STAFF:
            print(f"removal list refused: {error}", file=sys.stderr)
            return 1
        for row in rows:
            print(f"kept {str(row.path)!r}: {error}")
        return 0
    for row in rows:
        try:
            result = _remove_row(row, guard)
        except (OSError, Refused, ChangedEntry, RecursionError, ValueError, conf.Unusable) as error:
            result = Kept(single_line(error))
        if isinstance(result, Kept):
            print(f"kept {str(row.path)!r}: {single_line(result.reason)}")
        else:
            print(f"removed {str(row.path)!r}" + (f": {single_line(result.detail)}" if result.detail else ""))
    return 0


class Arguments(argparse.Namespace):
    list_file: Path = Path()
    sha256: str = ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Remove entries from a reviewed list.")
    commands = parser.add_subparsers(required=True)
    remove = commands.add_parser("remove")
    _ = remove.add_argument("--list", dest="list_file", type=Path, required=True)
    _ = remove.add_argument("--sha256", required=True)
    arguments = parser.parse_args(namespace=Arguments())
    return remove_list(arguments.list_file, arguments.sha256)
