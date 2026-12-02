#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Take numbered copies and preserve source before each reset."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Collection, Generator, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
import fcntl
import json
import math
import re
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeGuard, cast, overload, override
from uuid import uuid4

from scripts.buildlog.store import host_name
from scripts.lib import build_folder_lock, build_folders, conf, copy_record, git_files, git_rescue


from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.cargo_target_config import NoCargoManifest, cargo_build_folder, cargo_folder_settings, cargo_home_folder
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.display_text import display_field
from scripts.lib.process_start import ProcessStart, proc_table_start
from scripts.lib import removal_guard
from scripts.lib.sizes import gib
from scripts.mac_test.mirror_root import MacMirrorRoot


if TYPE_CHECKING:
    from scripts.lib import scratch
    from scripts.lib.scratch import BorrowerIndex


# Python writes these folders beside each imported module; they hold no work.
_TOOL_OUTPUT_FOLDERS = ("__pycache__",)


@dataclass(frozen=True)
class ExactCopyRequest:
    """Take the assigned copy number."""

    number: int


@dataclass(frozen=True)
class LowestFreeCopy:
    """Acquire the lowest free copy number."""


CopySelection = ExactCopyRequest | LowestFreeCopy
LOWEST_FREE_COPY = LowestFreeCopy()


@dataclass(frozen=True)
class CopyQueuePosition:
    """Keep the admitted run's queue place when another run takes the copy."""

    episode: str
    since: float


class CopyRepositoryMismatch(ValueError):
    """The copy belongs to a different source repository."""

    def __init__(self, path: Path, source: Path) -> None:
        self.path: Path = path
        self.source: Path = source
        super().__init__(f"copies: {path} belongs to a different repository than {source}")


class CopyGitFailure(RuntimeError):
    """A Git command for the copy failed or timed out."""


