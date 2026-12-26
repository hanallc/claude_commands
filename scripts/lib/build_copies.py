#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Take numbered copies and preserve source before each reset."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol, cast
from uuid import uuid4

from scripts.buildlog.store import host_name
from scripts.lib import build_copy_wait, build_folder_lock, build_folders, copy_record, git_files, git_rescue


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
    """A Git command or registration cleanup for the copy failed."""


@dataclass(frozen=True)
class CopyStaffNames:
    """The staff names to use for a numbered copy."""

    unit: str
    showrunner: str


class CopyStaffUnavailable(ValueError):
    """The caller has no staff owner for a numbered copy."""


def copy_staff_names(reference: str) -> CopyStaffNames:
    """Get the owner's name and the name of its parent from local staff."""
    from scripts.production import staff

    if not reference:
        raise CopyStaffUnavailable("the caller has no staff row or unit owner")
    try:
        rows = staff.local_snapshot()
    except staff.StaffAbsent:
        raise CopyStaffUnavailable("the caller has no staff row or unit owner") from None
    except staff.StaffUnreadable as error:
        reason = " ".join(str(error).splitlines())
        raise CopyStaffUnavailable(f"cannot read the caller's staff record: {reason}") from error
    member = rows.owner_of(reference)
    if member is None:
        raise CopyStaffUnavailable("the caller has no staff row or unit owner")
    parent = rows.parent_of(member)
    return CopyStaffNames(unit=member.name, showrunner=parent.name if parent is not None else member.name)


def _git(source: Path, *arguments: str, pass_fds: Sequence[int] = (), accepted: tuple[int, ...] = (0,),
         env: Mapping[str, str] | None = None) -> str:
    timeout = build_folders.repository_git_timeout()
    inherited = (*pass_fds, *build_folders.held_build_folder_descriptors())
    read_only = build_folders.git_read_only(arguments)
    git_changes: tuple[Path, ...] | None = () if read_only else None
    if arguments[0] in {"clean", "read-tree", "update-index"} or arguments[:3] == ("checkout", "--force", "--detach"):
        try:
            git_changes = (git_files.locate(source).git_dir,)
        except git_files.NotACheckout:
            pass
    try:
        # Wait for a short hold of another run on the same checkout (L2887).
        with build_folders.checked_git_child(
            source, () if read_only else (source,), inherited, git_changes=git_changes,
            read_git=arguments[0] == "ls-tree", wait=True,
        ) as (child, descriptors):
            can_pin = child is not None and not build_folders.git_read_only(arguments) and arguments[0] not in {"worktree", "--git-dir"}
            if can_pin and child is not None:
                env = {**(os.environ if env is None else env), **child.environment(), "GIT_WORK_TREE": str(child.work_tree)}
            result = subprocess.run(["git", "-C", str(source), *arguments], capture_output=True, text=True,
                                    pass_fds=descriptors, timeout=timeout, env=env)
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


def _copy_sources(source: Path) -> tuple[Path, tuple[Path, ...], tuple[tuple[Path, int, int], ...]]:
    paths = [source]
    repository = _persistent_source(source_checkout(source), paths.append)
    checkouts = tuple(dict.fromkeys((*paths, repository)))
    stores: dict[Path, os.stat_result] = {}
    for path in checkouts:
        git = git_files.locate(path)
        stores.update(((git.git_dir, git.git_dir_status), (git.common_dir, git.common_dir_status)))
    return repository, checkouts, tuple((path, info.st_dev, info.st_ino) for path, info in stores.items())


@contextmanager
def _copy_commit(repository: Path, source: Path, commit: str) -> Generator[tuple[build_copy_wait.TakeReference, ...]]:
    """Retain one imported commit in the owner repository until the take ends."""
    owner = git_files.at(repository)
    if owner.common_dir == git_files.at(source).common_dir:
        yield ()
        return
    status = owner.common_dir_status
    take = build_copy_wait.TakeReference(repository, owner.toplevel, owner.git_dir, owner.common_dir,
                                         status.st_dev, status.st_ino, f"refs/build-copies/take-{uuid4().hex}")
    reference = take.name
    previous = _git(repository, "rev-parse", "HEAD")
    try:
        _ = _git(repository, "fetch", "--no-tags", "--no-write-fetch-head", "--force", "--",
                 str(source), f"{commit}:{reference}")
        if not _git(repository, "merge-base", reference, previous, accepted=(0, 1)):
            raise CopyRepositoryMismatch(repository, source)
        yield (take,)
    finally:
        try:
            build_copy_wait.remove_take_reference(take)
        except (build_copy_wait.TakeReferenceFailure, subprocess.TimeoutExpired) as error:
            raise CopyGitFailure(str(error)) from error


_COPY_OUTPUT = ("target", build_folders.COPY_USE_STAMP)


def _rescue(path: Path, output: Sequence[str] = (), *, reserved: Sequence[str] = _COPY_OUTPUT) -> None:
    """Save the source work, but not target, the use stamp or the `output` folders."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{path.name}-{stamp}"
    generated = [path / name for name in (*reserved, *output)]
    try:
        with build_folders.child_publication_descriptors((), build_folders.held_build_folder_descriptors()) as descriptors:
            _ = git_rescue.rescue(path, name, generated=generated, pass_fds=descriptors)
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
            with build_folders.child_publication_descriptors((), build_folders.held_build_folder_descriptors()) as descriptors:
                _ = git_rescue.rescue(path, name, generated=generated, pass_fds=descriptors)
        except BaseException:
            _ = saved_index.replace(index)
            raise
        saved_index.unlink()


class UntrackedCopyDirectories(ValueError):
    """Keep a copy that contains untracked directories."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path}: untracked folders")


