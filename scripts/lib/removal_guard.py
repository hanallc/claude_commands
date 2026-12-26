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
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, cast, final

from scripts.buildlog.repository import source_git_dir
from scripts.lib import conf
from scripts.lib.atomic_file import (
    AtomicDurabilityUnconfirmed, TEMPORARY_NAME, remove_abandoned_temporary_file, write_text_atomic,
)
from scripts.lib.build_folder_lock import (
    ProtectedBuildNames, USER_REMOVAL_ROOTS, open_folder_parent, VERIFY_PREFIX, VERIFY_REPO, VERIFY_UNIT, names_verify_output,
)

OWNER_MARKER = ".build-folder-owner.json"

PATH_TEMPLATES_KEY = "removal.path_templates"
CARGO_TAG = "CACHEDIR.TAG"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LEGACY_TOP = frozenset(("cargo", "paths", "hana-ci", "session"))
PROTECTED_TOP = ProtectedBuildNames(LEGACY_TOP | USER_REMOVAL_ROOTS)
RESERVED_UNIT_NAMES = frozenset(("main", "ci", "scratch"))
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# A part name can start with a dot (.fingerprint); "." and ".." never match.
PART_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*|\.[A-Za-z0-9_-][A-Za-z0-9_.-]*")


class UnknownMaker(Enum):
    NO_EVIDENCE = "no evidence identifies the maker"


type ManualReviewEvidence = Path | UnknownMaker
type Identity = tuple[int, int]


def identity(info: os.stat_result) -> Identity:
    return info.st_dev, info.st_ino


class RefusalReason(Enum):
    INVALID_ROOT = "unsafe build folder root"
    OUTSIDE_ROOT = "path does not match a removal path template"
    UNAPPROVED_REPO = "repo name is not approved"
    UNAPPROVED_UNIT = "unit name is not approved"
    UNMATCHED_FORM = "path does not match a configured form"
    PARENT_NOT_EMPTY = "the parent folder is not empty"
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
    # A per-repository build folder (forms.build.<machine>=per-repository). It stays whole; only its parts go.
    FIXED = ("<repo>", "<fixed>")
    # The output of a checkout with no output link that is no task clone. It goes whole or stays whole.
    # check_part refuses it.
    VERIFY = ("<repo>", VERIFY_UNIT, f"{VERIFY_PREFIX}<hash>")

    @property
    def empty(self) -> bool:
        return self in (Form.EMPTY_UNIT, Form.EMPTY_REPO)


class SessionForm(Enum):
    """A form below the session root. The guard reads no configured template for it.

    FOLDER is an ended session folder, <session root>/<folder>; it goes whole, Git clones included.
    TARGET is a Cargo target in a clone, <session root>/<folder>/<clone path>/target; the clone path is one to
    SESSION_CLONE_DEPTH names."""

    FOLDER = ("<folder>",)
    TARGET = ("<folder>", "<clone path>", "target")

    @property
    def empty(self) -> bool:
        return False

    def fits(self, parts: Sequence[str]) -> bool:
        """Whether a path below the session root, as parts, has this form."""
        if not parts or SESSION_OTHER_OWNERS.fullmatch(parts[0]) is not None:
            return False
        if not all(NAME.fullmatch(part) and ".." not in part and not part.startswith(".") for part in parts):
            return False
        if self is SessionForm.FOLDER:
            return len(parts) == 1
        return 3 <= len(parts) <= 2 + SESSION_CLONE_DEPTH and parts[-1] == SESSION_TARGET


SESSION_CLONE_DEPTH = 3
SESSION_TARGET = "target"
# claude-<uid> belongs to tmp_sweep and run to unit_runs; the session sweep never removes them.
SESSION_OTHER_OWNERS = re.compile(r"claude-[0-9]+|run")


class MirrorForm(Enum):
    MAC = ("<repo>",)


def _matches_shape(tokens: Sequence[str], parts: Sequence[str]) -> bool:
    if len(parts) != len(tokens):
        return False
    for token, part in zip(tokens, parts, strict=True):
        match token:
            case "<repo>":
                continue
            case "<unit>":
                allowed = part.casefold() not in ("main", "ci")
            case "<number>":
                allowed = part.isascii() and part.isdecimal()
            case "<short>":
                allowed = not part.isdecimal()
            case _:
                allowed = part.casefold() == token
        if not allowed:
            return False
    return True


def _mirror_layout(home: Path) -> tuple[Path, MirrorForm]:
    if sys.platform == "darwin":
        from scripts.mac_test.mirror_root import MacMirrorRoot

        try:
            configured = MacMirrorRoot.read(conf.read("mac_test"))
        except conf.Unusable as error:
            raise Refused(RefusalReason.UNAVAILABLE_ROOTS, str(error)) from error
        return home / configured.relative, MirrorForm.MAC
    raise Refused(RefusalReason.OUTSIDE_ROOT)


@dataclass(frozen=True)
class KnownNames:
    repositories: frozenset[str]
    units: frozenset[str]
    mac_mirror_repositories: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    fixed_machines: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        names = frozenset(name.casefold() for name in self.units) - RESERVED_UNIT_NAMES
        object.__setattr__(self, "units", names)
        object.__setattr__(self, "fixed_machines", frozenset(name.casefold() for name in self.fixed_machines))


class _MainCheckoutReader(Protocol):
    def verified_main_checkouts(self) -> dict[str, Path]: ...