def _git(source: Path, *arguments: str, pass_fds: Sequence[int] = (), accepted: tuple[int, ...] = (0,)) -> str:
    timeout = build_folders.repository_git_timeout()
    try:
        result = subprocess.run(["git", "-C", str(source), *arguments],
                                capture_output=True, text=True,
                                pass_fds=tuple(dict.fromkeys((*pass_fds, *build_folders.held_build_folder_descriptors()))),
                                timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise CopyGitFailure(f"git {' '.join(arguments)} in {source}: timed out after {timeout:g} seconds") from error
    if result.returncode not in accepted:
        raise CopyGitFailure(f"git {' '.join(arguments)} in {source}: {result.stderr.strip()}")
    return result.stdout.strip()


def source_checkout(source: Path) -> Path:
    """Read the main checkout, including repositories with separate Git metadata."""
    # --show-cdup prints a line only inside a work tree: the path from source to its top.
    common, current, bare, *cdup = _git(source, "rev-parse", "--path-format=absolute", "--git-common-dir",
                                       "--git-dir", "--is-bare-repository", "--show-cdup").splitlines()
    if common == current and bare == "false":
        if cdup:
            return (source / cdup[0]).resolve()
        return Path(_git(source, "rev-parse", "--show-toplevel").strip())
    first = _git(source, "worktree", "list", "--porcelain").splitlines()[0]
    checkout = Path(first.removeprefix("worktree "))
    configured = _git(source, "--git-dir", common, "config", "--default", str(checkout),
                      "--get", "core.worktree").strip()
    return (Path(common) / configured).resolve()


def _persistent_source(source: Path, hold: Callable[[Path], None]) -> Path:
    seen: set[Path] = set()
    while True:
        record_path = copy_record.record_path(source)
        # Session folders also hold task clones outside the configured scratch root.
        record = copy_record.read_record(record_path if record_path is not None else source / copy_record.RECORD)
        if isinstance(record, copy_record.NotRegistered):
            return source
        if source in seen:
            raise CopyGitFailure(f"copies: copy sources form a cycle at {source}; cannot create a numbered copy")
        seen.add(source)
        original = record.fields.get("source_path") if isinstance(record, copy_record.Registered) else None
        if not isinstance(original, str) or not original or not Path(original).is_dir():
            raise CopyGitFailure(f"copies: {source} has no available persistent source; create its pool from the original repository")
        original_path = Path(original)
        hold(original_path)
        source = source_checkout(original_path)


@contextmanager
def _copy_commit(repository: Path, source: Path, commit: str) -> Generator[None]:
    """Retain one imported commit in the owner repository until the take ends."""
    if git_files.at(repository).common_dir == git_files.at(source).common_dir:
        yield
        return
    reference = f"refs/build-copies/take-{uuid4().hex}"
    previous = _git(repository, "rev-parse", "HEAD")
    try:
        _ = _git(repository, "fetch", "--no-tags", "--no-write-fetch-head", "--force", "--",
                 str(source), f"{commit}:{reference}")
        if not _git(repository, "merge-base", reference, previous, accepted=(0, 1)):
            raise CopyRepositoryMismatch(repository, source)
        yield
    finally:
        _ = _git(repository, "update-ref", "-d", reference)


def _rescue(path: Path, output: Sequence[str] = ()) -> None:
    """Save the source work, but not target, the use stamp or the `output` folders."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{path.name}-{stamp}"
    generated = [path / "target", path / build_folders.COPY_USE_STAMP, *(path / folder for folder in output)]
    try:
        _ = git_rescue.rescue(path, name, generated=generated,
                             pass_fds=build_folders.held_build_folder_descriptors())
    except git_rescue.RescueError as error:
        if "status" not in error.command or "index" not in error.stderr:
            raise
        index = git_files.at(path).git_dir / "index"
        with tempfile.NamedTemporaryFile(prefix=".rescue-index-", dir=path, delete=False) as backup:
            saved_index = Path(backup.name)
        _ = index.replace(saved_index)
        try:
            descriptor = build_folders.build_folder_lock_fd(path)
            _ = _git(path, "read-tree", "HEAD", pass_fds=(descriptor,))
            _ = git_rescue.rescue(path, name, generated=generated,
                                 pass_fds=build_folders.held_build_folder_descriptors())
        except BaseException:
            _ = saved_index.replace(index)
            raise
        saved_index.unlink()


def _enable_worktree_config(path: Path, common_dir: Path, descriptor: int) -> None:
    read_extension = ("config", "--local", "--type=bool", "--get", "extensions.worktreeConfig")
    if _git(path, *read_extension, accepted=(0, 1), pass_fds=(descriptor,)) == "true":
        return
    lock_path = common_dir / "build-copy-config.lock"
    timeout = build_folders.repository_git_timeout()
    with lock_path.open("a") as lock:
        # Git retains the lock if the copy process exits during a write.
        if not build_folder_lock.take_lock(lock.fileno(), fcntl.LOCK_EX, build_folder_lock.ProbeTiming(timeout, 0.05)):
            raise CopyGitFailure(f"{lock_path}: timed out after {timeout:g} seconds waiting for the repository config lock")
        descriptors = (descriptor, lock.fileno())
        if _git(path, *read_extension, accepted=(0, 1), pass_fds=descriptors) == "true":
            return
        # Preserve the main checkout's location when Git enables worktree configuration.
        for key in ("core.worktree", "core.bare"):
            value = _git(path, "config", "--local", "--get", key, accepted=(0, 1), pass_fds=descriptors)
            if value:
                _ = _git(path, "config", "--file", str(common_dir / "config.worktree"),
                         key, value, pass_fds=descriptors)
                _ = _git(path, "config", "--local", "--unset", key, pass_fds=descriptors)
        _ = _git(path, "config", "--local", "extensions.worktreeConfig", "true", pass_fds=descriptors)


def _exclude_copy_target(path: Path, descriptor: int) -> None:
    """Ignore build output in this copy."""
    checkout = git_files.at(path)
    _enable_worktree_config(path, checkout.common_dir, descriptor)
    exclude = checkout.git_dir / "info/exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    missing = [pattern for pattern in ("/target/", f"/{build_folders.COPY_USE_STAMP}")
               if pattern not in text.splitlines()]
    if missing:
        with exclude.open("a") as output:
            _ = output.write(("\n" if text and not text.endswith("\n") else "") + "\n".join(missing) + "\n")
    _ = _git(path, "config", "--worktree", "core.excludesFile", str(exclude), pass_fds=(descriptor,))


@dataclass(frozen=True)
class LeasedCopy:
    """The source and Cargo paths of a held test copy."""

    path: Path
    repository: str
    number: int
    env: Mapping[str, str]
    pass_fds: tuple[int, ...]

    @property
    def cargo_dir(self) -> Path:
        return self.path / "target"


def _copy_order(parent: Path) -> Generator[int]:
    try:
        numbers = build_folders.copy_numbers(parent)
    except FileNotFoundError:
        numbers = {}
    existing = {number for number, folder in numbers.items() if folder}
    yield from sorted(existing)
    number = 1
    while True:
        if number not in existing:
            yield number
        number += 1


@contextmanager
def take_copy(source: Path, commit: str, *, showrunner: str, unit: str, work: str,
              purpose: str, selection: CopySelection = LOWEST_FREE_COPY) -> Generator[LeasedCopy]:
    """Take the assigned number or the first free copy."""
    with ExitStack() as sources, ExitStack() as unit_claim:
        def hold_source(path: Path) -> None:
            for descriptor in sources.enter_context(build_folders.git_source_claims(path)):
                _ = sources.enter_context(build_folders.inherit_build_lock(descriptor))

        try:
            hold_source(source)
            repository = _persistent_source(source_checkout(source), hold_source)
            if repository != source:
                hold_source(repository)
        except build_folders.BuildFolderClaimHeld as error:
            raise build_folders.CopySourceBusy(str(error)) from error
        name = build_folders.repo_word(repository)
        floor = sources.enter_context(build_folders.mac_numbered_copy_lease(name))
        revision = _git(source, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
        if _git(source, "ls-tree", revision, "--", "target", build_folders.COPY_USE_STAMP):
            raise CopyGitFailure(f"{revision}: the commit tracks a reserved copy path")
        parent = build_folders.unit_folder(name, unit)
        checkout = build_folders.CopyCheckout(repository, revision)
        numbers = (selection.number,) if isinstance(selection, ExactCopyRequest) else _copy_order(parent)
        _ = sources.enter_context(_copy_commit(repository, source, revision))
        _ = unit_claim.enter_context(build_folders.unit_allocation_lock(parent, exclusive=False))
        for number in numbers:
            spec = build_folders.BuildFolderSpec(kind="copy", parent=build_folders.build_root(),
                suffix_length=0, repository=name, number=number, showrunner=showrunner, unit=unit,
                work=work, purpose=purpose, copy_checkout=checkout, machine=host_name())
            candidate = build_folders.build_folder_path(spec)
            with ExitStack() as held:
                try:
                    claims = held.enter_context(build_folders.build_folder_creation(candidate))
                    for claim in claims:
                        _ = held.enter_context(build_folders.inherit_build_lock(claim))
                    path = held.enter_context(build_folders.copy_build_folder(spec))
                except build_folders.CopySourceBusy:
                    raise
                except build_folders.BuildFolderClaimHeld as error:
                    if error.path != candidate and error.path != candidate.resolve():
                        raise
                    continue
                except (BlockingIOError, FileExistsError):
                    continue
                descriptor = build_folders.build_folder_lock_fd(path)
                record = build_folders.numbered_copy_record(path)
                if not isinstance(record, build_folders.NumberedCopySource):
                    continue
                build_folders.mark_folder_use(path)
                index = record.git_directory / "index"
                index.with_name("index.lock").unlink(missing_ok=True)
                if not os.path.lexists(index):
                    _ = _git(path, "read-tree", "HEAD", pass_fds=(descriptor,))
                scan = ("ls-files", "--others", "--directory", "--no-empty-directory", "-z", "--exclude=/target/",
                        *(f"--exclude={folder}/" for folder in _TOOL_OUTPUT_FOLDERS))
                rescued = False
                try:
                    untracked = _git(path, *scan, "--exclude-standard", pass_fds=(descriptor,))
                except CopyGitFailure as error:
                    if isinstance(error.__cause__, subprocess.TimeoutExpired):
                        raise
                    _rescue(path)
                    rescued = True
                    untracked = _git(path, *scan, "--exclude-standard", pass_fds=(descriptor,))
                if any(name.endswith("/") for name in untracked.split("\0")):
                    print(f"kept for a manual removal list: {path} (build_copies, untracked folders)", file=sys.stderr)
                    continue
                unit_claim.close()
                target = path / "target"
                if target.is_symlink():
                    target.unlink()
                _exclude_copy_target(path, descriptor)
                if not rescued:
                    output = _git(path, *scan, "--ignored", pass_fds=(descriptor,))
                    _rescue(path, [entry for entry in output.split("\0") if entry.endswith("/")])
                _ = _git(path, "update-index", "--really-refresh", accepted=(0, 1))
                _ = _git(path, "checkout", "--force", "--detach", revision)
                _ = _git(path, "clean", "-ffx", "--exclude=/target",
                         f"--exclude=/{build_folders.COPY_USE_STAMP}")
                target.mkdir(exist_ok=True)
                build_folders.record_numbered_copy_source(path, repository, revision)
                yield LeasedCopy(path, name, number, MappingProxyType({
                    "CARGO_TARGET_DIR": str(target), "CARGO_BUILD_BUILD_DIR": str(target),
                    build_folders.NUMBERED_COPY_LOCK_ENV: str(descriptor),
                    build_folders.COPY_KEEP_ENV: str(build_folders.copy_keep_file(path)),
                }), (descriptor, *claims, *floor))
                return
        if isinstance(selection, ExactCopyRequest):
            raise BlockingIOError(f"{parent}: assigned copy {selection.number} is unavailable")


def limit_copy_size(copy: LeasedCopy, limit: int) -> None:
    """Discard Cargo output when a held copy exceeds its size limit."""
    size = _size(copy.path)
    if size > limit:
        if not build_folders.reset_numbered_copy_cargo(copy.path):
            raise BlockingIOError(f"{copy.cargo_dir}: the build output or a child lease is held")
        copy.cargo_dir.mkdir()
        print(f"copies: {copy.path} was {size / 2**30:g} GiB, over its {limit / 2**30:g} GiB limit. "
              + "The maker deleted its Cargo output.")


class BuildFolderInUse(RuntimeError):
    """The folder is busy or the claim cannot verify that it is free."""


class CopyNoLongerExpired(BuildFolderInUse):
    """The copy no longer meets the expiry cutoff."""


class BuildFolderReviewOnly(BuildFolderInUse):
    """The inventory can list this folder, but the claim cannot admit it."""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"{path}: review only: {reason}")
        self.reason: str = reason


@dataclass(frozen=True)
class UnusedBuildFolder:
    path: Path
    bytes: int
    reason: str
    review_only: bool = False


def _borrower_index() -> BorrowerIndex:
    from scripts.lib import scratch

    return scratch.build_folder_borrowers()


def _disk_bytes(path: Path) -> int:
    reading = subprocess.run(["du", "-skx", str(path)], capture_output=True, text=True, check=True,
                             timeout=build_folders.repository_git_timeout())
    return int(reading.stdout.split(maxsplit=1)[0]) * 1024


def _numbered_candidate(path: Path, root: Path) -> bool:
    """Verify the path. Return True for a numbered copy and False for a temporary folder."""
    parts = path.relative_to(root).parts
    if (not parts or build_folders.excluded_build_root_child(parts[0]) or not stat.S_ISDIR(path.lstat().st_mode)
            or path.resolve(strict=True) != root.resolve() / Path(*parts)):
        raise BuildFolderInUse(f"{path}: the folder path is not verified")
    temporary = build_folders.is_temporary_build_folder
    if len(parts) <= 2 and temporary(path) and (len(parts) == 1 or not temporary(path.parent)):
        return False
    if (isinstance(build_folders.parse_resolved_form(path, root), build_folders.BuildCopy)
            and not temporary(path.parent) and not temporary(path.parent.parent)):
        return True
    raise BuildFolderInUse(f"{path}: expected a numbered copy or temporary build folder")


def _copy_source(path: Path) -> build_folders.NumberedCopySource:
    record = build_folders.numbered_copy_record(path)
    if isinstance(record, build_folders.UnreadableNumberedCopySource):
        raise BuildFolderInUse(record.reason)
    if isinstance(record, build_folders.NoNumberedCopySource):
        raise BuildFolderInUse(f"{path}: no numbered copy source record")
    copy = record.copy if isinstance(record, build_folders.NumberedCopyRemovalPending) else record
    for folder, identity in ((copy.path, copy.checkout_identity), (copy.git_directory, copy.git_identity),
                             (copy.common_directory, copy.common_identity)):
        if build_folders.CopyDirectoryIdentity.from_stat(folder.lstat()) != identity:
            raise BuildFolderInUse(f"{folder}: the directory identity changed")
    return copy


def _busy_mark_check(path: Path, copy: build_folders.NumberedCopySource | None, locks: ExitStack
                     ) -> Callable[[Path, set[str], set[str]], None]:
    held: set[Path] = set()

    def hold(folder: Path, *, shared: bool = False) -> None:
        mark = folder / build_folders.BUSY
        if mark in held:
            return
        try:
            descriptor = build_folders.open_busy_mark(mark, create=False)
        except FileNotFoundError:
            return
        _ = locks.callback(os.close, descriptor)
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BuildFolderInUse(f"{mark}: the busy mark is held") from error
        if not os.path.samestat(os.fstat(descriptor), mark.lstat()):
            raise BuildFolderInUse(f"{mark}: the busy mark changed")
        held.add(mark)

    if copy is not None:
        hold(copy.common_directory, shared=True)
        hold(copy.git_directory)
    hold(path.parent)

    def inspect(folder: Path, folders: set[str], files: set[str]) -> None:
        if copy is not None and (".git" in folders or ".git" in files):
            checkout = git_files.at(folder)
            if checkout.common_dir != checkout.git_dir:
                hold(checkout.common_dir, shared=not checkout.common_dir.is_relative_to(path))
            hold(checkout.git_dir)
        elif copy is not None and git_files.is_git_directory(folders, files):
            common = git_files.objects_in_git_directory(folder).parent
            if common != folder:
                hold(common, shared=not common.is_relative_to(path))
            hold(folder)
        if build_folders.BUSY in folders or build_folders.BUSY in files:
            hold(folder)

    return inspect


def _require_ended(state: scratch.Live | scratch.Ended | scratch.Unknown) -> None:
    from scripts.lib import scratch

    if isinstance(state, scratch.Live):
        raise BuildFolderInUse(state.why)
    if isinstance(state, scratch.Unknown):
        raise BuildFolderInUse(state.reason)


def _check_unused_folder(path: Path, root: Path, *, numbered: bool, snapshot: BorrowerIndex | None) -> None:
    if not numbered and path.parent != root and build_folders.is_temporary_build_folder(path.parent):
        raise BuildFolderInUse(f"{path.parent}: the parent has a temporary folder lease")
    with ExitStack() as probes:
        lease = probes.enter_context(build_folders.folder_removal_lease(path, root=root, wait=False))
        if isinstance(lease, build_folders.RemovalLockHeld):
            raise BuildFolderInUse(f"{lease.lock}: a lease lock is active")
        if (not isinstance(lease, build_folders.HeldFolderRemovalLease)
                or build_folders.lease_path(path).name not in lease.sidecar_identities()):
            raise BuildFolderInUse(f"{path}: the lease cannot be verified")
        owner = lease.owner_state(allow_released=numbered)
        if owner is not build_folders.LeaseOwnerState.ENDED:
            raise BuildFolderInUse(f"{path}: the lease owner is {owner.value}")

        copy = _copy_source(path) if numbered else None
        roots = (path, copy.git_directory) if copy is not None else (path,)
        if not build_folders.may_remove_build_path(path) or not build_folders.may_remove_folder_tree(*roots):
            raise BuildFolderInUse(f"{path}: the folder or a mount is protected")
        inspect = _busy_mark_check(path, copy, probes)
        child = build_folders.hold_child_leases(path, probes, wait=False, check_owners=True,
                                               review_temporary=not numbered, inspect=inspect)
        if isinstance(child, build_folders.RemovalLockHeld):
            raise BuildFolderInUse(f"{child.lock}: a lease lock or owner is active")
        if child is not None:
            raise BuildFolderInUse(f"{path}: a child lease cannot be verified")
        borrowers = _borrower_index() if snapshot is None else snapshot
        _require_ended(borrowers.lifetime(path, object_roots=roots))


@contextmanager
def _claim_unused_folder(path: Path, root: Path, *, snapshot: BorrowerIndex | None = None) -> Generator[str]:
    with ExitStack() as claim:
        try:
            numbered = _numbered_candidate(path, root)
            _ = claim.enter_context(build_folders.build_folder_claim_lock(
                path, root, exclusive=True, create=snapshot is None))
            if numbered and os.path.lexists(build_folders.copy_keep_file(path)):
                raise BuildFolderInUse(f"{path}: the numbered copy has a keep file")
            _check_unused_folder(path, root, numbered=numbered, snapshot=snapshot)
        except BuildFolderInUse:
            raise
        except build_folders.TemporaryFolderReview as error:
            raise BuildFolderReviewOnly(path, str(error)) from error
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            raise BuildFolderInUse(f"{path}: {error}") from error
        yield "free numbered copy" if numbered else "ownerless temporary build folder"


@contextmanager
def claim_unused_build_folder(path: Path) -> Generator[None]:
    """Hold the claim while the caller removes a verified unused build folder."""
    with _claim_unused_folder(path, build_folders.build_root()):
        yield


@dataclass(frozen=True)
class ReleasedCopy:
    """The owner released an idle numbered copy and its Git worktree entry."""

    path: Path
    bytes_freed: int


@dataclass(frozen=True)
class KeptCopy:
    """The numbered copy stays because it is busy or its state cannot be verified."""

    path: Path
    reason: str


CopyRelease = ReleasedCopy | KeptCopy


def release_unit_copies(parent: Path) -> list[CopyRelease]:
    """Remove each idle numbered copy of one unit folder under the pool locks. A busy copy stays."""
    try:
        numbers = build_folders.copy_numbers(parent)
    except FileNotFoundError:
        return []
    return [_release_copy(parent / str(number), present=present) for number, present in sorted(numbers.items())]


def _release_copy(path: Path, *, present: bool) -> CopyRelease:
    try:
        if not present:
            return _finish_saved_removal(path)
        with claim_unused_build_folder(path):
            record = build_folders.numbered_copy_record(path)
            copy = record.copy if isinstance(record, build_folders.NumberedCopyRemovalPending) else record
            if not isinstance(copy, build_folders.NumberedCopySource):
                return KeptCopy(path, "no numbered copy source record")
            size = _disk_bytes(path)
            if isinstance(record, build_folders.NumberedCopySource):
                with build_folders.folder_removal_lease(path, wait=False) as lease:
                    if not isinstance(lease, build_folders.HeldFolderRemovalLease):
                        return KeptCopy(path, "the copy lock is held")
                    build_folders.mark_numbered_copy_removal(record)
            if not build_folders.remove_build_folder(path, wait=False):
                return KeptCopy(path, "the guarded removal kept the folder")
            _remove_worktree_entry(copy)
            return ReleasedCopy(path, size)
    except BuildFolderInUse as error:
        return KeptCopy(path, str(error))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return KeptCopy(path, f"{path}: {error}")


def _finish_saved_removal(path: Path) -> CopyRelease:
    """Finish a removal that stopped after the folder was gone; only the records remain."""
    record = build_folders.numbered_copy_record(path)
    if not isinstance(record, build_folders.NumberedCopyRemovalPending):
        return KeptCopy(path, f"{path}: the copy records remain without a saved removal")
    root = build_folders.build_root()
    try:
        with build_folders.build_folder_claim_lock(path, root, exclusive=True):
            with build_folders.folder_removal_lease(path, root=root, wait=False) as lease:
                if isinstance(lease, build_folders.RefusedRemovalLease):
                    return KeptCopy(path, f"{path}: the copy lock or keep file prevents removal")
                if os.path.lexists(path) or build_folders.numbered_copy_record(path) != record:
                    return KeptCopy(path, f"{path}: the saved removal changed")
                _remove_worktree_entry(record.copy)
            if not build_folders.remove_build_folder(path, wait=False):
                return KeptCopy(path, "the guarded removal kept the copy records")
    except build_folders.BuildFolderClaimHeld as error:
        return KeptCopy(path, str(error))
    return ReleasedCopy(path, 0)


def _remove_worktree_entry(copy: build_folders.NumberedCopySource) -> None:
    """Remove the copy's entry under the source's .git/worktrees after its checkout is gone."""
    entry = copy.git_directory
    try:
        info = entry.lstat()
    except FileNotFoundError:
        return
    if (entry.parent != copy.common_directory / "worktrees"
            or build_folders.CopyDirectoryIdentity.from_stat(info) != copy.git_identity):
        raise BuildFolderInUse(f"{entry}: the Git worktree entry changed")
    pointer = entry / "gitdir"
    try:
        try:
            descriptor = os.open(pointer, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            # An earlier removal can delete the pointer before it deletes the entry.
            pass
        else:
            with os.fdopen(descriptor, encoding="utf-8") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("expected a regular file")
                target = stream.read().strip()
            if not target or (entry / target).resolve() != copy.path / ".git":
                raise ValueError("the file names a different checkout")
    except (OSError, ValueError, RuntimeError) as error:
        raise BuildFolderInUse(f"{pointer}: cannot verify the Git back-pointer: {error}") from error
    shutil.rmtree(entry)


@dataclass(frozen=True)
class CopyRemoval:
    description: str
    pruned: tuple[Path, ...] = ()


def _removed_with_pruning(description: str, parent: build_folders.GateTestRunsParent | None) -> CopyRemoval:
    if parent is not None:
        try:
            result = build_folders.prune_test_runs_parents(parent)
            if isinstance(result, build_folders.PrunedTestRunsParents):
                return CopyRemoval(description, result.paths)
            if result in (build_folders.TestRunsParentPrune.WORKTREE_OUTPUT_PRESENT,
                          build_folders.TestRunsParentPrune.WORKTREE_OUTPUT_CLAIMED):
                return CopyRemoval(f"{description}. Kept {parent.path}: {result.value}")
        except OSError as error:
            print(f"kept {parent.path}: {error}", file=sys.stderr)
    return CopyRemoval(description)


def remove_numbered_copy(path: Path, *, unused_before: float | Literal["any age"] = "any age") -> CopyRemoval:
    """Remove a free numbered copy or finish the cleanup of an absent copy.

    Return what was removed. Raise BuildFolderInUse when the copy is busy, kept, borrowed or cannot be verified.
    If the caller gives a cutoff, verify the age of an idle copy while holding the claim.
    Raise CopyGitFailure if Git pruning fails after removal.
    git worktree prune drops only entries whose checkout folder is gone.
    """
    parent = build_folders.gate_test_runs_parent(path, build_folders.build_root().resolve())
    if not os.path.lexists(path):
        if isinstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending):
            result = _finish_saved_removal(path)
            if isinstance(result, KeptCopy):
                raise BuildFolderInUse(result.reason)
            return _removed_with_pruning("saved removal of a removed copy", parent)
        if build_folders.remove_copy_pair(path):
            return _removed_with_pruning("lock and lease pair of a removed copy", parent)
        raise BuildFolderInUse(f"{path}: the copy folder is gone, but its lock is held or its removal is pending")
    with claim_unused_build_folder(path):
        if (unused_before != "any age"
                and not isinstance(build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending)
                and not build_folders.expired_folder(path, cutoff=unused_before)):
            raise CopyNoLongerExpired("the numbered copy no longer meets the expiry cutoff")
        copy = _copy_source(path)
        if not build_folders.remove_build_folder(path, wait=False):
            raise BuildFolderInUse(f"{path}: the guarded removal kept the copy")
    try:
        _ = _git(copy.source, "worktree", "prune")
    except OSError as error:
        raise CopyGitFailure(f"git worktree prune in {copy.source}: {error}") from error
    finally:
        removal = _removed_with_pruning("numbered copy", parent)
    return removal


def remove_leftover(pair: build_folders.LeftoverPair | build_folders.GateTestRunsParent | build_folders.BuildUnitParent,
                    ) -> CopyRemoval | build_folders.PrunedTestRunsParents | build_folders.TestRunsParentPrune:
    """Remove a leftover pair, an ended test run, or an empty parent."""
    path = pair.path
    if isinstance(pair, build_folders.BuildUnitParent):
        build_folders.prune_build_unit(pair)
        return CopyRemoval("empty build unit folder")
    if isinstance(pair, (build_folders.CopyTestRunsParent, build_folders.NamedTestRunsParent)):
        result = build_folders.prune_test_runs_parents(pair)
        if result is build_folders.TestRunsParentPrune.COPY_PRESENT or result is build_folders.TestRunsParentPrune.COPY_CLAIMED:
            raise BuildFolderInUse(result.value)
        return result
    if not os.path.lexists(path):
        result = build_folders.release_removed_folder(path)
        if result is not build_folders.FolderPairRelease.RELEASED:
            raise BuildFolderInUse(f"{path}: {result.value}")
        description = "lock and lease pair of a removed folder"
    elif isinstance(pair, build_folders.NamedFolderPair):
        result = remove_finished_output(path)
        if isinstance(result, removal_guard.Kept):
            raise BuildFolderInUse(result.reason)
        description = "finished worktree output"
        return CopyRemoval(f"{description}. {result.detail}" if result.detail else description)
    else:
        if not build_folders.test_run_owner_ended(path):
            raise BuildFolderInUse(f"{path}: the lease does not prove that the test run process has ended")
        if not build_folders.remove_build_folder(path, wait=False):
            raise BuildFolderInUse(f"{path}: the guarded removal kept the test run folder")
        description = "test run folder of an ended process"
    if isinstance(pair, build_folders.GateTestRunPair):
        return _removed_with_pruning(description, pair.parent)
    return CopyRemoval(description)


FINISHED_REASON = "finished build folder"
PROC_DIR = "/proc"
DELETED_SUFFIX = " (deleted)"
NEXTEST_ARG = "nextest"
MAC_BUILD_PS = ("ps", "-axww", "-o", "pid=,ppid=,args=")
MAC_BUILD_PS_TIMEOUT = 10
MAC_TARGET_ARGUMENT = re.compile(r"(?:^|\s)--target-dir(?:=|\s+)(\S+)")
DOC_DIR = "doc"
DOC_LOCK_NAME = ".lock"
LOCK_NAMES = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")
FINGERPRINT_DIR = ".fingerprint"
RUSTC_INFO = ".rustc_info.json"
HASHED_DIRS = (".fingerprint", "build", "deps", "examples")
INCREMENTAL_DIR = "incremental"
DAY_SECONDS = 86_400


@dataclass(frozen=True)
class UnobservedHolderStart:
    """The target record does not contain a process start identity."""


@dataclass(frozen=True)
class TargetUse:
    """A live process using a target directory, and how."""

    pid: int
    how: str
    start: ProcessStart | UnobservedHolderStart = field(default=UnobservedHolderStart(), compare=False)


@dataclass(frozen=True)
class TargetOwner:
    target: str


@dataclass(frozen=True)
class OutsideTargets:
    """No scanned target owns this path."""


class TargetOwnerIndex(Sequence[str]):
    """One pass's resolved targets and memo of the deepest owner of each path."""

    def __init__(self, targets: Sequence[str], *, identify_holders: bool = False) -> None:
        self.targets: tuple[str, ...] = tuple(targets)
        self.checked_targets: tuple[str, ...] = self.targets
        self.rechecking: bool = False
        self.identify_holders: bool = identify_holders
        self.by_path: dict[str, TargetOwner] = {
            os.path.realpath(target): TargetOwner(target) for target in targets
        }
        self.prefixes: tuple[str, ...] = tuple(path.rstrip(os.sep) + os.sep for path in self.by_path)
        self.path_owners: dict[str, TargetOwner | OutsideTargets] = dict(self.by_path)
        self.source_owners: dict[str, TargetOwner | OutsideTargets] = {}

    @overload
    def __getitem__(self, index: int) -> str: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[str, ...]: ...

    @override
    def __getitem__(self, index: int | slice) -> str | tuple[str, ...]:
        return self.targets[index]

    @override
    def __len__(self) -> int:
        return len(self.targets)

    def owner(self, path: str) -> TargetOwner | OutsideTargets:
        """Resolve a path from a build tree or another source once per pass."""
        owner = self.source_owners.get(path)
        if owner is None:
            owner = self.process_owner(os.path.realpath(path))
            self.source_owners[path] = owner
        return owner

    def process_owner(self, path: str) -> TargetOwner | OutsideTargets:
        """Use a kernel-resolved /proc path directly; look up each distinct path once."""
        owner = self.path_owners.get(path)
        if owner is not None:
            return owner
        if not path.startswith(self.prefixes):
            owner = OutsideTargets()
            self.path_owners[path] = owner
            return owner
        parent = path
        while True:
            owner = self.by_path.get(parent)
            if owner is not None:
                self.path_owners[path] = owner
                return owner
            parent = os.path.dirname(parent)


def mapped_files(maps: bytes) -> Iterator[str]:
    """Read each named file from a process's maps once, including paths with spaces."""
    for line in maps.splitlines():
        fields = line.split(None, 5)
        if len(fields) == 6 and fields[5].startswith(b"/"):
            yield fields[5].decode(errors="replace")


class BuildRunner(Enum):
    VERIFY = "verify.sh"
    NEXTEST = "cargo-nextest"
    OTHER = ""


def build_runner(argv: Sequence[str]) -> BuildRunner:
    if not argv:
        return BuildRunner.OTHER
    command = os.path.basename(argv[0])
    if command == BuildRunner.VERIFY.value:
        return BuildRunner.VERIFY
    if command in ("bash", "sh", "zsh", "dash") and os.path.basename(
            next((arg for arg in argv[1:] if not arg.startswith("-")), "")) == BuildRunner.VERIFY.value:
        return BuildRunner.VERIFY
    if command == BuildRunner.NEXTEST.value or NEXTEST_ARG in argv[1:2]:
        return BuildRunner.NEXTEST
    return BuildRunner.OTHER


def process_uses(targets: Sequence[str], proc: str = PROC_DIR, *,
                 read_start: Callable[[int, Path], ProcessStart] = proc_table_start) -> dict[str, TargetUse]:
    """Find one live process that uses each target, with one scan of /proc.

    A process uses a target when its executable, working directory, or a mapped file lies under it.
    A cargo-nextest or verify.sh process also uses the targets of its workspace.
    This keeps targets busy between test binaries and while verify.sh waits in the build queue.
    Without /proc, as on the Mac, the scan finds no use.

    Ignore executable and mapped paths that end with "(deleted)".
    Their blocks remain until the process exits, and the sweep cannot remove or damage those files.
    A process with only deleted files under a target does not keep it busy if its working directory is outside.
    """
    owners = targets if isinstance(targets, TargetOwnerIndex) else TargetOwnerIndex(targets)
    found: dict[str, TargetUse] = {}
    checked = owners.checked_targets
    restricted = owners.rechecking
    prefixes = tuple(path.rstrip(os.sep) + os.sep for path, owner in owners.by_path.items()
                     if owner.target in checked) if restricted else ()
    exact_roots = tuple(prefix[:-1] for prefix in prefixes)
    encoded_prefixes = tuple(os.fsencode(prefix) for prefix in prefixes)
    proc_root = Path(proc)

    try:
        names = [name for name in os.listdir(proc) if name.isdigit()]
    except OSError:
        return found

    for name in names:
        if len(found) == len(checked):
            break
        pid = int(name)
        start = read_start(pid, proc_root) if owners.identify_holders else UnobservedHolderStart()
        base = os.path.join(proc, name)
        try:
            exe = os.readlink(os.path.join(base, "exe"))
            cwd = os.readlink(os.path.join(base, "cwd"))
            with open(os.path.join(base, "maps"), "rb") as handle:
                maps = handle.read()
            with open(os.path.join(base, "cmdline"), "rb") as handle:
                argv = [arg.decode(errors="replace") for arg in handle.read().split(b"\0") if arg]
        except OSError:
            continue
        for path, how in ((exe, "runs"), (cwd, "works in")):
            if path.endswith(DELETED_SUFFIX) and how == "runs":
                continue
            if restricted and path not in exact_roots and not path.startswith(prefixes):
                continue
            owner = owners.process_owner(path)
            if isinstance(owner, TargetOwner) and owner.target in checked:
                _ = found.setdefault(owner.target, TargetUse(pid, f"{how} {path}", start))
        matching_maps = not restricted or any(prefix in maps for prefix in encoded_prefixes)
        for path in mapped_files(maps) if matching_maps else ():
            if path.endswith(DELETED_SUFFIX):
                continue
            owner = owners.process_owner(path)
            if isinstance(owner, TargetOwner) and owner.target in checked:
                _ = found.setdefault(owner.target, TargetUse(pid, f"maps {path}", start))
        runner = build_runner(argv)
        if runner is not BuildRunner.OTHER:
            for target in workspace_targets(
                    argv, cwd, os.path.join(base, "environ"), owners, verify_runner=runner is BuildRunner.VERIFY):
                if target in checked:
                    _ = found.setdefault(target, TargetUse(pid, f"runs {runner.value} in {cwd}", start))
    return {target: found[target] for target in owners if target in found}


def workspace_targets(argv: list[str], cwd: str, environ: str, targets: Sequence[str], *,
                      verify_runner: bool) -> list[str]:
    """Resolve Cargo's artifact and intermediate folders through one busy check."""
    try:
        with open(environ, "rb") as handle:
            entries = handle.read().decode(errors="replace").split("\0")
    except OSError:
        entries = []
    environment = dict(entry.split("=", 1) for entry in entries if "=" in entry)
    settings = cargo_folder_settings(argv, cwd, environment)
    cargo_home = cargo_home_folder(cwd, environment)
    try:
        chosen = {cargo_build_folder(setting, argv, cwd, cargo_home) if key == "build-dir"
                  else os.path.realpath(setting.base / setting.value) for key, setting in settings.items()}
    except NoCargoManifest:
        return [] if verify_runner else list(targets)
    except (OSError, ValueError):
        return list(targets)
    owners = targets if isinstance(targets, TargetOwnerIndex) else TargetOwnerIndex(targets)
    chosen_owners = {owner.target for path in chosen
                     if isinstance(owner := owners.process_owner(path), TargetOwner)}
    return [owner.target for path, owner in owners.by_path.items() if owner.target in chosen_owners
            or ("target-dir" not in settings
                and (cwd + os.sep).startswith(os.path.dirname(path) + os.sep))]


@dataclass(frozen=True)
class BuildProcessScanUnavailable:
    reason: str


@dataclass(frozen=True)
class NoBuildProcessUse:
    """No process names this target."""


@dataclass(frozen=True)
class MacProcess:
    parent_pid: int
    arguments: str


MacProcessTable = Mapping[int, MacProcess]


def mac_build_process_use(path: Path) -> TargetUse | BuildProcessScanUnavailable | NoBuildProcessUse:
    """Find the folder path in the Mac process list."""
    return mac_process_table_use(read_mac_process_table(), path)


def read_mac_process_table() -> MacProcessTable | BuildProcessScanUnavailable:
    """Read the Mac process list once."""
    try:
        result = subprocess.run(MAC_BUILD_PS, capture_output=True, text=True, check=True,
                                timeout=MAC_BUILD_PS_TIMEOUT)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        return BuildProcessScanUnavailable(f"cannot read the Mac process list: {removal_guard.single_line(error)}")
    processes: dict[int, MacProcess] = {}
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) != 3 or any(not re.fullmatch(r"[0-9]{1,10}", value) for value in fields[:2]):
            return BuildProcessScanUnavailable("invalid Mac process list from ps")
        pid = int(fields[0])
        if pid in processes:
            return BuildProcessScanUnavailable("duplicate PID in the Mac process list from ps")
        processes[pid] = MacProcess(int(fields[1]), fields[2])
    if not processes:
        return BuildProcessScanUnavailable("empty Mac process list from ps")
    return processes