def _prepare_copy_contents(path: Path, git_directory: Path, descriptor: int,
                           before_rescue: Callable[[], None], *, reserved: Sequence[str] = _COPY_OUTPUT) -> None:
    index = git_directory / "index"
    index.with_name("index.lock").unlink(missing_ok=True)
    if not os.path.lexists(index):
        _ = _git(path, "read-tree", "HEAD", pass_fds=(descriptor,))
    scan = ("ls-files", "--others", "--directory", "--no-empty-directory", "-z", "--exclude=/target/",
            *(f"--exclude=/{name}" for name in reserved if name not in _COPY_OUTPUT),
            *(f"--exclude={folder}/" for folder in _TOOL_OUTPUT_FOLDERS))
    rescued = False
    try:
        untracked = _git(path, *scan, "--exclude-standard", pass_fds=(descriptor,))
    except CopyGitFailure as error:
        if isinstance(error.__cause__, subprocess.TimeoutExpired):
            raise
        _rescue(path, reserved=reserved)
        rescued = True
        untracked = _git(path, *scan, "--exclude-standard", pass_fds=(descriptor,))
    if any(name.endswith("/") for name in untracked.split("\0")):
        raise UntrackedCopyDirectories(path)
    before_rescue()
    if not rescued:
        output = _git(path, *scan, "--ignored", pass_fds=(descriptor,))
        _rescue(path, [entry for entry in output.split("\0") if entry.endswith("/")], reserved=reserved)
    _ = _git(path, "update-index", "--really-refresh", accepted=(0, 1))