def known_names() -> KnownNames:
    from importlib import import_module
    from scripts.production import staff

    try:
        rows = staff.snapshot().all_rows
    except (OSError, staff.StaffRefused) as error:
        raise Refused(RefusalReason.UNAVAILABLE_STAFF, str(error)) from error
    build_folders = cast(_MainCheckoutReader, cast(object, import_module("scripts.lib.build_folders")))
    try:
        repositories = build_folders.verified_main_checkouts()
    except (OSError, conf.Unusable) as error:
        raise Refused(RefusalReason.UNAVAILABLE_ROOTS, str(error)) from error
    mac_mirror_repositories: dict[str, str] = {}
    for name, checkout in repositories.items():
        try:
            mirror = Path(source_git_dir(str(checkout / ".git"))).parent.name
        except (OSError, ValueError):
            continue
        if mirror:
            mac_mirror_repositories[mirror] = name
    return KnownNames(frozenset(repositories), frozenset(
        name for row in rows if row.kind == "unit" for name in row.current_and_former_names),
        MappingProxyType(mac_mirror_repositories), _fixed_machines())


def _fixed_machines() -> frozenset[str]:
    """Name each machine whose build folder form is per-repository."""
    prefix = "forms.build."
    try:
        settings = conf.read("build_folders")
        if not isinstance(settings.settings, dict):
            raise Refused(RefusalReason.UNAVAILABLE_ROOTS, f"{settings.source}: cannot read the build folder forms")
        return frozenset(key.removeprefix(prefix) for key in settings.settings
                         if key.startswith(prefix) and settings.text(key) == "per-repository")
    except conf.Unusable as error:
        raise Refused(RefusalReason.UNAVAILABLE_ROOTS, str(error)) from error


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
    form: Form | SessionForm
    root: Path
    root_identity: Identity
    ancestors: tuple[tuple[int, str, Identity], ...]
    mount: str
    # Git data in TEST_REPOSITORIES does not keep the entry.
    allows_test_repositories: bool = False

    def allows_git(self, folder: Path) -> bool:
        return self.allows_test_repositories and folder.is_relative_to(self.path / TEST_REPOSITORIES)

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
class CheckedBuildRoot:
    path: Path
    expected: Identity

    def recheck(self) -> None:
        with self.open():
            pass

    @contextmanager
    def open(self) -> Generator[int]:
        """Hold the root that passed the check."""
        with _open_build_root(self.path, create=False) as descriptor:
            if identity(os.fstat(descriptor)) != self.expected:
                raise ChangedEntry("the build root changed")
            yield descriptor


@dataclass(frozen=True)
class MissingBuildRoot:
    path: Path

    def create(self) -> CheckedBuildRoot:
        """Create the root that was absent during the check."""
        with _open_build_root(self.path, create=True) as descriptor:
            return CheckedBuildRoot(self.path, identity(os.fstat(descriptor)))


@contextmanager
def _open_build_root(path: Path, *, create: bool) -> Generator[int]:
    with ExitStack() as opened:
        parent = os.open(path.anchor, DIRECTORY_FLAGS)
        _ = opened.callback(os.close, parent)
        for index, name in enumerate(path.parts[1:], start=1):
            at_root = index == len(path.parts) - 1
            if create and at_root:
                try:
                    os.mkdir(name, dir_fd=parent)
                except FileExistsError:
                    raise ChangedEntry("the build root changed") from None
            try:
                directory = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
            except FileNotFoundError:
                if not create or at_root:
                    raise ChangedEntry("the build root changed") from None
                try:
                    os.mkdir(name, dir_fd=parent)
                except FileExistsError:
                    pass
                directory = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
            _ = opened.callback(os.close, directory)
            parent = directory
        yield parent