def mac_process_table_use(processes: MacProcessTable | BuildProcessScanUnavailable,
                          path: Path) -> TargetUse | BuildProcessScanUnavailable | NoBuildProcessUse:
    """Find the folder path in one read of the Mac process list."""
    if isinstance(processes, BuildProcessScanUnavailable):
        return processes
    caller = os.getpid()
    excluded = {caller}
    caller_row = processes.get(caller)
    parent = caller_row.parent_pid if caller_row is not None else os.getppid()
    while parent and parent not in excluded:
        excluded.add(parent)
        ancestor = processes.get(parent)
        if ancestor is None:
            break
        parent = ancestor.parent_pid

    # ps can print paths with spaces without quotes.
    folder = str(path).casefold()
    target = re.compile(re.escape(folder) + r"(?=$|[/ ])")
    for pid, process in processes.items():
        if pid in excluded:
            continue
        if target.search(process.arguments.casefold()):
            return TargetUse(pid, "names this folder in its arguments")
        for token in process.arguments.split():
            argument = token.partition("=")[2] if token.startswith("--") else token
            argument = argument.strip("\"'")
            if not os.path.isabs(argument):
                continue
            normalized = os.path.normpath(argument).casefold()
            if normalized == folder or normalized.startswith(folder + "/"):
                return TargetUse(pid, "names this folder in its arguments")
            if os.path.exists(argument):
                resolved = os.path.realpath(argument).casefold()
                if resolved == folder or resolved.startswith(folder + "/"):
                    return TargetUse(pid, "names this folder in its arguments")
        # ps does not report the working folder for a relative target.
        for argument in MAC_TARGET_ARGUMENT.finditer(process.arguments):
            named = argument[1].lstrip("\"'")
            if named and not named.startswith("/"):
                return BuildProcessScanUnavailable(f"Mac process {pid} names a relative target with an unknown working folder")
    return NoBuildProcessUse()