def prepare_fixed_checkout(source: Path, path: Path, revision: str, *, reserved: Sequence[str],
                           registration: build_folders.FixedCheckoutRegistration = build_folders.FixedCheckoutRegistration.MAC_LINUX
                           ) -> None:
    """Prove the checkout source and rescue files before replacing them."""
    descriptor = build_folders.build_folder_lock_fd(path)
    if _git(source, "ls-tree", revision, "--", *reserved, pass_fds=(descriptor,)):
        raise ValueError(f"{revision}: the commit tracks a reserved build path")
    with build_folders.fixed_build_checkout_preparation(source, path, revision, registration=registration) as checkout:
        _prepare_copy_contents(path, checkout.git_dir, descriptor, lambda: None, reserved=reserved)
        _ = _git(path, "checkout", "--force", "--detach", revision, pass_fds=(descriptor,))
        _ = _git(path, "clean", "-ff", *(f"--exclude=/{name}" for name in reserved), pass_fds=(descriptor,))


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
    references: tuple[build_copy_wait.TakeReference, ...] = ()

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
              purpose: str, selection: CopySelection = LOWEST_FREE_COPY,
              hold_command: bool = False) -> Generator[LeasedCopy]:
    """Take the assigned number or the first free copy."""
    with ExitStack() as mac_group:
        selection_before = _copy_sources(source)
        repository, paths, stores = selection_before
        name = build_folders.repo_word(repository)
        floor = mac_group.enter_context(build_folders.mac_numbered_copy_lease(name))
        revision = _git(source, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
        parent = build_folders.unit_folder(name, unit)
        checkout = build_folders.CopyCheckout(repository, revision)
        numbers = (selection.number,) if isinstance(selection, ExactCopyRequest) else _copy_order(parent)

        for number in numbers:
            spec = build_folders.BuildFolderSpec(kind="copy", parent=build_folders.build_root(),
                suffix_length=0, repository=name, number=number, showrunner=showrunner, unit=unit,
                work=work, purpose=purpose, copy_checkout=checkout, machine=host_name())
            candidate = build_folders.build_folder_path(spec)
            with (ExitStack() as imported, ExitStack() as publication, ExitStack() as source_publication,
                  ExitStack() as held, ExitStack() as unit_claim):
                try:
                    checkout_names = build_folders.checkout_publication_names(candidate)
                    _ = publication.enter_context(build_folders.hold_publication_names(checkout_names, extend=True))
                    if build_folders.checkout_publication_names(candidate) != checkout_names:
                        continue
                    try:
                        _ = source_publication.enter_context(build_folders.hold_path_changes(
                            (*paths, *(path for path, _, _ in stores))))
                    except build_folders.PublicationNameHeld as error:
                        raise build_folders.CopySourceBusy(str(error)) from error
                    if _copy_sources(source) != selection_before:
                        raise build_folders.CopySourceBusy(f"{source}: the copy source changed")
                    try:
                        for path in paths:
                            for descriptor in held.enter_context(build_folders.git_source_claims(path)):
                                _ = held.enter_context(build_folders.inherit_build_lock(descriptor))
                    except build_folders.BuildFolderClaimHeld as error:
                        raise build_folders.CopySourceBusy(str(error)) from error
                    if _copy_sources(source) != selection_before:
                        raise build_folders.CopySourceBusy(f"{source}: the copy source changed")
                    if _git(source, "ls-tree", revision, "--", "target", build_folders.COPY_USE_STAMP):
                        raise CopyGitFailure(f"{revision}: the commit tracks a reserved copy path")
                    references = imported.enter_context(_copy_commit(repository, source, revision))
                    try:
                        _ = unit_claim.enter_context(build_folders.unit_allocation_lock(parent, exclusive=False))
                    except BlockingIOError as error:
                        raise build_folders.CopySourceBusy(str(error)) from error
                    claims = held.enter_context(build_folders.build_folder_creation(candidate))
                    for claim in claims:
                        _ = held.enter_context(build_folders.inherit_build_lock(claim))
                    path = held.enter_context(build_folders.copy_build_folder(spec))
                except build_folders.CopySourceBusy:
                    raise
                except build_folders.PublicationNameHeld as error:
                    candidate_keys = build_folders.publication_keys(build_folders.publication_names((candidate,)))
                    if not any(key.contains(error.key) for key in candidate_keys):
                        raise build_folders.CopySourceBusy(f"{error}. Rerun when idle") from error
                    continue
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
                target = path / "target"

                def prepare_output() -> None:
                    unit_claim.close()
                    if target.is_symlink():
                        target.unlink()
                    _exclude_copy_target(path, descriptor)

                try:
                    _prepare_copy_contents(path, record.git_directory, descriptor, prepare_output)
                except UntrackedCopyDirectories:
                    print(f"kept for a manual removal list: {path} (build_copies, untracked folders)", file=sys.stderr)
                    continue
                _ = _git(path, "checkout", "--force", "--detach", revision)
                _ = _git(path, "clean", "-ffx", "--exclude=/target",
                         f"--exclude=/{build_folders.COPY_USE_STAMP}")
                target.mkdir(exist_ok=True)
                build_folders.record_numbered_copy_source(path, repository, revision)
                source_publication.close()
                if not hold_command:
                    publication.close()
                yield LeasedCopy(path, name, number, MappingProxyType({
                    "CARGO_TARGET_DIR": str(target), "CARGO_BUILD_BUILD_DIR": str(target),
                    build_folders.NUMBERED_COPY_LOCK_ENV: str(descriptor),
                    build_folders.COPY_KEEP_ENV: str(build_folders.copy_keep_file(path)),
                }), (descriptor, *claims, *floor), references)
                return
        if isinstance(selection, ExactCopyRequest):
            raise BlockingIOError(f"{parent}: assigned copy {selection.number} is unavailable")


def limit_copy_size(copy: LeasedCopy, limit: int) -> None:
    """Discard Cargo output when a held copy exceeds its size limit."""
    size = _size(copy.path)
    if size > limit:
        if not build_folders.reset_numbered_copy_cargo(copy.path, recreate=True):
            raise BlockingIOError(f"{copy.cargo_dir}: the build output or a child lease is held")
        print(f"copies: {copy.path} was {size / 2**30:g} GiB, over its {limit / 2**30:g} GiB limit. "
              + "The maker deleted its Cargo output.")


class BuildFolderInUse(RuntimeError):
    """The folder is busy or the claim cannot verify that it is free."""


class BuildFolderGuardRefusal(BuildFolderInUse):
    """A removal guard kept the folder or a protected mount."""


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


def _copy_source(path: Path, *, parent: build_folders.AuthorizedRemovalParent | None = None) -> build_folders.NumberedCopySource:
    record = build_folders.numbered_copy_record(path, parent=parent)
    if isinstance(record, build_folders.UnreadableNumberedCopySource):
        raise BuildFolderInUse(record.reason)
    if isinstance(record, build_folders.NoNumberedCopySource):
        raise BuildFolderInUse(f"{path}: no numbered copy source record")
    copy = record.copy if isinstance(record, build_folders.NumberedCopyRemovalPending) else record
    if parent is not None:
        return copy
    for folder, identity in ((copy.path, copy.checkout_identity), (copy.git_directory, copy.git_identity),
                             (copy.common_directory, copy.common_identity)):
        if build_folders.CopyDirectoryIdentity.from_stat(folder.lstat()) != identity:
            raise BuildFolderInUse(f"{folder}: the directory identity changed")
    return copy


@dataclass(frozen=True)
class TemporaryFolderBusyMarks:
    """Check busy marks in a temporary folder without inspecting Git metadata."""


@dataclass(frozen=True)
class NumberedCopyPathBusyMarks:
    """Check the numbered copy's Git marks by pathname."""

    copy: build_folders.NumberedCopySource


@dataclass(frozen=True)
class HeldNumberedCopyBusyMarks:
    """Check the numbered copy's root Git marks through the held directories."""

    git: build_folders.HeldNumberedCopyGit


BusyMarkScope = TemporaryFolderBusyMarks | NumberedCopyPathBusyMarks | HeldNumberedCopyBusyMarks


def _busy_mark_check(path: Path, scope: BusyMarkScope, locks: ExitStack, *,
                     probe_fds: list[int] | None = None) -> Callable[[Path, set[str], set[str]], None]:
    held: set[Path] = set()

    def hold(folder: Path, *, shared: bool = False, checked: build_folders.AuthorizedRemovalParent | None = None) -> None:
        mark = folder / build_folders.BUSY
        if mark in held:
            return
        try:
            if checked is None:
                descriptor = build_folders.open_busy_mark(mark, create=False)
                _ = locks.callback(os.close, descriptor)
            else:
                descriptor = locks.enter_context(checked.open_file(mark.name))
        except FileNotFoundError:
            return
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BuildFolderInUse(f"{mark}: the busy mark is held") from error
        status = mark.lstat() if checked is None else checked.check_entry(mark.name)
        if not os.path.samestat(os.fstat(descriptor), status):
            raise BuildFolderInUse(f"{mark}: the busy mark changed")
        held.add(mark)
        if probe_fds is not None:
            probe_fds.append(descriptor)

    if isinstance(scope, HeldNumberedCopyBusyMarks):
        hold(scope.git.common.path, shared=True, checked=scope.git.common)
        hold(scope.git.registration.path, checked=scope.git.registration)
    elif isinstance(scope, NumberedCopyPathBusyMarks):
        hold(scope.copy.common_directory, shared=True)
        hold(scope.copy.git_directory)
    hold(path.parent)

    def inspect(folder: Path, folders: set[str], files: set[str]) -> None:
        if not isinstance(scope, TemporaryFolderBusyMarks):
            if (isinstance(scope, NumberedCopyPathBusyMarks) or folder != path) and (".git" in folders or ".git" in files):
                checkout = git_files.at(folder)
                if checkout.common_dir != checkout.git_dir:
                    hold(checkout.common_dir, shared=not checkout.common_dir.is_relative_to(path))
                hold(checkout.git_dir)
            elif git_files.is_git_directory(folders, files):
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


def _check_unused_folder(path: Path, root: Path, *, numbered: bool, snapshot: BorrowerIndex | None,
                         parent: build_folders.AuthorizedRemovalParent | None,
                         check_borrowers: bool = True) -> frozenset[Path]:
    if not numbered and path.parent != root and build_folders.is_temporary_build_folder(path.parent):
        raise BuildFolderInUse(f"{path.parent}: the parent has a temporary folder lease")
    with ExitStack() as probes:
        probe = probes.enter_context(build_folders.folder_removal_lease(path, root=root, wait=False, parent=parent))
        lease = probe.reservation if isinstance(probe, build_folders.AuthorizedFolderRemovalLease) else probe
        if isinstance(lease, build_folders.RemovalLockHeld):
            raise BuildFolderInUse(f"{lease.lock}: a lease lock is active")
        if (not isinstance(lease, build_folders.HeldFolderRemovalLease)
                or build_folders.lease_path(path).name not in lease.sidecar_identities()):
            raise BuildFolderInUse(f"{path}: the lease cannot be verified")
        owner = lease.owner_state(allow_released=numbered)
        if owner is not build_folders.LeaseOwnerState.ENDED:
            raise BuildFolderInUse(f"{path}: the lease owner is {owner.value}")

        scope: BusyMarkScope
        if numbered:
            copy = _copy_source(path, parent=parent)
            roots = (path, copy.git_directory)
            if parent is None:
                scope = NumberedCopyPathBusyMarks(copy)
            else:
                held_git = probes.enter_context(build_folders.hold_numbered_copy_git(copy))
                build_folders.check_numbered_copy_git(copy, parent, held_git)
                scope = HeldNumberedCopyBusyMarks(held_git)
        else:
            roots = (path,)
            scope = TemporaryFolderBusyMarks()
        if not build_folders.may_remove_build_path(path) or not build_folders.may_remove_folder_tree(*roots):
            raise BuildFolderGuardRefusal(f"{path}: the folder or a mount is protected")
        inspect = _busy_mark_check(path, scope, probes)
        rules = build_folders.FixedFolderRemovalRules.read()
        child = build_folders.hold_child_leases(path, probes, rules=rules, wait=False, check_owners=True,
                                               review_temporary=not numbered, inspect=inspect, authorized=parent)
        if isinstance(child, build_folders.RemovalLockHeld):
            raise BuildFolderInUse(f"{child.lock}: a lease lock or owner is active")
        if child is not None:
            raise BuildFolderInUse(f"{path}: a child lease cannot be verified")
        if not check_borrowers:
            return frozenset()
        borrowers = _borrower_index() if snapshot is None else snapshot
        missing_alternates: set[Path] = set()
        _require_ended(borrowers.lifetime(path, object_roots=roots,
                                         remember_missing_alternates=missing_alternates.update))
        return frozenset(missing_alternates)


@dataclass(frozen=True)
class ClaimedBuildFolder:
    """Keep the missing alternates for the final deletion check."""

    reason: str
    missing_alternates: frozenset[Path]


def _copy_publication_names(path: Path, root: Path, parent: build_folders.AuthorizedRemovalParent | None,
                            ) -> tuple[build_folders.PublicationName, ...]:
    location = path.resolve() if parent is None else parent.canonical(path)
    original = build_folders.PublicationName(root.resolve(), location)
    record = build_folders.numbered_copy_record(path, parent=parent)
    if isinstance(record, build_folders.NumberedCopyRemovalPending) and record.checkout_stage is not None:
        return original, build_folders.PublicationName(original.root, location.with_name(record.checkout_stage.name))
    return (original,)


@contextmanager
def _claim_unused_folder(path: Path, root: Path, *, snapshot: BorrowerIndex | None = None,
                         parent: build_folders.AuthorizedRemovalParent | None = None,
                         check_borrowers: bool = True) -> Generator[ClaimedBuildFolder]:
    with ExitStack() as claim:
        try:
            if parent is None:
                numbered = _numbered_candidate(path, root)
            else:
                parent.check_current(path)
                numbered = isinstance(parent.form(path), build_folders.BuildCopy)
                if not numbered or not stat.S_ISDIR(parent.check_entry(path.name).st_mode):
                    raise BuildFolderInUse(f"{path}: the numbered copy cannot be verified")
            if numbered:
                _ = claim.enter_context(build_folders.hold_publication_names(
                    _copy_publication_names(path, root, parent)))
                if parent is not None:
                    parent.recheck(path)
            _ = claim.enter_context(build_folders.build_folder_claim_lock(
                path, root, exclusive=True, create=snapshot is None))
            keep = build_folders.copy_keep_file(path)
            if numbered and (os.path.lexists(keep) if parent is None else parent.contains(keep.name)):
                raise BuildFolderInUse(f"{path}: the numbered copy has a keep file")
            missing_alternates = _check_unused_folder(path, root, numbered=numbered, snapshot=snapshot, parent=parent,
                                                      check_borrowers=check_borrowers)
            if parent is not None:
                parent.check_current(path)
        except BuildFolderInUse:
            raise
        except build_folders.FixedBuildFolderRemovalRefused as error:
            raise BuildFolderGuardRefusal(f"{path}: {error}") from error
        except build_folders.TemporaryFolderReview as error:
            raise BuildFolderReviewOnly(path, str(error)) from error
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            raise BuildFolderInUse(f"{path}: {error}") from error
        reason = "free numbered copy" if numbered else "ownerless temporary build folder"
        yield ClaimedBuildFolder(reason, missing_alternates)


def review_numbered_copy(path: Path, root: Path) -> None:
    """Check the numbered copy without creating publication or claim locks."""
    if not _numbered_candidate(path, root) or os.path.lexists(build_folders.copy_keep_file(path)):
        raise BuildFolderInUse(f"{path}: the copy has a keep file or the path is invalid")
    _ = _check_unused_folder(path, root, numbered=True, snapshot=None, parent=None)


@contextmanager
def claim_unused_build_folder(path: Path) -> Generator[ClaimedBuildFolder]:
    """Hold the claim while the caller removes a verified unused build folder."""
    parent = build_folders.selected_removal_parent(path)
    root = build_folders.build_root() if parent is None else parent.build_root
    with _claim_unused_folder(path, root, parent=parent) as claim:
        yield claim


def assess_unused_build_folder(path: Path) -> None:
    """Run the claim checks without the search for Git borrowers, then release the claim.

    This result does not permit a removal.
    """
    with _claim_unused_folder(path, build_folders.build_root(), check_borrowers=False):
        pass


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


class CheckoutCheck(Protocol):
    """Check a copy checkout before its removal.

    delete_started is true only for a staged checkout: the delete renamed it and can have deleted files in it.
    """

    def __call__(self, location: Path, /, *, delete_started: bool) -> None: ...


def release_unit_copies(parent: Path, *, check_for: Callable[[Path], CheckoutCheck] | None = None) -> list[CopyRelease]:
    """Remove each idle numbered copy of one unit folder under the pool locks. A busy copy stays.

    check_for gives the checkout check of one copy. A copy that its check refuses stays.
    """
    try:
        numbers = build_folders.copy_numbers(parent)
    except FileNotFoundError:
        return []
    paths = ((parent / str(number), present) for number, present in sorted(numbers.items()))
    return [_release_copy(path, present=present, check_checkout=None if check_for is None else check_for(path))
            for path, present in paths]


def _remove_claimed_copy(copy: build_folders.NumberedCopySource, claim: ClaimedBuildFolder,
                         parent: build_folders.AuthorizedRemovalParent, expected: os.stat_result, *,
                         verify_owner: Callable[[], None] | None = None,
                         check_checkout: CheckoutCheck | None = None,
                         sweeping: bool = False) -> build_folders.FolderRemovalResult:
    path = copy.path
    location = parent.canonical(path)
    with build_folders.hold_numbered_copy_git(copy) as git, ExitStack() as held, ExitStack() as busy_marks:
        scope = HeldNumberedCopyBusyMarks(git)

        def check(_lease: build_folders.HeldFolderRemovalLease) -> bool:
            parent.check_current(path)
            build_folders.check_numbered_copy_git(copy, parent, git)
            if verify_owner is not None:
                verify_owner()
            return True

        def record_removal(tree: build_folders.CheckedRemovalTree) -> None:
            current = build_folders.numbered_copy_record(path, parent=parent)
            saved = current if isinstance(current, build_folders.NumberedCopyRemovalPending) and current.copy == copy else None
            if saved is not None:
                _recover_copy_stage(saved, parent, claim.missing_alternates, scope, held, busy_marks,
                                    tree.child_lease_fds, check_checkout=check_checkout)
            else:
                _require_copy_idle(copy, (location,), parent.build_root, claim.missing_alternates,
                                   scope, held, busy_marks, tree.child_lease_fds)
            if check_checkout is not None:
                check_checkout(location, delete_started=False)
            if verify_owner is not None:
                verify_owner()
            build_folders.mark_numbered_copy_removal(
                copy, parent=parent, stage=build_folders.StagedRemoval.from_tree(tree))

        def delete(tree: build_folders.CheckedRemovalTree) -> None:
            reason = git_files.missing_alternate_removal_problem(
                claim.missing_alternates, parent.canonical(path), tree.authority.canonical(tree.path), copy.git_directory)
            if reason:
                raise BuildFolderInUse(f"{path}: {reason}")
            if not sweeping:
                _record_copy_removal(path)
            tree.remove()

        def finish(_path: Path) -> None:
            busy_marks.close()
            try:
                _remove_worktree_entry(copy, parent, git.registration, claim.missing_alternates)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise CopyGitFailure(str(error)) from error

        return build_folders.remove_build_folder_result(path, parent=parent, expected=expected, wait=False,
                                                        prepare_locked=check, before_stage=record_removal,
                                                        delete=delete, before_release=finish)


def _recover_copy_stage(record: build_folders.NumberedCopyRemovalPending,
                        parent: build_folders.AuthorizedRemovalParent, known_missing: frozenset[Path],
                        scope: BusyMarkScope, held: ExitStack, busy_marks: ExitStack,
                        original_fds: tuple[int, ...] = (), *,
                        check_checkout: CheckoutCheck | None = None) -> None:
    copy = record.copy
    original = parent.canonical(copy.path)

    def delete(tree: build_folders.CheckedRemovalTree) -> None:
        stage = tree.authority.canonical(tree.path)
        _require_copy_idle(copy, (original, stage), parent.build_root, known_missing, scope, held, busy_marks,
                           (*original_fds, *tree.child_lease_fds))
        if check_checkout is not None:
            check_checkout(stage, delete_started=True)
        tree.remove(repair_access=True)

    def check_original() -> None:
        _require_copy_idle(copy, (original,), parent.build_root, known_missing, scope, held, busy_marks, original_fds)

    if record.checkout_stage is None:
        check_original()
    elif not record.checkout_stage.recover(copy.path, parent=parent, delete=delete, check_absent=check_original):
        raise BuildFolderInUse(f"{copy.path}: the staged checkout could not be removed")


def _require_copy_idle(copy: build_folders.NumberedCopySource, names: tuple[Path, ...], root: Path,
                       known_missing: frozenset[Path], scope: BusyMarkScope, held: ExitStack,
                       busy_marks: ExitStack, child_fds: tuple[int, ...]) -> None:
    busy_fds: list[int] = []
    inspect = _busy_mark_check(names[0], scope, busy_marks, probe_fds=busy_fds)
    for name in names:
        inspect(name, set(), {build_folders.BUSY})
    _check_copy_borrowers(copy.path, (*names, copy.git_directory), known_missing)
    if reason := build_folders.copy_removal_use(names, root, held, frozenset((*child_fds, *busy_fds))):
        raise BuildFolderInUse(f"{copy.path}: {reason}")


def _require_no_staff_home(path: Path, root: Path) -> None:
    if reason := build_folders.staff_home_output_use(path, root):
        raise BuildFolderInUse(f"{path}: {reason}")


def _release_copy(path: Path, *, present: bool, check_checkout: CheckoutCheck | None = None) -> CopyRelease:
    try:
        with build_folders.authorized_removal_parent(path) as parent:
            if not present:
                return _finish_saved_removal(path, parent=parent, check_checkout=check_checkout)
            expected = parent.check_entry(path.name)
            with _claim_unused_folder(path, parent.build_root, parent=parent) as claim:
                copy = _copy_source(path, parent=parent)
                size = _disk_bytes(path)
                result = _remove_claimed_copy(copy, claim, parent, expected, check_checkout=check_checkout)
                if result is not build_folders.FolderRemovalResult.REMOVED:
                    return KeptCopy(path, "the guarded removal kept the folder")
                return ReleasedCopy(path, size)
    except BuildFolderInUse as error:
        return KeptCopy(path, str(error))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return KeptCopy(path, f"{path}: {error}")


def _finish_saved_removal(path: Path, *, parent: build_folders.AuthorizedRemovalParent,
                          verify_owner: Callable[[], None] | None = None,
                          check_checkout: CheckoutCheck | None = None,
                          sweeping: bool = False) -> CopyRelease:
    """Finish a removal that stopped after the checkout left its original path."""
    record = build_folders.numbered_copy_record(path, parent=parent)
    if not isinstance(record, build_folders.NumberedCopyRemovalPending):
        return KeptCopy(path, f"{path}: the copy records remain without a saved removal")
    try:
        names = _copy_publication_names(path, parent.build_root, parent)
        with (build_folders.hold_publication_names(names),
              build_folders.build_folder_claim_lock(path, parent.build_root, exclusive=True)):
            completed = build_folders.NumberedRegistrationRemoval.REMOVED
            if record.registration is not completed or record.checkout_stage is not None:
                with (build_folders.folder_removal_lease(path, wait=False, create=True, transient_lock=True,
                                                         parent=parent) as lease,
                      ExitStack() as held, ExitStack() as busy_marks):
                    if (not isinstance(lease, build_folders.AuthorizedFolderRemovalLease)
                            or not isinstance(lease.reservation, build_folders.HeldFolderRemovalLease)):
                        return KeptCopy(path, "the copy lock is held")
                    if build_folders.numbered_copy_record(path, parent=parent) != record:
                        return KeptCopy(path, "the saved removal changed")
                    if parent.contains(path.name):
                        return KeptCopy(path, f"{path}: the original copy path is not free")
                    if verify_owner is not None:
                        verify_owner()
                    scope: BusyMarkScope = TemporaryFolderBusyMarks()
                    if record.registration is build_folders.NumberedRegistrationRemoval.UNSTAGED:
                        git = held.enter_context(build_folders.hold_numbered_copy_git(record.copy))
                        scope = HeldNumberedCopyBusyMarks(git)
                    _recover_copy_stage(record, parent, frozenset(), scope, held, busy_marks,
                                        check_checkout=check_checkout)
                    busy_marks.close()
                    if isinstance(record.registration, build_folders.SavedRegistrationRemoval):
                        if not sweeping:
                            _record_copy_removal(path)
                        _recover_worktree_entry(record.copy, parent, record.registration)
                    elif isinstance(scope, HeldNumberedCopyBusyMarks):
                        if not sweeping:
                            _record_copy_removal(path)
                        _remove_worktree_entry(record.copy, parent, scope.git.registration, frozenset())

            def verify(path: Path) -> None:
                if build_folders.numbered_copy_record(path, parent=parent) != build_folders.NumberedCopyRemovalPending(
                        record.copy, completed, record.checkout_stage):
                    raise BuildFolderInUse(f"{path}: the saved removal changed")
                if verify_owner is not None:
                    verify_owner()
                _require_no_staff_home(parent.canonical(path), parent.build_root)
                if record.registration is completed and not sweeping:
                    _record_copy_removal(path)

            released = build_folders.release_removed_folder(path, parent=parent, before_release=verify)
            if released is not build_folders.FolderPairRelease.RELEASED:
                return KeptCopy(path, released.value)
    except build_folders.BuildFolderClaimHeld as error:
        return KeptCopy(path, str(error))
    except (FileNotFoundError, build_folders.RemovalTreeChanged) as error:
        return KeptCopy(path, f"{path}: cannot verify Git registration removal: {error}")
    return ReleasedCopy(path, 0)


def _remove_worktree_entry(copy: build_folders.NumberedCopySource, parent: build_folders.AuthorizedRemovalParent,
                           registration: build_folders.AuthorizedRemovalParent, known_missing: frozenset[Path]) -> None:
    """Remove this copy's Git entry while its busy mark is held."""
    entry = copy.git_directory
    parent.check_current(copy.path)
    if parent.contains(copy.path.name):
        raise BuildFolderInUse(f"{copy.path}: the original copy path is not free")
    info = os.fstat(registration.directory)
    source = parent.canonical(copy.path)
    stage = build_folders.removal_stage_path(entry)

    with (registration.enclosing_parent() as enclosing,
          build_folders.hold_removal_names(entry, enclosing, stage),
          build_folders.git_directory_lock(entry, exclusive=True, checked=registration)):
        if not build_folders.may_remove_folder_tree(entry):
            raise BuildFolderGuardRefusal(f"{entry}: the Git worktree entry changed or is protected")
        worktrees = build_folders.CopyDirectoryIdentity.from_stat(os.fstat(enclosing.directory))

        def save_stage(tree: build_folders.CheckedRemovalTree, phase: build_folders.RegistrationRemovalPhase) -> None:
            enclosing.check_current(entry)
            saved = build_folders.SavedRegistrationRemoval(build_folders.StagedRemoval.from_tree(tree), worktrees, phase)
            build_folders.save_numbered_registration_removal(copy, parent, saved)

        def prepare(tree: build_folders.CheckedRemovalTree) -> None:
            try:
                with suppress(FileNotFoundError):
                    build_folders.check_copy_back_pointer(registration, source)
            except (OSError, ValueError, RuntimeError) as error:
                raise BuildFolderInUse(f"{entry / 'gitdir'}: cannot verify the Git back-pointer: {error}") from error
            _check_copy_borrowers(copy.path, (source, entry), known_missing)
            save_stage(tree, build_folders.RegistrationRemovalPhase.AWAITING_RENAME)

        def delete(tree: build_folders.CheckedRemovalTree) -> None:
            _check_copy_borrowers(copy.path, (source, entry, tree.authority.canonical(tree.path)), known_missing)
            save_stage(tree, build_folders.RegistrationRemovalPhase.READY_TO_UNLINK)
            tree.remove()

        if not build_folders.remove_build_folder(entry, parent=enclosing, expected=info, wait=False, transient_lock=True,
                                                 before_stage=prepare, delete=delete, reserved_stage=stage):
            raise BuildFolderInUse(f"{entry}: the Git worktree entry could not be removed")
        enclosing.check_current(entry)
        status = os.fstat(registration.directory)
        if status.st_nlink != 0 or build_folders.CopyDirectoryIdentity.from_stat(status) != copy.git_identity:
            raise build_folders.RemovalTreeChanged(f"{entry}: cannot prove the saved Git registration was removed")
        build_folders.save_numbered_registration_removal(copy, parent, build_folders.NumberedRegistrationRemoval.REMOVED)


def _recover_worktree_entry(copy: build_folders.NumberedCopySource, parent: build_folders.AuthorizedRemovalParent,
                            saved: build_folders.SavedRegistrationRemoval) -> None:
    entry = copy.git_directory
    stage = saved.stage.path_for(entry)
    if stage is None:
        raise build_folders.RemovalTreeChanged(f"{entry}: invalid Git registration stage")
    with (build_folders.hold_numbered_copy_worktrees(copy) as worktrees,
          build_folders.hold_removal_names(entry, worktrees, stage)):
        if build_folders.CopyDirectoryIdentity.from_stat(os.fstat(worktrees.directory)) != saved.worktrees:
            raise build_folders.RemovalTreeChanged(f"{entry.parent}: the saved worktrees directory changed")
        parent.check_current(copy.path)
        if parent.contains(copy.path.name):
            raise BuildFolderInUse(f"{copy.path}: the original copy path is not free")
        staged = worktrees.contains(saved.stage.name)
        if worktrees.contains(entry.name):
            info = worktrees.check_entry(entry.name)
            if staged or build_folders.CopyDirectoryIdentity.from_stat(info) != copy.git_identity:
                raise build_folders.RemovalTreeChanged(f"{entry}: the saved Git registration changed")
            if not saved.stage.recover(entry, parent=worktrees):
                raise build_folders.RemovalTreeChanged(f"{entry}: cannot clear the old Git registration stage")
            with worktrees.open_child(entry.name, info) as registration:
                _remove_worktree_entry(copy, parent, registration, frozenset())
            return

        ready = build_folders.RegistrationRemovalPhase.READY_TO_UNLINK
        if saved.phase is not ready:
            if (not staged or build_folders.CopyDirectoryIdentity.from_stat(
                    worktrees.check_entry(saved.stage.name)) != copy.git_identity):
                raise build_folders.RemovalTreeChanged(f"{entry}: cannot prove the Git registration reached its stage")
            build_folders.save_numbered_registration_removal(copy, parent, replace(saved, phase=ready))
        def delete(tree: build_folders.CheckedRemovalTree) -> None:
            with (worktrees.open_child(tree.path.name, tree.info) as staged_entry,
                  build_folders.git_directory_lock(staged_entry.path, exclusive=True, checked=staged_entry)):
                _check_copy_borrowers(copy.path, (parent.canonical(copy.path), entry, staged_entry.path), frozenset())
                tree.remove(repair_access=True)

        if not saved.stage.recover(entry, parent=worktrees, delete=delete):
            raise build_folders.RemovalTreeChanged(f"{entry}: cannot recover the Git registration stage")
        worktrees.check_current(entry)
        released = build_folders.release_removed_folder(entry, parent=worktrees)
        if released not in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
            raise build_folders.RemovalTreeChanged(f"{entry}: {released.value}")
        build_folders.save_numbered_registration_removal(copy, parent, build_folders.NumberedRegistrationRemoval.REMOVED)


def _check_copy_borrowers(path: Path, roots: tuple[Path, ...], known_missing: frozenset[Path]) -> None:
    missing = set(known_missing)
    _require_ended(_borrower_index().lifetime(
        path, object_roots=roots, remember_missing_alternates=missing.update))
    reason = git_files.missing_alternate_removal_problem(missing, *roots)
    if reason:
        raise BuildFolderInUse(f"{path}: {reason}")


@dataclass(frozen=True)
class CopyRemoval:
    description: str
    pruned: tuple[Path, ...] = ()


def _record_copy_removal(path: Path) -> None:
    from scripts.buildlog import record

    record.sweep_trim(str(path), 0, "whole", "copy release", time.time(), outcome="intent")


def _record_copy_prune(path: Path, outcome: build_folders.EmptyParentPrune) -> None:
    from scripts.buildlog import record

    if outcome is build_folders.EmptyParentPrune.INTENT:
        _record_copy_removal(path)
    else:
        record.sweep_trim(str(path), 0, "whole", "copy release", time.time(), outcome="failed")


def _remove_logged_folder(path: Path, *, parent: build_folders.AuthorizedRemovalParent,
                          expected: os.stat_result | None = None,
                          prepare_locked: Callable[[build_folders.HeldFolderRemovalLease], bool] | None = None,
                          before_release: Callable[[Path], None] | None = None) -> bool:
    logged = False

    def log(path: Path) -> None:
        nonlocal logged
        if not logged:
            _record_copy_removal(path)
            logged = True

    def delete(tree: build_folders.CheckedRemovalTree) -> None:
        log(path)
        tree.remove()

    def check(lease: build_folders.HeldFolderRemovalLease) -> bool:
        parent.check_current(path)
        return prepare_locked is None or prepare_locked(lease)

    def finish(path: Path) -> None:
        log(path)
        if before_release is not None:
            before_release(path)

    return build_folders.remove_build_folder(path, parent=parent, expected=expected, wait=False,
                                             prepare_locked=check, delete=delete, before_release=finish)


def _removed_with_pruning(description: str, parent: build_folders.GateTestRunsParent | None) -> CopyRemoval:
    if parent is not None:
        try:
            result = build_folders.prune_test_runs_parents(parent, record_prune=_record_copy_prune)
            if isinstance(result, build_folders.PrunedTestRunsParents):
                return CopyRemoval(description, result.paths)
            if result in (build_folders.TestRunsParentPrune.WORKTREE_OUTPUT_PRESENT,
                          build_folders.TestRunsParentPrune.WORKTREE_OUTPUT_CLAIMED):
                return CopyRemoval(f"{description}. Kept {parent.path}: {result.value}")
        except OSError as error:
            print(f"kept {parent.path}: {error}", file=sys.stderr)
    return CopyRemoval(description)


def remove_numbered_copy(path: Path, *, unused_before: float | Literal["any age"] = "any age",
                         parent: build_folders.AuthorizedRemovalParent | None = None,
                         require_owner: Callable[[dict[str, object]], None] | None = None,
                         check_checkout: CheckoutCheck | None = None,
                         caller_records: bool = False) -> CopyRemoval:
    """Remove a free numbered copy or release the records of an absent copy.

    A sweep and a caller with caller_records write their own build log row.
    """
    sweeping = unused_before != "any age" or caller_records
    with ExitStack() as opened:
        if parent is None:
            parent = opened.enter_context(build_folders.authorized_removal_parent(path))
        try:
            _ = opened.enter_context(build_folders.hold_publication_names(
                _copy_publication_names(path, parent.build_root, parent)))
            parent.recheck(path)
        except (OSError, ValueError) as error:
            raise BuildFolderInUse(f"{path}: {error}") from error
        def verify_owner() -> None:
            if require_owner is not None:
                require_owner(build_folders.folder_lease_fields(path, parent=parent))

        def log_pair(path: Path) -> None:
            verify_owner()
            _require_no_staff_home(parent.canonical(path), parent.build_root)
            if not sweeping:
                _record_copy_removal(path)

        gate_parent = build_folders.gate_test_runs_parent(parent.canonical(path), parent.build_root)
        if not parent.contains(path.name):
            verify_owner()
            if isinstance(build_folders.numbered_copy_record(path, parent=parent), build_folders.NumberedCopyRemovalPending):
                result = _finish_saved_removal(path, parent=parent, verify_owner=verify_owner,
                                               check_checkout=check_checkout, sweeping=sweeping)
                if isinstance(result, KeptCopy):
                    raise BuildFolderInUse(result.reason)
                return _removed_with_pruning("saved removal of a removed copy", gate_parent)
            if build_folders.remove_copy_pair(path, parent=parent, before_release=log_pair):
                return _removed_with_pruning("lock and lease pair of a removed copy", gate_parent)
            raise BuildFolderInUse(f"{path}: the copy folder is gone, but its lock is held or its removal is pending")
        expected = parent.check_entry(path.name)
        _ = opened.enter_context(build_folders.use_selected_removal_parent(path, parent))
        verify_owner()
        with claim_unused_build_folder(path) as claim:
            if (unused_before != "any age"
                    and not isinstance(build_folders.numbered_copy_record(path, parent=parent),
                                       build_folders.NumberedCopyRemovalPending)
                    and not build_folders.folders_with_old_use((path,), cutoff=unused_before)):
                raise CopyNoLongerExpired("the numbered copy no longer meets the expiry cutoff")
            copy = _copy_source(path, parent=parent)
            result = _remove_claimed_copy(copy, claim, parent, expected, verify_owner=verify_owner,
                                          check_checkout=check_checkout, sweeping=sweeping)
            if result in (build_folders.FolderRemovalResult.PROTECTED, build_folders.FolderRemovalResult.REVIEW_ONLY):
                raise BuildFolderGuardRefusal(f"{path}: the guarded removal kept the copy")
            if result is not build_folders.FolderRemovalResult.REMOVED and unused_before == "any age":
                raise BuildFolderInUse(f"{path}: the guarded removal kept the copy")
            if result is build_folders.FolderRemovalResult.FOLDER_PRESENT:
                raise OSError(f"{path}: {result.value}")
            if result is not build_folders.FolderRemovalResult.REMOVED:
                raise BuildFolderInUse(f"{path}: {result.value}")
    return _removed_with_pruning("numbered copy", gate_parent)


def remove_leftover(pair: build_folders.LeftoverPair | build_folders.GateTestRunsParent | build_folders.BuildUnitParent,
                    *, parent: build_folders.AuthorizedRemovalParent) -> CopyRemoval | build_folders.PrunedTestRunsParents | build_folders.TestRunsParentPrune:
    """Remove a leftover pair, an ended test run, or an empty parent."""
    path = pair.path
    if isinstance(pair, build_folders.BuildUnitParent):
        build_folders.prune_build_unit(pair, record_prune=_record_copy_prune)
        return CopyRemoval("empty build unit folder")
    if isinstance(pair, (build_folders.CopyTestRunsParent, build_folders.NamedTestRunsParent)):
        result = build_folders.prune_test_runs_parents(pair, record_prune=_record_copy_prune)
        if result is build_folders.TestRunsParentPrune.COPY_PRESENT or result is build_folders.TestRunsParentPrune.COPY_CLAIMED:
            raise BuildFolderInUse(result.value)
        return result
    if not parent.contains(path.name):
        result = build_folders.release_removed_folder(path, parent=parent, before_release=_record_copy_removal)
        if result is not build_folders.FolderPairRelease.RELEASED:
            raise BuildFolderInUse(f"{path}: {result.value}")
        description = "lock and lease pair of a removed folder"
    elif isinstance(pair, build_folders.NamedFolderPair):
        raise BuildFolderInUse(f"{path}: the folder exists; remove the worktree or output with its own tool")
    else:
        def require_ended(lease: build_folders.HeldFolderRemovalLease) -> bool:
            if lease.owner_state() is not build_folders.LeaseOwnerState.ENDED:
                raise BuildFolderInUse(f"{path}: the lease does not prove that the test run process has ended")
            return True

        if not _remove_logged_folder(path, parent=parent, prepare_locked=require_ended):
            raise BuildFolderInUse(f"{path}: the guarded removal kept the test run folder")
        description = "test run folder of an ended process"
    if isinstance(pair, build_folders.GateTestRunPair):
        return _removed_with_pruning(description, pair.parent)
    return CopyRemoval(description)


def _inventory_entry(path: Path, root: Path, borrowers: BorrowerIndex) -> UnusedBuildFolder | None:
    try:
        review_only = False
        try:
            with _claim_unused_folder(path, root, snapshot=borrowers) as claim:
                reason = claim.reason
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
    excluded = build_folders.copy_exclusions()
    with suppress(OSError), os.scandir(root) as repositories:
        for repo in repositories:
            if excluded(repo.name) or not repo.is_dir(follow_symlinks=False):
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
    from scripts.lib import scratch

    # One walk now lets each of the many folders below skip the search for its own Git objects.
    _ = scratch.temporary_repositories()
    borrowers = _borrower_index()
    current = _current_unit_names()
    found: list[UnusedBuildFolder] = []
    units = sorted(path for path in build_folders.copy_unit_folders(
        root, exclude_root_child=build_folders.copy_exclusions()) if isinstance(path, Path))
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
    from scripts.production import staff

    parser = argparse.ArgumentParser(description="Run a command in a numbered test copy.")
    commands = parser.add_subparsers(required=True)
    run = commands.add_parser("run")
    _ = run.add_argument("--source", type=Path, required=True)
    _ = run.add_argument("--commit", required=True)
    _ = run.add_argument("--showrunner", help="check the caller's staff showrunner")
    _ = run.add_argument("--unit", help="check the caller's staff unit")
    _ = run.add_argument("--work", required=True)
    _ = run.add_argument("--purpose", required=True)
    _ = run.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = cast(list[str], args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    try:
        names = copy_staff_names(staff.caller_identity())
        for option, given, resolved in (
                ("--unit", cast(str | None, args.unit), names.unit),
                ("--showrunner", cast(str | None, args.showrunner), names.showrunner)):
            if given is not None and given != resolved:
                raise ValueError(f"{option} {given!r} differs from the staff name {resolved!r}")
        with (build_folders.capture_folder_releases() as releases,
              take_copy(cast(Path, args.source), cast(str, args.commit), showrunner=names.showrunner,
                        unit=names.unit, work=cast(str, args.work), purpose=cast(str, args.purpose),
                        hold_command=bool(command)) as copy):
            if not command:
                print(copy.path, flush=True)
                _ = sys.stdin.read(1)
                return 0
            descriptor = build_folders.build_folder_lock_fd(copy.path)
            environment = {**copy.env, "BUILD_FOLDER": str(copy.path), "BUILD_FOLDER_LOCK_FD": str(descriptor)}
            build_folders.check_command_output_links(copy.path, {**os.environ, **environment}, command)
            paths = (copy.path,)
            descriptors = build_folders.command_publication_descriptors(
                paths, build_folders.held_build_folder_descriptors(), build_folders.command_publication_hold(paths))
            build_copy_wait.wait_in_shell(command, environment=environment, descriptors=descriptors,
                                          held=(*descriptors, *copy.pass_fds), release=releases[copy.path],
                                          references=copy.references)
    except (OSError, ValueError, CopyGitFailure, subprocess.SubprocessError) as error:
        print(f"copies: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