@dataclass(frozen=True)
class RemovalGuard:
    home: Path
    build_root: CheckedBuildRoot | MissingBuildRoot
    protected: frozenset[Identity]
    forms: tuple[Form, ...]
    names: KnownNames
    mounts: Mounts
    # The one exact build folder of a worktree that make creates or finish ends. Its unit name needs no staff unit.
    recorded_output: Path | None = None

    @property
    def root(self) -> Path:
        return self.build_root.path

    def matching_form(self, parts: Sequence[str]) -> Form:
        """Match a relative name against the configured forms and approved names."""
        return self._matching_form(parts, self.forms)

    def _matching_form[PathForm: Form | MirrorForm](self, parts: Sequence[str],
                                                  candidates: tuple[PathForm, ...]) -> PathForm:
        if parts and parts[0].casefold() in PROTECTED_TOP:
            raise Refused(RefusalReason.OUTSIDE_ROOT)
        if not parts:
            raise Refused(RefusalReason.UNMATCHED_FORM)
        repo = parts[0]
        repo_spelling = repo.removeprefix(".") if MirrorForm.MAC in candidates else repo
        # Only the exact Verify form can have a unit name that starts with a dot.
        verify = names_verify_output(parts) and Form.VERIFY in candidates
        if not verify and any(not NAME.fullmatch(part) or ".." in part for part in (repo_spelling, *parts[1:])):
            raise Refused(RefusalReason.UNMATCHED_FORM)
        forms = tuple(form for form in candidates
                      if (form is Form.VERIFY if verify else _matches_shape(form.value, parts)))
        if not forms:
            raise Refused(RefusalReason.UNMATCHED_FORM)
        if MirrorForm.MAC in forms:
            staff_repo = self.names.mac_mirror_repositories.get(repo, repo)
        else:
            staff_repo = repo
        if staff_repo not in self.names.repositories and not (verify and repo == VERIFY_REPO):
            raise Refused(RefusalReason.UNAPPROVED_REPO, repo)
        for form in forms:
            if "<unit>" not in form.value or self._approves_unit(parts):
                return form
        raise Refused(RefusalReason.UNAPPROVED_UNIT, parts[1])

    def _approves_unit(self, parts: Sequence[str]) -> bool:
        """The recorded output needs no staff unit, but a reserved name and a machine name stay refused."""
        unit = parts[1].casefold()
        return unit in self.names.units or (
            self.root.joinpath(*parts) == self.recorded_output
            and unit not in RESERVED_UNIT_NAMES | self.names.fixed_machines)

    def _planned_forms(self, path: Path) -> tuple[Path, tuple[Form | MirrorForm, ...]]:
        # No build form applies here, even when the build root contains this folder.
        if sys.platform == "linux" and path.is_relative_to(self.home / ".local/state/build-target/mirror"):
            raise Refused(RefusalReason.OUTSIDE_ROOT)
        in_build = path.is_relative_to(self.root)
        try:
            mirror_root, mirror_form = _mirror_layout(self.home)
        except Refused:
            if not in_build:
                raise
        else:
            if path.is_relative_to(mirror_root):
                if not self.root.is_relative_to(mirror_root):
                    if not mirror_root.is_relative_to(self.home):
                        raise Refused(RefusalReason.INVALID_ROOT, str(mirror_root))
                    if in_build and mirror_root.relative_to(self.root).parts[0].casefold() in PROTECTED_TOP:
                        raise Refused(RefusalReason.OUTSIDE_ROOT)
                    return mirror_root, (mirror_form,)
                if not in_build:
                    raise Refused(RefusalReason.INVALID_ROOT, str(mirror_root))
        if in_build:
            return self.root, self.forms
        raise Refused(RefusalReason.OUTSIDE_ROOT)

    def match_planned_path(self, path: Path) -> Form | MirrorForm:
        """Check a planned name and its existing directories before creation."""
        if not path.is_absolute() or ".." in path.parts:
            raise Refused(RefusalReason.OUTSIDE_ROOT)
        root, forms = self._planned_forms(path)
        if path == root:
            raise Refused(RefusalReason.PROTECTED_PATH)
        form = self._matching_form(path.relative_to(root).parts, forms)
        build_depth = len(self.root.parts) - 1 if path.is_relative_to(self.root) else 0
        root_depth = len(root.parts) - 1
        expected = self.build_root.expected if isinstance(self.build_root, CheckedBuildRoot) else None
        try:
            with ExitStack() as opened:
                parent = os.open(path.anchor, DIRECTORY_FLAGS)
                _ = opened.callback(os.close, parent)
                root_device = -1
                root_mount = ""
                for depth, name in enumerate(path.parts[1:], start=1):
                    try:
                        current = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
                    except FileNotFoundError:
                        if depth <= build_depth and expected is not None:
                            raise ChangedEntry("the build root changed") from None
                        break
                    _ = opened.callback(os.close, current)
                    if depth in (build_depth, root_depth):
                        key = identity(os.fstat(current))
                        if depth == build_depth and key != expected:
                            raise ChangedEntry("the build root changed")
                        if depth == root_depth:
                            if key in self.protected or (root != self.root and key == expected):
                                raise Refused(RefusalReason.PROTECTED_PATH)
                            root_device = key[0]
                            root_mount = mount_id(current)
                    elif depth > root_depth:
                        _ = self._checked_directory(path, current, root_device, root_mount, check_submounts=False)
                    parent = current
        except OSError as error:
            raise Refused(RefusalReason.UNVERIFIED_PATH, str(error)) from error
        return form

    def fixed_form(self, parts: Sequence[str]) -> Form:
        """Match <repo>/<machine> for a machine with per-repository build folders. Only check_part accepts it."""
        if len(parts) != 2 or parts[1].casefold() not in self.names.fixed_machines:
            raise Refused(RefusalReason.UNMATCHED_FORM)
        _ = self._matching_form(parts[:1], (Form.EMPTY_REPO,))
        return Form.FIXED

    def checked_location(self, path: Path, *, fixed: bool = False) -> tuple[Path, Form]:
        if not path.is_absolute() or ".." in path.parts:
            raise Refused(RefusalReason.OUTSIDE_ROOT, str(path))
        inside = path.is_relative_to(self.root)
        if inside and path != self.root and path.relative_to(self.root).parts[0].casefold() in USER_REMOVAL_ROOTS:
            raise Refused(RefusalReason.OUTSIDE_ROOT, str(path))
        match_form = self.fixed_form if fixed else self.matching_form
        form = match_form(path.relative_to(self.root).parts) if inside and path != self.root else None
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
            assert form is not None
            return resolved, form
        except (FileNotFoundError, NotADirectoryError) as error:
            reason = RefusalReason.UNVERIFIED_PATH if inside else RefusalReason.OUTSIDE_ROOT
            raise Refused(reason, str(error) if inside else "") from error
        except (OSError, RuntimeError, ValueError) as error:
            raise Refused(RefusalReason.UNVERIFIED_PATH, str(error)) from error

    def _checked_directory(self, path: Path, descriptor: int, root_device: int, root_mount: str, *,
                           check_submounts: bool) -> os.stat_result:
        info = os.fstat(descriptor)
        key = identity(info)
        if (key[0] != root_device or mount_id(descriptor) != root_mount or key in self.mounts.points
                or check_submounts and key in self.mounts.ancestors):
            raise Refused(RefusalReason.MOUNT, str(path))
        if key in self.protected:
            raise Refused(RefusalReason.PROTECTED_PATH)
        return info

    @contextmanager
    def check(self, path: Path) -> Generator[CheckedEntry]:
        """Hold the checked parent until the caller finishes with the entry."""
        if isinstance(self.build_root, MissingBuildRoot):
            raise Refused(RefusalReason.UNVERIFIED_PATH, str(self.root))
        resolved, form = self.checked_location(path)
        with self._checked_walk(resolved, form, self.build_root.expected) as checked:
            yield checked

    @contextmanager
    def check_part(self, anchor: Path, path: Path) -> Generator[CheckedEntry]:
        """Hold the checked parent of one part inside a build folder that matches a form."""
        if isinstance(self.build_root, MissingBuildRoot):
            raise Refused(RefusalReason.UNVERIFIED_PATH, str(self.root))
        relative = anchor.relative_to(self.root).parts if anchor.is_relative_to(self.root) else ()
        fixed = len(relative) == 2 and relative[1].casefold() in self.names.fixed_machines
        folder, form = self.checked_location(anchor, fixed=fixed)
        if form.empty or form is Form.VERIFY or not path.is_relative_to(folder) or path == folder:
            raise Refused(RefusalReason.UNMATCHED_FORM, str(path))
        if any(not PART_NAME.fullmatch(name) for name in path.relative_to(folder).parts):
            raise Refused(RefusalReason.UNMATCHED_FORM, str(path))
        # Each step opens without links, so a link in the part refuses the walk.
        with self._checked_walk(path, form, self.build_root.expected) as checked:
            yield checked

    @contextmanager
    def check_session(self, path: Path, form: SessionForm) -> Generator[CheckedEntry]:
        """Hold the checked parent of a path in a session form. Use only a guard from read_session_root."""
        if isinstance(self.build_root, MissingBuildRoot):
            raise Refused(RefusalReason.UNVERIFIED_PATH, str(self.root))
        if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(self.root):
            raise Refused(RefusalReason.OUTSIDE_ROOT, str(path))
        if not form.fits(path.relative_to(self.root).parts):
            raise Refused(RefusalReason.UNMATCHED_FORM, str(path))
        # Each step opens without links, so a link in the path refuses the walk.
        with self._checked_walk(path, form, self.build_root.expected) as checked:
            yield checked

    @contextmanager
    def _checked_walk(self, resolved: Path, form: Form | SessionForm, root_identity: Identity) -> Generator[CheckedEntry]:
        with ExitStack() as opened:
            root_fd = os.open(self.root, DIRECTORY_FLAGS)
            _ = opened.callback(os.close, root_fd)
            if identity(os.fstat(root_fd)) != root_identity:
                raise ChangedEntry("the build root changed")
            parent = root_fd
            root_mount = mount_id(root_fd)
            edges: list[tuple[int, str, Identity]] = []
            parts = resolved.relative_to(self.root).parts
            for index, name in enumerate(parts):
                current = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
                _ = opened.callback(os.close, current)
                leaf = index == len(parts) - 1
                info = self._checked_directory(resolved, current, root_identity[0], root_mount, check_submounts=leaf)
                if leaf:
                    break
                edges.append((parent, name, identity(info)))
                parent = current
            else:
                raise Refused(RefusalReason.PROTECTED_PATH)
            if form.empty and os.listdir(current):
                raise Refused(RefusalReason.PARENT_NOT_EMPTY)
            yield CheckedEntry(resolved, parent, name, info, form, self.root, root_identity,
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


def read(*, mount_reader: Callable[[], tuple[Path, ...]] | None = None,
         build_top: Path | None = None, names: KnownNames | None = None,
         allow_missing_root: bool = False) -> RemovalGuard:
    """Read the path templates and mount table once."""
    setting = conf.read("build_folders").origin(PATH_TEMPLATES_KEY, _configured_path_templates)
    if not isinstance(setting, conf.UsableLiveValue):
        raise Refused(RefusalReason.UNAVAILABLE_ROOTS, setting.reason)
    home = Path.home().resolve()
    top = build_top if build_top is not None else home / "build" if sys.platform == "darwin" else Path("/build")
    if any(root != top for root, _ in setting.value) or top == Path("/") or home.is_relative_to(top):
        raise Refused(RefusalReason.INVALID_ROOT, str(top))
    try:
        protected = frozenset(identity(path.stat()) for path in (home, *home.parents))
        root: CheckedBuildRoot | MissingBuildRoot
        try:
            resolved = top.resolve(strict=True)
            root = CheckedBuildRoot(resolved, identity(resolved.stat()))
        except FileNotFoundError:
            if not allow_missing_root:
                raise
            root = MissingBuildRoot(top)
        if (top.is_symlink() or root.path == Path("/") or (allow_missing_root and top != root.path)
                or (isinstance(root, CheckedBuildRoot) and root.expected in protected)):
            raise Refused(RefusalReason.INVALID_ROOT, str(top))
    except (OSError, RuntimeError, ValueError) as error:
        raise Refused(RefusalReason.UNVERIFIED_PATH, str(error)) from error
    return RemovalGuard(home, root, protected, tuple(form for _, form in setting.value), names or known_names(),
                        mount_snapshot(mount_reader or _platform_mount_reader()))


def _platform_mount_reader() -> Callable[[], tuple[Path, ...]]:
    if sys.platform == "darwin":
        return _mac_mount_points
    if sys.platform == "linux":
        return _linux_mount_points
    raise Refused(RefusalReason.UNAVAILABLE_MOUNTS, sys.platform)


def read_session_root(root: Path, *, mount_reader: Callable[[], tuple[Path, ...]] | None = None) -> RemovalGuard:
    """Read the session root and the mount table once. The guard checks only the session forms."""
    home = Path.home().resolve()
    try:
        protected = frozenset(identity(path.stat()) for path in (home, *home.parents))
        resolved = root.resolve(strict=True)
        checked = CheckedBuildRoot(resolved, identity(resolved.stat()))
    except (OSError, RuntimeError, ValueError) as error:
        raise Refused(RefusalReason.UNVERIFIED_PATH, str(error)) from error
    if (not root.is_absolute() or root.is_symlink() or resolved != root or resolved == Path("/")
            or home.is_relative_to(resolved) or checked.expected in protected):
        raise Refused(RefusalReason.INVALID_ROOT, str(root))
    return RemovalGuard(home, checked, protected, (), KnownNames(frozenset(), frozenset()),
                        mount_snapshot(mount_reader or _platform_mount_reader()))


class BuildRemoval(Enum):
    BY_FORM = "the build folder matches a removal form"
    SESSION_FOLDER = "an ended session folder whose Git work is on a remote"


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


class ApprovedCleanupEntry(Protocol):
    @property
    def stamp(self) -> tuple[int, ...]: ...
    @property
    def children(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class ApprovedCleanup:
    entries: Mapping[Path, ApprovedCleanupEntry]
    kind: CleanupRemoval

    def newest_ctime_ns(self) -> int:
        return max(entry.stamp[-1] for entry in self.entries.values())


@dataclass(frozen=True)
class HeldEntry:
    """One entry below its open parent folder."""

    path: Path
    parent: int
    info: os.stat_result
    parent_identity: Identity
    mount: str

    @property
    def name(self) -> str:
        return self.path.name

    def recheck(self) -> None:
        if identity(self.path.parent.stat()) != self.parent_identity:
            raise ChangedEntry("the parent folder changed")
        require_identity(self.parent, self.name, identity(self.info))


@dataclass(frozen=True)
class CleanupTarget:
    checked: CheckedCleanupPath
    approval: ApprovedCleanup


class PartialCleanup(OSError):
    """Keep the completed deletions when a later removal fails."""

    def __init__(self, error: OSError | Refused, deleted: Sequence[Path], *, bytes_freed: int = 0) -> None:
        super().__init__(str(error))
        self.deleted: tuple[Path, ...] = tuple(deleted)
        self.bytes_freed: int = bytes_freed


class RemovalPass(Enum):
    CHECK = "check without removal"
    DELETE = "check and remove"


def remove(checked: CheckedEntry, *, account: Callable[[str, os.stat_result], None] | None = None) -> None:
    """Remove a checked build folder."""
    with _hold_cleanup_changes((checked.path,)):
        _remove(checked, BuildRemoval.BY_FORM, account)


def remove_session_folder(checked: CheckedEntry, *, account: Callable[[str, os.stat_result], None] | None = None) -> None:
    """Remove a checked ended session folder. The caller proved that each Git repository in it is saved.

    Git metadata goes last in each folder, so a stopped removal leaves each clone readable by Git."""
    if checked.form is not SessionForm.FOLDER:
        raise Refused(RefusalReason.UNMATCHED_FORM, str(checked.path))
    with _hold_cleanup_changes((checked.path,)):
        _remove(checked, BuildRemoval.SESSION_FOLDER, account)


class _PathChangeHolds(Protocol):
    def hold_path_changes(self, paths: Iterable[Path]) -> AbstractContextManager[object]: ...


def _hold_cleanup_changes(paths: Iterable[Path]) -> AbstractContextManager[object]:
    from importlib import import_module

    folders = cast(_PathChangeHolds, cast(object, import_module("scripts.lib.build_folders")))
    return folders.hold_path_changes(paths)


def remove_cleanup(checked: CheckedCleanupPath, approval: ApprovedCleanup, *additional: CleanupTarget,
                   before_delete: Callable[[], None] | None = None) -> None:
    """Remove the exact entries approved for cleanup."""
    with _hold_cleanup_changes((checked.path, *(target.checked.path for target in additional))):
        _remove(checked, approval, None, mode=RemovalPass.CHECK)
        for target in additional:
            _remove(target.checked, target.approval, None, mode=RemovalPass.CHECK)
        if before_delete is not None:
            before_delete()
        _delete_cleanup_entries(checked, approval, additional)


def _delete_cleanup_entries(checked: CheckedCleanupPath, approval: ApprovedCleanup,
                            additional: tuple[CleanupTarget, ...]) -> None:
    deleted: list[Path] = []

    bytes_freed = 0

    def record(path: str, info: os.stat_result) -> None:
        nonlocal bytes_freed
        deleted.append(Path(path))
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            bytes_freed += info.st_blocks * 512

    try:
        _remove(checked, approval, record)
        for target in additional:
            _remove(target.checked, target.approval, record)
    except (OSError, Refused) as error:
        if deleted:
            raise PartialCleanup(error, deleted, bytes_freed=bytes_freed) from error
        raise


def _matches_cleanup_stamp(expected: tuple[int, ...], info: os.stat_result, unlinked: int) -> bool:
    current = _stamp(info)
    if unlinked:
        # Removing an approved hard link changes the other links' count and ctime.
        current = (*current[:4], current[4] + unlinked, *current[5:-1], expected[-1])
    return current == expected


def _check_leaf(parent: int, name: str, path: Path, key: Identity, mount: str) -> None:
    leaf = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if identity(os.fstat(leaf)) != key:
            raise ChangedEntry(f"entry changed before open: {path}")
        if mount_id(leaf) != mount:
            raise Refused(RefusalReason.MOUNT, str(path))
    finally:
        os.close(leaf)


def _remove(checked: CheckedEntry | CheckedCleanupPath, approval: ApprovedCleanup | BuildRemoval,
            account: Callable[[str, os.stat_result], None] | None, *, mode: RemovalPass = RemovalPass.DELETE) -> None:
    """Remove the checked entry below the held parent descriptor."""
    checked.recheck()
    cleanup = isinstance(approval, ApprovedCleanup)
    saved_git = (isinstance(approval, ApprovedCleanup) and approval.kind is CleanupRemoval.SAVED_CHECKOUT)
    session = approval is BuildRemoval.SESSION_FOLDER
    parents: list[tuple[int, str, Identity]] = []
    unlinked: dict[Identity, int] = {}

    def check_position() -> None:
        checked.recheck()
        for parent, name, key in parents:
            require_identity(parent, name, key)

    def visit(parent: int, name: str, path: Path, before: os.stat_result) -> None:
        key = identity(before)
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
                    in_tests = isinstance(checked, CheckedEntry) and checked.allows_git(path)
                    if not (in_saved_git or session or in_tests):
                        git_names = {child.casefold() for child in names}
                        if saved_git and path == checked.path and ".git" in names:
                            git_names.discard(".git")
                        if ".git" in git_names or (cleanup and {"head", "objects", "refs"} <= git_names):
                            raise ChangedEntry("holds Git work" if cleanup else GIT_METADATA)
                    if not isinstance(approval, BuildRemoval) and tuple(sorted(names)) != approval.entries[path].children:
                        raise ChangedEntry(f"entries changed before removal: {path}")
                    marker_last = ".git" in names and (session or (saved_git and path == checked.path))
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
                _check_leaf(parent, name, path, key, checked.mount)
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

    if isinstance(checked, CheckedEntry) and checked.form.empty:
        os.rmdir(checked.name, dir_fd=checked.parent)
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
    PASS_END = "pass_end"
    OUTSIDE = "outside"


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


class WalkStopped(OSError):
    """A stop request ended the walk, so the entry stays."""


# The reason that keeps a build folder with Git work.
GIT_METADATA = "the folder contains Git metadata"
# The tests of cargo-berth make Git repositories here, below a build output. Only the kind cargo-berth-output removes them.
TEST_REPOSITORIES = Path("tmp/cargo-berth-templates")


def _never_stop() -> bool:
    return False


# A walk asks this before each entry. The sweep sets it, so a stop signal ends a long walk at once (List 2901).
WALK_STOP: ContextVar[Callable[[], bool]] = ContextVar("WALK_STOP", default=_never_stop)


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_nlink,
            info.st_uid, info.st_gid, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class Survey:
    """What one walk of an entry records (List 2901).

    size is the allocated bytes of the entries below the root, with each hard-linked file one time. newest is the
    newest change time of the root and its entries, in nanoseconds. newest_file is the newest modification time of the files
    that are not empty: a cleanup changes the times of folders and makes lock files. A walk with no checked entry also records the
    device and mount of each folder and any Git metadata, so accept_survey can check the entry later with no second
    walk. test_repositories tells that only TEST_REPOSITORIES holds Git data that would keep the entry.
    """

    fingerprint: str
    size: int
    newest: int
    root: tuple[int, ...]
    mounts: frozenset[tuple[int, str]]
    has_git: bool
    test_repositories: bool
    newest_file: int


def refuse_near_git(checked: CheckedEntry) -> None:
    """Refuse a folder with .git at its top or below its tmp folder, before a slow walk (List 2901).

    This reads only names and follows no link. The walk of survey still checks each other place, so a folder that
    this look cannot read goes on to that walk. It does not enter TEST_REPOSITORIES when the entry allows Git data there.
    """
    stop_requested = WALK_STOP.get()
    root = str(checked.path)
    skipped = str(checked.path / TEST_REPOSITORIES) if checked.allows_test_repositories else ""
    waiting = [root]
    while waiting:
        if stop_requested():
            raise WalkStopped("a stop signal")
        folder = waiting.pop()
        try:
            with os.scandir(folder) as entries:
                children = [(entry.name, entry.path, entry.is_dir(follow_symlinks=False)) for entry in entries]
        except OSError:
            continue
        if any(name.casefold() == ".git" for name, _, _ in children):
            raise ChangedEntry(GIT_METADATA)
        waiting += [path for name, path, is_folder in children
                    if is_folder and path != skipped and (folder != root or name == "tmp")]


BARE_REPOSITORY_NAMES = frozenset({"HEAD", "objects", "refs"})


@dataclass(frozen=True)
class SurveyedEntry:
    """One entry of a walk, as ApprovedCleanup needs it."""

    stamp: tuple[int, ...]
    children: tuple[str, ...]


@dataclass(frozen=True)
class SingleLinkFileFolder(HeldEntry):
    """The survey must find only regular files in this folder."""


@contextmanager
def check_picture(path: Path) -> Generator[tuple[SingleLinkFileFolder, Survey, ApprovedCleanup]]:
    """Hold the parent and check the exact entries that can go."""
    from scripts.review_links import image_store, review_link

    root = review_link.review_root().absolute()
    if (sys.platform != "linux" or path.parent != root / image_store.CHANGE_FOLDER
            or not image_store.IDENTITY.fullmatch(path.name) or root.resolve(strict=True) != root):
        raise Refused(RefusalReason.UNMATCHED_FORM, str(path))
    with check_file_folder(path, "picture") as result:
        yield result


@contextmanager
def check_file_folder(path: Path, kind: str) -> Generator[tuple[SingleLinkFileFolder, Survey, ApprovedCleanup]]:
    """Hold the parent and allow only regular files with one link."""
    with open_folder_parent(path.parent, Path("/"), create=False) as base:
        parent = os.open(path.parent.name, DIRECTORY_FLAGS, dir_fd=base)
        try:
            parent_info = os.fstat(parent)
            if os.fstat(base).st_uid != os.getuid() or parent_info.st_uid != os.getuid():
                raise Refused(RefusalReason.UNVERIFIED_PATH, f"another user owns the {kind} root")
            mount = mount_id(base)
            if mount_id(parent) != mount:
                raise Refused(RefusalReason.MOUNT, str(path.parent))
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise Refused(RefusalReason.UNMATCHED_FORM, str(path))
            checked = SingleLinkFileFolder(path, parent, info, identity(parent_info), mount)
            entries: dict[Path, SurveyedEntry] = {}
            found = survey(path, checked, refuse_bare=True, entries=entries)
            yield checked, found, ApprovedCleanup(entries, CleanupRemoval.PLAIN)
        finally:
            os.close(parent)


def survey(path: Path, checked: CheckedEntry | SingleLinkFileFolder | None = None, *, refuse_bare: bool = False,
           entries: dict[Path, SurveyedEntry] | None = None) -> Survey:
    """Record the identity, size and newest change of each entry without following links.

    With refuse_bare, a folder that has the names of a bare Git repository also counts as Git data.
    When the entry allows Git data in TEST_REPOSITORIES and has some, a bare repository at another place keeps it, also
    without refuse_bare.
    entries gets each entry of the walk, for a removal that takes only these entries.
    """
    digest = hashlib.sha256()
    size = 0
    newest = newest_file = 0
    root: tuple[int, ...] = ()
    mounts: set[tuple[int, str]] = set()
    has_git = in_tests = other_bare = False
    linked: set[tuple[int, int]] = set()
    stop_requested = WALK_STOP.get()

    def visit(parent: int, name: str, relative: str) -> None:
        nonlocal size, newest, newest_file, root, has_git, in_tests, other_bare
        if stop_requested():
            raise WalkStopped("a stop signal")
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if isinstance(checked, SingleLinkFileFolder) and relative != ".":
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise Refused(RefusalReason.UNMATCHED_FORM, str(path / relative))
            _check_leaf(parent, name, path / relative, identity(info), checked.mount)
        digest.update(json.dumps((relative, _stamp(info))).encode())
        newest = max(newest, info.st_mtime_ns)
        if stat.S_ISREG(info.st_mode) and info.st_size:
            newest_file = max(newest_file, info.st_mtime_ns)
        if relative == ".":
            root = _stamp(info)
        elif stat.S_ISDIR(info.st_mode) or info.st_nlink == 1:
            size += info.st_blocks * 512
        elif (inode := (info.st_dev, info.st_ino)) not in linked:
            linked.add(inode)
            size += info.st_blocks * 512
        names: list[str] = []
        if stat.S_ISDIR(info.st_mode):
            descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                if checked is None:
                    mounts.add((info.st_dev, mount_id(descriptor)))
                elif info.st_dev != checked.info.st_dev or mount_id(descriptor) != checked.mount:
                    raise Refused(RefusalReason.MOUNT, str(path / relative))
                if _stamp(os.fstat(descriptor)) != _stamp(info):
                    raise ChangedEntry("folder changed during assessment")
                with os.scandir(descriptor) as found:
                    names = sorted(entry.name for entry in found)
                git = any(child.casefold() == ".git" for child in names)
                bare = BARE_REPOSITORY_NAMES.issubset(names)
                if git or bare:
                    if isinstance(checked, CheckedEntry) and checked.allows_git(path / relative):
                        in_tests = in_tests or git or refuse_bare
                    elif bare and refuse_bare or git and checked is not None:
                        raise ChangedEntry(GIT_METADATA)
                    else:
                        has_git = has_git or git
                        other_bare = other_bare or bare
                for child in names:
                    visit(descriptor, child, f"{relative}/{child}")
                if _stamp(os.fstat(descriptor)) != _stamp(info):
                    raise ChangedEntry("folder changed during assessment")
            finally:
                os.close(descriptor)
        if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(info):
            raise ChangedEntry("entry changed during assessment")
        if entries is not None:
            entries[path / relative] = SurveyedEntry(_stamp(info), tuple(names))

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
    if in_tests and other_bare:
        raise ChangedEntry(GIT_METADATA)
    return Survey(digest.hexdigest(), size, newest, root, frozenset(mounts), has_git, in_tests, newest_file)


def fingerprint(path: Path, checked: CheckedEntry | None = None) -> str:
    """Record the identity of each entry without following links."""
    return survey(path, checked).fingerprint


def accept_survey(found: Survey, checked: CheckedEntry) -> str:
    """Give the fingerprint of a walk made with no checked entry, when it meets the checks of a checked walk.

    The entry must be the walked one, unchanged at its root, on the mount of the checked entry, with no Git metadata.
    A change below the root after the walk shows at removal, when ListedEntry.surveyed walks the row again.
    """
    checked.recheck()
    if _stamp(os.stat(checked.name, dir_fd=checked.parent, follow_symlinks=False)) != found.root:
        raise ChangedEntry("entry changed during assessment")
    if any(mount != (checked.info.st_dev, checked.mount) for mount in found.mounts):
        raise Refused(RefusalReason.MOUNT, str(checked.path))
    if found.has_git:
        raise ChangedEntry(GIT_METADATA)
    return found.fingerprint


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

    def surveyed(self, checked: CheckedEntry) -> Survey:
        """Walk the row once under the caller's locks, and refuse it when it changed since the list was written."""
        found = survey(self.path, checked)
        if found.fingerprint != self.fingerprint:
            raise ChangedEntry("identity or contents changed since the list was written")
        return found

    def verify(self, checked: CheckedEntry) -> None:
        _ = self.surveyed(checked)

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

    def add_checked_part(self, checked: CheckedEntry, anchor: Path, size: int, reason: str, stamp: str) -> bool:
        """Record a part of the anchor build folder that passed the removal guard."""
        return self._add(Tool.BUILD, checked.path, anchor, size, UnknownMaker.NO_EVIDENCE, reason, stamp)

    def add_manual(self, tool: Tool, path: Path, anchor: Path, size: int, reason: str,
                   evidence: ManualReviewEvidence = UnknownMaker.NO_EVIDENCE) -> bool:
        """Record an entry for which the guard grants no removal authority."""
        return self._add(tool, path, anchor, size, evidence, reason, "")

    def add_reviewed(self, path: Path, size: int, reason: str, stamp: str) -> bool:
        """Record an entry of a review with its fingerprint. The guard grants no removal authority for it."""
        return self._add(self.tool, path, path, size, UnknownMaker.NO_EVIDENCE, reason, stamp)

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
    # The seconds that the removal held a Cargo lock; 0 when it held none.
    lock_seconds: float = 0.0


@dataclass(frozen=True)
class Kept:
    reason: str
    # The cause holds for each row of the output, so its other rows are not tried (List 2901).
    stop: bool = False
    # The word of the printed line. A part whose delete failed in a stage is not kept.
    state: str = "kept"


class _BuildRemoval(Protocol):
    def remove_listed_output(self, row: ListedEntry, guard: RemovalGuard) -> Removed | Kept: ...


def _remove_row(row: ListedEntry, guard: RemovalGuard) -> Removed | Kept:
    if row.tool is not Tool.BUILD or not row.fingerprint:
        _ = guard.checked_location(row.path)
        return Kept("the row is for review only")
    from importlib import import_module

    build = cast(_BuildRemoval, cast(object, import_module("scripts.lint.sweep")))
    return build.remove_listed_output(row, guard)


type RowReport = Callable[[ListedEntry, Removed | Kept], None]


def print_row(row: ListedEntry, result: Removed | Kept) -> None:
    """Print one line for each processed row."""
    if isinstance(result, Kept):
        print(f"{result.state} {str(row.path)!r}: {single_line(result.reason)}")
    else:
        print(f"removed {str(row.path)!r}" + (f": {single_line(result.detail)}" if result.detail else ""))


def _verified_rows(path: Path, approved_hash: str) -> tuple[ListedEntry, ...] | None:
    """Give the rows of a complete list that matches its approved hash, or None after a refusal line."""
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
        return None
    return rows


def _remove_rows(rows: Iterable[ListedEntry], guard: RemovalGuard, report: RowReport, *,
                 stop_requested: Callable[[], bool] = lambda: False, stop_at_fault: bool = False) -> None:
    """Process each row. Stop before the next row when stop_requested is true, or after a stop result."""
    for row in rows:
        if stop_requested():
            return
        try:
            result = _remove_row(row, guard)
        except (OSError, Refused, ChangedEntry, RecursionError, ValueError, conf.Unusable) as error:
            result = Kept(single_line(error))
        report(row, result)
        if stop_at_fault and isinstance(result, Kept) and result.stop:
            return


def remove_list(path: Path, approved_hash: str, *, select: Callable[[ListedEntry], bool] = lambda row: True,
                stop_requested: Callable[[], bool] = lambda: False) -> int:
    """Verify the complete list before processing its rows."""
    rows = _verified_rows(path, approved_hash)
    if rows is None:
        return 1
    rows = tuple(row for row in rows if select(row))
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
    _remove_rows(rows, guard, print_row, stop_requested=stop_requested)
    return 0


def remove_listed_rows(path: Path, approved_hash: str, selected: Collection[Path], guard: RemovalGuard,
                       report: RowReport, *, stop_requested: Callable[[], bool] = lambda: False) -> int:
    """Verify the complete list, then process only its selected rows, in list order (List 2901).

    The sweep publishes the list with the rows of one output, then removes those rows before it judges the next output.
    The first stop result ends the rows of the output.
    """
    rows = _verified_rows(path, approved_hash)
    if rows is None:
        return 1
    _remove_rows((row for row in rows if row.path in selected), guard, report, stop_requested=stop_requested,
                 stop_at_fault=True)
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