def build_trees(root: str, *, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
                check_cancelled: Callable[[], None] = lambda: None) -> list[str]:
    """Directories under root that hold a .fingerprint/ dir."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return find_build_trees(root, lint_settings.whole("sweep_max_tree_depth"),
                            lint_settings=lint_settings, check_cancelled=check_cancelled)


def find_build_trees(root: str, depth: int, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    check_cancelled: Callable[[], None],
    profile_markers: tuple[str, ...] = (FINGERPRINT_DIR,),
) -> list[str]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    trees: list[str] = []
    frontier = [root]
    for _ in range(depth + 1):
        next_frontier: list[str] = []
        for directory in frontier:
            check_cancelled()
            if directory != root and is_cargo_target(directory, lint_settings=lint_settings, check_cancelled=check_cancelled):
                continue
            if any(os.path.isdir(os.path.join(directory, marker)) for marker in profile_markers):
                trees.append(directory)
                continue
            try:
                with os.scandir(directory) as entries:
                    next_frontier.extend(
                        entry.path for entry in entries if entry.is_dir(follow_symlinks=False)
                    )
            except OSError:
                continue
        frontier = next_frontier
    return trees


def has_cargo_tag(directory: str) -> bool:
    """Check whether the cache tag identifies Cargo output."""
    from scripts.lib import scratch

    try:
        with open(os.path.join(directory, scratch.CACHE_TAG), "rb") as handle:
            return scratch.CARGO_TAG_LINE in handle.read(512).decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False


def is_cargo_target(directory: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    check_cancelled: Callable[[], None] = lambda: None,
) -> bool:
    """Check whether Cargo built output in this directory."""
    from scripts.lib import scratch

    return (os.path.isfile(os.path.join(directory, RUSTC_INFO))
            or (os.path.isfile(os.path.join(directory, scratch.CACHE_TAG)) and has_cargo_tag(directory)
                and bool(build_trees(directory, lint_settings=lint_settings, check_cancelled=check_cancelled))))


@dataclass(frozen=True)
class TargetLocksAcquired:
    held: list[int]


@dataclass(frozen=True)
class TargetLockBusy:
    path: str


def target_lock_paths(trees: list[str]) -> list[str]:
    """Cargo's locks and the style lock held between Cargo commands."""
    from scripts.lib import scratch

    paths = [os.path.join(tree, name) for tree in trees for name in LOCK_NAMES]
    style_targets = {parent for tree in trees for parent in (Path(tree), *Path(tree).parents)
                     if parent.name == scratch.STYLE_TARGET_NAME}
    paths.extend(str(target / scratch.STYLE_LOCK_NAME) for target in sorted(style_targets))
    return paths


