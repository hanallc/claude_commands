#!/usr/bin/env python3
"""Run gates in fresh copies or reusable copies with build output."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, auto
import errno
from importlib import import_module
import json
import fcntl
import hashlib
import shlex
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NoReturn, Protocol, TextIO, cast, override
from urllib.parse import unquote, urlsplit


from scripts.copies.remote_copy_records import (
    guard_choice_limit as guard_choice_limit,
    HolderNotRecorded, ORDINARY_COPY_REMOVAL, OrdinaryCopyRemoval, RemoteFixedFolder,
    RemoteFolderRegistration, RemoteMirror, RemoteRemoval, config_settings, decode_remote_mirror, load_config,
    read_remote_registration, registered_lease_session, remote_holder_process_fields, remote_key,
    remote_lease_path, remote_mirrors, remote_record_path, remote_registrations, retirement_mirror_request,
)
from scripts.copies import remote_copy_records
from scripts.lib import (
    cancellation, conf, conf_reads, copy_record, file_lock, git_files, process_start,
)
from scripts.lib.command_locks import COMMAND_LOCKS as COMMAND_LOCKS
from scripts.lib.copy_record import (
    COPY_ERROR_STATUS as COPY_ERROR_STATUS, FULL_COMMIT, CopyError as CopyError,
    AllRepositories as AllRepositories,
    SelectedRepository as SelectedRepository,
    RepositoryScope as RepositoryScope,
    ALL_REPOSITORIES as ALL_REPOSITORIES,
)
from scripts.buildlog.store import host_name
from scripts.buildlog import treekey
from scripts.build_queue.admission_jobs import FirstStepRefused, ItemRecord
from scripts.production import item_refs
from scripts.lib.build_steps import (
    GATE_MACHINE_FAILURE_STATUS, GATE_PRELAUNCH_REFUSED_STATUS, GATE_SCRIPTS, GATE_UNSETTLED_LAUNCH_STATUS,
    TYPE_CHECK_BRANCH, OtherCommand, StepJob, VerifyCommand, build_call_arguments, command_job, command_program,
    current_command_job,
    parse_command_program, read_step_names, type_check_command, verify_command,
)
from scripts.copies.caller_env import (CALLER_PLACEMENT_VARIABLES as CALLER_PLACEMENT_VARIABLES,
    CALLER_ROUTE_VARIABLES as CALLER_ROUTE_VARIABLES, PREPARED_GATE_FD as PREPARED_GATE_FD,
    take_prepared_gate_handoff as take_prepared_gate_handoff)
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.process_failure import failure_detail
from scripts.lib.atomic_file import write_text_atomic


# The hook dispatcher imports this module to share staff before it freezes the parent heap.
if TYPE_CHECKING or __name__ == "scripts.copies.copies":
    from scripts.production.staff import CopyOwner, StaffRow

if TYPE_CHECKING:
    from scripts.build_queue.admission_records import (
        ACTIVE_GATES as ACTIVE_GATES, CopyAdmissionRefused as CopyAdmissionRefused,
        precheck_copy_owner as precheck_copy_owner, recorded_owner as recorded_owner,
    )
    from scripts.build_queue import admission_wire, first_step, placement
    from scripts.lib import build_copies, build_folders, checkout_safety, process_supervisor, removal_guard
    from scripts.build_queue.pending_replacement import PendingReplacement
    from scripts.copies.copy_run_state import CopyAdmissionRelease, CopyRunWait
    from scripts.lint import tmp_sweep
    from scripts.mac_test import floor_claims
    from scripts.production import staff


def __getattr__(name: str) -> object:
    """Keep the public admission exports available without starting the queue imports for every command."""
    if name in {"ACTIVE_GATES", "CopyAdmissionRefused", "precheck_copy_owner", "recorded_owner"}:
        from scripts.build_queue import admission_records

        return cast(object, getattr(admission_records, name))
    raise AttributeError(name)


# Checksums skip equal files. Changed files get the receiver write time.
RSYNC_RECEIVER_WRITE_TIME_FLAGS = "-rlpc"
LEGACY_WORKER_HOLD_REASON = "legacy crate worker"
CLONE_STAGE = ".gate-clone"
active_remote_leases: ContextVar[tuple[tuple[Path, str], ...]] = ContextVar("active_remote_leases", default=())
SUPERVISOR_VARIABLES = ("ADMISSION_SOCKET", "BUILDLOG_RUN")
MERGE_TEST_FLAG = "--merge-test"


@dataclass(frozen=True)
class AdmissionSourceCopy:
    """A temporary source copy uses the real repository's numbered copies."""

    tree: Path
    source: Path


ADMISSION_SOURCE_COPIES: ContextVar[tuple[AdmissionSourceCopy, ...]] = ContextVar("admission_source_copies", default=())

# Git's exit status when `git remote get-url` names no configured remote.
NO_SUCH_REMOTE = 2


class GitExit(CopyError):
    """A git command ended with a nonzero status."""

    def __init__(self, message: str, returncode: int) -> None:
        super().__init__(message)
        self.returncode: int = returncode


def owner_name(owner: CopyOwner) -> str:
    """Read the current name without changing the copy's folder."""
    from scripts.production.staff import RoleCopyOwner

    if isinstance(owner, RoleCopyOwner):
        return owner.name
    from scripts.production import staff

    try:
        row = staff.local_snapshot().by_id(owner.row_id)
    except staff.StaffUnreadable:
        row = None
    return row.name if row is not None else owner.row_id


@dataclass(frozen=True)
class CurrentStaffOwnerName:
    name: str


@dataclass(frozen=True)
class RoleOwnerName:
    name: str


@dataclass(frozen=True)
class OwnerNameUnavailable:
    """The list cannot resolve the stored staff owner to a current name."""


OwnerDisplay = CurrentStaffOwnerName | RoleOwnerName | OwnerNameUnavailable


@dataclass(frozen=True)
class UnreadStaffNames:
    """The list has not needed staff names yet."""


@dataclass(frozen=True)
class AvailableStaffNames:
    snapshot: staff.StaffSnapshot


@dataclass(frozen=True)
class UnavailableStaffNames:
    """The staff read failed for this list call."""


class ListStaffNames:
    """Use one staff snapshot for all names in a list call."""

    def __init__(self) -> None:
        self._state: UnreadStaffNames | AvailableStaffNames | UnavailableStaffNames = UnreadStaffNames()

    def read(self) -> AvailableStaffNames | UnavailableStaffNames:
        if isinstance(self._state, UnreadStaffNames):
            from scripts.production import staff

            try:
                self._state = AvailableStaffNames(staff.local_snapshot())
            except staff.StaffUnreadable:
                self._state = UnavailableStaffNames()
        return self._state


def list_owner_name(owner: CopyOwner, staff_names: ListStaffNames) -> OwnerDisplay:
    """Resolve an owner for display without changing its stored identity or folder name."""
    from scripts.production.staff import RoleCopyOwner

    if isinstance(owner, RoleCopyOwner):
        return RoleOwnerName(owner.name)
    from scripts.production import staff

    names = staff_names.read()
    if isinstance(names, UnavailableStaffNames):
        return OwnerNameUnavailable()
    row = names.snapshot.by_id(staff.StaffId(owner.row_id))
    return CurrentStaffOwnerName(row.name) if row is not None else OwnerNameUnavailable()


def _owner_display_text(owner: OwnerDisplay) -> str:
    return owner.name if isinstance(owner, (CurrentStaffOwnerName, RoleOwnerName)) else "unavailable"


def repository_scope(repo: object) -> RepositoryScope:
    """Validate a repository scope at the public API boundary."""
    if isinstance(repo, SelectedRepository):
        if Path(repo.name).name != repo.name or repo.name in ("", ".", ".."):
            raise CopyError(f"{repo.name!r}: invalid repository name")
        return repo
    if isinstance(repo, AllRepositories):
        return repo
    raise CopyError("expected a repository scope: AllRepositories or SelectedRepository")


@dataclass(frozen=True)
class CommittedSource:
    """Copy one committed revision."""

    revision: str


@dataclass(frozen=True)
class WorktreeSource:
    """Apply all worktree changes to a committed revision."""

    revision: str
    worktree: str | Path


@dataclass(frozen=True)
class StagedSource:
    """Copy only the specified staged tree."""

    tree: str


@dataclass(frozen=True)
class NoMerge:
    """Keep the source without an additional merge."""


@dataclass(frozen=True)
class MergeRevision:
    """Merge the named revision after source preparation."""

    revision: str


SourcePolicy = CommittedSource | WorktreeSource | StagedSource
MergePolicy = NoMerge | MergeRevision
NO_MERGE = NoMerge()


def _private_index_git(source: Path, index: Path, *arguments: str) -> bytes:
    """Run Git with the private index and retain its preparation errors."""
    from scripts.lib import build_folders

    timeout = load_config().git_timeout_seconds
    try:
        with build_folders.checked_git_child(
            source, (index,), (build_folders.build_folder_lock_fd(index.parent),), git_changes=(),
        ) as (child, descriptors):
            local = {} if child is None else {**child.environment(), "GIT_WORK_TREE": str(child.work_tree)}
            result = subprocess.run(["git", "-C", str(source), *arguments],
                                    env={**os.environ, **local, "GIT_INDEX_FILE": str(index)},
                                    capture_output=True, timeout=timeout, pass_fds=descriptors)
    except subprocess.TimeoutExpired as error:
        raise PreparationError(f"git {' '.join(arguments)} in {source}: timed out after {timeout:g} seconds") from error
    if result.returncode:
        raise PreparationError(result.stderr.decode(errors="replace").strip() or f"Git exited with status {result.returncode}")
    return result.stdout


type IndexParent = build_folders.ExplicitBuildParent | build_folders.InheritedTemporaryParent | Literal["inherit"]


def staged_tree(source: Path, *, include_worktree: bool = False,
                index_parent: IndexParent = "inherit") -> str:
    """Read staged or working files through a private index."""
    from scripts.lib import build_folders, git_index

    parent = index_parent.path if isinstance(index_parent, build_folders.ExplicitBuildParent) else None
    with build_folders.tool_folder("copies-index", parent=parent) as temporary:
        index = Path(git(source, "rev-parse", "--path-format=absolute", "--git-path", "index").decode().strip())
        private = temporary / "index"
        if index.exists():
            git_index.private_copy(index, private)
        if include_worktree:
            _ = _private_index_git(source, private, "add", "--all", "--", ".")
        tree = _private_index_git(source, private, "write-tree").decode().strip()
        if include_worktree:
            head_links = {row.split(b"\t", 1)[1] for row in git(source, "ls-tree", "-rz", "HEAD").split(b"\0")
                          if row.startswith(b"160000 ")}
            rows = git(source, "ls-tree", "-rz", tree).split(b"\0")
            with cancellation.deferred_stops():
                for row in rows:
                    cancellation.check()
                    if row.startswith(b"160000 ") and row.split(b"\t", 1)[1] not in head_links:
                        path = os.fsdecode(row.split(b"\t", 1)[1])
                        raise NestedRepository(f"NestedRepository: {path}: new Git links cannot supply working files")
        return tree


def source_commit(source: Path, policy: SourcePolicy) -> str:
    """Give a staged tree a private commit without changing any source refs."""
    if isinstance(policy, (CommittedSource, WorktreeSource)):
        return commit_at(source, policy.revision)
    tree = policy.tree
    return git(source, "-c", "user.name=copies.py", "-c", "user.email=copies@localhost",
               "commit-tree", tree, "-p", commit_at(source, "HEAD"),
               data=b"copies: staged source\n").decode().strip()


def capture_source(source: Path, *,
                   index_parent: IndexParent = "inherit") -> str:
    """Commit exact working files through the private index without changing caller refs."""
    before = treekey.tree_key(str(source))
    head = source_commit(source, WorktreeSource("HEAD", source))
    index = staged_tree(source, index_parent=index_parent)
    tree = staged_tree(source, include_worktree=True, index_parent=index_parent)
    if (staged_tree(source, include_worktree=True, index_parent=index_parent) != tree or not before
            or treekey.tree_key(str(source)) != before or staged_tree(source, index_parent=index_parent) != index
            or commit_at(source, "HEAD") != head):
        raise SourceChangedDuringCapture("SourceChanged: inputs changed during source capture")
    return git(source, "-c", "user.name=copies.py", "-c", "user.email=copies@localhost",
               "commit-tree", tree, data=b"copies: source snapshot\n").decode().strip()


class BusyCopy(CopyError):
    """A checkout still has an active busy lock."""

    def __init__(self, tree: Path, known_holder: KnownHolder | None = None) -> None:
        from scripts.message import sessions

        self.tree: Path = tree
        self.holder: KnownHolder | UnreadableHolder = known_holder if known_holder is not None else holder(tree)
        super().__init__(self.description({item["pid"]: item["name"]
                                           for item in sessions.running_sessions() if item["name"]}))

    def description(self, names: Mapping[int, str]) -> str:
        if isinstance(self.holder, KnownHolder):
            name = names.get(self.holder.pid, "")
            if not name:
                from scripts.message import process_table

                try:
                    table = process_table.snapshot()
                    process = table.get(self.holder.pid)
                    if process is not None:
                        name = process_table.nearest_named(process, table, names) or ""
                except (OSError, subprocess.SubprocessError):
                    pass
            if name:
                return f"{self.tree}: busy; held by session {name}"
        return f"{self.tree}: busy; held by pid {self.holder}"


class PreparationError(CopyError):
    """Uncommitted changes or a merge could not be applied to the gate commit."""

    exit_code: int = 3


class NestedRepository(PreparationError):
    """The worktree adds a Git link that cannot supply working files."""


class SourceChangedDuringCapture(PreparationError):
    """The source changed before capture could verify its snapshot."""


class PostUseError(CopyError):
    """Cleanup or a metadata refresh failed after the caller used a checkout."""

    def __init__(self, message: str, *, caller_error: BaseException | None = None) -> None:
        super().__init__(message)
        self.caller_error: BaseException | None = caller_error


class ClaimState(Enum):
    ACQUIRED = auto()
    BUSY = auto()
    REPLACED = auto()


@dataclass(frozen=True)
class KnownHolder:
    pid: int

    @override
    def __str__(self) -> str:
        return str(self.pid)


@dataclass(frozen=True)
class UnreadableHolder:
    reason: str

    @override
    def __str__(self) -> str:
        return f"unreadable holder ({self.reason})"


def unit_owner(name: str) -> str:
    """Keep the recorded unit name and append one unit suffix."""
    return name.removesuffix("-unit") + "-unit"


def source_owner(source: Path) -> str:
    """Use the recorded owner, or the configured verify owner."""
    from scripts.build_queue.admission_records import recorded_owner

    return recorded_owner(source) or fallback_owner("verify")


def fallback_owner(role: str) -> str:
    """Use a configured role owner when the caller has no production context."""
    from scripts.build_queue.admission_records import checked_owner

    path, values = config_settings()
    try:
        return checked_owner(values[f"owner.{role}"])
    except KeyError as error:
        raise CopyError(f"{path}: no configured owner for {role}") from error


def gates_root() -> Path:
    """Return the root that contains numbered test copies."""
    from scripts.lib import build_folders

    return build_folders.build_root()


_workspace_publications: ContextVar[tuple[tuple[Path, build_folders.PublicationHold], ...]] = ContextVar(
    "workspace_publications", default=())


def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
    from scripts.lib import build_folders

    timeout = load_config().git_timeout_seconds
    cloning = arguments[:1] == ("clone",)
    changed = ()
    if cloning:
        changed = (Path(arguments[-1]),)
    elif not build_folders.git_read_only(arguments):
        changed = (repo,)
    retained = next((hold for tree, hold in reversed(_workspace_publications.get())
                     if repo.is_relative_to(tree)), None)
    try:
        # Git children inherit the busy lock. Keep automatic maintenance synchronous.
        # Wait for a short hold of another run on the same checkout (L2887).
        with build_folders.checked_git_child(
            repo, changed, COMMAND_LOCKS.get(), retained=retained,
            git_changes=() if cloning or not changed else None, wait=True,
        ) as (child, descriptors):
            can_pin = child is not None and bool(changed) and arguments[0] not in {"clone", "init", "worktree", "--git-dir"}
            environment = ({**os.environ, **child.environment(), "GIT_WORK_TREE": str(child.work_tree)}
                           if can_pin and child is not None else None)
            result = subprocess.run(["git", "-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false",
                                     "-C", str(repo), *arguments], input=data, env=environment,
                                    capture_output=True, timeout=timeout, pass_fds=descriptors)
    except subprocess.TimeoutExpired as error:
        raise CopyError(f"git {' '.join(arguments)} in {repo}: timed out after {timeout:g} seconds") from error
    if result.returncode:
        detail = "\n".join(part.decode(errors="replace").strip() for part in (result.stdout, result.stderr)
                           if part.strip()) or f"exit {result.returncode}"
        raise GitExit(f"git {' '.join(arguments)} in {repo}: {detail}", result.returncode)
    return result.stdout