def lock_trees(trees: list[str]) -> TargetLocksAcquired | TargetLockBusy:
    """Take every regular build folder lock without waiting."""
    held: list[int] = []
    with ExitStack() as acquired:
        for path in target_lock_paths(trees):
            try:
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    return TargetLockBusy(path)
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            except OSError:
                return TargetLockBusy(path)
            _ = acquired.callback(os.close, fd)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return TargetLockBusy(path)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return TargetLockBusy(path)
            held.append(fd)
        _ = acquired.pop_all()
    return TargetLocksAcquired(held)


def release(held: list[int]) -> None:
    for fd in held:
        os.close(fd)


def try_lock(path: str, *, create: bool = True) -> int | None:
    """An exclusive lock on path, created if missing, without waiting; None when
    another process holds it."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def finite_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def target_deletes_path() -> Path:
    from scripts.lint import tmp_sweep

    return tmp_sweep.state_dir() / tmp_sweep.TARGET_DELETES_NAME


def read_target_deletes(path: Path, now: float) -> dict[str, float]:
    try:
        raw = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {root: float(at) for root, at in cast(dict[str, object], raw).items()
            if finite_number(at) and now - DAY_SECONDS <= at <= now}


def record_deleted_targets(roots: Collection[str]) -> None:
    if not roots:
        return
    path = target_deletes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        deleted = read_target_deletes(path, now)
        deleted.update(dict.fromkeys(roots, now))
        write_text_atomic(path, json.dumps(deleted) + "\n")


@dataclass(frozen=True)
class BuildHoldTarget:
    """A target reserved for a named build hold holder, including between steps."""

    holder: str


def hold_trees(root: str, depth: int, settings: conf.ConfigRead) -> list[str]:
    return find_build_trees(root, depth, lint_settings=settings, check_cancelled=lambda: None)


def build_hold_targets(targets: Sequence[str], known_trees: dict[str, list[str]], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    proc: str = PROC_DIR,
    mapped_workspaces: Callable[[Path], tuple[Path, ...]] = lambda _: (),
    read_trees: Callable[[str, int, conf.ConfigRead], list[str]] = hold_trees,
) -> dict[str, BuildHoldTarget]:
    """Protect session workspaces and recently written build trees without reading build output."""
    from scripts.build_hold import build_hold
    from scripts.lib import scratch
    from scripts.message import sessions

    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    state = build_hold.read_holders(build_hold.holder_directory())
    if isinstance(state, build_hold.NoHolders):
        return {}
    records = sessions.live_sessions()
    own_deletes = read_target_deletes(target_deletes_path(), time.time())
    protected: dict[str, BuildHoldTarget] = {}
    lookback = lint_settings.number("sweep_holder_lookback_seconds")
    delete_grace = lint_settings.number("sweep_delete_stamp_grace_seconds")
    tree_depth = lint_settings.whole("sweep_max_tree_depth")
    for holder in state.holders:
        folders: list[Path] = []
        for record in records:
            if record["sessionId"] != holder.key:
                continue
            try:
                folder = Path(os.readlink(Path(proc) / str(record["pid"]) / "cwd")).resolve(strict=True)
            except OSError:
                continue
            if folder.is_dir():
                folders.append(folder)
        if not folders:
            print(f"lint sweep: {holder.name} holds natedev builds; its working folder was not found")
        # Allow the configured interval for clock and filesystem differences.
        changed_since = holder.since.timestamp() - lookback
        for root in targets:
            if root in protected:
                continue
            mapped_hold = any(
                folder.is_relative_to(workspace)
                for workspace in mapped_workspaces(Path(root))
                for folder in folders)
            if mapped_hold or any(Path(root).resolve().is_relative_to(folder) for folder in folders):
                protected[root] = BuildHoldTarget(holder.name)
                continue
            if root not in known_trees:
                known_trees[root] = read_trees(root, tree_depth, lint_settings)
            own_delete = own_deletes.get(str(Path(root).resolve()), float("-inf"))
            paths = [os.path.join(root, scratch.USE_STAMP)]
            for tree in known_trees[root]:
                paths.extend([tree, *(os.path.join(tree, name) for name in (*HASHED_DIRS, INCREMENTAL_DIR))])
            for path in paths:
                try:
                    changed = os.stat(path).st_mtime
                except OSError:
                    continue
                # A delete changes its parent folder's mtime; allow the configured timestamp tolerance.
                if changed >= changed_since and changed > own_delete + delete_grace:
                    protected[root] = BuildHoldTarget(holder.name)
                    break
    return protected


InodeKey = tuple[int, int]


def folder_file_blocks(directory: str, excluded: Collection[str] = ()) -> Iterator[tuple[InodeKey, int]]:
    frontier = [directory]
    while frontier:
        try:
            with os.scandir(frontier.pop()) as entries:
                listed = list(entries)
        except OSError:
            continue
        for entry in listed:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                if entry.path not in excluded:
                    frontier.append(entry.path)
            else:
                yield (info.st_dev, info.st_ino), info.st_blocks * 512


def _folder_file_bytes(directory: str) -> int:
    """Count each file inode once."""
    return sum(dict(folder_file_blocks(directory)).values())


@dataclass(frozen=True)
class ConfirmedDeletion:
    """Blocks freed, failed attempts, and successful unlinks or directory removals."""

    bytes: int
    failures: int
    removed: int = 0
    device_bytes: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class UnconfirmedReclaim:
    """Old names are gone, but their blocks may still belong to a renamed or linked inode."""

    removed: int
    paths: tuple[str, ...]


@dataclass(frozen=True)
class PendingUnlink:
    path: str
    device: int
    inode: int
    blocks: int
    links: int
    directory: bool
    modified_ns: int = 0
    size: int = 0


@overload
def removed_entry_account(entry: PendingUnlink, confirmed: Literal[True]) -> ConfirmedDeletion: ...


@overload
def removed_entry_account(entry: PendingUnlink, confirmed: Literal[False]) -> UnconfirmedReclaim: ...


def removed_entry_account(entry: PendingUnlink, confirmed: bool) -> ConfirmedDeletion | UnconfirmedReclaim:
    """Only a returned unlink of the last link proves reclaimed blocks."""
    if not confirmed:
        return UnconfirmedReclaim(1, (entry.path,))
    freed = entry.blocks if not entry.directory and entry.links == 1 else 0
    return ConfirmedDeletion(freed, 0, 1, {entry.device: freed})


class LeasedCargoGroup(Enum):
    MAC_OUTPUT = "the caller holds the output locks for this group"


def remove_checked_entry(checked: removal_guard.CheckedEntry,
                         lease: build_folders.FreeFolderRemovalLease | LeasedCargoGroup) -> ConfirmedDeletion:
    freed = removed = 0
    device_bytes: dict[int, int] = {}

    def account(path: str, before: os.stat_result) -> None:
        nonlocal freed, removed
        entry = PendingUnlink(path, before.st_dev, before.st_ino, before.st_blocks * 512,
                              before.st_nlink, stat.S_ISDIR(before.st_mode))
        result = removed_entry_account(entry, True)
        freed += result.bytes
        removed += result.removed
        device_bytes[entry.device] = device_bytes.get(entry.device, 0) + result.bytes

    def delete(staged: build_folders.CheckedRemovalTree) -> None:
        removal_guard.remove(replace(checked, path=staged.path, parent=staged.parent, name=staged.path.name),
                             account=account)

    failures = 0
    try:
        if isinstance(lease, LeasedCargoGroup):
            removal_guard.remove(checked, account=account)
        elif not lease.remove_tree(checked.path, checked.info, wait=False, delete=delete):
            failures = 1
    except (OSError, removal_guard.Refused) as error:
        if isinstance(lease, LeasedCargoGroup):
            print(display_field(f"{error} (kept {checked.path})"))
        else:
            print(f"kept {checked.path}: {removal_guard.single_line(error)}")
        failures = 1
    return ConfirmedDeletion(freed, failures, removed, device_bytes)


def record_sweep_removal(target: str,
                         cause: Literal[
                             "budget take", "floor take", "abandoned session", "finished worktree", "copy release",
                         ],
                         bytes_freed: int, extent: Literal["whole", "partial"], at: float) -> bool:
    """One build-log row per target take, including when stdout is discarded."""
    from scripts.buildlog import record

    try:
        record.sweep_trim(os.path.abspath(target), bytes_freed, extent, cause, at)
    except OSError as error:
        print(f"lint sweep: could not record removal of {target}: {error}", file=sys.stderr)
        return False
    return True


def whole_folder_build_held(target: str) -> bool:
    return bool(build_hold_targets([target], {}))


@contextmanager
def form_folder_locks(path: Path, *, reserve_name: bool = False, root: Path | None = None) -> Generator[str | build_folders.FreeFolderRemovalLease]:
    """Check leases, busy marks, and Cargo locks."""
    from scripts.lib import scratch

    with build_folders.folder_removal_lease(path, children=True, wait=False,
                                          root=root, transient_lock=reserve_name) as lease:
        if isinstance(lease, build_folders.RefusedRemovalLease):
            yield "the folder or a child holds a lease"
            return
        with scratch.busy_locks(path, create=False) as idle:
            if not idle:
                yield "the folder is busy"
                return
            doc = path / DOC_DIR
            has_doc = removal_guard.is_real_directory(doc)
            doc_lock = try_lock(str(doc / DOC_LOCK_NAME), create=False) if has_doc else None
            if has_doc and doc_lock is None:
                yield "the rustdoc lock is held or missing"
                return
            try:
                locks = lock_trees([str(path), *build_trees(str(path))])
                if isinstance(locks, TargetLockBusy):
                    yield f"the Cargo lock is busy: {locks.path}"
                    return
                try:
                    yield lease
                finally:
                    release(locks.held)
            finally:
                if doc_lock is not None:
                    os.close(doc_lock)


def form_folder_use(path: Path, guard: removal_guard.RemovalGuard,
                    uses: Mapping[str, TargetUse] | None = None, *,
                    platform: str = sys.platform,
                    check_hold: Callable[[str], bool] = whole_folder_build_held,
                    read_linux_uses: Callable[[Sequence[str]], Mapping[str, TargetUse]] = process_uses,
                    read_mac_use: Callable[[Path], TargetUse | BuildProcessScanUnavailable | NoBuildProcessUse] = mac_build_process_use,
                    ) -> str:
    """Give the reason that a whole build folder is in use, or an empty text.

    A caller that checks many folders passes one process scan for all of them in uses.
    """
    from scripts.lint import tmp_sweep
    from scripts.mac_test import floor_claims

    target = str(path)
    if platform == "darwin":
        settings = conf.read("mac_test")
        claims = floor_claims.read_claims(settings.number("probe_timeout_s"))
        if path.relative_to(guard.root).parts[0] in claims.repositories or claims.holds(
                target, floor_claims.mirror_local_path(MacMirrorRoot.read(settings).relative)):
            return "a Mac claim protects this folder"
    elif check_hold(target):
        return "a build hold protects this folder"
    if use := tmp_sweep.live_entry_use(path):
        return use
    if platform == "darwin":
        mac_use = read_mac_use(path)
        if isinstance(mac_use, BuildProcessScanUnavailable):
            return mac_use.reason
        if isinstance(mac_use, TargetUse):
            return f"pid {mac_use.pid} {mac_use.how}"
    elif use := (read_linux_uses([target]) if uses is None else uses).get(target):
        return f"pid {use.pid} {use.how}"
    return ""


def form_last_used(path: Path, mtime: float) -> float:
    from scripts.lib.scratch import USE_STAMP

    try:
        return max(mtime, (path / USE_STAMP).lstat().st_mtime)
    except FileNotFoundError:
        return mtime


def check_whole_folder(guard: removal_guard.RemovalGuard, path: Path,
                       plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
                       *,
                       check_use: Callable[[Path, removal_guard.RemovalGuard], str]) -> int | removal_guard.Kept:
    """Return the assessed size or the reason the folder stays."""
    with guard.check(path) as checked, form_folder_locks(path) as lease:
        checked.recheck()
        kept = lease if isinstance(lease, str) else check_use(path, guard)
        if kept:
            return removal_guard.Kept(kept)
        size = _folder_file_bytes(str(path))
        stamp = removal_guard.fingerprint(path, checked)
        if isinstance(plan, removal_guard.RemovalList):
            _ = plan.add_checked(checked, size, reason, stamp)
        return size


def assess_whole_folder(guard: removal_guard.RemovalGuard, path: Path,
                        plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
                        uses: Mapping[str, TargetUse] | None = None, *,
                        check_use: Callable[
                            [Path, removal_guard.RemovalGuard, Mapping[str, TargetUse] | None], str,
                        ] = form_folder_use) -> None:
    """List one whole folder that passes the guard, the folder locks and the use check."""
    try:
        result = check_whole_folder(
            guard, path, plan, reason, check_use=lambda target, guard: check_use(target, guard, uses),
        )
    except (OSError, removal_guard.Refused) as error:
        print(f"kept {path}: {removal_guard.single_line(error)}")
        return
    if isinstance(result, removal_guard.Kept):
        print(f"kept {str(path)!r}: {result.reason}")
        return
    print(f"would remove {path}: {gib(result)}" + ("" if reason == "idle build folder" else f" ({reason})"))


@contextmanager
def finished_output_removal_lock(path: Path, root: Path) -> Generator[None]:
    """Hold the lock that worktree make takes before it assigns output."""
    from scripts.worktree.worktree_records import move_folder

    move = move_folder().resolve() / "move"
    busy = BlockingIOError("another worktree move or make is in progress")
    changed = ValueError("the worktree move lock changed")
    with (build_folder_lock.hold_named_lock(move, Path(move.anchor), mode=fcntl.LOCK_EX, create=True,
                                           busy=busy, changed=changed),
          build_folders.build_folder_claim_lock(path, root, exclusive=True)):
        yield


def record_output_delete(path: str) -> None:
    record_deleted_targets([os.path.realpath(path)])


def remove_listed_output(row: removal_guard.ListedEntry, guard: removal_guard.RemovalGuard, *,
                         check_use: Callable[[Path, removal_guard.RemovalGuard], str],
                         record_delete: Callable[[str], None] = record_output_delete,
                         ) -> removal_guard.Removed | removal_guard.Kept:
    if row.path != row.anchor:
        return removal_guard.Kept("a whole build folder must match the selected path")
    path = str(row.path)
    finished = row.reason == FINISHED_REASON
    with guard.check(row.path) as checked, ExitStack() as locks:
        if finished:
            _ = locks.enter_context(finished_output_removal_lock(row.path, guard.root))
        lease = locks.enter_context(form_folder_locks(row.path, reserve_name=finished, root=guard.root))
        checked.recheck()
        if isinstance(lease, str):
            return removal_guard.Kept(lease)
        if reason := check_use(row.path, guard):
            return removal_guard.Kept(reason)
        if form_last_used(row.path, checked.info.st_mtime) > row.assessed_ns / 1_000_000_000:
            return removal_guard.Kept("the build folder was used after assessment")
        row.verify(checked)
        if finished:
            form = build_folders.parse_resolved_form(row.path, guard.root)
            if not isinstance(form, build_folders.WorktreeOutput) or not build_folders.worktree_removed(
                    form, copy_record.worktree_root()):
                return removal_guard.Kept("the output is no longer a finished worktree output")
        account = remove_checked_entry(checked, lease)
        cause: Literal["budget take", "floor take", "finished worktree"] = (
            "floor take" if row.reason == "below the free-space floor"
            else "finished worktree" if row.reason == FINISHED_REASON else "budget take")
        extent = "partial" if account.failures else "whole"
        stamp_error = ""
        if account.removed and not account.failures:
            try:
                record_delete(path)
            except OSError as error:
                stamp_error = f"cannot save the deletion stamp: {removal_guard.single_line(error)}"
        if account.removed and not record_sweep_removal(path, cause, account.bytes, extent, time.time()):
            if not account.failures:
                detail = "cannot save the removal in the build log"
                return removal_guard.Removed(f"{stamp_error}. {detail}" if stamp_error else detail)
            return removal_guard.Kept("cannot save the partial removal in the build log")
        if account.failures or not account.removed:
            return removal_guard.Kept("removal did not complete")
        return removal_guard.Removed(stamp_error)


def remove_finished_output(path: Path) -> removal_guard.Removed | removal_guard.Kept:
    """Assess one finished worktree output and apply its removal row."""
    form = build_folders.parse_resolved_form(path, build_folders.build_root().resolve())
    if not isinstance(form, build_folders.WorktreeOutput):
        return removal_guard.Kept("the folder exists; remove the worktree or output with its own tool")
    workspace = copy_record.worktree_root()
    if not build_folders.worktree_removed(form, workspace):
        return removal_guard.Kept("the worktree still exists or its repository folder is unavailable")
    plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
    try:
        guard = removal_guard.read()
        assessed = check_whole_folder(guard, path, plan, FINISHED_REASON, check_use=form_folder_use)
        if isinstance(assessed, removal_guard.Kept):
            return assessed
        _ = plan.publish()
        return remove_listed_output(plan.rows[path], guard, check_use=form_folder_use)
    except (OSError, removal_guard.Refused, ValueError, conf.Unusable) as error:
        return removal_guard.Kept(removal_guard.single_line(error))


@dataclass(frozen=True)
class FinishedNumberedCopy:
    """A numbered copy selected for the guarded removal check."""

    path: Path


@dataclass(frozen=True)
class FinishedBuildFolders:
    """Candidates for the sweep's two guarded removal paths."""

    worktree_outputs: tuple[Path, ...] = ()
    numbered_copies: tuple[FinishedNumberedCopy, ...] = ()