def commit_at(repo: Path, revision: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode().strip()


def caller_owner() -> str:
    """Read the calling session's owner from the local staff record."""
    return str(caller_owner_row().id)


def caller_owner_row() -> StaffRow:
    """Read the calling session's unit owner row from the local staff record."""
    from scripts.production import staff

    try:
        record = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        raise CopyError(f"calling session has no readable staff row: {error}".replace("\n", " ")) from error
    row = record.owner_of(staff.caller_identity())
    if row is None:
        raise CopyError("calling session has no staff row or unit owner")
    return row


def submitted_item(value: str) -> ItemRecord:
    try:
        return ItemRecord(value, "SUBMITTED")
    except ValueError as error:
        raise CopyError(str(error)) from error


class StandingJob(Enum):
    NIGHTLY = "item.standing.nightly"
    MAIN_REPAIR = "item.standing.main_repair"
    MAINTENANCE = "item.standing.maintenance"


def inherited_job_item() -> ItemRecord | None:
    from scripts.build_queue.admission_client import ITEM_ENV, ITEM_SOURCE_ENV

    if inherited := os.environ.get(ITEM_ENV):
        try:
            return ItemRecord.from_source(inherited, os.environ.get(ITEM_SOURCE_ENV) or "SUBMITTED")
        except ValueError as error:
            raise CopyError(f"{error} Use --item L<number>.") from error
    return None


def delivery_job_item(revision: str) -> ItemRecord | None:
    from scripts.production import delivery_store

    items = {record.item for record in delivery_store.records() if revision in (record.source, record.merge)}
    if len(items) == 1:
        try:
            return ItemRecord(items.pop(), "DELIVERY_RECORD")
        except ValueError as error:
            raise CopyError(str(error)) from error
    return None


def commit_job_item(message: str) -> ItemRecord | None:
    subject = message.partition("\n")[0]
    phase = re.fullmatch(r"Merge .+ phase (\S+)(?: shrink| as-built)? \([0-9a-f]+\) into \S+", subject)
    items = item_refs.commit_items(subject, message)
    if len(items) == 1:
        return submitted_item(items[0])
    if not items and phase and (item := item_refs.phase_item(phase[1])):
        return ItemRecord(item, "PHASE")
    return None


def unresolved_job_item(standing: StandingJob | None = None, *, warn: bool = True) -> ItemRecord:
    """Read the standing item or apply the rule for a job without an item."""
    settings = conf.read_or_repository("build_admission", missing_keys_from_repository=True)
    keys = set(settings.keys())
    unset = [job.value for job in StandingJob if settings.effective_key(job.value) not in keys]
    detail = ""
    if standing is not None and standing.value not in unset:
        try:
            return ItemRecord(settings.text(standing.value, recover_invalid=False), "STANDING")
        except (conf.Unusable, ValueError) as error:
            detail = f" {error}"
    if not unset:
        raise CopyError(f"Use --item L<number> to name the List item.{detail}")
    if warn:
        key = standing.value if standing is not None and standing.value in unset else unset[0]
        print(f"List item key {key} is unset. The job will run with MISSING.", file=sys.stderr)
    return ItemRecord("", "STANDING" if standing is not None else "MISSING")


def standing_job(owner: str, command: Sequence[str]) -> StandingJob | None:
    job = command_job(command)
    if owner == "nightly" or isinstance(job, StepJob) and job.step == "test-nightly":
        return StandingJob.NIGHTLY
    if owner.replace("-", "_") == "main_repair":
        return StandingJob.MAIN_REPAIR
    if owner == "maintenance":
        return StandingJob.MAINTENANCE
    return None


def verify_item_options(arguments: Sequence[str], item: str | None, run: Path | None) -> tuple[str | None, Path | None]:
    from scripts.build_queue.queue_wait import verify_value_options

    options = verify_value_options()
    words = iter(arguments)
    for word in words:
        if word == "--item":
            item = next(words, "")
        elif word == "--session-dir":
            run = Path(next(words, ""))
        elif word in options:
            _ = next(words, "")
    return item, run


def resolve_item(value: str | None, command: Sequence[str] = (), *, owner: str = "", run: Path | None = None,
                 merge_source: Path | None = None, commit: str = "", phase: str = "", inherit: bool = True,
                 merge: str = "") -> ItemRecord:
    """Resolve the List item before the caller requests admission."""
    if value is not None:
        return submitted_item(value)
    inherited = inherited_job_item() if inherit else None
    if inherited is not None and inherited.source == "SUBMITTED":
        return inherited
    warn = inherited is None or bool(inherited.item)
    if standing := standing_job(owner, command):
        return unresolved_job_item(standing, warn=warn)
    if not merge and inherited is not None and inherited.item and command_program(command) in GATE_SCRIPTS:
        return inherited
    revision = ""
    if merge_source is not None and (merge or commit):
        # The copy or gate checks its source when it prepares the checkout.
        with suppress(GitExit, FileNotFoundError):
            revision = commit_at(merge_source, merge or commit)
        if revision and (item := delivery_job_item(revision)):
            return item
    if inherited is not None and inherited.item:
        return inherited
    if phase and (item := item_refs.phase_item(phase)):
        return ItemRecord(item, "PHASE")
    from scripts.production import staff

    if run is None and (reference := owner or os.environ.get("BUILDLOG_OWNER_STAFF_ID") or staff.caller_identity()):
        with suppress(staff.StaffUnreadable):
            row = staff.local_snapshot().owner_of(reference)
            if row is not None and isinstance(row.run, staff.OpenRun):
                run = row.run.path
    if run is not None:
        from scripts.direct import recorder_state

        with suppress(ValueError, recorder_state.OldRecorderState):
            if phases := recorder_state.read_open_phase_ids(run):
                items = {item for name in phases if (item := item_refs.phase_item(name))}
                if len(items) == 1:
                    return ItemRecord(items.pop(), "PHASE")
    if merge_source is not None and revision:
        with suppress(GitExit, FileNotFoundError):
            message = git(merge_source, "show", "-s", "--format=%B", revision, "--").decode(errors="replace")
            if item := commit_job_item(message):
                return item
    return unresolved_job_item(warn=warn)


def item_environment(item: ItemRecord) -> dict[str, str]:
    from scripts.build_queue.admission_client import ITEM_ENV, ITEM_SOURCE_ENV

    return {ITEM_ENV: item.item or "MISSING", ITEM_SOURCE_ENV: item.source}


@contextmanager
def export_item(item: ItemRecord) -> Generator[None]:
    values = item_environment(item)
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                _ = os.environ.pop(key, None)
            else:
                os.environ[key] = value


type GitSettings = dict[str, list[str]]


def read_git_settings(repo: Path, *options: str) -> GitSettings:
    settings: GitSettings = {}
    for entry in os.fsdecode(git(repo, "config", *options, "--null", "--list")).split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            settings.setdefault(key, []).append(value)
    return settings


def origin_url(source: Path) -> str | None:
    """Read the origin URL when the repository has one."""
    try:
        return git(source, "remote", "get-url", "origin").decode().strip()
    except GitExit as error:
        # Git exits 2 when no remote of that name is configured.
        if error.returncode == NO_SUCH_REMOTE:
            return None
        raise




def repository_name(source: Path) -> str:
    """Follow local origins to the repository's upstream identity."""
    seen: set[Path] = set()
    while True:
        origin = origin_url(source)
        if (origin is not None and not origin.startswith("file://")
                and not Path(resolved_remote_url(source, origin)).is_absolute()):
            return origin.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")
        checkout = main_checkout(source)
        if checkout in seen:
            raise CopyError(f"{source}: local origins form a cycle")
        seen.add(checkout)
        if origin is None:
            return checkout.name
        source = (Path(unquote(urlsplit(origin).path)) if origin.startswith("file://")
                  else Path(resolved_remote_url(checkout, origin)))


def main_checkout(source: Path) -> Path:
    """Keep the public copies API for the shared checkout reader."""
    from scripts.lib.build_copies import source_checkout

    return source_checkout(source)


def holder(tree: Path) -> KnownHolder | UnreadableHolder:
    from scripts.lib import scratch

    for mark in (tree / scratch.BUSY, tree.parent / scratch.BUSY):
        pid = file_lock.lock_holder(str(mark))
        if pid is not None and pid > 0:
            return KnownHolder(pid)
    return UnreadableHolder("no busy lock holder")


@contextmanager
def _command_locks(descriptors: tuple[int, ...]) -> Generator[None]:
    token = COMMAND_LOCKS.set(tuple(dict.fromkeys((*COMMAND_LOCKS.get(), *descriptors))))
    try:
        yield
    finally:
        COMMAND_LOCKS.reset(token)


@contextmanager
def _build_folder_use(*paths: Path) -> Generator[None]:
    from scripts.lib import build_folders

    with build_folders.build_folder_use(*paths) as descriptors, _command_locks(descriptors):
        yield


@contextmanager
def _git_source_use(source: Path) -> Generator[None]:
    from scripts.lib import build_folders

    with build_folders.git_source_claims(source) as descriptors, _command_locks(descriptors):
        yield


@contextmanager
def claim_tree(tree: Path, *, create: bool, inherited_fds: list[int] | None = None) -> Generator[ClaimState]:
    """Use scratch's busy mark; reject a directory replaced during acquisition."""
    from scripts.lib import build_folders, scratch

    try:
        if create:
            with build_folders.hold_path_changes((tree,)), build_folders.build_folder_creation(tree):
                tree.mkdir(parents=True, exist_ok=True)
        if tree.is_symlink() or not tree.is_dir():
            if not create and not tree.exists():
                yield ClaimState.REPLACED
                return
            raise CopyError(f"{tree}: expected a standing checkout directory")
        before = tree.stat()
    except FileNotFoundError:
        yield ClaimState.REPLACED
        return
    except OSError as error:
        raise CopyError(f"{tree}: cannot claim checkout: {error}") from error
    with scratch.busy_locks(tree, create=True, inherited_fds=inherited_fds) as idle:
        try:
            after = tree.stat()
            same = (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
        except FileNotFoundError:
            same = False
        yield ClaimState.ACQUIRED if idle and same else ClaimState.BUSY if same else ClaimState.REPLACED


def source_origin(source: Path) -> tuple[str, str]:
    """Return the upstream URL and the source refs that represent it."""
    origin = origin_url(source)
    if origin is not None:
        return origin, "refs/remotes/origin"
    return str(source), "refs/heads"


def resolved_remote_url(repo: Path, url: str) -> str:
    """Resolve a local remote path from its repository."""
    if re.match(r"^[^/]+:", url):
        return url
    return str((repo / Path(url).expanduser()).resolve())


def refresh_remotes(tree: Path, source: Path, *, new_checkout: bool = False) -> None:
    """Keep upstream refs and saved local branches in separate remotes."""
    url, refs = source_origin(source)
    settings = read_git_settings(tree, "--local")

    def references(repo: Path, *prefixes: str) -> dict[str, str]:
        listing = git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", *prefixes)
        return dict(line.split(" ", 1) for line in listing.decode().splitlines())

    # A new checkout gets both ref sets in one fetch. Compare refs only on reuse.
    source_references = {} if new_checkout else references(source, refs, "refs/heads")
    current_refs = {} if new_checkout else references(tree, "refs/remotes/origin", "refs/remotes/source")
    mappings: list[str] = []
    stale_heads: list[str] = []
    for remote, remote_url, source_refs in (("origin", url, refs), ("source", str(source), "refs/heads")):
        mapping = f"+{source_refs}/*:refs/remotes/{remote}/*"
        for key, value in ((f"remote.{remote}.url", remote_url),
                           (f"remote.{remote}.fetch", f"+refs/heads/*:refs/remotes/{remote}/*")):
            if settings.get(key) != [value]:
                _ = git(tree, "config", "--replace-all", key, value)
        prefix = f"refs/remotes/{remote}/"
        expected = {name.removeprefix(source_refs + "/"): value.split()[0]
                    for name, value in source_references.items() if name.startswith(source_refs + "/")}
        current = {name.removeprefix(prefix): value.strip()
                   for name, value in current_refs.items() if name.startswith(prefix)}
        if new_checkout or current != expected:
            stale_heads.append(prefix + "HEAD")
            mappings.append(mapping)
    if stale_heads:
        # Pruning keeps symbolic HEAD refs. Remove them before copying the source's refs.
        _ = git(tree, "update-ref", "--no-deref", "--stdin",
                data="".join(f"delete {ref}\n" for ref in stale_heads).encode())
    if mappings:
        _ = git(tree, "fetch", "-q", "--prune", "--", str(source), *mappings)


def initialize_git(tree: Path, source: Path) -> None:
    """Create private Git metadata while the caller holds the busy mark."""
    from scripts.lib import build_folders
    from scripts.lib import scratch

    new_checkout = not (tree / ".git").exists()
    if new_checkout:
        from scripts.build_queue.admission_records import ACTIVE_GATES

        # clone needs an empty destination; the tree already holds scratch's busy mark.
        # Stage only Git metadata, so first creation never has an unlocked checkout.
        clone_source = source
        clone_mode = "--shared"
        if any(active.tree == source for active in ACTIVE_GATES.get()):
            clone_mode = "--no-local"
        source_locks = build_folders.linked_source_locks(source) if clone_mode == "--shared" else nullcontext(())
        with (build_folders.hold_path_changes((tree,)), source_locks as descriptors,
              tempfile.TemporaryDirectory(dir=tree, prefix=CLONE_STAGE + "-") as directory):
            stage = Path(directory)
            token = COMMAND_LOCKS.set((*COMMAND_LOCKS.get(), *descriptors))
            try:
                _ = git(source, "clone", clone_mode, "--no-checkout", "--quiet", "--", str(clone_source), str(stage))
                _ = (stage / ".git").rename(tree / ".git")
            finally:
                COMMAND_LOCKS.reset(token)
    if (tree / ".git").is_symlink() or not (tree / ".git").is_dir():
        raise CopyError(f"{tree}: standing checkout must own its .git directory")
    actual = git(tree, "rev-parse", "--absolute-git-dir").decode().strip()
    if Path(actual).resolve() != (tree / ".git").resolve():
        raise CopyError(f"{tree}: Git directory is {actual}, expected {tree / '.git'}")
    (tree / ".git/index.lock").unlink(missing_ok=True)
    index = tree / ".git/index"
    if index.exists() or index.is_symlink():
        try:
            _ = git(tree, "ls-files", "--stage")
        except CopyError:
            index.unlink(missing_ok=True)
    refresh_remotes(tree, source, new_checkout=new_checkout)
    exclude = tree / ".git/info/exclude"
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    entries = [entry for entry in (f"/{scratch.BUSY}", "/target")
               if entry not in text.splitlines()]
    if entries:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(exclude, text + ("\n" if text and not text.endswith("\n") else "")
                          + "\n".join(entries) + "\n")


@dataclass(frozen=True)
class CloneSourceCommit:
    """The repository path and commit recorded for a clone."""

    repository: str
    commit: str


class CloneSource(Enum):
    UNAPPROVED = auto()


def register_scratch_clone(path: Path, source: CloneSourceCommit | CloneSource, *,
                           generated_from: CloneSourceCommit | CloneSource = CloneSource.UNAPPROVED,
                           owner: str = "", repository: str = "", session: str = "",
                           scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> None:
    """Record a scratch clone and the source commit used to check its envrc."""
    from scripts.lib import scratch

    fields: dict[str, object] = {"test_hana_clone": True, "clone_path": str(path.resolve())}
    if owner:
        fields.update(clone_owner=owner, clone_repository=repository, clone_session=session)
    if isinstance(source, CloneSourceCommit):
        fields.update(source_path=source.repository, source_commit=source.commit)
    if isinstance(generated_from, CloneSourceCommit):
        fields["generated_source"] = True
    _ = scratch.update_record(path, lambda record: {
        **(record.fields if isinstance(record, copy_record.Registered) else {}), **fields,
    }, scratch_settings=scratch_settings)


def clone_repository(source: Path) -> str:
    """Use the same upstream name as remove --repo and the mirror registry."""
    try:
        name = repository_name(source)
        _ = repository_scope(SelectedRepository(name))
        return name
    except (CopyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise CopyError(f"Give --repository because Git cannot identify the repository for {source}.") from error


UNKNOWN_CLONE_REPOSITORY = "clones"
# A dot unit cannot meet the output folder of a managed worktree.
UNOWNED_CLONE_UNIT = ".clone"


def clone_unit_folder(source: Path, owner: str) -> Path:
    """Select <build>/<repo>/<unit> for a new clone. The repo word comes from the upstream name, as in the record.

    A source without an origin or a usable name gets a fixed word.
    """
    from scripts.lib import build_folders

    repo = UNKNOWN_CLONE_REPOSITORY
    with suppress(CopyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        if origin_url(source) is not None:
            repo = build_folders.build_repository_name(repository_name(source).removesuffix(".git"))
    if build_folders.excluded_build_root_child(repo):
        repo = UNKNOWN_CLONE_REPOSITORY
    return build_folders.unit_folder(repo, copy_owner_names(owner).unit if owner else UNOWNED_CLONE_UNIT)


def copy_owner_names(owner: str) -> build_copies.CopyStaffNames:
    """Give the current staff names of a copy owner, or the owner text for a role or an unreadable record."""
    from scripts.lib import build_copies
    from scripts.production.staff import StaffCopyOwner, copy_owner

    caller = copy_owner(owner)
    if isinstance(caller, StaffCopyOwner):
        with suppress(build_copies.CopyStaffUnavailable):
            return build_copies.copy_staff_names(caller.row_id)
    return build_copies.CopyStaffNames(unit=owner, showrunner=owner)


def clone(source: Path, task: str = "", word: str = "hana", now: float | None = None, *,
          owner: str = "", repository: str = "", session: str = "", register_mirror: bool = False,
          scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Path:
    """Create a task-owned clone. Keep partial files owned if Git fails."""
    from scripts.lib import build_folders
    from scripts.build_queue.admission_records import CopyAdmissionRefused, checked_owner, copy_owner_admission, precheck_copy_owner
    from scripts.lib import scratch
    from scripts.mac_test import floor_claims

    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    precheck_copy_owner(checked_owner(owner) if owner else owner)
    if owner and not repository:
        repository = clone_repository(source)
    moment = time.time() if now is None else now
    task = scratch.task_or_default(task, moment, scratch_settings=scratch_settings)
    _ = scratch.task_slug(task, word)
    folder = clone_unit_folder(source, owner)
    spec = scratch.task_spec(folder, "", word, scratch_settings, owner=owner)
    destination = build_folders.build_folder_path(spec)
    with ExitStack() as allocation:
        try:
            _ = allocation.enter_context(build_folders.hold_path_changes((destination,)))
            if os.path.lexists(copy_record.worktree_root() / folder.relative_to(copy_record.build_root()) / destination.name):
                raise CopyError(f"{destination}: a worktree has this name. Run the command again.")
            _ = allocation.enter_context(_build_folder_use(source, destination))
            path = allocation.enter_context(build_folders.leased_build_folder(spec))
        except build_folders.BuildFolderClaimHeld as error:
            raise CopyError(str(error)) from error
        scratch.write_record(path, task, moment, scratch_settings=scratch_settings)
        _ = scratch.hold(path, task, "task clone", scratch_settings=scratch_settings)
        register_scratch_clone(path, CloneSource.UNAPPROVED, owner=owner, repository=repository, session=session,
                               scratch_settings=scratch_settings)
        try:
            if owner:
                record_clone_setup_lease(path)
                mark_mirror(path, owner, repository, session)
            # The task folder is the checkout, so its cargo build folder has the task folder's name.
            descriptors = [build_folders.build_folder_lock_fd(path)]
            with ExitStack() as locks:
                state = locks.enter_context(claim_tree(path, create=False, inherited_fds=descriptors))
                if state is not ClaimState.ACQUIRED:
                    raise CopyError(f"{path}: task folder is busy")
                token = COMMAND_LOCKS.set((*COMMAND_LOCKS.get(), *descriptors))
                _ = locks.callback(COMMAND_LOCKS.reset, token)
                initialize_git(path, source.resolve())
                scratch.exclude_copy_metadata(path, additional=floor_claims.MIRROR_METADATA if owner else ())
                _ = git(path, "reset", "--hard", "--quiet")
                completed_source = CloneSourceCommit(str(source.resolve()), commit_at(path, "HEAD"))
            # The claim began before .git existed; later claims lock .git/.claude-busy.
            (path / scratch.BUSY).unlink(missing_ok=True)
        except (OSError, CopyError) as error:
            raise CopyError(f"clone failed; its task still owns the partial folder {path}: {error}") from error

        if not register_mirror:
            try:
                with copy_owner_admission(owner):
                    register_scratch_clone(path, completed_source, scratch_settings=scratch_settings)
            except CopyAdmissionRefused as refusal:
                raise CopyAdmissionRefused(f"localhost:{path}: {refusal}") from refusal
        else:
            with local_mirror_lease(path, session):
                register_remote(RemoteMirror(owner, SelectedRepository(repository), "localhost", str(path), session))
            register_scratch_clone(path, completed_source, scratch_settings=scratch_settings)
        from scripts.accounts import accounts

        if accounts.source_has_claude_trust(source):
            _ = scratch.update_record(path, lambda record: {
                **(record.fields if isinstance(record, copy_record.Registered) else {}),
                "claude_trust_folder": str(path.resolve()),
            }, scratch_settings=scratch_settings)
            trust = accounts.set_claude_folder_trust(path, trusted=True)
            if isinstance(trust, accounts.FolderTrustFailed):
                trust.report()
        if owner:
            record_clone_setup_lease(path, released=True)
    return path


class EnvrcReference(Enum):
    CALLER_ANCHOR = "caller"
    WORKTREE_EDIT = "worktree"
    NO_COMMITTED_MERGE = "no-committed-merge"


@dataclass(frozen=True)
class MergedEnvrcReference:
    """The selected input and the merge of committed inputs."""

    merged_input: str
    committed_merge: str


def apply_changes(tree: Path, worktree: Path, base: str) -> EnvrcReference:
    from scripts.lib import scratch

    changed: list[str] = []
    try:
        changed = [os.fsdecode(name) for name in git(worktree, "diff", "--name-only", "-z", "HEAD").split(b"\0")
                   if name]
        untracked = git(worktree, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
        with cancellation.deferred_stops():
            for name in untracked:
                cancellation.check()
                if not name:
                    continue
                changed.append(os.fsdecode(name))
                if Path(os.fsdecode(name)).parts[0] in (scratch.BUSY, ".git", CLONE_STAGE):
                    raise CopyError(f"{os.fsdecode(name)}: path conflicts with gate metadata")
        snapshot = staged_tree(worktree, include_worktree=True)
        envrc_changed = git(worktree, "diff", "--name-only", "-z", "HEAD", snapshot, "--", ".envrc")
        diff = git(worktree, "diff", "--binary", "HEAD", snapshot, "--")
        if diff:
            _ = git(tree, "apply", "--index", "--3way", "--binary", "-", data=diff)
        short = git(tree, "rev-parse", "--short", base).decode().strip()
        _ = git(tree, "-c", "user.name=copies.py", "-c", "user.email=copies@localhost",
                "-c", "commit.gpgsign=false", "commit", "--quiet", "--no-verify", "--allow-empty", "-m",
                f"gate: uncommitted {worktree} at {short}")
        return EnvrcReference.WORKTREE_EDIT if envrc_changed else EnvrcReference.CALLER_ANCHOR
    except (CopyError, OSError) as error:
        files = ", ".join(changed) or "no changed files could be read"
        raise PreparationError(f"cannot apply uncommitted {worktree}; files: {files}; {error}") from error


def merge_committed_envrc(tree: Path, base: str, incoming: str) -> MergedEnvrcReference | EnvrcReference:
    """Prepare a merge reference that excludes staged and working edits."""
    try:
        merged_tree = git(tree, "merge-tree", "--write-tree", base, incoming).decode().strip()
    except GitExit as error:
        if error.returncode == 1:
            return EnvrcReference.NO_COMMITTED_MERGE
        raise
    commit = git(tree, "-c", "user.name=copies.py", "-c", "user.email=copies@localhost",
                 "commit-tree", merged_tree, "-p", base, "-p", incoming,
                 data=b"copies: merge committed inputs for envrc approval\n").decode().strip()
    return MergedEnvrcReference(incoming, commit)


class MergeEnvrcProof(Enum):
    NOT_REQUIRED = auto()


def merge_changes(tree: Path, source: Path, revision: str, *,
                  committed_base: str | MergeEnvrcProof = MergeEnvrcProof.NOT_REQUIRED
                  ) -> MergedEnvrcReference | EnvrcReference:
    try:
        before = commit_at(tree, "HEAD") if isinstance(committed_base, str) else ""
        if revision.startswith("origin/"):
            branch = revision.removeprefix("origin/")
            origin, _ = source_origin(source)
            origin = resolved_remote_url(source, origin)
            _ = git(source, "check-ref-format", f"refs/heads/{branch}")
            _ = git(tree, "fetch", "-q", "--refmap=", "--", origin, f"refs/heads/{branch}")
            commit = commit_at(tree, "FETCH_HEAD")
        else:
            commit = commit_at(source, revision)
            _ = git(tree, "fetch", "-q", "--", str(source), commit)
        _ = git(tree, "-c", "user.name=copies.py", "-c", "user.email=copies@localhost",
                "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-edit", "--no-verify", commit)
        if isinstance(committed_base, MergeEnvrcProof):
            return EnvrcReference.CALLER_ANCHOR
        if before == committed_base:
            return MergedEnvrcReference(commit, commit_at(tree, "HEAD"))
        return merge_committed_envrc(tree, committed_base, commit)
    except CopyError as error:
        conflicts = git(tree, "diff", "--name-only", "--diff-filter=U").decode(errors="replace").strip()
        raise PreparationError(f"cannot merge {revision}; files: {conflicts or 'see git error'}; {error}") from error


def mark_target(tree: Path) -> None:
    """Refresh only the gate's own cache, including when a caller replaced target."""
    from scripts.lib import scratch

    target = tree / "target"
    if not target.is_symlink():
        scratch.mark_cargo_cache(target)


def _check_workspace_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise CopyError(f"{name!r}: invalid workspace name")


def workspace_path(owner: str, repo: str | Path, name: str) -> Path:
    """Locate a named editable copy in the existing scratch registry."""
    from scripts.build_queue.admission_records import checked_owner

    owner = checked_owner(owner)
    _check_workspace_name(name)
    source = Path(repo).expanduser().resolve()
    return copy_record.copies_root() / f"{repository_name(source)}-{owner}" / name


@contextmanager
def workspace(owner: str, repo: str | Path, commit: str, *, name: str, branch: str,
              task: str = "", path: Path | None = None, run_manifest: Path | None = None,
              on_create: build_folders.FolderCreationNotice = "untracked") -> Generator[Path]:
    """Hold a registered editable copy without resetting edits during recovery."""
    from scripts.lib import build_folders
    from scripts.build_queue.admission_records import ACTIVE_GATES, checked_owner, copy_owner_admission
    from scripts.production.staff import copy_owner
    from scripts.lib import scratch

    _ = on_create
    source = Path(repo).expanduser().resolve()
    for active in ACTIVE_GATES.get():
        if active.tree == source:
            source = active.source
            break
    planned_tree = workspace_path(owner, source, name) if path is None else path.resolve()
    with ExitStack() as lifetime:
        try:
            publication = lifetime.enter_context(build_folders.hold_path_changes((planned_tree,)))
            if path is not None:
                _ = lifetime.enter_context(_build_folder_use(path))
            _ = lifetime.enter_context(_git_source_use(source))
            common, base = git(source, "rev-parse", "--path-format=absolute", "--git-common-dir", "--verify",
                               "--end-of-options", f"{commit}^{{commit}}").decode().rstrip("\n").rsplit("\n", 1)
            owner = checked_owner(owner)
            if path is None:
                _check_workspace_name(name)
            identity = repository_name(source)
            tree = copy_record.copies_root() / f"{identity}-{owner}" / name if path is None else path.resolve()
            if tree != planned_tree:
                raise CopyError(f"{tree}: the workspace name changed")
            if path is None:
                _ = lifetime.enter_context(_build_folder_use(tree))
            legacy = copy_record.copy_folder(tree) != tree
            if tree.is_symlink() or not tree.is_dir() or (legacy and path is None and not (tree / ".git").is_dir()):
                raise CopyError(f"{tree}: use worktrees.py make <repo> <unit> <short-name>")
            if not legacy and not isinstance(copy_record.read_record(tree / copy_record.RECORD), copy_record.Registered):
                raise CopyError(f"{tree}: use worktrees.py make <repo> <unit> <short-name>")
            branch = branch.removeprefix("refs/heads/")
            _ = git(source, "check-ref-format", f"refs/heads/{branch}")
            descriptors: list[int] = []
        except build_folders.PublicationNameHeld as error:
            raise CopyError(f"{planned_tree}: workspace is busy") from error
        except build_folders.BuildFolderClaimHeld as error:
            raise CopyError(str(error)) from error
        if not legacy:
            lease = lifetime.enter_context(build_folders.folder_removal_lease(tree))
            if isinstance(lease, build_folders.RefusedRemovalLease):
                raise CopyError(f"{tree}: workspace is busy")
            if isinstance(lease, build_folders.HeldFolderRemovalLease):
                descriptors.append(lease.descriptor)
        with claim_tree(tree, create=False, inherited_fds=descriptors) as state:
            if state is not ClaimState.ACQUIRED:
                raise CopyError(f"{tree}: workspace is busy")
            token = COMMAND_LOCKS.set((*COMMAND_LOCKS.get(), *descriptors))
            try:
                record = scratch.task_of(tree)
                task = scratch.task_or_default(task or (record.task if isinstance(record, copy_record.Registered) else ""), time.time())

                linked_run = record.fields.get("crate_run", "") if isinstance(record, copy_record.Registered) else ""
                manifest_path = str(run_manifest.resolve()) if run_manifest is not None else linked_run
                if not isinstance(manifest_path, str) or linked_run and manifest_path != linked_run:
                    raise CopyError(f"{tree}: crate run link changed")

                def register(copy_commit: str) -> None:
                    if legacy:
                        _ = scratch.hold(tree, task, LEGACY_WORKER_HOLD_REASON)
                        fields: dict[str, object] = dict(owner_unit=owner, source_path=str(source),
                            source_commit=base, copy_commit=copy_commit, target_mode="none",
                            seed_source="", borrows_from=common, repository_identity=identity)
                        if manifest_path:
                            fields["crate_run"] = manifest_path
                        _ = scratch.update_record(tree, lambda _: scratch.fields_for_task(fields, task))
                        scratch.exclude_copy_metadata(tree)
                    else:
                        scratch.register_copy(tree, task=task, owner_unit=owner, source_path=str(source),
                                              source_commit=base, copy_commit=copy_commit, target_mode="none",
                                              seed_source="", borrows_from=common, crate_run=manifest_path,
                                              repository_identity=identity)

                if isinstance(record, copy_record.Registered):
                    expected = {"source_path": str(source), "source_commit": base}
                    recorded = record.fields.get("owner_unit")
                    if (not isinstance(recorded, str) or copy_owner(recorded) != copy_owner(owner)
                            or any(record.fields.get(key) != value for key, value in expected.items())):
                        raise CopyError(f"{tree}: workspace belongs to another request")
                elif legacy:
                    if not isinstance(record, copy_record.NotRegistered):
                        raise CopyError(f"{tree}: unreadable legacy workspace")
                    origin = git(tree, "remote", "get-url", "origin").decode().strip()
                    upstream, _ = source_origin(source)
                    resolved_origin = resolved_remote_url(tree, origin)
                    if resolved_origin not in (resolved_remote_url(source, upstream), str(source)):
                        raise CopyError(f"{tree}: legacy workspace source differs")
                    _ = git(tree, "merge-base", "--is-ancestor", base, "HEAD")
                    if git(tree, "symbolic-ref", "HEAD").decode().strip() != f"refs/heads/{branch}":
                        raise CopyError(f"{tree}: workspace branch changed")
                    if (tree / ".git").is_symlink() or not (tree / ".git").is_dir():
                        raise CopyError(f"{tree}: workspace must own its Git directory")
                    copy_commit = commit_at(tree, "HEAD")
                    with copy_owner_admission(owner):
                        register(copy_commit)
                    record = scratch.task_of(tree)
                else:
                    raise CopyError(f"{tree}: use worktrees.py make <repo> <unit> <short-name>")
                assert isinstance(record, copy_record.Registered)
                if record.fields.get("copy_commit"):
                    if (tree / ".git").is_symlink() or not (tree / ".git").is_dir():
                        raise CopyError(f"{tree}: workspace must own its Git directory")
                    if git(tree, "symbolic-ref", "HEAD").decode().strip() != f"refs/heads/{branch}":
                        raise CopyError(f"{tree}: workspace branch changed")
                    if record.task != task or manifest_path != linked_run:
                        register(str(record.fields["copy_commit"]))
                    else:
                        scratch.renew(tree)
                    refresh_remotes(tree, source)
                else:
                    initialize_git(tree, source)
                    _ = git(tree, "checkout", "-q", "-B", branch, base)
                    source_settings = read_git_settings(source)
                    for key in ("user.name", "user.email"):
                        values = source_settings.get(key)
                        value = values[-1] if values else os.fsdecode(git(source, "config", key))
                        _ = git(tree, "config", key, value.strip())
                    register(base)
                try:
                    publication_token = _workspace_publications.set((*_workspace_publications.get(), (tree, publication)))
                    try:
                        with build_folders.independent_publications():
                            yield tree
                    finally:
                        _workspace_publications.reset(publication_token)
                finally:
                    caller_error = sys.exception()
                    try:
                        refresh_remotes(tree, source)
                        mark_target(tree)
                        register(commit_at(tree, "HEAD"))
                    except (OSError, scratch.ScratchError, CopyError) as error:
                        raise PostUseError(f"{tree}: workspace refresh failed: {error}",
                                           caller_error=caller_error) from error
            except (OSError, scratch.ScratchError) as error:
                raise CopyError(str(error)) from error
            finally:
                COMMAND_LOCKS.reset(token)


@dataclass(frozen=True)
class HeldCrateRunLock:
    """The caller holds this run lock through workspace removal."""

    path: Path


@dataclass(frozen=True)
class AcquireCrateRunLock:
    """The removal guard must acquire the linked run lock."""


CrateRunRemovalLock = HeldCrateRunLock | AcquireCrateRunLock
ACQUIRE_CRATE_RUN_LOCK = AcquireCrateRunLock()
NO_CREATED_WORKSPACES: Mapping[Path, os.stat_result] = MappingProxyType({})


def rescue_workspace(tree: git_files.HeldGitCheckout, record: copy_record.Registered) -> None:
    """Retain an editable copy's rescue in its source before deletion."""
    from scripts.lib import build_folders, git_rescue, scratch

    paths = tree.child_paths()
    with build_folders.child_publication_descriptors((), tree.descriptors) as descriptors:
        saved = git_rescue.rescue(tree, f"workspace-{time.time_ns()}",
                                 generated=tuple(Path(name) for name in ("target", copy_record.RECORD, scratch.BUSY)),
                                 retain_local_refs=True, pass_fds=descriptors)
    if not isinstance(saved, git_rescue.Saved):
        return
    original = Path(str(record.fields["source_path"]))
    create_repository = False
    if original.exists():
        destination = copy_source(original)
    else:
        with paths.checked():
            result = subprocess.run(["git", "-C", str(paths.work_tree), "remote", "get-url", "origin"],
                                    env={**os.environ, **paths.environment()}, pass_fds=tree.descriptors,
                                    capture_output=True, text=True, timeout=load_config().git_timeout_seconds, check=False)
        if result.returncode not in (0, NO_SUCH_REMOTE):
            raise CopyError(result.stderr.strip())
        origin = result.stdout.strip()
        local = (Path(unquote(urlsplit(origin).path)) if origin.startswith("file://")
                 else Path(resolved_remote_url(paths.work_tree, origin)) if origin else original)
        if local.is_absolute() and local.exists():
            destination = local
        else:
            root = copy_record.copies_root()
            destination = root.with_name(root.name + "-rescues.git")
            create_repository = True
    with build_folders.hold_path_changes((destination,)):
        if create_repository:
            with build_folders.build_folder_creation(destination) as claims, _command_locks(claims):
                destination.mkdir(parents=True, exist_ok=True)
                _ = git(destination, "init", "--bare", "-q")
        with paths.checked(), _command_locks(tree.descriptors):
            _ = git(destination, "fetch", "-q", "--", str(paths.common_dir), f"{saved.ref}:{saved.ref}")
        if commit_at(destination, saved.ref) != saved.commit:
            raise CopyError("workspace rescue verification failed")


def end_workspaces(task: str, paths: list[Path], *,
                   run_lock: CrateRunRemovalLock = ACQUIRE_CRATE_RUN_LOCK,
                   created: Mapping[Path, os.stat_result] = NO_CREATED_WORKSPACES) -> None:
    """End workspace records and remove terminal folders made by this run."""
    from scripts.lib import build_folders

    with build_folders.hold_path_changes(paths):
        _end_held_workspaces(task, paths, run_lock=run_lock, created=created)


def _end_held_workspaces(task: str, paths: list[Path], *, run_lock: CrateRunRemovalLock,
                         created: Mapping[Path, os.stat_result]) -> None:
    from scripts.lib import build_folders, scratch

    moment = time.time()
    selected = {str(path.resolve()) for path in paths}
    with scratch.locked_holds() as holds:
        changed = False
        with cancellation.deferred_stops():
            for path, hold in holds.items():
                cancellation.check()
                if path in selected and hold["task"] == task and not hold["ended"]:
                    hold["ended"] = moment
                    changed = True
        if changed:
            scratch.write_holds(holds)

    for tree in dict.fromkeys(paths):
        if not os.path.lexists(tree):
            continue
        record = scratch.task_of(tree)
        if isinstance(record, copy_record.NotRegistered):
            scratch.report_retained_task_folder(tree, "the workspace has no task record")
            continue
        if not isinstance(record, copy_record.Registered) or record.task != task:
            raise CopyError(f"{tree}: workspace task differs")
        removed = False
        stage = build_folders.removal_stage_path(tree)
        with (build_folders.authorized_removal_parent(tree) as parent,
              hold_workspace_removal(tree, parent, stage)):
            with (workspace_removal_guard(tree, record, run_lock=run_lock) as validate,
                  scratch.removal_lock(tree, parent=parent, reserved_stage=stage) as idle,
                  scratch.copy_record_lock(tree)):
                if not idle:
                    raise CopyError(f"{tree}: workspace is busy during task completion")
                validate()
                if isinstance(scratch.pending_removal(tree), copy_record.NotRegistered):
                    scratch.record_task_end(tree, task, moment)
                if ("crate_run" in record.fields and tree in created
                        and os.path.samestat(tree.lstat(), created[tree])):
                    scratch.remove_marked(tree, source_deletion=scratch.SourceDeletion.CRATE_WORKSPACE_ONLY)
                    removed = True
            if removed:
                _ = scratch.release(tree)
        if not removed:
            scratch.report_retained_task_folder(tree, f"task {task} ended")


@contextmanager
def hold_workspace_removal(tree: Path, parent: build_folders.AuthorizedRemovalParent, stage: Path) -> Generator[None]:
    from scripts.lib import build_folders, scratch

    saved = scratch.saved_removal_stage(tree, parent)
    stages = (stage,) if saved is None else (stage, saved)
    with build_folders.hold_removal_names(tree, parent, *stages):
        if scratch.saved_removal_stage(tree, parent) != saved:
            raise CopyError(f"{tree}: the saved workspace stage changed")
        yield


def copy_source(source: Path) -> Path:
    """Follow registered copies to the repository that stores their Git objects."""
    seen: set[Path] = set()
    while source not in seen:
        seen.add(source)
        if str(source) == os.environ.get("COPIES_STEP_SOURCE"):
            return Path(os.environ["COPIES_STEP_POOL"])
        for copy in reversed(ADMISSION_SOURCE_COPIES.get()):
            if copy.tree == source:
                return copy.source
        from scripts.build_queue.admission_records import ACTIVE_GATES

        for active in ACTIVE_GATES.get():
            if active.tree == source:
                return active.source
        from scripts.lib import scratch

        record = scratch.task_of(source)
        if not isinstance(record, copy_record.Registered):
            origin = origin_url(source)
            if origin is not None:
                local = Path(resolved_remote_url(source, origin))
                if (local / ".git").exists():
                    source = local.resolve()
                    continue
            return main_checkout(source)
        original = record.fields.get("source_path")
        if not isinstance(original, str) or not Path(original).exists():
            return main_checkout(source)
        source = Path(original).resolve()
    raise CopyError(f"{source}: local origins form a cycle")


@contextmanager
def _copy_preparation() -> Generator[None]:
    """Report preparation failures through the copies API."""
    from scripts.lib import git_rescue
    from scripts.lib.build_copies import CopyGitFailure

    try:
        yield
    except subprocess.CalledProcessError as error:
        detail = str(error)
        stderr = cast(object, error.stderr)
        if isinstance(stderr, bytes):
            detail += ": " + stderr.decode(errors="replace").strip()
        elif isinstance(stderr, str):
            detail += ": " + stderr.strip()
        raise CopyError(detail) from error
    except (OSError, subprocess.SubprocessError, CopyGitFailure, git_rescue.RescueError) as error:
        raise CopyError(str(error)) from error


@contextmanager
def worktree_objects(tree: Path, worktree: Path) -> Generator[None]:
    """Write working file objects into the copy while it borrows the source objects."""
    from scripts.lib import build_folders

    with (_build_folder_use(tree), build_folders.linked_source_locks(worktree) as descriptors,
          _command_locks(descriptors)):
        objects = tree / ".git/objects"
        source_objects = git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "objects").decode().strip()
        alternates = objects / "info/alternates"
        with _build_folder_use(Path(source_objects), alternates):
            with alternates.open("a") as output:
                _ = output.write(source_objects + "\n")
            previous = os.environ.get("GIT_OBJECT_DIRECTORY")
            os.environ["GIT_OBJECT_DIRECTORY"] = str(objects)
            try:
                yield
            finally:
                if previous is None:
                    _ = os.environ.pop("GIT_OBJECT_DIRECTORY", None)
                else:
                    os.environ["GIT_OBJECT_DIRECTORY"] = previous


@dataclass(frozen=True)
class SnapshotOrigin:
    """Keep the snapshot base and the source of its envrc approval."""

    base: CloneSourceCommit
    envrc: EnvrcReference | MergedEnvrcReference


def prepare_requested_source(tree: Path, source: Path, policy: SourcePolicy, merge: MergePolicy) -> SnapshotOrigin:
    """Check out the requested files without changing the source refs."""
    initialize_git(tree, source)
    origin = origin_url(source)
    if origin is None:
        _ = git(tree, "remote", "remove", "origin")
    else:
        _ = git(tree, "remote", "set-url", "origin", resolved_remote_url(source, origin))
    base = source_commit(source, policy)
    _ = git(tree, "fetch", "-q", "--", str(source), base)
    _ = git(tree, "checkout", "--quiet", "--detach", base)
    committed_base = commit_at(tree, f"{base}^") if isinstance(policy, StagedSource) else base
    envrc: EnvrcReference | MergedEnvrcReference = EnvrcReference.CALLER_ANCHOR
    if isinstance(policy, WorktreeSource):
        worktree = Path(policy.worktree).expanduser().resolve()
        with worktree_objects(tree, worktree):
            envrc = apply_changes(tree, worktree, base)
    if isinstance(merge, MergeRevision):
        if envrc is EnvrcReference.CALLER_ANCHOR:
            envrc = merge_changes(tree, source, merge.revision, committed_base=committed_base)
        else:
            _ = merge_changes(tree, source, merge.revision)
    return SnapshotOrigin(CloneSourceCommit(str(source.resolve()), committed_base), envrc)


def write_snapshot_origin(tree: Path, origin: SnapshotOrigin, policy: SourcePolicy) -> None:
    """Bind a private checkout to the repository and commit that supplied it."""
    source = Path(origin.base.repository)
    if isinstance(policy, WorktreeSource):
        worktree = Path(policy.worktree).expanduser().resolve()
        if worktree != source and main_checkout(worktree) != main_checkout(source):
            return
    envrc = origin.envrc
    snapshot_commit = commit_at(tree, "HEAD")
    fields = {
        "repository": origin.base.repository, "source_commit": origin.base.commit,
        "checkout": str(tree.resolve()), "snapshot_commit": snapshot_commit,
        "envrc_reference": envrc.value if isinstance(envrc, EnvrcReference) else "merge",
        "merged_input": envrc.merged_input if isinstance(envrc, MergedEnvrcReference) else "",
        "envrc_commit": envrc.committed_merge if isinstance(envrc, MergedEnvrcReference) else "",
    }
    try:
        checkout = git_files.locate(source)
    except git_files.NotACheckout:
        pass
    else:
        if checkout.git_dir != checkout.common_dir:
            fields["git_dir"] = str(checkout.git_dir)
            status = checkout.git_dir_status
            fields["git_dir_generation"] = f"{status.st_dev}:{status.st_ino}"
    write_text_atomic(tree.parent / copy_record.SNAPSHOT_ORIGIN, json.dumps(fields))


def read_snapshot_origin(tree: Path, caller: Path, *, original_caller: Path | None = None,
                         caller_git_dir: Path | None = None) -> SnapshotOrigin | CloneSource:
    """Check the binding before using the caller's repository for trust.

    Processes with the same user identity are outside the threat model.
    The binding in our 0700 tool folder is trusted metadata.
    """
    try:
        repository = str(caller.resolve())
        raw = cast(object, json.loads((tree.parent / copy_record.SNAPSHOT_ORIGIN).read_text()))
        if not isinstance(raw, dict):
            return CloneSource.UNAPPROVED
        binding = cast(dict[str, object], raw)
        commit = binding.get("source_commit")
        head = binding.get("snapshot_commit")
        expected_repository = str(original_caller) if caller_git_dir is not None else repository
        if (binding.get("repository") != expected_repository or binding.get("checkout") != str(tree.resolve())
                or caller_git_dir is not None and binding.get("git_dir") != str(caller_git_dir)
                or not isinstance(head, str) or not isinstance(commit, str)):
            return CloneSource.UNAPPROVED
        if caller_git_dir is not None:
            status = caller_git_dir.stat()
            if binding.get("git_dir_generation") != f"{status.st_dev}:{status.st_ino}":
                return CloneSource.UNAPPROVED
        revisions = ["HEAD"]
        expected = [head]
        reference = binding.get("envrc_reference")
        if reference == "merge":
            merged_input = binding.get("merged_input")
            merged_commit = binding.get("envrc_commit")
            if not isinstance(merged_input, str) or not isinstance(merged_commit, str):
                return CloneSource.UNAPPROVED
            revisions.extend((merged_input, merged_commit))
            expected.extend((merged_input, merged_commit))
            envrc = MergedEnvrcReference(merged_input, merged_commit)
        else:
            envrc = EnvrcReference(reference)
        observed = git(tree, "rev-parse", "--revs-only", "--end-of-options",
                       *(f"{revision}^{{commit}}" for revision in revisions)).decode().splitlines()
        if observed != expected or commit_at(caller, commit) != commit:
            return CloneSource.UNAPPROVED
        return SnapshotOrigin(CloneSourceCommit(repository, commit), envrc)
    except (OSError, CopyError, ValueError):
        pass
    return CloneSource.UNAPPROVED


@contextmanager
def snapshot_inputs(source: Path, policy: SourcePolicy, *, movable: bool) -> Generator[None]:
    """Hold the checkouts and their build sources during a snapshot."""
    from scripts.lib import build_folders

    inputs = [source]
    if isinstance(policy, WorktreeSource):
        inputs.append(Path(policy.worktree).expanduser().resolve())
    with ExitStack() as claims:
        for path in dict.fromkeys(inputs):
            if movable:
                try:
                    checkout = git_files.locate(path)
                except git_files.NotACheckout:
                    pass
                else:
                    if not claims.enter_context(build_folders.checkout_snapshot_lock(checkout.git_dir)):
                        raise CopyError(f"{path}: a checkout move is active. Run again after the move.")
                    if git_files.locate(path) != checkout:
                        raise CopyError(f"{path}: the source checkout moved before the snapshot")
            _ = claims.enter_context(_git_source_use(path))
        yield


def frozen_at_head(source: Path, policy: SourcePolicy, merge: MergePolicy) -> bool:
    """Whether the source is a snapshot that this process froze, asked for at its own HEAD with no merge.

    A second snapshot of it would name the first one as its repository. That folder is build output, which
    nix_env does not trust, so direnv blocks the .envrc of the second snapshot (the cargo-liner bump gate).
    """
    return (isinstance(merge, NoMerge) and isinstance(policy, CommittedSource)
            and any(copy.tree.resolve() == source for copy in ADMISSION_SOURCE_COPIES.get())
            and commit_at(source, policy.revision) == commit_at(source, "HEAD"))


@contextmanager
def requested_source(source: Path, policy: SourcePolicy, merge: MergePolicy, *,
                     prepare_code: Callable[[Path], None] | None = None,
                     release: Callable[[Path], None] | None = None,
                     validate: Callable[[Path], None] | None = None,
                     command_use: build_folders.CommandFolderUse | Literal["prepare"] = "prepare") -> Generator[Path]:
    """Freeze the requested files for admission without taking a numbered copy."""
    from scripts.lib import build_folders

    with ExitStack() as lifetime, ExitStack() as claims:
        with ExitStack() as preparing:
            # Keep the name until both the snapshot and the command code are ready (List 2887).
            use = (command_use if isinstance(command_use, build_folders.AllocateCommandFolder)
                   else build_folders.AllocatePreparedFolder(preparing))
            # The snapshot is a full checkout, so it goes in the tools' main output beside test-runs, not in the
            # session temporary folder.
            # A removal service deletes the snapshot after the run, so a stop of the run slice cannot leave a stage.
            folder = lifetime.enter_context(build_folders.tool_folder(
                "copies-source", build_folders.main_output_path(build_folders.TOOLS_REPOSITORY),
                command_use=use, detached_removal=True))
            _ = claims.enter_context(snapshot_inputs(source, policy, movable=release is not None))
            tree = folder / "source"
            # Keep the prefix through preparation so each Git command can use the same hold.
            with build_folders.hold_publication_names(build_folders.path_change_names((tree,)), extend=True, wait=True):
                tree.mkdir()
                origin = prepare_requested_source(tree, source, policy, merge)
                write_snapshot_origin(tree, origin, policy)
            if prepare_code is not None:
                prepare_code(tree)
        token = ADMISSION_SOURCE_COPIES.set((*ADMISSION_SOURCE_COPIES.get(),
            AdmissionSourceCopy(tree, copy_source(source))))
        try:
            if validate is not None:
                validate(tree)
            if release is not None:
                claims.close()
                release(tree)
            yield tree
        finally:
            ADMISSION_SOURCE_COPIES.reset(token)


@dataclass(frozen=True)
class CapturedMount:
    live: Path
    stored: Path

    def bind(self, root: Path, *, read_only: bool = False) -> list[str]:
        return ["--ro-bind" if read_only else "--bind", str(root / self.stored), str(self.live)]


@dataclass(frozen=True)
class CapturedGitObjects:
    live: Path
    stores: tuple[Path, ...]


@dataclass(frozen=True)
class CapturedWorktrees:
    mounts: tuple[CapturedMount, ...]
    objects: tuple[CapturedGitObjects, ...]

    def bind_objects(self) -> list[str]:
        return [argument for store in sorted({path for item in self.objects for path in item.stores})
                for argument in ("--ro-bind", str(store), str(store))]


def _capture_checkout_files(checkout: git_files.Checkout, target: Path,
                            documents: set[Path], excluded_file: Path) -> None:
    from scripts.lib import build_folders

    target.mkdir(parents=True)
    names = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(checkout.toplevel), "ls-files", "-z", "--cached",
         "--others", "--exclude-standard"], capture_output=True, check=True,
        timeout=build_folders.repository_git_timeout()).stdout
    files = {checkout.toplevel / os.fsdecode(name) for name in names.split(b"\0") if name}
    files.update(path for path in documents if path.is_relative_to(checkout.toplevel))
    files.update(checkout.toplevel / name for name in (".unit.toml", "rustfmt.toml", ".gitignore", ".git"))
    for path in sorted(files):
        # A replaced directory can contain a symlink in a tracked path's parent.
        if path == excluded_file or path.parent.resolve() != path.parent:
            continue
        if path.is_symlink() or path.is_file():
            destination = target / path.relative_to(checkout.toplevel)
            destination.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(path, destination, follow_symlinks=False)


def _capture_git_metadata(source: Path, target: Path, excluded_file: Path) -> None:
    def ignored(directory: str, names: list[str]) -> set[str]:
        path = Path(directory)
        return {name for name in names if name.endswith(".lock") or path / name == excluded_file
                or (path == source and name == "objects")}

    try:
        _ = shutil.copytree(source, target, symlinks=True, ignore=ignored)
    except OSError as error:
        if not _discard_vanished_sources(error, source, target):
            raise


def _discard_vanished_sources(error: OSError, source: Path, target: Path) -> bool:
    names: list[object] = []
    if isinstance(error, shutil.Error):
        failures = cast(object, error.args[0]) if error.args else None
        if not isinstance(failures, list) or not failures:
            return False
        for failure in cast(list[object], failures):
            if not isinstance(failure, tuple):
                return False
            fields = cast(tuple[object, ...], failure)
            if len(fields) != 3:
                return False
            names.append(fields[0])
    else:
        names.append(cast(object, error.filename))

    # Check every source before removing any partial copy.
    missing: dict[Path, bool] = {}
    for name in names:
        if not isinstance(name, (str, bytes, os.PathLike)):
            return False
        path = Path(os.fsdecode(name))
        if not path.is_relative_to(source) or ".." in path.parts:
            return False
        vanished = None
        parent_became_file = False
        while True:
            try:
                _ = path.lstat()
            except (FileNotFoundError, NotADirectoryError) as missing_source:
                if path == source:
                    return False
                vanished = path
                parent_became_file = isinstance(missing_source, NotADirectoryError)
                path = path.parent
            except OSError:
                return False
            else:
                break
        if vanished is None:
            return False
        missing[vanished.relative_to(source)] = parent_became_file

    for relative, parent_became_file in missing.items():
        destination = target / relative
        if parent_became_file:
            parent = destination.parent
            if not parent.is_dir(follow_symlinks=False):
                continue
            # copytree can give the copied directory the replacement file's permissions.
            permissions = stat.S_IMODE(parent.stat().st_mode)
            if permissions & stat.S_IRWXU != stat.S_IRWXU:
                parent.chmod(permissions | stat.S_IRWXU)
        if not destination.is_symlink() and destination.is_dir():
            shutil.rmtree(destination)
        else:
            destination.unlink(missing_ok=True)
    return True


def _capture_git_object(source: str, destination: str) -> str:
    # Git publishes a pack or loose object by creating a new file.
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EMLINK, errno.EPERM, errno.EOPNOTSUPP):
            raise
        return shutil.copy2(source, destination)
    return destination


def _capture_object_store(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True)
    for folder in source.iterdir():
        if folder.name == "pack" or re.fullmatch("[0-9a-f]{2}", folder.name):
            _ = shutil.copytree(folder, destination / folder.name, copy_function=_capture_git_object,
                                ignore=shutil.ignore_patterns("*.lock", "tmp_*"))


@dataclass(frozen=True)
class LiveWorktreeCapture:
    """One leased folder holds the inputs and the writable copies for selection trials."""

    root: Path

    def save_checkouts(self, paths: set[Path], documents: set[Path], excluded_file: Path) -> CapturedWorktrees:
        from scripts.lib import build_folders

        mounts: dict[Path, CapturedMount] = {}
        objects: list[CapturedGitObjects] = []
        saved_stores: dict[Path, Path] = {}
        alternates: dict[Path, git_files.AlternateEvidence] = {}
        missing: set[Path] = set()

        def mount(path: Path) -> Path:
            entry = CapturedMount(path, Path("mounts") / str(len(mounts)))
            mounts[path] = entry
            return self.root / "before" / entry.stored

        with cancellation.deferred_stops():
            for path in sorted(paths):
                cancellation.check()
                checkout = git_files.at(path)
                if checkout.toplevel in mounts:
                    continue
                with _git_source_use(checkout.toplevel):
                    _capture_checkout_files(checkout, mount(checkout.toplevel), documents, excluded_file)
                    if checkout.common_dir not in mounts:
                        _capture_git_metadata(checkout.common_dir, mount(checkout.common_dir), excluded_file)
                        live = checkout.common_dir / "objects"
                        stores, _, unreadable = git_files.object_stores(
                            live, alternates, time.monotonic() + build_folders.repository_git_timeout(),
                            on_missing_alternate=missing.add)
                        if unreadable:
                            raise CopyError(f"{live}: {unreadable}")
                        directories = sorted({store.resolve() for store in stores - missing})
                        for directory in directories:
                            cancellation.check()
                            if directory not in saved_stores:
                                saved = self.root / "objects" / str(len(saved_stores))
                                _capture_object_store(directory, saved)
                                saved_stores[directory] = saved
                        objects.append(CapturedGitObjects(live, tuple(saved_stores[store] for store in directories)))
                    if checkout.git_dir not in mounts and not checkout.git_dir.is_relative_to(checkout.common_dir):
                        _capture_git_metadata(checkout.git_dir, mount(checkout.git_dir), excluded_file)
        return CapturedWorktrees(tuple(mounts.values()), tuple(objects))

    def copy_trial_mounts(self, target: Path, checkouts: CapturedWorktrees) -> None:
        _ = shutil.copytree(self.root / "before" / "mounts", target / "mounts", symlinks=True)
        metadata = {mount.live: target / mount.stored for mount in checkouts.mounts}
        for objects in checkouts.objects:
            info = metadata[objects.live.parent] / "objects" / "info"
            info.mkdir(parents=True)
            _ = (info / "alternates").write_bytes(b"".join(os.fsencode(path) + b"\n" for path in objects.stores))


@contextmanager
def live_worktree_capture() -> Generator[LiveWorktreeCapture]:
    """Lease one numbered capture until selection finishes."""
    from scripts.lib import build_folders

    with ExitStack() as cleanup:
        with conf_reads.without_recording():
            folder = cleanup.enter_context(build_folders.tool_folder("selection-capture"))
        try:
            yield LiveWorktreeCapture(folder)
        finally:
            with conf_reads.without_recording():
                cleanup.close()


@dataclass(frozen=True)
class SshSourceTrust:
    """Provide the checks for an SSH copy's source."""

    trusted_caller: Callable[[Path], bool]
    trusted_root: Callable[[Path], bool]
    registered_worktree: Callable[[Path], bool]


def ssh_trust_anchor(caller: Path, commit: str, trust: SshSourceTrust) -> CloneSourceCommit | CloneSource:
    """Find the approved repository and commit for an SSH copy."""
    from scripts.lib.build_copies import CopyGitFailure

    if not trust.trusted_caller(caller):
        return CloneSource.UNAPPROVED
    try:
        if trust.trusted_root(caller):
            anchor = CloneSourceCommit(str(caller), commit)
        elif trust.registered_worktree(caller):
            anchor = CloneSourceCommit(str(main_checkout(caller)), commit)
        else:
            path = copy_record.record_path(caller)
            if path is None:
                return CloneSource.UNAPPROVED
            record = copy_record.read_record(path)
            if not isinstance(record, copy_record.Registered):
                return CloneSource.UNAPPROVED
            source = record.fields.get("source_path")
            pinned = record.fields.get("source_commit")
            if not isinstance(source, str) or not source or not isinstance(pinned, str) or not pinned:
                return CloneSource.UNAPPROVED
            anchor = CloneSourceCommit(source, pinned)
        repository = Path(anchor.repository)
        if trust.trusted_root(repository) and commit_at(repository, anchor.commit) == anchor.commit:
            return anchor
    except (OSError, CopyError, CopyGitFailure, ValueError):
        pass
    return CloneSource.UNAPPROVED


def envrc_blob(repository: Path, revision: str) -> bytes:
    """Read the committed file identity, including its mode."""
    return git(repository, "ls-tree", revision, "--", ".envrc")


def dispatched_envrc_matches(checkout: Path, expected: bytes) -> bool:
    """Compare the dispatched regular file with the committed envrc."""
    envrc = checkout / ".envrc"
    try:
        mode = envrc.lstat().st_mode
    except FileNotFoundError:
        return not expected
    if not stat.S_ISREG(mode) or not expected.startswith((b"100644 blob ", b"100755 blob ")):
        return False
    actual = git(checkout, "hash-object", "--no-filters", "--", str(envrc)).strip()
    return actual == expected.split(b"\t", 1)[0].rsplit(b" ", 1)[-1]


def ssh_envrc_anchor(snapshot: Path, checkout: Path, origin: SnapshotOrigin,
                     anchor: CloneSourceCommit) -> CloneSourceCommit | CloneSource:
    """Register a commit only when it matches the dispatched envrc bytes."""
    reference = origin.envrc
    if reference in (EnvrcReference.WORKTREE_EDIT, EnvrcReference.NO_COMMITTED_MERGE):
        return CloneSource.UNAPPROVED
    repository = Path(anchor.repository)
    if not isinstance(reference, MergedEnvrcReference):
        expected = envrc_blob(Path(origin.base.repository), origin.base.commit)
        if not dispatched_envrc_matches(checkout, expected):
            return CloneSource.UNAPPROVED
        if origin.base == anchor or dispatched_envrc_matches(checkout, envrc_blob(repository, anchor.commit)):
            return anchor
        return CloneSource.UNAPPROVED
    commit = reference.committed_merge
    if not dispatched_envrc_matches(checkout, envrc_blob(snapshot, commit)):
        return CloneSource.UNAPPROVED
    if dispatched_envrc_matches(checkout, envrc_blob(repository, anchor.commit)):
        return anchor
    _ = git(repository, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--refmap=",
            "--no-recurse-submodules", "--no-auto-maintenance", "--", str(snapshot), commit)
    if commit_at(repository, commit) != commit:
        raise CopyError(f"{repository}: the committed merge is missing after fetch")
    return CloneSourceCommit(anchor.repository, commit)


@contextmanager
def remote_step_source(source: Path, tree_id: str, caller: Path, trust: SshSourceTrust, *,
                       caller_git_dir: Path | None = None) -> Generator[Path]:
    """Keep a registered copy of the admitted tree while the SSH runner uses it."""
    from scripts.lib import build_folders, scratch

    with (recorder_source_publication(source), _git_source_use(source),
          build_folders.tool_folder("copies-ssh-source", copy_record.root()) as checkout):
        _ = prepare_requested_source(checkout, source, StagedSource(tree_id), NO_MERGE)
        if os.path.lexists(checkout / copy_record.RECORD):
            raise CopyError(f"{checkout}: the admitted tree contains {copy_record.RECORD}")
        scratch.exclude_copy_metadata(checkout)
        now = time.time()
        scratch.write_record(checkout, scratch.task_or_default("", now), now, throwaway=True)
        anchor: CloneSourceCommit | CloneSource = CloneSource.UNAPPROVED
        envrc: CloneSourceCommit | CloneSource = CloneSource.UNAPPROVED
        with ExitStack() as claims:
            original_caller = caller
            if caller_git_dir is not None:
                if not claims.enter_context(build_folders.checkout_snapshot_lock(caller_git_dir, wait=True)):
                    raise CopyError(f"{caller_git_dir}: a checkout move is active. Run again after the move.")
                entry = (caller_git_dir / "gitdir").read_text(encoding="utf-8").rstrip("\n")
                dot_git = (caller_git_dir / entry).resolve(strict=True)
                caller = dot_git.parent
                if not entry or dot_git.name != ".git" or git_files.at(caller).git_dir != caller_git_dir.resolve():
                    raise CopyError(f"{caller_git_dir}: the Git admin folder does not identify the caller")
            _ = claims.enter_context(_git_source_use(caller))
            origin = read_snapshot_origin(source, caller, original_caller=original_caller, caller_git_dir=caller_git_dir)
            if isinstance(origin, SnapshotOrigin):
                base = origin.base
                anchor = ssh_trust_anchor(Path(base.repository), base.commit, trust)
                if isinstance(anchor, CloneSourceCommit):
                    envrc = ssh_envrc_anchor(source, checkout, origin, anchor)
        register_scratch_clone(checkout, envrc, generated_from=anchor)
        yield checkout


@contextmanager
def standing(owner: str, repo: str | Path, policy: SourcePolicy, *,
             merge: MergePolicy = NO_MERGE, step: str = "", hold_command: bool = False) -> Generator[Path]:
    """Hold a numbered copy through preparation and use."""
    from scripts.lib import build_folders
    from scripts.build_queue.admission_records import ACTIVE_GATES, ActiveGate, checked_owner
    from scripts.lib import build_copies, scratch

    owner = checked_owner(owner)
    source_path = Path(repo).expanduser().absolute()
    with ExitStack() as source_scope:
        with _copy_preparation():
            _ = source_scope.enter_context(_git_source_use(source_path))
        source = source_path.resolve()
        base = source_commit(source, policy)
        if any(source == active.tree and active.owner == owner and commit_at(source, "HEAD") == base
               and isinstance(policy, CommittedSource) and isinstance(merge, NoMerge)
               for active in reversed(ACTIVE_GATES.get())):
            yield source
            return
        with _copy_preparation():
            canonical = copy_source(source)
            if source != canonical:
                _ = source_scope.enter_context(_git_source_use(canonical))
                if main_checkout(source) != canonical:
                    _ = git(canonical, "fetch", "-q", "--", str(source), base)
        work = step or "build"
        purpose = read_step_names().shown(work)
        names = copy_owner_names(owner)
        with ExitStack() as held_copy:
            with _copy_preparation():
                copy = held_copy.enter_context(build_copies.take_copy(canonical, base, showrunner=names.showrunner,
                    unit=names.unit, work=work, purpose=purpose, hold_command=hold_command))
            tree = copy.path
            publication = (build_folders.held_publication_descriptors() if hold_command else ())
            token = COMMAND_LOCKS.set(tuple(dict.fromkeys((*COMMAND_LOCKS.get(), *copy.pass_fds, *publication))))
            defaults = copy.env
            active_token = ACTIVE_GATES.set((*ACTIVE_GATES.get(), ActiveGate(tree, canonical, owner)))
            previous = {key: os.environ.get(key) for key in defaults}
            os.environ.update(defaults)
            try:
                with _copy_preparation():
                    mark_target(tree)
                    if isinstance(policy, WorktreeSource):
                        worktree = Path(policy.worktree).expanduser().absolute()
                        with _git_source_use(worktree):
                            _ = apply_changes(tree, worktree.resolve(), base)
                    if isinstance(merge, MergeRevision):
                        _ = merge_changes(tree, source, merge.revision)
                try:
                    yield tree
                finally:
                    caller_error = sys.exception()
                    try:
                        held_copy.close()
                    except (OSError, scratch.ScratchError, CopyError) as error:
                        raise PostUseError(f"{tree}: copy lease release failed: {error}",
                                           caller_error=caller_error) from error
            finally:
                for key, value in previous.items():
                    if value is None:
                        _ = os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                ACTIVE_GATES.reset(active_token)
                COMMAND_LOCKS.reset(token)


@dataclass(frozen=True)
class AdmittedCommandCopy:
    """The caller holds the copy and its first-step admission."""

    tree: Path
    admission: first_step.FirstStepAdmission


@dataclass(frozen=True)
class DirectCommandCopy:
    """The caller holds the copy and starts the command directly."""

    tree: Path


GATE_SCRIPT = "scripts/production/gate.py"
GATE_CHECK_HELP = 3
GATE_CHECK_REFUSED = 4
GATE_CHECK_PROGRAM = """
import argparse
from importlib.util import find_spec
from pathlib import Path
import sys

root = Path.cwd()
help_status, refusal_status, parser_directory, launcher, mode, *arguments = sys.argv[1:]
parser_root = Path(parser_directory)

class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise SystemExit(message)

    def parse_args(self, args=None, namespace=None):
        parsed = super().parse_args(args, namespace)
        repo = getattr(parsed, "repo", ".")
        if mode == "run":
            if repo == "{tree}":
                parsed.repo = "."
            elif Path(repo) != Path("."):
                self.error("The gate --repo must stay in the prepared source. Use --repo '{tree}'.")
        return parsed

sys.argv[0] = str(parser_root / "scripts/production" / launcher)
sys.path.insert(0, str(parser_root))
spec = find_spec("scripts.production.gate")
if spec is None or spec.origin is None or Path(spec.origin) != parser_root / "scripts/production/gate.py":
    raise SystemExit("Use the gate module from the selected checkout.")
from scripts.production.gate import check_prepared_gate_source

try:
    check_prepared_gate_source(arguments, Parser(prog=launcher, allow_abbrev=False), root)
except SystemExit as error:
    if error.code == 0:
        raise SystemExit(int(help_status)) from None
    if error.code == 1:
        raise SystemExit(int(refusal_status)) from None
    raise
"""


def rebase_gate_launcher(command: Sequence[str]) -> Sequence[str]:
    """Use the prepared checkout's gate in place of an installed gate."""
    program = parse_command_program(command, keep_path=True)
    if isinstance(program, OtherCommand):
        return command
    script, arguments = program
    if not {"--tests-only", "--affected", "--types-only"}.intersection(arguments):
        return command
    path = Path(script)
    if not path.is_absolute() or path.parts[-3:] != Path(GATE_SCRIPT).parts or path.resolve() != path:
        return command
    return (*command[:len(command) - len(arguments) - 1], GATE_SCRIPT, *arguments)


def is_type_gate(command: Sequence[str]) -> bool:
    return "--types-only" in command and command_program(command[gate_program_start(command):]) in GATE_SCRIPTS


def require_nightly_type_check() -> None:
    from scripts.production import nightly_run

    if not nightly_run.started_by_nightly(os.getpid()):
        raise CopyError(nightly_run.TYPE_CHECK_REFUSAL)


def is_test_gate(command: Sequence[str]) -> bool:
    """Check for a gate mode that runs tests: only these take the merge test mark (List 1670)."""
    program = parse_command_program(command)
    if isinstance(program, OtherCommand) or program[0] not in GATE_SCRIPTS:
        return False
    arguments = program[1]
    options = set(arguments)
    return (bool(options.intersection(("--tests-only", "--affected")))
            and not options.intersection(("--promote", "--promote-only", "--types-only", "-h", "--help"))
            and arguments[0] not in ("nightly-assigned", "nightly-check"))


def gate_command_source_check(command: Sequence[str], *,
                              numbered_copy: bool = False) -> Callable[[Path], None] | None:
    """Select the parser checkout for a gate script."""
    program = parse_command_program(command, keep_path=True)
    if isinstance(program, OtherCommand):
        return None
    script, arguments = program
    launcher = Path(script)
    if launcher.name not in GATE_SCRIPTS:
        return None
    relative = Path(GATE_SCRIPT)
    launcher_checkout = None
    if launcher.is_absolute():
        from scripts.lib.python_startup.sitecustomize import checkout_root

        root = checkout_root(str(launcher.parent))
        if not root or launcher.parent.resolve() / launcher.name != Path(root) / relative or not launcher.is_file():
            return None
        launcher_checkout = Path(root)
    elif launcher not in (relative, Path("{tree}") / relative):
        return None

    def check(source: Path) -> None:
        from scripts.build_queue import first_step

        parser_root = launcher_checkout if launcher_checkout is not None else source.resolve()
        path = parser_root / GATE_SCRIPT
        if path.resolve() != path:
            raise CopyError(f"Use the regular {GATE_SCRIPT} file in {parser_root}.")
        if launcher_checkout is None:
            expanded = [part.replace("{tree}", str(source)) for part in command] if numbered_copy else command
            if not first_step.canonical_gate_command(expanded, source):
                return
        if not path.is_file():
            return
        try:
            syntax = ast.parse(path.read_bytes(), filename=str(path))
        except SyntaxError:
            return
        if not any(isinstance(node, ast.FunctionDef) and node.name == "check_prepared_gate_source"
                   for node in syntax.body):
            return
        mode = "run" if numbered_copy else "gate-step"
        result = subprocess.run(
            [sys.executable, "-IB", "-c", GATE_CHECK_PROGRAM, str(GATE_CHECK_HELP), str(GATE_CHECK_REFUSED),
             str(parser_root), launcher.name, mode, *arguments],
            cwd=source, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        if result.returncode == GATE_CHECK_HELP:
            print(result.stdout, end="")
            raise SystemExit(0)
        if result.returncode == GATE_CHECK_REFUSED:
            _ = sys.stderr.write(result.stderr)
            raise SystemExit(1)
        if result.returncode:
            raise CopyError(result.stderr.rstrip() or f"Gate argument check exited with status {result.returncode}.")

    return check


@contextmanager
def _command_copy(
    owner: str, repo: str | Path, policy: SourcePolicy, command: Sequence[str], *,
    merge: MergePolicy, step: str = "", gate_targets: placement.GateTargets | None = None, place_unnamed_gate: bool = True,
    check_source: Callable[[Path], None] | None = None, replaces: tuple[admission_wire.NamedRun, ...] = (),
    prepare_code: Callable[[Path], None] | None = None,
    release_source: Callable[[Path], None] | None = None,
    hold_command: bool = False,
    no_handoff: bool = False,
    run_kind: placement.RunKind | None = None,
) -> Generator[AdmittedCommandCopy | DirectCommandCopy]:
    """Hold the copy and any first-step admission through the caller scope."""
    from scripts.build_queue import admission_client, admission_records, first_step, placement
    from scripts.build_queue.admission_protocol import NoParentReservation
    from scripts.build_targets.gate_targets import parent_reservation

    job = current_command_job(command)
    label = step or (job.step if isinstance(job, StepJob) else "")
    named = gate_targets is not None and bool(gate_targets.names)
    try:
        with ExitStack() as scope:
            if release_source is not None:
                source = Path(repo).expanduser().resolve()
                repo = scope.enter_context(requested_source(source, policy, merge, release=release_source,
                                                            prepare_code=prepare_code, validate=check_source))
                check_source = None
                policy = CommittedSource(commit_at(repo, "HEAD"))
                merge = NO_MERGE
            if (isinstance(job, StepJob)
                    and (named or isinstance(parent_reservation(tuple(command)), NoParentReservation))):
                source = Path(repo).expanduser().resolve()
                if release_source is None and (check_source is not None or named
                        or place_unnamed_gate and command_program(command) in GATE_SCRIPTS
                        or isinstance(verify_command(command), VerifyCommand)) and not (
                        check_source is None and frozen_at_head(source, policy, merge)):
                    source = scope.enter_context(requested_source(source, policy, merge, validate=check_source))
                    policy = CommittedSource(commit_at(source, "HEAD"))
                    merge = NO_MERGE
                admission = first_step.admitted_run(command, source, targets=gate_targets, place_unnamed_gate=place_unnamed_gate,
                                                    replaces=replaces, no_handoff=no_handoff,
                                                    run_kind=placement.STANDARD_RUN if run_kind is None else run_kind)
                if not isinstance(verify_command(command), VerifyCommand):
                    plan = admission_client.caller_step_plan()
                    if isinstance(plan, admission_records.NoStepPlan):
                        plan = admission_records.StepPlan(1, 1)
                    _ = scope.enter_context(admission_client.declared_step(plan))
                admitted = scope.enter_context(admission)
                tree = scope.enter_context(standing(owner, source, policy, merge=merge, step=label,
                                                    hold_command=hold_command))
                admitted.handoff(tree)
                yield AdmittedCommandCopy(tree, admitted)
            else:
                tree = scope.enter_context(standing(owner, repo, policy, merge=merge, step=label,
                                                    hold_command=hold_command))
                if check_source is not None:
                    check_source(tree)
                yield DirectCommandCopy(tree)
    except first_step.FirstStepRefused as error:
        failure = CopyError(str(error))
        failure.exit_code = error.exit_code
        raise failure from error


@contextmanager
def command_tree(owner: str, repo: str | Path, policy: SourcePolicy, command: Sequence[str], *,
                 merge: MergePolicy = NO_MERGE, step: str = "", gate_targets: placement.GateTargets | None = None) -> Generator[Path]:
    """Admit the command before preparing the copy. Hold the copy until the caller exits."""
    with _command_copy(owner, repo, policy, command, merge=merge, step=step, gate_targets=gate_targets,
                       place_unnamed_gate=False) as prepared:
        yield prepared.tree


def list_trees() -> None:
    from scripts.lib import build_folders
    from scripts.production.staff import copy_owner
    from scripts.mac_test import floor_claims

    staff_names = ListStaffNames()
    print("number\towner\trepository\thost\tpath\tsession\tcommit\tstate\tholder_pid\ttarget")
    number = 0
    host = host_name()
    held = {row.path: row for row in build_folders.held_folder_leases()}
    for path, form in sorted(build_folders.copy_folders(gates_root()), key=lambda entry: entry[0]):
        number += 1
        owner = held.pop(path, None)
        state = "busy" if isinstance(owner, build_folders.KnownFolderLease) else "unknown" if owner else "idle"
        if owner is None and build_folders.build_folder_state(path) == "kept":
            state = "kept"
        try:
            fields = build_folders.folder_lease_fields(path)
        except (OSError, ValueError):
            fields = {}
        target = path / "target"
        size = subprocess.run(["du", "-sh", str(target)], capture_output=True, text=True) if target.exists() else None
        disk = size.stdout.split()[0] if size is not None and size.returncode == 0 else "0"
        pid = owner.pid if isinstance(owner, build_folders.KnownFolderLease) else "-"
        print(f"{number}\t{form.unit}\t{form.repo}\t{host}\t{path}\t-\t{fields.get('commit', '')}\t{state}\t{pid}\t{disk}")
    for path in held:
        number += 1
        print(f"{number}\t-\t-\t{host}\t{path}\t-\t-\tunknown\t-\t-")
    registrations = sorted(remote_registrations(), key=lambda folder: (folder.host, folder.path))
    for mirror, lease in list_remote_leases(registrations, staff_names):
        if (isinstance(mirror, RemoteMirror) and mirror.host == "localhost"
                and not floor_claims.mirror_local_path(mirror.path).exists()):
            unregister_remote(mirror.host, mirror.path)
            continue
        number += 1
        owner = _owner_display_text(list_owner_name(copy_owner(mirror.owner), staff_names))
        if isinstance(lease, HeldMirrorLease):
            state = "held"
            pid = str(lease.pid)
            if isinstance(lease.holder, CurrentHolderName):
                session = lease.holder.name
            else:
                session = "not recorded" if isinstance(lease.holder, HolderNotRecorded) else "unavailable"
        else:
            state = "idle" if isinstance(lease, IdleMirrorLease) else "unavailable"
            pid = "-"
            session = "-"
        local_host = host if mirror.host == "localhost" else mirror.host
        print(f"{number}\t{owner}\t{mirror.repository.name}\t{local_host}\t{mirror.path}\t{session}\t-\t{state}\t{pid}\t-")


def workspace_repository(record: copy_record.Registered) -> str:
    """Read the repository identity saved when the workspace was registered."""
    identity = record.fields["repository_identity"]
    if not isinstance(identity, str):
        raise CopyError("workspace repository_identity must be a string")
    return identity


class WorkspaceScanPurpose(Enum):
    """Choose the checks for removal or session reporting."""

    REMOVE = auto()
    REPORT = auto()


def owned_workspaces(owner: str, scope: RepositoryScope = ALL_REPOSITORIES, *,
                     purpose: WorkspaceScanPurpose = WorkspaceScanPurpose.REMOVE) -> list[tuple[Path, copy_record.Registered]]:
    """Select registered workspaces for the owner."""
    from scripts.production.staff import copy_owner
    from scripts.lib import scratch

    root = copy_record.copies_root()
    paths = set(scratch.registered_copy_paths())
    paths.update(scratch.pending_copy_paths(root))
    held = scratch.holds()
    paths.update(Path(path) for path in held)
    found: list[tuple[Path, copy_record.Registered]] = []
    selected_owner = copy_owner(owner)
    for tree in sorted(paths):
        record = scratch.task_of(tree)
        if isinstance(record, copy_record.NotRegistered):
            hold = held.get(str(tree))
            if (copy_record.copy_folder(tree) != tree.resolve()
                    and (hold is None or hold["reason"] != LEGACY_WORKER_HOLD_REASON)):
                continue
            record = copy_record.UnreadableRecord(f"repair record {tree / copy_record.RECORD}: copy is not registered")
        if isinstance(record, copy_record.UnreadableRecord):
            if purpose is WorkspaceScanPurpose.REMOVE:
                raise CopyError(record.reason)
            print(f"copies: {' '.join(record.reason.splitlines())}", file=sys.stderr)
            continue
        if copy_owner(str(record.fields.get("owner_unit", ""))) != selected_owner:
            continue
        if isinstance(scope, SelectedRepository) and workspace_repository(record) != scope.name:
            continue
        found.append((tree, record))
    if purpose is WorkspaceScanPurpose.REPORT:
        return found
    selected = dict(found)
    ordered: list[tuple[Path, copy_record.Registered]] = []
    visited: set[Path] = set()
    visiting: set[Path] = set()

    def visit(tree: Path) -> None:
        if tree in visited:
            return
        if tree in visiting:
            raise CopyError(f"{tree}: borrowed objects form a cycle; repair the copy records")
        visiting.add(tree)
        for child, record in found:
            borrowed = record.fields.get("borrows_from")
            if isinstance(borrowed, str) and borrowed and Path(borrowed).resolve() == (tree / ".git").resolve():
                visit(child)
        visiting.remove(tree)
        visited.add(tree)
        ordered.append((tree, selected[tree]))

    for tree, _ in found:
        visit(tree)
    return ordered


@contextmanager
def workspace_removal_guard(tree: Path, record: copy_record.Registered, *,
                            run_lock: CrateRunRemovalLock = ACQUIRE_CRATE_RUN_LOCK) -> Generator[Callable[[], None]]:
    """Use the caller's run lock or acquire it before the copy lock."""
    if "crate_run" not in record.fields:
        yield lambda: None
        return
    link = record.fields["crate_run"]
    if not isinstance(link, str) or not Path(link).is_absolute():
        raise CopyError(f"{tree}: repair crate run link in {tree / copy_record.RECORD}")
    path = Path(link)
    stage_summary = ""

    def validate() -> None:
        nonlocal stage_summary
        try:
            value = cast(object, json.loads(path.read_text()))
            if not isinstance(value, dict):
                raise ValueError("expected a manifest object")
            manifest = cast(dict[str, object], value)
            crates = manifest.get("crates")
            if (manifest.get("version") != 2 or manifest.get("canonical") != record.fields.get("source_path")
                    or manifest.get("base") != record.fields.get("source_commit")
                    or not isinstance(crates, dict) or not crates):
                raise ValueError("manifest authority differs or crate records are missing")
            stages: list[str] = []
            matched = False
            terminal = False
            for package, item in cast(dict[str, object], crates).items():
                if not isinstance(item, dict):
                    raise ValueError("invalid crate record")
                fields = cast(dict[str, object], item)
                checkout, stage = fields.get("checkout"), fields.get("stage")
                if not isinstance(checkout, str) or not isinstance(stage, str):
                    raise ValueError("crate checkout or stage is missing")
                if Path(checkout).resolve() == tree.resolve():
                    matched = True
                    terminal = stage in ("integrated", "abandoned")
                stages.append(f"{package}={stage}")
            if not matched:
                raise ValueError("manifest does not own this copy")
            stage_summary = ", ".join(stages)
            if not terminal:
                raise CopyError(f"{tree}: crate run {path}: owning crate is not terminal; stages: {stage_summary}")
        except (OSError, UnicodeError, ValueError) as error:
            raise CopyError(f"{tree}: repair crate run {path}: {error}") from error

    lock_path = path.parent / "run.lock"
    if isinstance(run_lock, HeldCrateRunLock) and run_lock.path == lock_path:
        yield validate
        return
    try:
        with file_lock.exclusive(lock_path, wait=False) as state:
            if state is file_lock.LockResult.BUSY:
                pid = file_lock.lock_holder(str(path.parent / "run.lock"))
                busy = BusyCopy(tree, KnownHolder(pid) if pid is not None else None)
                try:
                    validate()
                except CopyError as error:
                    raise CopyError(f"{busy}; {error}") from error
                raise CopyError(f"{busy}; crate run {path}; stages: {stage_summary}")
            yield validate
    except OSError as error:
        raise CopyError(f"{tree}: repair crate run {path}: {error}") from error


class RemoteMirrorKept(CopyError):
    """A remote mirror needs another cleanup attempt before retirement."""


@contextmanager
def hold_retirement_mirror_leases(owner: str) -> Generator[frozenset[RemoteMirror]]:
    """Reserve the owner's mirrors before retirement changes staff or sessions."""
    with ExitStack() as locks:
        try:
            mirrors = frozenset(owned_remote_mirrors(owner))
            for mirror in sorted(mirrors, key=remote_record_path):
                _ = locks.enter_context(remote_lease(mirror))
            for mirror in sorted(mirrors, key=remote_record_path):
                request_mirror_removal(mirror, mode=MirrorRemovalMode.CHECK)
        except RemoteHostUnreachable:
            raise
        except (CopyError, OSError, subprocess.SubprocessError) as error:
            raise RemoteMirrorKept(str(error)) from error
        token = _retirement_mirror_leases.set(mirrors)
        try:
            yield mirrors
        finally:
            _retirement_mirror_leases.reset(token)


def remove_trees(owner: str, repo: RepositoryScope = ALL_REPOSITORIES, *,
                 retirement: staff.RetiredCopyCleanupRequest | OrdinaryCopyRemoval = ORDINARY_COPY_REMOVAL,
                 on_selected: Callable[[str], None] | None = None) -> None:
    """Remove an owner's idle trees within the selected repository scope."""
    from scripts.build_queue.admission_records import OWNER
    from scripts.lib import git_rescue, scratch

    scope = repository_scope(repo)
    workspaces = owned_workspaces(owner, scope)
    failures: list[str] = []
    failure_type: type[CopyError] = CopyError
    local_clones: set[Path] = set()
    if isinstance(retirement, OrdinaryCopyRemoval) and OWNER.fullmatch(owner):
        try:
            local_clones.update(owner_clone_paths(owner, include_removals=True))
        except OSError as error:
            failures.append(str(error))
    try:
        owned_mirrors = owned_remote_mirrors(owner, scope)
    except CopyError as error:
        failures.append(str(error))
        failure_type = RemoteMirrorKept
        owned_mirrors = []
    local_hosts = {"localhost", host_name()} if local_clones else set[str]()
    local_clones.difference_update(Path(mirror.path) for mirror in owned_mirrors if mirror.host in local_hosts)
    with ExitStack() as locks:
        mirrors: list[RemoteMirror] = []
        for mirror in owned_mirrors:
            if on_selected is not None:
                on_selected(f"{mirror.host}:{mirror.path}")
            try:
                if mirror not in _retirement_mirror_leases.get():
                    _ = locks.enter_context(remote_lease(mirror))
                with suppress(FileNotFoundError):
                    if read_remote_registration(remote_record_path(mirror)) == mirror:
                        mirrors.append(mirror)
            except (CopyError, OSError) as error:
                failures.append(str(error))
                failure_type = RemoteMirrorKept
        unreachable_hosts: set[str] = set()
        for mirror in mirrors:
            try:
                if mirror.host not in unreachable_hosts:
                    try:
                        if isinstance(retirement, OrdinaryCopyRemoval):
                            remove_remote_mirror(mirror)
                        else:
                            remove_remote_mirror(mirror, retirement=retirement)
                        if on_selected is not None:
                            print(f"removed {mirror.host}:{mirror.path}")
                        continue
                    except RemoteHostUnreachable:
                        unreachable_hosts.add(mirror.host)
                if isinstance(retirement, OrdinaryCopyRemoval):
                    defer_remote_removal(mirror)
                else:
                    defer_remote_removal(mirror, retirement=retirement)
                    failures.append(f"{mirror.host}:{mirror.path}: mirror removal is deferred")
                    failure_type = RemoteMirrorKept
            except (CopyError, OSError, subprocess.SubprocessError) as error:
                failures.append(str(error))
                failure_type = RemoteMirrorKept
        for tree in sorted(local_clones):
            try:
                remove_unregistered_clone(tree, owner, scope, on_selected=on_selected)
            except (CopyError, OSError, ValueError, scratch.ScratchError, subprocess.SubprocessError) as error:
                failures.append(" ".join(str(error).splitlines()))
                failure_type = RemoteMirrorKept
        for tree, record in workspaces:
            if tree in local_clones:
                continue
            if on_selected is not None:
                on_selected(str(tree))
            try:
                with workspace_removal_guard(tree, record) as validate:
                    def rescue_selected() -> None:
                        validate()
                    if not scratch.end_selected_copy(tree, record, time.time(), validate=rescue_selected):
                        with scratch.judgment_lock(tree) as idle:
                            if not idle:
                                raise BusyCopy(tree)
                        reason = scratch.unsaved_work(tree) or str(scratch.lifetime(tree))
                        raise CopyError(f"{tree}: kept: {reason}")
                _ = scratch.release(tree)
                print(f"removed {tree}")
            except (CopyError, OSError, scratch.ScratchError, git_rescue.RescueError) as error:
                failures.append(str(error))
    if failures:
        raise failure_type("\n".join(failures))


class NotShowrunner(Enum):
    """The caller holds no right over the folders of gone units."""

    CALLER = "the caller is not a showrunner"


@dataclass(frozen=True)
class CopyRemover:
    """The caller's staff name, its unit names, and the names reserved from gone-unit removal."""

    name: str
    units: frozenset[str]
    held: frozenset[str] | NotShowrunner = NotShowrunner.CALLER

    def may_remove(self, fields: Mapping[str, object]) -> bool:
        """Use the lease unit's current or former name and the recorded showrunner."""
        unit = fields.get("unit")
        # The lease keeps the showrunner name it had when the copy was made.
        if self.name in (unit, fields.get("showrunner")) or unit in self.units:
            return True
        name = unit if isinstance(unit, str) else ""
        return not isinstance(self.held, NotShowrunner) and name.casefold() not in self.held


def _holds_active_copy_names(row: StaffRow) -> bool:
    from scripts.production import staff

    return not row.awaits_legacy_removal and not isinstance(row.worktree, staff.RemovedWorktree)


def gone_unit_refusal(rows: Iterable[StaffRow], caller: StaffRow | None, unit: str) -> str:
    """Say why the caller may not act for `unit` as the showrunner of a gone unit; empty when it may.

    No active staff row may name the unit. The caller is a showrunner, and the one removed row of the unit,
    when it has one, reports to the caller.
    """
    folded_unit = unit.casefold()
    named: list[StaffRow] = []
    for row in rows:
        if _holds_active_copy_names(row):
            if any(name.casefold() == folded_unit for name in row.current_and_former_names):
                return f"an active staff row names {unit}"
        elif row.kind == "unit" and row.name.casefold() == folded_unit:
            named.append(row)
    if caller is None or caller.kind != "showrunner":
        return NotShowrunner.CALLER.value
    if named and (len(named) != 1 or not named[0].reports_to(caller.id)):
        return f"the caller is not the showrunner of {unit}"
    return ""


def caller_copy_owner() -> CopyRemover:
    """Read the staff name of the caller's unit, or of the showrunner that the caller is, and its units."""
    from scripts.production import staff

    try:
        rows = staff.local_snapshot()
    except staff.StaffUnreadable as error:
        raise CopyError(f"calling session has no readable staff row: {error}".replace("\n", " ")) from error
    identity = staff.caller_identity()
    caller = rows.by_member_reference(identity)
    member = rows.owner_of(identity)
    if caller is None or member is None:
        raise CopyError("calling session has no staff row or unit owner")
    active_rows = tuple(row for row in rows.rows if _holds_active_copy_names(row))
    active_owners: dict[str, set[staff.StaffId]] = {}
    for row in active_rows:
        for name in row.current_and_former_names:
            active_owners.setdefault(name.casefold(), set()).add(row.id)
    held: frozenset[str] | NotShowrunner = NotShowrunner.CALLER
    if member.kind == "showrunner":
        retired_names = (row.name.casefold() for row in rows.rows if row.kind == "unit"
                         and isinstance(row.worktree, staff.RemovedWorktree)
                         and row.name.casefold() not in active_owners
                         and gone_unit_refusal(rows.rows, member, row.name))
        held = frozenset(active_owners).union(retired_names)
    former_names = frozenset(name for row in active_rows
                             if row.id == member.id or (member.kind != "unit" and row.id == caller.id)
                             or (member.kind == "showrunner" and row.reports_to(member.id))
                             for name in row.former_names
                             if active_owners[name.casefold()] == {row.id})
    if member.kind == "unit":
        return CopyRemover(member.name, former_names, NotShowrunner.CALLER)
    units = frozenset(row.name for row in rows.rows if row.kind == "unit" and row.reports_to(member.id))
    return CopyRemover(member.name, units.union(former_names), held)


def require_gone_unit_showrunner(parent: build_folders.BuildUnitParent) -> str:
    """Return the staff name of the showrunner allowed to remove the locks."""
    from scripts.production import staff

    prefix = f"kept {parent.path}: "
    try:
        record = staff.snapshot()
    except (OSError, UnicodeError, conf.Unusable, staff.StaffRefused, staff.StaffNotFound) as error:
        raise CopyError(prefix + f"cannot read staff: {error}") from error
    caller = record.by_member_reference(staff.caller_identity())
    refusal = gone_unit_refusal(record.rows, caller, parent.unit)
    if refusal or caller is None:
        raise CopyError(prefix + (refusal or NotShowrunner.CALLER.value))
    return caller.name


def record_unit_lock_removal(path: Path, caller: str) -> None:
    """Sync the caller record before removal of one lock file."""
    from scripts.buildlog import record, store

    host = store.host_name()
    at = time.time()
    try:
        store.append_line(store.host_file(host, at), {
            "kind": "unit_lock_removal", "v": record.RECORD_VERSION,
            "id": f"{host}-{time.time_ns()}", "host": host, "at": store.utc_iso(at),
            "path": str(path), "caller": caller,
        })
    except OSError as error:
        raise CopyError(f"kept {path}: could not sync the build log record: {error}") from error


class _FinishedOutput(Protocol):
    def remove_finished_output(self, path: Path, *, parent: build_folders.AuthorizedRemovalParent,
                               ) -> removal_guard.Removed | removal_guard.Kept: ...

    def check_numbered_checkout(self, path: Path, location: Path, on_kept: Callable[[Path, object], None], *,
                                delete_started: bool, not_needed: Collection[str],
                                on_commit: Callable[[checkout_safety.OwnCommit], None]) -> object: ...


def _finished_output(need: str) -> _FinishedOutput:
    """Load the host's finished output module. The Hana guest runs numbered copies without it."""
    from scripts.lib import build_copies

    module_name = "scripts.lib.finished_output"
    try:
        return cast(_FinishedOutput, cast(object, import_module(module_name)))
    except ModuleNotFoundError as error:
        if error.name != module_name:
            raise
        raise build_copies.BuildFolderInUse(f"the folder exists; the {need} is unavailable") from error


def _checkout_check(path: Path, not_needed: Collection[str] = ()) -> build_copies.CheckoutCheck:
    """Give the checkout check of the disk cleanup for one numbered copy.

    The check prints each commit from HEAD, the reflog or their ancestors that still keeps the copy.
    The owner can discard the commits in not_needed.
    """
    def keep_without_notice(_path: Path, _reason: object) -> None:
        """The command prints the reason itself."""

    def print_commit(commit: checkout_safety.OwnCommit) -> None:
        print(f"only in {path}: {commit.commit} {commit.date} {commit.subject}")

    def check(location: Path, /, *, delete_started: bool) -> None:
        _ = _finished_output("checkout check").check_numbered_checkout(path, location, keep_without_notice,
                                                                       delete_started=delete_started,
                                                                       not_needed=not_needed, on_commit=print_commit)

    return check


def _kept_reason(path: Path, error: object) -> str:
    """Give the reason with the path only one time."""
    return str(error).removeprefix(f"{path}: ")


def remove_numbered_copy(path: Path, *, not_needed: Collection[str] = ()) -> None:
    """Remove an owned copy, leftover folder pair or test run folder.

    not_needed lists the full hashes of commits that the owner discards. It can include HEAD outside origin/main.
    """
    from scripts.lib import build_copies, build_folders, removal_guard

    for commit in sorted(not_needed):
        if not FULL_COMMIT.fullmatch(commit):
            raise CopyError(f"--not-needed: {commit!r} is not a full commit hash")

    pair = build_folders.leftover_pair(path)
    if isinstance(pair, build_folders.BuildUnitParent) and not os.path.lexists(path):
        try:
            removed_locks = build_folders.remove_gone_unit_locks(
                pair, require_authority=lambda: require_gone_unit_showrunner(pair),
                record_removal=record_unit_lock_removal,
            )
        except (OSError, ValueError) as error:
            raise CopyError(f"kept {path}: {_kept_reason(path, error)}") from error
        if removed_locks:
            print(f"removed {path}: locks of a gone unit")
        return
    if pair is None and not isinstance(build_folders.parse_form(path), build_folders.BuildCopy):
        raise CopyError(f"{path}: expected a numbered copy, a named folder pair, a test run folder or its copy parent")

    def require_owner(fields: dict[str, object]) -> None:
        if not caller_copy_owner().may_remove(fields):
            raise CopyError(f"{path}: the copy belongs to unit {fields.get('unit')!r}, not to the caller")

    try:
        with build_folders.authorized_removal_parent(path) as parent:
            if pair is None:
                removed = build_copies.remove_numbered_copy(path, parent=parent, require_owner=require_owner,
                                                            check_checkout=_checkout_check(path, not_needed))
            else:
                fields = build_folders.leftover_lease_fields(path, parent=parent)
                if fields.get("unit") not in (None, "", pair.unit):
                    raise CopyError(f"{path}: the lease names unit {fields.get('unit')!r}, but the path names {pair.unit!r}")
                require_owner({**fields, "unit": pair.unit})
                removed = build_copies.remove_leftover(pair, parent=parent) if not (
                    isinstance(pair, build_folders.NamedFolderPair) and parent.contains(path.name)) else None
            if removed is None:
                remover = _finished_output("finished output remover")
                parent.check_current(path)
                result = remover.remove_finished_output(path, parent=parent)
                if isinstance(result, removal_guard.Kept):
                    raise build_copies.BuildFolderInUse(result.reason)
                description = "finished worktree output"
                removed = build_copies.CopyRemoval(f"{description}. {result.detail}" if result.detail else description)
    except (build_copies.BuildFolderInUse, build_copies.CopyGitFailure, OSError, ValueError,
            subprocess.SubprocessError) as error:
        raise CopyError(f"kept {path}: {_kept_reason(path, error)}") from error
    if isinstance(removed, build_folders.TestRunsParentPrune):
        print(f"kept {path}: {removed.value}")
        return
    if isinstance(removed, build_folders.PrunedTestRunsParents):
        print("pruned " + ", ".join(map(str, removed.paths)))
        return
    pruned = ", ".join(map(str, removed.pruned))
    suffix = f". Pruned {pruned}" if pruned else ""
    print(f"removed {path}: {removed.description}{suffix}")


REMOTE_MIRROR_PROBE_TIMEOUT_S = 5


_retirement_mirror_leases: ContextVar[frozenset[RemoteMirror]] = ContextVar("retirement_mirror_leases", default=frozenset())


@dataclass(frozen=True)
class CurrentHolderName:
    name: str


@dataclass(frozen=True)
class HolderNameUnavailable:
    """The recorded live holder has no available current staff name."""


MirrorHolderName = CurrentHolderName | HolderNameUnavailable | HolderNotRecorded


@dataclass(frozen=True)
class HeldMirrorLease:
    pid: int
    holder: MirrorHolderName


@dataclass(frozen=True)
class IdleMirrorLease:
    """The readable lock table has no lease for this mirror."""


@dataclass(frozen=True)
class UnavailableMirrorLease:
    """The list cannot read the mirror's lease evidence."""


MirrorLeaseState = HeldMirrorLease | IdleMirrorLease | UnavailableMirrorLease


def _list_holder_name(mirror: RemoteFolderRegistration, pid: int, staff_names: ListStaffNames) -> MirrorHolderName:
    session = registered_lease_session(mirror, pid)
    if isinstance(session, HolderNotRecorded):
        return session
    names = staff_names.read()
    if isinstance(names, UnavailableStaffNames):
        return HolderNameUnavailable()
    row = names.snapshot.by_current_session(session)
    return CurrentHolderName(row.name) if row is not None else HolderNameUnavailable()


def list_remote_leases(mirrors: Sequence[RemoteFolderRegistration],
                       staff_names: ListStaffNames) -> list[tuple[RemoteFolderRegistration, MirrorLeaseState]]:
    """Read the lock table for all registered folders and preserve each held, idle, or unavailable state."""
    if not mirrors:
        return []
    devices: list[str | MirrorLeaseState] = []
    for mirror in mirrors:
        try:
            devices.append(file_lock.device_key(remote_lease_path(mirror)))
        except FileNotFoundError:
            devices.append(IdleMirrorLease())
        except OSError:
            devices.append(UnavailableMirrorLease())
    try:
        held = file_lock.held_flock_pids([device for device in devices if isinstance(device, str)])
    except OSError:
        return [(mirror, UnavailableMirrorLease()) for mirror in mirrors]
    leases: list[tuple[RemoteFolderRegistration, MirrorLeaseState]] = []
    for mirror, device in zip(mirrors, devices, strict=True):
        if not isinstance(device, str):
            state = device
        elif (pid := held.get(device)) is None:
            state = IdleMirrorLease()
        else:
            state = HeldMirrorLease(pid, _list_holder_name(mirror, pid, staff_names))
        leases.append((mirror, state))
    return leases


def record_remote_holder(mirror: RemoteFolderRegistration) -> None:
    """Publish ownership while the caller holds the folder lease."""
    from scripts.build_queue.admission_records import CopyAdmissionRefused, checked_owner, copy_owner_admission

    _ = checked_owner(mirror.owner)
    _ = repository_scope(mirror.repository)
    pid = os.getpid()
    fields: dict[str, object] = {
        "kind": "remote-fixed-folder" if isinstance(mirror, RemoteFixedFolder) else "remote-mirror",
        "owner": mirror.owner, "repo": mirror.repository.name,
        "host": mirror.host, "path": mirror.path, "session": mirror.session,
        "holder_pid": pid, "last_use": time.time(),
    }
    fields.update(remote_holder_process_fields(pid))
    if isinstance(mirror, RemoteMirror) and mirror.task:
        fields["task"] = mirror.task
    registry = remote_copy_records.remote_registry()
    registry.mkdir(parents=True, exist_ok=True)
    try:
        with copy_owner_admission(mirror.owner):
            with file_lock.exclusive(registry / "records.lock"):
                write_text_atomic(remote_record_path(mirror), json.dumps(fields) + "\n")
    except CopyAdmissionRefused as refusal:
        raise CopyAdmissionRefused(f"{mirror.host}:{mirror.path}: {refusal}") from refusal


def register_remote(mirror: RemoteMirror) -> None:
    """Record a mirror owner and retry deferred removals on the host."""
    record_remote_holder(mirror)
    remove_deferred_mirrors(mirror.host)


def defer_remote_removal(mirror: RemoteMirror, *,
                         retirement: staff.RetiredCopyCleanupRequest | OrdinaryCopyRemoval = ORDINARY_COPY_REMOVAL) -> None:
    """Keep the removal request for a later attempt."""
    with file_lock.exclusive(remote_copy_records.remote_registry() / "records.lock"):
        path = remote_record_path(mirror)
        fields = cast(dict[str, object], json.loads(path.read_text()))
        fields["removal"] = RemoteRemoval.DEFERRED.value
        if not isinstance(retirement, OrdinaryCopyRemoval):
            fields["retirement_cleanup"] = {"token": retirement.token, "machine": retirement.machine}
        write_text_atomic(path, json.dumps(fields) + "\n")
    if isinstance(retirement, OrdinaryCopyRemoval):
        print(f"{mirror.host}:{mirror.path}: removal deferred; removal runs at the next use of the host")


def remove_deferred_mirrors(host: str) -> None:
    """Retry local removal requests after a successful use of the host."""
    for path in sorted(remote_copy_records.remote_registry().glob("*.json")):
        try:
            try:
                mirror = read_remote_registration(path)
            except FileNotFoundError:
                continue
            if not isinstance(mirror, RemoteMirror) or mirror.host != host or mirror.removal is not RemoteRemoval.DEFERRED:
                continue
            with remote_lease(mirror):
                try:
                    current = read_remote_registration(path)
                except FileNotFoundError:
                    continue
                if (isinstance(current, RemoteMirror) and current.removal is RemoteRemoval.DEFERRED
                        and isinstance(current.retirement, OrdinaryCopyRemoval)):
                    remove_remote_mirror(current)
        except (CopyError, OSError, subprocess.SubprocessError) as error:
            print(f"anomaly: deferred mirror removal: {' '.join(str(error).split())}", file=sys.stderr)


def unregister_remote(host: str, path: str) -> None:
    """Remove the registry record after confirmed mirror cleanup."""
    registry = remote_copy_records.remote_registry()
    with ExitStack() as locks:
        try:
            _ = locks.enter_context(file_lock.exclusive(registry / "records.lock"))
        except FileNotFoundError:
            try:
                _ = registry.lstat()
            except FileNotFoundError:
                return
            raise
        key = remote_key(host, path)
        (registry / (key + ".json")).unlink(missing_ok=True)


def owned_remote_mirrors(owner: str, scope: RepositoryScope = ALL_REPOSITORIES) -> list[RemoteMirror]:
    from scripts.production.staff import copy_owner

    if not owner:
        return []
    selected_owner = copy_owner(owner)
    return [mirror for mirror in remote_mirrors(scope) if copy_owner(mirror.owner) == selected_owner]


def clone_owner_prefix(owner: str) -> str:
    """Select a caller's old clones, which have the owner in the name."""
    return f"clone-{owner}."


def read_regular_metadata(path: Path) -> str:
    """Read a regular file without following links or blocking on a replaced file."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"{path}: expected a regular file")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError(f"{path}: file changed during the read")
        return stream.read()


def clone_lease_fields(checkout: Path) -> dict[str, object]:
    from scripts.lib import build_folders

    root = build_folders.build_root()
    canonical = root.resolve()
    if checkout != canonical and checkout.is_relative_to(canonical):
        return build_folders.folder_lease_fields(root / checkout.relative_to(canonical))
    # The status reader only accepts paths under the build root. Task clones can use scratch.
    raw = cast(object, json.loads(read_regular_metadata(build_folders.lease_path(checkout))))
    if not isinstance(raw, dict):
        raise ValueError(f"{checkout}: invalid folder lease")
    return cast(dict[str, object], raw)


def record_clone_setup_lease(path: Path, *, released: bool = False) -> None:
    """Record the maker identity until setup releases the folder lease."""
    from scripts.lib import build_folders

    fields = clone_lease_fields(path.resolve())
    if released:
        fields["released"] = True
    else:
        started = process_start.process_start(os.getpid())
        if not isinstance(started, process_start.Started):
            return
        fields["process_start"] = started.start
    write_text_atomic(build_folders.lease_path(path), json.dumps(fields) + "\n")


DARWIN_CLONE_START = re.compile(
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +"
    + r"([1-9]|[12][0-9]|3[01]) ([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9]) ([0-9]{4})")
DARWIN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DARWIN_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def clone_process_identity(value: str, *, linux: bool) -> str:
    """Return a comparable process start, or reject invalid evidence."""
    if linux and re.fullmatch(r"[0-9]+", value):
        return value.lstrip("0") or "0"
    if not linux and (match := DARWIN_CLONE_START.fullmatch(value)):
        weekday, month, day, hour, minute, second, year = match.groups()
        month_number = next(number for number, name in enumerate(DARWIN_MONTHS, 1) if name == month)
        date = datetime(int(year), month_number, int(day), int(hour), int(minute), int(second))
        if DARWIN_WEEKDAYS[date.weekday()] == weekday:
            return date.isoformat()
    raise ValueError("invalid clone holder start")


def mac_clone_processes() -> dict[int, process_start.Started | process_start.Zombie]:
    """Read start identities for the clone holders in one Mac process request."""
    try:
        result = subprocess.run(["ps", "-axo", "pid=,lstart=,stat="], capture_output=True, text=True,
                                check=True, timeout=REMOTE_MIRROR_PROBE_TIMEOUT_S,
                                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return {}
    found: dict[int, process_start.Started | process_start.Zombie] = {}
    for line in result.stdout.splitlines():
        if (match := re.fullmatch(r"\s*([0-9]+)\s+(.+)\s+([A-Za-z][A-Za-z0-9+<>-]*)\s*", line)):
            pid, identity, status = match.groups()
            identity = identity.strip()
            if DARWIN_CLONE_START.fullmatch(identity):
                found[int(pid)] = process_start.Zombie(identity) if status.startswith("Z") else process_start.Started(identity)
    return found


def owner_clone_paths(owner: str, *, include_removals: bool = False) -> Iterator[Path]:
    """List the selected owner's clones: by task record in the unit folders, and by name prefix for older clones."""
    from scripts.build_queue.admission_records import OWNER, checked_owner
    from scripts.production.staff import RoleCopyOwner, copy_owner
    from scripts.lib import scratch, session_folder
    from scripts.mac_test import floor_claims

    selected = copy_owner(checked_owner(owner))
    build = copy_record.build_root()
    directories = [copy_record.root(), build]
    if (root := session_folder.session_root()) is not None:
        sessions = [directory for directory in root.iterdir() if directory.is_dir() and not directory.is_symlink()]
        directories.extend((*sessions, *map(session_folder.temp_folder, sessions)))
    suffix = floor_claims.MIRROR_REMOVAL_SUFFIX
    for directory in directories:
        pattern = clone_owner_prefix(selected.name) + "*" if isinstance(selected, RoleCopyOwner) else "clone-*.*"
        paths = {path for path in directory.glob(pattern) if path.is_dir() or path.is_symlink()}
        if include_removals:
            paths.update(path.with_name(path.name[1:-len(suffix)])
                         for path in directory.glob("." + pattern + suffix))
        for path in paths:
            if directory == build and not (copy_record.is_build_clone(path)
                                           or include_removals and scratch.pending_build_clone(path)):
                continue
            saved, _, _ = path.name.removeprefix("clone-").partition(".")
            if OWNER.fullmatch(saved) and copy_owner(saved) == selected:
                yield path
    for path, saved in unit_clone_owners(include_removals=include_removals):
        if OWNER.fullmatch(saved) and copy_owner(saved) == selected:
            yield path


def unit_clone_owners(*, include_removals: bool) -> Iterator[tuple[Path, str]]:
    """Read the recorded owner of each task clone in a unit folder. A renamed unit keeps its clones."""
    from scripts.lib import build_folders, scratch
    from scripts.mac_test import floor_claims

    suffix = floor_claims.MIRROR_REMOVAL_SUFFIX
    for unit in build_folders.copy_unit_folders(copy_record.build_root(),
                                                exclude_root_child=build_folders.copy_exclusions()):
        if not isinstance(unit, Path):
            continue
        paths = {path for path in unit.glob("*") if path.is_dir()}
        if include_removals:
            paths.update(path.with_name(path.name[1:-len(suffix)]) for path in unit.glob(".*" + suffix))
        for path in paths:
            record = copy_record.build_clone_record(path)
            if include_removals and isinstance(record, copy_record.NotRegistered) and scratch.pending_build_clone(path):
                pending = scratch.checked_removal(path)
                record = pending if isinstance(pending, copy_record.Registered) else record
            if isinstance(record, copy_record.Registered) and isinstance(owner := record.fields.get("clone_owner"), str):
                yield path, owner


def local_clone_registration(path: Path, owner: str) -> RemoteMirror:
    """Require the task record, mirror marker and any registry record to agree."""
    from scripts.production.staff import copy_owner
    from scripts.mac_test import floor_claims

    checkout = path.resolve(strict=True)
    task = copy_record.read_record(checkout / copy_record.RECORD)
    if (not isinstance(task, copy_record.Registered) or task.fields.get("test_hana_clone") is not True
            or task.fields.get("clone_path") != str(checkout)):
        raise ValueError("not a recorded clone of this owner")
    task_owner = task.fields.get("clone_owner")
    selected_owner = copy_owner(owner)
    if not isinstance(task_owner, str) or copy_owner(task_owner) != selected_owner:
        raise ValueError("not a recorded clone of this owner")
    repository, session = task.fields.get("clone_repository"), task.fields.get("clone_session")
    if not isinstance(repository, str) or not isinstance(session, str):
        raise ValueError("incomplete clone registration")
    identity = RemoteMirror(task_owner, SelectedRepository(repository), "localhost", str(path), session)
    _ = repository_scope(identity.repository)
    marker = cast(object, json.loads(read_regular_metadata(checkout / floor_claims.MIRROR_RECORD)))
    if not isinstance(marker, dict):
        raise ValueError("invalid clone marker")
    fields = cast(dict[str, object], marker)
    marker_owner = fields.get("owner")
    if (not isinstance(marker_owner, str) or copy_owner(marker_owner) != selected_owner
            or (fields.get("kind"), fields.get("repo"), fields.get("session")) != ("remote-mirror", repository, session)):
        raise ValueError("clone marker differs from the task record")
    try:
        registration = decode_remote_mirror(read_regular_metadata(remote_record_path(identity)))
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        pass
    else:
        if (copy_owner(registration.owner) != selected_owner
                or (registration.repository, registration.host, registration.path, registration.session)
                != (identity.repository, identity.host, identity.path, identity.session)):
            raise ValueError("clone registry identity changed")
    return identity


def refuse_dead_clones(owner: str, source: Path) -> None:
    """Require removal only when the selected owner's folder lease proves the holder ended."""
    from scripts.lib import build_folders
    from scripts.production.staff import copy_owner

    try:
        paths = list(owner_clone_paths(owner))
        protected = (Path.home().resolve(), Path.cwd().resolve(), source.resolve())
    except (OSError, RuntimeError, ValueError, CopyError):
        return
    linux = os.uname().sysname == "Linux"
    mac_processes: dict[int, process_start.Started | process_start.Zombie] = {}
    read_mac_processes = False
    dead: list[RemoteMirror] = []
    selected_owner = copy_owner(owner)
    for path in sorted(paths):
        try:
            if not stat.S_ISDIR(path.lstat().st_mode):
                continue
            checkout = path.resolve(strict=True)
            if any(folder.is_relative_to(checkout) for folder in protected):
                continue
            with build_folders.folder_removal_lease(checkout, wait=False) as lease:
                if not isinstance(lease, build_folders.HeldFolderRemovalLease):
                    continue
                mirror = local_clone_registration(path, owner)
                fields = clone_lease_fields(checkout)
                pid, start, timestamp = fields.get("pid"), fields.get("process_start"), fields.get("start_time")
                lease_owner = fields.get("unit")
                if (not isinstance(lease_owner, str) or copy_owner(lease_owner) != selected_owner
                        or fields.get("released", False) is not False
                        or type(pid) is not int or pid <= 0 or not isinstance(timestamp, str)
                        or datetime.fromisoformat(timestamp).tzinfo is None):
                    continue
                if "process_start" in fields and not isinstance(start, str):
                    continue
                saved_start = clone_process_identity(start, linux=linux) if isinstance(start, str) else ""
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    dead.append(mirror)
                    continue
                if linux:
                    current = process_start.proc_table_start(pid, Path("/proc"))
                else:
                    if not read_mac_processes:
                        mac_processes = mac_clone_processes()
                        read_mac_processes = True
                    current = mac_processes.get(pid, process_start.Gone())
                if (isinstance(current, process_start.Zombie)
                        or isinstance(current, process_start.Started) and saved_start
                        and clone_process_identity(current.start, linux=linux) != saved_start):
                    dead.append(mirror)
        except (OSError, ValueError, RuntimeError, OverflowError, CopyError):
            continue
    if dead:
        commands = [remote_copies_command("mirror-remove", mirror, "--host", "localhost") for mirror in dead]
        raise CopyError("\n".join(["The holder ended for these clones.", *(mirror.path for mirror in dead),
                                   "Run one removal command per path.", *commands]))


class BusyRemoteMirror(CopyError):
    """A live run holds this remote mirror."""


class BusyRemoteHost(BusyRemoteMirror):
    """An operation holds the lease for the host's mirrors."""


@contextmanager
def remote_host_lease(host: str, *, exclusive: bool) -> Generator[None]:
    """Use a shared lease for one mirror and an exclusive lease for all mirrors."""
    registry = remote_copy_records.remote_registry()
    registry.mkdir(parents=True, exist_ok=True)
    lock_path = registry / (remote_key(host, "") + ".host-lease")
    with lock_path.open("a", encoding="utf-8") as lock:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(lock.fileno(), operation | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BusyRemoteHost(f"{host}: a mirror lease is busy") from error
        yield


@contextmanager
def remote_lease(mirror: RemoteFolderRegistration) -> Generator[None]:
    """Take the folder lease before admission, claims and record locks."""
    path = remote_lease_path(mirror)
    with _remote_mirror_lock(mirror.host, path) as state:
        if state is file_lock.LockResult.BUSY:
            raise BusyRemoteMirror(f"{mirror.host}:{mirror.path}: busy; {_remote_lease_holder(path)}")
        token = active_remote_leases.set((*active_remote_leases.get(), (path, mirror.session)))
        try:
            yield
        finally:
            active_remote_leases.reset(token)


def _remote_lease_holder(path: Path) -> str:
    """Find the session of the process that holds the lock."""
    for held_path, session in active_remote_leases.get():
        if path == held_path and session and session.isprintable():
            return f"held by session {session}"
    pid = file_lock.lock_holder(str(path))
    if pid is None:
        return "holder unavailable"

    from scripts.build_hold import owning_session
    from scripts.herdr import pane_reader

    try:
        environment = pane_reader.process_environment(pid)
    except OSError:
        environment = {}
    owner = owning_session.owning_session(environment)
    session = owner.session_id if isinstance(owner, owning_session.OwningSession) else environment.get("CODEX_THREAD_ID", "")
    if file_lock.lock_holder(str(path)) != pid:
        return "holder unavailable"
    return f"held by session {session}" if session and session.isprintable() else f"held by pid {pid}"


@contextmanager
def remote_mirror_lease(host: str, path: Path) -> Generator[None]:
    """Take the lease named in a shell run's sidecar."""
    if (path.parent != remote_copy_records.remote_registry() or path.suffix != ".lease" or len(path.stem) != 64
            or any(character not in "0123456789abcdef" for character in path.stem)):
        raise CopyError(f"{path}: invalid remote mirror lease path")
    with _remote_mirror_lock(host, path) as state:
        if state is file_lock.LockResult.BUSY:
            raise BusyRemoteMirror(f"{path}: the mirror lease is busy")
        record = path.with_suffix(".json")
        with suppress(FileNotFoundError):
            mirror = read_remote_registration(record)
            if mirror.host != host or remote_lease_path(mirror) != path:
                raise CopyError(f"{path}: the lease does not match the registered mirror")
        yield


@contextmanager
def _remote_mirror_lock(host: str, path: Path) -> Generator[file_lock.LockResult]:
    """Take the same host and mirror leases for shell and Python callers."""
    with (
        remote_host_lease(host, exclusive=False),
        file_lock.exclusive(path, wait=False) as state,
    ):
        yield state


def remote_copies_command(action: str, mirror: RemoteFolderRegistration, *tail: str, local: bool = False) -> str:
    """Build a command with one mirror identity."""
    if isinstance(mirror, RemoteFixedFolder) or not mirror.path.startswith("/"):
        mirror_word = quote_shell_path_parts(mirror.path)
    else:
        mirror_word = shlex.quote(mirror.path)
    arguments = ["--owner", mirror.owner]
    for option, value in (("--repository", mirror.repository.name), ("--session", mirror.session)):
        arguments.extend([f"{option}={value}"] if value.startswith("-") else [option, value])
    launcher = "~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py"
    if local:
        script = Path(__file__).resolve()
        launcher = shlex.join([str(script.parents[1] / "lib/py"), str(script)])
    return f"{launcher} {shlex.quote(action)} --path {mirror_word} " + shlex.join([*arguments, *tail])


def remote_rsync(source: Path, mirror: RemoteFolderRegistration, excludes: Path, options: list[str],
                 *, receiver_setup: str = "", protect_fixed_recovery: bool = False,
                 refusal_key: str = "", added_folder: Path | None = None) -> list[str]:
    """Refresh a leased mirror through the remote copy owner. An added folder goes to the top of the mirror."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    receiver = remote_copies_command("mirror-receive", mirror, "--", "rsync")
    if refusal_key:
        receiver = floor_claims.mirror_refusal_command(receiver, refusal_key)
    if receiver_setup:
        receiver = receiver_setup + "exec " + receiver
    # Keep the existing command order while metadata removal keeps the record last.
    exclusions = floor_claims.MIRROR_METADATA[1:] + floor_claims.MIRROR_METADATA[:1]
    if protect_fixed_recovery:
        keep = build_folders.copy_keep_file(Path(mirror.path)).name
        exclusions += (keep, ".mac-smoke-launch-*")
    return ["rsync", RSYNC_RECEIVER_WRITE_TIME_FLAGS, "--compress", "--delete", f"--rsync-path={receiver}",
            *(f"--exclude=/{name}" for name in exclusions),
            f"--exclude-from={excludes}", "-e", shlex.join(["ssh", *options]),
            f"{source}/", *([str(added_folder)] if added_folder is not None else []),
            f"{mirror.host}:{shlex.quote(mirror.path)}/"]


def remote_use_command(mirror: RemoteFolderRegistration, command: str, *, clear_fetch: str = "") -> str:
    options = (f"--clear-fetch={clear_fetch}",) if clear_fetch else ()
    return remote_copies_command("mirror-use", mirror, *options, "--", "sh", "-c", command)


def quote_shell_path_parts(path: str) -> str:
    """Quote each path component so the process selector skips the shell."""
    return "/".join("'" + part.replace("'", "'\"'\"'") + "'" for part in path.split("/"))


def mac_mirror_shell_path(path: str) -> str:
    """Quote a mirror path below the Mac home folder."""
    return '"$HOME"/' + quote_shell_path_parts(path)


def mark_mirror(tree: Path, owner: str, repo: str, session: str, *,
                checked_tree: build_folders.AuthorizedRemovalParent | None = None, **extra: object) -> None:
    """Publish mirror metadata before removal authority can disappear."""
    from scripts.lib import build_folders, scratch
    from scripts.mac_test import floor_claims

    record = json.dumps({
        "kind": "remote-mirror", "owner": owner, "repo": repo, "session": session, **extra,
    }) + "\n"
    markers = ((floor_claims.MIRROR_RECORD, record), (floor_claims.MIRROR_SESSION, session + "\n"),
               (floor_claims.MIRROR_MARK, "registered remote mirror\n"))
    if checked_tree is None:
        scratch.exclude_copy_metadata(tree, additional=floor_claims.MIRROR_METADATA)
        for name, contents in markers:
            write_text_atomic(tree / name, contents)
    else:
        scratch.exclude_checked_copy_metadata(checked_tree, floor_claims.MIRROR_METADATA)
        for name, contents in markers:
            build_folders.write_checked_removal_text(checked_tree, name, contents)


@dataclass(frozen=True)
class MirrorProcessScan:
    """Share process paths and unreadable lease groups across mirror checks."""

    uses: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable
    unreadable_groups: frozenset[int]


def scan_mirror_processes(mirrors: Sequence[Path]) -> MirrorProcessScan:
    return _scan_mirror_uses(tuple(str(tree.resolve()) for tree in mirrors))


def _scan_mirror_uses(prefixes: tuple[str, ...]) -> MirrorProcessScan:
    from scripts.lint import tmp_sweep

    if not prefixes:
        return MirrorProcessScan(tmp_sweep.ProcessUsesKnown([]), frozenset())
    unreadable_groups: set[int] = set()
    platform = sys.platform
    if platform == "linux":
        uses = tmp_sweep.process_paths("/proc", prefixes)
        if isinstance(uses, tmp_sweep.ProcessUsesKnown):
            for pid in uses.unreadable_cwd_pids:
                if pid == os.getpid():
                    continue
                try:
                    unreadable_groups.add(os.getpgid(pid))
                except ProcessLookupError:
                    continue
    else:
        uses = tmp_sweep.lsof_paths(prefixes)
    return MirrorProcessScan(uses, frozenset(unreadable_groups))


def _mirror_process_uses(roots: Sequence[str], paths: Sequence[tuple[str, int, str]]) -> dict[int, set[str]]:
    """Collect the uses that block a mirror."""
    from scripts.lint import tmp_sweep

    prefixes = tuple(os.path.join(root, "") for root in roots)
    labels = {tmp_sweep.WORKS_IN: "cwd", tmp_sweep.SEALED_MOUNT: "sealed mount",
              tmp_sweep.MAPS_FILE: "mapped file", tmp_sweep.WRITES_FILE: "written file"}
    holders: dict[int, set[str]] = {}
    for path, pid, how in paths:
        if pid != os.getpid() and how in labels and (path in roots or path.startswith(prefixes)):
            holders.setdefault(pid, set()).add(labels[how])
    return holders


def _has_unreadable_mirror_group(tree: Path, unreadable_groups: frozenset[int]) -> bool:
    from scripts.mac_test import floor_claims

    if not unreadable_groups:
        return False
    try:
        record = cast(object, floor_claims.read_mirror_record(tree / floor_claims.MIRROR_RECORD))
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    group = cast(dict[str, object], record).get("process_group")
    return type(group) is int and group in unreadable_groups


def mirror_has_process(tree: Path, processes: MirrorProcessScan) -> bool:
    """Keep a mirror with an active path, unreadable lease group, or unavailable scan."""
    from scripts.lint import tmp_sweep

    return tree.exists() and (isinstance(processes.uses, tmp_sweep.ProcessUsesUnavailable)
                              or bool(_mirror_process_uses((str(tree.resolve()),), processes.uses.paths))
                              or _has_unreadable_mirror_group(tree, processes.unreadable_groups))


class _MacMirrorHolder(Enum):
    KEEP = auto()
    LAUNCHD_SYSTEM_PROCESS = auto()


def _mac_mirror_holder(pid: int) -> _MacMirrorHolder:
    """Identify a system process that launchd created."""
    from scripts.lib.mac_process_executable import MacProcessExecutable, mac_process_unique_ids

    try:
        if not MacProcessExecutable()(pid).startswith("/System/"):
            return _MacMirrorHolder.KEEP
        launchd = mac_process_unique_ids(1)
        holder = mac_process_unique_ids(pid)
        if holder.original_parent_unique_id == launchd.unique_id:
            return _MacMirrorHolder.LAUNCHD_SYSTEM_PROCESS
    except (AttributeError, OSError, OverflowError):
        pass
    return _MacMirrorHolder.KEEP


def _mirror_process_name(pid: int, commands: Mapping[int, str]) -> str:
    from scripts.mac_test import floor_claims

    name = commands.get(pid, "")
    if not name and sys.platform == "linux":
        with suppress(OSError):
            name = Path(f"/proc/{pid}/comm").read_text(errors="replace")
    return floor_claims.claim_display_field(name) or "unknown command"


def _check_mirror_processes(tree: Path, *, ignore_system_processes: bool) -> None:
    if not tree.exists():
        return
    processes = scan_mirror_processes((tree,))
    _require_idle_mirror_paths(tree, (str(tree.resolve()),), processes, ignore_system_processes=ignore_system_processes)
    if _has_unreadable_mirror_group(tree, processes.unreadable_groups):
        raise MirrorClaimRefused(tree, check="mirror process check")


def _require_idle_mirror_paths(tree: Path, roots: Sequence[str], processes: MirrorProcessScan, *,
                               ignore_system_processes: bool) -> None:
    from scripts.lint import tmp_sweep

    if isinstance(processes.uses, tmp_sweep.ProcessUsesUnavailable):
        raise MirrorClaimRefused(tree, check="mirror process check")
    holders = _mirror_process_uses(roots, processes.uses.paths)
    names = tuple(f"pid {pid} {_mirror_process_name(pid, processes.uses.commands)} ({', '.join(sorted(uses))})"
                  for pid, uses in sorted(holders.items())
                  if not (ignore_system_processes and sys.platform == "darwin"
                          and _mac_mirror_holder(pid) is _MacMirrorHolder.LAUNCHD_SYSTEM_PROCESS))
    if names:
        raise MirrorClaimRefused(tree, check="mirror process check", processes="; ".join(names))


class MirrorClaimRefused(CopyError):
    """A mirror guard refused before the payload started."""

    def __init__(self, tree: Path, session: str = "", *, what: str = "", check: str = "",
                 repository_claim: bool = False, processes: str = "") -> None:
        from scripts.mac_test import floor_claims

        session = floor_claims.claim_display_field(session)
        what = floor_claims.claim_display_field(what)
        self.holder_fields: dict[str, str] = {"session": session}
        if session and repository_claim:
            self.holder_fields["what"] = what
            holder = f"session {session} ({what})"
        elif check == "mirror process check":
            self.holder_fields = {"check": check, "processes": processes}
            holder = f"{processes or 'an unreadable holder'} ({check})"
        elif check:
            self.holder_fields["check"] = check
            holder = f"session {session or 'unreadable'} ({check})"
        else:
            holder = f"session {session}" if session else "a live claim"
        super().__init__(f"{tree}: busy; held by {holder}")


@contextmanager
def local_mirror_lease(tree: Path, session: str, *, create: bool = True,
                       create_tree: bool = True, ignore_system_processes: bool = False,
                       hold_tree: bool = True) -> Generator[None]:
    """Lock the mirror before any claim or record operation."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    parent = build_folders.selected_removal_parent(tree)
    if parent is not None and not create_tree:
        with checked_mirror_lease(tree, parent, reserve_repository=True, ignore_system_processes=ignore_system_processes):
            yield
        return
    if not create and not tree.parent.exists():
        yield
        return
    parent_lock = floor_claims.mirror_parent_lock_path(tree)
    changed = (tree,) if hold_tree else tuple(tree / name for name in (".git", *floor_claims.MIRROR_METADATA))
    names = (*changed, parent_lock, floor_claims.mirror_lock_path(tree), floor_claims.record_lock_path(tree))
    with (hold_mirror_use_names(tree, names),
          build_folders.build_folder_creation(tree, reserve_repository=not create_tree) as claims,
          ExitStack() as leases):
        parent_lock.parent.mkdir(parents=True, exist_ok=True)
        lease_files: list[TextIO] = []
        try:
            outside = leases.enter_context(parent_lock.open("a+"))
            lease_files.append(outside)
            fcntl.flock(outside.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(outside.fileno()).st_ino != parent_lock.stat().st_ino:
                raise BlockingIOError
            if create:
                tree.parent.mkdir(parents=True, exist_ok=True)
            lock = leases.enter_context(floor_claims.mirror_lock_path(tree).open("a+"))
            lease_files.append(lock)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, FileNotFoundError):
            try:
                held = (tree / floor_claims.MIRROR_SESSION).read_text()
            except (OSError, UnicodeError):
                held = ""
            raise MirrorClaimRefused(tree, held, check="mirror lease") from None
        _check_mirror_processes(tree, ignore_system_processes=ignore_system_processes)
        if create and create_tree:
            tree.mkdir(parents=True, exist_ok=True)
            write_text_atomic(tree / floor_claims.MIRROR_SESSION, session + "\n")
        token = COMMAND_LOCKS.set((*COMMAND_LOCKS.get(), *claims, *(lease.fileno() for lease in lease_files)))
        try:
            yield
        finally:
            COMMAND_LOCKS.reset(token)
            # The parent lease guards the sibling lock; with both gone it guards nothing.
            with suppress(FileNotFoundError):
                if (not tree.exists() and not floor_claims.mirror_lock_path(tree).exists()
                        and lease_files and os.path.samestat(os.fstat(lease_files[0].fileno()), parent_lock.lstat())):
                    parent_lock.unlink(missing_ok=True)
            # Closing releases only our descriptor. Live children retain the flock.


@contextmanager
def hold_mirror_use_names(tree: Path, paths: tuple[Path, ...]) -> Generator[None]:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    with ExitStack() as held:
        try:
            _ = held.enter_context(build_folders.hold_publication_names(
                mirror_publication_names(tree, *paths), extend=True))
        except build_folders.PublicationNameHeld as error:
            session = ""
            with suppress(OSError, UnicodeError):
                session = (tree / floor_claims.MIRROR_SESSION).read_text()
            raise MirrorClaimRefused(tree, session, check="mirror lease") from error
        yield


@contextmanager
def _open_checked_mirror_lock(parent: build_folders.AuthorizedRemovalParent, name: str, *,
                             create: bool = True) -> Generator[TextIO]:
    access = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    descriptor = os.open(name, access | os.O_NOFOLLOW | os.O_NONBLOCK,
                         mode=0o666, dir_fd=parent.directory)
    with os.fdopen(descriptor, "a+" if create else "r") as stream:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, parent.check_entry(name)):
            raise BlockingIOError(f"{parent.path / name}: the mirror lock changed")
        yield stream


def _check_held_mirror_processes(tree: Path, parent: build_folders.AuthorizedRemovalParent, *,
                                 ignore_system_processes: bool) -> None:
    from scripts.mac_test import floor_claims

    try:
        info = parent.check_entry(tree.name)
    except FileNotFoundError:
        return
    with parent.open_child(tree.name, info) as child:
        location = git_files.directory_path(child.directory)
        roots = tuple(dict.fromkeys((str(parent.canonical(tree)), str(location))))
        processes = scan_mirror_processes((location,))
        if location != git_files.directory_path(child.directory):
            raise BlockingIOError(f"{tree}: the mirror moved during the process check")
        _require_idle_mirror_paths(tree, roots, processes, ignore_system_processes=ignore_system_processes)
        if not processes.unreadable_groups:
            return
        try:
            group = _read_checked_mirror_record(child, floor_claims.MIRROR_RECORD).get("process_group")
        except (OSError, ValueError):
            return
        if type(group) is int and group in processes.unreadable_groups:
            raise MirrorClaimRefused(tree, check="mirror process check")


@contextmanager
def _hold_checked_mirror_lease(tree: Path, parent: build_folders.AuthorizedRemovalParent,
                                  enclosing: build_folders.AuthorizedRemovalParent, outer_name: str, *,
                                  reserve_repository: bool = False,
                                  ignore_system_processes: bool = False) -> Generator[None]:
    """Take the mirror locks and check processes inside the held parent."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    location = parent.canonical(tree)
    lock_name = floor_claims.mirror_lock_path(tree).name
    check = "mirror lease"
    with (build_folders.build_folder_creation(location, reserve_repository=reserve_repository,
                                              checked_parent=parent) as claims,
          ExitStack() as locks):
        try:
            outside = locks.enter_context(_open_checked_mirror_lock(enclosing, outer_name))
            fcntl.flock(outside.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(outside.fileno()), enclosing.check_entry(outer_name)):
                raise BlockingIOError
            sibling = locks.enter_context(_open_checked_mirror_lock(parent, lock_name))
            fcntl.flock(sibling.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(sibling.fileno()), parent.check_entry(lock_name)):
                raise BlockingIOError
            check = "mirror process check"
            _check_held_mirror_processes(tree, parent, ignore_system_processes=ignore_system_processes)
        except (BlockingIOError, FileNotFoundError) as error:
            session = ""
            with suppress(OSError, UnicodeError), parent.open_child(tree.name, parent.check_entry(tree.name)) as child:
                session = child.read_file(floor_claims.MIRROR_SESSION)
            raise MirrorClaimRefused(tree, session, check=check) from error
        try:
            with _command_locks((*claims, outside.fileno(), sibling.fileno())):
                yield
        finally:
            with suppress(FileNotFoundError):
                if (not parent.contains(tree.name) and not parent.contains(lock_name)
                        and os.path.samestat(os.fstat(outside.fileno()), enclosing.check_entry(outer_name))):
                    enclosing.unlink(outer_name)


@contextmanager
def mirror_lease_set(mirrors: set[Path]) -> Generator[frozenset[Path]]:
    """Hold idle mirror leases and identify mirrors held by live runs."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    protected: set[Path] = set()
    with ExitStack() as leases:
        candidates: dict[Path, TextIO] = {}
        for mirror in sorted(mirrors):
            with ExitStack() as candidate:
                lock_path = floor_claims.mirror_lock_path(mirror)
                try:
                    _ = candidate.enter_context(build_folders.hold_publication_names(
                        mirror_publication_names(mirror, mirror, lock_path), extend=True))
                    _ = candidate.enter_context(build_folders.build_folder_creation(mirror))
                    mirror.parent.mkdir(parents=True, exist_ok=True)
                    lock = candidate.enter_context(lock_path.open("a+"))
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except (build_folders.BuildFolderClaimHeld, BlockingIOError):
                    protected.add(mirror)
                else:
                    _ = leases.enter_context(candidate.pop_all())
                    candidates[mirror] = lock
        processes = scan_mirror_processes(tuple(candidates))
        with cancellation.deferred_stops():
            for mirror, lock in candidates.items():
                cancellation.check()
                if mirror_has_process(mirror, processes):
                    lock.close()
                    protected.add(mirror)
        yield frozenset(protected)


@dataclass(frozen=True)
class MirrorSweepLeases:
    """Separate acquired mirror leases from mirrors that another process holds."""

    held: frozenset[Path]
    busy: frozenset[Path]


@contextmanager
def mirror_sweep_leases(root: Path) -> Generator[MirrorSweepLeases]:
    """Take idle mirror leases before reading the floor claims."""
    from scripts.mac_test import floor_claims

    mirrors = {mark.parent for pattern in (f"*/{floor_claims.MIRROR_MARK}", f"*/*/{floor_claims.MIRROR_MARK}")
               for mark in root.glob(pattern)}
    for item in remote_mirrors():
        if item.host == "localhost":
            checkout = floor_claims.mirror_local_path(item.path)
            if checkout.exists():
                mirrors.add(checkout)
            else:
                unregister_remote(item.host, item.path)
    authority_glob = floor_claims.removal_authority_path(Path("*")).name
    mirrors.update(path.parent / path.name[1:-len(floor_claims.MIRROR_REMOVAL_SUFFIX)]
                   for pattern in (authority_glob, "*/" + authority_glob)
                   for path in root.glob(pattern))
    with mirror_lease_set(mirrors) as protected:
        yield MirrorSweepLeases(frozenset(mirrors) - protected, protected)


@contextmanager
def target_mirror_leases(targets: Sequence[str]) -> Generator[frozenset[Path]]:
    """Keep remote copies safe during a Linux floor sweep."""
    from scripts.mac_test import floor_claims

    mirrors: set[Path] = set()
    for target in targets:
        path = Path(target).resolve()
        for parent in (path, *path.parents):
            if (parent / floor_claims.MIRROR_MARK).is_file():
                mirrors.add(parent)
                break
    with mirror_lease_set(mirrors) as protected:
        yield protected


class RemoteHostUnreachable(CopyError):
    """The request could not connect to the mirror host."""


class MirrorRemovalMode(Enum):
    CHECK = "check"
    REMOVE = "remove"


# Leave time for SSH startup, child termination, and the receiver reply.
MIRROR_REMOVAL_REPLY_RESERVE_SECONDS = 2.0
MIRROR_REMOVAL_DEADLINE_ENV = "COPIES_REMOVAL_DEADLINE_SECONDS"


def remove_remote_mirror(mirror: RemoteMirror, *,
                         retirement: staff.RetiredCopyCleanupRequest | OrdinaryCopyRemoval = ORDINARY_COPY_REMOVAL) -> None:
    request_mirror_removal(mirror, mode=MirrorRemovalMode.REMOVE, retirement=retirement)
    unregister_remote(mirror.host, mirror.path)


def request_mirror_removal(mirror: RemoteMirror, *, mode: MirrorRemovalMode,
                           retirement: staff.RetiredCopyCleanupRequest | OrdinaryCopyRemoval = ORDINARY_COPY_REMOVAL) -> None:
    from scripts.mac_test import mac_transport

    request = mirror.retirement if isinstance(retirement, OrdinaryCopyRemoval) else retirement
    allowance = load_config().git_timeout_seconds
    reserve = min(MIRROR_REMOVAL_REPLY_RESERVE_SECONDS, allowance / 2)
    local = mirror.host in ("localhost", host_name())
    launcher = ["sh", "-c"] if local else ["ssh", "-o", "BatchMode=yes", mirror.host]
    options = ["--host", mirror.host]
    if mode is MirrorRemovalMode.CHECK:
        options.append("--check")
    elif not isinstance(request, OrdinaryCopyRemoval):
        options.extend(["--cleanup-token", request.token, "--cleanup-machine", request.machine])
    command = (f"{MIRROR_REMOVAL_DEADLINE_ENV}={allowance - reserve} " +
               remote_copies_command("mirror-remove", mirror, *options, local=local))
    command += '; copies_status=$?; printf "\\nrc=%s\\n" "$copies_status"; exit "$copies_status"'
    try:
        answer = mac_transport.run_mac_command(launcher, command,
            lambda argv: subprocess.run(argv, capture_output=True, timeout=allowance),
            marker=mac_transport.MacStatusMarker.RC)
    except subprocess.TimeoutExpired as error:
        failure = CopyError if local else RemoteHostUnreachable
        raise failure(f"{mirror.host}:{mirror.path}: {error}") from error
    if isinstance(answer, mac_transport.MacCommandUnconfirmed):
        failure = (RemoteHostUnreachable if not local and answer.ssh_status == 255 and any(
            text in answer.stderr.lower() for text in (
                "ssh: connect to host ", "ssh: connect to address ", "ssh: could not resolve hostname ",
            )) else CopyError)
        transport = subprocess.CompletedProcess(launcher, answer.ssh_status, answer.stdout, answer.stderr)
        detail = failure_detail(transport)
        if answer.ssh_status == 0:
            label = "local" if local else "remote"
            detail = f"{label} status is {answer.receipt.value}; {detail}"
        raise failure(f"{mirror.host}:{mirror.path}: {detail}")
    if answer.status != 0:
        if (mode is MirrorRemovalMode.CHECK and answer.status == 2
                and any(line.rstrip().endswith("unrecognized arguments: --check") for line in answer.stderr.splitlines())):
            detail = f"Update copies.py on {mirror.host} and run retirement again."
            raise CopyError(f"{mirror.host}:{mirror.path}: mirror check failed with a usage error. {detail}")
        command_result = subprocess.CompletedProcess(launcher, answer.status, answer.output, answer.stderr)
        raise CopyError(f"{mirror.host}:{mirror.path}: rc={answer.status}; {failure_detail(command_result)}")


def _remove_mirror_tree(tree: Path, pending: dict[str, object], parent: build_folders.AuthorizedRemovalParent, *,
                        expected: os.stat_result | None = None, reserved_stage: Path) -> None:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    def delete(staged: build_folders.CheckedRemovalTree) -> None:
        staged.remove(metadata_last=floor_claims.MIRROR_METADATA)

    def record_stage(staged: build_folders.CheckedRemovalTree) -> None:
        stage = build_folders.StagedRemoval.from_tree(staged)
        staged.write_intent(floor_claims.removal_authority_path(tree).name, {**pending, **stage.fields()})

    if not build_folders.remove_build_folder(parent.canonical(tree), parent=parent, expected=expected, wait=False,
                                             delete=delete, before_stage=record_stage,
                                             reserved_stage=parent.canonical(reserved_stage)):
        raise CopyError(f"{tree}: guarded removal refused")


def mirror_blocks(tree: build_folders.AuthorizedRemovalParent) -> int:
    """Measure the allocated bytes in the checked mirror."""
    descriptor = tree.directory
    measure = "import os, sys; os.fchdir(int(sys.argv[1])); os.execvp('du', ['du', '-sk', '.'])"
    try:
        answer = subprocess.run([sys.executable, "-I", "-S", "-c", measure, str(descriptor)],
                                pass_fds=(descriptor,), capture_output=True, text=True, check=False,
                                timeout=load_config().git_timeout_seconds)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    size = answer.stdout.split(maxsplit=1)[:1]
    return int(size[0]) * 1024 if answer.returncode == 0 and size and size[0].isdigit() else 0


def unit_copy_folders(unit: str, repo: Path | None) -> list[Path]:
    """Return the unit's numbered copy folders in one repository, or in every repository."""
    from scripts.lib import build_folders

    excluded = build_folders.copy_exclusions()
    if repo is not None:
        name = build_folders.repo_word(repo)
        if excluded(name):
            return []
        folder = build_folders.unit_folder(name, unit)
        return [] if folder.parent.is_symlink() or folder.is_symlink() else [folder]
    root = build_folders.build_root()
    try:
        repositories = sorted(root.iterdir())
    except FileNotFoundError:
        return []
    return [folder for repository in repositories
            if not excluded(repository.name) and repository.is_dir(follow_symlinks=False)
            and (folder := build_folders.unit_folder(repository.name, unit, root=root)).is_dir(follow_symlinks=False)]


def release_unit_copies(unit: str, repo: Path | None, *, on_selected: Callable[[str], None] | None = None) -> None:
    """Remove the unit's idle numbered copies under the pool locks. A busy copy or a copy with unsaved work stays."""
    from scripts.lib import build_copies

    for folder in unit_copy_folders(unit, repo):
        for result in build_copies.release_unit_copies(folder, check_for=_checkout_check):
            if on_selected is not None:
                on_selected(str(result.path))
            if isinstance(result, build_copies.KeptCopy):
                print(f"kept {result.path}: {_kept_reason(result.path, result.reason)}")
                continue
            record_copy_release(result.path, result.bytes_freed)
            print(f"removed {result.path}")


def record_copy_release(copy: Path, freed: int) -> None:
    """Write one build log row for a released numbered copy, as a mirror removal does."""
    from scripts.buildlog import record

    try:
        record.sweep_trim(os.path.abspath(copy), freed, "whole", "copy release", time.time())
    except OSError as error:
        print(f"copies: could not record removal of {copy}: {error}", file=sys.stderr)


def record_mirror_removal(tree: Path, freed: int) -> None:
    """Write one build log row for a whole mirror removal, as the sweep takes do."""
    from scripts.buildlog import record

    try:
        record.sweep_trim(os.path.abspath(tree), freed, "whole", "mirror removal", time.time())
    except OSError as error:
        print(f"copies: could not record removal of {tree}: {error}", file=sys.stderr)


def recover_mirror_stage(tree: Path, pending: dict[str, object], parent: build_folders.AuthorizedRemovalParent) -> None:
    """Remove the saved stage before using or clearing the authority."""
    from scripts.lib import build_folders

    try:
        stage = build_folders.StagedRemoval.read(pending)
    except ValueError as error:
        raise CopyError(f"{tree}: {error}") from error
    if stage is not None:
        if not stage.recover(parent.canonical(tree), parent=parent):
            raise CopyError(f"{tree}: the staged mirror could not be removed")
        for key in stage.fields():
            _ = pending.pop(key)


def _read_checked_mirror_record(parent: build_folders.AuthorizedRemovalParent, name: str) -> dict[str, object]:
    raw = cast(object, json.loads(parent.read_file(name)))
    if not isinstance(raw, dict):
        raise ValueError(f"{parent.path / name}: invalid mirror record")
    return cast(dict[str, object], raw)


def _require_unclaimed_mirror(tree: Path, canonical: Path, current: Path, raw: dict[str, object],
                              claims: floor_claims.ClaimSnapshot, exemption: floor_claims.MirrorIdentity, *,
                              clone_path: bool) -> None:
    """Use the record from the held directory to identify any claim holder."""
    from scripts.mac_test import floor_claims

    if "*" in claims.repositories:
        raise MirrorClaimRefused(tree)
    for held in claims.mirrors:
        if held.identity == exemption or held.identity.host != exemption.host:
            continue
        remote = floor_claims.mirror_local_path(held.identity.path)
        try:
            matches = tree.is_relative_to(remote) or current.is_relative_to(remote.resolve())
        except (OSError, RuntimeError) as error:
            raise MirrorClaimRefused(tree) from error
        if matches:
            raise MirrorClaimRefused(tree, held.session)
    if clone_path:
        holder = claims.clone_claim(canonical, current)
    else:
        repository = raw.get("repo")
        if not isinstance(repository, str):
            raise MirrorClaimRefused(tree)
        if repository not in claims.repositories:
            return
        holder = claims.repository_holders.get(repository, floor_claims.UnknownClaimHolder())
    if isinstance(holder, floor_claims.NoMatchingClaim):
        return
    if isinstance(holder, floor_claims.UnknownClaimHolder):
        check = "mirror root changed" if canonical != current else ""
        raise MirrorClaimRefused(tree, check=check)
    raise MirrorClaimRefused(tree, holder.session, what=holder.what, repository_claim=True)


@contextmanager
def mirror_metadata_locks(tree: Path, *, parent: build_folders.AuthorizedRemovalParent | None = None,
                          mode: MirrorRemovalMode = MirrorRemovalMode.REMOVE, mirror_host: str = ""
                          ) -> Generator[floor_claims.ClaimSnapshot]:
    """Read claims, then lock the record while the caller holds the mirror lease."""
    from scripts.agents import worker_lifecycle
    from scripts.mac_test import floor_claims

    deadline = worker_lifecycle.effective_deadline()
    if deadline == worker_lifecycle.NO_LOCK_DEADLINE:
        timeout = load_config().git_timeout_seconds
    else:
        timeout = max(0, deadline - time.monotonic())
    claims = (floor_claims.read_claims(timeout, mirror_host=mirror_host)
              if mirror_host else floor_claims.read_claims(timeout))
    if deadline != worker_lifecycle.NO_LOCK_DEADLINE and "*" in claims.repositories:
        raise CopyError(f"{tree}: busy; claim evidence unavailable")
    location = floor_claims.record_lock_path(tree)
    if parent is None:
        with location.open("a", encoding="utf-8") as lock:
            worker_lifecycle.acquire_flock(lock)
            yield claims
    elif mode is MirrorRemovalMode.CHECK:
        with ExitStack() as locks:
            probe_mirror_lock(locks, parent, location.name)
            yield claims
    else:
        with _open_checked_mirror_lock(parent, location.name) as lock:
            worker_lifecycle.acquire_flock(lock)
            if not os.path.samestat(os.fstat(lock.fileno()), parent.check_entry(location.name)):
                raise CopyError(f"{location}: the mirror record lock changed")
            yield claims


def check_mirror_removal(tree: Path, parent: build_folders.AuthorizedRemovalParent, *,
                         include_root: bool = True) -> None:
    from scripts.lib import build_folders

    try:
        build_folders.check_fixed_removal(tree, parent, include_root=include_root)
    except (build_folders.FixedBuildFolderRemovalRefused, ValueError) as error:
        raise CopyError(str(error)) from error


def clear_mirror_fetch_folder(relative: str) -> None:
    """Clear the requested path in the checkout held by mirror-use."""
    from scripts.mac_test import floor_claims

    tree = Path.cwd()
    with hold_fetch_cleanup(tree, relative) as (path, stage):
        _clear_leased_fetch(tree, path, stage, floor_claims.inherited_mirror_descriptors())


@contextmanager
def hold_fetch_cleanup(tree: Path, relative: str) -> Generator[tuple[Path, Path]]:
    from scripts.lib import build_folders

    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CopyError(f"{relative}: expected a relative fetch path")
    path = tree.joinpath(*parts)
    stage = build_folders.removal_stage_path(path)
    with ExitStack() as held:
        try:
            names = mirror_publication_names(tree, path, stage)
            _ = held.enter_context(build_folders.hold_publication_names(names, extend=True))
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise CopyError(f"{path}: a fetch parent is a symbolic link or is not a directory") from error
            raise
        yield path, stage


def _clear_leased_fetch(tree: Path, path: Path, stage: Path, descriptors: tuple[int, ...]) -> None:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    lease = floor_claims.mirror_lock_path(tree)
    try:
        identity = lease.lstat()
    except FileNotFoundError:
        raise CopyError(f"{tree}: fetch cleanup requires the mirror lease") from None
    for descriptor in descriptors:
        if os.path.samestat(os.fstat(descriptor), identity):
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
    else:
        raise CopyError(f"{tree}: fetch cleanup requires the mirror lease")

    with ExitStack() as held:
        try:
            parent = held.enter_context(build_folders.authorized_removal_parent(path, root=tree))
            info = parent.check_entry(path.name)
        except FileNotFoundError:
            return
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise CopyError(f"{path}: a fetch parent is a symbolic link or is not a directory") from error
            raise
        if stat.S_ISLNK(info.st_mode):
            raise CopyError(f"{path}: the fetch path is a symbolic link")
        parent.check_current(path)
        try:
            build_folders.check_fixed_removal(path, parent)
        except build_folders.FixedBuildFolderRemovalRefused as error:
            raise CopyError(f"{path}: guarded fetch cleanup refused: {error}") from error
        if not stat.S_ISDIR(info.st_mode):
            if not os.path.samestat(info, parent.check_entry(path.name)):
                raise CopyError(f"{path}: the fetch path changed before removal")
            parent.unlink(path.name)
        elif not build_folders.remove_build_folder(path, parent=parent, expected=info, temporary=False,
                                                  wait=False, transient_lock=True, reserved_stage=stage):
            raise CopyError(f"{path}: guarded fetch cleanup refused")


def mirror_remove(args: CopyArguments, *, clone_scope: RepositoryScope | None = None,
                  on_selected: Callable[[str], None] | None = None) -> int:
    from scripts.agents import worker_lifecycle
    from scripts.mac_test import floor_claims

    started = time.monotonic()
    allowance = removal_allowance_seconds()
    tree = floor_claims.mirror_local_path(args.path)
    try:
        with worker_lifecycle.operation_deadline(deadline=started + allowance):
            return remove_leased_mirror(tree, args, clone_scope=clone_scope, on_selected=on_selected)
    except worker_lifecycle.OperationDeadlineExpired as error:
        raise CopyError(f"{tree}: busy; {error}") from error


def remove_unregistered_clone(tree: Path, owner: str, scope: RepositoryScope, *,
                              on_selected: Callable[[str], None] | None = None) -> None:
    lock = remote_copy_records.remote_registry() / (remote_key("localhost", str(tree)) + ".lease")
    with _remote_mirror_lock("localhost", lock) as state:
        if state is file_lock.LockResult.BUSY:
            raise BusyRemoteMirror(f"{tree}: busy; {_remote_lease_holder(lock)}")
        _ = mirror_remove(CopyArguments(host="localhost", path=str(tree), owner=owner), clone_scope=scope,
                          on_selected=on_selected)


def mirror_removal_location(tree: Path) -> tuple[Path, Path | UseConfiguredValue]:
    """Resolve the configured mirror root within the build boundary."""
    from scripts.lib import build_folders, conf
    from scripts.mac_test.mirror_root import MacMirrorRoot

    root = MacMirrorRoot.read(conf.read_or_repository("mac_test")).local_path().absolute()
    canonical = root.resolve()
    path = canonical / tree.relative_to(root) if tree.is_relative_to(root) else tree
    build_alias = build_folders.build_root().absolute()
    build = build_alias.resolve()
    from_build_alias = path != tree and (tree.is_relative_to(build_alias) or tree.is_relative_to(build))
    from_build_mirror = path.is_relative_to(canonical) and (root.is_relative_to(build_alias) or root.is_relative_to(build))
    if (from_build_alias or from_build_mirror) and not path.is_relative_to(build):
        raise build_folders.RemovalTreeChanged(f"{tree}: the mirror alias leaves the build root")
    linux = (Path.home() / ".local/state/build-target/mirror").resolve()
    if path.is_relative_to(canonical):
        boundary = canonical
    elif tree.is_relative_to(linux):
        boundary = linux
    else:
        boundary = UseConfiguredValue.CURRENT
    return path, boundary


def mirror_publication_names(tree: Path, *paths: Path, build: Path | None = None
                             ) -> tuple[build_folders.PublicationName, ...]:
    """Select the mirror boundary with the removal policy."""
    from scripts.lib import build_folders

    canonical, boundary = mirror_removal_location(tree)
    gate = boundary if isinstance(boundary, Path) else None
    names = (canonical / path.relative_to(tree) if path.is_relative_to(tree)
             else canonical.parent / path.name if path.parent == tree.parent else path for path in paths)
    return build_folders.path_change_names(names, build=build, gate=gate)


@contextmanager
def hold_mirror_removal(tree: Path, parent: build_folders.AuthorizedRemovalParent, *extra: Path,
                        removing: bool = False, mode: MirrorRemovalMode = MirrorRemovalMode.REMOVE
                        ) -> Generator[tuple[Path, Path | None, build_folders.PublicationHold]]:
    """Hold the mirror, its stages, and its records before the subject locks."""
    from scripts.lib import build_folders, scratch
    from scripts.mac_test import floor_claims

    authority = floor_claims.removal_authority_path(tree)
    def saved() -> build_folders.StagedRemoval | None:
        if not parent.contains(authority.name):
            return None
        return build_folders.StagedRemoval.read(_read_checked_mirror_record(parent, authority.name))

    old = saved()
    recovery = old.path_for(tree) if old is not None else None
    scratch_stage = scratch.saved_removal_stage(tree, parent) if removing else None
    stage = build_folders.removal_stage_path(tree)
    paths = [tree, stage, authority, floor_claims.mirror_lock_path(tree),
             floor_claims.record_lock_path(tree), scratch.removal_mark(tree), scratch.cargo_removal_mark(tree), *extra]
    paths.extend(path for path in (recovery, scratch_stage) if path is not None)
    gate_stage = None
    if (removing and tree.name == "checkout" and parent.path != parent.root
            and isinstance(scratch.read_checked_task_record(parent, copy_record.TEMPORARY_GATE_RECORD),
                           copy_record.Registered)):
        with parent.enclosing_parent() as enclosing:
            gate_stage = build_folders.removal_stage_path(tree.parent)
            paths.extend((tree.parent, gate_stage, scratch.removal_mark(tree.parent)))
            gate_saved = scratch.saved_removal_stage(tree.parent, enclosing)
            if gate_saved is not None:
                paths.append(gate_saved)
    names = mirror_publication_names(tree, *paths, build=parent.build_root)
    with build_folders.hold_publication_names(
            names, extend=True, check_only=mode is MirrorRemovalMode.CHECK) as publication:
        if names:
            location, _ = mirror_removal_location(tree)
            parent.recheck(location)
        if saved() != old or removing and scratch.saved_removal_stage(tree, parent) != scratch_stage:
            raise CopyError(f"{tree}: the saved mirror stage changed")
        yield stage, gate_stage, publication


@contextmanager
def mirror_removal_parent(tree: Path, *, create: bool = False) -> Generator[build_folders.AuthorizedRemovalParent]:
    from scripts.lib import build_folders

    path, boundary = mirror_removal_location(tree)
    with ExitStack() as opened:
        try:
            parent = opened.enter_context(build_folders.authorized_removal_parent(path, root=boundary))
        except FileNotFoundError:
            if not create:
                raise
            # Release this hold before the caller takes the Mac group hold.
            with build_folders.hold_publication_names(mirror_publication_names(tree, tree), extend=True):
                parent = opened.enter_context(build_folders.authorized_removal_parent(path, root=boundary, create=True))
        yield parent


@contextmanager
def _mirror_lease_parent(tree: Path, parent: build_folders.AuthorizedRemovalParent
                         ) -> Generator[tuple[build_folders.AuthorizedRemovalParent, str]]:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    outer_lock = floor_claims.mirror_parent_lock_path(parent.canonical(tree))
    if outer_lock.parent == parent.path:
        yield parent, outer_lock.name
        return
    authority = (parent.enclosing_parent() if parent.path != parent.root
                 else build_folders.authorized_removal_parent(outer_lock, root=outer_lock.parent))
    with authority as enclosing:
        parent.check_linked_parent(enclosing)
        yield enclosing, outer_lock.name


@contextmanager
def checked_mirror_lease(tree: Path, parent: build_folders.AuthorizedRemovalParent, *,
                         reserve_repository: bool, ignore_system_processes: bool = False) -> Generator[None]:
    """Hold the sibling and outer leases through the checked directories."""
    with _mirror_lease_parent(tree, parent) as (enclosing, name):
        with _hold_checked_mirror_lease(tree, parent, enclosing, name, reserve_repository=reserve_repository,
                                       ignore_system_processes=ignore_system_processes):
            yield


def probe_mirror_lock(locks: ExitStack, parent: build_folders.AuthorizedRemovalParent, name: str) -> None:
    """Probe an existing lock without creating a file."""
    try:
        lock = locks.enter_context(_open_checked_mirror_lock(parent, name, create=False))
    except FileNotFoundError:
        return
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not os.path.samestat(os.fstat(lock.fileno()), parent.check_entry(name)):
        raise BlockingIOError(f"{parent.path / name}: the mirror lock changed")


@contextmanager
def probe_mirror_removal(tree: Path, parent: build_folders.AuthorizedRemovalParent,
                         enclosing: build_folders.AuthorizedRemovalParent, outer_name: str) -> Generator[None]:
    """Check the receiver's locks and processes without creating lock files."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    with ExitStack() as locks:
        try:
            with cancellation.deferred_stops():
                _ = locks.enter_context(build_folders.mac_mirror_hold(
                    tree, build_folders.MacMirrorHold.CHECK_REMOVAL, removal_parent=parent, check_stop=cancellation.check))
                location, root = parent.canonical(tree), parent.build_root
                for folder in reversed((location, *location.parents)):
                    cancellation.check()
                    if folder != root and folder.is_relative_to(root):
                        _ = locks.enter_context(build_folders.build_folder_claim_lock(
                            folder, root, exclusive=False, create=False, checked_parent=parent))
            probe_mirror_lock(locks, enclosing, outer_name)
            probe_mirror_lock(locks, parent, floor_claims.mirror_lock_path(tree).name)
            _check_held_mirror_processes(tree, parent, ignore_system_processes=False)
            yield
        except (BlockingIOError, build_folders.BuildFolderClaimHeld) as error:
            raise CopyError(f"{tree}: busy; a mirror lease, claim, or process is active") from error


def require_ended_clone_lease(tree: Path, parent: build_folders.AuthorizedRemovalParent, owner: str) -> None:
    """Check the lease while the caller holds the folder lock."""
    from scripts.lib import build_folders
    from scripts.production.staff import copy_owner

    try:
        fields = build_folders.folder_lease_fields(tree, parent=parent)
    except (OSError, ValueError) as error:
        raise CopyError(f"{tree}: cannot read the clone lease: {error}") from error
    unit = fields.get("unit")
    if not isinstance(unit, str) or copy_owner(unit) != copy_owner(owner):
        raise CopyError(f"{tree}: the clone lease belongs to another owner")
    if fields.get("released") is True:
        return
    pid = fields.get("pid")
    if type(pid) is not int or pid <= 0 or fields.get("released", False) is not False:
        raise CopyError(f"{tree}: the clone lease does not prove that its holder ended")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    except (OSError, OverflowError):
        raise CopyError(f"{tree}: cannot prove that clone lease holder {pid} ended") from None
    raise CopyError(f"{tree}: clone lease holder {pid} is still active")


def _release_mirror_clone(tree: Path, parent: build_folders.AuthorizedRemovalParent) -> None:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    released = build_folders.release_removed_folder(tree, parent=parent)
    if released not in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
        raise CopyError(f"{tree}: {released.value}")
    for lock in (floor_claims.mirror_lock_path(tree), floor_claims.record_lock_path(tree)):
        parent.unlink(lock.name)


def remove_leased_mirror(tree: Path, args: CopyArguments, *, clone_scope: RepositoryScope | None = None,
                         on_selected: Callable[[str], None] | None = None) -> int:
    from scripts.agents import worker_lifecycle
    from scripts.lib import build_folders
    from scripts.build_queue.admission_records import OWNER
    from scripts.production.staff import copy_owner
    from scripts.lib import scratch
    from scripts.mac_test import floor_claims

    authority = floor_claims.removal_authority_path(tree)
    with ExitStack() as opened:
        try:
            parent = opened.enter_context(mirror_removal_parent(tree))
        except FileNotFoundError:
            return 0
        enclosing, outer_name = opened.enter_context(_mirror_lease_parent(tree, parent))
        in_scratch = parent.path == copy_record.root().resolve()
        location = parent.canonical(tree)
        in_build = (copy_record.is_build_clone(location)
                    or location.is_relative_to(copy_record.build_root()) and scratch.pending_build_clone(location))
        session_folder = scratch.in_session_folder(location)
        clone_root = in_scratch or session_folder or in_build
        if clone_scope is not None and not clone_root:
            raise CopyError(f"{tree}: the clone is outside the scratch and session folders and has no valid build record")
        mode = MirrorRemovalMode.CHECK if args.check else MirrorRemovalMode.REMOVE
        if mode is MirrorRemovalMode.REMOVE:
            try:
                _ = opened.enter_context(build_folders.mac_mirror_hold(
                    tree, build_folders.MacMirrorHold.EXCLUSIVE, removal_parent=parent))
            except BlockingIOError as error:
                raise CopyError(f"{tree}: busy; a Mac run or the floor sweep holds the mirror") from error
        stage, gate_stage, _ = opened.enter_context(hold_mirror_removal(
            tree, parent, enclosing.path / outer_name, removing=True, mode=mode))
        lease = (probe_mirror_removal(tree, parent, enclosing, outer_name) if mode is MirrorRemovalMode.CHECK
                 else _hold_checked_mirror_lease(tree, parent, enclosing, outer_name))
        with lease, mirror_metadata_locks(tree, parent=parent, mode=mode, mirror_host=args.host) as claims:
            check_mirror_removal(tree, parent)
            if clone_scope is not None:
                registry = remote_copy_records.remote_registry()
                for host in {"localhost", host_name()}:
                    with suppress(FileNotFoundError):
                        _ = (registry / (remote_key(host, args.path) + ".json")).lstat()
                        return 0
            if args.cleanup_token or args.cleanup_machine:
                from scripts.production import staff

                try:
                    request = retirement_mirror_request(args.owner, args.cleanup_token, args.cleanup_machine)
                except ValueError as error:
                    raise CopyError(str(error)) from error
                if request.current_receipt(staff.mirror_authority_snapshot()) is None:
                    raise CopyError(f"{tree}: copy cleanup authorization is no longer current")
            if time.monotonic() >= worker_lifecycle.effective_deadline():
                raise worker_lifecycle.OperationDeadlineExpired("mirror removal deadline expired")
            if not any(parent.contains(name) for name in (tree.name, authority.name, scratch.removal_mark(tree).name,
                                                          scratch.cargo_removal_mark(tree).name)):
                return 0
            record = tree / floor_claims.MIRROR_RECORD
            try:
                owner_source = parent.check_entry(tree.name)
            except FileNotFoundError:
                owner_source = None
                raw = _read_checked_mirror_record(parent, authority.name)
                current = git_files.directory_path(parent.directory) / tree.name
            else:
                with parent.open_child(tree.name, owner_source) as child:
                    try:
                        raw = _read_checked_mirror_record(child, record.name)
                    except FileNotFoundError:
                        child.check_linked_parent(parent)
                        holder = claims.matching_repository_claim(child.directory, parent.directory)
                        match holder:
                            case floor_claims.RepositoryClaimHolder(session=session, what=what):
                                raise MirrorClaimRefused(tree, session, what=what, repository_claim=True) from None
                            case floor_claims.UnknownClaimHolder():
                                raise MirrorClaimRefused(tree) from None
                            case floor_claims.NoMatchingClaim():
                                pass
                        try:
                            raw = _read_checked_mirror_record(parent, authority.name)
                        except FileNotFoundError as error:
                            raise CopyError(f"{tree}: no mirror marker or removal record") from error
                    current = git_files.directory_path(child.directory)
            marker_owner = raw.get("owner")
            clone_path = (clone_root and args.host == "localhost" and OWNER.fullmatch(args.owner) is not None
                          and isinstance(marker_owner, str)
                          and (in_build or tree.name.startswith((clone_owner_prefix(args.owner),
                                                                 clone_owner_prefix(marker_owner)))))
            _require_unclaimed_mirror(tree, location, current, raw, claims,
                                      floor_claims.MirrorIdentity(args.host, args.path), clone_path=clone_path)
            repository, session = args.repository, args.session
            if clone_scope is not None:
                repo_name, session_name = raw.get("repo"), raw.get("session")
                if (raw.get("kind") != "remote-mirror" or not isinstance(repo_name, str)
                        or not isinstance(session_name, str) or not session_name):
                    raise CopyError(f"{tree}: invalid clone marker")
                repository, session = repo_name, session_name
                selected_repository = SelectedRepository(repository)
                _ = repository_scope(selected_repository)
            if (not isinstance(marker_owner, str) or copy_owner(marker_owner) != copy_owner(args.owner)
                    or raw.get("repo") != repository):
                raise CopyError(f"{tree}: remote mirror belongs to another owner or repository")
            if isinstance(clone_scope, SelectedRepository) and clone_scope.name != repository:
                print(f"kept {tree}: repository {repository} is outside the selected scope")
                return 0
            if args.check:
                return 0
            if on_selected is not None:
                on_selected(str(tree))
            if parent.contains(authority.name):
                pending = _read_checked_mirror_record(parent, authority.name)
                recover_mirror_stage(tree, pending, parent)
            task_clone = in_build
            if parent.contains(tree.name):
                info = parent.check_entry(tree.name)
                if owner_source is None or not os.path.samestat(info, owner_source):
                    raise CopyError(f"{tree}: mirror changed after the owner check")
                with parent.open_child(tree.name, info) as child:
                    task = scratch.read_checked_task_record(child, copy_record.RECORD)
                    freed = mirror_blocks(child)
                if isinstance(task, copy_record.UnreadableRecord):
                    raise CopyError(task.reason)
                task_clone = (isinstance(task, copy_record.Registered)
                              and task.fields.get("test_hana_clone") is True
                              and (in_scratch or (session_folder or in_build) and task.fields.get("clone_path") == str(location)))
                if clone_scope is not None and not clone_path:
                    raise CopyError(f"{tree}: clone path differs from the marker")
                if clone_path:
                    if clone_scope is not None and not in_build and isinstance(task, copy_record.NotRegistered):
                        task_clone = True
                    elif (not task_clone or not isinstance(task, copy_record.Registered)
                            or (task.fields.get("clone_path"), task.fields.get("clone_repository"),
                                task.fields.get("clone_session"), raw.get("session"))
                            != (str(location), repository, session, session)
                            or copy_owner(str(task.fields.get("clone_owner", ""))) != copy_owner(args.owner)):
                        raise CopyError(f"{tree}: clone registration changed")
                gate = (scratch.read_checked_task_record(parent, copy_record.TEMPORARY_GATE_RECORD)
                        if tree.name == "checkout" else copy_record.NotRegistered())
                if isinstance(gate, copy_record.UnreadableRecord):
                    raise CopyError(gate.reason)
                if not os.path.samestat(info, parent.check_entry(tree.name)):
                    raise CopyError(f"{tree}: mirror changed after the owner check")
                with ExitStack() as clone_locks:
                    if clone_scope is not None:
                        idle = clone_locks.enter_context(scratch.removal_lock(
                            location, parent=parent, reserved_stage=parent.canonical(stage)))
                        if not idle:
                            raise CopyError(f"{tree}: busy; the clone folder lock is held")
                        require_ended_clone_lease(tree, parent, args.owner)
                    build_folders.write_checked_removal_text(parent, authority.name, json.dumps(raw) + "\n")
                    if isinstance(gate, copy_record.Registered) and gate.task.startswith("gate:"):
                        with parent.enclosing_parent() as enclosing:
                            check_mirror_removal(tree.parent, enclosing)
                            scratch.remove_marked(tree.parent, removal_parent=enclosing,
                                                  expected_source=os.fstat(parent.directory), reserved_stage=gate_stage)
                        if freed:
                            record_mirror_removal(tree, freed)
                        return 0
                    if task_clone:
                        scratch.remove_marked(location, removal_parent=parent, expected_source=info,
                                              reserved_stage=parent.canonical(stage))
                    else:
                        _remove_mirror_tree(tree, raw, parent, expected=info, reserved_stage=stage)
                if freed and not parent.contains(tree.name):
                    record_mirror_removal(tree, freed)
            if parent.contains(scratch.removal_mark(tree).name) or parent.contains(scratch.cargo_removal_mark(tree).name):
                scratch.remove_marked(parent.canonical(tree), removal_parent=parent,
                                      reserved_stage=parent.canonical(stage))
            if task_clone or clone_scope is not None:
                _release_mirror_clone(tree, parent)
                _ = scratch.release(tree)
            if clone_scope is not None:
                print(f"removed {tree}")
            parent.unlink(authority.name)
    return 0


class RunTerminated(BaseException):
    """TERM ended a copies run before its command ended (List 1010)."""


TERMINATED_EXIT = 128 + signal.SIGTERM


@dataclass
class RunStop:
    """The first stop request and the command group that receives it."""

    child: process_supervisor.ManagedProcess[str] | None = None
    # A stop during startup waits for the command group.
    starting: bool = False
    requested: signal.Signals | None = None
    forwarded: set[signal.Signals] = field(default_factory=set[signal.Signals])

    def forward(self, signum: signal.Signals) -> None:
        """Send the signal to the command group once."""
        if (child := self.child) is not None and signum not in self.forwarded:
            self.forwarded.add(signum)
            child.send_group_signal(signum)

    def finish(self) -> None:
        """Finish with the result for the first stop signal."""
        if self.requested is signal.SIGTERM:
            cancellation.stop(RunTerminated())
        elif self.requested is signal.SIGINT:
            cancellation.stop(KeyboardInterrupt())
        elif self.requested is signal.SIGHUP:
            cancellation.stop(SystemExit(128 + signal.SIGHUP))


RUN_STOP: ContextVar[RunStop | None] = ContextVar("run_stop", default=None)


@contextmanager
def term_ends_run() -> Generator[None]:
    """Stop the command group before the run leaves the queue and frees the copy."""
    stop = RunStop()

    def terminate(number: int, _frame: object) -> None:
        if stop.requested is not None:
            # Keep the cleanup for the first stop.
            return
        signum = signal.Signals(number)
        stop.requested = signum
        if stop.child is not None or stop.starting:
            stop.forward(signum)
            return
        stop.finish()

    token = RUN_STOP.set(stop)
    try:
        with ExitStack() as handlers:
            for signum in cancellation.CANCELLATION_SIGNALS:
                _ = handlers.callback(signal.signal, signum, signal.signal(signum, terminate))
            yield
    finally:
        RUN_STOP.reset(token)


def wait_command_child(start: Callable[[], process_supervisor.ManagedProcess[str]], *,
                       wait: Callable[[process_supervisor.ManagedProcess[str], Callable[[], None]], int] | None = None) -> int:
    """Wait for the command and let the guardian clear its session before release."""
    stop = RUN_STOP.get() or RunStop()
    # Leave stop signals open so the command inherits an open signal mask.
    stop.starting = True
    try:
        child = start()
        stop.child = child
    finally:
        stop.starting = False
    try:
        if (requested := stop.requested) is not None:
            stop.forward(requested)
        status = child.wait() if wait is None else wait(child, lambda: stop.forward(signal.SIGTERM))
    finally:
        with cancellation.defer_cleanup_signals():
            try:
                child.close()
            finally:
                stop.child = None
    stop.finish()
    return status


def command_write_paths(cwd: Path, env: Mapping[str, str]) -> tuple[Path, ...]:
    if output := env.get("COPIES_STEP_OUTPUT"):
        return (cwd, cwd / output)
    return (cwd,)


def launch_command(arguments: Sequence[str], *, cwd: Path, pass_fds: tuple[int, ...],
                   env: dict[str, str], text: Literal[True]) -> subprocess.CompletedProcess[str]:
    """Run a supervised command under its reserved names."""
    from scripts.lib import build_folders, process_supervisor

    paths = command_write_paths(cwd, env)
    hold = build_folders.command_publication_hold(paths)
    inherited = build_folders.command_publication_descriptors(paths, pass_fds, hold)
    build_folders.check_command_output_links(cwd, env, arguments)
    with ExitStack() as pinned:
        if env.get("COPIES_STEP_SOURCE") == str(cwd):
            inherited = (*inherited, pinned.enter_context(build_folders.pin_publication_checkout(cwd, *paths[1:])))
        env["COPIES_COMMAND_LEASE_FDS"] = ",".join(map(str, inherited))
        return subprocess.CompletedProcess(arguments, wait_command_child(lambda: process_supervisor.launch(
            arguments, cwd=cwd, pass_fds=inherited, env=env, text=text)))


def command_tail(command: list[str]) -> list[str]:
    """Remove the CLI separator before command execution."""
    return command[1:] if command[:1] == ["--"] else command


def gate_program_start(command: Sequence[str]) -> int:
    """Find the program after an env prefix with assignments."""
    if not command or Path(command[0]).name != "env":
        return 0
    start = 1
    while start < len(command) and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", command[start]):
        start += 1
    return start


def gate_assignments(prefix: Sequence[str]) -> dict[str, str]:
    """Read assignments from an env prefix."""
    assignments = dict(word.split("=", 1) for word in prefix[1:])
    for key in (*CALLER_ROUTE_VARIABLES, *SUPERVISOR_VARIABLES):
        _ = assignments.pop(key, None)
    return assignments


def supervised_command(words: list[str]) -> tuple[list[str], dict[str, str]]:
    """Read the child assignments before the command separator."""
    start = gate_program_start(words)
    if start and words[start:start + 1] == ["--"]:
        command = words[start + 1:]
        if command_program(command) not in GATE_SCRIPTS:
            raise CopyError("an env prefix before -- requires a gate command")
        return command, gate_assignments(words[:start])
    return command_tail(words), {}


@contextmanager
def hold_gate_publication(paths: Iterable[Path]) -> Generator[None]:
    """Report a publication refusal before gate placement."""
    from scripts.lib import build_folders

    with ExitStack() as held:
        try:
            _ = held.enter_context(build_folders.hold_path_changes(paths))
        except (OSError, ValueError) as error:
            raise build_folders.CommandPublicationRefused(str(error)) from error
        yield


def absolute_gate_outputs(environment: Mapping[str, str]) -> tuple[Path, ...]:
    output = Path(environment.get("COPIES_STEP_OUTPUT", ""))
    return (output,) if output.is_absolute() else ()


def start_prepared_gate(command: Sequence[str], *, cwd: Path, descriptors: tuple[int, ...],
                        environment: dict[str, str]) -> process_supervisor.ManagedProcess[str]:
    """Bind the prepared gate token to the child process."""
    from scripts.lib import build_folders, process_supervisor

    with ExitStack() as pipes:
        reader, writer = os.pipe()
        _ = pipes.callback(os.close, reader)
        _ = pipes.callback(os.close, writer)
        environment[PREPARED_GATE_FD] = str(reader)
        paths = command_write_paths(cwd, environment)
        hold = build_folders.command_publication_hold(paths)
        inherited = build_folders.command_publication_descriptors(paths, descriptors, hold)
        build_folders.check_command_output_links(cwd, environment, command)
        environment["COPIES_COMMAND_LEASE_FDS"] = ",".join(map(str, inherited))

        child = process_supervisor.launch(command, cwd=cwd, pass_fds=(*inherited, reader), env=environment, text=True)
        try:
            _ = os.write(writer, f"{child.pid}\n".encode("ascii"))
            pipes.close()
        except BaseException:
            with cancellation.defer_cleanup_signals():
                child.close()
            raise
        return child


type PreparedGateWait = Callable[[process_supervisor.ManagedProcess[str], Path, Callable[[], None]], int]


def run_prepared_gate(command: Sequence[str], *, cwd: Path, descriptors: tuple[int, ...],
                      environment: dict[str, str], wait: PreparedGateWait | None = None
                      ) -> subprocess.CompletedProcess[str]:
    """Keep the copy until the prepared gate wait ends."""
    def start() -> process_supervisor.ManagedProcess[str]:
        return start_prepared_gate(command, cwd=cwd, descriptors=descriptors, environment=environment)

    if wait is None:
        return subprocess.CompletedProcess(command, wait_command_child(start))
    status = wait_command_child(start, wait=lambda child, terminate: wait(child, cwd, terminate))
    return subprocess.CompletedProcess(command, status)


def replaced_runs(values: Sequence[str]) -> tuple[admission_wire.NamedRun, ...]:
    """Read the --replace run numbers; the start message of a run shows its number (List 590)."""
    from scripts.build_queue import admission_client
    try:
        return tuple(admission_client.replacement_run(value) for value in values)
    except argparse.ArgumentTypeError as error:
        raise CopyError(str(error)) from error


def direct_replacement(replaces: tuple[admission_wire.NamedRun, ...]) -> PendingReplacement:
    """This run and the --replace run numbers. The queue knows a run by its start time in /proc."""
    from scripts.build_queue import admission_records, pending_replacement
    from scripts.build_queue.admission_wire import RunIdentity

    start = admission_records.process_start_time(os.getpid())
    if start is None:
        raise CopyError("--replace works only on Linux; this host has no /proc")
    return pending_replacement.PendingReplacement(RunIdentity(os.getpid(), start), replaces)


def start_copy_wait(state: CopyRunWait) -> NoReturn:
    from scripts.lib import build_folders
    from scripts.build_queue import admission_wire
    from scripts.copies import copy_wait

    state.status.unlink(missing_ok=True)
    state.status.with_suffix(".error").unlink(missing_ok=True)
    child_environment = {**os.environ, **state.assignments, **state.environment}
    _ = child_environment.pop(PREPARED_GATE_FD, None)
    if not is_type_gate(state.command):
        _ = child_environment.pop("COPIES_RUN_PID", None)
    paths = command_write_paths(state.tree, child_environment)
    hold = build_folders.command_publication_hold(paths)
    child_fds = build_folders.command_publication_descriptors(paths, state.locks, hold)
    build_folders.check_command_output_links(state.tree, child_environment, state.command)
    with ExitStack() as opened:
        if child_environment.get("COPIES_STEP_SOURCE") == str(state.tree):
            child_fds = (*child_fds, opened.enter_context(build_folders.pin_publication_checkout(state.tree, *paths[1:])))
        child_environment["COPIES_COMMAND_LEASE_FDS"] = ",".join(map(str, child_fds))
        copy_wait.run(state.command, cwd=state.tree, environment=child_environment, child_fds=child_fds,
                      retained_fds=state.retained, state=admission_wire.encode_record(state), pin=state.pin,
                      original=state.original, original_args=state.arguments, status=state.status,
                      prepared_gate=gate_command_source_check(state.command, numbered_copy=True) is not None)


def save_copy_admission(admission: first_step.FirstStepAdmission) -> CopyAdmissionRelease | None:
    from scripts.copies.copy_run_state import CopyAdmissionRelease
    from scripts.build_queue import admission_wire, first_step

    grant = admission.grant
    if isinstance(grant, (first_step.HandedOff, first_step.InheritedGatePlacement)):
        return None
    request = admission_wire.encode_request(grant.request) if isinstance(grant, first_step.OwnedGatePlacement) else ""
    reply = admission_wire.encode_reply(grant.grant if isinstance(grant, first_step.OwnedGatePlacement) else grant)
    return CopyAdmissionRelease(admission.assignment_file, admission.queue_position.episode,
                                admission.queue_position.since, reply, request)


def load_copy_admission(saved: CopyAdmissionRelease) -> first_step.FirstStepAdmission:
    from scripts.build_queue import admission_wire, first_step
    from scripts.lib.build_copies import CopyQueuePosition

    grant = admission_wire.parse_reply(saved.grant)
    position = CopyQueuePosition(saved.episode, saved.since)
    if saved.gate_request:
        request = admission_wire.parse_request(saved.gate_request)
        if (not isinstance(request, admission_wire.PlacementRequest)
                or not isinstance(grant, (admission_wire.LocalPlacementGranted, admission_wire.Assignment))):
            raise CopyError("invalid saved gate request")
        return first_step.FirstStepAdmission(position, first_step.OwnedGatePlacement(grant, request), saved.path)
    if not isinstance(grant, (admission_wire.Admitted, admission_wire.LocalPlacementGranted, admission_wire.Assignment)):
        raise CopyError("invalid saved copy admission")
    return first_step.FirstStepAdmission(position, grant, saved.path)


def finish_copy_result(result: subprocess.CompletedProcess[str], scope: ExitStack, *,
                       tree: Path, command: Sequence[str], paths: Sequence[str],
                       before: Sequence[PublicationCandidates], captured: str,
                       environment: Mapping[str, str]) -> int:
    from scripts.build_queue import first_step, pending_replacement

    if result.stderr:
        _ = sys.stderr.write(result.stderr)
    command_exit = result.returncode if result.returncode >= 0 else 128 - result.returncode
    if command_exit == 0 and pending_replacement.is_pending(environment):
        print("copies: --replace had no effect: this run took no place in the build queue", file=sys.stderr)
    selection = PublicationSelection.CHANGED
    if command_exit == 0 and not isinstance(verify_command(command), VerifyCommand):
        tool = tuple(build_call_arguments(command)[:1])
        if tool in (("cargo",), ("cargo-nextest",)) or isinstance(command_job(command), StepJob):
            selection = PublicationSelection.AVAILABLE

    def publish() -> None:
        publish_files(tree, paths, before, command_exit, selection=selection, captured=captured)

    if first_step.is_gate_placement_exit(command_exit) and command_program(command) in GATE_SCRIPTS:
        first_step.close_gate_preserving_status(publish)
        first_step.close_gate_preserving_status(scope.close)
    else:
        publish()
    return command_exit


def finish_copy_run(args: CopyArguments, descriptor: int) -> int:
    from scripts.lib import build_folders
    from scripts.lib.folder_publication import LockedPublicationHold
    from scripts.copies.copy_run_state import CopyPlacementRetry, CopyRunWait
    from scripts.build_queue import admission_wire, first_step, placement, queue_place
    from scripts.copies import copy_wait

    if descriptor < 3:
        raise CopyError("invalid copy wait descriptor")
    try:
        with os.fdopen(descriptor, encoding="utf-8") as source:
            state = admission_wire.parse_record(source.read(), CopyRunWait)
    except (OSError, ValueError) as error:
        raise CopyError(f"cannot read the copy wait state: {error}") from error
    if state.owner != os.getpid() or Path(__file__).resolve().parents[1] != state.pin:
        raise CopyError("the copy wait state has a different owner or script tree")
    for fd in state.retained:
        os.set_inheritable(fd, False)
    end = os.environ.pop("WAIT_END", "")
    with ExitStack() as scope:
        _ = scope.enter_context(term_ends_run())
        hold = state.publication
        if hold is not None:
            _ = scope.enter_context(build_folders.borrow_publication_hold(
                LockedPublicationHold(frozenset(hold.keys), hold.state, hold.descriptors)))
        _ = scope.enter_context(_command_locks(state.locks))
        admission: first_step.FirstStepAdmission | None = None

        def close_admission() -> None:
            if admission is not None:
                if admission.preserve_exit_status:
                    first_step.close_gate_preserving_status(admission.close)
                else:
                    admission.close()

        with cancellation.defer_cleanup_signals(), cancellation.deferred_stops():
            for release in state.releases:
                cancellation.check()
                _ = scope.callback(build_folders.finish_folder_release, release)
                if state.admission is not None and state.admission.path.parent == release.path:
                    _ = scope.callback(close_admission)
            if state.admission is not None:
                admission = load_copy_admission(state.admission)
        if end == "stopped TERM":
            raise RunTerminated
        if end in ("stopped INT", "stopped HUP"):
            return 130 if end == "stopped INT" else 129
        if state.retry is not None:
            if admission is None or not isinstance(admission.grant, first_step.OwnedGatePlacement):
                raise CopyError("the placement retry has no original gate request")
            request = admission.grant.request
            files = queue_place.PlaceOnceFiles(state.status.with_suffix(".request"), admission.assignment_file)
            try:
                grant = queue_place.read_placement_end(files, end)
                if not isinstance(grant, (admission_wire.Assignment, admission_wire.LocalPlacementGranted)):
                    raise admission_wire.AdmissionUnavailable("the caller left before first-step admission")
                if (not first_step.assignment_matches_request(grant.assignment, request)
                        or grant.assignment.attempt == state.retry.previous_attempt):
                    raise admission_wire.AdmissionUnavailable("the queue did not provide a replacement assignment")
            except (OSError, ValueError, admission_wire.AdmissionUnavailable) as error:
                status = state.retry.gate_status
                if status in (GATE_MACHINE_FAILURE_STATUS, GATE_UNSETTLED_LAUNCH_STATUS):
                    message = f"Gate placement blocked during launch settlement. {error}\n"
                else:
                    status = GATE_PRELAUNCH_REFUSED_STATUS
                    message = f"Gate placement blocked. {error}\n"
                result = subprocess.CompletedProcess(state.command, status, stderr=message)
            else:
                admission.grant = first_step.OwnedGatePlacement(grant, request)
                admission.handoff(state.tree)
                if state.retry.notice:
                    print(state.retry.notice, flush=True)
                start_copy_wait(replace(state, admission=save_copy_admission(admission), retry=None))
        else:
            if end != "ended":
                raise CopyError(f"invalid copy wait result: {end}")
            if (error_file := state.status.with_suffix(".error")).exists():
                raise CopyError(error_file.read_text())
            try:
                result = subprocess.CompletedProcess(state.command, copy_wait.read_status(state.status), stderr="")
            except (OSError, ValueError) as error:
                raise CopyError(f"cannot read the copy command status: {error}") from error
            if admission is not None and isinstance(admission.grant, first_step.OwnedGatePlacement):
                assignment_file = admission.assignment_file
                gate_result = result

                def place_again(request: admission_wire.PlacementRequest) -> NoReturn:
                    previous = admission_wire.read_assignment(assignment_file).assignment
                    notice = ""
                    if gate_result.returncode == GATE_PRELAUNCH_REFUSED_STATUS:
                        refusal = first_step.read_gate_claim_failure(assignment_file, request)
                        reason = {
                            placement.MAC_LINUX_NO_ANSWER: "did not answer",
                            placement.MAC_LINUX_START_UNCONFIRMED: "did not confirm a start",
                        }.get(refusal.reason, refusal.reason)
                        destination = previous.destination
                        notice = (f"placement: retry — {destination.host} ({destination.target}) {reason}. "
                                  "Received a replacement assignment.")
                    retry = CopyPlacementRetry(previous.attempt, gate_result.returncode, notice)
                    saved = replace(state, retry=retry)
                    files = queue_place.PlaceOnceFiles(state.status.with_suffix(".request"), assignment_file)
                    with copy_wait.resume_command(admission_wire.encode_record(saved), state.pin, state.arguments) as (finish, fd):
                        command = queue_place.placement_wait_command(
                            files, request, "the caller left before first-step admission", finish, team_hint=True)
                        copy_wait.place(command, original=state.original, original_args=state.arguments,
                                        retained=(*state.retained, fd))

                result = first_step.run_gate_with_placement(lambda: gate_result, assignment_file,
                                                            admission.grant.request, place_again)
        if admission is not None:
            admission.preserve_exit_status = first_step.is_gate_placement_exit(result.returncode)
        before: list[PublicationCandidates] = [{Path(name): PublicationState[value] if value in PublicationState.__members__
                                               else bytes.fromhex(value) for name, value in group.items()}
                                               for group in state.before]
        return finish_copy_result(result, scope, tree=state.tree, command=state.command,
                                  paths=args.publish, before=before, captured=state.output,
                                  environment=state.environment)


def run_copy(args: CopyArguments, command: Sequence[str], policy: SourcePolicy, merge: MergePolicy, *,
             assignments: Mapping[str, str] | None = None, wait_args: Sequence[str] | None = None,
             wait_for_gate: PreparedGateWait | None = None) -> int:
    """Run verify from a snapshot and other commands under a numbered copy lease."""
    from scripts.lib import build_folders
    from scripts.lib.folder_publication import LockedPublicationHold, publication_hold
    from scripts.copies.copy_run_state import CopyPublicationHold, CopyRunWait
    from scripts.build_queue.admission_records import checked_owner
    from scripts.build_queue import first_step, pending_replacement, placement
    from scripts.build_targets.gate_targets import aws_first_holds, gate_reason_labels

    assignments = assignments or {}
    command = rebase_gate_launcher(command)
    if args.merge_test and not is_test_gate(command):
        raise CopyError(f"{MERGE_TEST_FLAG} requires a test gate")
    run_kind = placement.merge_test_run(os.environ) if args.merge_test else placement.STANDARD_RUN
    program = parse_command_program(command)
    if not isinstance(program, OtherCommand) and program[0] in GATE_SCRIPTS:
        arguments = program[1]
        if "-h" not in arguments and "--help" not in arguments:
            error = first_step.gate_module_mode_error(
                has_modules=any(word == "--module" or word.startswith("--module=") for word in arguments),
                tests_only="--tests-only" in arguments, affected="--affected" in arguments)
            if error:
                raise CopyError(error)
    source = Path(args.repo or "").expanduser().resolve()
    verification = verify_command(command)
    value, run = args.item, None
    if isinstance(verification, VerifyCommand):
        value, run = verify_item_options(verification.arguments, value, run)
    item = resolve_item(value, command, owner=args.owner, run=run,
                        commit=policy.revision if not isinstance(policy, StagedSource) else "",
                        merge_source=source, merge=merge.revision if isinstance(merge, MergeRevision) else "")
    owner = checked_owner(args.owner) if args.owner else caller_owner()
    assignments = {**assignments, **item_environment(item)}
    check_source = gate_command_source_check(command, numbered_copy=True)
    launcher = parse_command_program(command, keep_path=True)
    installed_gate = (check_source is not None and not isinstance(launcher, OtherCommand)
                      and Path(launcher[0]).is_absolute())
    replaces = replaced_runs(args.replaces)
    if replaces and isinstance(verification, VerifyCommand):
        command = [*command, *(word for value in args.replaces for word in ("--replace", value))]
    with ExitStack() as scope:
        # Enter first so the handler stays in place until the queue place and the copy are released.
        scope.enter_context(term_ends_run())
        scope.enter_context(export_item(item))
        starting_directory = Path.cwd()
        releases = scope.enter_context(build_folders.capture_folder_releases()) if wait_args is not None else {}
        original = Path(__file__).resolve()

        def copy_run_code(snapshot: Path) -> None:
            pin = snapshot.parent / "run-code"
            root = original.parents[2]
            with build_folders.hold_path_changes((pin,)):
                _ = shutil.copytree(root / "scripts", pin / "scripts", symlinks=True,
                                    ignore=shutil.ignore_patterns("__pycache__"))
                _ = shutil.copytree(root / "config", pin / "config", symlinks=True)

        prepare_code = copy_run_code if wait_args is not None else None

        def release_source(snapshot: Path) -> None:
            os.chdir(snapshot)
            _ = scope.callback(restore_copy_cwd)
            if os.environ.get("UNIT_DETACHED_RECORD"):
                module = import_module("scripts.agents.detached_runs")
                release = cast(Callable[[], None], module.release_copies_source)
                release()

        def restore_copy_cwd() -> None:
            os.chdir(starting_directory if starting_directory.is_dir() else starting_directory.anchor)

        captured = ""
        if isinstance(verification, VerifyCommand):
            try:
                checkout = git_files.locate(source)
                git_dir = str(checkout.git_dir) if checkout.git_dir != checkout.common_dir else ""
            except git_files.NotACheckout:
                git_dir = ""
            command_use = build_folders.AllocateCommandFolder()
            tree = scope.enter_context(requested_source(source, policy, merge, release=release_source,
                                                        prepare_code=prepare_code, command_use=command_use))
            prepared = DirectCommandCopy(tree)
            environment = {"COPIES_STEP_SOURCE": str(tree), "COPIES_STEP_POOL": str(copy_source(tree)),
                           "COPIES_STEP_REPOSITORY": str(source), "COPIES_STEP_GIT_DIR": git_dir,
                           "COPIES_STEP_OWNER": owner, "COPIES_RUN_PID": str(os.getpid()), "UNIT_DETACHED_RUN": "1"}
            target = tree / "target"
            environment.update(CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(target))
            source_lock = build_folders.build_folder_lock_fd(tree.parent)
            environment["COPIES_STEP_SOURCE_LOCK_FD"] = str(source_lock)
            locks = (*COMMAND_LOCKS.get(), source_lock)
            if args.publish:
                output = tree.parent / "step-output"
                output.mkdir()
                _ = (output / "paths.json").write_text(json.dumps(args.publish))
                captured = environment["COPIES_STEP_OUTPUT"] = str(output)
        else:
            # A host with no /proc refuses --replace before the copy is made.
            pending = direct_replacement(replaces) if replaces else None
            if command_program(command) in GATE_SCRIPTS:
                _ = scope.enter_context(hold_gate_publication(absolute_gate_outputs({**os.environ, **assignments})))
            source_arguments = [part.replace("{tree}", str(source)) for part in command]
            prepares_gate = check_source is not None
            targets = first_step.gate_targets(source_arguments, source)
            no_handoff = False
            if targets.names and not prepares_gate:
                no_handoff = True
                direct = first_step.direct_gate_targets(targets.names)
                other = tuple(name for name in targets.names if name not in direct)
                local = placement.LOCAL_GATE_REASON_LABEL
                with suppress(first_step.FirstStepRefused):
                    local = first_step.local_gate_name()
                reason = f"a gate outside the copy requires {local} or {placement.GUEST_GATE_REASON_LABEL}"
                if not direct or aws_first_holds(conf.read("build_targets"), other):
                    raise CopyError(reason.capitalize())
                targets = targets.restrict(direct, reason, retained_labels=gate_reason_labels(direct))
            prepared = scope.enter_context(_command_copy(owner, source, policy, command, merge=merge,
                                                         gate_targets=targets, no_handoff=no_handoff, check_source=check_source,
                                                         replaces=replaces, prepare_code=prepare_code,
                                                         release_source=release_source,
                                                         place_unnamed_gate=prepares_gate,
                                                         hold_command=True, run_kind=run_kind))
            tree = prepared.tree
            environment = {"PYTHONDONTWRITEBYTECODE": "1", "COPIES_STEP_OWNER": owner,
                           "BUILDLOG_PREPARED_COPY": str(tree)}
            if pending is not None and isinstance(prepared, DirectCommandCopy):
                environment.update(pending_replacement.save(Path.cwd().parent / "pending-replacement.json", pending))
            if is_type_gate(command):
                environment["COPIES_RUN_PID"] = str(os.getpid())
            target = tree / "target"
            locks = COMMAND_LOCKS.get()
        arguments = [part.replace("{tree}", str(tree)) for part in command]
        launcher = parse_command_program(arguments, keep_path=True)
        if not isinstance(launcher, OtherCommand):
            program_path, options = launcher
            script = Path(program_path)
            if (isinstance(verification, VerifyCommand) and script == source / "scripts/direct/verify.sh"):
                arguments[len(arguments) - len(options) - 1] = str(tree / "scripts/direct/verify.sh")
        environment["COPIES_COMMAND_LEASE_FDS"] = ",".join(map(str, locks))
        before = publication_candidates(tree, target, arguments, args.publish)

        if wait_args is not None:
            pin = Path.cwd().parent / "run-code"
            hold = publication_hold.get()
            publication = (CopyPublicationHold(tuple(hold.keys), hold.state, hold.descriptors)
                           if isinstance(hold, LockedPublicationHold) else None)
            retained = tuple(dict.fromkeys((*locks, *build_folders.held_build_folder_descriptors(),
                                           *build_folders.held_publication_descriptors())))
            before_record = tuple({str(path): value.hex() if isinstance(value, bytes) else value.name
                                   for path, value in group.items()} for group in before)
            admission = save_copy_admission(prepared.admission) if isinstance(prepared, AdmittedCommandCopy) else None
            state = CopyRunWait(os.getpid(), original, tuple(wait_args), tuple(arguments), tree, pin / "scripts",
                                captured, pin.parent / "command.status", locks, retained, dict(assignments), environment,
                                before_record, tuple(releases.values()), admission, publication)
            start_copy_wait(state)

        def launch() -> subprocess.CompletedProcess[str]:
            child_environment = {**os.environ, **assignments, **environment}
            _ = child_environment.pop(PREPARED_GATE_FD, None)
            if not (installed_gate or first_step.canonical_gate_command(arguments, tree)):
                return launch_command(arguments, cwd=tree, pass_fds=locks, env=child_environment, text=True)
            return run_prepared_gate(arguments, cwd=tree, descriptors=locks, environment=child_environment,
                                     wait=wait_for_gate)

        if isinstance(prepared, AdmittedCommandCopy):
            result = prepared.admission.run_gate(launch)
        else:
            result = launch()
        return finish_copy_result(result, scope, tree=tree, command=command,
                                  paths=args.publish, before=before, captured=captured, environment=environment)


def run_gate_step(args: CopyArguments, command: Sequence[str]) -> int:
    """Place and run a gate in the caller's prepared checkout."""
    from scripts.lib import build_folders

    source = Path(args.repo or "").expanduser().absolute()
    from scripts.build_queue import admission_client, admission_records, first_step, placement
    from scripts.build_queue.admission_protocol import NoParentReservation
    from scripts.build_targets.gate_targets import parent_reservation

    command, assignments = supervised_command(list(command))
    if command_program(command) not in GATE_SCRIPTS:
        raise CopyError("gate-step requires a gate command")
    if is_type_gate(command):
        require_nightly_type_check()
        assignments["COPIES_RUN_PID"] = str(os.getpid())
    if args.merge_test and not is_test_gate(command):
        raise CopyError(f"{MERGE_TEST_FLAG} requires a test gate")
    run_kind = placement.merge_test_run(os.environ) if args.merge_test else placement.STANDARD_RUN
    item = resolve_item(args.item, command, merge_source=source, commit="HEAD")
    assignments.update(item_environment(item))
    paths = command_write_paths(source, {**os.environ, **assignments})

    def check_checkout() -> None:
        try:
            if (source.resolve(strict=True) != source
                    or not os.path.samestat(source.stat(follow_symlinks=False), os.fstat(checkout_fd))):
                raise ValueError(f"{source}: the gate checkout changed or is an alias")
        except (OSError, ValueError) as error:
            raise build_folders.CommandPublicationRefused(str(error)) from error

    def run() -> subprocess.CompletedProcess[str]:
        check_checkout()
        environment = {**os.environ, **assignments, "BUILDLOG_PREPARED_COPY": str(source)}
        return run_prepared_gate(command, cwd=source, descriptors=descriptors, environment=environment)

    with ExitStack() as held:
        held.enter_context(export_item(item))
        try:
            checkout_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            raise build_folders.CommandPublicationRefused(str(error)) from error
        _ = held.callback(os.close, checkout_fd)
        check_checkout()
        _ = held.enter_context(hold_gate_publication(paths))
        check_checkout()
        try:
            claims = held.enter_context(build_folders.build_folder_use(source))
        except (OSError, ValueError) as error:
            raise build_folders.CommandPublicationRefused(str(error)) from error
        descriptors = tuple(dict.fromkeys((*args.lease_fd, *claims)))
        expanded = [part.replace("{tree}", str(source)) for part in command]
        if check := gate_command_source_check(expanded):
            check(source)
            command = expanded
        with ExitStack() as placement_scope:
            admitted = None
            targets = first_step.gate_targets(command, source)
            if targets.names or isinstance(parent_reservation(tuple(command)), NoParentReservation):
                _ = placement_scope.enter_context(admission_client.declared_step(admission_records.StepPlan(1, 1)))
                admitted = placement_scope.enter_context(first_step.admitted_run(command, source, targets=targets,
                                                                                     run_kind=run_kind))
                admitted.handoff(source)
            if admitted is None:
                result = run()
            else:
                try:
                    result = admitted.run_gate(run, machine_failure_only=True)
                except build_folders.CommandPublicationRefused:
                    admitted.preserve_exit_status = True
                    raise
    if result.stderr:
        _ = sys.stderr.write(result.stderr)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def captured_path(root: Path, number: int, path: Path) -> Path:
    return root / str(number) / path.name


class PublicationState(Enum):
    MISSING = auto()
    DIRECTORY = auto()
    UNREADABLE = auto()


class PublicationSelection(Enum):
    AVAILABLE = auto()
    CHANGED = auto()


def publication_digest(path: Path) -> bytes | PublicationState:
    """Read file contents, or record a directory for publication error reporting."""
    try:
        stats = path.stat()
    except FileNotFoundError:
        return PublicationState.MISSING
    if stat.S_ISDIR(stats.st_mode):
        return PublicationState.DIRECTORY
    if not stat.S_ISREG(stats.st_mode):
        return PublicationState.MISSING
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").digest()


PublicationCandidates = dict[Path, bytes | PublicationState]


def publication_candidates(tree: Path, target: Path, command: Sequence[str],
                           paths: Sequence[str]) -> list[PublicationCandidates]:
    """Record each candidate in target precedence order before the command runs."""
    from scripts.lib import build_folders

    explicit = build_folders.explicit_target_directory(command) if paths else ""
    groups: list[PublicationCandidates] = []
    for word in paths:
        relative = Path(word)
        ordered: list[Path] = []
        if relative.is_relative_to("target"):
            name = relative.relative_to("target")
            if explicit:
                ordered.append(tree / explicit / name)
            ordered.append(target / name)
        ordered.append(tree / relative)
        candidates: PublicationCandidates = {}
        for path in dict.fromkeys(ordered):
            try:
                candidates[path] = publication_digest(path)
            except OSError as error:
                candidates[path] = PublicationState.UNREADABLE
                print(f"copies: publish: {error}", file=sys.stderr)
        groups.append(candidates)
    return groups


def select_publication(candidates: PublicationCandidates, selection: PublicationSelection) -> Path | None:
    """Select the first available or changed candidate in target order."""
    for path, before in candidates.items():
        try:
            if selection is PublicationSelection.AVAILABLE:
                if path.is_file() or path.is_dir():
                    return path
                continue
            after = publication_digest(path)
            if isinstance(after, bytes) and after != before:
                return path
            if after is PublicationState.DIRECTORY and before not in (PublicationState.DIRECTORY, PublicationState.UNREADABLE):
                return path
        except OSError as error:
            print(f"copies: publish: {error}", file=sys.stderr)
    return None


def capture_step_files(output: Path, paths: Sequence[str], before: Sequence[PublicationCandidates]) -> None:
    """Copy changed files while the step holds the numbered copy."""
    for number, (word, candidates) in enumerate(zip(paths, before, strict=True)):
        if Path(word).is_absolute():
            continue
        try:
            source = select_publication(candidates, PublicationSelection.CHANGED)
            if source is None:
                continue
            destination = captured_path(output, number, Path(word))
            destination.parent.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
                pending = Path(temporary.name)
            try:
                _ = shutil.copy2(source, pending)
                _ = pending.replace(destination)
            finally:
                pending.unlink(missing_ok=True)
        except OSError as error:
            print(f"copies: publish: {error}", file=sys.stderr)


def publish_files(tree: Path, paths: Sequence[str], before: Sequence[PublicationCandidates],
                  command_exit: int, *, selection: PublicationSelection, captured: str = "") -> None:
    """Copy requested build files into one scratch folder with a deadline."""
    if not paths:
        return
    from scripts.lib import scratch

    try:
        sources: list[Path] = []
        for number, (path, candidates) in enumerate(zip(paths, before, strict=True)):
            try:
                if captured and (saved := captured_path(Path(captured), number, Path(path))).exists():
                    sources.append(saved)
                elif (built := select_publication(candidates, selection)) is not None:
                    sources.append(built)
                else:
                    print(f"copies: publish: {path} not built", file=sys.stderr)
            except OSError as error:
                print(f"copies: publish: {error}", file=sys.stderr)
        if not sources:
            return
        commit = commit_at(tree, "HEAD")
        repository = repository_name(tree)
        with ExitStack() as cleanup:
            publication = scratch.new(word="gate-binary", throwaway=True)
            _ = cleanup.callback(shutil.rmtree, publication)
            for source in sources:
                destination = publication / source.name
                temporary = publication / f".{source.name}.tmp"
                _ = shutil.copy2(source, temporary)
                _ = temporary.replace(destination)
            write_text_atomic(publication / "manifest.json", json.dumps({
                "repository": repository, "commit": commit, "command_exit": command_exit,
                "files": [source.name for source in sources],
            }) + "\n")
            _ = cleanup.pop_all()
        for source in sources:
            print(f"published: {publication / source.name} {commit}")
    except (CopyError, OSError, scratch.ScratchError) as error:
        print(f"copies: publish: {error}", file=sys.stderr)


def step_owner(source: Path) -> str:
    if str(source) == os.environ.get("COPIES_STEP_SOURCE"):
        return os.environ["COPIES_STEP_OWNER"]
    return source_owner(source)


def source_for_tree(source: Path, tree: str) -> SourcePolicy:
    # Print the tree from the same commit object that supplies the commit ID.
    revisions = git(source, "log", "-1", "--format=%H%n%T", "--no-show-signature", "--no-notes",
                    "--no-decorate", "--no-color", "--encoding=UTF-8", "HEAD", "--").decode().splitlines()
    if len(revisions) != 2:
        raise CopyError(f"{source}: cannot read the HEAD commit and tree")
    head, head_tree = revisions
    return CommittedSource(head) if head_tree == tree else StagedSource(tree)


def run_copy_step(source: Path, args: CopyArguments) -> int:
    """Run the step under a numbered copy's lease."""
    from scripts.lib import build_folders

    command = command_tail(args.command)
    if not command or not args.tree:
        raise CopyError("a copy step needs a tree and command")
    policy = source_for_tree(source, args.tree)
    with standing(step_owner(source), source, policy, step=args.step, hold_command=True) as checkout:
        if args.step == "doc" and staged_tree(source) != args.tree:
            print("verify.sh: the staged tree changed before doc ran; no doc pass record was written.", file=sys.stderr)
            return 77
        if (len(command) >= 5 and command[2:4] == ["--manifest", str(source / "Cargo.toml")]
                and Path(command[1]).name == "prebuild.py"):
            command[3] = str(checkout / "Cargo.toml")
        output = Path(os.environ["COPIES_STEP_OUTPUT"]) if (
            str(source) == os.environ.get("COPIES_STEP_SOURCE") and "COPIES_STEP_OUTPUT" in os.environ
        ) else checkout
        paths: list[str] = []
        if output != checkout:
            try:
                paths = cast(list[str], json.loads((output / "paths.json").read_text()))
            except OSError as error:
                print(f"copies: publish: {error}", file=sys.stderr)
        target = checkout / os.environ.get("CARGO_TARGET_DIR", "target")
        if args.target_file:
            # The caller finds the step's build output here after the lease ends.
            _ = Path(args.target_file).write_text(f"{target}\n")
        before = publication_candidates(checkout, target, command, paths)
        status = build_folders.run_build_command(command, path=checkout, environment=os.environ,
            pass_fds=COMMAND_LOCKS.get(), publication=build_folders.command_publication_hold((checkout,)))
        capture_step_files(output, paths, before)
        return status


def watch_copy_owner(owner: int, verify: int) -> None:
    """Send TERM to verify when the enclosing copies command ends."""
    platform = sys.platform
    if platform != "linux":
        return
    open_pidfd = cast(Callable[[int], int], getattr(os, "pidfd_open"))
    send_pidfd_signal = cast(Callable[[int, int], None], getattr(signal, "pidfd_send_signal"))
    with ExitStack() as descriptors:
        verify_fd = open_pidfd(verify)
        _ = descriptors.callback(os.close, verify_fd)
        try:
            owner_fd = open_pidfd(owner)
        except ProcessLookupError:
            ready = True
        else:
            _ = descriptors.callback(os.close, owner_fd)
            ready = owner_fd in select.select([owner_fd, verify_fd], [], [])[0]
        if ready:
            try:
                send_pidfd_signal(verify_fd, signal.SIGTERM)
            except ProcessLookupError:
                pass


@dataclass(frozen=True)
class RecoveredRemovalAuthority:
    """The receive can retire this authority once the transfer succeeds."""

    name: str
    identity: os.stat_result


class ReceiveAuthorityUnchanged(Enum):
    KEEP = "the receive has no authority to retire"


@dataclass(frozen=True)
class ReceiveContext:
    """Keep the checked directories and authority for the prepared receive."""

    parent: build_folders.AuthorizedRemovalParent
    checkout: build_folders.AuthorizedRemovalParent
    authority: RecoveredRemovalAuthority | ReceiveAuthorityUnchanged

    def finish(self) -> None:
        from scripts.lib import build_folders

        if isinstance(self.authority, RecoveredRemovalAuthority):
            name = self.authority.name
            if not os.path.samestat(self.authority.identity, self.parent.check_entry(name)):
                raise build_folders.RemovalTreeChanged(f"{self.parent.path / name}: the recovery authority changed")
            self.parent.unlink(name)


def receive_metadata(tree: Path, args: CopyArguments) -> None:
    with (mirror_removal_parent(tree) as parent,
          hold_mirror_removal(tree, parent) as (stage, _, _hold),
          _receive_metadata(tree, args, parent, stage) as received):
        received.finish()


@contextmanager
def _receive_metadata(tree: Path, args: CopyArguments, parent: build_folders.AuthorizedRemovalParent, stage: Path
                      ) -> Generator[ReceiveContext]:
    """Recover the saved stage and publish the receiver's intent."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    authority = floor_claims.removal_authority_path(tree).name
    fixed = build_folders.is_fixed_build_folder(tree, parent=parent)
    check_mirror_removal(tree, parent, include_root=not fixed)
    previous: dict[str, object] = {}
    keep_authority = False
    with suppress(FileNotFoundError):
        with parent.open_child(tree.name, parent.check_entry(tree.name)) as child:
            previous = _read_checked_mirror_record(child, floor_claims.MIRROR_RECORD)
    if parent.contains(authority):
        pending = _read_checked_mirror_record(parent, authority)
        if fixed:
            keep_authority = "removal_stage" in pending
        else:
            recover_mirror_stage(tree, pending, parent)
            # A different record identifies a complete replacement.
            if parent.contains(tree.name) and (not previous or previous == pending):
                _remove_mirror_tree(tree, pending, parent, reserved_stage=stage)
            if not previous:
                previous = pending
    with suppress(FileExistsError):
        os.mkdir(tree.name, dir_fd=parent.directory)
    with parent.open_child(tree.name, parent.check_entry(tree.name)) as child:
        mark_mirror(tree, cast(str, previous.get("owner", args.owner)),
                    cast(str, previous.get("repo", args.repository)), args.session,
                    checked_tree=child, last_use=time.time(), process_group=os.getpgrp())
        recovered: RecoveredRemovalAuthority | ReceiveAuthorityUnchanged = ReceiveAuthorityUnchanged.KEEP
        if not keep_authority and parent.contains(authority):
            recovered = RecoveredRemovalAuthority(authority, parent.check_entry(authority))
        yield ReceiveContext(parent, child, recovered)


def receiver_channel_closed(channel: int, lifetime: int) -> bool:
    """Watch for channel closure until the inherited pipe reaches EOF."""
    mode = os.fstat(channel).st_mode
    if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        return False
    if sys.platform == "darwin":
        with closing(select.kqueue()) as queue:
            # The write filter on a read-only pipe reports EOF.
            channel_filter = select.KQ_FILTER_WRITE if stat.S_ISFIFO(mode) else select.KQ_FILTER_READ
            incoming = select.kevent(channel, channel_filter, select.KQ_EV_ADD | select.KQ_EV_CLEAR)
            completion = select.kevent(lifetime, select.KQ_FILTER_READ, select.KQ_EV_ADD | select.KQ_EV_CLEAR)
            _ = queue.control([incoming, completion], 0)
            while True:
                closed = {event.ident for event in queue.control(None, 2) if event.flags & select.KQ_EV_EOF}
                if closed:
                    return channel in closed
    events = select.poll()
    events.register(channel, select.POLLRDHUP)
    events.register(lifetime, select.POLLHUP)
    return any(descriptor == channel for descriptor, _ in events.poll())


def active_process_groups() -> set[int]:
    """Require a complete scan that includes the receiver's own group."""
    try:
        table = subprocess.check_output(["ps", "-A", "-o", "pgid=", "-o", "stat="],
                                        text=True, timeout=REMOTE_MIRROR_PROBE_TIMEOUT_S)
        groups: set[int] = set()
        for row in table.splitlines():
            number, state = row.split()
            if not state.startswith("Z"):
                groups.add(int(number))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise CopyError(f"cannot inspect receiver process groups: {error}") from error
    if os.getpgrp() not in groups:
        raise CopyError("cannot inspect receiver process groups: incomplete process table")
    return groups


def finish_receiver_group(group: int, disconnected: bool) -> bool:
    """Return whether a disconnect interrupted the transfer."""
    from scripts.lib import process_group

    deadline = math.inf
    while group in active_process_groups():
        if time.monotonic() >= deadline:
            raise CopyError(f"cannot confirm the exit of receiver group {group}")
        if deadline == math.inf and (disconnected or receiver_disconnected(0)):
            with suppress(ProcessLookupError):
                process_group.send_process_group(group, signal.SIGKILL)
            deadline = time.monotonic() + process_group.STOP_WAIT_SECONDS
        time.sleep(process_group.LEADER_CHECK_SECONDS)
    return deadline != math.inf


def receiver_disconnected(channel: int) -> bool:
    mode = os.fstat(channel).st_mode
    if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        return False
    if sys.platform == "darwin":
        with closing(select.kqueue()) as queue:
            kind = select.KQ_FILTER_WRITE if stat.S_ISFIFO(mode) else select.KQ_FILTER_READ
            change = select.kevent(channel, kind, select.KQ_EV_ADD)
            return any(event.flags & select.KQ_EV_EOF for event in queue.control([change], 1, 0))
    events = select.poll()
    events.register(channel, select.POLLRDHUP)
    return bool(events.poll(0))


def receiver_lease_keeper(descriptors: tuple[int, ...]) -> subprocess.Popen[bytes]:
    """Keep independent copies of the leases if the receiver cannot prove group exit."""
    from scripts.lib import process_group

    # A zero signal checks for group existence even when ps fails. Never signal a reused ID.
    program = process_group.process_group_signal_source() + """
import os, sys, time
print("ready", flush=True)
line = sys.stdin.buffer.readline()
if line and sys.stdin.buffer.read(1) != b"D":
    group = int(line)
    while True:
        try:
            send_process_group(group, 0)
        except ProcessLookupError:
            break
        except OSError:
            pass
        time.sleep(float(sys.argv[1]))
"""
    keeper = subprocess.Popen([sys.executable, "-IS", "-c", program, str(process_group.LEADER_CHECK_SECONDS)],
                              pass_fds=descriptors, start_new_session=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/")
    assert keeper.stdout is not None and keeper.stdin is not None
    with keeper.stdout:
        if keeper.stdout.readline() != b"ready\n":
            keeper.stdin.close()
            _ = keeper.wait()
            raise CopyError("cannot start the receiver lease keeper")
    return keeper


def run_mirror_receiver(command: list[str], descriptors: tuple[int, ...], environment: dict[str, str]) -> int:
    """Keep the mirror lease through cleanup of the receiver group."""
    from scripts.lib import build_folders
    from threading import Thread
    from scripts.lib import process_group

    reading, writing = os.pipe()
    with (os.fdopen(reading, "rb", buffering=0) as lifetime, os.fdopen(writing, "wb") as inherited,
          build_folders.child_publication_descriptors((), descriptors) as held):
        keeper = receiver_lease_keeper(held)
        assert keeper.stdin is not None
        try:
            with keeper.stdin:
                child = subprocess.Popen(command, pass_fds=(*held, writing), env=environment, process_group=0)
                group = child.pid
                try:
                    _ = keeper.stdin.write(f"{group}\n".encode())
                    keeper.stdin.flush()
                    inherited.close()
                    disconnected = receiver_channel_closed(0, reading)
                    if not disconnected:
                        _ = lifetime.read(1)
                    interrupted = finish_receiver_group(group, disconnected)
                except BaseException:
                    # The unreaped leader reserves the group ID through this signal.
                    with suppress(ProcessLookupError):
                        process_group.send_process_group(group, signal.SIGKILL)
                    Thread(target=child.wait, daemon=True).start()
                    raise
                status = child.wait()
                _ = keeper.stdin.write(b"D")
        except BaseException:
            # EOF without proof leaves the leases with the keeper until the kernel reports no group.
            Thread(target=keeper.wait, daemon=True).start()
            raise
        _ = keeper.wait()
        return 1 if interrupted and status == 0 else status


def is_rsync_receiver(command: list[str]) -> bool:
    return (len(command) > 1 and Path(command[0]).name == "rsync" and command[1] == "--server"
            and "--sender" not in command)


def checked_receiver_executable(command: list[str], tree: Path) -> Path:
    """Find the executable before the receiver can change the destination."""
    executable = shutil.which(command[0]) if command else None
    if executable is None:
        name = command[0] if command else ""
        raise FileNotFoundError(f"{tree}: receiver command is unavailable: {name}")
    return Path(executable).absolute()


def check_rsync_destination(command: list[str], requested: Path, canonical: Path) -> None:
    """Check the destination before a receive can recover an old stage."""
    from scripts.mac_test import floor_claims

    if len(command) < 4 or command[-2] != "." or "." in command[2:-2]:
        raise CopyError(f"{requested}: rsync must name one mirror destination")
    if floor_claims.mirror_local_path(command[-1]) not in (requested, canonical):
        raise CopyError(f"{requested}: rsync names a different mirror destination")


RECEIVER_LAUNCH = """\
import os, sys

descriptor = int(sys.argv[1])
requested, path, executable, *command = sys.argv[2:]
os.fchdir(descriptor)
os.close(descriptor)
if os.getcwd() != path or os.path.realpath(requested) != path:
    sys.exit(f"{requested}: the mirror moved before receiver startup")
os.execv(executable, command)
"""


def pinned_receiver(command: list[str], executable: Path, tree: Path,
                    checkout: build_folders.AuthorizedRemovalParent) -> list[str]:
    """Start the command in the checked checkout."""
    arguments = [*command[:-1], "."] if is_rsync_receiver(command) else command
    return [sys.executable, "-IB", "-c", RECEIVER_LAUNCH, str(checkout.directory),
            str(tree), str(checkout.path), str(executable), *arguments]


@dataclass(frozen=True)
class ReceiveDestination:
    """Keep the verified ancestor open until the receiver has its leases."""

    requested: Path
    canonical: Path
    boundary: Path
    checked_name: Path
    parent: build_folders.AuthorizedRemovalParent

    def receive_names(self) -> tuple[build_folders.PublicationName, ...]:
        names = tuple(name for name in mirror_publication_names(self.requested, self.requested)
                      if name.path == self.canonical)
        if not names:
            raise CopyError(f"{self.requested}: the receiver has no publication name for the move lease")
        return names

    def verify_hold(self, publication: build_folders.PublicationHold) -> None:
        from scripts.lib import build_folders

        if not all(publication.covers(key) for key in build_folders.publication_keys(self.receive_names())):
            raise CopyError(f"{self.requested}: missing move lease")

    def recheck(self) -> None:
        from scripts.lib import build_folders

        self.parent.recheck(self.checked_name)
        if self.requested != self.canonical and self.requested.resolve() != self.canonical:
            raise build_folders.RemovalTreeChanged(f"{self.requested}: the configured mirror root changed")


@contextmanager
def check_receive_destination(tree: Path) -> Generator[ReceiveDestination]:
    """Walk the destination without creating directories or following links."""
    from scripts.lib import build_folders

    canonical, boundary = mirror_removal_location(tree)
    if ".." in tree.parts:
        raise build_folders.RemovalTreeChanged(f"{tree}: a mirror path cannot contain '..'")
    build = build_folders.build_root().absolute().resolve()
    if build.is_relative_to(canonical):
        raise CopyError(f"{tree}: mirror-receive cannot replace the build root")
    if isinstance(boundary, UseConfiguredValue):
        from scripts.lib import folder_publication

        roots = (build, build_folders.inherited_temporary_parent().absolute(),
                 *folder_publication.configured_removal_roots(
                     "scratch", "copies", "workspace", "session", "temporary", "system"))
        configured_root = next((root for root in roots if root in canonical.parents), None)
        if configured_root is None:
            raise build_folders.RemovalTreeChanged(f"{tree}: the mirror is outside the configured roots")
        boundary = configured_root
    with ExitStack() as opened:
        checked_name = canonical
        try:
            parent = opened.enter_context(build_folders.authorized_removal_parent(canonical, root=boundary))
        except FileNotFoundError as error:
            filename = cast(object, error.filename)
            if not isinstance(filename, str):
                raise
            checked_name = Path(filename)
            if checked_name not in canonical.parents:
                raise
            root = boundary if boundary in checked_name.parents else UseConfiguredValue.CURRENT
            parent = opened.enter_context(build_folders.authorized_removal_parent(checked_name, root=root))
        if parent.canonical(checked_name) != checked_name:
            raise build_folders.RemovalTreeChanged(f"{tree}: an unconfigured mirror alias")
        try:
            info = parent.check_entry(checked_name.name)
        except FileNotFoundError:
            pass
        else:
            with parent.open_child(checked_name.name, info):
                pass
        selected = ReceiveDestination(tree, canonical, boundary, checked_name, parent)
        selected.recheck()
        yield selected


@contextmanager
def mirror_receive_parent(destination: ReceiveDestination) -> Generator[build_folders.AuthorizedRemovalParent]:
    """Open the destination parent after the read-only walk."""
    from scripts.lib import build_folders

    destination.recheck()
    if destination.checked_name == destination.canonical:
        yield destination.parent
        return
    tree = destination.canonical
    # Reserve the name before making its missing parents.
    names = mirror_publication_names(destination.requested, destination.checked_name, tree)
    with ExitStack() as opened:
        with build_folders.hold_publication_names(names, extend=True) as publication:
            destination.verify_hold(publication)
            destination.recheck()
            parent = opened.enter_context(
                build_folders.authorized_removal_parent(tree, root=destination.boundary, create=True))
            if parent.canonical(tree) != tree:
                raise build_folders.RemovalTreeChanged(f"{tree}: the mirror parent changed")
        destination.recheck()
        yield parent


@dataclass(frozen=True)
class FixedReceiveAuthorization:
    """Bind a receive to the checkout and fence of its confirmed holder."""

    receipt: Path
    fence: int
    checkout: os.stat_result

    def recheck(self, tree: Path, parent: build_folders.AuthorizedRemovalParent) -> None:
        from scripts.lib import build_folders

        fence = self.receipt.with_suffix(".lock")
        current = parent.check_entry(tree.name)
        if (not build_folders.inherited_flock_matches(self.fence, fence.lstat(), exclusive=True)
                or not fixed_receipt_names_checkout(self.receipt, tree)
                or not os.path.samestat(current, self.checkout)
                or not build_folders.is_fixed_build_folder(tree, parent=parent)):
            raise CopyError(f"{tree}: the confirmed holder checkout changed")


class UnboundReceive(Enum):
    NO_HOLDER = "no fixed receive holder"


def fixed_receipt_names_checkout(receipt: Path, tree: Path) -> bool:
    """Read the confirmed checkout from the holder receipt."""
    descriptor = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        expected = os.fsencode(tree) + b"\n"
        return (stat.S_ISREG(info.st_mode) and os.read(descriptor, len(expected) + 1) == expected
                and os.path.samestat(receipt.lstat(), info))
    finally:
        os.close(descriptor)


def receive_holder(destination: ReceiveDestination) -> FixedReceiveAuthorization | UnboundReceive:
    """Check the exact holder receipt before taking any destination lock."""
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    tree = destination.canonical
    value = os.environ.get(floor_claims.FIXED_RECEIVE_RECEIPT, "")
    if not value:
        parent = destination.parent if destination.checked_name == tree else None
        if ((build_folders.mac_build_host() or tree.name == "mac-linux")
                and build_folders.is_fixed_build_folder(tree, parent=parent)):
            raise CopyError(f"{tree}: a fixed receive needs its confirmed holder receipt")
        return UnboundReceive.NO_HOLDER
    receipt = Path(value)
    state = Path.home().resolve() / ".local/state"
    if not receipt.is_relative_to(state) or receipt.resolve() != receipt or receipt.suffix != ".folder":
        raise CopyError(f"{tree}: invalid fixed receive holder receipt")
    relative = receipt.relative_to(state)
    parts = relative.parts
    if (len(parts) != 4 or parts[:2] != ("mac-test", "dispatch-fences")) and (
            len(parts) != 5 or parts[0] != "build-targets" or parts[2] != "dispatch-fences"):
        raise CopyError(f"{tree}: invalid fixed receive holder receipt")
    if not fixed_receipt_names_checkout(receipt, tree):
        raise CopyError(f"{tree}: the holder receipt names a different checkout")
    if destination.checked_name != tree or destination.requested != tree:
        raise CopyError(f"{tree}: the confirmed holder checkout is unavailable")
    fence = receipt.with_suffix(".lock")
    identity = fence.lstat()
    if stat.S_ISREG(identity.st_mode):
        for descriptor in floor_claims.inherited_mirror_descriptors():
            if build_folders.inherited_flock_matches(descriptor, identity, exclusive=True):
                authorization = FixedReceiveAuthorization(receipt, descriptor, destination.parent.check_entry(tree.name))
                authorization.recheck(tree, destination.parent)
                return authorization
    raise CopyError(f"{tree}: the fixed receive has no held dispatch fence")


class RetryExclusiveReceive(Exception):
    """The remote launcher must release its inherited shared descriptor before recovery."""

    def __init__(self, descriptor: int) -> None:
        super().__init__("recovery needs the exclusive group lease")
        self.descriptor: int = descriptor


def _receive_mirror(tree: Path, args: CopyArguments, command: list[str]) -> int:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    mode = build_folders.MacMirrorHold.SHARED
    while True:
        executable = checked_receiver_executable(command, tree)
        with check_receive_destination(tree) as destination:
            if is_rsync_receiver(command):
                check_rsync_destination(command, tree, destination.canonical)
            holder = receive_holder(destination)
            _ = active_process_groups()
            try:
                return _receive_at_destination(destination, args, command, executable, holder, mode)
            except RetryExclusiveReceive as retry:
                # Close only the launcher copy. Another owner must still block recovery.
                keep = [str(fd) for fd in floor_claims.inherited_mirror_descriptors() if fd != retry.descriptor]
                os.environ[floor_claims.MIRROR_LEASE_FDS] = ",".join(keep)
                os.close(retry.descriptor)
                mode = build_folders.MacMirrorHold.EXCLUSIVE


def _receive_at_destination(destination: ReceiveDestination, args: CopyArguments, command: list[str],
                            executable: Path, holder: FixedReceiveAuthorization | UnboundReceive,
                            mode: build_folders.MacMirrorHold) -> int:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    tree = destination.requested
    authority = floor_claims.removal_authority_path(tree).name
    checked_parent = destination.parent if destination.checked_name == destination.canonical else None
    recover = checked_parent is not None and checked_parent.contains(authority)
    while True:
        with ExitStack() as opened:
            destination.recheck()
            floor = opened.enter_context(build_folders.mac_mirror_hold(
                tree, mode, removal_parent=checked_parent))
            if mode is build_folders.MacMirrorHold.EXCLUSIVE and not isinstance(floor, int):
                raise CopyError(f"{tree}: the recovery group changed")
            if isinstance(floor, int) and recover and mode is build_folders.MacMirrorHold.SHARED:
                if floor in floor_claims.inherited_mirror_descriptors():
                    if not build_folders.inherited_flock_held(floor, exclusive=True):
                        raise RetryExclusiveReceive(floor)
                else:
                    _ = opened.enter_context(build_folders.mac_mirror_hold(
                        tree, build_folders.MacMirrorHold.UPGRADE, shared=floor, removal_parent=checked_parent))
            parent = opened.enter_context(mirror_receive_parent(destination))
            parent.recheck(destination.canonical)
            fixed = build_folders.is_fixed_build_folder(tree, parent=parent)
            enclosing, name = opened.enter_context(_mirror_lease_parent(tree, parent))
            stage, _, publication = opened.enter_context(hold_mirror_removal(tree, parent, enclosing.path / name))
            destination.verify_hold(publication)
            _ = opened.enter_context(build_folders.use_selected_removal_parent(tree, parent))
            _ = opened.enter_context(local_mirror_lease(tree, args.session, create_tree=False,
                                                       ignore_system_processes=True))
            with mirror_metadata_locks(tree, parent=parent):
                if isinstance(floor, int) and not recover and parent.contains(authority):
                    recover = True
                    continue
                destination.recheck()
                parent.recheck(destination.canonical)
                if isinstance(holder, FixedReceiveAuthorization):
                    holder.recheck(tree, parent)
                elif fixed and (build_folders.mac_build_host() or tree.name == "mac-linux"):
                    raise CopyError(f"{tree}: a fixed receive needs its confirmed holder receipt")
                received = opened.enter_context(_receive_metadata(tree, args, parent, stage))
            checkout = received.checkout
            descriptors = COMMAND_LOCKS.get()
            if fixed:
                descriptors = (*descriptors, *floor_claims.inherited_mirror_descriptors())
            if isinstance(floor, int):
                descriptors = (*descriptors, floor)
            descriptors = tuple(dict.fromkeys((*descriptors, *publication.descriptors)))
            environment = {**os.environ, floor_claims.MIRROR_LEASE_FDS: ",".join(map(str, descriptors))}
            _ = environment.pop(floor_claims.MIRROR_REFUSAL_KEY, None)
            _ = environment.pop(floor_claims.FIXED_RECEIVE_RECEIPT, None)
            launch = pinned_receiver(command, executable, tree, checkout)
            status = run_mirror_receiver(launch, (*descriptors, checkout.directory), environment)
            if status == 0:
                destination.recheck()
                checkout.recheck(checkout.path / floor_claims.MIRROR_RECORD)
                if isinstance(received.authority, RecoveredRemovalAuthority):
                    with mirror_metadata_locks(tree, parent=parent):
                        received.finish()
            return status


def mirror_run(args: CopyArguments) -> int:
    from scripts.lib import build_folders
    from scripts.mac_test import floor_claims

    tree = floor_claims.mirror_local_path(args.path)
    command = command_tail(args.command)
    if not command:
        raise CopyError("remote mirror requires a command")
    if args.action == "mirror-receive":
        return _receive_mirror(tree, args, command)
    with ExitStack() as leases:
        floor = leases.enter_context(build_folders.mac_mirror_hold(tree, build_folders.MacMirrorHold.SHARED))
        fetch = leases.enter_context(hold_fetch_cleanup(tree, args.clear_fetch)) if args.clear_fetch else None
        # The command can take its own hold on a child of the checkout.
        _ = leases.enter_context(local_mirror_lease(tree, args.session, ignore_system_processes=True,
                                                   hold_tree=False))
        with mirror_metadata_locks(tree):
            mark_mirror(tree, args.owner, args.repository, args.session,
                        last_use=time.time(), process_group=os.getpgrp())
        descriptors = tuple(dict.fromkeys((*COMMAND_LOCKS.get(), *floor_claims.inherited_mirror_descriptors())))
        if isinstance(floor, int) and floor not in descriptors:
            descriptors = (*descriptors, floor)
        environment = {**os.environ, floor_claims.MIRROR_LEASE_FDS: ",".join(map(str, descriptors))}
        _ = environment.pop(floor_claims.MIRROR_REFUSAL_KEY, None)
        if fetch is not None:
            _clear_leased_fetch(tree, *fetch, descriptors)
        with build_folders.child_publication_descriptors((), descriptors) as inherited:
            return subprocess.run(command, pass_fds=inherited, env=environment).returncode


class CopyParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        raise CopyError(message)


class CopyArguments(argparse.Namespace):
    host: str = ""
    shell_lease: bool = False
    path: str = ""
    repository: str = ""
    session: str = ""
    action: str = ""
    owner: str = ""
    clear_fetch: str = ""
    cleanup_token: str = ""
    cleanup_machine: str = ""
    check: bool = False
    repo: str | None = None
    commit: str = ""
    item: str | None = None
    session_dir: Path | None = None
    apply_uncommitted: str | None = None
    merge: str | None = None
    publish: list[str] = []
    targets: str = ""
    merge_test: bool = False
    replaces: list[str] = []
    lease_fd: list[int] = []
    command: list[str] = []
    source: str = ""
    task: str = ""
    until: str = ""
    name: str = "hana"
    episode: str = ""
    since: float = 0
    step: str = "hold"
    tree: str = ""
    target_file: str = ""
    deadline: float = 0
    pid: int = 0
    verify_pid: int = 0
    scratch: bool = False
    copy: str = ""
    not_needed: list[str] = []
    branch: str = TYPE_CHECK_BRANCH
    production: str = ""


def removal_allowance_seconds() -> float:
    value = os.environ.get(MIRROR_REMOVAL_DEADLINE_ENV)
    if value is None:
        return load_config().git_timeout_seconds
    message = f"{MIRROR_REMOVAL_DEADLINE_ENV}: expected a finite positive allowance"
    try:
        allowance = float(value)
    except ValueError as error:
        raise CopyError(message) from error
    if not math.isfinite(allowance) or allowance <= 0:
        raise CopyError(message)
    return allowance


def parse_copy_arguments(argv: list[str] | None) -> CopyArguments:
    parser = CopyParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("mirror-receive", "mirror-use", "mirror-remove"):
        remote = commands.add_parser(action)
        if action == "mirror-remove":
            _ = remote.add_argument("--host", default="")
            _ = remote.add_argument("--cleanup-token", default="")
            _ = remote.add_argument("--cleanup-machine", default="")
            _ = remote.add_argument("--check", action="store_true")
        _ = remote.add_argument("--path", required=True)
        _ = remote.add_argument("--owner", required=True)
        _ = remote.add_argument("--repository", required=True)
        _ = remote.add_argument("--session", required=True)
        if action == "mirror-use":
            _ = remote.add_argument("--clear-fetch", default="")
        if action != "mirror-remove":
            _ = remote.add_argument("command", nargs=argparse.REMAINDER)
    for action in ("register-remote", "unregister-remote"):
        registry = commands.add_parser(action)
        _ = registry.add_argument("--host", required=True)
        _ = registry.add_argument("--path", required=True)
        if action == "register-remote":
            _ = registry.add_argument("--owner", required=True)
            _ = registry.add_argument("--repository", required=True)
            _ = registry.add_argument("--session", required=True)
            _ = registry.add_argument("--shell-lease", action="store_true")
    clone_command = commands.add_parser("clone", help="create a task-owned test clone")
    _ = clone_command.add_argument("source")
    ends = clone_command.add_mutually_exclusive_group()
    _ = ends.add_argument("--task", default="")
    _ = ends.add_argument("--until", default="")
    _ = clone_command.add_argument("--name", default="hana")
    _ = clone_command.add_argument("--owner", default="")
    _ = clone_command.add_argument("--repository", default="")
    _ = clone_command.add_argument("--session", default="")
    run = commands.add_parser("run", help="run a command in a private source copy")
    gate = commands.add_parser("gate-step", help="place a gate in a prepared checkout")
    _ = gate.add_argument("--repo", required=True)
    _ = gate.add_argument("--item", metavar="LNNNN")
    _ = gate.add_argument(MERGE_TEST_FLAG, action="store_true")
    _ = gate.add_argument("--lease-fd", action="append", type=int, default=[])
    _ = gate.add_argument("command", nargs=argparse.REMAINDER)
    hold = commands.add_parser("hold", help="run a step in a numbered copy or hold a remote source copy")
    _ = hold.add_argument("--repo", required=True)
    _ = hold.add_argument("--tree", default="")
    _ = hold.add_argument("--step", default="hold")
    _ = hold.add_argument("--target-file", default="",
                          help="write the copy's Cargo target folder to this file before the step")
    _ = hold.add_argument("--scratch", action="store_true")
    _ = hold.add_argument("command", nargs=argparse.REMAINDER)
    snapshot_tree = commands.add_parser("snapshot-tree")
    _ = snapshot_tree.add_argument("--repo", required=True)
    watch_owner = commands.add_parser("watch-owner")
    _ = watch_owner.add_argument("--pid", type=int, required=True)
    _ = watch_owner.add_argument("--verify-pid", type=int, required=True)
    remove = commands.add_parser("remove", help="remove the caller's idle standing trees")
    _ = run.add_argument("--repo", required=True)
    _ = remove.add_argument("--repo")
    _ = remove.add_argument("--copy", default="", metavar="PATH",
                            help="remove an owned numbered copy, leftover folder pair, ended test run or empty copy parent")
    _ = remove.add_argument("--not-needed", nargs="+", action="extend", default=[], metavar="COMMIT",
                            help="with --copy, give the full hash of each listed commit to discard")
    _ = run.add_argument("--commit", required=True)
    _ = run.add_argument("--item", metavar="LNNNN")
    _ = run.add_argument("--owner", default="", help="select a fixed owner or staff member ID")
    _ = run.add_argument("--apply-uncommitted")
    _ = run.add_argument("--merge")
    _ = run.add_argument(MERGE_TEST_FLAG, action="store_true", help="mark a test gate as a merge test run (List 1670)")
    _ = run.add_argument("--replace", action="append", default=[], metavar="RUN_NUMBER", dest="replaces",
                         help="replace a waiting run of your unit and keep the earliest place; the start message shows the number (List 590)")
    _ = run.add_argument("--publish", action="append", default=[], metavar="PATH",
                         help="copy a built relative path into a scratch folder")
    _ = run.add_argument("command", nargs=argparse.REMAINDER)
    _ = commands.add_parser("list", help="list standing trees and their busy state")
    types = commands.add_parser("basedpyright", help="type check origin/<branch> through the queue")
    _ = types.add_argument("--repo", required=True)
    _ = types.add_argument("--item", metavar="LNNNN")
    _ = types.add_argument("--branch", default=CopyArguments.branch)
    _ = types.add_argument("--production", required=True, help="the production staff id or name that gets a red")
    _ = types.add_argument("--owner", default="", help="select a fixed owner or staff member ID (default: nightly)")
    item = commands.add_parser("resolve-item", help="resolve the List item for a build command")
    _ = item.add_argument("--item", metavar="LNNNN")
    _ = item.add_argument("--session-dir", type=Path)
    return parser.parse_args(argv, namespace=CopyArguments())


def run_type_check(args: CopyArguments) -> int:
    """Type check the advertised branch commit through the queue. Tell the owner if the run gives no result."""
    from scripts.build_queue.admission_records import default_owner
    from scripts.production import nightly_run
    from scripts.production.gate_modules import GateRefused

    require_nightly_type_check()

    def tell(reason: str) -> None:
        nightly_run.tell_not_run(args.branch, args.production, reason)

    source = Path(args.repo or "").expanduser().resolve()
    try:
        ref = f"refs/heads/{args.branch}"
        _ = nightly_run.git(source, "check-ref-format", ref)
        reply = nightly_run.git(source, "ls-remote", "origin", ref, strip_output=False)
        commit, _, advertised_ref = reply.removesuffix("\n").partition("\t")
        if advertised_ref != ref or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise GateRefused(f"nightly git ls-remote: expected one full commit ID for origin {ref}")
        _ = nightly_run.git(source, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune", "--refmap=",
                            "--no-recurse-submodules", "origin", commit)
        args.owner = args.owner or fallback_owner("nightly")
        command = list(type_check_command(args.branch, args.production))
        # A timer job says no owner, so the queue refuses its steps; the run names its own owner.
        with default_owner(args.owner):
            status = run_copy(args, command, CommittedSource(commit), NO_MERGE)
    except GateRefused as error:
        tell(nightly_run.not_run_reason(error))
        raise CopyError(str(error)) from error
    except (Exception, KeyboardInterrupt) as error:
        tell(nightly_run.not_run_reason(error) if isinstance(error, Exception) else "interrupted by SIGINT")
        raise
    # The gate reports its own pass, red or failure. Another exit, such as a placement exit, gives no result.
    if status not in (0, 1):
        tell(f"The type check ended with exit {status}")
    return status


# A successful start or a failed pin transfer ends the call.
DETACH_END_STATUSES = (0, 125, 126)
# detached_runs.py start exit 3: the caller is not a worker, unit director or showrunner.
RUN_ATTACHED_STATUS = 3


def detach_run(arguments: list[str]) -> int | None:
    """Start a run that a Claude session typed again under detached_runs.py (List 1079).

    A session stop (a move, a restart) ends every command in the session's shell; a detached run keeps
    its queue place and sends its result to the session. Codex workers detach their runs themselves.
    Return the exit status of this call, or None when the run stays attached here.
    """
    from scripts.lib import session_call

    if (os.environ.get("UNIT_DETACHED_RUN") or os.environ.get("CODEX_THREAD_ID")
            or not os.environ.get("CLAUDE_CODE_SESSION_ID") or not session_call.typed_by_session(os.getpid())):
        return None
    scripts = Path(__file__).resolve().parents[1]
    python = str(scripts / "lib" / "py")
    label: list[str] = []
    words = iter(arguments)
    for word in words:
        if word == "--":
            label.extend((word, *words))
            break
        if word == "--replace":
            _ = next(words, None)
        elif not word.startswith("--replace="):
            label.append(word)
    status = subprocess.run([python, str(scripts / "agents" / "detached_runs.py"), "start",
                             "--label", f"copies.py {shlex.join(label)}",
                             "--", python, str(Path(__file__).resolve()), *arguments]).returncode
    if status in DETACH_END_STATUSES:
        return status
    if status != RUN_ATTACHED_STATUS:
        print(f"copies: detached_runs.py could not detach this run (exit {status}); running attached", file=sys.stderr)
    return None


def _descriptor_open(descriptor: int) -> bool:
    try:
        _ = os.fstat(descriptor)
    except OSError:
        return False
    return True


@contextmanager
def recorder_source_publication(source: Path, *, when_passed: bool = False) -> Generator[None]:
    """Use the source hold passed by Verify.

    With when_passed, a caller that did not inherit the lease descriptors takes its own names.
    """
    if str(source) != os.environ.get("COPIES_STEP_SOURCE"):
        yield
        return
    from scripts.lib import build_folders

    try:
        descriptors = tuple(int(fd) for fd in os.environ.get("COPIES_COMMAND_LEASE_FDS", "").split(",") if fd)
    except ValueError as error:
        raise build_folders.CommandPublicationRefused("invalid command lease descriptors") from error
    if when_passed and not all(_descriptor_open(fd) for fd in descriptors):
        yield
        return
    hold = build_folders.inherited_publication_hold((source,), descriptors)
    with build_folders.borrow_publication_hold(hold), _command_locks(descriptors):
        _ = build_folders.command_publication_hold((source,))
        yield


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_copy_arguments(argv)
        if argv is None and args.action == "run":
            from scripts.copies import copy_wait

            if resumed := os.environ.pop(copy_wait.RESUME_FD, ""):
                return finish_copy_run(args, int(resumed))
        if args.action in ("register-remote", "unregister-remote"):
            if args.action == "unregister-remote":
                unregister_remote(args.host, args.path)
            else:
                mirror = RemoteMirror(args.owner, SelectedRepository(args.repository), args.host, args.path, args.session)
                if args.shell_lease:
                    remote_copy_records.remote_registry().mkdir(parents=True, exist_ok=True)
                    print(remote_lease_path(mirror))
                else:
                    register_remote(mirror)
            return 0
        if args.action == "hold":
            if not args.tree:
                raise CopyError("hold requires --tree. Run verify.sh again.")
            source = Path(os.path.abspath(Path(args.repo or "").expanduser()))
            if not args.scratch:
                # A step can run in a systemd scope that did not inherit the run's lease descriptors.
                with recorder_source_publication(source, when_passed=True):
                    return run_copy_step(source.resolve(), args)
            with recorder_source_publication(source):
                repo = source.resolve()
                policy = source_for_tree(repo, args.tree)
                with requested_source(repo, policy, NO_MERGE) as checkout:
                    if command := command_tail(args.command):
                        return subprocess.run(command, cwd=checkout).returncode
                    print(checkout, flush=True)
                    _ = sys.stdin.read(1)
            return 0
        if args.action == "snapshot-tree":
            source = Path(args.repo or "").expanduser().resolve()
            tree = staged_tree(source, include_worktree=True)
            print(tree, treekey.committed_tree_key(tree.encode("ascii")), git(source, "rev-parse", "HEAD^{tree}").decode().strip())
            return 0
        if args.action == "watch-owner":
            watch_copy_owner(args.pid, args.verify_pid)
            return 0
        if args.action == "mirror-remove":
            return mirror_remove(args)
        if args.action in ("mirror-receive", "mirror-use"):
            return mirror_run(args)
        if args.action == "clone":
            from scripts.build_queue.admission_records import checked_owner
            from scripts.lib import scratch

            task = scratch.parsed_until(args.until) if args.until else args.task
            owner = checked_owner(args.owner) if args.owner else ""
            if not owner:
                try:
                    owner = caller_owner()
                except CopyError:
                    pass
            source = Path(args.source)
            session = args.session
            if not args.owner and not session:
                session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
            if owner:
                refuse_dead_clones(owner, source)
            repository = args.repository or clone_repository(source)
            checkout = clone(source, task, args.name, owner=owner, repository=repository, session=session,
                             register_mirror=bool(args.owner))
            print(checkout)
            return 0
        if args.action == "run":
            command, assignments = supervised_command(args.command)
            if not command:
                raise CopyError("run requires a command after --")
            if is_type_gate(command):
                require_nightly_type_check()
            policy: SourcePolicy = (WorktreeSource(args.commit, args.apply_uncommitted) if args.apply_uncommitted else
                                    CommittedSource(args.commit))
            merge: MergePolicy = MergeRevision(args.merge) if args.merge else NoMerge()
            detached = detach_run(sys.argv[1:] if argv is None else argv)
            if detached is not None:
                return detached
            wait_args = sys.argv[1:] if argv is None and sys.platform == "linux" else None
            return run_copy(args, command, policy, merge, assignments=assignments, wait_args=wait_args)
        if args.action == "gate-step":
            from scripts.lib import build_folders

            try:
                with term_ends_run():
                    return run_gate_step(args, args.command)
            except (build_folders.CommandPublicationRefused, build_folders.PublicationNameHeld) as error:
                print(f"copies: {error}", file=sys.stderr)
                return GATE_PRELAUNCH_REFUSED_STATUS
        if args.action == "basedpyright":
            return run_type_check(args)
        if args.action == "resolve-item":
            item = resolve_item(args.item, run=args.session_dir)
            print(item.item or "MISSING", item.source)
            return 0
        if args.action == "list":
            list_trees()
        elif args.copy:
            remove_numbered_copy(Path(os.path.abspath(Path(args.copy).expanduser())), not_needed=args.not_needed)
        elif args.not_needed:
            raise CopyError("--not-needed applies to one copy; name it with --copy")
        else:
            scope = (ALL_REPOSITORIES if args.repo is None else
                     SelectedRepository(repository_name(Path(args.repo).expanduser().resolve())))
            owner = caller_owner_row()
            selected = False

            def report_selection(path: str) -> None:
                nonlocal selected
                selected = True
                print(f"selected {path}")

            release_unit_copies(owner.name, None if args.repo is None else Path(args.repo).expanduser().resolve(),
                                on_selected=report_selection)
            remove_trees(str(owner.id), scope, on_selected=report_selection)
            if not selected:
                print("No copies selected. Use copies.py remove --copy PATH to request a specific copy.")
    except RunTerminated:
        print("copies: stopped by TERM; the run left the queue and freed its copy", file=sys.stderr)
        return TERMINATED_EXIT
    except MirrorClaimRefused as error:
        from scripts.mac_test import floor_claims

        print(f"copies: {error}", file=sys.stderr)
        key = os.environ.get(floor_claims.MIRROR_REFUSAL_KEY, "")
        if re.fullmatch(r"[0-9a-f]{32}", key):
            print(f"{floor_claims.MIRROR_REFUSAL_RESULT}{key} {json.dumps(error.holder_fields)}",
                  file=sys.stderr, flush=True)
        return error.exit_code
    except SystemExit:
        raise
    except (CopyError, FirstStepRefused) as error:
        print(f"copies: {error}", file=sys.stderr)
        return error.exit_code
    except _reported_errors() as error:
        print(f"copies: {error}", file=sys.stderr)
        return COPY_ERROR_STATUS
    return 0


def _reported_errors() -> tuple[type[Exception], ...]:
    """Load the folder errors only for failures outside the command parser."""
    from scripts.lib import build_folders, scratch
    from scripts.lib.build_copies import CopyGitFailure

    return (OSError, git_files.GitFilesError, scratch.ScratchError, build_folders.InvalidFolderForm,
            build_folders.CommandPublicationRefused, CopyGitFailure, conf.Unusable, subprocess.SubprocessError)


if __name__ == "__main__":
    raise SystemExit(main())