def finished_build_folders(root: Path, plan: removal_guard.RemovalList | removal_guard.ListMode,
                           cutoff: float) -> FinishedBuildFolders:
    """List saved copy removals and expired folders for review, and assess finished worktree output."""
    copy_paths: set[Path] = set()
    for record in build_folders.numbered_copy_records():
        if isinstance(record, build_folders.NumberedCopyRemovalPending):
            path = record.copy.path
            copy_paths.add(path)
            print(f"kept for a manual removal list: {path} (sweep, saved numbered copy removal)")
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, path, root, 0, "saved numbered copy removal")
    finished: list[Path] = []
    for path, form in build_folders.form_folders(root, removal_guard.PROTECTED_TOP):
        if (isinstance(form, build_folders.WorktreeOutput)
                and build_folders.worktree_removed(form, copy_record.worktree_root())):
            finished.append(path)
            continue
        if isinstance(form, build_folders.CiOutput) or not build_folders.expired_folder(path, cutoff=cutoff):
            continue
        if isinstance(form, build_folders.BuildCopy):
            copy_paths.add(path)
        print(f"kept for a manual removal list: {path} (sweep, expired build folder)")
        if isinstance(plan, removal_guard.RemovalList):
            _ = plan.add_manual(removal_guard.Tool.BUILD, path, root, 0, "expired build folder")
    if finished:
        try:
            guard = removal_guard.read()
        except removal_guard.Refused as error:
            print(f"kept {len(finished)} finished build folders: {removal_guard.single_line(error)}")
        else:
            uses = process_uses([str(path) for path in finished])
            for path in finished:
                assess_whole_folder(guard, path, plan, FINISHED_REASON, uses)
    return FinishedBuildFolders(tuple(finished), tuple(FinishedNumberedCopy(path) for path in sorted(copy_paths)))


def remove_finished_numbered_copy(row: FinishedNumberedCopy, *, cutoff: float) -> int:
    """Use the numbered copy claim to check a listed copy again before removal."""
    path = str(row.path)
    status = 0
    try:
        size = _folder_file_bytes(path)
        try:
            _ = remove_numbered_copy(row.path, unused_before=cutoff)
        except CopyGitFailure as error:
            print(f"kept Git entry for {path!r}: {removal_guard.single_line(error)}")
            status = 1
    except CopyNoLongerExpired as error:
        print(f"kept {path!r}: {error}")
        return 0
    except (BuildFolderInUse, OSError, subprocess.SubprocessError) as error:
        print(f"kept {path!r}: {removal_guard.single_line(error)}")
        return 1
    print(f"removed numbered copy {path!r}")
    return status if record_sweep_removal(path, "copy release", size, "whole", time.time()) else 1


def _inventory_entry(path: Path, root: Path, borrowers: BorrowerIndex) -> UnusedBuildFolder | None:
    try:
        review_only = False
        try:
            with _claim_unused_folder(path, root, snapshot=borrowers) as reason:
                pass
        except BuildFolderReviewOnly as review:
            reason = review.reason
            review_only = True
        return UnusedBuildFolder(path, _disk_bytes(path), reason, review_only=review_only)
    except (BuildFolderInUse, OSError, ValueError, subprocess.SubprocessError):
        return None


def _current_unit_names() -> set[str] | None:
    from scripts.production import staff

    try:
        return {row.name for row in staff.local_snapshot().rows
                if not isinstance(row.worktree, staff.RemovedWorktree)}
    except staff.StaffUnreadable:
        return None


def _unused_unit_entry(unit: Path, root: Path, copies: set[Path]) -> UnusedBuildFolder | None:
    try:
        with build_folders.unit_allocation_lock(unit, root=root, exclusive=True, create=False,
                                                require_existing=not copies):
            if not build_folders.may_remove_build_path(unit) or not build_folders.may_remove_folder_tree(unit):
                return None
            directory = unit.lstat()
            if not stat.S_ISDIR(directory.st_mode) or unit.resolve(strict=True) != root.resolve() / unit.relative_to(root):
                return None
            size = directory.st_blocks * 512
            for entry in unit.iterdir():
                inode = entry.lstat()
                if entry in copies and stat.S_ISDIR(inode.st_mode):
                    continue
                name = build_folders.metadata_folder_name(entry.name)
                if not stat.S_ISREG(inode.st_mode) or name == entry.name or entry.with_name(name) not in copies:
                    return None
                size += inode.st_blocks * 512
            return UnusedBuildFolder(unit, size, "gone unit with free numbered copies")
    except (OSError, ValueError, RuntimeError):
        return None


def _temporary_folders(root: Path) -> Iterator[Path]:
    with suppress(OSError), os.scandir(root) as repositories:
        for repo in repositories:
            if build_folders.excluded_build_root_child(repo.name) or not repo.is_dir(follow_symlinks=False):
                continue
            path = Path(repo.path)
            if build_folders.is_temporary_build_folder(path):
                yield path
                continue
            with suppress(OSError), os.scandir(path) as children:
                for child in children:
                    folder = Path(child.path)
                    if child.is_dir(follow_symlinks=False) and build_folders.is_temporary_build_folder(folder):
                        yield folder


def unused_build_folders(root: Path) -> list[UnusedBuildFolder]:
    """List unused numbered copies, gone units, and ownerless temporary folders."""
    borrowers = _borrower_index()
    current = _current_unit_names()
    found: list[UnusedBuildFolder] = []
    units = sorted(path for path in build_folders.copy_unit_folders(
        root, exclude_root_child=build_folders.excluded_build_root_child) if isinstance(path, Path))
    for unit in units:
        if not isinstance(build_folders.parse_resolved_form(unit / "1", root), build_folders.BuildCopy):
            continue
        try:
            numbers = build_folders.copy_numbers(unit)
        except OSError:
            continue
        free = [entry for number, exists in sorted(numbers.items())
                if exists and (entry := _inventory_entry(unit / str(number), root, borrowers)) is not None]
        found.extend(free)
        if current is not None and unit.name not in current and len(free) == len(numbers):
            entry = _unused_unit_entry(unit, root, {copy.path for copy in free})
            if entry is not None:
                found.append(entry)
    for path in sorted(_temporary_folders(root)):
        entry = _inventory_entry(path, root, borrowers)
        if entry is not None:
            found.append(entry)
    return found


def _size(path: Path) -> int:
    total = 0
    for directory, folders, files in os.walk(path):
        current = Path(directory)
        for name in (*folders, *files):
            total += (current / name).lstat().st_size
    return total


def main(argv: Sequence[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run a command in a numbered test copy.")
    commands = parser.add_subparsers(required=True)
    run = commands.add_parser("run")
    _ = run.add_argument("--source", type=Path, required=True)
    _ = run.add_argument("--commit", required=True)
    _ = run.add_argument("--showrunner", required=True)
    _ = run.add_argument("--unit", required=True)
    _ = run.add_argument("--work", required=True)
    _ = run.add_argument("--purpose", required=True)
    _ = run.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = cast(list[str], args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    try:
        with take_copy(cast(Path, args.source), cast(str, args.commit), showrunner=cast(str, args.showrunner),
                       unit=cast(str, args.unit), work=cast(str, args.work), purpose=cast(str, args.purpose)) as copy:
            if not command:
                print(copy.path, flush=True)
                _ = sys.stdin.read(1)
                return 0
            descriptor = build_folders.build_folder_lock_fd(copy.path)
            environment = {**os.environ, **copy.env, "BUILD_FOLDER": str(copy.path),
                           "BUILD_FOLDER_LOCK_FD": str(descriptor)}
            return build_folders.run_build_command(command, path=copy.path, environment=environment,
                                                   pass_fds=build_folders.held_build_folder_descriptors())
    except (OSError, ValueError, CopyGitFailure, subprocess.SubprocessError) as error:
        print(f"copies: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
