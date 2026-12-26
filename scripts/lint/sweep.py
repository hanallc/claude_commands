#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Measure build output and list folders for review.

The workspace assessment compares Cargo output with its configured budget.
The floor assessment measures available space and reports the shortfall.
Cargo output outside the declared forms goes on a manual review list.

The guard approves whole build folders from the declared forms.
The list orders these folders by their last recorded use.
Review the list and pass its SHA-256 to removal_guard.py to remove a folder.
The guard checks the folder, its maker, and its locks again at removal.

Use prove <rule> <list> <list> <list> for each rule in proof_rules().
Each rule needs its own proof record and approval before removal.
Use --target-dir to assess one named folder.
Use --floor-only to omit workspace assessment.
Use --dry-run to print the assessment without writing a list.
Use rebuilds --days N to report cold rebuild costs from the recorded history.
Use first-run <kind> to show nate one kind, approve --words after nate's typed yes, and stop <kind> to switch it off.
Use hand-check <path> before a removal by hand: exit 0 lets the path go, exit 1 prints why it stays.
A kept target folder also lists its parts that no later build reads; hand-check each part before its removal.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
from heapq import heapify, heappop, heappush
import io
import json
import math
import os
import pwd
import re
import resource
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid

if __name__ == "__main__":
    sys.modules["scripts.lint.sweep"] = sys.modules[__name__]
    if sys.argv[1:2] == ["--unused-folders"]:
        from scripts.lib import code_pin

        code_pin.record_run_start("lint sweep")

from collections import deque
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout, suppress
from contextvars import ContextVar
from copy import copy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from functools import cache, cached_property
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, BinaryIO, Literal, NoReturn, TypeGuard, cast

from scripts.alerts import switch
from scripts.buildlog import filesystem
from scripts.buildlog.filesystem import (
    FilesystemFloor as FilesystemFloor, InodeKey as InodeKey, directory_blocks as directory_blocks,
    floor_bytes as floor_bytes, output_device as output_device,
)
from scripts.message import send_budget, send_result, session_send
from scripts.message.session_send import session_send_argv
from scripts.lib import checkout_safety, file_lock, process_group
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.file_lock import PROC_LOCKS as PROC_LOCKS
from scripts.lib import build_folders, conf, finished_output, git_files, removal_approval, removal_guard, removal_proof
from scripts.lib import build_folder_lock, folder_publication, target_leftovers
from scripts.lib.judged_outputs import JudgedOutputs, in_turn, save_turn
from scripts.production import duty_alert, retired_units, staff
from scripts.worktree import finished_worktrees, worktree_records, worktrees
from scripts.lib.display_text import display_field
from scripts.lib.free_space import free_bytes as free_bytes
from scripts.lib.cancellation import CANCELLATION_SIGNALS
from scripts.lib.finished_output import (
    BuildProcessScanUnavailable,
    BuildHoldTarget as BuildHoldTarget, ConfirmedDeletion as ConfirmedDeletion,
    DELETED_SUFFIX as DELETED_SUFFIX, DOC_DIR as DOC_DIR, DOC_LOCK_NAME as DOC_LOCK_NAME,
    FINGERPRINT_DIR as FINGERPRINT_DIR,
    HASHED_DIRS as HASHED_DIRS, INCREMENTAL_DIR as INCREMENTAL_DIR, LOCK_NAMES as LOCK_NAMES,
    MAC_BUILD_PS as MAC_BUILD_PS, MAC_BUILD_PS_TIMEOUT as MAC_BUILD_PS_TIMEOUT,
    LeasedCargoGroup as LeasedCargoGroup, PendingUnlink as PendingUnlink,
    TargetLockBusy as TargetLockBusy, TargetLocksAcquired as TargetLocksAcquired, TargetOwner as TargetOwner,
    TargetOwnerIndex as TargetOwnerIndex, TargetUse as TargetUse, UnconfirmedReclaim as UnconfirmedReclaim,
    UnobservedHolderStart, finite_number, folder_file_blocks, form_last_used, lock_trees as lock_trees,
    mac_build_process_use as mac_build_process_use, mac_process_table_use, NoBuildProcessUse as NoBuildProcessUse,
    read_mac_process_table, read_target_deletes as read_target_deletes, record_sweep_removal,
    release as release, remove_checked_entry as remove_checked_entry, removed_entry_account,
    RUSTC_INFO as RUSTC_INFO, target_deletes_path as target_deletes_path, target_lock_paths, try_lock as try_lock,
    unused_cutoff,
)
from scripts.lib.process_failure import failure_detail
from scripts.lib.target_units import profile_folders
from scripts.lib.process_start import ProcessStart, Started, proc_table_start, process_start
from scripts.lib.user_zone import user_zone  # noqa: E402
if TYPE_CHECKING:
    from scripts.lint import session_sweep
    from scripts.lint import tmp_sweep
    from scripts.copies import copies
    from scripts.lib import scratch
    from scripts.lib.atomic_file import write_text_atomic
    from scripts.buildlog import record, store
    from scripts.buildlog.repository import GIT_DIR, repo_name as repo_name
    from scripts.buildlog.step_outputs import (AbsoluteRecordedRoot, KnownStepStart, RecordedStepOutput, RecordedStepOutputs,
                                              TargetFolderOverride, recorded_output_roots)
    from scripts.notify.push_texts import RenderedPush
    from scripts.notify import review
else:
    from scripts.copies import copies
    from scripts.lib import scratch
    from scripts.lib.atomic_file import write_text_atomic
    from scripts.buildlog import store
    from scripts.buildlog.repository import GIT_DIR, repo_name as repo_name
    from scripts.buildlog.step_outputs import (AbsoluteRecordedRoot, KnownStepStart, RecordedStepOutput, RecordedStepOutputs,
                                              TargetFolderOverride, recorded_output_roots)

from scripts.lib.conf import UseConfiguredValue
from scripts.lib import cargo_output, copy_record
from scripts.lib.cargo_output import CargoOutputRoots, CargoOutputUnavailable, read_cargo_output_roots
from scripts.mac_test import floor_claims
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.lib.sizes import GIB, MIB, gib, mib, size_bytes

DAY_SECONDS = 86_400
BUDGET_ENV = "LINT_SWEEP_BUDGET_GIB"
BUDGET_KEY = "sweep_budget_gib"
DOC_INDEX_ENV = "LINT_SWEEP_DOC_INDEX_MIB"
# The cross-crate stores every rustdoc run reads and rewrites at its end.
MERGE_DIRS = ("search.index", "trait.impl", "type.impl")
TARGET_DIR_FLAG = "--target-dir"
# natedev's installed ~/.claude reflog first contains 2ae242c18 at this time:
# 1548db836 HEAD@{2026-11-05T03:31:36-05:00}: merge 1548db8365b32844fb8543dcaa73cfa14a2b8d20: Fast-forward
TARGET_OVERRIDE_RECORDER_CUT = datetime(2026, 11, 5, 8, 31, 36, tzinfo=UTC)
PROC_DIR = "/proc"
BUILD_DIR = "build"
# Cargo's newer layout keeps a build script unit in build/<package>/<hash>/, with this fingerprint folder inside.
UNIT_FINGERPRINT_DIR = "fingerprint"
# The hashed directory a unit's own file stays in, and the directory, relative
# to the build tree, that cargo copies it up into.
COPY_DIRS = {"deps": "", "examples": "examples"}
DEP_INFO_SUFFIX = ".d"
# A dep-info file's first line starts with the output it describes.
# target/debug, target/<triple>/debug, target/<custom>/<triple>/debug.
RECENT_KEY = "recent_minutes"
FLOOR_LOCK_ALERT_KEY = "floor_lock_alert_minutes"
FLOOR_ONLY_FLAG = "--floor-only"
NIGHTLY_SWEEP_ALERT = 63
USE_STAMP = scratch.USE_STAMP
# Every cargo target directory on natedev was under one of these (2026-10-21). ~/.cache came in when
# 421 GiB of idle targets under ~/.cache/trace-targets, where hana_catalyst agents point
# CARGO_TARGET_DIR, had stayed unseen. ~/.cache/sccache holds no .rustc_info.json and no cargo
# cache tag, so is_cargo_target never takes it.
# Claude Code keeps each session's scratch (scratchpad/, tasks/) in <root>/<project>/<session id>/,
# where <project> is the session's working directory with every / as -.
# A phone push stays under this many characters (test_push_texts pins it for every catalog example).
# The page names at most this many paths.
# Three trace-driven sweeps on 2026-10-04 followed about 30 GiB of unexplained
# loss each; their smallest removal was 35.2 GiB, versus 29.2 GiB at most otherwise.
# A nightly worktree's target is 5 below its root, a scratch crate's under
# /tmp/claude-<uid>/<project>/<session>/scratchpad/ up to 7.
# cargo writes this at a target directory's root: early in a build into a
# folder that already exists; into a folder it creates, when the first build
# ends or never (31 finished scratch targets had none on 2026-10-08). It
# writes its cache tag at once, but only into a folder it creates (mend's
# wrapper makes hana worktrees' first), so each marker covers the other's gap.
CACHE_TAG = scratch.CACHE_TAG
CARGO_TAG_LINE = scratch.CARGO_TAG_LINE
HASH_LENGTH = 16
HEX_DIGITS = frozenset("0123456789abcdef")

GroupKind = Literal["unit", "incremental", "orphan"]


@dataclass(frozen=True)
class NoRecordedEvidence:
    """The floor cannot prove that a queue step built this target."""

    path: str


@dataclass(frozen=True)
class CargoOutputIndex:
    workspaces: tuple[CargoOutputRoots, ...] = ()
    history: tuple[CargoOutputRoots, ...] = ()
    no_recorded_evidence: tuple[NoRecordedEvidence, ...] = ()
    known_trees: dict[str, list[str]] = field(default_factory=dict)

    @cached_property
    def connected_roots(self) -> dict[str, tuple[str, ...]]:
        """Each root with every root that a chain of saved mappings connects to it."""
        connected: dict[str, set[str]] = {}
        for mapping in self.workspaces:
            target, build = str(mapping.target_directory), str(mapping.build_directory)
            linked = connected.get(target, {target}) | connected.get(build, {build})
            for root in linked:
                connected[root] = linked
        return {root: tuple(sorted(linked)) for root, linked in connected.items()}

    @cached_property
    def pair_roots(self) -> dict[str, tuple[str, ...]]:
        """Each root with the target and build folders of the saved mappings that name it."""
        pairs: dict[str, set[str]] = {}
        for mapping in self.workspaces:
            pair = {str(mapping.target_directory), str(mapping.build_directory)}
            for root in pair:
                pairs.setdefault(root, set()).update(pair)
        return {root: tuple(sorted(pair)) for root, pair in pairs.items()}

    def connected_roots_for(self, root: str) -> tuple[str, ...]:
        """The closure of root's mappings.

        Scan clusters, batch order, group last use, the CI exclusion and the filesystem floor's
        target list use it. Busy state never uses it.
        """
        return tuple(path for path in self.connected_roots.get(root, (root,)) if os.path.isdir(path))

    def pair_roots_for(self, root: str) -> tuple[str, ...]:
        """One hop: the roots of root's own mappings. Busy state spreads this far only."""
        return tuple(path for path in self.pair_roots.get(root, (root,)) if os.path.isdir(path))

    @cached_property
    def output_owners(self) -> dict[Path, tuple[int, ...]]:
        owners: dict[Path, list[int]] = {}
        for position, mapping in enumerate(self.workspaces):
            for root in {mapping.target_directory, mapping.build_directory}:
                owners.setdefault(root, []).append(position)
        return {root: tuple(positions) for root, positions in owners.items()}

    def mappings_for(self, tree: Path) -> tuple[CargoOutputRoots, ...]:
        positions = {position for root in (tree, *tree.parents)
                     for position in self.output_owners.get(root, ())}
        return tuple(self.workspaces[position] for position in sorted(positions))

    def output_roots(self) -> set[str]:
        return {str(path) for item in self.workspaces
                for path in (item.target_directory, item.build_directory) if path.is_dir()}


OUTPUT_ROOTS: ContextVar[CargoOutputIndex] = ContextVar("cargo_output_roots", default=CargoOutputIndex())


def spread_over_pairs[Use](found: Mapping[str, Use], roots: Collection[str]) -> dict[str, Use]:
    """A use of one output root counts as a use of the other roots of its own mappings, in roots.

    A root keeps its own use. The spread is one hop.
    """
    pairs = OUTPUT_ROOTS.get().pair_roots_for
    spread = {paired: use for root, use in found.items() for paired in pairs(root) if paired in roots}
    spread.update(found)
    return spread


FLOOR_FILESYSTEM: ContextVar[FilesystemFloor | UseConfiguredValue] = ContextVar(
    "floor_filesystem", default=UseConfiguredValue.CURRENT)


def on_floor_filesystem(path: str) -> bool:
    """Keep paths on the current floor filesystem. A missing target is on no filesystem."""
    filesystem = FLOOR_FILESYSTEM.get()
    try:
        return not isinstance(filesystem, FilesystemFloor) or output_device(path) == filesystem.device
    except FileNotFoundError:
        return False


def cargo_output_cache_path() -> Path:
    from scripts.lint import tmp_sweep

    return cargo_output.cargo_output_cache_path(tmp_sweep.state_dir())


def _recorded_mapping_rows(rows: Iterable[RecordedStepOutput]) -> tuple[CargoOutputRoots, ...]:
    """Keep output pairs that the recorded step can prove it built."""
    mappings: list[CargoOutputRoots] = []
    for row in rows:
        target, build, folder = row.target_directory, row.build_directory, row.target_folder
        if isinstance(folder, AbsoluteRecordedRoot) and folder != target:
            continue
        fixed_recorder = (isinstance(row.newest_start, KnownStepStart)
                          and row.newest_start.instant > TARGET_OVERRIDE_RECORDER_CUT)
        if row.target_folder_override is TargetFolderOverride.PRESENT and not fixed_recorder:
            continue
        workspace = row.worktree if isinstance(row.worktree, AbsoluteRecordedRoot) else row.cwd
        if (isinstance(workspace, AbsoluteRecordedRoot) and isinstance(target, AbsoluteRecordedRoot)
                and isinstance(build, AbsoluteRecordedRoot)):
            mappings.append(CargoOutputRoots(workspace.path, target.path, build.path))
    return tuple(mappings)


def saved_cargo_output_roots() -> CargoOutputIndex:
    saved = cargo_output.read_saved_output_roots(cargo_output_cache_path())
    return CargoOutputIndex(saved.workspaces, saved.history)


def save_cargo_output_roots(index: CargoOutputIndex) -> None:
    cargo_output.write_saved_output_roots(cargo_output_cache_path(), index.workspaces, index.history)


def discover_cargo_outputs(roots: Sequence[str], *,
                           lint_settings: conf.ConfigRead) -> tuple[list[str], CargoOutputIndex]:
    """Map recorded step pairs first, then saved pairs. Protect every other target."""
    from scripts.buildlog import index as build_index

    known_trees: dict[str, list[str]] = {}
    checkouts: list[str] = []
    discovered = target_dirs(roots, lint_settings=lint_settings, known_trees=known_trees, checkouts=checkouts)
    recorded = recorded_output_roots(build_index.read_path_in(store.root()), store.host_name())
    cached = saved_cargo_output_roots()
    mappings: tuple[CargoOutputRoots, ...] = ()
    if isinstance(recorded, RecordedStepOutputs):
        mappings = _recorded_mapping_rows(recorded.rows)
    else:
        print(f"lint sweep: recorded output roots unavailable: {recorded.reason}", file=sys.stderr)
    resolve = cache(Path.resolve)
    combined = tuple(dict.fromkeys(CargoOutputRoots(*(resolve(path) for path in (
        item.workspace_root, item.target_directory, item.build_directory)))
        for item in (*mappings, *cached.workspaces, *cached.history)))
    combined = (*combined, *scratch_checkout_roots(checkouts, combined))
    mapped_paths = {path for item in combined for path in (item.target_directory, item.build_directory)}
    mapped = {str(path) for path in mapped_paths if path.is_dir()}
    added = sorted(mapped - set(discovered))
    if added:
        discovered = sorted(set(discovered) | set(target_dirs(added, lint_settings=lint_settings, known_trees=known_trees)))
    protected = tuple(NoRecordedEvidence(path) for path in discovered if path not in mapped)
    index = CargoOutputIndex(combined, no_recorded_evidence=protected, known_trees=known_trees)
    return sorted(set(discovered) | mapped), index


def scratch_checkout_roots(checkouts: Sequence[str],
                           known: Sequence[CargoOutputRoots]) -> tuple[CargoOutputRoots, ...]:
    """Ask Cargo once for each scratch checkout that no row maps; a task build writes no record."""
    scratch = copy_record.root().resolve()
    workspaces = [item.workspace_root for item in known]
    found: list[CargoOutputRoots] = []
    for checkout in sorted({Path(path).resolve() for path in checkouts}):
        # A member crate sorts after its workspace, so its workspace row covers it.
        if not checkout.is_relative_to(scratch) or any(checkout.is_relative_to(root) for root in workspaces):
            continue
        roots = read_cargo_output_roots(checkout)
        if isinstance(roots, CargoOutputRoots):
            found.append(roots)
            workspaces.append(roots.workspace_root)
    return tuple(found)


@dataclass(frozen=True, slots=True)
class OutputVersion:
    """File identity, size and content modification time at candidate choice."""

    device: int
    inode: int
    size: int
    modified_ns: int


def output_version(stat: os.stat_result) -> OutputVersion:
    return OutputVersion(stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


@dataclass
class Group:
    """One removable piece of build output and the inode links it holds."""

    kind: GroupKind
    build_tree: str
    entries: list[str] = field(default_factory=list)
    inodes: list[InodeKey] = field(default_factory=list)
    last_used: float = 0.0
    compiled: float = 0.0
    # Metadata read during the unlocked walk, checked before deleting this group.
    observed: dict[str, OutputVersion] = field(default_factory=dict)


@dataclass
class WholeTargetTake:
    """Observed contents of a target with no build units, leaving its locks and nested targets."""

    target: str
    entries: list[str] = field(default_factory=list)
    inodes: list[InodeKey] = field(default_factory=list)
    observed: dict[str, OutputVersion] = field(default_factory=dict)
    retained: set[str] = field(default_factory=set)


FloorTake = Group | WholeTargetTake


# Sort key for build units; the unit with the smallest key is removed first.
RemovalOrder = Callable[[Group], tuple[float, ...]]


class DiscoveredTargetRoots(list[str]):
    """Roots to scan, with all target roots from this pass's discovery."""

    def __init__(self, roots: Sequence[str], discovered: Sequence[str]) -> None:
        super().__init__(roots)
        self.discovered: tuple[str, ...] = tuple(discovered)


@dataclass
class ScanDirectoryObservations:
    """Directory entries and their cached stats, shared only during one scan."""

    directories: dict[str, list[os.DirEntry[str]]] = field(default_factory=dict)

    def entries(self, directory: str) -> list[os.DirEntry[str]]:
        if directory not in self.directories:
            self.directories[directory] = listing(directory)
        return self.directories[directory]

    def consume(self, directory: str) -> list[os.DirEntry[str]]:
        if directory in self.directories:
            return self.directories.pop(directory)
        return listing(directory)

    def child_times(self, directory: str) -> tuple[float, float]:
        used, modified = 0.0, 0.0
        for entry in self.entries(directory):
            try:
                child = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            used = max(used, child.st_atime, child.st_mtime)
            modified = max(modified, child.st_mtime)
        return used, modified


@dataclass
class Scan:
    discovered_targets: tuple[str, ...] = ()
    blocks: dict[InodeKey, int] = field(default_factory=dict)
    links: dict[InodeKey, int] = field(default_factory=dict)
    groups: list[Group] = field(default_factory=list)
    orphans: list[Group] = field(default_factory=list)
    target_bytes: dict[str, int] = field(default_factory=dict)
    target_links: dict[str, dict[InodeKey, int]] = field(default_factory=dict)
    whole_targets: list[WholeTargetTake] = field(default_factory=list)
    observations: ScanDirectoryObservations = field(default_factory=ScanDirectoryObservations)
    changed_targets: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class UnknownHeldRoots:
    pass


@dataclass(frozen=True)
class KnownHeldRoots:
    roots: frozenset[str]


UNKNOWN_HELD_ROOTS = UnknownHeldRoots()


@dataclass(frozen=True)
class KnownFloorLockHolder:
    pid: int
    started_at: float


@dataclass(frozen=True)
class UnreadableFloorLockHolder:
    pid: int


@dataclass(frozen=True)
class NoFloorLockHolder:
    """No lock holder was observed."""


@dataclass(frozen=True)
class DeliveredFloorLockAlert:
    pid: int
    started_at: float


@dataclass(frozen=True)
class NoFloorLockAlert:
    """No floor lock hold has been reported."""


@dataclass(frozen=True)
class ObservedUnreadableFloorHold:
    """An unreadable hold awaits a successful alert."""

    pid: int
    first_observed_at: float


@dataclass(frozen=True)
class ReportedUnreadableFloorHold:
    """The duty holder received the alert for this unreadable hold."""

    pid: int
    first_observed_at: float


FloorLockAlertState = (DeliveredFloorLockAlert | NoFloorLockAlert
                       | ObservedUnreadableFloorHold | ReportedUnreadableFloorHold)


@dataclass(frozen=True)
class LiveSweepProcess:
    """The holder is a live sweep."""


@dataclass(frozen=True)
class OtherFloorProcess:
    command: str


@dataclass(frozen=True)
class UnreadableFloorProcess:
    """The holder command cannot be read."""


@dataclass(frozen=True)
class NoLockAlertNeeded:
    """This observation needs no delivery."""


@dataclass(frozen=True)
class FloorLockAlertCandidate:
    pid: int
    started_at: float
    command: str
    receipt: DeliveredFloorLockAlert | ReportedUnreadableFloorHold


@dataclass(frozen=True)
class LockAlertTransition:
    lock_alert: FloorLockAlertState
    alert: NoLockAlertNeeded | FloorLockAlertCandidate


class CrossingReceipt(Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"


@dataclass(frozen=True)
class AbovePhoneFloor:
    """No low-space crossing is open."""


@dataclass(frozen=True)
class BelowRearmLine:
    """No interval above the rearm line has started."""


@dataclass(frozen=True)
class AboveRearmLine:
    since: float


@dataclass(frozen=True)
class OpenPhoneCrossing:
    identity: str
    natedev: CrossingReceipt = CrossingReceipt.PENDING
    phone: CrossingReceipt = CrossingReceipt.PENDING
    rearm: BelowRearmLine | AboveRearmLine = BelowRearmLine()


@dataclass(frozen=True)
class RetiringPhoneCrossing:
    """The fall key still needs retirement after recovery."""

    identity: str
    rearm: BelowRearmLine | AboveRearmLine


PhoneCrossing = AbovePhoneFloor | OpenPhoneCrossing | RetiringPhoneCrossing


@dataclass(frozen=True)
class NoCrossingSend:
    """This delivery does not report a low-space crossing."""


NO_CROSSING_SEND = NoCrossingSend()
UNSAVED_CROSSING_KEY = "natedev:unsaved-crossing"


@dataclass(frozen=True)
class CrossingSendKey:
    key: str
    repeat_minutes: float


@dataclass(frozen=True)
class NoFailure:
    """This scope has no failure awaiting delivery or recovery."""


@dataclass(frozen=True)
class FloorFailureEvent:
    status: int
    detail: str


@dataclass(frozen=True)
class FailurePending:
    event: FloorFailureEvent


@dataclass(frozen=True)
class FailureReported:
    """Natedev received this failure episode, which still needs recovery."""


@dataclass(frozen=True)
class CacheFoldersNotMeasured:
    """The earlier record has no inode measurements for a growth comparison."""


@dataclass(frozen=True)
class SharedCacheInode:
    bytes: int
    folders: frozenset[str]


@dataclass(frozen=True)
class MeasuredCacheFolders:
    bytes_by_path: dict[str, int]
    shared_inodes: dict[InodeKey, SharedCacheInode]


@dataclass(frozen=True)
class DirectoryMeasurement:
    unique_bytes: int
    folder_bytes: int


@dataclass
class CacheFolderWalk:
    first_folder: dict[InodeKey, str] = field(default_factory=dict)
    shared_inodes: dict[InodeKey, SharedCacheInode] = field(default_factory=dict)
    folders: dict[str, DirectoryMeasurement] = field(default_factory=dict)

    def observe(self, key: InodeKey, folder: str, size: int) -> bool:
        """Return true only for the first observation in this folder."""
        if key not in self.first_folder:
            self.first_folder[key] = folder
            return True
        first = self.first_folder[key]
        if first == folder:
            return False
        if key not in self.shared_inodes:
            self.shared_inodes[key] = SharedCacheInode(size, frozenset((first, folder)))
            return True
        shared = self.shared_inodes[key]
        if folder in shared.folders:
            return False
        self.shared_inodes[key] = SharedCacheInode(size, shared.folders | {folder})
        return True

    @classmethod
    def from_scan(cls, scan: Scan, paths: Collection[str]) -> CacheFolderWalk:
        """Use the idle scan's existing folder membership records."""
        walk = cls()
        for path in paths:
            unique = 0
            for key in scan.target_links.get(path, {}):
                first = key not in walk.first_folder
                if walk.observe(key, path, scan.blocks[key]) and first:
                    unique += scan.blocks[key]
            walk.folders[path] = DirectoryMeasurement(
                unique, sum(scan.blocks[key] for key in scan.target_links.get(path, {})))
        return walk

    def forget(self, paths: set[str], keys: Iterable[InodeKey]) -> None:
        """Remove changed folders before their next measurement."""
        for key in keys:
            owners: frozenset[str] = frozenset()
            if key in self.shared_inodes:
                shared = self.shared_inodes[key]
                owners = shared.folders - paths
                if len(owners) > 1:
                    self.shared_inodes[key] = SharedCacheInode(shared.bytes, owners)
                else:
                    del self.shared_inodes[key]
            if self.first_folder.get(key) in paths:
                if owners:
                    self.first_folder[key] = min(owners)
                else:
                    del self.first_folder[key]
        for path in paths:
            if path in self.folders:
                del self.folders[path]

    def snapshot(self) -> MeasuredCacheFolders:
        """Save folder totals and shared identities without the transient owner map."""
        return MeasuredCacheFolders({path: measurement.folder_bytes for path, measurement in self.folders.items()},
                                    dict(self.shared_inodes))

    def sizes(self, paths: Sequence[str]) -> tuple[tuple[str, int], ...]:
        """Count shared bytes once within this measurement group."""
        earlier: set[str] = set()
        sizes: list[tuple[str, int]] = []
        for path in paths:
            size = self.folders[path].folder_bytes
            size -= sum(shared.bytes for shared in self.shared_inodes.values()
                        if path in shared.folders and shared.folders & earlier)
            sizes.append((path, size))
            earlier.add(path)
        return tuple(sizes)


@dataclass(frozen=True)
class ProtectedFolderMeasurement:
    sizes: tuple[tuple[str, int], ...]
    walk: CacheFolderWalk

    @property
    def cache_folders(self) -> MeasuredCacheFolders:
        return self.walk.snapshot()


@dataclass(frozen=True)
class FloorRecord:
    measured_at: float
    free_bytes: int
    build_cache_bytes: int
    alert_history: NoDeliveredAlert | DeliveredAlert
    push_history: NoDeliveredAlert | DeliveredAlert
    held_roots: UnknownHeldRoots | KnownHeldRoots = UNKNOWN_HELD_ROOTS
    lock_alert: FloorLockAlertState = NoFloorLockAlert()
    filesystem: str = ""
    measured_roots: tuple[str, ...] = ()
    phone_crossing: PhoneCrossing = AbovePhoneFloor()
    failure: NoFailure | FailurePending | FailureReported = NoFailure()
    cache_folders: CacheFoldersNotMeasured | MeasuredCacheFolders = CacheFoldersNotMeasured()


@dataclass(frozen=True)
class NoFloorRecord:
    pass


NO_FLOOR_RECORD = NoFloorRecord()


@dataclass(frozen=True)
class NoDeliveredAlert:
    pass


@dataclass(frozen=True)
class DeliveredAlert:
    at: float


@dataclass(frozen=True)
class NoEarlierDiskMeasurement:
    pass


@dataclass(frozen=True)
class EarlierDiskMeasurement:
    measured_at: datetime


@dataclass(frozen=True)
class NoLargestGrowingChild:
    pass


@dataclass(frozen=True)
class LargestGrowingChild:
    path: str
    growth_bytes: int


@dataclass(frozen=True)
class OutsideCacheDirectory:
    path: str
    bytes: int
    growth_bytes: int
    largest_child: NoLargestGrowingChild | LargestGrowingChild


@dataclass(frozen=True)
class AvailableDiskMeasurement:
    measured_at: datetime
    comparison: NoEarlierDiskMeasurement | EarlierDiskMeasurement
    directories: list[OutsideCacheDirectory]
    outside_cache_growth_bytes: int


@dataclass(frozen=True)
class UnavailableDiskMeasurement:
    reason: Literal["missing", "unreadable", "old shape"]


DiskMeasurement = AvailableDiskMeasurement | UnavailableDiskMeasurement


class FolderChoiceKind(Enum):
    SCRATCH = "scratch"
    TRASH = "trash"
    PROTECTED = "protected"
    HELD_OUTPUT = "held_output"
    OTHER = "other"


@dataclass(frozen=True)
class FolderChoice:
    label: str
    bytes: int
    kind: FolderChoiceKind


@dataclass(frozen=True)
class CurrentMacFolders:
    """Folder choices measured on the Mac during this crossing delivery."""

    folders: tuple[FolderChoice, ...]


@dataclass(frozen=True)
class AvailableFolderChoices:
    choices: tuple[FolderChoice, ...]


@dataclass(frozen=True)
class InsufficientFolderChoices:
    choices: tuple[FolderChoice, ...]


@dataclass(frozen=True)
class HeldOnlyFolderChoices:
    """Every measured folder holds output a build is using."""

    choices: tuple[FolderChoice, ...]


@dataclass(frozen=True)
class UnavailableFolderChoices:
    """No current folder choice is available."""


UNAVAILABLE_FOLDER_CHOICES = UnavailableFolderChoices()


FolderChoices = AvailableFolderChoices | InsufficientFolderChoices | HeldOnlyFolderChoices | UnavailableFolderChoices


class FloorAlertChannels(Enum):
    NATEDEV = "natedev"
    NATEDEV_AND_PHONE = "natedev_and_phone"


class TrimRecovery(Enum):
    """Which saved trim intents a sweep finishes before it scans."""

    EVERY_SAVED_TRIM = "every saved trim"
    INSIDE_SWEPT_ROOTS = "only trims whose output is inside the swept roots"


class FloorMachine(Enum):
    """The machine whose disk crossed the alert line."""

    NATEDEV = "natedev"
    MAC = "Mac"


# The sweep rows on the Alerts page (scripts/alerts/registry.py).
DISK_FLOOR_ALERT = 10
LOCK_ALERT = 11
FLOOR_HOLDER_ALERT = 49
OUT_OF_REACH_ALERT = 50
WALK_ALERT = 51
SWEEP_FAILURE_ALERT = 52


class FloorChannelOutcome(Enum):
    NOT_ATTEMPTED = "not_attempted"
    DELIVERED = "delivered"
    QUEUED = "queued"
    FAILED = "failed"
    # The Alerts page switched the alert off; it counts as accepted, so no retry follows.
    SWITCHED_OFF = "switched_off"

    @property
    def accepted(self) -> bool:
        return self in (FloorChannelOutcome.DELIVERED, FloorChannelOutcome.QUEUED, FloorChannelOutcome.SWITCHED_OFF)


@dataclass(frozen=True)
class FloorAlertDelivery:
    natedev: FloorChannelOutcome
    phone: FloorChannelOutcome


@dataclass(frozen=True)
class UnitHash:
    value: str


@dataclass(frozen=True)
class NoUnitHash:
    pass


def unit_hash(name: str) -> UnitHash | NoUnitHash:
    """The unit hash, including a linker's hidden temporary output."""
    source = name[1:] if name.startswith(".") and name.rpartition(".")[2].isdigit() else name
    stem = source.split(".", 1)[0]
    _, separator, suffix = stem.rpartition("-")
    if not separator or len(suffix) != HASH_LENGTH or not set(suffix) <= HEX_DIGITS:
        return NoUnitHash()
    return UnitHash(suffix)


def is_unit_hash(name: str) -> bool:
    return len(name) == HASH_LENGTH and set(name) <= HEX_DIGITS


@dataclass(frozen=True)
class HashedUnitEntry:
    """One entry of a unit in a hashed Cargo directory, and the fingerprint folder that dates the unit's last use."""

    entry: os.DirEntry[str]
    digest: UnitHash
    fingerprint: os.DirEntry[str] | None


def hashed_unit_entries(tree: str, hashed: str, observations: ScanDirectoryObservations) -> Iterator[HashedUnitEntry]:
    """Each unit entry in one hashed directory: <name>-<hash>, or build/<package>/<hash> in Cargo's newer layout.

    A unit folder of the newer layout is one entry, so a removal takes its fingerprint, out and run folders together.
    """
    for entry in observations.entries(os.path.join(tree, hashed)):
        digest = unit_hash(entry.name)
        if isinstance(digest, UnitHash):
            fingerprint = entry if hashed == FINGERPRINT_DIR and entry.is_dir(follow_symlinks=False) else None
            yield HashedUnitEntry(entry, digest, fingerprint)
        elif hashed == BUILD_DIR and entry.is_dir(follow_symlinks=False):
            for unit in observations.entries(entry.path):
                if is_unit_hash(unit.name) and unit.is_dir(follow_symlinks=False):
                    fingerprint = next((child for child in observations.entries(unit.path)
                                        if child.name == UNIT_FINGERPRINT_DIR and child.is_dir(follow_symlinks=False)),
                                       None)
                    yield HashedUnitEntry(unit, UnitHash(unit.name), fingerprint)


def fingerprint_first(path: str) -> tuple[bool, str]:
    """Put a unit's fingerprint first: a stopped removal then leaves no unit that Cargo calls fresh."""
    parts = Path(path).parts
    return (FINGERPRINT_DIR not in parts and parts[-1:] != (UNIT_FINGERPRINT_DIR,), path)


def copied_name(name: str) -> str:
    """Name of the output without Cargo's unit hash."""
    digest = unit_hash(name)
    source = name.removeprefix(".") if isinstance(digest, UnitHash) else name
    stem, dot, rest = source.partition(".")
    if isinstance(digest, UnitHash):
        stem = stem[: -HASH_LENGTH - 1]
    return (stem + dot + rest).replace("-", "_")


def cargo_roots(cwd: str) -> list[str]:
    """Read both output roots of the workspace at cwd through the shared Cargo reader."""
    result = read_cargo_output_roots(Path(cwd))
    if isinstance(result, CargoOutputUnavailable):
        return []
    index = CargoOutputIndex((result,))
    _ = OUTPUT_ROOTS.set(index)
    return sorted(index.output_roots())


def build_trees(root: str, *, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> list[str]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return _build_trees(root, lint_settings.whole("sweep_max_tree_depth"), lint_settings=lint_settings)


def _build_trees(root: str, depth: int, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    profile_markers: tuple[str, ...] = (FINGERPRINT_DIR,),
) -> list[str]:
    return finished_output.find_build_trees(
        root, depth, lint_settings=lint_settings, profile_markers=profile_markers,
        check_cancelled=check_mac_floor_reader,
    )


def is_cargo_target(directory: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> bool:
    return finished_output.is_cargo_target(directory, lint_settings=lint_settings, check_cancelled=check_mac_floor_reader)


@dataclass(frozen=True)
class EnclosingCargoTarget:
    folder: str


@dataclass(frozen=True)
class NoEnclosingCargoTarget:
    pass


def enclosing_cargo_target(path: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> EnclosingCargoTarget | NoEnclosingCargoTarget:
    """Find the nearest Cargo target that contains the resolved path."""
    directory = Path(path).resolve()
    for ancestor in (directory, *directory.parents):
        if is_cargo_target(str(ancestor), lint_settings=lint_settings):
            return EnclosingCargoTarget(str(ancestor))
    return NoEnclosingCargoTarget()


def output_lock_trees(roots: Sequence[str], trees: Sequence[str], paths: Sequence[str] = ()) -> list[str]:
    """Include artifact profile locks even when only intermediates have fingerprints."""
    result = set(trees)
    for mapping in OUTPUT_ROOTS.get().workspaces:
        pair = (mapping.target_directory, mapping.build_directory)
        if not set(map(str, pair)) & set(roots):
            continue
        for tree in trees:
            for source in pair:
                if Path(tree).is_relative_to(source):
                    result.update(str(destination / Path(tree).relative_to(source)) for destination in pair)
    for root in roots:
        result.update(entry.path for entry in listing(root) if entry.is_dir(follow_symlinks=False)
                      and any(os.path.exists(os.path.join(entry.path, name)) for name in LOCK_NAMES))
    result.update(os.path.dirname(path) for path in paths if any(
        os.path.exists(os.path.join(os.path.dirname(path), name)) for name in LOCK_NAMES))
    return sorted(result)


def file_key(path: str) -> str:
    try:
        stat = os.stat(path)
        return f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
    except OSError:
        return ""


def held_cargo_lock_files(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> set[str]:
    """Observe Linux flocks without taking cargo locks during candidate choice."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    held: set[str] = set()
    for _ in range(lint_settings.whole("sweep_proc_locks_reads")):
        try:
            with open(PROC_LOCKS, encoding="ascii", errors="replace") as handle:
                for line in handle:
                    fields = line.split()
                    if len(fields) > 5 and fields[1] == "FLOCK":
                        held.add(fields[5])
        except OSError:
            break
    return held


@dataclass(frozen=True)
class LockHeld:
    """A held lock that protects build output."""

    lock: str


@dataclass(frozen=True)
class CopyBuildOutput:
    """Build output that shares a numbered copy's maker lease."""

    checkout: Path

    @property
    def lock(self) -> str:
        return str(self.checkout.with_name(self.checkout.name + ".lock"))


def output_copy_leases(
    path: str, *, outputs: CargoOutputIndex | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> tuple[CopyBuildOutput, ...]:
    """Locate copy leases for direct output and recorded external output."""
    if isinstance(outputs, UseConfiguredValue):
        outputs = OUTPUT_ROOTS.get()
    resolved = Path(path).resolve()
    sources = (resolved, *(mapping.workspace_root.resolve() for mapping in outputs.mappings_for(resolved)))
    root = build_folders.build_root().resolve()
    checkouts: set[Path] = set()
    for source in sources:
        if not source.is_relative_to(root):
            continue
        for candidate in (source, *source.parents):
            if not candidate.is_relative_to(root):
                break
            form = build_folders.parse_form(candidate)
            if isinstance(form, build_folders.UnverifiedFolderPath):
                raise form.error
            if isinstance(form, build_folders.BuildCopy):
                checkouts.add(candidate)
    return tuple(CopyBuildOutput(checkout) for checkout in sorted(checkouts))


@dataclass(frozen=True)
class UnverifiedCopyLease:
    """The target stays because the sweep cannot verify its copy lease."""

    reason: str


def report_unverified_copy(path: str, error: Exception) -> UnverifiedCopyLease:
    reason = f"cannot verify the copy lease: {error}"
    print(f"lint sweep: {path} kept: {reason}", file=sys.stderr)
    return UnverifiedCopyLease(reason)


def hold_trim_recovery_copies(roots: Sequence[str], guards: ExitStack,
                             held_copies: Collection[CopyBuildOutput]) -> bool:
    """Hold each copy lease before a paired trim retries deletion."""
    current = OUTPUT_ROOTS.get()
    saved = saved_cargo_output_roots()
    outputs = CargoOutputIndex((*current.workspaces, *saved.workspaces, *saved.history))
    held = set(held_copies)
    for root in roots:
        try:
            if not outputs.mappings_for(Path(root).resolve()):
                raise ValueError("no recorded Cargo output mapping for the saved trim")
            for copy in output_copy_leases(root, outputs=outputs):
                if copy not in held:
                    if not guards.enter_context(build_folders.collector_lease(copy.checkout, wait=False)):
                        print(f"lint sweep: busy copy lease; {root} left alone")
                        return False
                    held.add(copy)
        except (OSError, RuntimeError, ValueError) as error:
            _ = report_unverified_copy(root, error)
            return False
    return True


@dataclass(frozen=True)
class FloorHolder:
    """A busy target the floor cannot take: its size, and the process and session that hold it when known."""

    path: str
    bytes: int
    pid: int | None
    how: str
    session: str | None
    start: ProcessStart | UnobservedHolderStart = field(default=UnobservedHolderStart(), compare=False)


def process_uses(targets: Sequence[str], proc: str = PROC_DIR) -> dict[str, TargetUse]:
    return finished_output.process_uses(targets, proc, read_start=proc_table_start)


def process_use(target: str, owners: TargetOwnerIndex, proc: str = PROC_DIR) -> dict[str, TargetUse]:
    """Recheck one target against live processes, sharing this pass's deepest owners."""
    check = copy(owners)
    check.checked_targets = (target,)
    check.rechecking = True
    return process_uses(check) if proc == PROC_DIR else process_uses(check, proc)


def lock_holder(lock: str, locks: str = PROC_LOCKS, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int | None:
    """Read the lock holder with the configured number of attempts."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return file_lock.lock_holder(lock, locks, reads=lint_settings.whole("sweep_proc_locks_reads"))


def floor_lock_holder(path: str, pid: int, command: bytes, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> KnownFloorLockHolder | UnreadableFloorLockHolder | NoFloorLockHolder:
    """Match the durable hold identity to the pid that currently owns the flock."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    try:
        raw = cast(object, json.loads(Path(path).read_text()))
        if isinstance(raw, dict):
            data = cast(dict[str, object], raw)
            started = data.get("started_at")
            if data.get("pid") == pid and finite_number(started) and started >= 0:
                if command.rstrip(b"\0") and lock_holder(path, lint_settings=lint_settings) == pid:
                    return KnownFloorLockHolder(pid, float(started))
    except (OSError, ValueError):
        pass
    return UnreadableFloorLockHolder(pid)


def record_floor_lock(path: str, guard: int, started_at: float) -> None:
    """Save this hold's identity while the same inode stays locked."""
    with open(path, "r+", encoding="utf-8") as handle:
        if os.fstat(handle.fileno()).st_ino != os.fstat(guard).st_ino:
            raise OSError("floor lock file changed")
        _ = handle.write(json.dumps({"pid": os.getpid(), "started_at": started_at}) + "\n")
        _ = handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())


def _runs_sweep(command: bytes) -> bool:
    argv = command.rstrip(b"\0").split(b"\0")
    program = os.path.basename(argv[0])
    if program == b"sweep.py":
        return True
    if re.fullmatch(rb"python(?:\d+(?:\.\d+)*)?", program):
        for arg in argv[1:]:
            if not arg.startswith(b"-"):
                return os.path.basename(arg) == b"sweep.py"
    return False


def _command_text(command: bytes) -> str:
    """Decode a process command for a report."""
    return command.replace(b"\0", b" ").decode(errors="replace").strip()


def next_lock_alert(previous: FloorLockAlertState,
                    holder: KnownFloorLockHolder | UnreadableFloorLockHolder | NoFloorLockHolder,
                    process: LiveSweepProcess | OtherFloorProcess | UnreadableFloorProcess,
                    now: float) -> LockAlertTransition:
    """Compute the observation and delivery candidate without reading or writing state."""
    if (isinstance(holder, NoFloorLockHolder) or isinstance(process, LiveSweepProcess)) and isinstance(previous, DeliveredFloorLockAlert):
        return LockAlertTransition(previous, NoLockAlertNeeded())
    if isinstance(holder, NoFloorLockHolder) or isinstance(process, LiveSweepProcess):
        return LockAlertTransition(NoFloorLockAlert(), NoLockAlertNeeded())
    if isinstance(holder, KnownFloorLockHolder):
        receipt = DeliveredFloorLockAlert(holder.pid, holder.started_at)
        if previous == receipt:
            return LockAlertTransition(previous, NoLockAlertNeeded())
        return LockAlertTransition(NoFloorLockAlert(),
                                   FloorLockAlertCandidate(holder.pid, holder.started_at,
                                                           process.command if isinstance(process, OtherFloorProcess)
                                                           else "command is unreadable", receipt))
    if isinstance(previous, (ObservedUnreadableFloorHold, ReportedUnreadableFloorHold)) and previous.pid == holder.pid:
        observed = previous
    else:
        observed = ObservedUnreadableFloorHold(holder.pid, now)
    command = process.command if isinstance(process, OtherFloorProcess) else "command is unreadable"
    alert = (NoLockAlertNeeded() if isinstance(observed, ReportedUnreadableFloorHold)
             else FloorLockAlertCandidate(holder.pid, observed.first_observed_at, command,
                                          ReportedUnreadableFloorHold(holder.pid, observed.first_observed_at)))
    return LockAlertTransition(observed, alert)


def alert_floor_lock(path: str, free: int, floor: int, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    """Report an overdue hold once, then save its observation or delivery receipt."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    record_path = floor_record_path()
    with locked_floor_record(record_path) as previous:
        now = time.time()
        current = floor_record_or_new(previous, free)
        process: LiveSweepProcess | OtherFloorProcess | UnreadableFloorProcess = UnreadableFloorProcess()
        holder: KnownFloorLockHolder | UnreadableFloorLockHolder | NoFloorLockHolder = NoFloorLockHolder()
        pid = lock_holder(path, lint_settings=lint_settings)
        if pid is not None:
            try:
                command = (Path(PROC_DIR) / str(pid) / "cmdline").read_bytes()
            except OSError:
                command = b""
            if command:
                process = LiveSweepProcess() if _runs_sweep(command) else OtherFloorProcess(_command_text(command))
            holder = floor_lock_holder(path, pid, command, lint_settings=lint_settings)
        transition = next_lock_alert(current.lock_alert, holder, process, now)
        state = transition.lock_alert
        candidate = transition.alert
        seconds = int(lint_settings.number(FLOOR_LOCK_ALERT_KEY) * 60)
        if isinstance(candidate, FloorLockAlertCandidate) and now - candidate.started_at >= seconds:
            message = (f"natedev has {gib(free)} free, under the {gib(floor)} floor. "
                       f"The disk floor sweep cannot run: pid {candidate.pid} ({candidate.command}) "
                       f"has held floor.lock since {when(candidate.started_at)}.")
            delivery = (send_floor_alert(message, lint_settings=lint_settings) if switch.allowed(LOCK_ALERT)
                        else FloorChannelOutcome.SWITCHED_OFF)
            if delivery.accepted:
                state = candidate.receipt
        if state != current.lock_alert:
            write_floor_record(record_path, replace(current, lock_alert=state))


def holder_sessions(pids: Sequence[int]) -> dict[int, str]:
    """Find each process's session or the director of its detached worker."""
    if not pids:
        return {}
    from scripts.agents import detached_run_process, worker_lifecycle
    from scripts.message import process_table
    from scripts.message.sessions import live_sessions
    from scripts.production import staff
    try:
        table = process_table.snapshot()
    except (OSError, subprocess.CalledProcessError):
        return {}
    names = {record["pid"]: record["name"] for record in live_sessions() if record["name"]}

    @cache
    def membership() -> staff.StaffSnapshot:
        return staff.local_snapshot()

    @cache
    def detached_record(record_path: Path) -> dict[str, object]:
        try:
            return worker_lifecycle.read_json_object(record_path)
        except (OSError, ValueError, UnicodeError):
            return {}

    def detached_owner(supervisor_pid: int, record_path: Path) -> str:
        try:
            record = detached_record(record_path)
            identity = record.get("staff_id")
            if (record.get("pid") != supervisor_pid or record.get("status") != "running"
                    or not isinstance(identity, str)):
                return ""
            snapshot = membership()
            worker = snapshot.by_id(staff.StaffId(identity))
            parent = snapshot.parent_of(worker) if worker is not None else None
            return parent.name if parent is not None else ""
        except (OSError, ValueError, UnicodeError):
            return ""

    found: dict[int, str] = {}
    for pid in pids:
        process = table.get(pid)
        name = process_table.nearest_named(process, table, names) if process is not None else None
        if name is not None:
            found[pid] = name
            continue
        seen: set[int] = set()
        while process is not None and process.pid not in seen:
            seen.add(process.pid)
            try:
                arguments = shlex.split(process.arguments)
            except ValueError:
                arguments = []
            if (record := detached_run_process.supervisor_record(arguments)) is not None:
                owner = detached_owner(process.pid, record)
                if owner:
                    found[pid] = owner
                break
            process = table.get(process.parent)
    return found


def floor_holders(busy: Mapping[str, FloorProtection], sizes: dict[str, int],
                  locks: str = PROC_LOCKS, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[FloorHolder]:
    """Each busy target, largest first, with the pid that holds it and that pid's session when known."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    holders: list[FloorHolder] = []
    for root, protection in busy.items():
        use = direct_use(protection)
        if isinstance(use, (BuildHoldTarget, NoRecordedEvidence)):
            continue
        if isinstance(use, UnverifiedCopyLease):
            holders.append(FloorHolder(root, sizes.get(root, 0), None, use.reason, None))
            continue
        if isinstance(use, LockHeld):
            pid = lock_holder(use.lock, locks, lint_settings=lint_settings)
            start = process_start(pid) if pid is not None else UnobservedHolderStart()
            if isinstance(start, Started) and lock_holder(use.lock, locks, lint_settings=lint_settings) != pid:
                start = UnobservedHolderStart()
            how = f"holds the cargo lock {use.lock}"
        else:
            pid, start, how = use.pid, use.start, use.how
        holders.append(FloorHolder(root, sizes.get(root, 0), pid, how, None, start))
    sessions = holder_sessions([holder.pid for holder in holders if holder.pid is not None])
    holders = [replace(holder, session=sessions.get(holder.pid)) if holder.pid is not None else holder
               for holder in holders]
    return sorted(holders, key=lambda holder: (-holder.bytes, holder.path))


def newest_times(directory: os.DirEntry[str], observations: ScanDirectoryObservations) -> tuple[float, float]:
    """Use the directory mtime and immediate child times. Exclude the directory atime."""
    try:
        modified = directory.stat(follow_symlinks=False).st_mtime
    except OSError:
        return 0.0, 0.0
    used, children_modified = observations.child_times(directory.path)
    return max(modified, used), max(modified, children_modified)


def listing(directory: str) -> list[os.DirEntry[str]]:
    check_mac_floor_reader()
    try:
        with os.scandir(directory) as entries:
            return list(entries)
    except OSError:
        return []


def copied_up(directory: str, observations: ScanDirectoryObservations) -> list[os.DirEntry[str]]:
    """Regular files in directory without a unit hash: the copies and their dep-info."""
    return [
        entry
        for entry in observations.entries(directory)
        if not entry.name.startswith(".")
        and isinstance(unit_hash(entry.name), NoUnitHash)
        and entry.is_file(follow_symlinks=False)
    ]


def dep_info_output(path: str, directory: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str | None:
    """Name of the copy in directory that a dep-info file says it describes."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return _dep_info_output(path, directory, lint_settings.whole("sweep_dep_info_head_bytes"))


def _dep_info_output(path: str, directory: str, head_bytes: int) -> str | None:
    try:
        with open(path, "rb") as handle:
            head = handle.read(head_bytes)
    except OSError:
        return None
    target, separator, _ = head.partition(b":")
    if not separator:
        return None
    parent, name = os.path.split(os.fsdecode(target).replace("\\ ", " "))
    stem = os.path.basename(path)[: -len(DEP_INFO_SUFFIX)]
    if os.path.basename(parent) != os.path.basename(directory) or os.path.splitext(name)[0] != stem:
        return None
    return name


def twin(copy: os.stat_result, candidates: list[tuple[os.DirEntry[str], Group]]) -> Group | None:
    """The unit a copy came from: its file has the copy's inode, or the same size
    when cargo copied rather than linked."""
    same_size: Group | None = None
    for entry, group in candidates:
        try:
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if (stat.st_dev, stat.st_ino) == (copy.st_dev, copy.st_ino):
            return group
        if same_size is None and stat.st_size == copy.st_size:
            same_size = group
    return same_size


def attach(path: str, group: Group, roots: dict[str, Group]) -> None:
    group.entries.append(path)
    roots[path] = group


def claim_copies(
    directory: str,
    entries: list[os.DirEntry[str]],
    candidates: dict[str, list[tuple[os.DirEntry[str], Group]]],
    roots: dict[str, Group],
    orphans: Group,
    head_bytes: int,
) -> None:
    """Give each copy in directory, with its dep-info, to the unit it came from,
    or to orphans when that unit is gone; leave a file that matches neither."""
    dep_infos = {
        entry.name[: -len(DEP_INFO_SUFFIX)]: entry for entry in entries if entry.name.endswith(DEP_INFO_SUFFIX)
    }
    owners: dict[str, Group] = {}
    kept: set[str] = set()
    for entry in entries:
        if entry.name.endswith(DEP_INFO_SUFFIX):
            continue
        stem = os.path.splitext(entry.name)[0]
        try:
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            kept.add(stem)
            continue
        group = twin(stat, candidates.get(copied_name(entry.name), []))
        if (
            group is None
            and stat.st_nlink == 1
            and stem in dep_infos
            and _dep_info_output(dep_infos[stem].path, directory, head_bytes) is not None
        ):
            group = orphans
        if group is None:
            kept.add(stem)
            continue
        _ = owners.setdefault(stem, group)
        attach(entry.path, group, roots)
    for stem, entry in dep_infos.items():
        if stem in kept:
            continue
        group = owners.get(stem)
        if group is None:
            name = _dep_info_output(entry.path, directory, head_bytes)
            if name is None or os.path.lexists(os.path.join(directory, name)):
                continue
            group = orphans
        attach(entry.path, group, roots)


def group_roots(trees: list[str], scan: Scan, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> dict[str, Group]:
    """Map each removable entry's path to its group, with last-use times filled in."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    roots: dict[str, Group] = {}
    head_bytes = lint_settings.whole("sweep_dep_info_head_bytes")
    shared_units: dict[tuple[str, str, str], Group] = {}
    for tree in trees:
        tree_path = Path(tree)
        mappings = OUTPUT_ROOTS.get().mappings_for(tree_path)
        directories = {source: os.path.normpath(os.path.join(tree, copied)) for source, copied in COPY_DIRS.items()}
        paired_directories: dict[str, list[str]] = {source: [directory] for source, directory in directories.items()}
        for mapping in mappings:
            if mapping.build_directory != mapping.target_directory and tree_path.is_relative_to(mapping.build_directory):
                relative = tree_path.relative_to(mapping.build_directory)
                for source, copied in COPY_DIRS.items():
                    destination = str(mapping.target_directory / relative / copied)
                    if destination not in paired_directories[source]:
                        paired_directories[source].append(destination)
        copies = {source: [entry for directory in paths for entry in copied_up(directory, scan.observations)]
                  for source, paths in paired_directories.items()}
        # The hashed files each copy could have come from, by copied_name.
        candidates: dict[str, dict[str, list[tuple[os.DirEntry[str], Group]]]] = {
            source: {copied_name(entry.name): [] for entry in entries if not entry.name.endswith(DEP_INFO_SUFFIX)}
            for source, entries in copies.items()
        }
        units: dict[str, Group] = {}
        workspace, profile = tree, ""
        for mapping in mappings:
            matched = next((root for root in (mapping.target_directory, mapping.build_directory)
                            if tree_path.is_relative_to(root)), None)
            if matched is not None:
                workspace, profile = str(mapping.workspace_root), str(tree_path.relative_to(matched))
                break
        hashed_entries: dict[str, os.DirEntry[str]] = {}
        for hashed in HASHED_DIRS:
            for unit_entry in hashed_unit_entries(tree, hashed, scan.observations):
                entry, digest = unit_entry.entry, unit_entry.digest
                group = shared_units.get((workspace, profile, digest.value))
                if group is None:
                    group = Group(kind="unit", build_tree=tree)
                    shared_units[(workspace, profile, digest.value)] = group
                    scan.groups.append(group)
                units[digest.value] = group
                attach(entry.path, group, roots)
                hashed_entries[entry.path] = entry
                if unit_entry.fingerprint is not None:
                    if unit_entry.fingerprint is not entry:
                        # Its own entry, so the removal takes it before the unit's outputs.
                        attach(unit_entry.fingerprint.path, group, roots)
                        hashed_entries[unit_entry.fingerprint.path] = unit_entry.fingerprint
                    used, compiled = newest_times(unit_entry.fingerprint, scan.observations)
                    group.last_used = max(group.last_used, used)
                    group.compiled = max(group.compiled, compiled)
                if hashed in candidates:
                    sources = candidates[hashed].get(copied_name(entry.name))
                    if sources is not None:
                        sources.append((entry, group))
        for group in units.values():
            if group.last_used == 0.0:
                # No fingerprint dir survives for this hash, so nothing reads
                # these entries any more; their own mtimes are all there is.
                mtimes: list[float] = []
                for path in group.entries:
                    try:
                        entry = hashed_entries.get(path)
                        state = entry.stat(follow_symlinks=False) if entry is not None else os.lstat(path)
                        mtimes.append(state.st_mtime)
                    except OSError:
                        continue
                group.last_used = group.compiled = max(mtimes, default=0.0)
        orphans = Group(kind="orphan", build_tree=tree)
        for source, paths in paired_directories.items():
            for directory in paths:
                claim_copies(directory, [entry for entry in copies[source] if os.path.dirname(entry.path) == directory],
                             candidates[source], roots, orphans, head_bytes)
        if orphans.entries:
            scan.orphans.append(orphans)
        for entry in scan.observations.entries(os.path.join(tree, INCREMENTAL_DIR)):
            _, modified = newest_times(entry, scan.observations)
            group = Group(kind="incremental", entries=[entry.path], last_used=modified,
                          compiled=modified, build_tree=tree)
            scan.groups.append(group)
            roots[entry.path] = group
    return roots


def walk(directory: str, owner: FloorTake | None, roots: dict[str, Group], scan: Scan, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    discovered = scan.discovered_targets or tuple(target_dirs([directory], lint_settings=lint_settings))
    nested_targets = set(discovered) - {os.path.realpath(directory)}
    target_links = scan.target_links.setdefault(directory, {})

    def visit(directory: str, owner: FloorTake | None) -> None:
        listed = scan.observations.consume(directory)
        for entry in listed:
            if entry.path in nested_targets:
                if isinstance(owner, WholeTargetTake):
                    owner.retained.add(entry.path)
                continue
            if isinstance(owner, WholeTargetTake) and (
                    entry.name == ".claude-busy" or entry.name in LOCK_NAMES
                    or entry.path == os.path.join(owner.target, "doc", ".lock")
                    or entry.name == scratch.STYLE_LOCK_NAME):
                owner.retained.add(entry.path)
                continue
            group = roots.get(entry.path, owner)
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if group is not None:
                group.observed[entry.path] = output_version(stat)
            if entry.is_dir(follow_symlinks=False):
                visit(entry.path, group)
                continue
            key = (stat.st_dev, stat.st_ino)
            scan.blocks[key] = stat.st_blocks * 512
            scan.links[key] = stat.st_nlink
            target_links[key] = target_links.get(key, 0) + 1
            if group is not None:
                group.inodes.append(key)

    visit(directory, owner)


@dataclass(frozen=True)
class ReclamationEstimate:
    """Blocks a dry run expects to free from the scan's link counts."""

    bytes: int


@dataclass(frozen=True)
class PairedTrimDeferred:
    """The saved trim stays because one of its outputs is in use."""

    roots: tuple[str, ...]


@dataclass
class TrimTake:
    """A target take whose deletion account must reach the build log before it is forgotten."""

    target: str
    cause: Literal["budget take", "floor take"]
    remaining_groups: int
    at: float = 0.0
    bytes_freed: int = 0
    removed: int = 0
    pending: list[PendingUnlink] = field(default_factory=list)
    group_paths: list[str] = field(default_factory=list)
    stage: Literal["deleting", "publishing"] = "deleting"
    log_offset: int = 0
    unconfirmed_paths: list[str] = field(default_factory=list)
    output_roots: tuple[str, ...] = ()

    def save(self) -> None:
        write_text_atomic(trim_intent_path(self.target), json.dumps(asdict(self)) + "\n")

    def prepare(self, group: FloorTake) -> None:
        self.pending = []
        self.group_paths = list(group.entries)
        for path in group.observed:
            try:
                observed = os.lstat(path)
            except OSError:
                continue
            self.pending.append(PendingUnlink(path, observed.st_dev, observed.st_ino,
                                              observed.st_blocks * 512, observed.st_nlink,
                                              stat.S_ISDIR(observed.st_mode), observed.st_mtime_ns, observed.st_size))
        self.at = time.time()
        self.save()

    def confirm(self, account: ConfirmedDeletion | UnconfirmedReclaim) -> None:
        if isinstance(account, ConfirmedDeletion):
            self.bytes_freed += account.bytes
            if account.removed:
                self.at = time.time()
        else:
            self.unconfirmed_paths.extend(account.paths)
        self.removed += account.removed
        if self.group_paths and all(
                not os.path.lexists(path) or path in self.unconfirmed_paths for path in self.group_paths):
            self.remaining_groups = max(0, self.remaining_groups - 1)
        unfinished_pair = len(self.output_roots) > 1 and any(
            os.path.lexists(path) and path not in self.unconfirmed_paths for path in self.group_paths)
        if not unfinished_pair:
            self.pending = []
            self.group_paths = []
        self.save()

    def recover(
        self, *, held_copies: Collection[CopyBuildOutput] = (),
    ) -> ConfirmedDeletion | UnconfirmedReclaim | PairedTrimDeferred:
        """A missing or replaced name proves removal, never reclaimed blocks."""
        with ExitStack() as guards:
            if (len(self.output_roots) > 1 and self.stage == "deleting" and self.pending
                    and not hold_trim_recovery_copies(self.output_roots, guards, held_copies)):
                return PairedTrimDeferred(self.output_roots)
            return self._recover()

    def _recover(self) -> ConfirmedDeletion | UnconfirmedReclaim:
        paths: list[str] = []
        for entry in self.pending:
            try:
                current = os.lstat(entry.path)
                if (current.st_dev, current.st_ino) == (entry.device, entry.inode):
                    continue
            except FileNotFoundError:
                pass
            account = removed_entry_account(entry, False)
            paths.extend(path for path in account.paths if path not in self.unconfirmed_paths)
        result = UnconfirmedReclaim(len(paths), tuple(paths)) if paths else ConfirmedDeletion(0, 0)
        self.confirm(result)
        return result

    def publish(self) -> bool:
        """An append seen after a stop is the same row, not another trim."""
        path = trim_intent_path(self.target)
        if len(self.output_roots) > 1 and self.pending:
            return False
        if not self.removed:
            path.unlink(missing_ok=True)
            return True
        if self.stage == "deleting":
            log_path = store.host_file(store.host_name(), self.at)
            self.log_offset = store.read_last_whole_row_end(log_path)
            self.stage = "publishing"
            self.save()
        if not trim_row_recorded(self):
            extent = "whole" if self.remaining_groups == 0 else "partial"
            if not record_sweep_removal(self.target, self.cause, self.bytes_freed, extent, self.at):
                return False
        path.unlink(missing_ok=True)
        return True


def trim_intent_path(target: str) -> Path:
    identity = hashlib.sha256(os.path.abspath(target).encode()).hexdigest()
    return floor_record_path().parent / "trims" / (identity + ".json")


def read_trim_intent(path: Path) -> TrimTake:
    decoded = cast(object, json.loads(path.read_text()))
    if not isinstance(decoded, dict):
        raise ValueError(f"invalid trim intent: {path}")
    raw = cast(dict[str, object], decoded)
    target, cause, stage = raw["target"], raw["cause"], raw["stage"]
    counts = [raw[name] for name in ("remaining_groups", "bytes_freed", "removed", "log_offset")]
    pending, group_paths, at = raw["pending"], raw["group_paths"], raw["at"]
    unconfirmed = raw.get("unconfirmed_paths", [])
    output_roots = raw.get("output_roots", [])
    if (not isinstance(target, str) or not os.path.isabs(target) or trim_intent_path(target) != path
            or cause not in ("budget take", "floor take") or stage not in ("deleting", "publishing")
            or not all(isinstance(value, int) and value >= 0 for value in counts) or not finite_number(at)
            or not isinstance(pending, list) or not isinstance(group_paths, list)
            or not isinstance(unconfirmed, list) or not isinstance(output_roots, list)
            or not all(isinstance(root, str) and os.path.isabs(root) for root in cast(list[object], output_roots))
            or not all(isinstance(value, str) for value in cast(list[object], unconfirmed))
            or not all(isinstance(value, str) for value in cast(list[object], group_paths))):
        raise ValueError(f"invalid trim intent: {path}")
    try:
        _ = store.utc_iso(float(at))
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError(f"invalid trim intent time: {path}: {error}") from error
    entries: list[PendingUnlink] = []
    for entry in cast(list[object], pending):
        if not isinstance(entry, dict):
            raise ValueError(f"invalid unlink in {path}")
        fields = cast(dict[str, object], entry)
        name, directory = fields["path"], fields["directory"]
        numbers = [fields[key] for key in ("device", "inode", "blocks", "links")]
        if (not isinstance(name, str) or not isinstance(directory, bool)
                or not all(isinstance(value, int) and value >= 0 for value in numbers)):
            raise ValueError(f"invalid unlink in {path}")
        entries.append(PendingUnlink(name, cast(int, numbers[0]), cast(int, numbers[1]),
                                     cast(int, numbers[2]), cast(int, numbers[3]), directory,
                                     cast(int, fields.get("modified_ns", 0)), cast(int, fields.get("size", 0))))
    return TrimTake(target, cause, cast(int, counts[0]),
                    float(at), cast(int, counts[1]), cast(int, counts[2]), entries,
                    cast(list[str], group_paths), stage, cast(int, counts[3]), cast(list[str], unconfirmed),
                    tuple(cast(list[str], output_roots)))


@dataclass(frozen=True)
class DamagedTrimIntentSetAside:
    path: Path


def load_trim_for_recovery(path: Path) -> TrimTake | DamagedTrimIntentSetAside:
    """Keep a bad intent for inspection without stopping the next take."""
    try:
        return read_trim_intent(path)
    except (ValueError, KeyError, TypeError) as error:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        destination = path.with_name(path.name + ".damaged-" + stamp)
        number = 2
        while destination.exists():
            destination = path.with_name(path.name + ".damaged-" + stamp + f"-{number}")
            number += 1
        _ = path.rename(destination)
        print(f"lint sweep: could not recover {path}: {error}; set aside as {destination}", file=sys.stderr)
        return DamagedTrimIntentSetAside(destination)


def build_log_rows(paths: Iterable[Path], start: int = 0,
                   may_match: Callable[[bytes], bool] = lambda _line: True) -> Iterator[dict[str, object]]:
    """Read rows of each build-log file through store.locked_rows for rebuild evidence."""
    for path in paths:
        yield from store.locked_rows(path, start, may_match)
        # A month that disappears after enumeration must fail the rebuild report.
        if not path.exists():
            raise FileNotFoundError(path)


def trim_row_recorded(take: TrimTake) -> bool:
    path = store.host_file(store.host_name(), take.at)
    extent = "whole" if take.remaining_groups == 0 else "partial"
    return any(row.get("kind") == "sweep_trim" and row.get("folder") == take.target
               and row.get("cause") == take.cause and row.get("at") == store.utc_iso(take.at)
               and row.get("bytes_freed") == take.bytes_freed and row.get("extent") == extent
               for row in store.locked_rows(path, take.log_offset))


def stamp_newer(root: str, moment: float) -> bool:
    """Return whether the use stamp is newer than moment. A missing stamp returns False."""
    try:
        return os.stat(os.path.join(root, USE_STAMP)).st_mtime > moment
    except FileNotFoundError:
        return False


def trim_inside(take: TrimTake, roots: Sequence[str]) -> bool:
    """Whether every output root of take is inside one of roots."""
    return all(any(Path(output).is_relative_to(root) for root in roots)
               for output in take.output_roots or (take.target,))


def trim_output_uses(take: TrimTake, *, lint_settings: conf.ConfigRead,
                     proc: str) -> dict[str, TargetUse | BuildHoldTarget]:
    roots = take.output_roots
    if len(roots) <= 1:
        return {}
    holds = build_hold_targets(roots, {}, lint_settings=lint_settings, proc=proc)
    return dict(holds) if holds else dict(process_uses(TargetOwnerIndex(roots), proc))


def saved_trim_outside(roots: Sequence[str]) -> str | None:
    """The first root whose own saved trim has output outside roots; recovery would finish it."""
    for root in roots:
        try:
            take = read_trim_intent(trim_intent_path(os.path.abspath(root)))
        except (OSError, ValueError, KeyError):
            # No intent; or a damaged one, which recovery sets aside without a removal.
            continue
        if not trim_inside(take, roots):
            return root
    return None


def recover_pending_trims(locked_targets: Sequence[str] = (), *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scope: TrimRecovery = TrimRecovery.EVERY_SAVED_TRIM,
    proc: str = PROC_DIR,
) -> None:
    """Publish unfinished takes even when the rerun has no output or shortfall left.

    With INSIDE_SWEPT_ROOTS, a take with output outside locked_targets stays saved.
    """
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    directory = floor_record_path().parent / "trims"
    tree_depth = lint_settings.whole("sweep_max_tree_depth")
    for path in sorted(directory.glob("*.json")):
        with path.with_suffix(".lock").open("a") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            try:
                take = load_trim_for_recovery(path)
                if isinstance(take, DamagedTrimIntentSetAside):
                    continue
                with ExitStack() as guards:
                    roots = take.output_roots or (take.target,)
                    if scope is TrimRecovery.INSIDE_SWEPT_ROOTS and not trim_inside(take, locked_targets):
                        continue
                    if trim_output_uses(take, lint_settings=lint_settings, proc=proc):
                        continue
                    if len(roots) > 1:
                        acquired = True
                        for root in sorted(roots):
                            if root not in locked_targets and not guards.enter_context(scratch.removal_lock(Path(root))):
                                acquired = False
                                break
                        if not acquired:
                            continue
                        if any(stamp_newer(root, take.at) for root in roots):
                            continue
                    trees = [tree for root in roots for tree in _build_trees(root, tree_depth, lint_settings=lint_settings)]
                    trees = output_lock_trees(roots, trees, [entry.path for entry in take.pending])
                    locks = (TargetLocksAcquired([]) if all(root in locked_targets for root in roots)
                             else lock_trees(sorted(set(trees))))
                    if isinstance(locks, TargetLockBusy):
                        continue
                    try:
                        if isinstance(take.recover(), PairedTrimDeferred):
                            continue
                        if not take.publish():
                            continue
                    finally:
                        release(locks.held)
            except (OSError, ValueError, KeyError) as error:
                print(f"lint sweep: could not recover {path}: {error}", file=sys.stderr)


def freed_by(group: FloorTake, scan: Scan, remaining: dict[InodeKey, int]) -> ReclamationEstimate:
    """Estimate blocks once a group's links go, counting them off remaining.

    A file's blocks come back only when its last link goes, so a file with a
    link outside the group frees nothing until that link goes too.
    """
    freed = 0
    for key in group.inodes:
        remaining[key] -= 1
        if remaining[key] == 0:
            freed += scan.blocks[key]
    return ReclamationEstimate(freed)


def unit_age(group: Group, now: float) -> tuple[float, float]:
    """Sorts the build unit unused for the most whole days first, then the oldest compile."""
    return (-int((now - group.last_used) // DAY_SECONDS), group.compiled)


def remove(groups: Sequence[FloorTake], *, recovery_roots: Sequence[str] = (),
           lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
           ) -> ConfirmedDeletion:
    """Keep the legacy group API read-only."""
    _ = groups, recovery_roots, lint_settings
    return ConfirmedDeletion(0, 0)


BUILD_LIST: ContextVar[removal_guard.RemovalList | removal_guard.ListMode] = ContextVar(
    "sweep_removal_list", default=removal_guard.ListMode.PRINT_ONLY)


def reclaim(group: FloorTake, scan: Scan, remaining: dict[InodeKey, int],
            dry_run: bool, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    anchor: str = "",
    reason: str = "over the workspace budget",
) -> ReclamationEstimate:
    """Record legacy Cargo output for manual review without counting it as reclaimable."""
    _ = remaining, dry_run, lint_settings
    target = Path(anchor or (group.target if isinstance(group, WholeTargetTake) else physical_root(group.build_tree)))
    plan = BUILD_LIST.get()
    if isinstance(plan, removal_guard.RemovalList) and target not in plan.rows:
        size = scan.target_bytes.get(str(target), 0)
        _ = plan.add_manual(removal_guard.Tool.BUILD, target, target, size,
                            reason, removal_guard.review_evidence(target))
    return ReclamationEstimate(0)


def form_folder_use(path: Path, guard: removal_guard.RemovalGuard,
                    uses: Mapping[str, TargetUse] | str | None = None,
                    process_paths: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable | str | None = None) -> str:
    return finished_output.form_folder_use(
        path, guard, uses, process_paths=process_paths, platform=sys.platform, check_hold=lambda target: bool(build_hold_targets([target], {})),
        read_linux_uses=process_uses, read_mac_use=mac_build_process_use,
    )


def assess_form_folders(guard: removal_guard.RemovalGuard, plan: removal_guard.RemovalList | removal_guard.ListMode,
                        target: Path | None = None) -> None:
    """List whole folders in order of last use."""
    candidates: list[tuple[float, Path]] = []
    def collect(path: Path) -> None:
        if target is not None and target != path:
            return
        try:
            _ = guard.matching_form(path.relative_to(guard.root).parts)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                candidates.append((form_last_used(path, info.st_mtime), path))
        except (FileNotFoundError, removal_guard.Refused):
            return

    for name in sorted(removal_guard.LEGACY_TOP - {"session"}):
        legacy = guard.root / name
        if (target is None or target == legacy) and removal_guard.is_real_directory(legacy):
            print(f"review {legacy}: legacy build folder")
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, legacy, guard.root, 0, "legacy build folder")
    for repo in sorted(guard.names.repositories - removal_guard.PROTECTED_TOP):
        repo_path = guard.root / repo
        collect(repo_path)
        if not removal_guard.is_real_directory(repo_path):
            continue
        for entry in listing(str(repo_path)):
            if not entry.is_dir(follow_symlinks=False):
                continue
            path = Path(entry.path)
            collect(path)
            if entry.name.casefold() not in guard.names.units and entry.name.casefold() != "ci":
                continue
            for inner in listing(str(path)):
                if inner.is_dir(follow_symlinks=False):
                    collect(Path(inner.path))
    for _, path in sorted(candidates):
        finished_output.assess_whole_folder(guard, path, plan, IDLE_REASON, check_use=form_folder_use)


@dataclass
class OutputParts:
    """What the sweep did with the target folder parts of one output. It prints one line for each output (List 2901)."""

    output: Path
    listed: list[Path] = field(default_factory=list)
    listed_bytes: int = 0
    removal_ran: bool = False
    removed: int = 0
    removed_bytes: int = 0
    lock_seconds: float = 0.0
    lock_step: str = ""
    notes: dict[str, int] = field(default_factory=dict)
    kept: dict[tuple[str, str], int] = field(default_factory=dict)
    # The user that owns an output of another user; the sweep can not remove its parts, so it does not judge them.
    owner: str = ""
    tried: int = 0
    stopped: str = ""

    def keep(self, reason: str, state: str = "kept") -> None:
        """Count a part that stays, or that waits in a stage."""
        self.kept[state, reason] = self.kept.get((state, reason), 0) + 1

    def record(self, row: removal_guard.ListedEntry, result: removal_guard.Removed | removal_guard.Kept) -> None:
        """Count the result of one listed row."""
        self.tried += 1
        if isinstance(result, removal_guard.Kept):
            if result.stop:
                self.stopped = removal_guard.single_line(result.reason)
            else:
                self.keep(removal_guard.single_line(result.reason), result.state)
            return
        self.removed += 1
        self.removed_bytes += row.size
        if result.detail and not result.lock_seconds:
            detail = removal_guard.single_line(result.detail)
            self.notes[detail] = self.notes.get(detail, 0) + 1

    def line(self) -> str:
        if self.owner:
            return f"sweep parts of {self.output}: not judged, owned by {self.owner}"
        text = f"sweep parts of {self.output}: {len(self.listed)} listed ({gib(self.listed_bytes)})"
        if self.removal_ran:
            text += f", {self.removed} removed ({gib(self.removed_bytes)})"
        if self.lock_seconds:
            text += f", longest Cargo lock hold {self.lock_seconds:.2f} s ({self.lock_step})"
        text += "".join(f"; removed {count}: {detail}" for detail, count in sorted(self.notes.items()))
        text += "".join(f"; {state} {count}: {reason}" for (state, reason), count in sorted(self.kept.items()))
        if self.removal_ran and (self.stopped or self.tried < len(self.listed)):
            text += f"; stopped at row {self.tried} of {len(self.listed)}: {self.stopped or 'a stop signal'}"
        return text


@dataclass
class SweepStop:
    """A stop signal asks the unused-folder sweep to end after the part in work (List 2901)."""

    requested: bool = False


SWEEP_STOP: ContextVar[SweepStop] = ContextVar("SWEEP_STOP", default=SweepStop())


def stop_requested() -> bool:
    return SWEEP_STOP.get().requested


@contextmanager
def stop_on_signal() -> Generator[SweepStop]:
    """Turn SIGTERM into a stop request while the sweep runs; restore the earlier handler after it."""
    stop = SweepStop()

    def request(_signum: int, _frame: FrameType | None) -> None:
        stop.requested = True

    token = SWEEP_STOP.set(stop)
    walks = removal_guard.WALK_STOP.set(stop_requested)
    earlier = signal.signal(signal.SIGTERM, request)
    try:
        yield stop
    finally:
        _ = signal.signal(signal.SIGTERM, earlier)
        removal_guard.WALK_STOP.reset(walks)
        SWEEP_STOP.reset(token)


def ends_output(error: BaseException) -> bool:
    """A held publication name or a refused write holds for each part of the output (List 2901)."""
    return isinstance(error, (PermissionError, folder_publication.PublicationNameHeld))


@dataclass
class StepTimes:
    """The seconds of each step of one unused-folder sweep, for its end line."""

    started: float = field(default_factory=time.monotonic)
    seconds: dict[str, float] = field(default_factory=dict)

    @contextmanager
    def step(self, name: str) -> Generator[None]:
        began = time.monotonic()
        try:
            yield
        finally:
            self.seconds[name] = self.seconds.get(name, 0.0) + time.monotonic() - began

    def mark(self, name: str) -> None:
        """Give a step the time from the start of the sweep to now, without the steps before it. The end line names it first."""
        elapsed = time.monotonic() - self.started - sum(self.seconds.values())
        self.seconds = {name: elapsed, **self.seconds}

    def line(self) -> str:
        return "sweep steps: " + ", ".join(f"{name} {seconds:.1f} s" for name, seconds in self.seconds.items())


def sweep_leftover_parts(outputs: Sequence[Path], plan: removal_guard.RemovalList | removal_guard.ListMode,
                         cutoff: float, *, removing: bool, judged: JudgedOutputs | None = None) -> tuple[int, int]:
    """Judge, list and remove the target folder parts of each output that stays whole, one output at a time.

    Give the count of listed parts and the removal status. Each output prints one line.
    With judged, an output with no change since a judgment that listed nothing is skipped (List 2901).
    """
    if not outputs:
        return 0, 0
    try:
        guard = removal_guard.read()
    except removal_guard.Refused as error:
        print(f"no target folder parts listed: {removal_guard.single_line(error)}")
        return 0, 0
    listed = 0
    status = 0
    started = 0
    for output in outputs:
        if stop_requested():
            break
        started += 1
        parts, result = sweep_output_parts(output, plan, cutoff, guard, removing=removing, judged=judged)
        if parts.listed or parts.kept or parts.owner:
            print(parts.line())
        listed += len(parts.listed)
        status |= result
    if judged is not None and judged.skipped:
        print(f"sweep parts: {judged.skipped} of {started - judged.no_cargo} outputs have no change since their last judgment"
              + (f"; {judged.no_cargo} outputs have no Cargo folder" if judged.no_cargo else ""))
    if stop_requested():
        print(f"stopped by a signal after {started} outputs")
    return listed, status


# A build does not lift these refusals: only a change of the repository names, the unit names or the path forms does.
NAME_REFUSALS = frozenset({removal_guard.RefusalReason.UNAPPROVED_REPO, removal_guard.RefusalReason.UNAPPROVED_UNIT,
                           removal_guard.RefusalReason.UNMATCHED_FORM})


def sweep_output_parts(output: Path, plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float,
                       guard: removal_guard.RemovalGuard, *, removing: bool,
                       judged: JudgedOutputs | None = None) -> tuple[OutputParts, int]:
    """Judge and list the parts of one output; with removing, remove them before the next output (List 2901).

    The judgment walk of each part gives its size and its fingerprint, so the list needs no second walk.
    The list is published with the rows of this output before their first removal: a run cut at any point leaves
    no removal without its list record. A build that holds a Cargo lock keeps the parts of its output with no notice.
    """
    parts = OutputParts(output)
    try:
        owner = os.stat(output, follow_symlinks=False).st_uid
    except OSError:
        return parts, 0
    if owner != os.geteuid():
        try:
            parts.owner = pwd.getpwuid(owner).pw_name
        except KeyError:
            parts.owner = f"uid {owner}"
        return parts, 0
    if copy := finished_output.lint_copy_keep(output):
        parts.keep(copy)
        return parts, 0
    # The times are read before the judgment, so a build that changes the output meanwhile makes its record differ.
    folders = target_leftovers.folder_times(output) if judged is not None else ""
    if judged is not None:
        if judged.skips(output, folders, cutoff):
            return parts, 0
        # Such an output can have no record, so it is not one that changed.
        if not folders and not any(profile_folders(output)):
            judged.no_cargo += 1
    found = target_leftovers.judge(output, cutoff)
    if isinstance(found, str):
        return parts, 0
    complete = found.complete
    for part in found.parts:
        try:
            with guard.check_part(output, part.path) as checked:
                stamp = (removal_guard.accept_survey(part.survey, checked) if part.survey is not None
                         else removal_guard.fingerprint(part.path, checked))
                if isinstance(plan, removal_guard.RemovalList):
                    _ = plan.add_checked_part(checked, output, part.size, part.kind.value, stamp)
        except (OSError, removal_guard.Refused) as error:
            parts.keep(removal_guard.single_line(error))
            complete = complete and isinstance(error, removal_guard.Refused) and error.reason in NAME_REFUSALS
            continue
        parts.listed.append(part.path)
        parts.listed_bytes += part.size
    if judged is not None and complete and not parts.listed:
        judged.save(output, folders, found.waiting)
    if not removing or not parts.listed or not isinstance(plan, removal_guard.RemovalList):
        return parts, 0
    listing = plan.publish()
    parts.removal_ran = True
    with finished_output.part_stage(output) as stage:
        status = removal_guard.remove_listed_rows(listing, hashlib.sha256(listing.read_bytes()).hexdigest(),
                                                  frozenset(parts.listed), guard, parts.record,
                                                  stop_requested=stop_requested)
    parts.lock_seconds, parts.lock_step = stage.lock_seconds, stage.lock_step
    return parts, status


@dataclass
class CargoHold:
    """The Cargo locks of one part, and the time of each step under them. A part that stays counts too."""

    group: finished_output.LeasedCargoGroup
    locks: ExitStack
    stage: finished_output.PartStage
    steps: StepTimes = field(default_factory=StepTimes)
    released: removal_guard.Removed | None = None

    def __post_init__(self) -> None:
        _ = self.locks.callback(self.release)

    def release(self) -> removal_guard.Removed:
        """Release the locks one time, and give the seconds of the hold and its longest step."""
        if self.released is None:
            # The locks call this method when they close, so the result is set before that.
            self.released = removal_guard.Removed()
            self.locks.close()
            seconds = time.monotonic() - self.steps.started
            name, longest = max(self.steps.seconds.items(), key=lambda step: step[1])
            step = f"{name} {longest:.2f} s"
            if seconds > self.stage.lock_seconds:
                self.stage.lock_seconds, self.stage.lock_step = seconds, step
            self.released = removal_guard.Removed(f"Cargo lock held {seconds:.2f} s ({step})", seconds)
        return self.released


PART_REASONS = frozenset(kind.value for kind in target_leftovers.Kind)


def remove_listed_part(row: removal_guard.ListedEntry, guard: removal_guard.RemovalGuard,
                       stage: finished_output.PartStage) -> removal_guard.Removed | removal_guard.Kept:
    """Remove one listed target folder part under the lease and Cargo locks of its output. Kind 3 has its own locks.

    The rule reads the output before the locks, so a slow disk does not hold a build (List 2901).
    """
    if row.reason not in PART_REASONS or not target_leftovers.names_part(row.path):
        return removal_guard.Kept("the row names no target folder part")
    if copy := finished_output.lint_copy_keep(row.anchor):
        return removal_guard.Kept(copy)
    if row.reason == target_leftovers.Kind.OLD_UNIT.value:
        return remove_old_unit(row, guard, stage)
    with guard.check_part(row.anchor, row.path) as checked, ExitStack() as locks:
        # A per-repository folder has one lease, the one its builds hold.
        children = checked.form is not removal_guard.Form.FIXED
        # An output in use gets no reads.
        with finished_output.form_folder_locks(row.anchor, children=children) as free:
            if isinstance(free, str):
                return removal_guard.Kept(free)
        times = part_times(row, checked)
        if isinstance(times, removal_guard.Kept):
            return times
        stage.open()
        lease = locks.enter_context(finished_output.form_folder_locks(row.anchor, children=children))
        if isinstance(lease, str):
            return removal_guard.Kept(lease)
        hold = CargoHold(finished_output.LeasedCargoGroup.OUTPUT_PART, locks, stage)
        with hold.steps.step("checks"):
            reason = finished_output.form_folder_use(row.anchor, guard)
        if reason:
            return removal_guard.Kept(reason)
        return remove_unchanged_part(row, checked, times, hold)


def part_times(row: removal_guard.ListedEntry, checked: removal_guard.CheckedEntry) -> str | removal_guard.Kept:
    """Run the rule of one listed part without a lock and give the change times that it read, or why the part stays."""
    times = target_leftovers.member_times(row.path)
    # One walk checks the row and gives the rule its newest time (List 2901).
    walked = row.surveyed(checked)
    part = target_leftovers.locked_leftover(row.path, unused_cutoff(time.time()), walked)
    return removal_guard.Kept(part) if isinstance(part, str) else times


def remove_unchanged_part(row: removal_guard.ListedEntry, checked: removal_guard.CheckedEntry, times: str,
                          hold: CargoHold) -> removal_guard.Removed | removal_guard.Kept:
    """Remove one part when nothing changed since part_times read it.

    Under the Cargo locks are only the checks and the move into the stage. The delete and the build log row come after
    them (List 6305). A part that cannot move goes under the locks.
    """
    with hold.steps.step("checks"):
        changed = target_leftovers.member_times(row.path) != times
    if changed:
        return removal_guard.Kept("a build changed the part, a sibling or a Cargo record after the check")
    account = delete_part(checked, hold)
    released = hold.release()
    result = record_part_removal(row, account, hold.stage.left)
    return released if result == removal_guard.Removed() else result


def delete_part(checked: removal_guard.CheckedEntry, hold: CargoHold) -> ConfirmedDeletion:
    """Move the part into the stage, release the locks and delete it there. A part that cannot move goes under the locks."""
    with ExitStack() as names:
        try:
            with hold.steps.step("names"):
                _ = names.enter_context(hold.stage.hold_names(checked))
            with hold.steps.step("checks"):
                checked.recheck()
            with hold.steps.step("rename"):
                staged = hold.stage.take(checked)
        except OSError as error:
            return ConfirmedDeletion(0, 1, fault=error)
        if staged is not None:
            _ = hold.release()
            return hold.stage.delete(staged)
        with hold.steps.step("delete"):
            return finished_output.remove_checked_entry(checked, hold.group)


type ProfileUses = dict[Path, tmp_sweep.ProcessUsesKnown | str]
# One process scan for each profile in one removal list run; each scan takes about 0.35 s on natedev.
PROFILE_USES: ContextVar[ProfileUses | None] = ContextVar("PROFILE_USES", default=None)


def profile_uses(profile: Path) -> tmp_sweep.ProcessUsesKnown | str:
    """Give the process paths of this user under a profile, scanned once in each removal list run."""
    scans = PROFILE_USES.get()
    if scans is None:
        return finished_output.user_process_uses(str(profile))
    if profile not in scans:
        scans[profile] = finished_output.user_process_uses(str(profile))
    return scans[profile]


def remove_old_unit(row: removal_guard.ListedEntry, guard: removal_guard.RemovalGuard,
                    stage: finished_output.PartStage) -> removal_guard.Removed | removal_guard.Kept:
    """Remove one listed kind 3 part under the Cargo locks of its profile, not under the output lease.

    A merge copy holds its lease for most of each day. Cargo selects its units and crate folders only under the
    Cargo locks, and the part is older than folders.unused_days and is not the newest of its name.
    The process scan of the profile runs once, before the first lock, so each lock hold stays short.
    The rule reads the part, its siblings and the Cargo records before the lock: on a slow disk these reads once held a
    build for 40 s (List 2901). Under the lock only their change times are read again, and a change keeps the part.
    """
    if not target_leftovers.OLD_UNIT_RULE.proved():
        return removal_guard.Kept("kind 3 rows wait for the old-unit proof record")
    profile = target_leftovers.part_profile(row.path)
    uses = profile_uses(profile)
    if isinstance(uses, str):
        return removal_guard.Kept(uses)
    if use := finished_output.path_use(uses, row.path):
        return removal_guard.Kept(use)
    with guard.check_part(row.anchor, row.path) as checked, ExitStack() as locks:
        if busy := target_leftovers.busy_lock(profile):
            return removal_guard.Kept(busy)
        times = part_times(row, checked)
        if isinstance(times, removal_guard.Kept):
            return times
        stage.open()
        cargo = finished_output.lock_trees([str(profile)])
        if isinstance(cargo, finished_output.TargetLockBusy):
            return removal_guard.Kept(f"the Cargo lock is busy: {cargo.path}")
        _ = locks.callback(finished_output.release, cargo.held)
        return remove_unchanged_part(row, checked, times,
                                     CargoHold(finished_output.LeasedCargoGroup.PROFILE_PART, locks, stage))


def record_part_removal(row: removal_guard.ListedEntry, account: ConfirmedDeletion, left: Path | None,
                        ) -> removal_guard.Removed | removal_guard.Kept:
    """Record the removal of one part in the build log with its path in the output, and give its result.

    After a failure the entry can be in a stage. Then left is its place there, and the result names both paths.
    """
    def unfinished(detail: str, *, stop: bool = False) -> removal_guard.Kept:
        if left is None:
            return removal_guard.Kept(detail, stop=stop)
        return removal_guard.Kept(f"the entry from {row.path} is in {left}: {detail}", stop=stop, state="in a stage")

    on_failure = SWEEP_NOTICES.get().record_failure
    stop = account.fault is not None and ends_output(account.fault)
    extent: Literal["whole", "partial"] = "partial" if account.failures else "whole"
    if account.removed and not finished_output.record_sweep_removal(
            str(row.path), "leftover part", account.bytes, extent, time.time()):
        if not account.failures:
            return removal_guard.Removed("cannot save the removal in the build log")
        detail = "cannot save the partial removal in the build log"
        on_failure(row.path, finished_output.SweepFailure(finished_output.SweepFailureKind.INCOMPLETE_REMOVAL, detail))
        return unfinished(detail)
    if stop and account.fault is not None:
        # The cause holds for each part of the output: one notice and one line for the output (List 2901).
        detail = removal_guard.single_line(account.fault)
        on_failure(row.path, finished_output.SweepFailure(finished_output.SweepFailureKind.INCOMPLETE_REMOVAL, detail))
        return unfinished(detail, stop=True)
    if account.failures or not account.removed:
        on_failure(row.path, finished_output.SweepFailure(finished_output.SweepFailureKind.INCOMPLETE_REMOVAL))
        return unfinished("removal did not complete" if left is None or account.fault is None
                          else removal_guard.single_line(account.fault))
    return removal_guard.Removed()


def release_verify_pair(path: Path, parent: build_folders.AuthorizedRemovalParent,
                        removed: removal_guard.Removed) -> removal_guard.Removed:
    """Remove the lock and lease of a removed Verify output. A later checkout at the same path makes them again."""
    try:
        release = build_folders.release_removed_folder(path, parent=parent)
    except (OSError, RuntimeError, ValueError) as error:
        fault = removal_guard.single_line(error)
    else:
        if release in (build_folders.FolderPairRelease.RELEASED, build_folders.FolderPairRelease.PAIR_ABSENT):
            return removed
        fault = release.value
    detail = f"the lock and lease stay: {fault}"
    return removal_guard.Removed(f"{removed.detail}. {detail}" if removed.detail else detail)


def full_sweeps() -> dict[str, str]:
    from scripts.lint import aws_package_sweep, base_sweep, picture_sweep

    return {picture_sweep.REASON: "picture", base_sweep.REASON: "base",
            aws_package_sweep.REASON: aws_package_sweep.LABEL}


def remove_listed_output(row: removal_guard.ListedEntry, guard: removal_guard.RemovalGuard,
                         ) -> removal_guard.Removed | removal_guard.Kept:
    if (kind := row_kind(row)) is None:
        return removal_guard.Kept(f"the reason {row.reason!r} is in no approved kind")
    if kind is removal_approval.RemovalKind.RETIRED_UNIT_BUILD:
        return removal_guard.Kept("only the retired unit sweep can remove this folder")
    if label := full_sweeps().get(row.reason):
        return removal_guard.Kept(f"only the full {label} sweep can remove this folder")
    if fault := (berth_output_fault() if kind is removal_approval.RemovalKind.CARGO_BERTH_OUTPUT
                 else removal_approval.approval_fault(kind)):
        return removal_guard.Kept(fault)
    if kind is removal_approval.RemovalKind.BUILD_OUTPUT and not BUILD_OUTPUT_RULE.proved():
        return removal_guard.Kept("old build output waits for the build-output proof record")
    # On the Mac each row is of the kind mac, so this check reads the reason.
    if row.reason == finished_output.IDLE_WORKTREE_OUTPUT_REASON and not IDLE_WORKTREE_OUTPUT_RULE.proved():
        return removal_guard.Kept("unused output of an open worktree waits for the idle-worktree-output proof record")
    on_failure = SWEEP_NOTICES.get().record_failure
    try:
        if row.path != row.anchor:
            try:
                with finished_output.part_stage(row.anchor) as stage:
                    return remove_listed_part(row, guard, stage)
            except OSError as error:
                if ends_output(error):
                    return removal_guard.Kept(removal_guard.single_line(error), stop=True)
                raise
        # The guard checks the path template before the removal opens any folder.
        _, form = guard.checked_location(row.path)
        idle_forms = {
            finished_output.IDLE_WORKTREE_OUTPUT_REASON: (removal_guard.Form.VERIFY, removal_guard.Form.SHORT),
            finished_output.IDLE_BERTH_REASON: (removal_guard.Form.SHORT,),
        }.get(row.reason)
        if form is removal_guard.Form.VERIFY if idle_forms is None else form not in idle_forms:
            return removal_guard.Kept("the folder form does not fit the reason of the row")
        with build_folders.authorized_removal_parent(row.path, root=guard.root) as parent:
            result = finished_output.remove_listed_output(
                row, guard, parent=parent, check_use=form_folder_use, on_failure=on_failure,
                record_delete=lambda path: record_target_deletes([path], known_targets=[path]),
            )
            if form is removal_guard.Form.VERIFY and isinstance(result, removal_guard.Removed):
                return release_verify_pair(row.path, parent, result)
            return result
    except removal_guard.Refused as error:
        on_failure(row.path, finished_output.SweepFailure(finished_output.SweepFailureKind.GUARD_REFUSAL, str(error)))
        raise


def measure_directory(directory: str, walk: CacheFolderWalk,
                      excluded: Collection[str] = (), *,
                      counted_inodes: Collection[InodeKey] = ()) -> DirectoryMeasurement:
    """Measure each inode once per folder and retain its first folder."""
    if directory in walk.folders:
        return DirectoryMeasurement(0, walk.folders[directory].folder_bytes)
    total = 0
    folder_total = 0
    for key, size in folder_file_blocks(directory, excluded):
        first = key not in walk.first_folder
        if not walk.observe(key, directory, size):
            continue
        folder_total += size
        if first and key not in counted_inodes:
            total += size
    return DirectoryMeasurement(total, folder_total)


def prune_doc_index(roots: list[str], budget: int, dry_run: bool, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    """List a rustdoc folder whose index exceeds the budget."""
    _ = lint_settings
    plan = BUILD_LIST.get()
    for root in roots:
        doc = Path(root) / DOC_DIR
        if not removal_guard.is_real_directory(doc):
            continue
        index = sum(directory_blocks(str(doc / name)) for name in MERGE_DIRS)
        if index <= budget:
            if dry_run:
                print(f"lint sweep: {doc} index is {mib(index)}, within the {mib(budget)} budget")
            continue
        lock = doc / DOC_LOCK_NAME
        held = try_lock(str(lock), create=False)
        if held is None:
            print(f"lint sweep: rustdoc lock unavailable at {lock}; doc kept")
            continue
        try:
            size = directory_blocks(str(doc))
            if isinstance(plan, removal_guard.RemovalList) and not dry_run:
                _ = plan.add_manual(removal_guard.Tool.DOC, doc, Path(root), size,
                                    "rustdoc index exceeds its budget", removal_guard.review_evidence(Path(root)))
            print(f"lint sweep: {doc} index is {mib(index)}, over the {mib(budget)} budget; manual review")
        finally:
            os.close(held)
    return 0


def when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, user_zone()).strftime("%Y-%m-%d %H:%M")


def scan_roots(roots: list[str], trees: list[str], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Scan:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    discovered = roots.discovered if isinstance(roots, DiscoveredTargetRoots) else tuple(target_dirs(roots, lint_settings=lint_settings))
    scan = Scan(discovered_targets=discovered)
    owners = group_roots(trees, scan, lint_settings=lint_settings)
    for root in roots:
        if scan.groups:
            walk(root, None, owners, scan, lint_settings=lint_settings)
        else:
            whole = WholeTargetTake(root)
            whole.retained.add(os.path.join(root, "doc", ".lock"))
            walk(root, whole, owners, scan, lint_settings=lint_settings)
            scan.whole_targets.append(whole)
    return scan


def choose_whole_entries(scan: Scan) -> None:
    for whole in scan.whole_targets:
        orphan_paths = [path for orphan in scan.orphans for path in orphan.entries
                        if Path(path).is_relative_to(whole.target)]
        protected = {str(parent) for path in (*whole.retained, *orphan_paths)
                     for parent in Path(path).parents if parent.is_relative_to(whole.target)}
        removable = set(whole.observed) - protected
        whole.entries = [path for path in whole.observed if path in removable
                         and str(Path(path).parent) not in removable]
        whole.observed = {path: version for path, version in whole.observed.items() if path not in protected}


def scan_floor_roots(roots: list[str], trees: dict[str, list[str]], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Scan:
    """Scan independent targets with bounded IO concurrency and no cargo locks."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    discovered = tuple(roots.discovered) if isinstance(roots, DiscoveredTargetRoots) else tuple(roots)
    output_index = OUTPUT_ROOTS.get()
    mac_session = MAC_FLOOR_SESSION.get()

    def scan_target(cluster: tuple[str, ...]) -> Scan:
        output_token = OUTPUT_ROOTS.set(output_index)
        session_token = MAC_FLOOR_SESSION.set(mac_session)
        try:
            scan = scan_roots(DiscoveredTargetRoots(cluster, discovered),
                              [tree for root in cluster for tree in trees[root]], lint_settings=lint_settings)
            choose_whole_entries(scan)
            for root in cluster:
                scan.target_bytes[root] = sum(scan.blocks[key] for key in scan.target_links.get(root, {}))
            return scan
        finally:
            MAC_FLOOR_SESSION.reset(session_token)
            OUTPUT_ROOTS.reset(output_token)

    connected_roots = output_index.connected_roots_for
    clusters: list[tuple[str, ...]] = []
    assigned: set[str] = set()
    for root in roots:
        if root not in assigned:
            cluster = tuple(path for path in connected_roots(root) if path in roots)
            clusters.append(cluster)
            assigned.update(cluster)
    if not clusters:
        return Scan(discovered_targets=discovered)
    if len(clusters) == 1:
        return scan_target(clusters[0])
    combined = Scan(discovered_targets=discovered)
    with ThreadPoolExecutor(max_workers=lint_settings.whole("sweep_scan_workers")) as workers:
        for scan in workers.map(scan_target, clusters):
            combined.blocks.update(scan.blocks)
            combined.links.update(scan.links)
            combined.groups.extend(scan.groups)
            combined.orphans.extend(scan.orphans)
            combined.whole_targets.extend(scan.whole_targets)
            combined.target_bytes.update(scan.target_bytes)
            combined.target_links.update(scan.target_links)
    return combined


class WorkspaceSweepSkip(Enum):
    BUSY_TRIM = "a saved trim has active output"


def sweep(roots: list[str], trees: list[str], budget: int, source: str, dry_run: bool,
          recent_minutes: float, *, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
          trim_recovery: TrimRecovery = TrimRecovery.EVERY_SAVED_TRIM,
          proc: str = PROC_DIR) -> int | WorkspaceSweepSkip:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if trim_recovery is TrimRecovery.INSIDE_SWEPT_ROOTS:
        outside = saved_trim_outside(roots)
        if outside is not None:
            # The workspace sweep that saved it finishes it.
            print(f"lint sweep: {outside} has a saved trim with output outside it; skipped")
            return 0
    scan = scan_roots(roots, trees, lint_settings=lint_settings)
    total = sum(scan.blocks.values())
    label = ", ".join(roots)
    state = "within" if total <= budget else "over"
    print(f"lint sweep: {label} is {gib(total)}, {state} the {gib(budget)} budget ({source})")
    now = time.time()
    if not dry_run:
        for root in roots:
            try:
                saved = read_trim_intent(trim_intent_path(root))
            except (OSError, ValueError, KeyError):
                continue
            if trim_output_uses(saved, lint_settings=lint_settings, proc=proc):
                print(f"lint sweep: saved trim for {root} has active output; skipped")
                return WorkspaceSweepSkip.BUSY_TRIM
    left, failures = shrink(
        scan, total, budget, dry_run,
        lambda group: (float(group.last_used > now - recent_minutes * 60), *unit_age(group, now)),
        lint_settings=lint_settings, roots=roots)[:2]
    if left > budget:
        print(
            f"lint sweep: {gib(left)} remains over budget in output this sweep never removes"
            + " (test-run folders, files it cannot match to a build unit, doc/ under its own budget)"
        )
    return 1 if failures else 0


def shrink(
    scan: Scan, total: int, budget: int, dry_run: bool, removal_order: RemovalOrder
, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    roots: Sequence[str] = (),
) -> tuple[int, int, list[tuple[Group, int]]]:
    """List the orphans first. Then list groups until the estimate fits the budget."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    verb, result = "review", "would leave"
    remaining = dict(scan.links)
    failures = 0
    taken: list[tuple[Group, int]] = []
    if scan.orphans:
        orphaned = 0
        for group in scan.orphans:
            anchor = max((root for root in roots if Path(group.build_tree).is_relative_to(root)), key=len,
                         default="")
            account = reclaim(group, scan, remaining, dry_run, lint_settings=lint_settings, anchor=anchor,
                              reason="copied output whose build unit is gone")
            orphaned += account.bytes
            taken.append((group, account.bytes))
        total -= orphaned
        print(
            f"lint sweep: {verb} {sum(len(group.entries) for group in scan.orphans)} orphaned files ({gib(orphaned)}),"
            + f" copied-up output whose build unit is gone; {result} {gib(total)}"
        )
    if total <= budget:
        return total, failures, taken
    chosen: list[Group] = []
    left = total
    for group in sorted(scan.groups, key=removal_order):
        if left <= budget:
            break
        chosen.append(group)
        anchor = max((root for root in roots if Path(group.build_tree).is_relative_to(root)), key=len, default="")
        account = reclaim(group, scan, remaining, dry_run, lint_settings=lint_settings, anchor=anchor)
        left -= account.bytes
        taken.append((group, account.bytes))
    if chosen:
        units = sum(1 for group in chosen if group.kind == "unit")
        uses = [group.last_used for group in chosen]
        print(
            f"lint sweep: {verb} {units} build units and {len(chosen) - units} incremental dirs"
            + f" ({gib(total - left)}), last used {when(min(uses))}"
            + f" to {when(max(uses))}; {result} {gib(left)}"
        )
    return left, failures, taken


@dataclass(frozen=True)
class MacFloorSession:
    """The Mac supervisor keeps this pipe open until the offload sweep ends."""

    supervisor_pipe_fd: int


class NoOffloadCancellation(Enum):
    CURRENT = "no offload cancellation"


MAC_FLOOR_WORKER_FLAG = "--mac-floor-worker"
MAC_FLOOR_DEADLINE_FLAG = "--mac-floor-deadline"
MAC_FLOOR_CLEANUP_RECORD = "mac_floor_cleanup=complete"
MAC_FLOOR_SESSION: ContextVar[MacFloorSession | NoOffloadCancellation] = ContextVar(
    "mac_floor_session", default=NoOffloadCancellation.CURRENT)


class MacFloorReaderCancelled(Exception):
    """A directory reader can stop because the SSH caller has left."""


def check_mac_floor_reader() -> None:
    session = MAC_FLOOR_SESSION.get()
    if isinstance(session, MacFloorSession) and select.select([session.supervisor_pipe_fd], [], [], 0)[0]:
        raise MacFloorReaderCancelled


def supervise_mac_floor(command: Sequence[str], timeout: float) -> int:
    """End and reap the Mac sweep even if a directory read blocks."""
    if timeout <= 0:
        print("lint sweep: floor sweep timed out before startup", file=sys.stderr)
        print(MAC_FLOOR_CLEANUP_RECORD, flush=True)
        return 124
    deadline = time.monotonic() + timeout
    stop_reasons: list[int] = []

    def notice(signum: int, frame: FrameType | None) -> None:
        del frame
        if signum != signal.SIGCHLD:
            stop_reasons.append(signum)

    with ExitStack() as resources:
        ready, wake = socket.socketpair()
        _ = resources.enter_context(ready)
        _ = resources.enter_context(wake)
        wake.setblocking(False)
        for signum in (*CANCELLATION_SIGNALS, signal.SIGALRM, signal.SIGCHLD):
            _ = resources.callback(signal.signal, signum, signal.signal(signum, notice))
        _ = resources.callback(signal.set_wakeup_fd, signal.set_wakeup_fd(wake.fileno()))

        worker = subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True)
        assert worker.stdin is not None
        worker_status: int | None = None
        try:
            while not stop_reasons:
                worker_status = worker.poll()
                if worker_status is not None:
                    break
                remaining = max(0, deadline - time.monotonic())
                if not remaining or not select.select([ready], [], [], remaining)[0]:
                    break
                _ = ready.recv(4096)
            signum = stop_reasons[0] if stop_reasons else signal.SIGALRM
        finally:
            worker.stdin.close()
            if worker.returncode is None:
                try:
                    process_group.send_process_group(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _ = worker.wait()
    if worker_status is None:
        if signum == signal.SIGALRM:
            print("lint sweep: floor sweep timed out", file=sys.stderr)
            worker_status = 124
        else:
            print(f"lint sweep: floor sweep stopped by {signal.Signals(signum).name}", file=sys.stderr)
            worker_status = 128 + signum
    elif worker_status < 0:
        return 128 - worker_status
    print(MAC_FLOOR_CLEANUP_RECORD, flush=True)
    return worker_status


def target_dirs(roots: Sequence[str], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    checkouts: list[str] | UseConfiguredValue = UseConfiguredValue.CURRENT,
    known_trees: dict[str, list[str]] | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[str]:
    return cargo_output.target_dirs(roots, lint_settings=lint_settings, checkouts=checkouts,
                                    known_trees=known_trees, check_cancelled=check_mac_floor_reader)


def physical_root(path: str) -> str:
    matches = [root for root in OUTPUT_ROOTS.get().output_roots() if Path(path).is_relative_to(root)]
    return max(matches, key=len) if matches else path


def selected_inodes(group: FloorTake) -> list[InodeKey]:
    filesystem = FLOOR_FILESYSTEM.get()
    return [key for key in group.inodes if not isinstance(filesystem, FilesystemFloor) or key[0] == filesystem.device]


def group_unchanged(group: FloorTake) -> bool:
    """Validate recorded paths, without another directory scan under the lock."""
    for path, observed in group.observed.items():
        try:
            stat = os.lstat(path)
        except OSError:
            return False
        if output_version(stat) != observed:
            return False
    return True


def shrink_floor(
    scan: Scan, total: int, budget: int, dry_run: bool,
    tree_targets: dict[str, str], trees: dict[str, list[str]],
    busy: dict[str, FloorProtection], removal_order: RemovalOrder,
    planned_at: float, owners: TargetOwnerIndex,
*,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    policy: MacFloor | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> tuple[int, int, list[tuple[FloorTake, int]]]:
    """Lock one target at a time to verify the proposed entries."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    orphan_batches: dict[str, list[FloorTake]] = {}
    target_batches: dict[str, list[FloorTake]] = {}
    for groups, target_groups in ((scan.orphans, orphan_batches), (scan.groups, target_batches)):
        for group in sorted(groups, key=removal_order):
            if not selected_inodes(group):
                continue
            root = tree_targets[group.build_tree]
            target_groups.setdefault(root, []).append(group)
    for whole in scan.whole_targets:
        if selected_inodes(whole):
            target_batches.setdefault(whole.target, []).append(whole)
    batches = list(orphan_batches.items()) + sorted(
        target_batches.items(),
        key=lambda batch: (max(target_last_use(root, [
            group for group in batch[1] if isinstance(group, Group)
        ], scan.discovered_targets) for root in OUTPUT_ROOTS.get().connected_roots_for(batch[0])), batch[0]),
    )
    remaining = dict(scan.links)
    taken: list[tuple[FloorTake, int]] = []
    attempted: list[FloorTake] = []
    failures = 0
    orphaned_bytes = 0
    left = total
    for root, candidates in batches:
        if left <= budget:
            break
        paired_roots = OUTPUT_ROOTS.get().pair_roots_for(root)
        if first_use(busy, paired_roots) is not None:
            continue
        current_holds = (build_hold_targets(paired_roots, trees, lint_settings=lint_settings, proc=PROC_DIR)
                         if not isinstance(policy, MacFloor) else {})
        current_uses: dict[str, TargetUse | LockHeld] = {}
        if isinstance(policy, MacFloor):
            current_uses.update(policy.uses(paired_roots))
        else:
            for paired in paired_roots:
                current_uses.update(process_use(paired, owners))
        current_holds = {path: use for path, use in current_holds.items() if path in paired_roots}
        current_uses = {path: use for path, use in current_uses.items() if path in paired_roots}
        if current_holds or current_uses:
            busy.update(spread_over_pairs({**current_holds, **current_uses}, scan.discovered_targets))
            continue
        with ExitStack() as guards:
            lock = scratch.judgment_lock
            blocked_pair = False
            held_copies: set[CopyBuildOutput] = set()
            for paired in paired_roots:
                try:
                    copies = output_copy_leases(paired)
                except (OSError, RuntimeError) as error:
                    busy[paired] = report_unverified_copy(paired, error)
                    blocked_pair = True
                    break
                for copy in copies:
                    if copy in held_copies:
                        continue
                    if not guards.enter_context(build_folders.collector_lease(copy.checkout, wait=False)):
                        busy[paired] = LockHeld(copy.lock)
                        blocked_pair = True
                        break
                    held_copies.add(copy)
                if blocked_pair:
                    break
                if not guards.enter_context(lock(Path(paired))):
                    busy[paired] = LockHeld(os.path.join(paired, ".claude-busy"))
                    blocked_pair = True
                    break
            if blocked_pair:
                continue
            pair_trees = output_lock_trees(paired_roots,
                [tree for paired in paired_roots for tree in trees.get(paired, [])],
                [path for candidate in candidates for path in candidate.entries])
            locks = lock_trees(pair_trees)
            if isinstance(locks, TargetLockBusy):
                busy[root] = LockHeld(locks.path)
                continue
            try:
                changed = False
                for paired in paired_roots:
                    root_groups = [group for group in scan.groups if tree_targets[group.build_tree] == paired]
                    if target_last_use(paired, root_groups, scan.discovered_targets) > planned_at:
                        changed = True
                        break
                if changed:
                    continue
                doc_lock = os.path.join(root, "doc", ".lock")
                whole_batch = any(isinstance(candidate, WholeTargetTake) for candidate in candidates)
                if whole_batch and os.path.isdir(os.path.dirname(doc_lock)) and (
                        os.path.exists(doc_lock)):
                    held = try_lock(doc_lock)
                    if held is None:
                        busy[root] = LockHeld(doc_lock)
                        continue
                    locks.held.append(held)
                if whole_batch:
                    checked = set(target_lock_paths(pair_trees)) | {doc_lock}
                    extra = {path for candidate in candidates if isinstance(candidate, WholeTargetTake)
                             for path in candidate.retained if os.path.basename(path) in (*LOCK_NAMES, scratch.STYLE_LOCK_NAME)
                             and path not in checked}
                    blocked = False
                    for path in sorted(extra):
                        held = try_lock(path)
                        if held is None:
                            busy[root] = LockHeld(path)
                            blocked = True
                            break
                        locks.held.append(held)
                    if blocked:
                        continue
                for group in candidates:
                    if left <= budget:
                        break
                    if not group_unchanged(group):
                        continue
                    if isinstance(policy, MacFloor):
                        current_claims = policy.claims_before_removal(paired_roots)
                        if current_claims:
                            busy.update(current_claims)
                            break
                    attempted.append(group)
                    account = reclaim(group, scan, remaining, dry_run, lint_settings=lint_settings,
                                      anchor=root, reason="below the free-space floor")
                    left -= account.bytes
                    taken.append((group, account.bytes))
                    if isinstance(group, Group) and group.kind == "orphan":
                        orphaned_bytes += account.bytes
            finally:
                release(locks.held)
    verb, result = "review", "would leave"
    orphans = [group for group in attempted if isinstance(group, Group) and group.kind == "orphan"]
    if orphans:
        print(f"lint sweep: {verb} {sum(len(group.entries) for group in orphans)} orphaned files ({gib(orphaned_bytes)}),"
              + f" copied-up output whose build unit is gone; {result} {gib(left)}")
    groups = [group for group in attempted if isinstance(group, Group) and group.kind != "orphan"]
    if groups:
        units = sum(group.kind == "unit" for group in groups)
        uses = [group.last_used for group in groups]
        freed = total - left - orphaned_bytes
        print(f"lint sweep: {verb} {units} build units and {len(groups) - units} incremental dirs"
              + f" ({gib(freed)}), last used {when(min(uses))} to {when(max(uses))}; {result} {gib(left)}")
    return left, failures, taken


def target_last_use(root: str, groups: list[Group], discovered: Sequence[str] = ()) -> float:
    """Newest workspace step or build-unit use in a target."""
    try:
        stamp_used = os.stat(os.path.join(root, USE_STAMP)).st_mtime
    except OSError:
        stamp_used = 0.0
    if not groups and not stamp_used:
        newest = 0.0
        for entry in listing(root):
            if (entry.name == ".claude-busy" or entry.name in LOCK_NAMES
                    or any(target == entry.path or target.startswith(entry.path + os.sep)
                           for target in discovered if target != root)):
                continue
            try:
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
        return newest
    return max(stamp_used, max((group.last_used for group in groups), default=0.0))


def floor_record_path() -> Path:
    from scripts.lint import tmp_sweep

    filesystem = FLOOR_FILESYSTEM.get()
    stem = filesystem.record_stem if isinstance(filesystem, FilesystemFloor) else "floor"
    return tmp_sweep.state_dir() / f"{stem}.json"


def record_target_deletes(paths: Sequence[str], *, known_targets: Sequence[str] = (),
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    roots = {os.path.realpath(root) for root in known_targets}
    for path in paths:
        if os.path.realpath(path) in roots:
            continue
        target = enclosing_cargo_target(path, lint_settings=lint_settings)
        if isinstance(target, EnclosingCargoTarget):
            roots.add(target.folder)
    finished_output.record_deleted_targets(roots)


def floor_record_or_new(previous: NoFloorRecord | FloorRecord, free: int) -> FloorRecord:
    """Use the saved record, or start a record with this free-space reading."""
    return previous if isinstance(previous, FloorRecord) else FloorRecord(
        time.time(), free, 0, NoDeliveredAlert(), NoDeliveredAlert())


def _valid_pid(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def read_floor_record(path: Path) -> NoFloorRecord | FloorRecord:
    try:
        value = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return NoFloorRecord()
    if not isinstance(value, dict):
        return NoFloorRecord()
    data = cast(dict[str, object], value)
    measured = data.get("measured_at")
    free = data.get("free_bytes")
    caches = data.get("build_cache_bytes")
    alert = data.get("last_alert_at")
    push = data.get("last_push_at")
    if not finite_number(measured) or not finite_number(free) or not finite_number(caches):
        return NoFloorRecord()
    if alert is not None and not finite_number(alert):
        return NoFloorRecord()
    if push is not None and not finite_number(push):
        return NoFloorRecord()
    history = DeliveredAlert(float(alert)) if alert is not None else NoDeliveredAlert()
    push_history = DeliveredAlert(float(push)) if push is not None else NoDeliveredAlert()
    roots = data.get("held_roots")
    held_roots: UnknownHeldRoots | KnownHeldRoots = UNKNOWN_HELD_ROOTS
    if isinstance(roots, list) and all(isinstance(root, str) for root in cast(list[object], roots)):
        held_roots = KnownHeldRoots(frozenset(cast(list[str], roots)))
    lock_alert: FloorLockAlertState = NoFloorLockAlert()
    saved_alert = data.get("lock_alert")
    if isinstance(saved_alert, dict):
        saved = cast(dict[str, object], saved_alert)
        pid, started = saved.get("pid"), saved.get("started_at")
        if _valid_pid(pid):
            if finite_number(started):
                lock_alert = DeliveredFloorLockAlert(pid, float(started))
            observed = saved.get("first_observed_at")
            delivered = saved.get("alert_delivered")
            if finite_number(observed) and observed >= 0 and isinstance(delivered, bool):
                lock_alert = (ReportedUnreadableFloorHold(pid, float(observed)) if delivered
                              else ObservedUnreadableFloorHold(pid, float(observed)))
    filesystem = data.get("filesystem", "")
    measured_roots = data.get("measured_roots", [])
    crossing: PhoneCrossing = AbovePhoneFloor()
    saved_crossing = data.get("phone_crossing")
    if saved_crossing in ("under_pending", "under_pushed"):
        # Old receipts prove session delivery only. The phone still needs its first send.
        crossing = OpenPhoneCrossing(f"legacy-{float(measured):.9f}",
                                    CrossingReceipt.ACCEPTED if saved_crossing == "under_pushed"
                                    else CrossingReceipt.PENDING)
    elif isinstance(saved_crossing, dict):
        saved_channels = cast(dict[str, object], saved_crossing)
        identity = saved_channels.get("identity")
        if isinstance(identity, str) and identity:
            since = saved_channels.get("rearm_since")
            rearm = AboveRearmLine(float(since)) if finite_number(since) else BelowRearmLine()
            try:
                if saved_channels.get("retiring") is True or "recovery" in saved_channels:
                    # Old recovery records can already have retired the fall key.
                    if saved_channels.get("retired") is not True:
                        crossing = RetiringPhoneCrossing(identity, rearm)
                else:
                    crossing = OpenPhoneCrossing(identity, CrossingReceipt(saved_channels.get("natedev")),
                                                CrossingReceipt(saved_channels.get("phone")), rearm)
            except ValueError:
                crossing = OpenPhoneCrossing(identity)
    failure: NoFailure | FailurePending | FailureReported = NoFailure()
    saved_failure = data.get("failure")
    if saved_failure == "reported":
        failure = FailureReported()
    elif isinstance(saved_failure, dict):
        pending = cast(dict[str, object], saved_failure)
        status, detail = pending.get("status"), pending.get("detail")
        if isinstance(status, int) and not isinstance(status, bool) and isinstance(detail, str):
            failure = FailurePending(FloorFailureEvent(status, detail))
    cache_folders: CacheFoldersNotMeasured | MeasuredCacheFolders = CacheFoldersNotMeasured()
    saved_folders = data.get("cache_folders")
    saved_shared = data.get("shared_cache_inodes")
    if isinstance(saved_folders, dict) and isinstance(saved_shared, list):
        folders = cast(dict[str, object], saved_folders)
        valid = all(isinstance(size, int) and not isinstance(size, bool) and size >= 0 for size in folders.values())
        shared: dict[InodeKey, SharedCacheInode] = {}
        for item in cast(list[object], saved_shared):
            if not isinstance(item, list):
                valid = False
                break
            values = cast(list[object], item)
            if len(values) != 4 or not all(isinstance(value, int) and not isinstance(value, bool)
                                           and value >= 0 for value in values[:3]):
                valid = False
                break
            names = values[3]
            if not isinstance(names, list) or not all(isinstance(name, str) and name in folders
                                                     for name in cast(list[object], names)):
                valid = False
                break
            owners = frozenset(cast(list[str], names))
            if len(owners) < 2:
                valid = False
                break
            device, inode, size = cast(list[int], values[:3])
            shared[(device, inode)] = SharedCacheInode(size, owners)
        if valid:
            cache_folders = MeasuredCacheFolders(cast(dict[str, int], folders), shared)
    return FloorRecord(float(measured), int(free), int(caches), history, push_history, held_roots, lock_alert,
                       filesystem if isinstance(filesystem, str) else "",
                       tuple(cast(list[str], measured_roots)) if isinstance(measured_roots, list)
                       and all(isinstance(root, str) for root in cast(list[object], measured_roots)) else (), crossing, failure, cache_folders)


@contextmanager
def locked_floor_record(path: Path) -> Generator[NoFloorRecord | FloorRecord]:
    """Serialize floor measurements and alert receipts on one stable lock inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.stem + "-alert.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield read_floor_record(path)


def write_floor_record(path: Path, record: FloorRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    alert_at = record.alert_history.at if isinstance(record.alert_history, DeliveredAlert) else None
    push_at = record.push_history.at if isinstance(record.push_history, DeliveredAlert) else None
    data: dict[str, object] = {
        "measured_at": record.measured_at,
        "free_bytes": record.free_bytes,
        "build_cache_bytes": record.build_cache_bytes,
        "last_alert_at": alert_at,
        "last_push_at": push_at,
    }
    if isinstance(record.cache_folders, MeasuredCacheFolders):
        data["cache_folders"] = record.cache_folders.bytes_by_path
        data["shared_cache_inodes"] = [
            [device, inode, shared.bytes, sorted(shared.folders)]
            for (device, inode), shared in record.cache_folders.shared_inodes.items()]
    crossing = record.phone_crossing
    if isinstance(crossing, AbovePhoneFloor):
        data["phone_crossing"] = "above"
    else:
        saved_crossing: dict[str, object] = {"identity": crossing.identity}
        if isinstance(crossing.rearm, AboveRearmLine):
            saved_crossing["rearm_since"] = crossing.rearm.since
        if isinstance(crossing, OpenPhoneCrossing):
            saved_crossing.update(natedev=crossing.natedev.value, phone=crossing.phone.value)
        else:
            saved_crossing["retiring"] = True
        data["phone_crossing"] = saved_crossing
    if isinstance(record.failure, FailurePending):
        data["failure"] = {"status": record.failure.event.status, "detail": record.failure.event.detail}
    elif isinstance(record.failure, FailureReported):
        data["failure"] = "reported"
    else:
        data["failure"] = "none"
    if record.filesystem:
        data["filesystem"] = record.filesystem
        data["measured_roots"] = list(record.measured_roots)
    if isinstance(record.lock_alert, DeliveredFloorLockAlert):
        data["lock_alert"] = asdict(record.lock_alert)
    elif isinstance(record.lock_alert, (ObservedUnreadableFloorHold, ReportedUnreadableFloorHold)):
        data["lock_alert"] = {"pid": record.lock_alert.pid,
                              "first_observed_at": record.lock_alert.first_observed_at,
                              "alert_delivered": isinstance(record.lock_alert, ReportedUnreadableFloorHold)}
    if isinstance(record.held_roots, KnownHeldRoots):
        data["held_roots"] = sorted(record.held_roots.roots)
    _ = partial.write_text(json.dumps(data) + "\n")
    _ = partial.replace(path)


def common_cache_bytes(measurement: MeasuredCacheFolders, common: set[str]) -> int:
    """Count shared inodes once among the common folders."""
    total = sum(measurement.bytes_by_path[path] for path in common)
    for shared in measurement.shared_inodes.values():
        count = len(shared.folders & common)
        total -= max(0, count - 1) * shared.bytes
    return total


def cache_folder_growth(previous: NoFloorRecord | FloorRecord, current: MeasuredCacheFolders) -> int:
    """Compare only folders measured in both readings."""
    if not isinstance(previous, FloorRecord) or not isinstance(previous.cache_folders, MeasuredCacheFolders):
        return 0
    earlier = previous.cache_folders
    common = earlier.bytes_by_path.keys() & current.bytes_by_path.keys()
    return common_cache_bytes(current, common) - common_cache_bytes(earlier, common)


def read_disk_measurement() -> DiskMeasurement:
    path = store.root() / store.DISK_NAME
    try:
        raw = cast(object, json.loads(path.read_text()))
    except FileNotFoundError:
        return UnavailableDiskMeasurement("missing")
    except (OSError, ValueError):
        return UnavailableDiskMeasurement("unreadable")
    if not isinstance(raw, dict) or "outside_build_caches" not in raw or "previous_measured_at" not in raw or "outside_build_cache_totals" not in raw:
        return UnavailableDiskMeasurement("old shape")
    data = cast(dict[str, object], raw)
    try:
        measured_raw = data["measured_at"]
        previous_raw = data["previous_measured_at"]
        directories_raw = data["outside_build_caches"]
        totals_raw = data["outside_build_cache_totals"]
        if not isinstance(measured_raw, str) or not isinstance(directories_raw, list) or not isinstance(totals_raw, list):
            raise ValueError("invalid measurement")
        measured = datetime.fromisoformat(measured_raw.replace("Z", "+00:00"))
        if measured.tzinfo is None:
            raise ValueError("measurement lacks zone")
        comparison: NoEarlierDiskMeasurement | EarlierDiskMeasurement = NoEarlierDiskMeasurement()
        if previous_raw is not None:
            if not isinstance(previous_raw, str):
                raise ValueError("invalid previous measurement")
            earlier = datetime.fromisoformat(previous_raw.replace("Z", "+00:00"))
            if earlier.tzinfo is None:
                raise ValueError("previous measurement lacks zone")
            comparison = EarlierDiskMeasurement(earlier)
        directories: list[OutsideCacheDirectory] = []
        for item_raw in cast(list[object], directories_raw):
            item = item_raw
            if not isinstance(item, dict):
                raise ValueError("invalid directory")
            directory = cast(dict[str, object], item)
            name, size, growth = directory["path"], directory["bytes"], directory["growth_bytes"]
            child, child_growth = directory["largest_child_path"], directory["largest_child_growth_bytes"]
            if not isinstance(name, str) or not isinstance(size, int) or not isinstance(growth, int):
                raise ValueError("invalid directory figures")
            if child is not None and not isinstance(child, str):
                raise ValueError("invalid child")
            if child_growth is not None and not isinstance(child_growth, int):
                raise ValueError("invalid child growth")
            if (child is None) != (child_growth is None):
                raise ValueError("incomplete child")
            largest = LargestGrowingChild(child, child_growth) if child is not None and child_growth is not None else NoLargestGrowingChild()
            directories.append(OutsideCacheDirectory(name, size, growth, largest))
        growth_total = 0
        for total_raw in cast(list[object], totals_raw):
            if not isinstance(total_raw, dict):
                raise ValueError("invalid folder total")
            total = cast(dict[str, object], total_raw)
            if (not isinstance(total.get("label"), str) or not isinstance(total.get("bytes"), int)
                    or not isinstance(total.get("growth_bytes"), int)):
                raise ValueError("invalid folder figures")
            growth_total += cast(int, total["growth_bytes"])
        return AvailableDiskMeasurement(measured, comparison, directories, growth_total)
    except (KeyError, TypeError, ValueError, OverflowError):
        return UnavailableDiskMeasurement("old shape")


def pacific_time(timestamp: float | datetime) -> str:
    value = timestamp.astimezone(user_zone()) if isinstance(timestamp, datetime) else datetime.fromtimestamp(timestamp, user_zone())
    return value.strftime("%Y-%m-%d %H:%M %Z")


def movement(amount: int, increase: str, decrease: str) -> str:
    if amount > 0:
        return f"{increase} {gib(amount)}"
    if amount < 0:
        return f"{decrease} {gib(-amount)}"
    return f"stayed level at {gib(0)}"


def home_relative(path: str) -> str:
    """Replace the home folder prefix with a tilde."""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def alert_path(path: str, limit: int) -> str:
    path = home_relative(path)
    if len(path) <= limit:
        return path
    leaf = path.rsplit("/", 1)[-1]
    prefix = path[:max(0, limit - len(leaf) - 2)]
    return f"{prefix}…/{leaf}"


def unnamed_disk_fall(measurement: DiskMeasurement, free_fall: int, cache_growth: int,
                      previous: NoFloorRecord | FloorRecord) -> int:
    unaccounted = max(0, free_fall - cache_growth)
    if (isinstance(measurement, AvailableDiskMeasurement)
            and isinstance(measurement.comparison, EarlierDiskMeasurement)
            and isinstance(previous, FloorRecord) and measurement.measured_at.timestamp() > previous.measured_at):
        return unaccounted - min(max(measurement.outside_cache_growth_bytes, 0), unaccounted)
    return unaccounted


def finish_disk_walk_request(now: float, *, lint_settings: conf.ConfigRead) -> None:
    request = store.read_disk_walk_request()
    if isinstance(request, store.DiskWalkRequestState):
        return
    measurement = read_disk_measurement()
    if (isinstance(measurement, AvailableDiskMeasurement)
            and measurement.measured_at > datetime.fromisoformat(request["requested_at"])):
        message = fit_alert_text(lambda width: "\n".join([
            f"Folder walk for the {request['alert_at']} fall:",
            *disk_measurement_lines(measurement, 0, 0, now, False, width, lint_settings=lint_settings),
        ]), lint_settings=lint_settings)
        if not switch.allowed(WALK_ALERT) or send_floor_alert(message, lint_settings=lint_settings).accepted:
            (store.root() / store.DISK_WALK_REQUEST_NAME).unlink()


def disk_measurement_lines(measurement: DiskMeasurement, free_fall: int, cache_growth: int,
                           now: float, explain_fall: bool, path_limit: int,
                           previous: NoFloorRecord | FloorRecord = NO_FLOOR_RECORD, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[str]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if isinstance(measurement, UnavailableDiskMeasurement):
        return [f"buildlog-disk measurement unavailable ({measurement.reason})."]
    measurement_paths = lint_settings.whole("sweep_measurement_paths")
    age = now - measurement.measured_at.timestamp()
    measured_before_fall = (explain_fall and isinstance(previous, FloorRecord)
                            and measurement.measured_at.timestamp() <= previous.measured_at)
    stale = f"; stale by {int(age // 60)} minutes" if age > lint_settings.number("sweep_snapshot_max_age_seconds") else ""
    if isinstance(measurement.comparison, NoEarlierDiskMeasurement):
        lines = [f"buildlog-disk measured {pacific_time(measurement.measured_at)}{stale}."]
        lines.append("No earlier buildlog-disk measurement to compare; largest directories outside build caches:")
        ranked = sorted(measurement.directories, key=lambda item: item.bytes, reverse=True)[:measurement_paths]
    else:
        lines = [f"buildlog-disk measured {pacific_time(measurement.comparison.measured_at)} to {pacific_time(measurement.measured_at)}{stale}."]
        lines.append("Directories outside build caches that grew most:")
        ranked = sorted((item for item in measurement.directories if item.growth_bytes > 0), key=lambda item: item.growth_bytes, reverse=True)[:measurement_paths]
        lines.append(f"Measured folders {movement(measurement.outside_cache_growth_bytes, 'grew', 'shrank')} outside build caches.")
        if explain_fall and not measured_before_fall:
            unaccounted = max(0, free_fall - cache_growth)
            remainder = unnamed_disk_fall(measurement, free_fall, cache_growth, previous)
            covered = unaccounted - remainder
            coverage = ("cover all of it" if remainder == 0
                        else f"cover {gib(covered)}; {gib(remainder)} came after {pacific_time(measurement.measured_at)} or outside measured folders")
            lines.append(f"Of {gib(unaccounted)} of the fall beyond cache growth, measured folders {coverage}.")
    if measured_before_fall:
        unaccounted = max(0, free_fall - cache_growth)
        lines.append(f"The {gib(unaccounted)} fall beyond cache growth came after buildlog-disk's last measurement at {pacific_time(measurement.measured_at)}.")
    for item in ranked:
        detail = (f"grew {gib(item.growth_bytes)}, size {gib(item.bytes)}"
                  if isinstance(measurement.comparison, EarlierDiskMeasurement) else f"size {gib(item.bytes)}")
        lines.append(f"- {alert_path(item.path, path_limit)}: {detail}")
        if (isinstance(measurement.comparison, EarlierDiskMeasurement)
                and isinstance(item.largest_child, LargestGrowingChild)
                and item.largest_child.growth_bytes > item.growth_bytes / 2):
            lines.append(f"  largest child {alert_path(item.largest_child.path, path_limit)} grew {gib(item.largest_child.growth_bytes)}")
    if not ranked:
        lines.append("No directory growth is listed in this measurement.")
    return lines


def fit_alert_text(render: Callable[[int], str], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    """Try configured path widths and keep the final complete message."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    widths = tuple(map(int, lint_settings.words("sweep_message_path_widths")))
    limit = lint_settings.whole("sweep_message_limit")
    for index, width in enumerate(widths):
        message = render(width)
        if len(message) <= limit or index == len(widths) - 1:
            return message
    raise conf.Unusable("lint: sweep_message_path_widths needs at least one path width")


def floor_alert_text(now: float, removed: int, previous: NoFloorRecord | FloorRecord,
                     free_fall: int, cache_growth: int, reasons: list[str],
                     measurement: DiskMeasurement, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    comparison = (f"Since the previous sweep at {pacific_time(previous.measured_at)}, free space "
                  + f"{movement(-free_fall, 'rose', 'fell')} while build caches {movement(cache_growth, 'grew', 'shrank')}."
                  if isinstance(previous, FloorRecord) else "No earlier floor sweep to compare.")
    def render(path_limit: int) -> str:
        return "\n".join([
            f"Disk floor sweep at {pacific_time(now)} removed {gib(removed)} of build caches.",
            comparison,
            f"Alert threshold: {'; '.join(reasons)}.",
            *disk_measurement_lines(measurement, free_fall, cache_growth, now,
                                    isinstance(previous, FloorRecord), path_limit, previous, lint_settings=lint_settings),
        ])
    return fit_alert_text(render, lint_settings=lint_settings)


def holder_text(holder: FloorHolder, path_limit: int) -> str:
    """Describe one busy target, its size, and its process."""
    who = f"pid {holder.pid}" if holder.pid is not None else "a process"
    return f"{alert_path(holder.path, path_limit)} ({gib(holder.bytes)}): {who} {holder.how}"


def floor_out_of_reach_text(now: float, removed: int, free: int, floor: int,
                            holders: Sequence[FloorHolder], told: frozenset[str], ci_bytes: int,
                            measurement: DiskMeasurement, failures: int, *,
    protected: Sequence[tuple[str, int]] = (),
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    """Report disk pressure and the targets in use."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    def holder_line(holder: FloorHolder, path_limit: int) -> str:
        if holder.path in told:
            outcome = f"session {holder.session} was told"
        elif holder.session is not None:
            outcome = f"the message to session {holder.session} failed"
        else:
            outcome = "no session found"
        return f"- {holder_text(holder, path_limit)}; {outcome}"

    def render(path_limit: int) -> str:
        return "\n".join([
            f"Build cache cleanup removed {gib(removed)}. natedev still has only {gib(free)} free. Builds need {gib(floor)} free.",
            *(["These targets are in use. The sweep keeps their output."] if holders else []),
            *(holder_line(holder, path_limit) for holder in holders),
            f"Not swept: CI's targets ({gib(ci_bytes)}).",
            *([f"Could not remove {failures} {'path' if failures == 1 else 'paths'} this sweep; the next sweep tries again."] if failures else []),
            *protected_folder_lines(protected, path_limit, lint_settings=lint_settings),
            "No phone alert was attempted for this event.",
            *disk_measurement_lines(measurement, 0, 0, now, False, path_limit, lint_settings=lint_settings),
        ])
    return fit_alert_text(render, lint_settings=lint_settings)


def holder_message_text(holders: Sequence[FloorHolder], free: int, floor: int, removed: int, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    """Describe the targets one process holds, largest first."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    path_limit = int(lint_settings.words("sweep_message_path_widths")[0])
    limit = lint_settings.whole("sweep_message_limit")
    cleanup = ("The disk floor sweep removed all idle build output." if removed > 0
               else "The disk floor sweep lists idle build output for review.")
    count = len(holders)
    size = gib(sum(holder.bytes for holder in holders))
    pid = holders[0].pid if holders else None
    process = f"Pid {pid}" if pid is not None else "A process"
    header = [
        cleanup,
        f"natedev has {gib(free)} free, and builds need {gib(floor)} free.",
        f"{process} in your session holds {count} {'target' if count == 1 else 'targets'} ({size}).",
    ]
    footer = "When the process ends, the next sweep can list the output. If the process is stale, stop it."
    remaining = limit - len("\n".join([*header, footer]))
    lines: list[str] = []
    for holder in sorted(holders, key=lambda item: (-item.bytes, item.path)):
        line = f"- {holder_text(holder, path_limit)}"
        if len(line) + 1 > remaining:
            line = f"- {alert_path(holder.path, path_limit)} ({gib(holder.bytes)})"
        if len(line) + 1 <= remaining:
            lines.append(line)
            remaining -= len(line) + 1
    return "\n".join([*header, *lines, footer])


def leaf_directories(measurement: AvailableDiskMeasurement) -> list[OutsideCacheDirectory]:
    """Exclude parent folders when a measured child is available."""
    names = [item.path for item in measurement.directories]
    return [item for item in measurement.directories
            if not any(name.startswith(item.path.rstrip(os.sep) + os.sep) for name in names)]


def measure_protected_folders(roots: frozenset[str], excluded: frozenset[str], *,
                              walk: CacheFolderWalk) -> ProtectedFolderMeasurement:
    """Measure protected folders with the sweep's shared owner map."""
    measured: list[str] = []
    for path in sorted(roots):
        if not os.path.isdir(path) or not on_floor_filesystem(path):
            continue
        walk.folders[path] = measure_directory(path, walk, excluded)
        measured.append(path)
    return ProtectedFolderMeasurement(walk.sizes(measured), walk)


def protected_folder_lines(protected: Sequence[tuple[str, int]], path_limit: int, *,
                           lint_settings: conf.ConfigRead) -> list[str]:
    """Render the largest measured folders without disk access."""
    if not protected:
        return []
    largest = sorted(protected, key=lambda item: (-item[1], item[0]))[:lint_settings.whole("sweep_measurement_paths")]
    return ["These folders have no recorded evidence. The sweep protects them:",
            *(f"{alert_path(path, path_limit)}: holds {gib(size)}." for path, size in largest)]


def folder_choice(path: str, size: int) -> FolderChoice:
    """Describe measured folders without assuming their contents are build output."""
    folder = Path(path)
    name = " ".join(folder.name.split())
    label = home_relative(str(folder))
    if name.casefold() in ("trash", ".trash"):
        return FolderChoice(label, size, FolderChoiceKind.TRASH)
    # Only the configured scratch roots hold temporary work; a "scratch" name elsewhere is no proof.
    resolved = folder.expanduser().resolve()
    if any(resolved.is_relative_to(root.expanduser().resolve()) for root in scratch_roots()):
        return FolderChoice(label, size, FolderChoiceKind.SCRATCH)
    return FolderChoice(label, size, FolderChoiceKind.OTHER)


def folder_choices(measurement: DiskMeasurement | CurrentMacFolders, protected: Sequence[tuple[str, int]], shortfall: int, *,
                   now: float, lint_settings: conf.ConfigRead, held_targets: Sequence[str] = ()) -> FolderChoices:
    """Offer build output outside source checkouts and exclude held output from recommendations."""
    choices = [FolderChoice(home_relative(path), size, FolderChoiceKind.PROTECTED)
               for path, size in protected if size > 0]
    if isinstance(measurement, CurrentMacFolders):
        protected_labels = {item.label for item in choices}
        choices.extend(item for item in measurement.folders if item.bytes > 0 and item.label not in protected_labels)
    elif isinstance(measurement, AvailableDiskMeasurement):
        age = now - measurement.measured_at.timestamp()
        if 0 <= age <= lint_settings.number("sweep_snapshot_max_age_seconds"):
            protected_paths = {item[0] for item in protected}
            choices.extend(folder_choice(item.path, item.bytes) for item in leaf_directories(measurement)
                           if item.bytes > 0 and item.path not in protected_paths)
    held_paths = tuple(Path(path).expanduser().resolve() for path in held_targets)
    output_roots = OUTPUT_ROOTS.get().output_owners
    candidates: list[FolderChoice] = []
    for item in choices:
        path = Path(item.label).expanduser().resolve()
        if ((path / "Cargo.toml").exists() or (path / GIT_DIR).exists()
                or (path not in output_roots and not is_cargo_target(str(path), lint_settings=lint_settings))):
            continue
        if any(path.is_relative_to(held) or held.is_relative_to(path) for held in held_paths):
            item = replace(item, kind=FolderChoiceKind.HELD_OUTPUT)
        candidates.append(item)
    choices = sorted(candidates, key=lambda item: (-item.bytes, item.label))
    if not choices:
        return UNAVAILABLE_FOLDER_CHOICES
    eligible = [item for item in choices if item.kind is not FolderChoiceKind.HELD_OUTPUT]
    if not eligible:
        return HeldOnlyFolderChoices(tuple(choices))
    return (AvailableFolderChoices(tuple(choices)) if eligible[0].bytes >= shortfall
            else InsufficientFolderChoices(tuple(choices)))


@cache
def prepare_push_texts() -> None:
    """Add the notification module path once per process."""


def folder_recommendation(choices: FolderChoices, shortfall: int) -> str:
    """Describe the largest measured folder without held output for both alert channels."""
    if isinstance(choices, UnavailableFolderChoices):
        return "Folder sizes are unknown."
    if isinstance(choices, HeldOnlyFolderChoices):
        return ("Every measured folder holds output a build is using. "
                "The sweep frees it when the build ends.")
    largest = next(item for item in choices.choices if item.kind is not FolderChoiceKind.HELD_OUTPUT)
    if isinstance(choices, InsufficientFolderChoices):
        return (f"The largest folder is {largest.label} at {gib(largest.bytes)}. "
                f"Deleting it frees only part of the {gib(shortfall)} shortfall.")
    if largest.kind is FolderChoiceKind.TRASH:
        action = f"Delete {largest.label}"
        effect = "this frees"
    else:
        action = f"Review {largest.label} first"
        effect = "deleting it frees"
    return f"{action} (recommended): {effect} {gib(largest.bytes)}, which covers the {gib(shortfall)} shortfall."


def folder_choice_lines(choices: FolderChoices, shortfall: int, *, folder_count: int) -> list[str]:
    """List enough measured folders with full paths, within the folder count."""
    if isinstance(choices, UnavailableFolderChoices):
        lines = [folder_recommendation(choices, shortfall), "",
                 "Measure first (recommended): natedev lists folder sizes, then you choose what to delete.", "",
                 "Delete nothing: the disk stays low and builds can fail."]
    else:
        shown: list[FolderChoice] = []
        covered_paths: list[Path] = []
        covered = 0
        for item in choices.choices:
            if len(shown) >= folder_count or covered >= shortfall:
                break
            if item.bytes <= 0:
                continue
            path = Path(item.label).expanduser().resolve()
            if any(path.is_relative_to(previous) or previous.is_relative_to(path) for previous in covered_paths):
                continue
            shown.append(item)
            if item.kind is not FolderChoiceKind.HELD_OUTPUT:
                covered += item.bytes
                covered_paths.append(path)
        if shown and not isinstance(choices, HeldOnlyFolderChoices):
            largest = next(item for item in choices.choices if item.kind is not FolderChoiceKind.HELD_OUTPUT)
            if largest not in shown:
                shown[-1] = largest
        effects = {
            FolderChoiceKind.TRASH: "Deleting it removes discarded files.",
            FolderChoiceKind.SCRATCH: "Deleting it removes temporary work; check for work you still need.",
            FolderChoiceKind.OTHER: "Deleting it removes its contents; their use is unknown.",
            FolderChoiceKind.PROTECTED: ("It is protected: no build record shows what made it. "
                                         "Cleanup never deletes it. Deleting it removes its files."),
            FolderChoiceKind.HELD_OUTPUT: "A build is using output inside it; deleting it can break that build.",
        }
        lines = [f"{item.label}: holds {gib(item.bytes)}. {effects[item.kind]}" for item in shown]
        lines.append(folder_recommendation(choices, shortfall))
        lines.append("Delete nothing: builds can fail when the disk is full.")
    lines.append("natedev checks your choice before it deletes anything.")
    return lines


def disk_floor_push(free: int, floor: int, choices: FolderChoices, *,
                    machine: FloorMachine = FloorMachine.NATEDEV) -> RenderedPush:
    """Render free space, the alert line, and one folder recommendation."""
    if TYPE_CHECKING:
        from scripts.notify.push_texts import render
    else:
        prepare_push_texts()
        from scripts.notify.push_texts import render
    folder_action = ("In the natedev Claude session, reply measure or delete nothing."
                     if isinstance(choices, UnavailableFolderChoices)
                     else "In the natedev Claude session, reply delete nothing."
                     if isinstance(choices, HeldOnlyFolderChoices)
                     else f"In the natedev Claude session, say which {machine.value} folders to delete.")
    recommendation = folder_recommendation(choices, max(0, floor - free))
    if isinstance(choices, UnavailableFolderChoices):
        recommendation += (" Measure (recommended): natedev lists folder sizes, then you choose. "
                           "Delete nothing: free space stays low.")
    elif isinstance(choices, InsufficientFolderChoices):
        recommendation = recommendation.removesuffix(".") + "; the disk-floor-alerts duty notice lists every folder."
    return render("sweep.disk_floor", machine=machine.value, free=gib(free), floor=gib(floor), folder_action=folder_action,
                  recommendation=recommendation)


@dataclass(frozen=True)
class NoPhoneAlert:
    """This cleanup report goes only to the machine's session."""


NO_PHONE_ALERT = NoPhoneAlert()


def fit_disk_floor_push(free: int, floor: int, choices: FolderChoices, *,
                        lint_settings: conf.ConfigRead,
                        machine: FloorMachine = FloorMachine.NATEDEV) -> RenderedPush | NoPhoneAlert:
    """Use the unavailable text when the recommendation reaches the limit."""
    limit = lint_settings.whole("sweep_push_text_limit")
    for candidate in (choices, UNAVAILABLE_FOLDER_CHOICES):
        rendered = disk_floor_push(free, floor, candidate, machine=machine)
        if len(rendered.phone_message) < limit:
            return rendered
    print("lint sweep: phone text exceeds sweep_push_text_limit", file=sys.stderr)
    return NO_PHONE_ALERT


def crossing_send_argv(repeat: CrossingSendKey | NoCrossingSend) -> list[str]:
    """Give each channel its delivery key and repeat window."""
    return (["--key", repeat.key, "--repeat-minutes", f"{repeat.repeat_minutes:g}"]
            if isinstance(repeat, CrossingSendKey) else [])


def run_send(command: list[str], label: str, *, input: str | None, timeout: float) -> FloorChannelOutcome:
    """Run either sender and report delivery, queuing, or failure."""
    try:
        result = subprocess.run(command, input=input, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"lint sweep: {label} failed: {error}", file=sys.stderr)
        return FloorChannelOutcome.FAILED
    outcome = {send_result.EXIT["sent"]: FloorChannelOutcome.DELIVERED,
               send_result.EXIT["queued"]: FloorChannelOutcome.QUEUED}.get(result.returncode, FloorChannelOutcome.FAILED)
    if outcome.accepted:
        print(f"lint sweep: {label} {outcome.value}")
    else:
        print(f"lint sweep: {label} failed ({result.returncode}): {failure_detail(result)}", file=sys.stderr)
    return outcome


def send_holder_message(session: str, message: str, *,
    repeat: CrossingSendKey | NoCrossingSend = NO_CROSSING_SEND,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> FloorChannelOutcome:
    """Send a session message and distinguish delivery, queuing, and failure."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    command = session_send_argv(session, *crossing_send_argv(repeat), lint_settings=lint_settings, urgent=False)
    return run_send(command, f"message to {session}", input=message,
                    timeout=send_budget.seconds(lint_settings.number("sweep_sender_timeout_seconds")))


def send_floor_holder_messages(holders: Sequence[FloorHolder], free: int, floor: int, removed: int, *,
                               lint_settings: conf.ConfigRead) -> frozenset[str]:
    """Tell each live holder's session once and return the paths it accepted."""
    groups: dict[tuple[str, int, str], list[FloorHolder]] = {}
    for holder in holders:
        if holder.session is not None and holder.pid is not None and isinstance(holder.start, Started):
            groups.setdefault((holder.session, holder.pid, holder.start.start), []).append(holder)
    told: set[str] = set()
    repeat_minutes = lint_settings.number("sweep_alert_interval_seconds") / 60
    limit = lint_settings.whole("sweep_message_limit")
    for (session, pid, start), group in groups.items():
        paths = sorted({holder.path for holder in group})
        digest = hashlib.sha256(json.dumps(paths).encode()).hexdigest()
        key = CrossingSendKey(f"floor-holder:{pid}:{start}:{digest}", repeat_minutes)
        message = holder_message_text(group, free, floor, removed, lint_settings=lint_settings)
        if len(message) > limit or process_start(pid) != Started(start):
            continue
        if send_holder_message(session, message, repeat=key, lint_settings=lint_settings).accepted:
            told.update(paths)
    return frozenset(told)


def mac_switched_off() -> bool:
    """The machine switch enabled.mac=off stops the Mac disk floor push (List 2531)."""
    from scripts.mac_test import mac_test

    return mac_test.machine_switched_off("mac")


def disk_floor_channels() -> FloorAlertChannels:
    """Keep phone delivery disabled until the user records a current approval."""
    if TYPE_CHECKING:
        from scripts.notify.push_texts import approval_date
    else:
        prepare_push_texts()
        from scripts.notify.push_texts import approval_date
    return (FloorAlertChannels.NATEDEV_AND_PHONE if approval_date("sweep.disk_floor")
            else FloorAlertChannels.NATEDEV)


def send_phone_push(phone: RenderedPush, *,
    repeat: CrossingSendKey | NoCrossingSend = NO_CROSSING_SEND,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> FloorChannelOutcome:
    """Send the phone channel independently of the duty notice receipt."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if TYPE_CHECKING:
        from scripts.notify.push_texts import user_send_argv
    else:
        prepare_push_texts()
        from scripts.notify.push_texts import user_send_argv
        from scripts.notify import review
    command = user_send_argv(phone)
    command.extend(crossing_send_argv(repeat))
    return run_send(command, "phone alert", input=None,
                    timeout=send_budget.user_seconds(review.user_send_seconds()))


def send_floor_alert(message: str, *,
    repeat: CrossingSendKey | NoCrossingSend = NO_CROSSING_SEND,
    duty: staff.Duty = staff.Duty.DISK_FLOOR_ALERTS,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> FloorChannelOutcome:
    """Send the disk floor alert and return its channel outcome."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    plan = BUILD_LIST.get()
    if isinstance(plan, removal_guard.RemovalList):
        message += f"\nRemoval list: {plan.publish()}"
    filesystem = FLOOR_FILESYSTEM.get()
    if isinstance(filesystem, FilesystemFloor) and not filesystem.root_device:
        message = f"Filesystem {filesystem.key} at {filesystem.probe_path}:\n{message}"
    try:
        recipient = duty_alert.recipient(duty)
    except (OSError, ValueError) as error:
        print(f"lint sweep: cannot route the disk floor alert: {error}", file=sys.stderr)
        return FloorChannelOutcome.FAILED
    return send_holder_message(recipient.address, recipient.message(message), repeat=repeat, lint_settings=lint_settings)


def retire_floor_fall(identity: str, *, machine: FloorMachine,
                      lint_settings: conf.ConfigRead) -> bool:
    """Retire the fall key on natedev, where silence keeps both machines' pushes."""
    from scripts.notify import silence, push_texts

    command = push_texts.user_retire_argv("disk_floor", f"phone:{identity}")
    if machine is FloorMachine.MAC:
        remote = session_send.installed_sender_command(*command[2:], urgent=False)
        command = [*silence.SSH, remote]
    try:
        result = subprocess.run(command, text=True, capture_output=True,
                                timeout=send_budget.seconds(lint_settings.number("sweep_sender_timeout_seconds")))
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"lint sweep: cannot retire the fall push: {error}", file=sys.stderr)
        return False
    dropped = re.search(r"(?m)^dropped [0-9]+ kept push(?:es)?$", result.stdout)
    if result.returncode or dropped is None:
        print(f"lint sweep: cannot retire the fall push: {result.stderr or result.stdout}", file=sys.stderr)
    return dropped is not None



RootProtection = TargetUse | LockHeld | BuildHoldTarget | NoRecordedEvidence | UnverifiedCopyLease


@dataclass(frozen=True)
class PairHeld:
    """A root held only because a root of its own mappings is in use. It makes no other root held."""

    use: RootProtection


FloorProtection = RootProtection | PairHeld


def direct_use(protection: FloorProtection) -> RootProtection:
    """The use that protects a root, also when the root is held through its pair."""
    return protection.use if isinstance(protection, PairHeld) else protection


def first_use(busy: Mapping[str, FloorProtection], roots: Iterable[str]) -> RootProtection | None:
    """The first use among roots. A pair-held root is not in use."""
    for root in roots:
        use = busy.get(root)
        if use is not None and not isinstance(use, PairHeld):
            return use
    return None


def build_hold_targets(targets: Sequence[str], known_trees: dict[str, list[str]], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    proc: str = PROC_DIR,
) -> dict[str, BuildHoldTarget]:
    return finished_output.build_hold_targets(
        targets, known_trees, lint_settings=lint_settings, proc=proc, mapped_workspaces=hold_workspaces,
        read_trees=lambda root, depth, settings: _build_trees(root, depth, lint_settings=settings),
    )


def hold_workspaces(target: Path) -> tuple[Path, ...]:
    index = OUTPUT_ROOTS.get()
    return tuple(index.workspaces[position].workspace_root for position in index.output_owners.get(target, ()))


def floor_roots(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> tuple[str, ...]:
    """Include the standing pool and the scratch root wherever configuration places them."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    roots = (*lint_settings.words("sweep_floor_roots"), str(copies.gates_root()))
    scratch = copy_record.root()
    if any(scratch.is_relative_to(Path(root).expanduser()) for root in roots):
        return roots
    return (*roots, str(scratch))


def floor_scan_targets(scan: Scan, idle: Sequence[str], target_uses: dict[str, float],
                       tree_targets: dict[str, str]) -> list[record.IdleFloorTarget]:
    """Estimate each target independently of the shortfall and all other takes."""
    _ = tree_targets
    candidates: dict[str, list[FloorTake]] = {root: [] for root in idle}
    for root in idle:
        owned = dict(scan.target_links[root])
        for group in (*scan.orphans, *scan.groups, *scan.whole_targets):
            inodes: list[InodeKey] = []
            for key in group.inodes:
                if owned.get(key, 0):
                    inodes.append(key)
                    owned[key] -= 1
            if inodes:
                candidates[root].append(replace(group, inodes=inodes))
    rows: list[record.IdleFloorTarget] = []
    for root in sorted(idle, key=lambda root: (target_uses[root], root)):
        counts: dict[InodeKey, int] = {}
        for group in candidates[root]:
            for key in group.inodes:
                counts[key] = counts.get(key, 0) + 1
        target_links = scan.target_links[root]
        outside_target = any(target_links[key] < scan.links[key] for key in counts)
        outside_candidates = any(count < target_links[key] for key, count in counts.items())
        remaining = {key: scan.links[key] for key in counts}
        takeable = sum(freed_by(group, scan, remaining).bytes for group in candidates[root])
        row: record.IdleFloorTarget = {
            "folder": root, "last_use": target_uses[root], "bytes": scan.target_bytes[root],
        }
        if takeable != row["bytes"]:
            row["takeable_bytes"] = takeable
            row["reason"] = ("links outside the target" if outside_target else
                             "links outside the take candidates" if outside_candidates else
                             "output outside take candidates")
        rows.append(row)
    return rows


@dataclass(frozen=True)
class AcquiredMacFloorLock:
    """The SSH worker holds the floor lock while it reads claims and lists output."""

    descriptor: int


class AcquireFloorLock(Enum):
    LOCALLY = "acquire the floor lock in the pass"


@contextmanager
def wait_for_mac_floor_lock(path: Path) -> Generator[AcquiredMacFloorLock]:
    """Wait for the previous sweep before reading mirror leases."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield AcquiredMacFloorLock(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class MacCullSettings:
    configuration: conf.ConfigRead
    idle_seconds: float

    @classmethod
    def read(cls, configuration: conf.ConfigRead) -> MacCullSettings:
        def idle_hours(value: str) -> int:
            hours = conf.positive_whole(value)
            if hours < 48:
                raise ValueError("must be at least 48 hours")
            return hours

        hours = configuration.value("cull_idle_hours", idle_hours, recover_invalid=False)
        return cls(configuration, hours * 3600)


class MacFloorReview(Enum):
    ONLY = "list output for review without removing it"


@dataclass(frozen=True)
class MacFloor:
    """List only marked output inside the approved Mac roots."""

    roots: tuple[str, ...]
    claims: floor_claims.ClaimSnapshot
    mirror: Path
    busy_mirrors: frozenset[Path] = frozenset()
    leased_mirrors: frozenset[Path] = frozenset()
    floor_lock: AcquiredMacFloorLock | AcquireFloorLock = AcquireFloorLock.LOCALLY
    cull: MacCullSettings | MacFloorReview = MacFloorReview.ONLY

    def allows(self, target: str) -> bool:
        path = Path(target)
        real = path.resolve()
        if path.is_symlink() or not any(real.is_relative_to(Path(root).expanduser().resolve()) for root in self.roots):
            return False
        if (path / USE_STAMP).is_file():
            return True
        for parent in (path, *path.parents):
            if not any(parent.resolve().is_relative_to(Path(root).expanduser().resolve()) for root in self.roots):
                break
            if (parent / floor_claims.MIRROR_MARK).is_file():
                return True
            if isinstance(copy_record.read_record(parent / copy_record.RECORD), copy_record.Registered):
                return True
        return False

    def uses(self, targets: Sequence[str]) -> dict[str, TargetUse | LockHeld]:
        from scripts.lint import tmp_sweep

        result: dict[str, TargetUse | LockHeld] = {}
        paths = tmp_sweep.lsof_paths(tuple(str(Path(root).expanduser().resolve()) for root in self.roots))
        for root in targets:
            if (not self.allows(root) or self.claims.holds(root, self.mirror)
                    or any(Path(root).resolve().is_relative_to(mirror.resolve()) for mirror in self.busy_mirrors)
                    or isinstance(paths, tmp_sweep.ProcessUsesUnavailable)):
                result[root] = LockHeld("Mac claim or process use is busy or unreadable")
            else:
                for path, pid, how in paths.paths:
                    if Path(path).is_relative_to(root):
                        result[root] = TargetUse(pid, how)
                        break
        return result

    def claims_before_removal(self, targets: Sequence[str]) -> dict[str, LockHeld]:
        """Read claims again for output outside the acquired mirror leases."""
        uncovered = [target for target in targets if not any(
            Path(target).resolve().is_relative_to(mirror.resolve()) for mirror in self.leased_mirrors)]
        if not uncovered:
            return {}
        claims = floor_claims.read_claims(conf.read("mac_test").number("probe_timeout_s"))
        return {target: LockHeld("Mac claim is busy or unreadable") for target in uncovered
                if claims.holds(target, self.mirror)}


class MacOutputLocation(Enum):
    MIRROR = "a registered mirror target"
    FIXED_CHECKOUT = "a fixed Mac checkout target"
    BUILD = "build output outside the source checkout"
    NUMBERED_COPY = "numbered copy output used to determine repository age"


@dataclass(frozen=True)
class MacBuildOutput:
    path: Path
    repository: str
    location: MacOutputLocation
    root: Path


class MacRunTrim(Enum):
    LEASED_MIRROR = "trim the current run's mirror target"


class WorkspaceReview(Enum):
    ONLY = "list workspace output for review"


class MacOutputRemoval(Enum):
    IN_USE = "a process uses an entry selected for removal"
    PROCESS_READ_EXPIRED = "the process read expired before removal"
    CHANGED = "the Cargo group changed after the scan"
    REPOSITORY_BUSY = "a run or claim prevents further removal in this repository"


# Tests keep scratch checkouts in CARGO_TARGET_TMPDIR. The trim keeps that folder: the guard never removes Git work.
MAC_TARGET_TMP_DIR = "tmp"
MAC_LOOSE_CARGO_DIRS = (FINGERPRINT_DIR, "build", "deps", INCREMENTAL_DIR)
MAC_TRIM_PROCESS_REFRESH_SECONDS = 10


@dataclass(frozen=True)
class MacOutputObservation:
    identity: removal_guard.Identity
    accessed: dict[str, float]
    last_use: float
    locks: tuple[str, ...]


def mac_child_directories(path: Path) -> list[Path]:
    try:
        with os.scandir(path) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return []


def mac_build_outputs(mirror: Path) -> list[MacBuildOutput]:
    """Find registered mirror targets and the build layout's output folders."""
    outputs: list[MacBuildOutput] = []
    if mirror.resolve() == mirror:
        for checkout in mac_child_directories(mirror):
            outputs.extend(mac_mirror_output(checkout, mirror))
    build = Path.home().resolve() / "build"
    if build.is_symlink():
        return outputs
    excluded = build_folders.BUILD_ROOT_EXCEPTIONS.for_scan()
    for repo in mac_child_directories(build):
        check_mac_floor_reader()
        if excluded(repo.name):
            continue
        outputs.extend(mac_repository_build_outputs(repo, build))
    return outputs


def mac_mirror_output(checkout: Path, mirror: Path) -> tuple[MacBuildOutput, ...]:
    target = checkout / "target"
    if (not copy_record.in_build_clone(checkout) and removal_guard.is_real_directory(checkout)
            and build_folders.has_mac_mirror_mark(checkout)
            and removal_guard.is_real_directory(target)):
        return (MacBuildOutput(target, checkout.name, MacOutputLocation.MIRROR, mirror),)
    return ()


def mac_repository_build_outputs(repo: Path, build: Path) -> list[MacBuildOutput]:
    if copy_record.is_build_clone(repo):
        return []
    # A legacy target can sit directly under ~/build.
    if (repo / RUSTC_INFO).is_file() and not (repo / RUSTC_INFO).is_symlink():
        return [MacBuildOutput(repo, repo.name, MacOutputLocation.BUILD, build)]
    outputs: list[MacBuildOutput] = []
    for unit in mac_child_directories(repo):
        if unit.name == "main":
            outputs.append(MacBuildOutput(unit, repo.name, MacOutputLocation.BUILD, build))
            continue
        if build_folders.has_mac_mirror_mark(unit):
            # A fixed checkout holds source. Only its target folder is build output.
            # A checkout with no target folder still keeps its repository.
            outputs.append(MacBuildOutput(unit / "target", repo.name, MacOutputLocation.FIXED_CHECKOUT, build))
            continue
        for folder in mac_child_directories(unit):
            if copy_record.is_build_clone(folder):
                continue
            form = build_folders.parse_resolved_form(folder, build)
            if isinstance(form, build_folders.WorktreeOutput):
                outputs.append(MacBuildOutput(folder, repo.name, MacOutputLocation.BUILD, build))
            elif isinstance(form, build_folders.BuildCopy):
                target = folder / "target"
                if removal_guard.is_real_directory(target) and is_cargo_target(str(target)):
                    outputs.append(MacBuildOutput(target, repo.name, MacOutputLocation.NUMBERED_COPY, build))
    return outputs


def has_fixed_checkout(outputs: Iterable[MacBuildOutput]) -> bool:
    return any(output.location is MacOutputLocation.FIXED_CHECKOUT for output in outputs)


class MacOutputDirectories:
    """Open each directory below one Mac root once, for every entry that one removal checks."""

    def __init__(self, root: Path, opened: ExitStack) -> None:
        self.root: Path = root
        self.opened: ExitStack = opened
        self.descriptors: dict[tuple[str, ...], int] = {}

    def open(self, components: tuple[str, ...]) -> int:
        """Give the descriptor of the root, or of the directory these components name below it."""
        if (descriptor := self.descriptors.get(components)) is not None:
            return descriptor
        if components:
            descriptor = os.open(components[-1], removal_guard.DIRECTORY_FLAGS, dir_fd=self.open(components[:-1]))
        else:
            descriptor = os.open(self.root, removal_guard.DIRECTORY_FLAGS)
        _ = self.opened.callback(os.close, descriptor)
        self.descriptors[components] = descriptor
        return descriptor


@contextmanager
def check_mac_output_entry(output: MacBuildOutput, path: Path, directories: MacOutputDirectories | None = None,
                           ) -> Generator[removal_guard.CheckedEntry]:
    """Pin the approved root and each directory to the selected output entry.

    Shared directories open each directory once, so a large group stays under the Mac limit of 256 open files.
    """
    home = Path.home().resolve(strict=True)
    root = output.root
    if (not path.is_relative_to(output.path) or not output.path.is_relative_to(root)
            or root == output.path or root == home or not root.is_relative_to(home)
            or root.resolve(strict=True) != root or ".." in path.parts
            or any(part.casefold() == GIT_DIR for part in path.parts)):
        raise removal_guard.Refused(removal_guard.RefusalReason.OUTSIDE_ROOT, str(path))
    if output.location is MacOutputLocation.BUILD and any(
            os.path.lexists(parent / GIT_DIR) for parent in output.path.parents if parent.is_relative_to(root)):
        raise removal_guard.ChangedEntry("the output belongs to a source folder")
    components = path.relative_to(root).parts
    with ExitStack() as opened:
        directories = directories or MacOutputDirectories(root, opened)
        parent = directories.open(())
        root_identity = removal_guard.identity(os.fstat(parent))
        if root_identity[0] != home.stat().st_dev:
            raise removal_guard.Refused(removal_guard.RefusalReason.MOUNT, str(root))
        mount = removal_guard.mount_id(parent)
        ancestors: list[tuple[int, str, removal_guard.Identity]] = []
        for depth, component in enumerate(components[:-1], start=1):
            child = directories.open(components[:depth])
            identity = removal_guard.identity(os.fstat(child))
            if identity[0] != root_identity[0] or removal_guard.mount_id(child) != mount:
                raise removal_guard.Refused(removal_guard.RefusalReason.MOUNT, str(path))
            ancestors.append((parent, component, identity))
            parent = child
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if info.st_dev != root_identity[0]:
            raise removal_guard.Refused(removal_guard.RefusalReason.MOUNT, str(path))
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise removal_guard.Refused(removal_guard.RefusalReason.UNVERIFIED_PATH, str(path))
        yield removal_guard.CheckedEntry(path, parent, path.name, info, removal_guard.Form.MAIN,
                                         root, root_identity, tuple(ancestors), mount)


def observe_mac_output(output: MacBuildOutput) -> MacOutputObservation:
    """Read file atimes before the group scanner reads dep-info files."""
    path = output.path
    with check_mac_output_entry(output, path) as checked:
        if not stat.S_ISDIR(checked.info.st_mode) or not build_folders.may_remove_folder_tree(path):
            raise removal_guard.Refused(removal_guard.RefusalReason.MOUNT, str(path))
        if not is_cargo_target(str(path)):
            raise removal_guard.Refused(removal_guard.RefusalReason.UNVERIFIED_PATH, "missing Cargo output markers")
        locks: set[str] = set()
        accessed: dict[str, float] = {}

        def unreadable(error: OSError) -> None:
            raise error

        last_use = 0.0
        for directory, folders, files, descriptor in os.fwalk(
                path.name, dir_fd=checked.parent, follow_symlinks=False, onerror=unreadable):
            check_mac_floor_reader()
            folder_info = os.fstat(descriptor)
            if folder_info.st_dev != checked.info.st_dev or removal_guard.mount_id(descriptor) != checked.mount:
                raise removal_guard.Refused(removal_guard.RefusalReason.MOUNT, str(path.parent / directory))
            if directory == os.path.join(path.name, MAC_TARGET_TMP_DIR):
                folders.clear()
                continue
            if any(name.casefold() in (GIT_DIR, "cargo.toml") for name in (*folders, *files)):
                raise removal_guard.ChangedEntry("the output contains a source checkout")
            observed_folder = path.parent / directory
            locks.update(str(observed_folder / name) for name in (*folders, *files)
                         if name in (*LOCK_NAMES, scratch.STYLE_LOCK_NAME)
                         or observed_folder / name == path / DOC_DIR / DOC_LOCK_NAME)
            for name in files:
                entry = str(observed_folder / name)
                if entry in locks:
                    continue
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    last_use = max(last_use, info.st_mtime)
                    if name not in (CACHE_TAG, RUSTC_INFO, USE_STAMP):
                        accessed[entry] = info.st_atime
        checked.recheck()
    if output.location is MacOutputLocation.MIRROR:
        with suppress(FileNotFoundError):
            record = cast(object, floor_claims.read_mirror_record(path.parent / floor_claims.MIRROR_RECORD))
            if not isinstance(record, dict):
                raise ValueError("invalid mirror record")
            run = cast(Mapping[str, object], record).get("last_use")
            if finite_number(run):
                last_use = max(last_use, run)
    return MacOutputObservation(removal_guard.identity(checked.info), accessed, last_use, tuple(sorted(locks)))


@contextmanager
def mac_output_locks(outputs: Mapping[MacBuildOutput, MacOutputObservation], *,
                     stage: build_folders.PublicationName | None = None,
                     ) -> Generator[dict[Path, build_folders.AuthorizedFolderRemovalLease] | MacOutputRemoval]:
    """Hold the folder leases, busy marks, and all existing output locks."""
    paths = {output.path for output in outputs}
    folders = set(paths)
    roots = {output.path: output.root for output in outputs}
    extra_names = tuple(build_folders.PublicationName(output.root, output.path)
                        for output in outputs if output.location is MacOutputLocation.MIRROR)
    if stage is not None:
        extra_names = (*extra_names, stage)
    build = Path.home().resolve() / "build"
    for output in outputs:
        if output.location in (MacOutputLocation.BUILD, MacOutputLocation.NUMBERED_COPY):
            folders.update(parent for parent in output.path.parents if parent != build and parent.is_relative_to(build))
    leases: dict[Path, build_folders.AuthorizedFolderRemovalLease] = {}
    with ExitStack() as resources:
        try:
            # The caller holds the Mac group before the output locks.
            _ = resources.enter_context(build_folders.hold_path_changes(paths, extra=extra_names))
        except (OSError, ValueError):
            yield MacOutputRemoval.REPOSITORY_BUSY
            return
        for folder in sorted(folders):
            lease = resources.enter_context(build_folders.folder_removal_lease(
                folder, children=folder in paths, wait=False, authorize_removal=folder in paths,
                root=roots.get(folder)))
            if isinstance(lease, build_folders.RefusedRemovalLease):
                yield MacOutputRemoval.REPOSITORY_BUSY
                return
            if folder in paths:
                if not isinstance(lease, build_folders.AuthorizedFolderRemovalLease):
                    yield MacOutputRemoval.REPOSITORY_BUSY
                    return
                leases[folder] = lease
        scope = scratch.BusyMarkScope()
        for folder in sorted(folders):
            if not resources.enter_context(scratch.busy_locks(folder, create=False, scope=scope)):
                yield MacOutputRemoval.REPOSITORY_BUSY
                return
        for lock in sorted({lock for observed in outputs.values() for lock in observed.locks}):
            if not stat.S_ISREG(os.lstat(lock).st_mode) or (descriptor := try_lock(lock, create=False)) is None:
                yield MacOutputRemoval.REPOSITORY_BUSY
                return
            _ = resources.callback(os.close, descriptor)
            if not os.path.samestat(os.fstat(descriptor), os.lstat(lock)):
                yield MacOutputRemoval.REPOSITORY_BUSY
                return
        yield leases


def mac_output_in_use(path: Path, *, entries: Sequence[Path] = ()) -> bool:
    """Keep a folder when another process uses it or the check is unavailable."""
    return mac_outputs_in_use((path,), entries=entries)


def mac_outputs_in_use(paths: Sequence[Path], *, entries: Sequence[Path] = ()) -> bool:
    """Check the selected folders with one process read."""
    if not paths:
        return False
    uses = read_mac_output_uses(paths)
    return not isinstance(uses, MacOutputProcessUses) or any(uses.covers(path, entries) for path in paths)


@dataclass(frozen=True)
class MacOutputProcessUses:
    """Index the entries and their ancestors from one process read."""

    entries_in_use: frozenset[Path]
    working_directories: frozenset[Path]
    named_outputs: frozenset[Path]

    def covers(self, output: Path, entries: Sequence[Path]) -> bool:
        if output in self.named_outputs:
            return True
        if output not in self.entries_in_use:
            return False
        return not entries or any(
            output.is_relative_to(entry) or entry.is_relative_to(output) and (
                entry in self.entries_in_use or any(
                    parent in self.working_directories and parent.is_relative_to(output)
                    for parent in entry.parents))
            for entry in entries)


def read_mac_output_uses(paths: Sequence[Path]) -> MacOutputProcessUses | tmp_sweep.ProcessUsesUnavailable:
    """Read the selected outputs with one lsof and one Mac ps call."""
    from scripts.lint import tmp_sweep

    uses = tmp_sweep.lsof_paths(tuple(str(path) for path in paths), require_complete=True)
    if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
        return uses
    if tmp_sweep.process_scan_failure(uses):
        return tmp_sweep.ProcessUsesIncomplete()
    entries_in_use: set[Path] = set()
    working_directories: set[Path] = set()
    own_pid = os.getpid()
    for name, pid, how in uses.paths:
        path = Path(name)
        if how == tmp_sweep.WORKS_IN:
            working_directories.add(path)
        elif pid == own_pid:
            continue
        entries_in_use.add(path)
        entries_in_use.update(path.parents)
    named_outputs: set[Path] = set()
    if sys.platform == "darwin":
        processes = read_mac_process_table()
        for path in paths:
            process_use = mac_process_table_use(processes, path)
            if isinstance(process_use, BuildProcessScanUnavailable):
                return tmp_sweep.ProcessUsesUnavailable()
            if isinstance(process_use, TargetUse):
                named_outputs.add(path)
    return MacOutputProcessUses(frozenset(entries_in_use), frozenset(working_directories), frozenset(named_outputs))


class MacOutputProcessCheck(Enum):
    REQUIRED = "read processes before removal"
    CLAIMS_ONLY = "check claims before the group checks processes"


@dataclass(frozen=True)
class MacTrimProcessClearance:
    """Record when the process read started and which repository outputs it covered."""

    read_started_at: float
    repository_outputs: tuple[Path, ...] = ()

    def expired(self) -> bool:
        return time.monotonic() - self.read_started_at >= MAC_TRIM_PROCESS_REFRESH_SECONDS


def remove_mac_output_entries(output: MacBuildOutput, observed: MacOutputObservation,
                              paths: Sequence[Path], lease: build_folders.AuthorizedFolderRemovalLease | LeasedCargoGroup,
                              *, reserved_stage: Path | None = None,
                              clearance: MacTrimProcessClearance | Literal[MacOutputProcessCheck.REQUIRED]
                              = MacOutputProcessCheck.REQUIRED,
                              ) -> ConfirmedDeletion | MacOutputRemoval:
    """Verify every entry in the group before the shared guard removes any entry."""
    removed = freed = failures = 0
    with ExitStack() as opened:
        directories = MacOutputDirectories(output.root, opened)
        target = opened.enter_context(check_mac_output_entry(output, output.path, directories))
        if removal_guard.identity(target.info) != observed.identity:
            raise removal_guard.ChangedEntry("the target changed after the scan")
        checked = [opened.enter_context(check_mac_output_entry(output, path, directories)) for path in paths]
        for entry in checked:
            _ = removal_guard.fingerprint(entry.path, entry)
        target.recheck()
        if isinstance(clearance, MacOutputProcessCheck) or clearance.expired():
            fallback = MacTrimProcessClearance(time.monotonic())
            if isinstance(clearance, MacTrimProcessClearance) and clearance.repository_outputs:
                if mac_outputs_in_use(clearance.repository_outputs):
                    return MacOutputRemoval.REPOSITORY_BUSY
            elif mac_output_in_use(output.path, entries=paths):
                return MacOutputRemoval.IN_USE
            if isinstance(clearance, MacTrimProcessClearance) and fallback.expired():
                return MacOutputRemoval.PROCESS_READ_EXPIRED
        for entry in checked:
            check_mac_floor_reader()
            result = remove_checked_entry(entry, lease, reserved_stage=reserved_stage)
            freed += result.bytes
            removed += result.removed
            failures += result.failures
            if result.failures:
                break
    return ConfirmedDeletion(freed, failures, removed)


def scan_mac_trim(root: str, observed: MacOutputObservation, lint_settings: conf.ConfigRead) -> Scan:
    """Give each loose file directly in a Cargo directory its own group.

    A file deeper down with no unit stays: removing it alone could leave its unit's fingerprint over a missing output.
    """
    trees = _build_trees(root, lint_settings.whole("sweep_max_tree_depth"), lint_settings=lint_settings,
                         profile_markers=MAC_LOOSE_CARGO_DIRS)
    scan = Scan(discovered_targets=(root,))
    owners = group_roots(trees, scan, lint_settings=lint_settings)
    loose_roots = {os.path.join(tree, name): tree for tree in trees for name in MAC_LOOSE_CARGO_DIRS}
    for path in observed.accessed:
        directory = path
        while directory != root and directory not in owners:
            if directory in loose_roots:
                if os.path.dirname(path) == directory:
                    group = Group(kind="orphan", build_tree=loose_roots[directory])
                    attach(path, group, owners)
                    scan.groups.append(group)
                break
            directory = os.path.dirname(directory)
    walk(root, None, owners, scan, lint_settings=lint_settings)
    return scan


@dataclass(frozen=True)
class MacTrimOutcome:
    deletion: ConfirmedDeletion
    remaining_bytes: int


@dataclass(frozen=True)
class MacTrimBudgetExceeded(MacTrimOutcome):
    """The trim exhausted its candidates with bytes over budget."""

    budget_bytes: int

    def report(self) -> None:
        print(f"lint sweep: over budget: {self.remaining_bytes} bytes, budget {self.budget_bytes} bytes")


MacGroupRemoval = Callable[
    [MacBuildOutput, MacOutputObservation, Group, Sequence[Path], MacTrimProcessClearance],
    ConfirmedDeletion | MacOutputRemoval]


@dataclass(frozen=True)
class MacTrimGroup:
    """A Cargo group and its observed removal entries."""

    output: MacBuildOutput
    group: Group
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class ClearedMacTrimBatch:
    """Keep the cleared groups with the start time of their process read."""

    groups: deque[MacTrimGroup]
    clearance: MacTrimProcessClearance


MacTrimBatchCheck = Callable[[Collection[MacTrimGroup]], ClearedMacTrimBatch | Literal[MacOutputRemoval.REPOSITORY_BUSY]]


def idle_mac_trim_groups(batch: Collection[MacTrimGroup]) -> ClearedMacTrimBatch:
    """Keep only the groups that one complete process read clears."""
    roots = tuple(dict.fromkeys(candidate.output.path for candidate in batch))
    clearance = MacTrimProcessClearance(time.monotonic())
    uses = read_mac_output_uses(roots)
    if not isinstance(uses, MacOutputProcessUses):
        return ClearedMacTrimBatch(deque(), clearance)
    groups = deque(candidate for candidate in batch if not uses.covers(candidate.output.path, candidate.paths))
    return ClearedMacTrimBatch(groups, clearance)


def next_mac_trim_batch(groups: Iterator[tuple[MacBuildOutput, Group]], shortfall: int,
                        scans: Mapping[MacBuildOutput, Scan],
                        remaining: Mapping[MacBuildOutput, dict[InodeKey, int]], *,
                        deadline_expired: Callable[[], bool]) -> deque[MacTrimGroup]:
    """Select the next groups that cover the shortfall with their estimated bytes."""
    batch: deque[MacTrimGroup] = deque()
    planned_links: dict[MacBuildOutput, dict[InodeKey, int]] = {}
    for output, group in groups:
        if deadline_expired():
            return deque()
        paths = tuple(Path(path) for path in sorted(set(group.entries), key=fingerprint_first)
                      if path in group.observed)
        if not paths:
            continue
        batch.append(MacTrimGroup(output, group, paths))
        links = planned_links.setdefault(output, {})
        for key in group.inodes:
            if key not in links:
                links[key] = remaining[output][key]
        shortfall -= freed_by(group, scans[output], links).bytes
        if shortfall <= 0:
            break
    return batch


def remove_mac_trim_group(output: MacBuildOutput, observed: MacOutputObservation,
                          group: Group, paths: Sequence[Path],
                          clearance: MacTrimProcessClearance) -> ConfirmedDeletion | MacOutputRemoval:
    if not group_unchanged(group):
        return MacOutputRemoval.CHANGED
    return remove_mac_output_entries(output, observed, paths, LeasedCargoGroup.MAC_OUTPUT, clearance=clearance)


def trim_mac_outputs(outputs: Mapping[MacBuildOutput, MacOutputObservation], budget: int, recent_minutes: float,
                     *, cause: Literal["budget take", "floor take"], lint_settings: conf.ConfigRead,
                     floor_reached: Callable[[], bool] = lambda: False,
                     deadline_expired: Callable[[], bool] = lambda: False,
                     remove_group: MacGroupRemoval = remove_mac_trim_group,
                     check_batch: MacTrimBatchCheck = idle_mac_trim_groups) -> MacTrimOutcome:
    """Remove Cargo groups to meet the budget. Check the floor before each batch.

    Record budget takes once per output.
    """
    freed_by_output: dict[MacBuildOutput, int] = {}
    try:
        return _trim_mac_outputs(outputs, budget, recent_minutes, freed_by_output, lint_settings=lint_settings,
                                 floor_reached=floor_reached, deadline_expired=deadline_expired,
                                 remove_group=remove_group, check_batch=check_batch)
    finally:
        if cause == "budget take":
            for output, bytes_freed in freed_by_output.items():
                if bytes_freed:
                    _ = record_sweep_removal(str(output.path), cause, bytes_freed, "partial", time.time())


def _trim_mac_outputs(outputs: Mapping[MacBuildOutput, MacOutputObservation], budget: int, recent_minutes: float,
                      freed_by_output: dict[MacBuildOutput, int], *, lint_settings: conf.ConfigRead,
                      floor_reached: Callable[[], bool], deadline_expired: Callable[[], bool],
                      remove_group: MacGroupRemoval, check_batch: MacTrimBatchCheck) -> MacTrimOutcome:
    left = 0
    recent = time.time() - recent_minutes * 60
    groups: list[tuple[MacBuildOutput, Group]] = []
    scans: dict[MacBuildOutput, Scan] = {}
    remaining: dict[MacBuildOutput, dict[InodeKey, int]] = {}
    for output, observed in outputs.items():
        root = str(output.path)
        scan = scan_mac_trim(root, observed, lint_settings)
        scans[output] = scan
        left += sum(scan.blocks.values())
        remaining[output] = dict(scan.target_links[root])
        for group in scan.groups:
            group.last_used = max((observed.accessed.get(path, 0.0) for path in group.observed), default=0.0)
            groups.append((output, group))
    groups.sort(key=lambda item: (item[1].last_used > recent, item[1].last_used, item[1].compiled))
    freed = removed = failures = 0
    stopped = False

    def stopped_for_deadline() -> bool:
        nonlocal stopped
        check_mac_floor_reader()
        stopped = deadline_expired()
        return stopped

    pending = iter(groups)
    cleared: ClearedMacTrimBatch | Literal[MacOutputProcessCheck.REQUIRED] = MacOutputProcessCheck.REQUIRED
    while left > budget:
        if stopped_for_deadline():
            break
        if isinstance(cleared, ClearedMacTrimBatch) and cleared.groups:
            batch = cleared.groups
        else:
            batch = next_mac_trim_batch(pending, left - budget, scans, remaining, deadline_expired=stopped_for_deadline)
            if not batch or stopped_for_deadline():
                break
            stopped = floor_reached()
            if stopped or stopped_for_deadline():
                break
            cleared = MacOutputProcessCheck.REQUIRED
        if isinstance(cleared, MacOutputProcessCheck) or cleared.clearance.expired():
            checked = check_batch(batch)
            if checked is MacOutputRemoval.REPOSITORY_BUSY:
                print(display_field(f"{checked.value} (kept {batch[0].output.path})"))
                return MacTrimOutcome(ConfirmedDeletion(freed, failures, removed), left)
            cleared = checked
            if stopped_for_deadline():
                break
            if not cleared.groups:
                continue
        candidate = cleared.groups.popleft()
        output = candidate.output
        result = remove_group(output, outputs[output], candidate.group, candidate.paths, cleared.clearance)
        if result is MacOutputRemoval.REPOSITORY_BUSY:
            print(display_field(f"{result.value} (kept {output.path})"))
            return MacTrimOutcome(ConfirmedDeletion(freed, failures, removed), left)
        if isinstance(result, MacOutputRemoval):
            continue
        freed += result.bytes
        freed_by_output[output] = freed_by_output.get(output, 0) + result.bytes
        removed += result.removed
        failures += result.failures
        if result.failures:
            break
        left -= freed_by(candidate.group, scans[output], remaining[output]).bytes
    deletion = ConfirmedDeletion(freed, failures, removed)
    if left > budget and not stopped and not failures:
        return MacTrimBudgetExceeded(deletion, left, budget)
    return MacTrimOutcome(deletion, left)


def raise_mac_open_file_limit() -> None:
    """Let the trim hold every directory of a large group open: a Mac process starts with 256 open files."""
    if sys.platform != "darwin":
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        reading = subprocess.run(["sysctl", "-n", "kern.maxfilesperproc"], capture_output=True, text=True,
                                 check=True).stdout.strip()
    except subprocess.SubprocessError as error:
        raise OSError(f"cannot read kern.maxfilesperproc: {removal_guard.single_line(error)}") from error
    if not reading.isdecimal():
        raise OSError(f"invalid kern.maxfilesperproc: {reading!r}")
    ceiling = int(reading) if hard == resource.RLIM_INFINITY else min(hard, int(reading))
    if soft < ceiling:
        resource.setrlimit(resource.RLIMIT_NOFILE, (ceiling, hard))


def trim_mac_run(target: Path, budget: int, recent_minutes: float, *, lint_settings: conf.ConfigRead) -> int:
    """Trim output in a registered checkout that the caller still leases.

    The trim stops before the next Cargo group at floor_sweep_timeout_s, the time natedev waits for it.
    A natedev caller that ends at that limit leaves no trim on the Mac that holds the checkout lease.
    """
    from scripts.agents import remote

    try:
        mac_settings = conf.read("mac_test")
        mirror = MacMirrorRoot.read(mac_settings).local_path()
        checkout = target.parent
        if target.name != "target":
            return 2
        if checkout.parent == mirror:
            output = MacBuildOutput(target, checkout.name, MacOutputLocation.MIRROR, mirror)
        else:
            try:
                fixed = build_folders.check_fixed_repository_placement(
                    checkout.parent.name, machine=remote.this_machine())
            except (ValueError, StopIteration):
                return 2
            if checkout != fixed:
                return 2
            output = MacBuildOutput(target, checkout.parent.name, MacOutputLocation.FIXED_CHECKOUT,
                                    checkout.parent.parent)
        if not target.exists():
            return 0
        if not build_folders.has_mac_mirror_mark(checkout):
            print(display_field(f"missing or invalid mirror mark (kept {target})"))
            return 1
        raise_mac_open_file_limit()
        with ExitStack() as mirror_lease:
            try:
                root = conf.UseConfiguredValue.CURRENT if build_folders.mac_build_host() else checkout.parent
                _ = mirror_lease.enter_context(build_folders.mac_mirror_hold(
                    checkout, build_folders.MacMirrorHold.UPGRADE, root=root))
            except BlockingIOError:
                print(display_field(f"repository lease is busy (kept {target})"))
                return 1
            deadline = time.monotonic() + mac_settings.number("floor_sweep_timeout_s")
            outputs = {output: observe_mac_output(output)}
            with mac_output_locks(outputs) as locks:
                if isinstance(locks, MacOutputRemoval):
                    print(display_field(f"output locks are busy (kept {target})"))
                    return 1
                result = trim_mac_outputs(outputs, budget, recent_minutes, cause="budget take",
                                          lint_settings=lint_settings, deadline_expired=lambda: time.monotonic() >= deadline)
                if isinstance(result, MacTrimBudgetExceeded):
                    result.report()
        if result.remaining_bytes > budget and time.monotonic() >= deadline:
            print(display_field(f"trim time limit reached (kept {target})"))
        return int(bool(result.deletion.failures) or result.remaining_bytes > budget)
    except conf.Unusable as error:
        print(display_field(f"cannot read Mac trim settings: {error} (kept {target})"))
        return 1
    except (OSError, ValueError, removal_guard.Refused) as error:
        print(display_field(f"{error} (kept {target})"))
        return 1


class NatedevFloor(Enum):
    """Use the existing Linux process and build hold checks."""

    CURRENT = "natedev"


def mac_folder_reclaimable_bytes(directory: str) -> int:
    """Count file blocks once only when every hard link is inside this folder."""
    total = 0
    links: dict[InodeKey, int] = {}
    shared: dict[InodeKey, os.stat_result] = {}
    frontier = [directory]
    while frontier:
        check_mac_floor_reader()
        try:
            with os.scandir(frontier.pop()) as entries:
                listed = list(entries)
        except OSError:
            continue
        for entry in listed:
            try:
                observed = entry.stat(follow_symlinks=False)
                is_directory = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_directory:
                frontier.append(entry.path)
                continue
            if observed.st_nlink == 1:
                total += observed.st_blocks * 512
                continue
            key = (observed.st_dev, observed.st_ino)
            links[key] = links.get(key, 0) + 1
            shared[key] = observed
    return total + sum(observed.st_blocks * 512 for key, observed in shared.items() if links[key] == observed.st_nlink)


def mac_folder_measurement(policy: MacFloor, targets: Sequence[str]) -> CurrentMacFolders:
    """Measure root children and discovered targets without following directory symlinks."""
    folders = {target for target in targets if not os.path.islink(target) and os.path.isdir(target)}
    for root in policy.roots:
        check_mac_floor_reader()
        try:
            with os.scandir(Path(root).expanduser().resolve()) as entries:
                folders.update(entry.path for entry in entries if entry.is_dir(follow_symlinks=False))
        except OSError as error:
            print(f"lint sweep: cannot measure folders under {root}: {error}", file=sys.stderr)
    return CurrentMacFolders(tuple(folder_choice(path, mac_folder_reclaimable_bytes(path)) for path in sorted(folders)))


class FloorFailureScope(Enum):
    FILESYSTEM = "filesystem"
    DISCOVERY = "discovery"

    @property
    def record_name(self) -> str:
        return floor_record_path().name if self is FloorFailureScope.FILESYSTEM else "floor-discovery.json"

    @property
    def label(self) -> str:
        return "disk floor sweep"


@dataclass(frozen=True)
class WorkspaceFailureScope:
    roots: tuple[str, ...]

    @property
    def record_name(self) -> str:
        identity = hashlib.sha256(json.dumps(self.roots).encode()).hexdigest()
        return f"workspace-{identity}.json"

    @property
    def label(self) -> str:
        return f"workspace sweep for {', '.join(self.roots)}"


@dataclass(frozen=True)
class TemporarySweepFailureScope:
    """The temporary sweep has an independent failure episode."""

    @property
    def record_name(self) -> str:
        return "temporary-sweep.json"

    @property
    def label(self) -> str:
        return "temporary sweep"


SweepFailureScope = FloorFailureScope | WorkspaceFailureScope | TemporarySweepFailureScope


@dataclass(frozen=True)
class FloorTargetsNotSearched:
    """This pass has no target search result."""


class SearchedFloorTargets(tuple[str, ...]):
    """The filtered target search result, including a completed search with no targets."""


class FloorPass(Enum):
    """A cleanup pass can remove output. A check pass only measures free space and alerts."""

    CLEANUP = "cleanup"
    CHECK = "check"


@dataclass(frozen=True)
class FloorOutcome:
    assessment: tmp_sweep.SweepAssessment
    removed: int = 0
    before: int = 0
    after: int = 0
    busy: int = 0
    protected: tuple[tuple[str, int], ...] = ()
    held_targets: tuple[str, ...] = ()
    targets: SearchedFloorTargets | FloorTargetsNotSearched = FloorTargetsNotSearched()
    floor_pass: FloorPass = FloorPass.CLEANUP

    @property
    def status(self) -> int:
        return self.assessment.status


def mac_repository_is_held(outputs: Sequence[MacBuildOutput], names: frozenset[str],
                           claims: floor_claims.ClaimSnapshot, policy: MacFloor, *,
                           process_check: MacOutputProcessCheck = MacOutputProcessCheck.REQUIRED) -> bool:
    """Protect all outputs of a repository with a claim or a busy mirror."""
    if "*" in claims.repositories or names & claims.repositories:
        return True
    if any(mirror.name in names for mirror in policy.busy_mirrors):
        return True
    return (any(claims.holds(str(output.path), policy.mirror) for output in outputs)
            or process_check is MacOutputProcessCheck.REQUIRED and mac_outputs_in_use([output.path for output in outputs]))


@contextmanager
def mac_floor_mirror_leases(mirrors: set[Path]) -> Generator[bool]:
    """Take mirror leases for one removal group when no run is waiting."""
    with ExitStack() as leases:
        try:
            for mirror in sorted(mirrors):
                _ = leases.enter_context(build_folders.mac_mirror_hold(
                    mirror, build_folders.MacMirrorHold.EXCLUSIVE, root=mirror.parent))
        except BlockingIOError:
            leases.close()
            yield False
            return
        protected = leases.enter_context(copies.mirror_lease_set(mirrors))
        if protected:
            leases.close()
        yield not protected


def run_after_mac_floor_group(mirror_path: str, argv: list[str]) -> NoReturn:
    """Wait for the current floor group, then start the mirror command."""
    mirror = floor_claims.mirror_local_path(mirror_path)
    executable = copies.checked_receiver_executable(argv, mirror)
    start = copies.gate_program_start(argv)
    invocation = argv[start + 1:start + 3]
    if len(invocation) == 2 and Path(invocation[0]).name == "copies.py" and invocation[1] == "mirror-receive":
        request = copies.parse_copy_arguments(argv[start + 2:])
        if floor_claims.mirror_local_path(request.path) != mirror:
            raise ValueError(f"{mirror}: the floor launcher and receiver name different destinations")
        # The receiver checks the command and holds the group for the whole transfer.
        os.execv(executable, argv)
    try:
        with copies.check_receive_destination(mirror) as destination:
            receives = copies.is_rsync_receiver(argv)
            holder: copies.FixedReceiveAuthorization | copies.UnboundReceive = copies.UnboundReceive.NO_HOLDER
            if receives:
                copies.check_rsync_destination(argv, mirror, destination.canonical)
                holder = copies.receive_holder(destination)
                _ = copies.active_process_groups()
            checked_parent = destination.parent if destination.checked_name == destination.canonical else None
            root = (conf.UseConfiguredValue.CURRENT if build_folders.mac_build_host() else mirror.parent)
            with (build_folders.mac_mirror_hold(
                      mirror, build_folders.MacMirrorHold.SHARED, root=root,
                      removal_parent=checked_parent) as group,
                  copies.mirror_receive_parent(destination) as parent):
                destination.recheck()
                descriptors = floor_claims.inherited_mirror_descriptors()
                if isinstance(group, int):
                    os.set_inheritable(group, True)
                    descriptors = tuple(dict.fromkeys((*descriptors, group)))
                if receives:
                    names = destination.receive_names()
                    with (build_folders.hold_publication_names(names) as publication,
                          parent.open_child(mirror.name, parent.check_entry(mirror.name)) as checkout):
                        destination.verify_hold(publication)
                        destination.recheck()
                        if isinstance(holder, copies.FixedReceiveAuthorization):
                            holder.recheck(mirror, parent)
                        command = copies.pinned_receiver(argv, executable, mirror, checkout)
                        holds = tuple(dict.fromkeys((*descriptors, *publication.descriptors)))
                        environment = {**os.environ, floor_claims.MIRROR_LEASE_FDS: ",".join(map(str, holds))}
                        status = copies.run_mirror_receiver(command, (*holds, checkout.directory), environment)
                        if status == 0:
                            destination.recheck()
                            checkout.recheck(checkout.path / floor_claims.MIRROR_RECORD)
                        raise SystemExit(status)
                if descriptors:
                    os.environ[floor_claims.MIRROR_LEASE_FDS] = ",".join(map(str, descriptors))
                os.execv(executable, argv)
    except TimeoutError as error:
        raise SystemExit(str(error)) from None


@dataclass(frozen=True)
class RefreshedMacRepositoryAge:
    """The repository's age changed before removal started."""

    last_use: float


@dataclass(frozen=True)
class MacWholeFolderRemoved:
    """Read the repository ages again before selecting more output."""

    deletion: ConfirmedDeletion


def cull_mac_floor(policy: MacFloor, settings: MacCullSettings, floor: int, free: int, home: str, dry_run: bool,
                   *, lint_settings: conf.ConfigRead) -> FloorOutcome:
    """Visit the least recently used repositories first while the disk is short."""
    from scripts.lint import tmp_sweep

    build_settings = conf.read_or_repository("build_folders")
    prefix = "repo_word."
    keys = tuple(key for key in build_settings.keys() if key.startswith(prefix))
    values = build_settings.values(*keys) if keys else {}
    aliases = {key.removeprefix(prefix): value for key, value in values.items()}
    def collect(outputs: Sequence[MacBuildOutput]) -> dict[str, list[MacBuildOutput]]:
        repositories: dict[str, list[MacBuildOutput]] = {}
        for output in outputs:
            repositories.setdefault(aliases.get(output.repository, output.repository), []).append(output)
        return repositories

    def names(repository: str) -> frozenset[str]:
        return frozenset({repository, *(name for name, alias in aliases.items() if alias == repository)})

    targets = mac_build_outputs(policy.mirror)
    by_repository = collect(targets)
    cutoff = time.time() - settings.idle_seconds
    recent_minutes = lint_settings.number(RECENT_KEY)
    before = free
    busy: set[str] = set()
    over_budget: list[MacTrimBudgetExceeded] = []
    failures = removed = 0

    def ordered_repositories(repositories: Mapping[str, list[MacBuildOutput]]) -> list[tuple[float, str]]:
        idle: list[tuple[float, str]] = []
        for repository, outputs in repositories.items():
            if all(output.location is MacOutputLocation.NUMBERED_COPY for output in outputs):
                continue
            try:
                if mac_repository_is_held(outputs, names(repository), policy.claims, policy):
                    busy.update(str(output.path) for output in outputs)
                    continue
                last_use = max(observe_mac_output(output).last_use for output in outputs)
                idle.append((last_use, repository))
            except (OSError, ValueError, removal_guard.Refused) as error:
                print(f"kept {repository}: {removal_guard.single_line(error)}")
                busy.update(str(output.path) for output in outputs)
        heapify(idle)
        return idle

    def floor_reached() -> bool:
        nonlocal free
        free = free_bytes(home)
        return free >= floor

    idle = ordered_repositories(by_repository)
    while idle:
        check_mac_floor_reader()
        if floor_reached():
            break
        last_use, repository = heappop(idle)
        outputs = by_repository[repository]
        # nate has not approved the removal of a fixed checkout's output. The floor only lists its repository.
        waits = has_fixed_checkout(outputs)
        if dry_run or waits:
            for output in outputs:
                if output.location is not MacOutputLocation.NUMBERED_COPY:
                    print(f"lint sweep: the floor lists {output.path}, last used {when(last_use)}"
                          + (", waits for nate's approval" if waits else ""))
            continue
        try:
            result = cull_mac_repository(repository, outputs, names(repository), policy, settings,
                                         last_use, cutoff, recent_minutes, lint_settings, floor_reached, busy)
            if isinstance(result, RefreshedMacRepositoryAge):
                heappush(idle, (result.last_use, repository))
                continue
            if isinstance(result, MacTrimBudgetExceeded):
                over_budget.append(result)
            deletion = result if isinstance(result, ConfirmedDeletion) else result.deletion
            removed += deletion.bytes
            failures += deletion.failures
            if isinstance(result, MacWholeFolderRemoved):
                if floor_reached():
                    break
                pending = {repository, *(name for _, name in idle)}
                by_repository = {name: paths for name, paths in collect(mac_build_outputs(policy.mirror)).items()
                                 if name in pending}
                idle = ordered_repositories(by_repository)
        except (OSError, ValueError, removal_guard.Refused) as error:
            print(f"kept {repository}: {removal_guard.single_line(error)}")
            failures += 1
    free = free_bytes(home)
    if free < floor:
        for trim in over_budget:
            trim.report()
    return FloorOutcome(tmp_sweep.CompletedSweepAssessment(int(bool(failures) and free < floor)),
                        removed, before, free, len(busy), held_targets=tuple(sorted(busy)),
                        targets=SearchedFloorTargets(str(output.path) for output in targets
                                                     if output.location is not MacOutputLocation.NUMBERED_COPY))


def cull_mac_repository(
    repository: str, outputs: Sequence[MacBuildOutput], names: frozenset[str], policy: MacFloor, settings: MacCullSettings,
    last_use: float, cutoff: float, recent_minutes: float, lint_settings: conf.ConfigRead, floor_reached: Callable[[], bool],
    busy: set[str],
) -> ConfirmedDeletion | RefreshedMacRepositoryAge | MacWholeFolderRemoved | MacTrimOutcome:
    """Release the repository's lease after each removal."""
    mirrors = {policy.mirror / name for name in names if Path(name).name == name}
    removable = [output for output in outputs if output.location is not MacOutputLocation.NUMBERED_COPY]
    available = list(outputs)
    timeout = settings.configuration.number("probe_timeout_s")

    def repository_is_held(process_check: MacOutputProcessCheck = MacOutputProcessCheck.REQUIRED) -> bool:
        claims = floor_claims.read_claims(timeout)
        held = mac_repository_is_held(available, names, claims, policy, process_check=process_check)
        if held:
            busy.update(str(output.path) for output in available)
        return held

    def check_batch(batch: Collection[MacTrimGroup]) -> ClearedMacTrimBatch | Literal[MacOutputRemoval.REPOSITORY_BUSY]:
        roots = tuple(output.path for output in available)
        clearance = MacTrimProcessClearance(time.monotonic(), roots)
        if mac_outputs_in_use(roots):
            busy.update(str(output.path) for output in available)
            return MacOutputRemoval.REPOSITORY_BUSY
        return ClearedMacTrimBatch(deque(batch), clearance)

    @contextmanager
    def group_lease() -> Generator[bool]:
        with mac_floor_mirror_leases(mirrors) as acquired:
            if not acquired:
                busy.update(str(output.path) for output in available)
            yield acquired

    def remove_group(output: MacBuildOutput, observed: MacOutputObservation, group: Group,
                     paths: Sequence[Path], clearance: MacTrimProcessClearance) -> ConfirmedDeletion | MacOutputRemoval:
        with group_lease() as acquired:
            if not acquired:
                return MacOutputRemoval.REPOSITORY_BUSY
            with mac_output_locks({output: observed}) as locked:
                if isinstance(locked, MacOutputRemoval) or observe_mac_output(output).locks != observed.locks:
                    busy.add(str(output.path))
                    return MacOutputRemoval.REPOSITORY_BUSY
                if repository_is_held(MacOutputProcessCheck.CLAIMS_ONLY):
                    return MacOutputRemoval.REPOSITORY_BUSY
                result = remove_mac_trim_group(output, observed, group, paths, clearance)
                if result is MacOutputRemoval.REPOSITORY_BUSY:
                    busy.update(str(output.path) for output in available)
                if isinstance(result, ConfirmedDeletion) and result.bytes:
                    _ = record_sweep_removal(str(output.path), "floor take", result.bytes, "partial", time.time())
                return result

    def trim_recent(observations: Mapping[MacBuildOutput, MacOutputObservation]) -> MacTrimOutcome:
        configuration = settings.configuration
        values = configuration.values()
        keys = (f"mac_budget_gib.{name}" for name in (repository, *sorted(names)))
        key = next((key for key in keys if key in values), "mac_budget_gib")
        budget = int(configuration.number(key) * GIB)
        return trim_mac_outputs(observations, budget, recent_minutes, cause="floor take", lint_settings=lint_settings,
                                floor_reached=floor_reached, remove_group=remove_group, check_batch=check_batch)

    build = Path.home().resolve() / "build"

    def repository_outputs() -> list[MacBuildOutput]:
        current = [item for mirror in sorted(mirrors) for item in mac_mirror_output(mirror, policy.mirror)]
        if not build.is_symlink():
            for name in sorted(names - build_folders.BUILD_ROOT_EXCEPTIONS):
                repo = build / name
                if repo.parent == build and removal_guard.is_real_directory(repo):
                    current.extend(mac_repository_build_outputs(repo, build))
        # A checkout that a run made after the first scan keeps its whole repository.
        return [] if has_fixed_checkout(current) else current

    recent: dict[MacBuildOutput, MacOutputObservation] = {}
    for output in removable:
        if floor_reached():
            break
        # A recent repository loses only groups, each under its own hold, so its scan needs none.
        # Only a whole-folder removal reads its checks under the exclusive hold.
        seen = repository_outputs()
        if output not in seen:
            continue
        observations = {item: observe_mac_output(item) for item in seen}
        seen_age = max(item.last_use for item in observations.values())
        if seen_age != last_use:
            return RefreshedMacRepositoryAge(seen_age)
        if seen_age >= cutoff:
            available = seen
            recent = {item: age for item, age in observations.items()
                      if item.location is not MacOutputLocation.NUMBERED_COPY}
            break
        with group_lease() as acquired:
            if not acquired:
                break
            current = repository_outputs()
            if output not in current:
                continue
            observed = {item: observe_mac_output(item) for item in current}
            stage = build_folders.removal_stage_path(output.path)
            with mac_output_locks(observed, stage=build_folders.PublicationName(output.root, stage)) as locked:
                if isinstance(locked, MacOutputRemoval):
                    busy.update(str(item.path) for item in current)
                    break
                checked = {item: observe_mac_output(item) for item in current}
                if any(checked[item].identity != prior.identity or checked[item].locks != prior.locks
                       for item, prior in observed.items()):
                    busy.update(str(item.path) for item in current)
                    break
                current_age = max(item.last_use for item in checked.values())
                if current_age != last_use:
                    return RefreshedMacRepositoryAge(current_age)
                if current_age >= cutoff:
                    available = current
                    recent = {item: age for item, age in checked.items()
                              if item.location is not MacOutputLocation.NUMBERED_COPY}
                    break
                if repository_is_held():
                    break
                result = remove_mac_output_entries(output, checked[output], (output.path,), locked[output.path],
                                                   reserved_stage=stage)
                if isinstance(result, MacOutputRemoval):
                    busy.add(str(output.path))
                    break
                if result.bytes:
                    _ = record_sweep_removal(str(output.path), "floor take", result.bytes,
                                             "partial" if result.failures else "whole", time.time())
                return MacWholeFolderRemoved(result) if not result.failures and result.removed else result
    if recent:
        return trim_recent(recent)
    return ConfirmedDeletion(0, 0)


def mac_floor_settings(
    settings: conf.ConfigRead, *, mirror_root: MacMirrorRoot | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> tuple[int, tuple[str, ...]]:
    """Refuse a missing live floor or a floor below the admission minimum."""
    if isinstance(mirror_root, UseConfiguredValue):
        mirror_root = MacMirrorRoot.read(settings)
    if "sweep_floor_gib" not in settings.values():
        raise conf.Unusable("mac_test.conf: sweep_floor_gib is missing")
    floor = settings.number("sweep_floor_gib")
    if floor < settings.number("free_floor_gib"):
        raise conf.Unusable("mac_test.conf: sweep_floor_gib must be at least free_floor_gib")
    roots = settings.words("sweep_floor_roots")
    approved = (Path("/tmp").resolve(), Path.home() / "rust", mirror_root.local_path())
    if len(roots) != 3 or {Path(root).expanduser().resolve() for root in roots} != {root.resolve() for root in approved}:
        raise conf.Unusable(f"mac_test.conf: sweep_floor_roots must name /tmp, ~/rust and ~/{mirror_root.relative}")
    return int(floor * GIB), roots


def hold_floor(floor: int, dry_run: bool, roots: Sequence[str] = (), lock: str = "", *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    policy: MacFloor | NatedevFloor = NatedevFloor.CURRENT,
) -> int:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if isinstance(policy, NatedevFloor):
        return _hold_floor(floor, dry_run, lint_settings=lint_settings, policy=policy, roots=roots, lock=lock).status
    output = io.StringIO()
    with redirect_stdout(output):
        result = _hold_floor(floor, dry_run, lint_settings=lint_settings, policy=policy, roots=roots, lock=lock)
    for line in output.getvalue().splitlines():
        if line.startswith("lint sweep: the floor lists "):
            print(line)
    print(f"lint sweep: removed_bytes={result.removed} free_before_bytes={result.before} "
          + f"free_after_bytes={result.after} busy_targets_skipped={result.busy} dry_run={str(dry_run).lower()}")
    return result.status


def filesystem_floors(floor: int, targets: Sequence[str], *, lint_settings: conf.ConfigRead) -> list[FilesystemFloor]:
    return filesystem.filesystem_floors(floor, targets, lint_settings=lint_settings, device_for=output_device)


def _hold_floor(floor: int, dry_run: bool, *,
    lint_settings: conf.ConfigRead, policy: MacFloor | NatedevFloor,
    roots: Sequence[str] = (), lock: str = "",
) -> FloorOutcome:
    from scripts.lint import tmp_sweep

    if isinstance(policy, MacFloor):
        return _hold_floor_pass(floor, dry_run, lint_settings=lint_settings, policy=policy, roots=roots, lock=lock)
    planned_at = time.time()
    token = OUTPUT_ROOTS.set(CargoOutputIndex())
    try:
        targets, mappings = discover_cargo_outputs(roots or floor_roots(lint_settings=lint_settings),
                                                   lint_settings=lint_settings)
        _ = OUTPUT_ROOTS.set(mappings)
        ci_roots = [Path(path).expanduser().resolve() for path in lint_settings.words("sweep_ci_targets")]
        excluded_roots = set(ci_roots)
        for mapping in mappings.workspaces:
            pair = (mapping.target_directory, mapping.build_directory)
            if any(root.is_relative_to(ci) for root in pair for ci in ci_roots):
                excluded_roots.update(pair)
                for root in pair:
                    excluded_roots.update(Path(paired) for paired in mappings.connected_roots_for(str(root)))
        targets = [root for root in targets if not any(Path(root).is_relative_to(excluded)
                                                      for excluded in excluded_roots)]
        filesystems = filesystem_floors(floor, targets, lint_settings=lint_settings)
        if not dry_run:
            notify_floor_problem(tmp_sweep.CompletedSweepAssessment(0), lint_settings=lint_settings,
                                 scope=FloorFailureScope.DISCOVERY)
        results: list[FloorOutcome] = []
        for filesystem in filesystems:
            scope = FLOOR_FILESYSTEM.set(filesystem)
            try:
                outcome = _hold_floor_pass(filesystem.floor_bytes, dry_run, lint_settings=lint_settings,
                                          policy=policy, planned_at=planned_at, roots=roots, lock=lock)
                results.append(outcome)
            except OSError as error:
                print(f"lint sweep: filesystem {filesystem.probe_path}: {error}", file=sys.stderr)
                if not dry_run:
                    notify_floor_problem(tmp_sweep.CompletedSweepAssessment(1),
                                         lint_settings=lint_settings, detail=str(error))
                results.append(FloorOutcome(tmp_sweep.CompletedSweepAssessment(1)))
            finally:
                FLOOR_FILESYSTEM.reset(scope)
        if not dry_run and mappings.workspaces:
            save_cargo_output_roots(mappings)
        return FloorOutcome(tmp_sweep.CompletedSweepAssessment(max(result.status for result in results)),
                            sum(result.removed for result in results),
                            sum(result.before for result in results), sum(result.after for result in results),
                            sum(result.busy for result in results))
    except (conf.Unusable, OSError) as error:
        print(f"lint sweep: {error}", file=sys.stderr)
        if not dry_run:
            notify_floor_problem(tmp_sweep.CompletedSweepAssessment(2), lint_settings=lint_settings,
                                 detail=str(error), scope=FloorFailureScope.DISCOVERY)
        return FloorOutcome(tmp_sweep.CompletedSweepAssessment(2))
    finally:
        OUTPUT_ROOTS.reset(token)


def notify_floor_problem(outcome: FloorOutcome | tmp_sweep.SweepAssessment, *, lint_settings: conf.ConfigRead, detail: str = "",
                         scope: SweepFailureScope = FloorFailureScope.FILESYSTEM,
                         policy: MacFloor | NatedevFloor = NatedevFloor.CURRENT) -> None:
    """Finalize delivery and state before an acquired floor lock closes."""
    from scripts.lint import tmp_sweep

    machine = FloorMachine.MAC if isinstance(policy, MacFloor) else FloorMachine.NATEDEV
    assessment = outcome.assessment if isinstance(outcome, FloorOutcome) else outcome
    if isinstance(assessment, tmp_sweep.SkippedSweepAssessment):
        return
    after = outcome.after if isinstance(outcome, FloorOutcome) else 0
    protected = outcome.protected if isinstance(outcome, FloorOutcome) else ()
    held_targets = outcome.held_targets if isinstance(outcome, FloorOutcome) else ()
    targets = outcome.targets if isinstance(outcome, FloorOutcome) else FloorTargetsNotSearched()
    removed = outcome.removed if isinstance(outcome, FloorOutcome) else 0
    floor_pass = outcome.floor_pass if isinstance(outcome, FloorOutcome) else FloorPass.CLEANUP
    filesystem = FLOOR_FILESYSTEM.get()
    root_scope = scope is FloorFailureScope.FILESYSTEM and (
        not isinstance(filesystem, FilesystemFloor) or filesystem.root_device)
    path = floor_record_path().with_name(scope.record_name)
    if not root_scope and not assessment.status and not path.exists():
        return
    phone_floor = int(lint_settings.number("sweep_phone_floor_gib") * GIB)
    phone_rearm = phone_floor + int(lint_settings.number("sweep_phone_rearm_gib") * GIB)
    rearm_seconds = lint_settings.number("sweep_phone_rearm_minutes") * 60

    def recover(current: FloorRecord, free: int, save: Callable[[FloorRecord], bool]) -> FloorRecord:
        crossing = current.phone_crossing
        if isinstance(crossing, AbovePhoneFloor):
            return current
        if free <= phone_rearm:
            return replace(current, phone_crossing=replace(crossing, rearm=BelowRearmLine()))
        now = time.time()
        interval = crossing.rearm if isinstance(crossing.rearm, AboveRearmLine) else AboveRearmLine(now)
        if now - interval.since < rearm_seconds:
            return replace(current, phone_crossing=replace(crossing, rearm=interval))
        current = replace(current, phone_crossing=RetiringPhoneCrossing(crossing.identity, interval))
        if save(current) and retire_floor_fall(crossing.identity, machine=machine, lint_settings=lint_settings):
            return replace(current, phone_crossing=AbovePhoneFloor())
        return current

    def finalize(previous: NoFloorRecord | FloorRecord, save: Callable[[FloorRecord], bool]) -> FloorRecord:
        current = floor_record_or_new(previous, after)
        free = after
        if root_scope and isinstance(policy, NatedevFloor):
            try:
                finish_disk_walk_request(time.time(), lint_settings=lint_settings)
            except OSError as error:
                print(f"lint sweep: cannot finish the disk walk request: {error}", file=sys.stderr)
        if root_scope:
            try:
                # Measure inside the record lock. Older callers cannot reset a newer crossing.
                free = free_bytes(filesystem.probe_path if isinstance(filesystem, FilesystemFloor)
                                  else os.path.expanduser("~"))
                current = recover(current, free, save)
                crossing = current.phone_crossing
                if free < phone_floor and isinstance(crossing, (AbovePhoneFloor, RetiringPhoneCrossing)):
                    current = replace(current, phone_crossing=OpenPhoneCrossing(uuid.uuid4().hex))
            except OSError as error:
                print(f"lint sweep: cannot measure the phone floor: {error}", file=sys.stderr)
        failure = current.failure
        if assessment.status:
            if isinstance(failure, NoFailure):
                failure = FailurePending(FloorFailureEvent(assessment.status, detail))
        else:
            failure = NoFailure()
        current = replace(current, failure=failure)
        crossing = current.phone_crossing if root_scope else AbovePhoneFloor()
        crossing_ready = isinstance(policy, NatedevFloor) or isinstance(targets, SearchedFloorTargets)
        natedev_pending = (crossing_ready and free < phone_floor and isinstance(crossing, OpenPhoneCrossing)
                           and crossing.natedev is CrossingReceipt.PENDING)
        phone_due = (crossing_ready and free < phone_floor and isinstance(crossing, OpenPhoneCrossing)
                     and crossing.phone is CrossingReceipt.PENDING and not assessment.status)
        # A check pass alerts only the machine-outage duty. The phone push stays with the cleanup pass.
        phone_pending = (phone_due and floor_pass is FloorPass.CLEANUP
                         and disk_floor_channels() is FloorAlertChannels.NATEDEV_AND_PHONE)
        crossing_pending = natedev_pending or phone_pending
        pending_failure = isinstance(failure, FailurePending)
        if not crossing_pending and not pending_failure:
            return current
        shortfall = max(0, phone_floor - free)
        choices: FolderChoices = UNAVAILABLE_FOLDER_CHOICES
        if crossing_pending:
            if isinstance(policy, MacFloor):
                assert isinstance(targets, SearchedFloorTargets)
                measurement = mac_folder_measurement(policy, targets)
            else:
                measurement = read_disk_measurement()
            choices = folder_choices(measurement, protected, shortfall,
                                     now=time.time(), lint_settings=lint_settings, held_targets=held_targets)

        def render(folder_count: int) -> str:
            lines: list[str] = []
            if crossing_pending:
                lines.extend([
                    f"Free disk space fell below the {gib(phone_floor)} alert line. {gib(free)} remains."
                    + (" This is the Mac disk." if machine is FloorMachine.MAC else ""),
                    *([] if floor_pass is FloorPass.CHECK else
                      [f"Cleanup removed {gib(removed)}." if removed else "The cleanup run freed nothing."]),
                    *folder_choice_lines(choices, shortfall, folder_count=folder_count),
                ])
            if isinstance(failure, FailurePending):
                lines.append(f"The {scope.label} failed with status {failure.event.status}. {failure.event.detail}")
            return "\n".join(lines)
        folder_count = int(lint_settings.number("sweep_alert_folder_count"))
        message = render(folder_count)
        while folder_count > 0 and len(message) > lint_settings.whole("sweep_message_limit"):
            folder_count -= 1
            message = render(folder_count)
        if len(message) > lint_settings.whole("sweep_message_limit"):
            choices = UNAVAILABLE_FOLDER_CHOICES
            message = render(0)

        def save_delivery(delivery: FloorAlertDelivery) -> None:
            nonlocal current
            receipt = current.phone_crossing
            if isinstance(receipt, OpenPhoneCrossing):
                receipt = replace(receipt,
                                  natedev=(CrossingReceipt.ACCEPTED if natedev_pending and delivery.natedev.accepted
                                           else receipt.natedev),
                                  phone=CrossingReceipt.ACCEPTED if delivery.phone.accepted else receipt.phone)
                current = replace(current, phone_crossing=receipt)
            if delivery.natedev.accepted and isinstance(current.failure, FailurePending):
                current = replace(current, failure=FailureReported())
            _ = save(current)

        # Crossings and sweep failures go only to natedev.
        # A current text approval permits the crossing's separate phone delivery.
        identity_saved = save(current) if isinstance(crossing, OpenPhoneCrossing) else False
        if natedev_pending or pending_failure:
            repeat: CrossingSendKey | NoCrossingSend = NO_CROSSING_SEND
            if not pending_failure and isinstance(crossing, OpenPhoneCrossing):
                repeat = (CrossingSendKey(f"natedev:{crossing.identity}", lint_settings.number("sweep_crossing_repeat_minutes"))
                          if identity_saved else CrossingSendKey(UNSAVED_CROSSING_KEY,
                                                                 lint_settings.number("sweep_alert_interval_seconds") / 60))
            allowed = switch.allowed(SWEEP_FAILURE_ALERT if pending_failure else DISK_FLOOR_ALERT)
            duty = staff.Duty.MACHINE_OUTAGE_ALERTS if floor_pass is FloorPass.CHECK else staff.Duty.DISK_FLOOR_ALERTS
            delivery = (send_floor_alert(message, repeat=repeat, duty=duty, lint_settings=lint_settings) if allowed
                        else FloorChannelOutcome.SWITCHED_OFF)
            save_delivery(FloorAlertDelivery(delivery, FloorChannelOutcome.NOT_ATTEMPTED))
        if phone_pending and identity_saved and isinstance(crossing, OpenPhoneCrossing):
            phone = fit_disk_floor_push(free, phone_floor, choices, lint_settings=lint_settings, machine=machine)
            if not switch.allowed(DISK_FLOOR_ALERT) or machine is FloorMachine.MAC and mac_switched_off():
                save_delivery(FloorAlertDelivery(FloorChannelOutcome.NOT_ATTEMPTED, FloorChannelOutcome.SWITCHED_OFF))
            elif not isinstance(phone, NoPhoneAlert):
                result = send_phone_push(phone,
                                        repeat=CrossingSendKey(f"phone:{crossing.identity}",
                                                               lint_settings.number("sweep_crossing_repeat_minutes")),
                                        lint_settings=lint_settings)
                save_delivery(FloorAlertDelivery(FloorChannelOutcome.NOT_ATTEMPTED, result))
        return current

    record_lock = ExitStack()
    last_saved: NoFloorRecord | FloorRecord = NoFloorRecord()
    def save_record(current: FloorRecord) -> bool:
        nonlocal last_saved
        if current == last_saved:
            return True
        try:
            write_floor_record(path, current)
            last_saved = current
            return True
        except OSError as error:
            print(f"lint sweep: cannot save the notification state: {error}", file=sys.stderr)
            return False

    def no_record_access(current: FloorRecord) -> bool:
        del current
        return False

    try:
        try:
            previous = record_lock.enter_context(locked_floor_record(path))
        except OSError as error:
            print(f"lint sweep: cannot access the notification record: {error}", file=sys.stderr)
            _ = finalize(NoFloorRecord(), no_record_access)
            return
        last_saved = previous
        current = finalize(previous, save_record)
        if (isinstance(previous, NoFloorRecord) and isinstance(current.failure, NoFailure)
                and isinstance(current.phone_crossing, AbovePhoneFloor)):
            return
        _ = save_record(current)
    finally:
        try:
            record_lock.close()
        except OSError as error:
            print(f"lint sweep: cannot close the notification record: {error}", file=sys.stderr)


def check_floor(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> None:
    """Alert the machine-outage duty when the home disk falls below the alert line. This check removes nothing.

    The check uses the floor pass crossing record: one duty notice per low-disk episode, and no phone push.
    No job runs the floor pass now: removal waits for nate's go. buildlog disk calls this check after each measurement.
    """
    from scripts.lint import tmp_sweep

    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    free = free_bytes(os.path.expanduser("~"))
    notify_floor_problem(FloorOutcome(tmp_sweep.CompletedSweepAssessment(0), before=free, after=free,
                                      floor_pass=FloorPass.CHECK), lint_settings=lint_settings)


def start_low_disk_sweep(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
                         ) -> bool:
    """Start the unused-folder sweep when the build disk is under its floor. Give True when it starts one.

    The floor is sweep_build_floor_gib.<host>. The sweep is the one of every other trigger, with its own lock,
    so a second start while a sweep runs prints one line and stops. buildlog disk calls this after each measurement.
    """
    from scripts.lib import output_sweep_request

    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    values = lint_settings.values()
    key = filesystem.floor_setting_key({name for name, value in values.items() if value}, filesystem.BUILD_FLOOR_KEY,
                                       socket.gethostname())
    root = build_folders.build_root()
    if key not in values or not removal_guard.is_real_directory(root):
        return False
    floor = size_bytes(values[key], GIB)
    if floor is None:
        raise conf.Unusable(f"lint.conf: {key} must be a non-negative number of GiB")
    free = free_bytes(str(root))
    if free >= floor:
        return False
    print(f"lint sweep: {root}: {gib(free)} free, under the {gib(floor)} floor ({key}); starting the unused-folder sweep")
    try:
        output_sweep_request.submit_low_disk_sweep(root)
    except (OSError, subprocess.SubprocessError, output_sweep_request.LiveSubmitInTest) as error:
        print(f"lint sweep: submission failed: {removal_guard.single_line(error)}", file=sys.stderr)
        return False
    return True


def _hold_floor_pass(floor: int, dry_run: bool, *,
    lint_settings: conf.ConfigRead, policy: MacFloor | NatedevFloor,
    roots: Sequence[str] = (), lock: str = "",
    planned_at: float | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> FloorOutcome:
    """List output from the least used idle targets when free space falls below the floor."""
    from scripts.lint import tmp_sweep
    from scripts.buildlog import record

    inherited_lock = policy.floor_lock if isinstance(policy, MacFloor) else AcquireFloorLock.LOCALLY
    locked_before_claims = isinstance(inherited_lock, AcquiredMacFloorLock)
    guard = inherited_lock.descriptor if locked_before_claims else None
    outcome = FloorOutcome(tmp_sweep.SkippedSweepAssessment())
    target_search: SearchedFloorTargets | FloorTargetsNotSearched = FloorTargetsNotSearched()
    protected: tuple[tuple[str, int], ...] = ()
    held_targets: set[str] = set()
    busy: dict[str, FloorProtection] = {}
    detail = ""
    mirror_leases = ExitStack()
    try:
        if isinstance(planned_at, UseConfiguredValue):
            planned_at = time.time()
        roots = policy.roots if isinstance(policy, MacFloor) else roots or floor_roots(lint_settings=lint_settings)
        filesystem = FLOOR_FILESYSTEM.get()
        lock = lock or str(floor_record_path().with_suffix(".lock"))
        home = filesystem.probe_path if isinstance(filesystem, FilesystemFloor) else os.path.expanduser("~")
        free = free_bytes(home)
        if free >= floor:
            if dry_run:
                print(f"lint sweep: {home}: {gib(free)} free, at or above the {gib(floor)} floor; nothing to remove")
            outcome = FloorOutcome(tmp_sweep.CompletedSweepAssessment(0), before=free, after=free)
            return outcome
        if not dry_run:
            lock_path = str(lock)
            if not locked_before_claims:
                os.makedirs(os.path.dirname(lock_path), exist_ok=True)
                guard = try_lock(lock_path)
            if guard is None:
                print(f"lint sweep: {gib(free)} free, under the {gib(floor)} floor; another sweep is holding it")
                if isinstance(policy, NatedevFloor):
                    try:
                        alert_floor_lock(lock_path, free, floor, lint_settings=lint_settings)
                    except OSError as error:
                        print(f"lint sweep: cannot report the floor lock: {error}", file=sys.stderr)
                outcome = FloorOutcome(tmp_sweep.SkippedSweepAssessment(), before=free, after=free)
                return outcome
        record_path = floor_record_path()
        try:
            if guard is not None:
                with locked_floor_record(record_path) as previous:
                    current = floor_record_or_new(previous, free)
                    transition = next_lock_alert(current.lock_alert, NoFloorLockHolder(), LiveSweepProcess(), time.time())
                    if transition.lock_alert != current.lock_alert:
                        write_floor_record(record_path, replace(current, lock_alert=transition.lock_alert))
        except OSError as error:
            print(f"lint sweep: cannot clear the lock observation: {error}", file=sys.stderr)
        if isinstance(policy, MacFloor) and isinstance(policy.cull, MacCullSettings):
            outcome = cull_mac_floor(policy, policy.cull, floor, free, home, dry_run, lint_settings=lint_settings)
            target_search = outcome.targets
            held_targets.update(outcome.held_targets)
            return outcome
        idle: list[str] = []
        tree_targets: dict[str, str] = {}
        known_trees = {} if isinstance(policy, MacFloor) else dict(OUTPUT_ROOTS.get().known_trees)
        targets = (sorted({paired for root in filesystem.targets
                           for paired in OUTPUT_ROOTS.get().connected_roots_for(root)})
                   if isinstance(filesystem, FilesystemFloor) else
                   target_dirs(roots, lint_settings=lint_settings, known_trees=known_trees))
        all_discovered = sorted(set(targets) | {str(Path(path).expanduser().resolve())
                                 for path in lint_settings.words("sweep_ci_targets") if os.path.isdir(os.path.expanduser(path))})
        excluded_targets = frozenset(all_discovered)
        if isinstance(filesystem, FilesystemFloor) and not filesystem.root_device:
            print(f"lint sweep: filesystem {filesystem.key} at {filesystem.probe_path}")
        if isinstance(policy, MacFloor):
            targets = [target for target in targets if policy.allows(target)]
        targets = [target for target in targets if not copy_record.in_build_clone(Path(target))]
        target_search = SearchedFloorTargets(targets)
        owners = TargetOwnerIndex(targets, identify_holders=isinstance(policy, NatedevFloor) and not dry_run)
        hold_targets = (build_hold_targets(targets, known_trees, lint_settings=lint_settings, proc=PROC_DIR)
                        if isinstance(policy, NatedevFloor) else {})
        uses: dict[str, TargetUse | LockHeld] = dict(policy.uses(targets) if isinstance(policy, MacFloor) else process_uses(owners))
        if isinstance(policy, NatedevFloor):
            busy_mirrors = mirror_leases.enter_context(copies.target_mirror_leases(targets))
            for root in targets:
                if any(Path(root).resolve().is_relative_to(mirror) for mirror in busy_mirrors):
                    uses[root] = LockHeld("remote mirror lease is busy")
        hold_targets = spread_over_pairs(hold_targets, targets)
        uses = spread_over_pairs(uses, targets)
        locked_files = held_cargo_lock_files(lint_settings=lint_settings)
        tree_depth = lint_settings.whole("sweep_max_tree_depth")
        no_evidence = {item.path for item in OUTPUT_ROOTS.get().no_recorded_evidence}
        for root in targets:
            try:
                held_copies = [copy for copy in output_copy_leases(root)
                              if build_folders.build_folder_state(copy.checkout) == "held"]
            except (OSError, RuntimeError) as error:
                busy[root] = report_unverified_copy(root, error)
                held_targets.add(root)
                _ = known_trees.setdefault(root, [])
                continue
            if held_copies:
                busy[root] = LockHeld(held_copies[0].lock)
                held_targets.add(root)
                _ = known_trees.setdefault(root, [])
                print(f"lint sweep: busy copy lease; {root} left alone")
                continue
            with scratch.judgment_lock(Path(root)) as idle_copy:
                if root in no_evidence and not idle_copy:
                    held_targets.add(root)
            if root in no_evidence:
                if root in uses or root in hold_targets:
                    held_targets.add(root)
                elif locked_files and root not in held_targets:
                    root_trees = (known_trees[root] if root in known_trees else
                                  _build_trees(root, tree_depth, lint_settings=lint_settings))
                    if any(file_key(path) in locked_files for path in target_lock_paths(root_trees)):
                        held_targets.add(root)
                busy[root] = NoRecordedEvidence(root)
                print(f"lint sweep: protected {root}: no recorded evidence")
                continue
            if root not in known_trees and (root in hold_targets or root in uses):
                known_trees[root] = []
            if not idle_copy:
                busy[root] = LockHeld(os.path.join(root, ".claude-busy"))
                _ = known_trees.setdefault(root, [])
                print(f"lint sweep: busy .claude-busy lock; {root} left alone")
                continue
            if root in hold_targets:
                reason = hold_targets[root]
                print(f"lint sweep: {reason.holder} holds natedev builds; {root} left alone")
                busy[root] = reason
                continue
            if root in uses:
                use = uses[root]
                if isinstance(use, TargetUse):
                    print(f"lint sweep: pid {use.pid} {use.how}; {root} left alone")
                else:
                    print(f"lint sweep: {use.lock}; {root} left alone")
                busy[root] = use
                continue
            root_trees = known_trees[root] if root in known_trees else _build_trees(root, tree_depth, lint_settings=lint_settings)
            known_trees[root] = root_trees
            blocked = next((path for path in target_lock_paths(root_trees)
                            if file_key(path) in locked_files), "")
            if blocked:
                busy[root] = LockHeld(blocked)
                continue
            idle.append(root)
            tree_targets.update({tree: root for tree in root_trees if owners.owner(tree) == TargetOwner(root)})
        for root in tuple(idle):
            pair_use = first_use(busy, OUTPUT_ROOTS.get().pair_roots_for(root))
            if pair_use is not None:
                busy[root] = PairHeld(pair_use)
                idle.remove(root)
        scan = scan_floor_roots(DiscoveredTargetRoots(idle, all_discovered), known_trees, lint_settings=lint_settings)
        target_groups: dict[str, list[Group]] = {root: [] for root in idle}
        grouped_roots = {root: OUTPUT_ROOTS.get().connected_roots_for(root) for root in set(tree_targets.values())}
        for group in scan.groups:
            for root in grouped_roots[tree_targets[group.build_tree]]:
                if root in target_groups:
                    target_groups[root].append(group)
        target_uses = {root: target_last_use(root, groups, targets) for root, groups in target_groups.items()}
        total = sum(size for key, size in scan.blocks.items()
                    if not isinstance(filesystem, FilesystemFloor) or key[0] == filesystem.device)
        unchanged_caches = 0
        busy_bytes: dict[str, int] = {}
        ci_bytes = 0
        cache_walk = CacheFolderWalk.from_scan(scan, [path for path in scan.target_bytes if on_floor_filesystem(path)])
        if not dry_run:
            # Build holds and Mac claims prevent size walks of their output.
            busy_bytes = {path: 0 for path in busy if on_floor_filesystem(path)}
            measured = measure_protected_folders(frozenset(
                path for path, use in busy.items()
                if not isinstance(policy, MacFloor) and not isinstance(direct_use(use), BuildHoldTarget)),
                excluded_targets, walk=cache_walk)
            busy_bytes.update(measured.sizes)
            protected = tuple((path, size) for path, size in measured.sizes if isinstance(direct_use(busy[path]), NoRecordedEvidence))
            held_bytes = sum(busy_bytes.values())
            ci_paths: list[str] = []
            for path in lint_settings.words("sweep_ci_targets"):
                path = os.path.expanduser(path)
                if not on_floor_filesystem(path):
                    continue
                cache_walk.folders[path] = measure_directory(path, cache_walk)
                if os.path.isdir(path):
                    if path not in ci_paths:
                        ci_paths.append(path)
                else:
                    del cache_walk.folders[path]
            ci_bytes = sum(item[1] for item in cache_walk.sizes(ci_paths))
            unchanged_caches = held_bytes + ci_bytes
        before_folders = cache_walk.snapshot()
        # The growth check compares this pair with the previous record. The scan takes minutes, so
        # free is read again after it: a target another process deletes during the scan is then out
        # of both figures, not out of before_caches alone. On 2026-10-25 the read from before the
        # scan reported a 122.6 GiB fall while 123 GiB was freed.
        scanned_free = free_bytes(home)
        protection_reason = ("because they are protected" if any(isinstance(direct_use(use), NoRecordedEvidence) for use in busy.values())
                             else "while a build or test run uses them")
        print(
            f"lint sweep: {gib(free)} free, under the {gib(floor)} floor; choosing from {len(idle)}"
            + f" target dirs ({gib(total)}), {len(busy)} left alone {protection_reason}"
        )
        budget = total - max(0, floor - scanned_free)
        failures = 0
        chosen: list[tuple[FloorTake, int]] = []
        if scanned_free < floor:
            if not dry_run:
                record.floor_scan(scanned_free, floor, floor_scan_targets(
                    scan, [root for root in idle if on_floor_filesystem(root)], target_uses, tree_targets), time.time(),
                    filesystem=f"{filesystem.key}:{filesystem.probe_path}" if isinstance(filesystem, FilesystemFloor) else "")
            _, failures, chosen = shrink_floor(
                scan, total, budget, dry_run, tree_targets, known_trees, busy,
                lambda group: (
                    target_uses[tree_targets[group.build_tree]],
                    *unit_age(group, planned_at),
                ),
                planned_at, owners,
             lint_settings=lint_settings, policy=policy if isinstance(policy, MacFloor) else UseConfiguredValue.CURRENT)
        else:
            print(f"lint sweep: {gib(scanned_free)} free after the scan, not under the {gib(floor)} floor;"
                  + " nothing taken")
        taken: dict[str, int] = {}
        for group, freed in chosen:
            root = group.target if isinstance(group, WholeTargetTake) else tree_targets[group.build_tree]
            taken[root] = taken.get(root, 0) + freed
        for root in taken:
            print(f"lint sweep: the floor lists {root}, last used {when(target_uses[root])}")
        after_free = free_bytes(home)
        print(f"lint sweep: {gib(after_free)} free")
        if not dry_run and isinstance(policy, NatedevFloor):
            now = time.time()
            changed = {path for path in idle if path in scan.changed_targets and on_floor_filesystem(path)}
            cache_walk.forget(changed, (key for path in changed for key in scan.target_links.get(path, {})))
            for path in idle:
                if path in changed:
                    cache_walk.folders[path] = measure_directory(path, cache_walk, excluded_targets)
            after_folders = cache_walk.snapshot()
            after_caches = common_cache_bytes(after_folders, {path for path in idle if on_floor_filesystem(path)}) + unchanged_caches
            try:
                with locked_floor_record(record_path) as previous:
                    base = floor_record_or_new(previous, after_free)
                    free_fall = previous.free_bytes - scanned_free if isinstance(previous, FloorRecord) else 0
                    cache_growth = cache_folder_growth(previous, before_folders)
                    recent = isinstance(previous, FloorRecord) and 0 <= now - previous.measured_at <= lint_settings.number("sweep_growth_window_seconds")
                    same_held_roots = (isinstance(previous, FloorRecord)
                                       and isinstance(previous.held_roots, KnownHeldRoots)
                                       and previous.held_roots.roots == frozenset(hold_targets))
                    same_filesystem = True
                    if isinstance(filesystem, FilesystemFloor):
                        same_filesystem = isinstance(previous, FloorRecord) and (
                            previous.filesystem == filesystem.key and previous.measured_roots == tuple(sorted(idle))
                            or filesystem.root_device and filesystem.legacy_history_safe and previous.filesystem == "")
                    if (recent and same_held_roots and same_filesystem
                            and (not isinstance(filesystem, FilesystemFloor) or filesystem.root_device)
                            and not (store.root() / store.DISK_WALK_REQUEST_NAME).exists()):
                        measurement = read_disk_measurement()
                        unnamed = unnamed_disk_fall(measurement, free_fall, cache_growth, previous)
                        if (isinstance(measurement, AvailableDiskMeasurement)
                                and unnamed > lint_settings.whole("sweep_walk_request_fall_bytes")
                                and now - measurement.measured_at.timestamp() >= lint_settings.number("sweep_walk_request_interval_seconds")):
                            store.write_disk_walk_request({"requested_at": store.utc_iso(now),
                                                          "alert_at": store.utc_iso(now), "unnamed_bytes": unnamed})
                    push_history = base.push_history
                    alert_interval = lint_settings.number("sweep_alert_interval_seconds")
                    push_due = isinstance(push_history, NoDeliveredAlert) or now - push_history.at >= alert_interval
                    if after_free < floor and push_due:
                        holders = floor_holders(busy, busy_bytes, lint_settings=lint_settings)
                        holders.extend(FloorHolder(root, 0, None, f"{use.holder} holds natedev builds", None)
                                       for root, protection in busy.items()
                                       if isinstance(use := direct_use(protection), BuildHoldTarget))
                        told = (send_floor_holder_messages(holders, after_free, floor, 0, lint_settings=lint_settings)
                                if switch.allowed(FLOOR_HOLDER_ALERT) else frozenset[str]())
                        measurement = (read_disk_measurement() if not isinstance(filesystem, FilesystemFloor)
                                       or filesystem.root_device else UnavailableDiskMeasurement("missing"))
                        message = floor_out_of_reach_text(now, 0, after_free, floor, holders, told,
                                                          ci_bytes, measurement, failures, protected=protected,
                                                          lint_settings=lint_settings)
                        delivered = (send_floor_alert(message, lint_settings=lint_settings)
                                     if switch.allowed(OUT_OF_REACH_ALERT) else FloorChannelOutcome.SWITCHED_OFF)
                        if delivered.accepted or told:
                            push_history = DeliveredAlert(time.time())
                    write_floor_record(record_path, replace(
                        base, measured_at=now, free_bytes=after_free, build_cache_bytes=after_caches,
                        push_history=push_history,
                        held_roots=KnownHeldRoots(frozenset(hold_targets)),
                        filesystem=filesystem.key if isinstance(filesystem, FilesystemFloor) else "",
                        measured_roots=tuple(sorted(idle)), cache_folders=after_folders))
            except OSError as error:
                print(f"lint sweep: cannot save floor accounting: {error}", file=sys.stderr)
        outcome = FloorOutcome(tmp_sweep.CompletedSweepAssessment(0 if isinstance(policy, MacFloor) else (1 if failures else 0)),
                               0, free, after_free, len(busy),
                               protected=protected, targets=target_search)
        return outcome
    except (conf.Unusable, OSError) as error:
        if isinstance(policy, MacFloor):
            raise
        detail = str(error)
        outcome = FloorOutcome(tmp_sweep.CompletedSweepAssessment(1))
        print(f"lint sweep: {error}", file=sys.stderr)
        return outcome
    finally:
        try:
            if not dry_run:
                check_mac_floor_reader()
                held_targets.update(root for root, use in busy.items()
                                    if not isinstance(direct_use(use), NoRecordedEvidence))
                for root in tuple(held_targets):
                    if not isinstance(busy.get(root), PairHeld):
                        held_targets.update(OUTPUT_ROOTS.get().pair_roots_for(root))
                notify_floor_problem(replace(outcome, protected=protected, held_targets=tuple(sorted(held_targets)),
                                             targets=target_search),
                                     lint_settings=lint_settings, detail=detail,
                                     policy=policy)
        finally:
            try:
                if guard is not None and not locked_before_claims:
                    os.close(guard)
            finally:
                mirror_leases.close()


def budget_bytes(environ: dict[str, str], config: str | conf.ConfigRead, repo: str | None) -> tuple[int | None, str]:
    """The sweep budget, None when its value is malformed, and where it came from."""
    raw = environ.get(BUDGET_ENV, "")
    if raw:
        return size_bytes(raw, GIB), f"{BUDGET_ENV} in the environment"
    settings_read = config if isinstance(config, conf.ConfigRead) else conf.read(Path(config))
    config = str(settings_read.source)
    values = settings_read.values()
    keys = [f"{BUDGET_KEY}.{repo}", BUDGET_KEY] if repo else [BUDGET_KEY]
    for key in keys:
        if values.get(key):
            return size_bytes(values[key], GIB), f"{key} in {config}"
    return int(settings_read.number(BUDGET_KEY) * GIB), f"{BUDGET_KEY} in {config}"


def doc_index_bytes(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> int | None:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    raw = os.environ.get(DOC_INDEX_ENV, "")
    if not raw:
        return int(lint_settings.number("sweep_doc_index_mib") * MIB)
    return size_bytes(raw, MIB)


RebuildCause = Literal["floor take", "budget take", "tmp sweep", "none"]
REBUILD_CAUSES: tuple[RebuildCause, ...] = ("floor take", "budget take", "tmp sweep", "none")
CLONE_KINDS = ("gate and merge copies", "phase clones", "mktemp folders", "scratchpad clones",
               "scratch.py folders", "other /tmp", "~/rust worktrees", "other")


@dataclass(frozen=True)
class SweepRemoval:
    at: float
    path: str
    cause: RebuildCause


@dataclass(frozen=True)
class RebuildStep:
    folder: str
    workspace: str
    started_at: float
    ended_at: float
    crates_compiled: int
    compile_seconds: float


@dataclass(frozen=True)
class ColdRebuild:
    step: RebuildStep
    cause: RebuildCause


@dataclass(frozen=True)
class RebuildEvidence:
    steps: list[RebuildStep]
    trims: list[SweepRemoval]


def sweep_removals_path() -> Path:
    return floor_record_path().with_name("removals.jsonl")


def parse_sweep_removals(rows: Iterable[dict[str, object]]) -> list[SweepRemoval]:
    events: list[SweepRemoval] = []
    for row in rows:
        at, path, cause = row.get("at"), row.get("path"), row.get("cause")
        if (finite_number(at) and isinstance(path, str) and os.path.isabs(path)
                and cause in ("budget take", "floor take")):
            events.append(SweepRemoval(float(at), path, cast(RebuildCause, cause)))
    return events


def read_sweep_removals() -> list[SweepRemoval]:
    try:
        return parse_sweep_removals(store.locked_rows(sweep_removals_path()))
    except OSError as error:
        print(f"lint sweep: could not read removals: {error}", file=sys.stderr)
        return []


def merge_sweep_removals(*sources: Sequence[SweepRemoval]) -> list[SweepRemoval]:
    events: dict[tuple[str, RebuildCause, int], SweepRemoval] = {}
    for source in sources:
        for event in source:
            key = (event.path, event.cause, int(event.at))
            _ = events.setdefault(key, event)
    return sorted(events.values(), key=lambda event: event.at)


def parse_sweep_journal(lines: Iterable[str]) -> list[SweepRemoval]:
    """Read journalctl JSON lines; budget headers belong to their own output stream."""
    events: list[SweepRemoval] = []
    budgets: dict[str, list[str]] = {}
    for line in lines:
        raw = cast(object, json.loads(line))
        if not isinstance(raw, dict):
            continue
        row = cast(dict[str, object], raw)
        message = row.get("MESSAGE")
        stamp = row.get("__REALTIME_TIMESTAMP")
        if not isinstance(message, str) or not isinstance(stamp, (str, int, float)):
            continue
        at = float(stamp) / 1_000_000
        stream = str(row.get("_STREAM_ID") or (str(row.get("_BOOT_ID", "")) + ":" + str(row.get("_PID", ""))))
        floor = re.search(r"lint sweep: the floor took [\d.]+ GiB from (/.+), last used ", message)
        temporary = re.search(r"tmp sweep: deleted (/.+) \([\d.]+ GiB\), last changed ", message)
        budget = re.search(r"lint sweep: (/.+) is [\d.]+ GiB, (?:over|within) the .* budget", message)
        if floor:
            events.append(SweepRemoval(at, floor[1], "floor take"))
        elif temporary:
            events.append(SweepRemoval(at, temporary[1], "tmp sweep"))
        elif budget:
            budgets[stream] = budget[1].split(", ")
        elif "floor; choosing from" in message:
            _ = budgets.pop(stream, None)
        elif re.search(r"lint sweep: removed \d+ build units and \d+ incremental dirs", message):
            events.extend(SweepRemoval(at, path, "budget take") for path in budgets.get(stream, []))
    return sorted(events, key=lambda event: event.at)


def read_sweep_journal(since: float, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[SweepRemoval]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    result = subprocess.run(
        ["journalctl", "--since", f"@{since:.6f}", "--output=json", "--no-pager",
         "--grep=lint sweep:|tmp sweep: deleted"],
        capture_output=True, text=True, check=True, timeout=lint_settings.number("sweep_history_timeout_seconds"),
    )
    return parse_sweep_journal(result.stdout.splitlines())


def _step_or_trim_row(line: bytes) -> bool:
    return any(kind in line for kind in (b'"kind":"step"', b'"kind": "step"', b'"kind":"sweep_trim"', b'"kind": "sweep_trim"'))


def read_rebuild_evidence(root: Path) -> RebuildEvidence:
    """Read steps and trims together, without creating or refreshing the build-log index."""
    paths = sorted((root / "natedev").glob("????-??.jsonl"))
    if not paths:
        raise ValueError(f"no natedev build log under {root}")
    steps: list[RebuildStep] = []
    trims: list[SweepRemoval] = []
    seen: set[str] = set()
    # A gate_run row can hold MB of module reads, so rows of other kinds are skipped before the decode.
    for row in build_log_rows(paths, may_match=_step_or_trim_row):
        kind = row.get("kind")
        if (row.get("host") != "natedev" or kind not in ("step", "sweep_trim")
                or (kind == "step" and row.get("step") == "sweep")):
            continue
        identity = row.get("id")
        if isinstance(identity, str):
            if identity in seen:
                continue
            seen.add(identity)
        if kind == "sweep_trim":
            at, folder, cause = row.get("at"), row.get("folder"), row.get("cause")
            if (isinstance(at, str) and isinstance(folder, str) and os.path.isabs(folder)
                    and cause in ("budget take", "floor take")):
                trims.append(SweepRemoval(datetime.fromisoformat(at).timestamp(), os.path.normpath(folder),
                                          cast(RebuildCause, cause)))
            continue
        folder = row.get("cwd") or row.get("worktree")
        start = row.get("started_at")
        if not isinstance(folder, str) or not isinstance(start, str):
            continue
        started = datetime.fromisoformat(start).timestamp()
        end = row.get("ended_at")
        ended = datetime.fromisoformat(end).timestamp() if isinstance(end, str) else started
        crates = row.get("crates_compiled")
        seconds = row.get("finished_s")
        if not finite_number(seconds):
            seconds = row.get("duration_s")
        workspace = row.get("worktree")
        workspace = workspace if isinstance(workspace, str) and workspace else folder
        steps.append(RebuildStep(os.path.normpath(folder), os.path.normpath(workspace), started, ended,
                                 int(crates) if finite_number(crates) else 0,
                                 max(0.0, float(seconds)) if finite_number(seconds) else 0.0))
    return RebuildEvidence(sorted(steps, key=lambda step: step.started_at), sorted(trims, key=lambda trim: trim.at))


def read_rebuild_steps(root: Path) -> list[RebuildStep]:
    return read_rebuild_evidence(root).steps


def scratch_roots() -> tuple[Path, ...]:
    return copy_record.root(), copy_record.FORMER_ROOT


def clone_kind(folder: str, scratch_roots: tuple[Path, ...]) -> str:
    path = Path(folder)
    parts = path.parts
    # A scratch HOME sits under /tmp, so its ~/rust worktrees are named before the /tmp groups.
    if path.is_relative_to(Path.home() / "rust"):
        return "~/rust worktrees"
    in_scratch = any(path.is_relative_to(root) for root in scratch_roots)
    if path.is_relative_to("/tmp") or path.is_relative_to("/private/tmp") or in_scratch:
        # Older copies include gate57e, mergeclone and p34-merge-<sha>.
        if any(re.search(r"(?:^|[-_])(gate|merge)", part) for part in parts):
            return "gate and merge copies"
        if in_scratch:
            return "scratch.py folders"
        if "phases" in parts or any(re.search(r"(?:^|[-_])phase(?:\d|[-_])", part) for part in parts):
            return "phase clones"
        if "scratchpad" in parts:
            return "scratchpad clones"
        if any(part.startswith(("tmp.", "tmp_", ".tmp")) or re.fullmatch(r"tmp[a-z0-9_]{8}", part)
               for part in parts):
            return "mktemp folders"
        return "other /tmp"
    return "other"


def rebuild_causes(steps: Sequence[RebuildStep], events: Sequence[SweepRemoval],
                   since: float, until: float, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[ColdRebuild]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return _rebuild_causes(steps, events, since, until, lint_settings.whole("sweep_cold_crates"))


def _rebuild_causes(steps: Sequence[RebuildStep], events: Sequence[SweepRemoval],
                    since: float, until: float, cold_crates: int) -> list[ColdRebuild]:
    by_folder: dict[str, list[SweepRemoval]] = {}
    saved = saved_cargo_output_roots()
    mappings = (*saved.workspaces, *saved.history)
    for event in events:
        # Floor and budget lines name a target; tmp sweep lines name the removed folder.
        folder = event.path if event.cause == "tmp sweep" else str(Path(event.path).parent)
        by_folder.setdefault(folder, []).append(event)
        for mapping in mappings:
            if event.cause != "tmp sweep" and any(Path(event.path).is_relative_to(root)
                    for root in (mapping.target_directory, mapping.build_directory)):
                by_folder.setdefault(str(mapping.workspace_root), []).append(event)
    previous: dict[str, RebuildStep] = {}
    cold: list[ColdRebuild] = []
    for step in sorted(steps, key=lambda item: item.started_at):
        prior = previous.get(step.workspace)
        if since <= step.started_at < until and step.crates_compiled >= cold_crates:
            cause: RebuildCause = "none"
            if prior is not None:
                candidates = [event for folder in {Path(step.folder), *Path(step.folder).parents,
                                                   Path(step.workspace), *Path(step.workspace).parents}
                              for event in by_folder.get(str(folder), [])
                              if event.cause == "tmp sweep" and prior.ended_at <= event.at <= step.started_at]
                candidates.extend(event for folder in {step.folder, step.workspace}
                                  for event in by_folder.get(folder, [])
                                  if event.cause != "tmp sweep" and prior.ended_at <= event.at <= step.started_at)
                if candidates:
                    cause = max(candidates, key=lambda event: event.at).cause
            cold.append(ColdRebuild(step, cause))
        previous[step.workspace] = step
    return cold


def proof_rules() -> dict[removal_approval.RemovalKind, removal_proof.RemovalProof]:
    from scripts.lint import aws_package_sweep, base_sweep, outside_sweep, picture_sweep, session_sweep, tmp_sweep

    kinds = removal_approval.RemovalKind
    return {kinds.OUTSIDE: outside_sweep.RULE,
            kinds.BUILD_OUTPUT: BUILD_OUTPUT_RULE,
            kinds.IDLE_WORKTREE_OUTPUT: IDLE_WORKTREE_OUTPUT_RULE,
            kinds.CARGO_BERTH_OUTPUT: CARGO_BERTH_OUTPUT_RULE,
            kinds.IDLE_COPY: IDLE_COPY_RULE,
            kinds.SCRATCH: tmp_sweep.ENDED_SCRATCH_RULE,
            kinds.RETIRED_UNIT_RUN: tmp_sweep.RETIRED_RUN_RULE,
            kinds.ASTRA_REVIEW: tmp_sweep.astra_sweep.RULE,
            kinds.ENDED_WORK_FOLDER: tmp_sweep.ENDED_WORK_RULE,
            kinds.OLD_UNIT: target_leftovers.OLD_UNIT_RULE,
            kinds.SESSION: session_sweep.SESSION_RULE,
            kinds.LEFT_LIST_BASE: base_sweep.RULE,
            kinds.UNUSED_PICTURE: picture_sweep.RULE,
            kinds.AWS_TEST_PACKAGE: aws_package_sweep.RULE,
            kinds.RETIRED_UNIT_BUILD: RETIRED_BUILD_RULE,
            **FINISHED_WORKTREE_RULES}


def prove_main(argv: list[str]) -> int:
    """Write the proof record of a sweep rule that names the removal lists of three clean report runs."""
    rules = {proof.rule: proof for proof in proof_rules().values()}
    if len(argv) != 1 + removal_proof.PROOF_RUNS or argv[0] not in rules:
        print(f"usage: sweep.py prove {{{','.join(sorted(rules))}}} <list> <list> <list>", file=sys.stderr)
        return 2
    return rules[argv[0]].record_lists([Path(name) for name in argv[1:]])


COPY_REASONS = frozenset({"saved numbered copy removal", "expired build folder"})
IDLE_REASON = "idle build folder"
# A kind gets no new class of row after nate approves it. A new reason is a new kind or a new approval.
BUILD_OUTPUT_REASONS = frozenset({
    finished_output.FINISHED_REASON, IDLE_REASON,
    target_leftovers.Kind.OLD_LAYOUT.value, target_leftovers.Kind.OLDER_SESSION.value,
})
BUILD_OUTPUT_RULE = removal_proof.RemovalProof(
    removal_approval.RemovalKind.BUILD_OUTPUT.value,
    f"{removal_approval.RemovalKind.BUILD_OUTPUT.value}-removal-proof.json", BUILD_OUTPUT_REASONS)
IDLE_WORKTREE_OUTPUT_RULE = removal_proof.RemovalProof(
    removal_approval.RemovalKind.IDLE_WORKTREE_OUTPUT.value,
    f"{removal_approval.RemovalKind.IDLE_WORKTREE_OUTPUT.value}-removal-proof.json",
    frozenset({finished_output.IDLE_WORKTREE_OUTPUT_REASON}))
BERTH_STAGE_REASON = "a removal of an output with test repositories of cargo-berth started and did not end"
FINISHED_WORKTREE_REASON = "finished worktree"
FINISHED_WORKTREE_EQUAL_REASON = "finished worktree, its changes are on main in other commits"
# The sweep lists a row of these reasons with size 0 when it does not measure the row. For each other reason, 0 is a measured size.
UNMEASURED_ZERO_REASONS = frozenset({
    *COPY_REASONS, finished_output.RETIRED_BUILD_REASON, FINISHED_WORKTREE_REASON, FINISHED_WORKTREE_EQUAL_REASON,
    BERTH_STAGE_REASON,
})
IDLE_COPY_RULE = removal_proof.RemovalProof(
    removal_approval.RemovalKind.IDLE_COPY.value,
    f"{removal_approval.RemovalKind.IDLE_COPY.value}-removal-proof.json", COPY_REASONS)
CARGO_BERTH_OUTPUT_RULE = removal_proof.RemovalProof(
    removal_approval.RemovalKind.CARGO_BERTH_OUTPUT.value,
    f"{removal_approval.RemovalKind.CARGO_BERTH_OUTPUT.value}-removal-proof.json",
    frozenset({*finished_output.BERTH_REASONS.values(), BERTH_STAGE_REASON}))


def row_kind(row: removal_guard.ListedEntry) -> removal_approval.RemovalKind | None:
    """The removal kind of one removal list row, as nate approves it. A reason of no kind gives None and stays."""
    from scripts.lint import aws_package_sweep, base_sweep, picture_sweep, session_sweep, tmp_sweep

    kinds = removal_approval.RemovalKind
    if sys.platform == "darwin":
        return kinds.MAC
    if row.tool is removal_guard.Tool.BUILD and row.reason == finished_output.RETIRED_BUILD_REASON:
        return kinds.RETIRED_UNIT_BUILD
    if row.tool is removal_guard.Tool.BUILD and row.reason == finished_output.IDLE_WORKTREE_OUTPUT_REASON:
        return kinds.IDLE_WORKTREE_OUTPUT
    if row.tool is removal_guard.Tool.BUILD and row.reason in CARGO_BERTH_OUTPUT_RULE.reasons:
        return kinds.CARGO_BERTH_OUTPUT
    if row.tool is removal_guard.Tool.DATACLASS:
        return kinds.DATACLASS_CODE
    if row.tool is removal_guard.Tool.OUTSIDE:
        return kinds.OUTSIDE
    if row.tool is removal_guard.Tool.TEMPORARY:
        if row.reason == tmp_sweep.RETIRED_RUN_REASON:
            return kinds.RETIRED_UNIT_RUN
        if row.reason == tmp_sweep.astra_sweep.REASON:
            return kinds.ASTRA_REVIEW
        if row.reason == tmp_sweep.ENDED_WORK_REASON:
            return kinds.ENDED_WORK_FOLDER
        return kinds.SCRATCH if row.reason == tmp_sweep.ENDED_SCRATCH_REASON else None
    if row.tool is removal_guard.Tool.BUILD and row.reason == base_sweep.REASON:
        return kinds.LEFT_LIST_BASE
    if row.tool is removal_guard.Tool.BUILD and row.reason == picture_sweep.REASON:
        return kinds.UNUSED_PICTURE
    if row.tool is removal_guard.Tool.BUILD and row.reason == aws_package_sweep.REASON:
        return kinds.AWS_TEST_PACKAGE
    if row.reason in (session_sweep.ENDED_REASON, session_sweep.TARGET_REASON):
        return kinds.SESSION
    if row.reason == FINISHED_WORKTREE_REASON:
        return kinds.FINISHED_WORKTREE
    if row.reason == FINISHED_WORKTREE_EQUAL_REASON:
        return kinds.FINISHED_WORKTREE_EQUAL
    if row.reason == target_leftovers.Kind.OLD_UNIT.value:
        return kinds.OLD_UNIT
    # A numbered copy name is a decimal number; a worktree short name has another character.
    if row.reason in COPY_REASONS and row.path.name.isdecimal():
        return kinds.IDLE_COPY
    if row.reason in BUILD_OUTPUT_REASONS:
        return kinds.BUILD_OUTPUT
    return None


FULL_SWEEP_REPORT = "newest-full-sweep"
# The tmp sweep publishes its own list.
TEMPORARY_KINDS = frozenset({
    removal_approval.RemovalKind.SCRATCH, removal_approval.RemovalKind.DATACLASS_CODE,
    removal_approval.RemovalKind.ASTRA_REVIEW,
    removal_approval.RemovalKind.ENDED_WORK_FOLDER,
    removal_approval.RemovalKind.RETIRED_UNIT_RUN,
})


@contextmanager
def open_sweep_report(path: Path) -> Generator[BinaryIO]:
    """Open a regular file for first-run review."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"expected a regular file at {path}")
        yield stream


def newest_tool_report(tool: removal_guard.Tool) -> Path | None:
    """Find the newest list that a sweep with its own lists published."""
    folder = Path.home() / removal_guard.LIST_DIRECTORY
    name = re.compile(rf"{re.escape(tool.value)}-[0-9a-f]+\.jsonl")
    lists = [path for path in folder.glob(f"{tool.value}-*.jsonl") if name.fullmatch(path.name)]
    return max(lists, key=lambda path: path.stat().st_mtime_ns, default=None)


def newest_report() -> Path | None:
    """Find the list that the newest full sweep published."""
    folder = Path.home() / removal_guard.LIST_DIRECTORY
    try:
        with open_sweep_report(folder / FULL_SWEEP_REPORT) as marker:
            line = marker.read(128).decode("ascii")
        name, newline, rest = line.partition("\n")
        if not newline or rest:
            return None
        if name.startswith(f"{removal_guard.Tool.BUILD.value}-") and removal_proof.LIST_NAME.fullmatch(name):
            report = folder / name
            if report.is_file(follow_symlinks=False):
                return report
    except (OSError, ValueError):
        pass
    return None


SWEEP_COMMAND = "~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py"


class UnknownSize(Enum):
    NOT_MEASURED = "not measured"


type DiskSize = int | UnknownSize


def row_size(row: removal_guard.ListedEntry) -> DiskSize:
    if row.size == 0 and row.reason in UNMEASURED_ZERO_REASONS:
        return UnknownSize.NOT_MEASURED
    return row.size


def size_text(size: DiskSize) -> str:
    return size.value if isinstance(size, UnknownSize) else f"{size / 2**30:.2f} GiB"


def total_size_text(sizes: Sequence[DiskSize], contents: str = "") -> str:
    """Add the measured sizes and count the rows without one."""
    measured = [size for size in sizes if not isinstance(size, UnknownSize)]
    if sizes and not measured:
        return "size not measured"
    unmeasured = len(sizes) - len(measured)
    return f"{size_text(sum(measured))}{contents}" + (f", {unmeasured} rows not measured" if unmeasured else "")


@dataclass(frozen=True)
class BuildFolder:
    path: Path
    size: DiskSize


class NoBuildFolder(Enum):
    ABSENT = "none"


@dataclass(frozen=True)
class GoingWorktree:
    """The build folder and the branch that go with the checkout of a finished worktree."""

    build_folder: BuildFolder | NoBuildFolder
    branch: str

    @property
    def line(self) -> str:
        folder = self.build_folder
        text = folder.value if isinstance(folder, NoBuildFolder) else f"{folder.path}\t{size_text(folder.size)}"
        return f"\tbuild folder: {text}\n\tbranch here and on origin: {self.branch}"


@dataclass(frozen=True)
class StayingWorktree:
    """A finished worktree with a reason to keep it at the time of the read."""

    reason: str

    @property
    def line(self) -> str:
        return f"\tstays: {self.reason}"


@dataclass(frozen=True)
class FirstRun:
    """The rows of one kind in one removal list, with their list lines."""

    kind: removal_approval.RemovalKind
    report: Path
    rows: tuple[removal_guard.ListedEntry, ...]
    lines: tuple[str, ...]

    @property
    def digest(self) -> str:
        return removal_approval.list_digest(self.lines)

    @cached_property
    def sizes(self) -> tuple[DiskSize, ...]:
        """The size of each row. The sweep does not measure an idle copy, so the first read measures each copy that exists."""
        copies = self.kind is removal_approval.RemovalKind.IDLE_COPY
        return tuple(build_folder_size(row.path) if copies and row.path.is_dir() else row_size(row) for row in self.rows)

    @cached_property
    def finished_worktrees(self) -> tuple[GoingWorktree | StayingWorktree, ...]:
        """The parts or the keep reason of each row at the time of the first read. That read measures the build folders."""
        if self.kind not in FINISHED_WORKTREE_RULES:
            return ()
        with redirect_stdout(io.StringIO()) as printed:
            hung: set[Path] = set()
            judged = tuple(judge_finished_worktree(row.path, self.kind, hung) for row in self.rows)
        # The check of each row reads the work records again and prints the same line for a record that it cannot read.
        for line in dict.fromkeys(printed.getvalue().splitlines()):
            print(line)
        return judged

    @property
    def total(self) -> str:
        rows = f"{len(self.rows)} rows"
        if self.kind not in FINISHED_WORKTREE_RULES:
            return f"{rows}, {total_size_text(self.sizes)}"
        going = [worktree for worktree in self.finished_worktrees if isinstance(worktree, GoingWorktree)]
        sizes = [worktree.build_folder.size for worktree in going if isinstance(worktree.build_folder, BuildFolder)]
        folders = total_size_text(sizes, " of build folders") if sizes else "no build folders to remove"
        return f"{rows}, {len(going)} go now and {len(self.rows) - len(going)} stay, {folders}"

    def show(self) -> None:
        print(f"{self.kind.value} ({self.kind.words}), first-run list from {self.report}")
        if self.kind is removal_approval.RemovalKind.LEFT_LIST_BASE:
            print(removal_approval.SweepCause.LEFT_LIST_BASE)
        judged = self.finished_worktrees
        for index, (row, size) in enumerate(zip(self.rows, self.sizes, strict=True)):
            print(f"{removal_guard.single_line(str(row.path))}\t{size_text(size)}\t{row.reason}")
            if judged:
                print(judged[index].line)
        print(f"total: {self.total}")
        print(f"first_run_sha256: {self.digest}")

    def show_request(self) -> None:
        """Print the lines for nate and the command that records the yes."""
        kind = self.kind
        if kind is removal_approval.RemovalKind.MAC:
            print(MAC_NEEDS_SUDO)
            return
        print(f"after nate's yes: {SWEEP_COMMAND} approve --words \"<nate's exact words>\" "
              + shlex.quote(f"{kind.value}={self.report}"))
        print("Ask nate for a yes in one text, your last. It holds the next two lines, and those of each other kind:")
        # A yes for the outside kind names one list. Its paths come from a review, so it has no later rows.
        print("A yes covers only the paths of this list." if kind is removal_approval.RemovalKind.OUTSIDE
              else "A yes also covers later rows of this kind.")
        print(f"{kind.words}: {self.total} {removal_approval.list_mark(kind, self.digest)}")


MAC_NEEDS_SUDO = f"nate approves mac at a terminal of the Mac: sudo {SWEEP_COMMAND} approve mac"


def hung_origin(source: Path) -> str:
    """Why a worktree stays after a read of its origin got no answer. Each more read could wait for the full limit."""
    return f"a read of the origin of {source} reached the time limit in this sweep"


def judge_finished_worktree(path: Path, kind: removal_approval.RemovalKind,
                            hung: set[Path]) -> GoingWorktree | StayingWorktree:
    """Find the parts that go with the checkout, or the reason that the worktree stays.

    A repository whose origin reaches the time limit goes into hung.

    A checkout that exists gets the checks that the sweep and finish run before the removal, also of the branch on
    origin. Without the checkout, the sweep continues only an end that it started, with the kind in the marker.
    """
    try:
        record = worktree_records.checkout_record(path)
        gone = StayingWorktree("the checkout is gone, and no started removal of a sweep is open")
        if os.path.lexists(path):
            if record is None:
                return StayingWorktree("the worktree has no record from worktrees.py make")
            row = FinishedWorktree(Path(record.repo), listed_unit_folder(path), path, kind)
            if reason := worktrees.head_branch_change(path, record.branch) or WorktreeEndCheck(row).keep_reason():
                return StayingWorktree(removal_guard.single_line(reason))
            if row.source in hung:
                return StayingWorktree(hung_origin(row.source))
            checked = finished_worktrees.check_finish(
                path, record, timeout=build_folders.repository_git_timeout(),
                accept_equal_changes=kind is removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL)
            if not isinstance(checked, finished_worktrees.CheckedFinish):
                if isinstance(checked, worktrees.OriginTimedOut):
                    hung.add(row.source)
                return StayingWorktree(removal_guard.single_line(checked.reason))
        else:
            if record is None:
                return gone
            try:
                started = WorktreeEnd.read(worktree_end_marker(path)).kind
            except FileNotFoundError:
                return gone
            if started is not kind:
                return StayingWorktree(f"a sweep started its removal as the kind {started.value}")
        output = worktrees.output_folder(record)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, worktree_records.Refused,
            staff.StaffRefused) as error:
        return StayingWorktree(removal_guard.single_line(error))
    if output is not None and (reason := finished_output.unknown_names_keep(output)):
        return StayingWorktree(finished_worktrees.output_next_step(reason, path))
    folder = BuildFolder(output, build_folder_size(output)) if output is not None else NoBuildFolder.ABSENT
    return GoingWorktree(folder, record.branch)


def listed_unit_folder(path: Path) -> Path:
    """Find the unit folder that lists the worktree. After a unit gets a new name, it can be a different folder."""
    snapshot = staff.snapshot()
    units = {row.name for row in snapshot.rows if row.kind == "unit"}
    for folder in sorted(path.parent.parent.iterdir()):
        if folder.name in units and finished_worktrees.belongs_to_unit(path, folder, folder.name, snapshot):
            return folder
    raise ValueError("no unit owns the worktree")


def build_folder_size(path: Path) -> DiskSize:
    """Measure the folder. A part that is gone has no size. A part that cannot be read makes the size unknown."""
    errors: list[OSError] = []
    size = directory_blocks(str(path), on_error=errors.append)
    return size if all(isinstance(error, FileNotFoundError) for error in errors) else UnknownSize.NOT_MEASURED


def parse_kind(command: str, argv: list[str]) -> removal_approval.RemovalKind | None:
    kinds = removal_approval.KINDS_BY_NAME
    if len(argv) != 1 or argv[0] not in kinds:
        print(f"usage: sweep.py {command} {{{','.join(kinds)}}}", file=sys.stderr)
        return None
    return kinds[argv[0]]


def first_run(kind: removal_approval.RemovalKind) -> FirstRun | str:
    """Read one kind from the newest full sweep list."""
    if fault := unlisted_kind(kind):
        return fault
    if kind is removal_approval.RemovalKind.OUTSIDE:
        report, missing = newest_tool_report(removal_guard.Tool.OUTSIDE), "no outside sweep removal list exists"
    elif kind in TEMPORARY_KINDS:
        report, missing = newest_tool_report(removal_guard.Tool.TEMPORARY), "no tmp sweep removal list exists"
    else:
        report, missing = newest_report(), "no full sweep removal list is available"
    return missing if report is None else read_first_run(kind, report)


def unlisted_kind(kind: removal_approval.RemovalKind) -> str:
    """Why this machine has no removal list of the kind."""
    if (kind is removal_approval.RemovalKind.MAC) != (sys.platform == "darwin"):
        return f"run {kind.value} on {'the Mac' if kind is removal_approval.RemovalKind.MAC else 'natedev'}"
    return ""


def read_first_run(kind: removal_approval.RemovalKind, report: Path) -> FirstRun | str:
    """Read the rows of one kind from one removal list."""
    try:
        with open_sweep_report(report) as source:
            lines = source.read().decode("utf-8").splitlines()
        rows = [(line, row) for line in lines if line and row_kind(row := removal_guard.ListedEntry.parse(line)) is kind]
    except (OSError, ValueError) as error:
        return f"cannot read the removal list: {removal_guard.single_line(error)}"
    return FirstRun(kind, report, tuple(row for _, row in rows), tuple(line for line, _ in rows))


def first_run_main(argv: list[str]) -> int:
    """Print the paths, sizes, reasons, and totals for one kind in the full sweep list."""
    if (kind := parse_kind("first-run", argv)) is None:
        return 2
    if isinstance(listed := first_run(kind), str):
        print(f"first-run: {listed}", file=sys.stderr)
        return 1
    _ = show_proof_state(kind)
    listed.show()
    listed.show_request()
    return 0


def proof_state(kind: removal_approval.RemovalKind) -> tuple[str, bool]:
    """Return the proof record path and whether the record proves the kind."""
    if rule := proof_rules().get(kind):
        return str(rule.path()), rule.proved()
    if kind is removal_approval.RemovalKind.MAC:
        return str(mac_sweep_proof_path()), mac_sweep_proved()
    if kind in TEMPORARY_KINDS:
        return "none: no removal exists for this kind yet", False
    return "none", False


def show_proof_state(kind: removal_approval.RemovalKind) -> bool:
    record, proved = proof_state(kind)
    print(f"proof record: {record} ({'proved' if proved else 'missing'})")
    return proved


def approve_main(argv: list[str]) -> int:
    """Record nate's approval: from the typed words, or as root at a terminal (sudo sweep.py approve <kind>)."""
    if any(argument.partition("=")[0] == "--words" for argument in argv):
        return approve_words_main(argv)
    if (kind := parse_kind("approve", argv)) is None:
        return 2
    if os.geteuid() != 0 or not (user := os.environ.get("SUDO_USER")):
        print("approve: run it with sudo at a terminal", file=sys.stderr)
        return 1
    if not sys.stdin.isatty():
        print("approve: nate types the answer at a terminal", file=sys.stderr)
        return 1
    # The removal lists and the proof records are in the home folder of the user who ran sudo.
    os.environ["HOME"] = pwd.getpwnam(user).pw_dir
    if isinstance(listed := first_run(kind), str):
        print(f"approve: {listed}", file=sys.stderr)
        return 1
    print(f"rule: {kind.value} removes {kind.words}; it removes only rows of the reasons in this list")
    if not show_proof_state(kind):
        print(f"approve: {kind.value} has no valid proof record", file=sys.stderr)
        return 1
    listed.show()
    if input(f"Type yes to approve {kind.value}: ").strip() != "yes":
        print(f"{kind.value} not approved")
        return 1
    if not (words := input("Your words: ").strip()):
        print(f"{kind.value} not approved: no words")
        return 1
    path = removal_approval.write_record(kind, words, listed.digest, listed.report)
    print(f"{kind.value} approved: {path}")
    return 0


class WordsArguments(argparse.Namespace):
    words: str = ""
    session: str = ""
    lists: list[str] = []


def approve_words_main(argv: list[str]) -> int:
    """Record the yes that nate typed in a producer's tab for each named list. It runs as the user."""
    from scripts.production import removal_yes
    from scripts.review_links.public_yes import YesRefused

    parser = argparse.ArgumentParser(prog="sweep.py approve", allow_abbrev=False)
    _ = parser.add_argument("--words", required=True, help="nate's exact words")
    _ = parser.add_argument("--session", default="", help="the session where nate typed them; the caller by default")
    _ = parser.add_argument("lists", nargs="+", metavar="KIND=LIST", help="a kind and the list path that first-run printed")
    arguments = parser.parse_args(argv, namespace=WordsArguments())
    if os.geteuid() == 0:
        print("approve: run --words without sudo", file=sys.stderr)
        return 1
    kinds = removal_approval.KINDS_BY_NAME
    wanted: dict[removal_approval.RemovalKind, str] = {}
    for item in arguments.lists:
        name, _, listing = item.partition("=")
        if name not in kinds or not listing or kinds[name] in wanted:
            parser.error(f"{item!r}: give each kind one time as KIND=LIST, with KIND one of {', '.join(kinds)}")
        wanted[kinds[name]] = listing
    shown: list[removal_yes.ShownList] = []
    faults: list[str] = []
    for kind, listing in wanted.items():
        listed = named_first_run(kind, Path(listing).expanduser())
        if isinstance(listed, str):
            faults.append(f"{kind.value}: {listed}")
        elif not show_proof_state(kind):
            faults.append(f"{kind.value} has no valid proof record")
        else:
            shown.append(removal_yes.ShownList(kind, str(listed.report), listed.lines))
    if not faults:
        try:
            for item, path in zip(shown, removal_yes.approve(arguments.session or staff.caller_identity(),
                                                             arguments.words, shown), strict=True):
                print(f"{item.kind.value} approved: {path}")
            return 0
        except (YesRefused, staff.StaffRefused, OSError, RuntimeError, ValueError,
                subprocess.SubprocessError) as error:
            faults.append(removal_guard.single_line(error))
    for fault in faults:
        print(f"approve: {fault}", file=sys.stderr)
    print("approve: no kind is approved", file=sys.stderr)
    return 1


def named_first_run(kind: removal_approval.RemovalKind, report: Path) -> FirstRun | str:
    """Read one kind from the list that nate saw. A newer list does not replace it."""
    if kind is removal_approval.RemovalKind.MAC:
        return MAC_NEEDS_SUDO
    if fault := unlisted_kind(kind):
        return fault
    if fault := removal_proof.list_path_fault(report):
        return fault
    listed = read_first_run(kind, report)
    return listed if isinstance(listed, str) or listed.rows else f"{report} has no row of this kind"


def stop_main(argv: list[str]) -> int:
    """Switch off each named kind of this machine until a newer approval."""
    kinds = removal_approval.KINDS_BY_NAME
    if not argv or any(name not in kinds for name in argv):
        print(f"usage: sweep.py stop {{{','.join(kinds)}}} ...", file=sys.stderr)
        return 2
    for name in argv:
        # Only natedev lists the outside kind, but each machine can stop it.
        if name != removal_approval.RemovalKind.OUTSIDE.value and (fault := unlisted_kind(kinds[name])):
            print(f"stop: {fault}\nstop: no kind is stopped", file=sys.stderr)
            return 1
    for name in argv:
        print(f"{name} stopped: {removal_approval.write_stop(kinds[name])}; {removal_approval.starts_again(kinds[name])}")
    return 0


def hand_check_main(argv: list[str]) -> int:
    """Run the sweep's checks on one typed path under the build root. Remove nothing."""
    if len(argv) != 1 or not argv[0].startswith("/"):
        print("usage: sweep.py hand-check <absolute path>", file=sys.stderr)
        return 2
    path = Path(argv[0])
    if os.path.realpath(path) != str(path):
        print(f"keep {path}: the path is not its real path")
        return 1
    if target_leftovers.names_part(path):
        return hand_check_part(path)
    if reason := finished_output.hand_removal_use(path):
        print(f"keep {path}: {reason}")
        list_leftovers(path)
        return 1
    print(f"may remove {path}: no sweep check keeps it")
    return 0


def hand_check_part(path: Path) -> int:
    """Check one typed target folder part. A part goes only when no later build reads it."""
    part = finished_output.output_folder_use(path) or target_leftovers.typed_leftover(path, unused_cutoff(time.time()))
    if isinstance(part, str):
        print(f"keep {path}: {part}")
        return 1
    print(f"may remove {path}: {part.kind.value}, {gib(part.size)}")
    return 0


def list_leftovers(target: Path) -> None:
    """Print the parts of a kept target folder that no later build reads, for the owner to confirm."""
    parts = target_leftovers.leftovers(target, unused_cutoff(time.time()))
    if isinstance(parts, str):
        print(f"no parts listed: {parts}")
        return
    for part in parts:
        print(f"part {part.path}: {part.kind.value}, {gib(part.size)}")
    if parts:
        print(f"parts: {len(parts)}, {gib(sum(part.size for part in parts))}; check each part with hand-check")


def rebuilds_main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "--days" or not argv[1].isdigit() or int(argv[1]) <= 0:
        print("usage: sweep.py rebuilds --days N (N must be a positive integer)", file=sys.stderr)
        return 2
    days = int(argv[1])
    lint_settings = conf.read("lint")
    cold_crates = lint_settings.whole("sweep_cold_crates")
    until = time.time()
    since = until - days * DAY_SECONDS
    root = store.root()
    try:
        evidence = read_rebuild_evidence(root)
        steps = evidence.steps
        # Include a removal before the window if it followed the cold step's previous step.
        previous: dict[str, RebuildStep] = {}
        journal_since = since
        for step in steps:
            prior = previous.get(step.workspace)
            if since <= step.started_at < until and step.crates_compiled >= cold_crates and prior is not None:
                journal_since = min(journal_since, prior.ended_at)
            previous[step.workspace] = step
        events = merge_sweep_removals(read_sweep_journal(journal_since, lint_settings=lint_settings), evidence.trims, read_sweep_removals())
        cold = _rebuild_causes(steps, events, since, until, cold_crates)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"lint sweep: cannot read rebuild evidence: {error}", file=sys.stderr)
        return 2
    totals: dict[tuple[str, RebuildCause], float] = {}
    roots = scratch_roots()
    for rebuild in cold:
        key = (clone_kind(rebuild.step.workspace, roots), rebuild.cause)
        totals[key] = totals.get(key, 0.0) + rebuild.step.compile_seconds / 3600
    print(f"Cold rebuild compile-hours over {days} days ({len(cold)} steps with crates_compiled >= {cold_crates})")
    print("Clone kind | " + " | ".join(REBUILD_CAUSES) + " | total")
    print("--- | " + " | ".join("---:" for _ in range(5)))
    for kind in CLONE_KINDS:
        hours = [totals.get((kind, cause), 0.0) for cause in REBUILD_CAUSES]
        print(kind + " | " + " | ".join(f"{value:.2f}" for value in (*hours, sum(hours))))
    hours = [sum(value for (_, recorded), value in totals.items() if recorded == cause)
             for cause in REBUILD_CAUSES]
    print("Total | " + " | ".join(f"{value:.2f}" for value in (*hours, sum(hours))))
    print("Per day | " + " | ".join(f"{value / days:.2f}" for value in (*hours, sum(hours))))
    print("Hours use cargo finished_s, or step duration_s when absent. The latest matching removal")
    print("between the previous step's end and the cold step's start sets the cause; none means no matching evidence.")
    return 0


RETIRED_BUILD_KIND = removal_approval.RemovalKind.RETIRED_UNIT_BUILD
RETIRED_BUILD_RULE = removal_proof.RemovalProof(
    RETIRED_BUILD_KIND.value, f"{RETIRED_BUILD_KIND.value}-removal-proof.json", frozenset({finished_output.RETIRED_BUILD_REASON}))


FINISHED_WORKTREE_RULE = removal_proof.RemovalProof(
    "finished-worktree", "finished-worktree-removal-proof.json", frozenset({FINISHED_WORKTREE_REASON}))
FINISHED_WORKTREE_EQUAL_RULE = removal_proof.RemovalProof(
    "finished-worktree-equal", "finished-worktree-equal-removal-proof.json", frozenset({FINISHED_WORKTREE_EQUAL_REASON}))
FINISHED_WORKTREE_RULES = {
    removal_approval.RemovalKind.FINISHED_WORKTREE: FINISHED_WORKTREE_RULE,
    removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL: FINISHED_WORKTREE_EQUAL_RULE,
}


@dataclass(frozen=True)
class FinishedWorktree:
    """A finished worktree of a unit, with what the check before its removal needs."""

    source: Path
    unit_folder: Path
    path: Path
    kind: removal_approval.RemovalKind = removal_approval.RemovalKind.FINISHED_WORKTREE

    @property
    def reason(self) -> str:
        reason, = FINISHED_WORKTREE_RULES[self.kind].reasons
        return reason


def finished_worktree_kind(row: finished_worktrees.FinishedWorktree) -> removal_approval.RemovalKind:
    kinds = removal_approval.RemovalKind
    return kinds.FINISHED_WORKTREE_EQUAL if row.in_other_commits else kinds.FINISHED_WORKTREE


def rescue_directory() -> Path:
    return Path.home() / removal_guard.LIST_DIRECTORY / "sweep-rescues"


@dataclass(frozen=True)
class RescueNotice:
    folder: str
    unit: str
    repository: str
    ref: str
    commit: str
    titles: str
    # The address that accepted the message about this commit.
    sent_to: str = ""

    @property
    def branch(self) -> str:
        return f"{self.unit}-{Path(self.folder).name}"

    @property
    def record(self) -> Path:
        key = hashlib.sha256(os.fsencode(self.repository) + b"\0" + os.fsencode(self.ref)).hexdigest()
        return rescue_directory() / (key + ".json")

    def message(self) -> str:
        command = shlex.join(["git", "-C", self.repository, "branch", self.branch, self.ref])
        return "\n".join([f"{self.folder} (unit {self.unit})", self.titles,
                          f"Saved in {self.repository} as {self.ref}. This command makes a branch:", command])

    def save(self) -> None:
        repo = Path(self.repository)
        if not self.record.exists():
            write_text_atomic(self.record, json.dumps(asdict(self)), new_file_mode=0o600)
        worktrees.save_discard_tips(repo, self.branch, (self.commit,), "")

    def mark_sent(self, address: str) -> None:
        write_text_atomic(self.record, json.dumps(asdict(replace(self, sent_to=address))), new_file_mode=0o600)


def pending_rescues() -> list[RescueNotice]:
    ready: list[RescueNotice] = []
    for record in sorted(rescue_directory().glob("*.json")):
        try:
            data = cast(dict[str, str], json.loads(record.read_text(encoding="utf-8")))
            notice = RescueNotice(**data)
            repo = Path(notice.repository)
            if (not all(isinstance(value, str) for value in cast(dict[str, object], data).values())
                    or notice.record != record or notice.ref != worktrees.discarded_ref(notice.branch, notice.commit)
                    or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", notice.commit)):
                raise ValueError("invalid rescue record")
            if not worktrees.ref_exists(repo, notice.ref):
                record.unlink()
                continue
            worktrees.check_discard_ref(repo, notice.branch, notice.commit)
            ready.append(notice)
        except (OSError, TypeError, ValueError, subprocess.SubprocessError, worktrees.Refused) as error:
            print(f"lint sweep: cannot verify {record}: {removal_guard.single_line(error)}", file=sys.stderr)
    return ready


@dataclass
class SweepNotices:
    observed: set[Path] = field(default_factory=set)
    failures: dict[Path, finished_output.SweepFailure] = field(default_factory=dict)
    kept_checkouts: dict[Path, finished_worktrees.WorktreeKeepReason] = field(default_factory=dict)
    details: dict[Path, str] = field(default_factory=dict)

    def record_failure(self, path: Path, failure: finished_output.SweepFailure) -> None:
        self.observed.add(path)
        self.failures[path] = failure

    def publish(self) -> None:
        folder = Path.home() / removal_guard.LIST_DIRECTORY / "sweep-keeps"
        rows: list[tuple[Path, str]] = []
        digest = hashlib.sha256()
        told: dict[Path, str] = {}
        for path in sorted(self.observed | self.kept_checkouts.keys()):
            if stop_requested():
                # The notice starts a program and can take seconds; the next sweep judges the folders again.
                print("sweep notices stopped: a stop signal")
                return
            marker = folder / hashlib.sha256(os.fsencode(path)).hexdigest()
            try:
                failure = self.failures.get(path)
                kept = self.kept_checkouts.get(path)
                if failure is None and kept is None:
                    marker.unlink(missing_ok=True)
                    continue
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    pending = build_folders.numbered_copy_record(path)
                    if isinstance(pending, build_folders.NumberedCopyRemovalPending):
                        identity = pending.copy.checkout_identity
                    elif worktree_end_marker(path).exists():
                        # The checkout is removed. The marker of the unfinished end identifies the notice.
                        info = worktree_end_marker(path).stat()
                        identity = build_folders.CopyDirectoryIdentity(info.st_dev, info.st_ino)
                    else:
                        marker.unlink(missing_ok=True)
                        continue
                else:
                    if not stat.S_ISDIR(info.st_mode):
                        marker.unlink(missing_ok=True)
                        continue
                    identity = build_folders.CopyDirectoryIdentity.from_stat(info)
                key = f"sweep-folder:{identity.device}:{identity.inode}:{marker.name}"
                try:
                    previous = marker.read_text(encoding="utf-8")
                except FileNotFoundError:
                    previous = ""
                if kept is not None:
                    stamp = f"{key}:{kept.name}\n"
                    reason = self.details.get(path, kept.value)
                else:
                    assert failure is not None
                    stamp = f"{key}:{failure.kind.name}\n"
                    reason = failure.detail or failure.kind.value
                if previous == "told:" + stamp:
                    continue
                if previous != stamp:
                    write_text_atomic(marker, stamp, new_file_mode=0o600)
                    if kept is None:
                        continue
                told[marker] = "told:" + stamp
                rows.append((path, reason))
                digest.update(json.dumps([str(path), stamp, reason]).encode("ascii"))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"lint sweep: notice failed for {path}: {removal_guard.single_line(error)}", file=sys.stderr)
        if not rows:
            return
        key = "sweep-folders:" + digest.hexdigest()
        try:
            accepted = send_sweep_keep(tuple(rows), key)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"lint sweep: notice failed for {len(rows)} folders: {removal_guard.single_line(error)}", file=sys.stderr)
            return
        if accepted:
            for marker, state in told.items():
                try:
                    write_text_atomic(marker, state, new_file_mode=0o600)
                except OSError as error:
                    print(f"lint sweep: cannot mark {marker}: {error}", file=sys.stderr)


@dataclass(frozen=True)
class NoSweepNotices:
    def record_failure(self, _path: Path, _failure: finished_output.SweepFailure) -> None:
        """Keep no notice data outside a publishing sweep."""


SWEEP_NOTICES: ContextVar[SweepNotices | NoSweepNotices] = ContextVar("SWEEP_NOTICES", default=NoSweepNotices())


def send_sweep_keep(rows: tuple[tuple[Path, str], ...], key: str) -> bool:
    recipient = duty_alert.recipient(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS)
    count = len(rows)
    title = "1 build folder needs" if count == 1 else f"{count} build folders need"
    lines = [f"{removal_guard.single_line(str(path))}: {removal_guard.single_line(reason)}" for path, reason in rows]
    result = send_sweep_notice(recipient, f"{title} a person before removal:", lines, key)
    if result.returncode not in (0, 1):
        print(f"lint sweep: notice failed for {count} folders: {failure_detail(result)}", file=sys.stderr)
        return False
    return True


def saved_commit_recipient(unit: str) -> duty_alert.Recipient:
    """Find the live producer of a retired unit, or the holder of the kept-branches duty."""
    from scripts.production import producer_map

    return producer_map.kept_branch_recipient(retired_units.parent_of(unit), staff.snapshot())


def send_saved_commits(recipient: duty_alert.Recipient, notices: Sequence[RescueNotice]) -> None:
    """Send one message about all saved commits of one producer. Raise if the sender does not accept it."""
    count = len({notice.folder for notice in notices})
    folders = "1 build folder has" if count == 1 else f"{count} build folders have"
    header = (f"{folders} commits that are not on main. The sweep saved the commits in Git before it removes each folder. "
              + "Use or drop each saved copy.")
    digest = hashlib.sha256(json.dumps([asdict(notice) for notice in notices]).encode("ascii")).hexdigest()
    try:
        result = send_sweep_notice(recipient, header, [notice.message() for notice in notices], "sweep-saved:" + digest)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"the sender did not end in {error.timeout:g} seconds") from error
    # The sender delivers a queued message later. A Python error also gives exit 1, so the output must confirm the queue.
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    queued = isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome == "queued"
    if result.returncode and not queued:
        raise ValueError(failure_detail(result))


def send_sweep_notice(recipient: duty_alert.Recipient, text: str, lines: Sequence[str],
                      key: str) -> subprocess.CompletedProcess[str]:
    """Send one notice. Save the full list in a file if the notice is too long for one argument."""
    header = recipient.message(text)
    count = len(lines)
    message = "\n".join([header, *lines])
    # Linux limits one argument, including the final null byte, to 32 pages.
    limit = 32 * os.sysconf("SC_PAGE_SIZE") - 1 if sys.platform == "linux" else 131071
    if len(os.fsencode(message)) > limit:
        report = Path.home() / removal_guard.LIST_DIRECTORY / "sweep-keeps" / (key.split(":")[-1] + ".txt")
        write_bytes_atomic(report, os.fsencode(message + "\n"), mode=0o600)
        used = len(os.fsencode(header))
        for index, line in enumerate(lines):
            tail = f"and {count - index} more: {report}"
            used += 1 + len(os.fsencode(line))
            if used + 1 + len(os.fsencode(tail)) > limit:
                message = "\n".join([header, *lines[:index], tail])
                break
    return subprocess.run(session_send.send_argv("--to", recipient.address, "--from", "sweep", "--text", message,
                                                "--key", key, "--once-per-key", urgent=False),
                          capture_output=True, text=True, check=False, timeout=send_budget.seconds())


def merged_worktrees(scope: finished_output.MergedWorktreeSweep) -> tuple[Path, ...]:
    """Give the linked worktrees of the merged branches. A branch without one gets a line and no judgment."""
    trees = [tree for tree in worktrees.linked_trees(scope.checkout) if tree.branch in scope.branches]
    for branch in sorted(scope.branches.difference(tree.branch for tree in trees)):
        print(f"lint sweep: no worktree has the merged branch {branch!r}; the timer sweep covers all folders")
    return tuple(tree.path for tree in trees)


def finished_worktree_rows(plan: removal_guard.RemovalList | removal_guard.ListMode, *,
                           scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS) -> list[FinishedWorktree]:
    """List the finished worktrees of each unit under the worktree root. Each worktree that gets no judgment has a line."""
    root = copy_record.worktree_root()
    if not removal_guard.is_real_directory(root):
        return []
    try:
        snapshot = staff.snapshot()
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"kept every finished worktree: {removal_guard.single_line(error)}")
        return []
    units = {row.name for row in snapshot.rows if row.kind == "unit"}
    unfinished = finished_worktrees.open_work(snapshot)
    rows: list[FinishedWorktree] = []
    notices = SWEEP_NOTICES.get()
    paths = merged_worktrees(scope) if isinstance(scope, finished_output.MergedWorktreeSweep) else None
    if isinstance(scope, finished_output.AllSweepFolders):
        repositories = sorted(root.iterdir())
    else:
        repositories = [root / scope.word]
    for repository in repositories:
        if repository.name.startswith(".") or not removal_guard.is_real_directory(repository):
            continue
        if isinstance(scope, finished_output.AllSweepFolders):
            try:
                source = worktree_records.main_checkout_for_word(repository.name)
            except (OSError, ValueError) as error:
                print(f"kept {str(repository)!r}: {removal_guard.single_line(error)}")
                continue
        else:
            source = scope.checkout
        for unit_folder in sorted(repository.iterdir()):
            if not removal_guard.is_real_directory(unit_folder):
                continue
            if unit_folder.name not in units:
                # A sweep after a merge judges only the worktrees of the merged branches.
                if paths is None or any(path.is_relative_to(unit_folder) for path in paths):
                    try:
                        reason = ("no staff unit has this name, so only a worktree that a different unit claims gets a check"
                                  if any(unit_folder.iterdir()) else "")
                    except OSError as error:
                        reason = removal_guard.single_line(error)
                    if reason:
                        print(f"kept {str(unit_folder)!r}: {reason}")
                continue
            try:
                assessed = finished_worktrees.assess_unit_worktrees(
                    source, unit_folder, unit_folder.name, snapshot, paths=paths, keep_unfinished_work=unfinished)
            except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused) as error:
                print(f"kept the worktrees of {unit_folder}: {removal_guard.single_line(error)}")
                continue
            for assessment in assessed:
                path = assessment.path
                if isinstance(assessment, finished_worktrees.SkippedWorktree):
                    print(f"kept {str(path)!r}: {assessment.reason}")
                    continue
                if isinstance(notices, SweepNotices):
                    notices.observed.add(path)
                    if (isinstance(assessment, finished_worktrees.KeptWorktree)
                            and assessment.reason is finished_worktrees.WorktreeKeepReason.DIRTY):
                        notices.kept_checkouts[path] = assessment.reason
                if isinstance(assessment, finished_worktrees.KeptWorktree):
                    print(f"kept {path}: {assessment.reason.value}")
                    continue
                if copy := finished_worktrees.worktree_lint_copy_keep(path):
                    print(f"kept {path}: {copy}")
                    continue
                row = FinishedWorktree(source, unit_folder, path, finished_worktree_kind(assessment))
                rows.append(row)
                print(f"kept for a manual removal list: {path} (sweep, {row.reason})")
                if isinstance(plan, removal_guard.RemovalList):
                    _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, 0, row.reason)
    return rows


def worktree_end_marker(path: Path) -> Path:
    """The file that shows a started end of a finished worktree. It holds the path of the checkout and the removal kind."""
    return cargo_output.sweep_state_dir() / "worktree-ends" / worktree_records.record_file(path).name


@dataclass(frozen=True)
class WorktreeEnd:
    """A started end of a finished worktree, as its marker names it."""

    path: Path
    kind_name: str

    @classmethod
    def read(cls, marker: Path) -> WorktreeEnd:
        name, _, kind_name = marker.read_text(encoding="utf-8").partition("\n")
        return cls(Path(name), kind_name or removal_approval.RemovalKind.FINISHED_WORKTREE.value)

    @property
    def kind(self) -> removal_approval.RemovalKind:
        kind = removal_approval.RemovalKind(self.kind_name)
        if kind not in FINISHED_WORKTREE_RULES:
            raise ValueError(f"unexpected removal kind {kind.value}")
        return kind


def registered_worktree(source: Path, path: Path) -> bool:
    """Tell if the path is a checkout that the repository registers. The rest of a broken removal is not.

    A failed read raises OSError, because it does not prove a broken removal. An absent repository is such a read.
    """
    try:
        common = git_files.at(source).common_dir
        try:
            if git_files.at(path).common_dir != common:
                return False
        except (git_files.NotACheckout, git_files.MissingReferencedGitDirectory):
            return False
        return any(tree.path == path for tree in worktrees.linked_trees(source))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, worktree_records.Refused) as error:
        raise OSError(f"cannot tell if Git registers the checkout: {removal_guard.single_line(error)}") from error


def unfinished_worktree_ends(plan: removal_guard.RemovalList | removal_guard.ListMode, *,
                             scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS) -> list[FinishedWorktree]:
    """List each worktree whose checkout a sweep removed and whose build folder or branches are still there."""
    rows: list[FinishedWorktree] = []
    listing = isinstance(plan, removal_guard.RemovalList)
    notices = SWEEP_NOTICES.get()

    def failed(path: Path, reason: str) -> None:
        notices.record_failure(path, finished_output.SweepFailure(
            finished_output.SweepFailureKind.INCOMPLETE_REMOVAL, reason))

    for marker in sorted((cargo_output.sweep_state_dir() / "worktree-ends").glob("*.json")):
        path = None
        try:
            end = WorktreeEnd.read(marker)
            path = end.path
            kind = end.kind
            record = worktree_records.read_record(worktree_records.record_file(path))
        except FileNotFoundError:
            # The end deletes the record last, so no part is left.
            if listing:
                marker.unlink(missing_ok=True)
            continue
        except (OSError, ValueError, KeyError, TypeError, worktree_records.Refused) as error:
            reason = f"cannot read the worktree end of {marker}: {removal_guard.single_line(error)}"
            print(reason)
            if path is not None:
                failed(path, reason)
            continue
        source = Path(record.repo)
        if isinstance(scope, finished_output.RepositorySweep) and source.resolve() != scope.checkout:
            continue
        if os.path.lexists(path):
            reason = "Git removed only a part of the checkout; remove the rest by hand"
            try:
                registered = registered_worktree(source, path)
            except OSError as error:
                registered, reason = False, str(error)
            if registered:
                # The end did not remove this checkout. A later removal by hand must not end its branches.
                if listing:
                    marker.unlink(missing_ok=True)
            else:
                print(f"kept {path}: {reason}")
                failed(path, reason)
            continue
        row = FinishedWorktree(source, path.parent, path, kind)
        rows.append(row)
        print(f"kept for a manual removal list: {path} (sweep, {row.reason}, the checkout is removed)")
        if isinstance(plan, removal_guard.RemovalList):
            _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, 0, row.reason)
    return rows


@dataclass
class WorktreeEndCheck:
    """The sweep steps that finish runs inside its locks. The size is measured only when the removal is near."""

    row: FinishedWorktree
    size: int = 0
    unrecorded: bool = False

    def before_lock(self) -> str:
        """Measure the checkout, then check it. The measurement can take long, so it comes first."""
        self.size = directory_blocks(str(self.row.path))
        return self.keep_reason()

    def keep_reason(self) -> str:
        """Check that the worktree is still finished and of the same removal kind, with a complete staff record."""
        row = self.row
        if not build_folders.publication_names((row.path,)):
            raise ValueError("the worktree is outside the publication roots")
        snapshot = staff.authority_snapshot()
        if snapshot.completeness is staff.StaffCompleteness.INCOMPLETE:
            raise ValueError("the staff authority snapshot is incomplete")
        work = finished_worktrees.open_work(snapshot)
        assessed = finished_worktrees.assess_unit_worktrees(
            row.source, row.unit_folder, row.unit_folder.name, snapshot, paths=(row.path,),
            keep_unfinished_work=work)
        still = next((found for found in assessed if isinstance(found, finished_worktrees.FinishedWorktree)
                      and found.path == row.path), None)
        if still is None:
            reason = finished_worktrees.open_work_keep_reason(row.path, row.unit_folder.name, work)
            detail = f" ({reason.value})" if reason is not None else ""
            return f"it is no longer a finished worktree{detail}"
        if (kind := finished_worktree_kind(still)) is not row.kind:
            return f"it is now of the kind {kind.value}"
        return ""

    def under_lock(self) -> staff.StaffSnapshot | str:
        """Check the open work, the lint copies and HEAD again, then save the start of the end."""
        current = staff.authority_snapshot()
        reason = finished_worktrees.open_work_keep_reason(
            self.row.path, self.row.unit_folder.name, finished_worktrees.open_work(current))
        if reason is not None:
            return reason.value
        if copy := finished_worktrees.worktree_lint_copy_keep(self.row.path):
            return copy
        record = worktree_records.read_record(worktree_records.record_file(self.row.path))
        if change := worktrees.head_branch_change(self.row.path, record.branch):
            return change
        write_text_atomic(worktree_end_marker(self.row.path), f"{self.row.path}\n{self.row.kind.value}",
                          new_file_mode=0o600)
        return current

    def removed(self) -> None:
        """Write the build-log row at once, so a stop after the removal does not lose it."""
        path = str(self.row.path)
        print(f"removed worktree {path!r}")
        self.unrecorded = not record_sweep_removal(path, "finished worktree", self.size, "whole", time.time())


def remove_finished_worktree(row: FinishedWorktree, hung: set[Path] | None = None) -> int:
    """End a finished worktree: its checkout, its build folder, its local branch and its branch on origin.

    A repository whose origin reaches the time limit goes into hung.
    """
    if not FINISHED_WORKTREE_RULES[row.kind].proved():
        print(f"kept {str(row.path)!r}: finished worktrees wait for the {row.kind.value} proof record")
        return 0
    present = os.path.lexists(row.path)
    check = WorktreeEndCheck(row)
    status = 0
    try:
        # finish reads origin before it takes a lock. A worktree in use again stops here, without that read.
        reason = check.keep_reason() if present else ""
        result = (worktrees.Kept(row.path, reason) if reason
                  else finished_worktrees.finish(
                      row.path, recheck=check,
                      accept_equal_changes=row.kind is removal_approval.RemovalKind.FINISHED_WORKTREE_EQUAL))
    except worktrees.WorktreeMoveLockHeld as error:
        result = worktrees.Kept(row.path, removal_guard.single_line(error))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, worktree_records.Refused,
            staff.StaffUnreadable, staff.StaffRefused) as error:
        result = worktrees.Kept(row.path, removal_guard.single_line(error))
        status = 1
    gone = not os.path.lexists(row.path)
    if check.unrecorded:
        status = 1
    notices = SWEEP_NOTICES.get()
    if isinstance(notices, SweepNotices):
        notices.observed.add(row.path)
    if isinstance(result, worktrees.Ended):
        worktree_end_marker(row.path).unlink(missing_ok=True)
        print(f"removed branch {result.branch!r} here and on origin")
        return status
    if isinstance(result, finished_worktrees.RemovedOutput):
        return status
    print(f"kept {str(result.path)!r}: {removal_guard.single_line(result.reason)}")
    if hung is not None and isinstance(result, worktrees.OriginTimedOut):
        hung.add(row.source)
    try:
        registered = not gone and registered_worktree(row.source, row.path)
    except OSError as error:
        registered = False
        print(f"kept {str(row.path)!r}: {error}")
        notices.record_failure(row.path, finished_output.SweepFailure(
            finished_output.SweepFailureKind.INCOMPLETE_REMOVAL, str(error)))
    if registered:
        worktree_end_marker(row.path).unlink(missing_ok=True)
    failed = isinstance(result, finished_worktrees.CheckoutRemovalFailed)
    if (gone or isinstance(result, (worktrees.NotOnMain, worktrees.CleanupTipsUnread))
            or failed and not worktree_locked(row.path)):
        notices.record_failure(row.path, finished_output.SweepFailure(
            finished_output.SweepFailureKind.INCOMPLETE_REMOVAL, result.reason))
    return 1 if gone or failed else status


def end_finished_worktrees(plan: removal_guard.RemovalList | removal_guard.ListMode, scope: finished_output.SweepScope,
                           steps: StepTimes, *, removing: bool) -> int:
    """List the finished worktrees and end each one, with the approval of its kind.

    A sweep after a merge leaves an end that an earlier sweep did not complete to the timer sweep.
    """
    status = 0
    with steps.step("worktrees"):
        unfinished = ([] if isinstance(scope, finished_output.MergedWorktreeSweep)
                      else unfinished_worktree_ends(plan, scope=scope))
        rows = [*unfinished, *finished_worktree_rows(plan, scope=scope)]
        if not rows or not removing or not isinstance(plan, removal_guard.RemovalList):
            return status
        approved: list[FinishedWorktree] = []
        for kind in FINISHED_WORKTREE_RULES:
            listed = [row for row in rows if row.kind is kind]
            if listed and (fault := removal_approval.approval_fault(kind)):
                print(f"finished worktree sweep: report only. {fault}.")
                continue
            approved.extend(listed)
        if not approved:
            return status
        _ = plan.publish()
        hung: set[Path] = set()
        stopped: set[removal_approval.RemovalKind] = set()
        for row in approved:
            if stop_requested():
                break
            if row.kind in stopped:
                continue
            # A stop can end the approval of one kind while the sweep runs. The rows of the other kind continue.
            if fault := removal_approval.approval_fault(row.kind):
                print(f"finished worktree sweep: report only. {fault}.")
                stopped.add(row.kind)
                continue
            if row.source in hung:
                print(f"kept {str(row.path)!r}: {hung_origin(row.source)}")
                continue
            status |= remove_finished_worktree(row, hung)
    return status


def remove_session_rows(rows: session_sweep.SessionRows, cutoff: float) -> int:
    """Remove each listed ended session folder and old clone target, and record each removal."""
    from scripts.lint import session_sweep

    status = 0
    for folder in rows.folders:
        if session_removal_stops():
            return status
        status |= _record_session_removal(folder, "ended session folder",
                                          lambda: session_sweep.remove_ended_folder(folder, cutoff))
    for row in rows.targets:
        if session_removal_stops():
            return status
        status |= _record_session_removal(row.path, "session clone target",
                                          lambda: session_sweep.remove_old_target(row, cutoff))
    return status


def session_removal_stops() -> bool:
    """Read the approval before each row, because a person can stop the kind during the sweep."""
    if fault := removal_approval.approval_fault(removal_approval.RemovalKind.SESSION):
        print(f"session sweep: report only. {fault}.")
    return bool(fault)


def _record_session_removal(path: Path, cause: Literal["ended session folder", "session clone target"],
                            remove: Callable[[], session_sweep.Removed | str]) -> int:
    try:
        result = remove()
    except (OSError, ValueError, removal_guard.Refused, conf.Unusable) as error:
        result = removal_guard.single_line(error)
    if isinstance(result, str):
        print(f"kept {str(path)!r}: {result}")
        return 0
    print(f"removed {cause} {str(path)!r}")
    return 0 if record_sweep_removal(str(path), cause, result.size, "whole", time.time()) else 1


def worktree_locked(path: Path) -> bool:
    """Check if Git has a lock record for this worktree."""
    try:
        return (git_files.at(path).git_dir / "locked").exists()
    except (OSError, ValueError):
        return False


UNUSED_FOLDER_SWEEP_LOCK = "unused-folders.lock"
MAC_SWEEP_PROOF = "mac-sandbox-proof.commit"


def mac_sweep_proof_path() -> Path:
    return cargo_output.sweep_state_dir() / MAC_SWEEP_PROOF


def mac_sweep_proved() -> bool:
    try:
        path = mac_sweep_proof_path()
        if not path.is_file():
            return False
        with path.open("rb") as record:
            commit = record.read(42)
    except OSError:
        return False
    return re.fullmatch(rb"[0-9a-f]{40}\n", commit) is not None


def take_unused_folder_lock(lock: io.TextIOWrapper, scope: finished_output.SweepScope,
                            lint_settings: conf.ConfigRead) -> bool:
    """Take the unused-folder sweep lock, and say whether this sweep holds it.

    A merge to main starts a sweep of the merged worktrees. A retirement starts a sweep of one repository.
    Such a sweep can hold the lock when the timer starts the whole-disk sweep. The whole-disk sweep
    waits for the lock, so that the other repositories keep their slot. The wait must leave the timer
    run inside its 20-minute limit. The other sweeps do not wait: the next whole-disk sweep covers their folders.
    """
    def try_lock() -> bool:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    if try_lock():
        return True
    if not isinstance(scope, finished_output.AllSweepFolders):
        return False
    wait = lint_settings.whole("disk_cleanup.lock_wait_seconds")
    retry = lint_settings.whole("disk_cleanup.lock_retry_seconds")
    if not wait:
        return False
    deadline = time.monotonic() + wait
    print("lint sweep: another unused-folder sweep runs; this sweep waits for it")
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(retry, remaining))
        if try_lock():
            return True
    return False


def build_hold_stops_sweep() -> bool:
    """Say in one line that a build hold is in force, and that this sweep does not start.

    Save no request for the sweep. The timer starts a sweep of all managed repositories each two hours,
    so the first timer sweep after the hold covers each sweep that did not start.
    """
    from scripts.build_hold import build_hold

    state = build_hold.read_holders(build_hold.holder_directory())
    if isinstance(state, build_hold.NoHolders):
        return False
    names = ", ".join(holder.name for holder in state.holders)
    print(f"lint sweep: a build hold is in force ({names}); this sweep does not start, "
          + "and the next timer sweep covers all repositories")
    return True


def sweep_unused_folders(dry_run: bool, *, now: float, lint_settings: conf.ConfigRead,
                         scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS,
                         judge_all: bool = False) -> int:
    """List expired build folders, finished worktree output and finished worktrees for review.

    Output is finished at once when its worktree is removed. For numbered copies, check the use stamp and target times.
    With removal.mode=remove, remove free finished output, finished worktrees, and idle numbered copies.
    With judge_all, judge the parts of each output, also of one with no change since its last judgment.
    A sweep after a merge ends only the finished worktrees of the merged branches. It judges no build folder.
    A sweep does not start in a build hold. A hold that starts after the first folder read does not stop it.
    """
    from scripts.lint import tmp_sweep

    if sys.platform == "darwin" and not dry_run and not mac_sweep_proved():
        print("lint sweep: report only. The macOS sandbox-exec proof is missing or invalid.")
        dry_run = True
    if sys.platform == "darwin" and not dry_run and (fault := removal_approval.approval_fault(
            removal_approval.RemovalKind.MAC)):
        print(f"lint sweep: report only. {fault}.")
        dry_run = True
    with ExitStack() as held:
        if not dry_run:
            if build_hold_stops_sweep():
                return 0
            lock_path = tmp_sweep.state_dir() / UNUSED_FOLDER_SWEEP_LOCK
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock = held.enter_context(lock_path.open("a"))
            if not take_unused_folder_lock(lock, scope, lint_settings):
                # Two sweeps never judge the same folders at one time; the second stops before its first check.
                later = ("; the next timer sweep ends the merged worktrees"
                         if isinstance(scope, finished_output.MergedWorktreeSweep) else "")
                print(f"lint sweep: another unused-folder sweep runs; this sweep stops{later}")
                return 0
            # A hold can start while this sweep waits for the lock.
            if build_hold_stops_sweep():
                return 0
        notices = SweepNotices()
        token = SWEEP_NOTICES.set(NoSweepNotices() if dry_run else notices)
        # Each line reaches the journal when it is printed, so the journal time of a line is its real time.
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(line_buffering=True)
        try:
            with stop_on_signal():
                status = assess_unused_folders(dry_run, now, scope, notices, judge_all=judge_all)
                if not dry_run:
                    notices.publish()
                    if removal_approval.needs_yes_report():
                        from scripts.production import removal_yes

                        removal_yes.report_broken()
            return status
        finally:
            SWEEP_NOTICES.reset(token)


class RetiredBuildStep(Enum):
    OUTPUT = "worktree output"
    COPY = "numbered copy"
    PAIR = "unused lock and lease"
    UNIT = "empty unit folder"


def require_retired_name(unit: Path) -> None:
    current = retired_units.free_names()
    if unit.name.casefold() not in current.names:
        raise ValueError("; ".join(current.problems) or f"{unit.name} is no longer free")


def check_retired_metadata(path: Path) -> None:
    """Accept only an empty old lock or a marked lock and a matching build lease."""
    with build_folder_lock.folder_parent(path, build_folders.build_root(), create=False) as directory:
        try:
            _ = os.stat(build_folders.copy_keep_file(path).name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("the folder has a keep file")
        lock = path.name + ".lock"
        try:
            info = os.stat(lock, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (info.st_size and not build_folder_lock.is_marked_lock(lock, directory, info))):
                raise ValueError(f"{lock} is not a build folder lock")
    try:
        fields = build_folders.folder_lease_fields(path)
    except FileNotFoundError:
        return
    pid = fields.get("pid")
    if (fields.get("unit") != path.parent.name or type(pid) is not int or pid <= 0
            or not isinstance(fields.get("start_time"), str)
            or fields.get("copy_path", str(path)) != str(path)):
        raise ValueError("the lease does not identify this build folder")
    if fields.get("released") is not True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except (OSError, OverflowError) as error:
            raise ValueError("cannot verify the lease owner") from error
        raise ValueError("the lease owner is active")


def retired_output_use(path: Path, guard: removal_guard.RemovalGuard,
                       facts: finished_output.RetiredOutputFacts | None = None) -> str:
    """Give the reason that a retired output stays. The listing gives its facts; the removal reads each one now."""
    if reason := (form_folder_use(path, guard) if facts is None
                  else form_folder_use(path, guard, facts.runner_uses, facts.process_paths)):
        return reason
    if scratch.build_folder_has_borrowers(path):
        return "a borrower uses the output or the borrower check failed"
    if os.path.lexists(build_folders.copy_keep_file(path)):
        return "the output has a keep file"
    return ""


def prune_retirement_records(root: Path, names: frozenset[str]) -> None:
    """Keep the record if any repository still has any spelling of a name."""
    for record in retired_units.read_records().records:
        aliases = {name.casefold() for name in (record.name, *record.former_names)}
        if not aliases <= names or stop_requested():
            continue
        try:
            for repo in root.iterdir():
                if build_folders.excluded_build_root_child(repo.name):
                    continue
                mode = repo.lstat().st_mode
                if stat.S_ISLNK(mode) or (stat.S_ISDIR(mode) and any(
                        child.name.casefold() in aliases for child in repo.iterdir())):
                    break
            else:
                with staff.operation():
                    if aliases <= retired_units.free_names().names:
                        retired_units.delete_record(record.staff_id)
        except (OSError, ValueError, staff.StaffRefused) as error:
            print(f"kept retirement record {record.staff_id}: {removal_guard.single_line(error)}")


@dataclass
class RetiredBuildSweep:
    root: Path
    names: frozenset[str]
    notices: SweepNotices
    previews: dict[Path, str] = field(default_factory=dict)
    heads: dict[Path, checkout_safety.CheckedRetiredHead] = field(default_factory=dict)
    told: list[RescueNotice] = field(default_factory=list)
    rows: dict[Path, RetiredBuildStep] = field(default_factory=dict)
    outputs: removal_guard.RemovalList = field(default_factory=lambda: removal_guard.RemovalList(removal_guard.Tool.BUILD))
    approved: bool = False

    def guard(self) -> removal_guard.RemovalGuard:
        names = removal_guard.known_names()
        return removal_guard.read(names=replace(names, units=self.names))

    def assess(self, scope: finished_output.SweepScope, plan: removal_guard.RemovalList | removal_guard.ListMode,
               removing: bool) -> None:
        try:
            guard = self.guard()
        except removal_guard.Refused as error:
            print(f"retired unit sweep: report only. {error}")
            return
        units: dict[Path, list[Path]] = {}
        repos = [self.root / scope.word] if isinstance(scope, finished_output.RepositorySweep) else sorted(self.root.iterdir())
        for repo in repos:
            if (build_folders.excluded_build_root_child(repo.name) or not removal_guard.is_real_directory(repo)
                    or copy_record.in_build_clone(repo) or build_folders.is_temporary_build_folder(repo)):
                continue
            try:
                for unit in sorted(repo.iterdir()):
                    if unit.name.casefold() not in self.names:
                        continue
                    try:
                        units[unit] = self.unit_entries(unit, guard)
                    except (OSError, ValueError, removal_guard.Refused) as error:
                        self.keep(unit, error)
            except OSError as error:
                print(f"kept {str(repo)!r}: {removal_guard.single_line(error)}")
        if units:
            folders = [entry for entries in units.values() for entry in entries]
            facts = finished_output.RetiredOutputFacts.read(self.root, folders, process_uses)
            for unit, entries in units.items():
                self.assess_unit(unit, entries, guard, facts)
        for path in tuple(self.rows):
            if isinstance(plan, removal_guard.RemovalList) and path in plan.rows:
                print(f"kept {str(path)!r}: another rule listed the folder")
                del self.rows[path]
                continue
            size = self.outputs.rows[path].size if path in self.outputs.rows else 0
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, size, finished_output.RETIRED_BUILD_REASON)
            print(f"would remove {path} ({finished_output.RETIRED_BUILD_REASON}){self.previews.get(path, '')}")
        if not removing:
            fault = "the sweep only lists folders"
        elif not RETIRED_BUILD_RULE.proved():
            fault = "the proof record is missing or invalid"
        else:
            fault = removal_approval.approval_fault(RETIRED_BUILD_KIND)
        if fault:
            print(f"{RETIRED_BUILD_KIND.words}: report only. {fault}.")
        else:
            self.approved = True

    def keep(self, path: Path, error: Exception) -> None:
        """Print the reason. A guard refusal in two runs in a row needs a person."""
        from scripts.lib import build_copies

        reason = removal_guard.single_line(error)
        print(f"kept {str(path)!r}: {reason}")
        if isinstance(error, (removal_guard.Refused, build_copies.BuildFolderGuardRefusal)):
            self.notices.record_failure(path, finished_output.SweepFailure(
                finished_output.SweepFailureKind.GUARD_REFUSAL, reason))

    def unit_entries(self, unit: Path, guard: removal_guard.RemovalGuard) -> list[Path]:
        if (unit.name.casefold() in guard.names.fixed_machines or build_folders.is_temporary_build_folder(unit)
                or guard.match_planned_path(unit) is not removal_guard.Form.EMPTY_UNIT):
            raise ValueError("the folder is not a unit build folder")
        return sorted(unit.iterdir())

    def assess_unit(self, unit: Path, entries: list[Path], guard: removal_guard.RemovalGuard,
                    facts: finished_output.RetiredOutputFacts) -> None:
        complete = True
        for entry in entries:
            try:
                if removal_guard.is_real_directory(entry):
                    self.assess_folder(entry, guard, facts)
                    continue
                if not entry.is_file(follow_symlinks=False) or not entry.name.endswith((".lock", ".lease.json")):
                    raise ValueError("unknown entry in the unit folder")
                suffix = ".lock" if entry.name.endswith(".lock") else ".lease.json"
                path = entry.with_name(entry.name.removesuffix(suffix))
                if path in self.rows or os.path.lexists(path):
                    continue
                _ = guard.match_planned_path(path)
                with build_folders.folder_removal_lease(path, wait=False) as lease:
                    check_retired_metadata(path)
                    if isinstance(lease, build_folders.RefusedRemovalLease):
                        raise ValueError("the lock is held or the lease is unavailable")
                if path.name.isdecimal() and isinstance(
                        build_folders.numbered_copy_record(path), build_folders.NumberedCopyRemovalPending):
                    self.rows[path] = RetiredBuildStep.COPY
                else:
                    self.rows[path] = RetiredBuildStep.PAIR
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, removal_guard.Refused) as error:
                self.keep(entry, error)
                complete = False
        if complete:
            self.rows[unit] = RetiredBuildStep.UNIT

    def assess_folder(self, path: Path, guard: removal_guard.RemovalGuard,
                      facts: finished_output.RetiredOutputFacts) -> None:
        from scripts.lib import build_copies

        self.notices.observed.add(path)
        check_retired_metadata(path)
        form = build_folders.parse_resolved_form(path, self.root)
        if reason := facts.staff_use(path):
            raise ValueError(reason)
        if isinstance(form, build_folders.BuildCopy):
            with guard.check(path):
                if reason := form_folder_use(path, guard, facts.runner_uses, facts.process_paths):
                    raise ValueError(reason)
                build_copies.review_numbered_copy(path, self.root)
                head = finished_output.check_numbered_checkout(
                    path, path, self.notices.kept_checkouts.__setitem__, delete_started=False,
                    read_directories=facts.read_directories, retired=True)
                if head is not None and head.outside_main:
                    self.rescue(path, head, preview=True)
                    self.heads[path] = head
            self.rows[path] = RetiredBuildStep.COPY
        elif isinstance(form, build_folders.WorktreeOutput):
            if not build_folders.worktree_removed(form, copy_record.worktree_root()):
                raise ValueError("the worktree is present or its repository is unavailable")
            result = finished_output.check_whole_folder(
                guard, path, self.outputs, finished_output.RETIRED_BUILD_REASON,
                check_use=lambda path, guard: retired_output_use(path, guard, facts))
            if isinstance(result, removal_guard.Kept):
                raise ValueError(result.reason)
            self.rows[path] = RetiredBuildStep.OUTPUT
        else:
            raise ValueError("unknown build folder form")

    def rescue(self, path: Path, head: checkout_safety.CheckedRetiredHead, *, preview: bool) -> None:
        repo = head.repository
        branch = f"{path.parent.name}-{path.name}"
        ref = worktrees.discarded_ref(branch, head.commit)
        try:
            worktrees.require_complete_store(repo)
            _ = worktrees.rescue_git(repo, "check-ref-format", ref)
            titles = worktrees.rescue_git(repo, "log", "--format=%H %s",
                                          f"refs/remotes/origin/main..{head.commit}", "--").stdout.rstrip()
            notice = RescueNotice(str(path), path.parent.name, str(repo), ref, head.commit, titles)
            if preview:
                count = len(titles.splitlines())
                self.previews[path] = f", {count} commit{'s' if count != 1 else ''} in {ref}"
            else:
                notice.save()
        except (worktrees.Refused, OSError, ValueError, subprocess.SubprocessError) as error:
            reason = checkout_safety.WorktreeKeepReason.RESCUE_FAILED
            self.notices.kept_checkouts[path] = reason
            detail = f"{reason.value}: {removal_guard.single_line(error)}"
            self.notices.details[path] = detail
            raise finished_output.CopyCheckoutKept(detail) from error

    def announce(self) -> None:
        """Save each commit that is not on main and tell its producer. A folder stays if the save or the message fails."""
        for path, head in self.heads.items():
            if stop_requested():
                return
            if path in self.rows:
                try:
                    self.rescue(path, head, preview=False)
                except finished_output.CopyCheckoutKept as error:
                    self.keep(path, error)
                    del self.rows[path]
        recipients: dict[str, duty_alert.Recipient] = {}
        groups: dict[str, list[RescueNotice]] = {}
        for notice in pending_rescues():
            if notice.sent_to:
                self.told.append(notice)
                continue
            try:
                recipient = saved_commit_recipient(notice.unit)
            except (OSError, ValueError, staff.StaffRefused) as error:
                self.keep_untold(notice, error)
                continue
            groups.setdefault(recipient.address, []).append(notice)
            if recipient.missing_duty is not None or recipient.address not in recipients:
                recipients[recipient.address] = recipient
        for address, notices in groups.items():
            if stop_requested():
                return
            try:
                send_saved_commits(recipients[address], notices)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                for notice in notices:
                    self.keep_untold(notice, error)
                continue
            self.told.extend(notices)
            for notice in notices:
                try:
                    notice.mark_sent(address)
                except OSError as error:
                    print(f"lint sweep: cannot mark {notice.record}: {error}", file=sys.stderr)

    def keep_untold(self, notice: RescueNotice, error: Exception) -> None:
        path = Path(notice.folder)
        self.keep(path, ValueError(f"the message about its commit {notice.commit} failed: {error}"))
        _ = self.rows.pop(path, None)

    def require_told(self, path: Path, head: checkout_safety.CheckedRetiredHead) -> None:
        """Keep a folder if its commit is not the commit that the message named."""
        named = (str(path), str(head.repository), head.commit)
        if not any((notice.folder, notice.repository, notice.commit) == named for notice in self.told):
            saved = self.heads.get(path)
            unchanged = saved is not None and (saved.repository, saved.commit) == (head.repository, head.commit)
            reasons = checkout_safety.WorktreeKeepReason
            reason = reasons.COMMIT_UNTOLD if unchanged else reasons.HEAD_CHANGED
            self.notices.kept_checkouts[path] = reason
            raise finished_output.CopyCheckoutKept(reason.value)

    def clear_rescues(self) -> None:
        """Remove the record of each message whose folder is gone."""
        for notice in self.told:
            if not os.path.lexists(notice.folder):
                try:
                    notice.record.unlink(missing_ok=True)
                except OSError as error:
                    print(f"lint sweep: cannot clear {notice.record}: {error}", file=sys.stderr)

    def remove(self, scope: finished_output.SweepScope) -> int:
        self.announce()
        status = 0
        for path, step in self.rows.items():
            if stop_requested():
                return status
            if fault := removal_approval.approval_fault(RETIRED_BUILD_KIND):
                print(f"{RETIRED_BUILD_KIND.words}: report only. {fault}.")
                return status
            try:
                status |= self.remove_one(path, step, self.guard())
            except (OSError, RuntimeError, ValueError, removal_guard.Refused, staff.StaffRefused) as error:
                self.keep(path, error)
        self.clear_rescues()
        if isinstance(scope, finished_output.AllSweepFolders) and not stop_requested():
            prune_retirement_records(self.root, self.names)
        return status

    def remove_one(self, path: Path, step: RetiredBuildStep, guard: removal_guard.RemovalGuard) -> int:
        def check_pair(target: Path) -> None:
            if reason := finished_output.staff_home_output_use(target, self.root):
                raise ValueError(reason)
            check_retired_metadata(target)
            require_retired_name(target.parent)

        def check_empty(target: Path, event: build_folders.EmptyParentPrune) -> None:
            if event is build_folders.EmptyParentPrune.INTENT:
                with guard.check(target):
                    if reason := finished_output.staff_home_output_use(target, self.root) or form_folder_use(target, guard):
                        raise ValueError(reason)
                    require_retired_name(target)

        if step is RetiredBuildStep.OUTPUT:
            row = self.outputs.rows[path]
            result = finished_output.remove_listed_output(
                row, guard, check_use=retired_output_use, before_stage=lambda tree: check_pair(path),
                on_failure=self.notices.record_failure)
            removal_guard.print_row(row, result)
            return 0
        if step is RetiredBuildStep.COPY:
            _ = guard.match_planned_path(path)
            def check_retirement() -> None:
                try:
                    check_pair(path)
                except (OSError, ValueError, staff.StaffRefused, removal_guard.Refused) as error:
                    self.notices.kept_checkouts[path] = checkout_safety.WorktreeKeepReason.RETIREMENT_CHANGED
                    self.notices.details[path] = removal_guard.single_line(error)
                    raise finished_output.CopyCheckoutKept(self.notices.details[path]) from error

            return finished_output.remove_finished_numbered_copy(
                finished_output.FinishedNumberedCopy(path), cutoff="any age", on_kept=self.notices.kept_checkouts.__setitem__,
                on_failure=self.notices.record_failure, require_retirement=check_retirement,
                require_saved=lambda head: self.require_told(path, head))
        if step is RetiredBuildStep.UNIT:
            build_folders.prune_build_unit(build_folders.BuildUnitParent(path, path.name), record_prune=check_empty)
        else:
            _ = guard.match_planned_path(path)
            with build_folders.authorized_removal_parent(path) as parent:
                if path.name.isdecimal():
                    if not build_folders.remove_copy_pair(path, parent=parent, before_release=check_pair):
                        raise ValueError("the copy lock or lease must stay")
                else:
                    release = build_folders.release_removed_folder(path, parent=parent, before_release=check_pair)
                    if release is not build_folders.FolderPairRelease.RELEASED:
                        raise ValueError(release.value)
        print(f"removed {str(path)!r} ({step.value})")
        return 0 if record_sweep_removal(str(path), "copy release", 0, "whole", time.time()) else 1


UNFINISHED_REASON = "a removal of this folder started and did not end"
GIT_STAGE_REASON = "a stopped removal of this folder holds Git data"
UNPROVED_STAGE_REASON = "a stopped removal of this folder has content and no valid record"


def berth_output_fault() -> str:
    """Give the reason that the kind cargo-berth-output may not remove, or an empty string."""
    return (removal_approval.approval_fault(removal_approval.RemovalKind.CARGO_BERTH_OUTPUT)
            or ("" if CARGO_BERTH_OUTPUT_RULE.proved() else
                "output with test repositories of cargo-berth waits for the cargo-berth-output proof record"))


@dataclass
class UnfinishedRemovals:
    ready: list[build_folders.ReadyStage] = field(default_factory=list)
    kept: int = 0

    def review(self, root: Path, plan: removal_guard.RemovalList | removal_guard.ListMode) -> None:
        for path, result in build_folders.unfinished_removals(root):
            if isinstance(result, build_folders.StageKept):
                print(f"kept {str(path)!r}: {result.reason}")
                self.kept += 1
                if (isinstance(result, (build_folders.StageNeedsPerson, build_folders.StageUnproved))
                        and isinstance(plan, removal_guard.RemovalList)):
                    _ = plan.add_manual(
                        removal_guard.Tool.BUILD, path, path, 0,
                        GIT_STAGE_REASON if isinstance(result, build_folders.StageNeedsPerson) else UNPROVED_STAGE_REASON)
                continue
            reason = BERTH_STAGE_REASON if result.test_repositories else UNFINISHED_REASON
            if isinstance(plan, removal_guard.RemovalList):
                if path in plan.rows:
                    print(f"kept {str(path)!r}: another sweep row names this stage")
                    self.kept += 1
                    continue
                _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, 0, reason)
            else:
                print(f"would remove {str(path)!r}: {reason}")
            self.ready.append(result)

    def finish(self) -> int:
        status = removed = 0
        for stage in self.ready:
            path = stage.path
            if stop_requested():
                print(f"kept {str(path)!r}: the sweep stopped")
                continue
            if stage.test_repositories and (fault := berth_output_fault()):
                print(f"kept {str(path)!r}: {fault}")
                continue
            try:
                size = build_folders.stage_bytes(path)
            except (OSError, RecursionError) as error:
                print(f"kept {str(path)!r}: cannot measure the stage: {removal_guard.single_line(error)}")
                continue
            result = build_folders.finish_removal(stage)
            if isinstance(result, build_folders.StageKept):
                print(f"kept {str(path)!r}: {result.reason}")
                continue
            removed += 1
            print(f"removed {str(path)!r}: {BERTH_STAGE_REASON if stage.test_repositories else UNFINISHED_REASON}")
            if isinstance(result, build_folders.StageMetadataKept):
                print(f"metadata stays for {str(path)!r}: {result.reason}", file=sys.stderr)
                status = 1
            if stage.has_folder and not record_sweep_removal(str(path), "copy release", size, "whole", time.time()):
                status = 1
        print(f"unfinished removals: {removed} removed, {self.kept + len(self.ready) - removed} stay")
        return status


def save_judged_outputs(judged: JudgedOutputs, outputs: Collection[Path] | None) -> None:
    """Save the records of a sweep. Without them, the next sweep only judges more, so a failed write changes no status."""
    try:
        judged.publish(outputs)
    except OSError as error:
        print(f"sweep parts: cannot save the judged outputs: {removal_guard.single_line(error)}")


def save_last_unused_output(path: Path) -> None:
    """Save the turn of the unused outputs. Without it, the next sweep starts at the first path, so a failed write changes no status."""
    try:
        save_turn(path)
    except OSError as error:
        print(f"unused outputs: cannot save the last assessed output: {removal_guard.single_line(error)}")


def sweep_idle_outputs(finished: finished_output.FinishedBuildFolders,
                       plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float, notices: SweepNotices, *,
                       removing: bool, keep_turn: bool = False) -> int:
    """Judge and list the unused outputs of open worktrees and of Verify; with removing, remove each one before the next one.

    The sweep starts after the last output that an earlier sweep assessed, so each output gets its turn.
    With keep_turn, it saves its own last output for the next sweep.
    """
    waiting = deque(in_turn(finished.idle_worktree_outputs))
    if not waiting:
        return 0
    try:
        guard = removal_guard.read()
    except removal_guard.Refused as error:
        detail = removal_guard.single_line(error)
        print(f"kept {len(waiting)} unused outputs: {detail}")
        for path in waiting:
            notices.record_failure(path, finished_output.SweepFailure(
                finished_output.SweepFailureKind.GUARD_REFUSAL, detail))
        return 0
    assessment = finished_output.UnusedOutputAssessment.read(
        build_folders.build_root(), guard, cutoff, finished.runner_uses)
    status = 0
    last: Path | None = None
    try:
        while waiting and not stop_requested():
            path = waiting[0]
            # The first output loses its turn also when a stop ends its walk. Else a slow one could use the time of each sweep.
            last = last or path
            assessment.assess(path, plan, notices.record_failure)
            listed = isinstance(plan, removal_guard.RemovalList) and path in plan.rows
            if stop_requested() and not listed:
                break
            last = waiting.popleft()
            if removing and isinstance(plan, removal_guard.RemovalList) and listed and plan.rows[path].fingerprint:
                listing = plan.publish()
                status |= removal_guard.remove_listed_rows(
                    listing, hashlib.sha256(listing.read_bytes()).hexdigest(), frozenset((path,)), guard,
                    removal_guard.print_row, stop_requested=stop_requested)
    finally:
        if keep_turn and last is not None:
            save_last_unused_output(last)
    if waiting:
        print(f"unused outputs: the sweep stopped, {len(waiting)} of "
              + f"{len(finished.idle_worktree_outputs)} not assessed")
    return status


def assess_unused_folders(dry_run: bool, now: float, scope: finished_output.SweepScope,
                          notices: SweepNotices, *, judge_all: bool = False) -> int:
    from scripts.lint import aws_package_sweep, base_sweep, picture_sweep

    steps = StepTimes()
    root = build_folders.build_root()
    settings = conf.read_or_repository("build_folders")
    cutoff = unused_cutoff(now)
    plan = removal_guard.ListMode.PRINT_ONLY if dry_run else removal_guard.RemovalList(removal_guard.Tool.BUILD)
    removing = not dry_run and settings.text("removal.mode") == "remove"
    remove_copies = (removing and IDLE_COPY_RULE.proved()
                     and not removal_approval.approval_fault(removal_approval.RemovalKind.IDLE_COPY))
    # A finished worktree can cause the first publication.
    separate = full_sweeps()
    packages: list[removal_guard.ListedEntry] = []
    bases: list[removal_guard.ListedEntry] = []
    pictures: list[removal_guard.ListedEntry] = []
    if sys.platform == "linux" and isinstance(scope, finished_output.AllSweepFolders) and not stop_requested():
        pictures = picture_sweep.picture_rows(plan, stop_requested, steps.step("pictures"))
        if not stop_requested():
            bases = base_sweep.base_rows(plan, stop_requested)
        if not stop_requested():
            packages = aws_package_sweep.package_rows(plan, cutoff, stop_requested, steps.step("AWS packages"))
    # The finished worktrees go before the judgment of the build folders, so a merge to main ends them at once.
    # Their build folders go with them, so the judgment below does not list these folders.
    status = end_finished_worktrees(plan, scope, steps, removing=removing)
    if stop_requested() or isinstance(scope, finished_output.MergedWorktreeSweep):
        if isinstance(plan, removal_guard.RemovalList):
            print(f"removal list: {plan.publish()}")
        print(steps.line())
        return status
    has_root = removal_guard.is_real_directory(root)
    full_linux = has_root and sys.platform == "linux" and isinstance(scope, finished_output.AllSweepFolders)
    if removing and full_linux:
        from scripts.lint import first_marks

        # The marks come before the judgment: a later change in a folder would make its removal row stale.
        with steps.step("first marks"):
            first_marks.give_first_marks(root, stop_requested)
    retired = retired_units.free_names() if sys.platform != "darwin" else retired_units.CleanupNames(frozenset(), ())
    for problem in retired.problems:
        print(f"retired unit sweep: {problem}")
    finished = (finished_output.finished_build_folders(
        root, plan, cutoff, scope=scope, on_assess=notices.observed.add, on_failure=notices.record_failure,
        on_kept=notices.kept_checkouts.__setitem__,
        remove_copies=remove_copies, retired_names=retired.names)
                if has_root
                else finished_output.FinishedBuildFolders())
    # A clone can have the same layout as a repository with a worktree named target/debug.
    if isinstance(plan, removal_guard.RemovalList):
        for path in tuple(plan.rows):
            if plan.rows[path].reason not in separate and copy_record.in_build_clone(path):
                del plan.rows[path]
    finished = replace(finished,
                       worktree_outputs=tuple(path for path in finished.worktree_outputs if not copy_record.in_build_clone(path)),
                       idle_worktree_outputs=tuple(path for path in finished.idle_worktree_outputs
                                                   if not copy_record.in_build_clone(path)),
                       numbered_copies=tuple(item for item in finished.numbered_copies if not copy_record.in_build_clone(item.path)))
    fixed = finished_output.fixed_build_folders(root) if has_root else ()
    if isinstance(scope, finished_output.RepositorySweep):
        fixed = tuple(path for path in fixed if path.parent == root / scope.word)
    outputs = tuple(path for path in dict.fromkeys((*finished.kept_outputs, *fixed)) if not copy_record.in_build_clone(path))
    retirement = RetiredBuildSweep(root, retired.names, notices)
    if has_root and retired.names:
        retirement.assess(scope, plan, removing)
    stages = UnfinishedRemovals()
    if full_linux:
        stages.review(root, plan)
        if not removing:
            print(f"unfinished removals: {len(stages.ready)} ready, {stages.kept} stay")
    steps.mark("judge")
    # Each kind removes only with its own approval record (List 2828); a kind without one stays in report mode.
    # The published list is the record of each removal, and it exists before the first removal.
    # Whole outputs go first, then sessions and copies. The parts go after them, because their
    # backlog has no fixed end: each kept output is judged, listed and cleared before the next one (List 2901).
    # The unused outputs of open worktrees and of Verify use only the time left after the other kinds (List 6356).
    scans = PROFILE_USES.set({})
    walks = target_leftovers.WALKS.set({})
    try:
        if not isinstance(plan, removal_guard.RemovalList):
            _ = judge_sessions(plan, scope, cutoff, steps)
            _ = sweep_leftover_parts(outputs, plan, cutoff, removing=False)
            return sweep_idle_outputs(finished, plan, cutoff, notices, removing=False)
        listing = plan.publish()
        print(f"removal list: {listing}")
        if removing:
            with steps.step("outputs"):
                if finished.worktree_outputs:
                    digest = hashlib.sha256(listing.read_bytes()).hexdigest()
                    status |= removal_guard.remove_list(
                        listing, digest,
                        select=lambda row: row.reason not in (
                            finished_output.RETIRED_BUILD_REASON, UNFINISHED_REASON, FINISHED_WORKTREE_REASON,
                            FINISHED_WORKTREE_EQUAL_REASON, BERTH_STAGE_REASON, GIT_STAGE_REASON,
                            UNPROVED_STAGE_REASON, *separate),
                        stop_requested=stop_requested)
            if retirement.approved:
                with steps.step("retired units"):
                    status |= retirement.remove(scope)
            if full_linux:
                with steps.step("stages"):
                    status |= stages.finish()
        # The search for Git borrowers has a time limit of use. The removals of the sessions and of the copies follow
        # this judgment directly, so one search can serve all three (List 6305).
        session_rows = judge_sessions(plan, scope, cutoff, steps)
        # The published list names each session folder before its removal.
        _ = plan.publish()
        if isinstance(scope, finished_output.AllSweepFolders) and not stop_requested():
            # The first-run review reads this list, so the list has the session rows before it becomes the newest one.
            write_bytes_atomic(listing.with_name(FULL_SWEEP_REPORT), f"{listing.name}\n".encode("ascii"),
                               mode=0o600)
        if removing:
            status |= remove_finished_kinds(finished, session_rows, cutoff, notices, steps,
                                            remove_copies=remove_copies)
            if pictures and not stop_requested():
                with steps.step("pictures"):
                    status |= picture_sweep.remove_picture_rows(pictures, stop_requested)
            if bases and not stop_requested():
                with steps.step("bases"):
                    status |= base_sweep.remove_base_rows(bases, stop_requested)
            if packages and not stop_requested():
                with steps.step("AWS packages"):
                    status |= aws_package_sweep.remove_package_rows(packages, cutoff, stop_requested)
        judged = JudgedOutputs() if judge_all else JudgedOutputs.read()
        with steps.step("parts"):
            try:
                _, removed = sweep_leftover_parts(outputs, plan, cutoff, removing=removing, judged=judged)
            finally:
                save_judged_outputs(judged, outputs if isinstance(scope, finished_output.AllSweepFolders) else None)
        status |= removed
        if finished.idle_worktree_outputs:
            with steps.step("unused outputs"):
                status |= sweep_idle_outputs(finished, plan, cutoff, notices, removing=removing,
                                             keep_turn=isinstance(scope, finished_output.AllSweepFolders))
    finally:
        target_leftovers.WALKS.reset(walks)
        PROFILE_USES.reset(scans)
    # The list keeps the rows of every judged output, also the ones that no removal followed.
    _ = plan.publish()
    if not removing or not remove_copies:
        for copy in finished.numbered_copies:
            if stop_requested():
                break
            finished_output.assess_finished_numbered_copy(copy, notices.record_failure)
    print(steps.line())
    return status if removing else 0


def judge_sessions(plan: removal_guard.RemovalList | removal_guard.ListMode, scope: finished_output.SweepScope,
                   cutoff: float, steps: StepTimes) -> session_sweep.SessionRows:
    """List the ended sessions in a sweep of all managed repositories. A stopped sweep judges none."""
    from scripts.lint import session_sweep

    if not isinstance(scope, finished_output.AllSweepFolders) or stop_requested():
        return session_sweep.SessionRows()
    with steps.step("sessions"):
        return session_sweep.session_rows(plan, cutoff)


def remove_finished_kinds(finished: finished_output.FinishedBuildFolders,
                          session_rows: session_sweep.SessionRows, cutoff: float, notices: SweepNotices,
                          steps: StepTimes, *, remove_copies: bool) -> int:
    """Remove ended sessions and idle copies, each kind with its own approval."""
    from scripts.lint import session_sweep

    status = 0
    with steps.step("sessions"):
        if (session_rows.folders or session_rows.targets) and not stop_requested():
            if not session_sweep.SESSION_RULE.proved():
                print("session sweep: report only. The session proof record is missing or invalid.")
            else:
                status |= remove_session_rows(session_rows, cutoff)
    if not remove_copies:
        return status
    with steps.step("copies"):
        for copy in finished.numbered_copies:
            if stop_requested():
                return status
            if fault := removal_approval.approval_fault(removal_approval.RemovalKind.IDLE_COPY):
                print(f"idle copy sweep: report only. {fault}.")
                return status
            status |= finished_output.remove_finished_numbered_copy(
                copy, cutoff=cutoff, on_failure=notices.record_failure, on_kept=notices.kept_checkouts.__setitem__)
    return status


def switch_removal_list() -> int:
    """List legacy build folders for the switch."""
    root = build_folders.build_root()
    plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
    if removal_guard.is_real_directory(root):
        for name in ("cargo", "paths", "hana-ci", "old-claude"):
            path = root / name
            if removal_guard.is_real_directory(path):
                _ = plan.add_manual(removal_guard.Tool.BUILD, path, root, 0, "legacy build folder at the switch")
                print(f"kept for a manual removal list: {path} (sweep, legacy build folder at the switch)")
    plan.report()
    return 0


def sweep_unused_folders_all_machines() -> int:
    """Sweep unused build folders on natedev."""
    try:
        if main(["--unused-folders", "--judge-all"]):
            raise RuntimeError("the build folder sweep failed")
    except (Exception, KeyboardInterrupt) as error:
        reason = "interrupted by SIGINT" if isinstance(error, KeyboardInterrupt) else " ".join(str(error).splitlines())
        detail = f"Nightly build folder sweep on natedev failed: {reason}"
        if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            streams = (cast(str | bytes | None, error.stderr), cast(str | bytes | None, error.stdout))
            output = "".join(stream.decode(errors="replace") if isinstance(stream, bytes) else stream or ""
                             for stream in streams)
            if output:
                detail += " " + " ".join(output.splitlines())
        print(detail, flush=True)
        if switch.allowed(NIGHTLY_SWEEP_ALERT):
            try:
                recipient = duty_alert.recipient(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS)
                _ = subprocess.run(session_send.send_argv("--to", recipient.address, "--from", "nightly", urgent=False),
                                   input=recipient.message(detail),
                                   check=True, capture_output=True, text=True, timeout=send_budget.seconds())
            except (Exception, KeyboardInterrupt) as notice_error:
                print("Nightly build folder sweep on natedev: notice failed: "
                      + " ".join(str(notice_error).splitlines()), flush=True)
                if isinstance(notice_error, KeyboardInterrupt):
                    raise
        if isinstance(error, KeyboardInterrupt):
            raise
        return 1
    return 0


def sweep_scratch_folders() -> int:
    """List idle scratch once a day for nate's approval of each kind (List 749, List 2858). Ask nobody."""
    from scripts.lint import tmp_sweep

    try:
        settings = conf.read("lint")
    except conf.Unusable as error:
        print(f"lint sweep: {error}", file=sys.stderr)
        return 2
    return report_assessment(lambda: tmp_sweep.run_if_due(False, lint_settings=settings),
                             TemporarySweepFailureScope(), False, settings)


class UnusedFolderArguments(argparse.Namespace):
    all_machines: bool = False
    dry_run: bool = False
    judge_all: bool = False
    repo: Path | None = None
    branch: list[str] = []


def unused_folders_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="sweep.py --unused-folders", allow_abbrev=False)
    _ = parser.add_argument("--all-machines", action="store_true",
                            help="run the nightly build and scratch sweeps on natedev")
    _ = parser.add_argument("--dry-run", action="store_true")
    _ = parser.add_argument("--judge-all", action="store_true",
                            help="judge each output, also one with no change since its last judgment")
    _ = parser.add_argument("--repo", type=Path)
    _ = parser.add_argument("--branch", action="append", default=[],
                            help="end only the finished worktree of this merged branch of --repo; can occur more than one time")
    args = parser.parse_args(argv, namespace=UnusedFolderArguments())
    if args.branch and args.repo is None:
        parser.error("--branch requires --repo")
    if args.all_machines:
        if args.dry_run or args.repo is not None:
            parser.error("--all-machines cannot be used with --dry-run or --repo")
        status = sweep_unused_folders_all_machines()
        return sweep_scratch_folders() or status
    try:
        scope: finished_output.SweepScope = finished_output.ALL_SWEEP_FOLDERS
        if args.repo is not None:
            checkout = args.repo.expanduser().resolve()
            scope = (finished_output.MergedWorktreeSweep(checkout, frozenset(args.branch)) if args.branch
                     else finished_output.RepositorySweep(checkout))
        return sweep_unused_folders(args.dry_run, now=time.time(), lint_settings=conf.read("lint"), scope=scope,
                                    judge_all=args.judge_all)
    except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused, staff.StaffRefused) as error:
        print(f"lint sweep: {removal_guard.single_line(error)}", file=sys.stderr)
        return 1


SWEEP_USAGE = f"""usage: sweep.py [options] or sweep.py <command>
  -h, --help                        Show this usage.
  --dry-run                         Show the assessment without writing a list.
  {FLOOR_ONLY_FLAG}                      Skip the workspace assessment.
  --host {{mac,natedev}}              Select the host. Use {FLOOR_ONLY_FLAG} for mac.
  {TARGET_DIR_FLAG} DIR                  Assess one target folder.
  rebuilds --days N                 Report cold rebuild costs.
  hand-check PATH                   Check one absolute path for manual removal.
  prove RULE LIST LIST LIST         Record proof for a sweep rule.
  approve --words WORDS KIND=LIST [KIND=LIST ...]  Record the yes that nate typed for the lists of first-run.
  approve KIND                      Record approval for a removal kind at a terminal, with sudo.
  first-run KIND                    Show one removal kind from the newest full sweep list.
  stop KIND [KIND ...]              Switch off removal kinds until a newer approval.
  --unused-folders [--all-machines | [--dry-run] [--judge-all] [--repo PATH [--branch NAME]...]]
                                    Sweep unused folders.
  --switch-removal-list             List legacy build folders for the switch."""


def sweep_usage_error(error: str) -> int:
    print(f"lint sweep: {error}", file=sys.stderr)
    print(SWEEP_USAGE, file=sys.stderr)
    return 2


@dataclass(frozen=True)
class SweepArguments:
    dry_run: bool
    floor_only: bool
    host: str
    target_dir: str | None


def parse_sweep_arguments(argv: list[str]) -> SweepArguments | None:
    dry_run = False
    floor_only = False
    host = ""
    target_dir: str | None = None
    args = iter(argv)
    for arg in args:
        if arg in ("--help", "-h"):
            return None
        if arg == "--dry-run":
            dry_run = True
        elif arg == FLOOR_ONLY_FLAG:
            floor_only = True
        elif arg == "--host":
            host = next(args, "")
            if host not in ("mac", "natedev"):
                raise ValueError("--host must be mac or natedev")
        elif arg == TARGET_DIR_FLAG:
            target_dir = next(args, None)
            if target_dir is None:
                raise ValueError(f"{TARGET_DIR_FLAG} needs a directory")
        else:
            raise ValueError(f"unknown argument {display_field(arg)}")
    if host == "mac" and not floor_only:
        raise ValueError(f"--host mac requires {FLOOR_ONLY_FLAG}")
    if host != "mac" and floor_only and target_dir is not None:
        raise ValueError(f"{TARGET_DIR_FLAG} does not go with {FLOOR_ONLY_FLAG}")
    return SweepArguments(dry_run, floor_only, host, target_dir)


def main(argv: list[str]) -> int:
    if argv[:1] == ["--switch-removal-list"]:
        if len(argv) != 1:
            return sweep_usage_error(f"unknown argument {display_field(argv[1])}")
        return switch_removal_list()
    if argv and argv[0] == "rebuilds":
        return rebuilds_main(argv[1:])
    if argv[:1] == ["hand-check"]:
        return hand_check_main(argv[1:])
    if argv[:1] == ["prove"]:
        return prove_main(argv[1:])
    if argv[:1] == ["approve"]:
        return approve_main(argv[1:])
    if argv[:1] == ["first-run"]:
        return first_run_main(argv[1:])
    if argv[:1] == ["stop"]:
        return stop_main(argv[1:])
    if argv[:1] == ["--unused-folders"]:
        return unused_folders_main(argv[1:])
    worker = argv[:1] == [MAC_FLOOR_WORKER_FLAG]
    deadline = argv[:1] == [MAC_FLOOR_DEADLINE_FLAG]
    sweep_argv = argv[1:] if worker else argv[2:] if deadline else argv
    try:
        args = parse_sweep_arguments(sweep_argv)
    except ValueError as error:
        return sweep_usage_error(str(error))
    if args is None:
        print(SWEEP_USAGE)
        return 0
    if worker:
        token = MAC_FLOOR_SESSION.set(MacFloorSession(sys.stdin.fileno()))
        try:
            return assess_and_report(args)
        except MacFloorReaderCancelled:
            return 129
        finally:
            MAC_FLOOR_SESSION.reset(token)
    if deadline:
        if not (args.host == "mac" and os.environ.get("SSH_TTY") and sys.stdin.isatty()):
            return sweep_usage_error(f"{MAC_FLOOR_DEADLINE_FLAG} requires a Mac floor sweep over SSH")
        try:
            expires_at = float(argv[1])
        except ValueError:
            expires_at = math.nan
        if not math.isfinite(expires_at):
            return sweep_usage_error(f"{MAC_FLOOR_DEADLINE_FLAG} needs a finite Unix time")
        try:
            command = [sys.executable, "-u", __file__, MAC_FLOOR_WORKER_FLAG, *sweep_argv]
            return supervise_mac_floor(command, expires_at - time.time())
        except OSError as error:
            print(f"lint sweep: {removal_guard.single_line(error)}", file=sys.stderr)
            return 1
    return assess_and_report(args)


def assess_and_report(args: SweepArguments) -> int:
    if args.dry_run:
        return assess(args)
    plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
    token = BUILD_LIST.set(plan)
    try:
        status = assess(args)
        check_mac_floor_reader()
        if plan.rows or args.host != "mac":
            plan.report()
        return status
    except InterruptedError:
        raise
    except (OSError, removal_guard.Refused) as error:
        print(f"lint sweep: {removal_guard.single_line(error)}", file=sys.stderr)
        return 1
    finally:
        BUILD_LIST.reset(token)


def this_mac_deletes_build_output(mac_settings: conf.ConfigRead) -> bool:
    """Read the delete_build_output switch of this Mac. A Mac with an unknown name obeys the switch of every Mac."""
    from scripts.build_targets import target_config
    from scripts.buildlog.store import host_name
    from scripts.mac_test import eligibility

    registry = target_config.read_registry(repository_if_fixture_missing=True)
    hosts = floor_claims.mac_target_hosts(registry)
    values = registry.values()
    for name in floor_claims.own_mac_targets(hosts, host_name()) or tuple(hosts):
        file = values.get(f"settings.{name}")
        if name == target_config.MAC_TARGET:
            settings = mac_settings
        elif file:
            settings = conf.read(Path(file).stem)
        else:
            continue
        if not eligibility.deletes_build_output(settings.values()):
            return False
    return True


def assess(args: SweepArguments) -> int:
    from scripts.lint import tmp_sweep

    dry_run, floor_only, target_dir = args.dry_run, args.floor_only, args.target_dir
    if args.host == "mac":
        try:
            with conf.diagnostics(report=False):
                mac_settings = conf.read("mac_test")
                cull = MacCullSettings.read(mac_settings)
                mirror_root = MacMirrorRoot.read(mac_settings)
                mac_floor, mac_roots = mac_floor_settings(mac_settings, mirror_root=mirror_root)
                lint_settings = conf.read("lint")
                timeout = mac_settings.number("probe_timeout_s")
                if not dry_run and not this_mac_deletes_build_output(mac_settings):
                    print("lint sweep: delete_build_output is off for this Mac. The floor only lists.")
                    dry_run = True
            with ExitStack() as resources:
                floor_lock = (resources.enter_context(wait_for_mac_floor_lock(floor_record_path().with_suffix(".lock")))
                              if not dry_run and isinstance(MAC_FLOOR_SESSION.get(), MacFloorSession)
                              else AcquireFloorLock.LOCALLY)
                check_mac_floor_reader()
                mirror = mirror_root.local_path()
                if mirror.resolve() != mirror:
                    raise conf.Unusable("Mac mirror root has a symbolic link")
                claims = floor_claims.read_claims(timeout)
                return hold_floor(mac_floor, dry_run, lint_settings=lint_settings,
                                  policy=MacFloor(mac_roots, claims, mirror, floor_lock=floor_lock, cull=cull))
        except conf.Unusable as error:
            print(f"lint sweep: {error}", file=sys.stderr)
            return 2
    try:
        guard = removal_guard.read()
        assess_form_folders(guard, BUILD_LIST.get(), Path(target_dir).absolute() if target_dir else None)
    except removal_guard.Refused as refusal:
        print(f"kept build folders: {refusal}")
    config = str(conf.path("lint"))
    try:
        settings_read = conf.read("lint")
        values = settings_read.values()
        recent_seconds = int(settings_read.number(RECENT_KEY) * 60)
        floor, floor_key = floor_bytes(values, socket.gethostname())
    except conf.Unusable as error:
        print(f"lint sweep: {error}", file=sys.stderr)
        return 2
    recent_minutes = recent_seconds / 60
    if target_dir is not None:
        # A CI runner hook sweeps its own target folder as the runner account. natedev's timer holds the floor.
        return sweep_workspace(target_dir, settings_read, dry_run, recent_minutes, lint_settings=settings_read)
    if floor is None and floor_key is not None:
        print(f"lint sweep: {floor_key} in {config} must be a non-negative number of GiB", file=sys.stderr)
        return 2
    status = 0 if floor_only else sweep_workspace(target_dir, settings_read, dry_run, recent_minutes,
                                                 lint_settings=settings_read)
    if floor_only:
        status = report_assessment(lambda: tmp_sweep.run_if_due(dry_run, lint_settings=settings_read),
                                   TemporarySweepFailureScope(), dry_run, settings_read) or status
    if floor is not None:
        status = hold_floor(floor, dry_run, lint_settings=settings_read) or status
    return status


def report_assessment(run: Callable[[], tmp_sweep.SweepAssessment], scope: SweepFailureScope,
                      dry_run: bool, lint_settings: conf.ConfigRead) -> int:
    """Assess one scope and report its failure episode."""
    assessment, detail = assess_scope(run, scope)
    if not dry_run:
        notify_floor_problem(assessment, lint_settings=lint_settings, detail=detail, scope=scope)
    return assessment.status


def assess_scope(run: Callable[[], tmp_sweep.SweepAssessment],
                 scope: SweepFailureScope) -> tuple[tmp_sweep.SweepAssessment, str]:
    """Assess one scope; a failure prints and gives status 1 with its detail."""
    from scripts.lint import tmp_sweep

    try:
        return run(), ""
    except InterruptedError:
        raise
    except (conf.Unusable, OSError) as error:
        print(f"lint sweep: {scope.label}: {error}", file=sys.stderr)
        return tmp_sweep.CompletedSweepAssessment(1), str(error)


def sweep_workspace(target_dir: str | None, budget_config: conf.ConfigRead, dry_run: bool,
                    recent_minutes: float, *,
                    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
                    proc: str = PROC_DIR,
                    mac_trim: MacRunTrim | WorkspaceReview = WorkspaceReview.ONLY) -> int:
    """Publish the workspace list when the caller has no list of its own."""
    if isinstance(mac_trim, MacRunTrim):
        if target_dir is None or dry_run:
            return 2
        budget, _ = budget_bytes(dict(os.environ), budget_config, None)
        if budget is None:
            return 2
        if isinstance(lint_settings, UseConfiguredValue):
            lint_settings = budget_config
        return trim_mac_run(Path(target_dir), budget, recent_minutes, lint_settings=lint_settings)
    if dry_run or isinstance(BUILD_LIST.get(), removal_guard.RemovalList):
        return assess_workspace(target_dir, budget_config, dry_run, recent_minutes,
                                lint_settings=lint_settings, proc=proc)
    plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
    token = BUILD_LIST.set(plan)
    try:
        status = assess_workspace(target_dir, budget_config, dry_run, recent_minutes,
                                  lint_settings=lint_settings, proc=proc)
        if plan.rows:
            try:
                plan.report()
            except InterruptedError:
                raise
            except OSError as error:
                print(f"lint sweep: cannot write removal list: {removal_guard.single_line(error)}", file=sys.stderr)
                return 1
        return status
    finally:
        BUILD_LIST.reset(token)


def assess_workspace(target_dir: str | None, budget_config: conf.ConfigRead, dry_run: bool,
                     recent_minutes: float, *,
                     lint_settings: conf.ConfigRead | UseConfiguredValue, proc: str) -> int:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    # Read the working folder once: a gate can remove its checkout while this sweep runs in it.
    try:
        cwd = os.getcwd()
    except FileNotFoundError:
        print("lint sweep: the working folder was removed; workspace sweep skipped")
        return 0
    repo = repo_name(cwd)
    token = OUTPUT_ROOTS.set(CargoOutputIndex())
    try:
        roots = (cargo_roots(cwd) if target_dir is None else
                 [os.path.realpath(target_dir)] if os.path.isdir(target_dir) else [])
        def assess() -> tmp_sweep.SweepAssessment:
            if not dry_run and target_dir is None:
                if OUTPUT_ROOTS.get().workspaces:
                    save_cargo_output_roots(OUTPUT_ROOTS.get())
                for root in roots:
                    try:
                        Path(root, USE_STAMP).touch()
                    except OSError:
                        pass
            # A named target folder skips a saved trim that includes other output.
            recovery = TrimRecovery.EVERY_SAVED_TRIM if target_dir is None else TrimRecovery.INSIDE_SWEPT_ROOTS
            return _sweep_workspace(roots, budget_config, dry_run, recent_minutes, repo, lint_settings=lint_settings,
                                    trim_recovery=recovery, proc=proc)
        scope = WorkspaceFailureScope(tuple(sorted(roots)))
        if target_dir is not None:
            # A named target folder belongs to a CI runner: a failure prints to its job log, with no notice.
            return assess_scope(assess, scope)[0].status
        return report_assessment(assess, scope, dry_run, lint_settings)
    finally:
        OUTPUT_ROOTS.reset(token)


def _sweep_workspace(roots: list[str], budget_config: conf.ConfigRead, dry_run: bool,
                    recent_minutes: float, repo: str | None, *,
                    lint_settings: conf.ConfigRead, trim_recovery: TrimRecovery, proc: str) -> tmp_sweep.SweepAssessment:
    """Sweep the resolved output roots to their budget."""
    from scripts.lint import tmp_sweep

    roots = [root for root in roots if not copy_record.in_build_clone(Path(root))]
    if not roots:
        print("lint sweep: no target directory to sweep")
        return tmp_sweep.SkippedSweepAssessment()
    budget, source = budget_bytes(dict(os.environ), budget_config, repo)
    if budget is None:
        print(f"lint sweep: {source} must be a non-negative number of GiB", file=sys.stderr)
        return tmp_sweep.CompletedSweepAssessment(2)
    doc_budget = doc_index_bytes(lint_settings=lint_settings)
    if doc_budget is None:
        print(f"lint sweep: {DOC_INDEX_ENV} must be a non-negative number of MiB", file=sys.stderr)
        return tmp_sweep.CompletedSweepAssessment(2)
    uses = process_uses(roots, proc)
    if uses:
        root, use = next(iter(uses.items()))
        print(f"lint sweep: pid {use.pid} {use.how}; {root} skipped")
        return tmp_sweep.SkippedSweepAssessment()
    tree_depth = lint_settings.whole("sweep_max_tree_depth")
    trees = [tree for root in roots for tree in _build_trees(root, tree_depth, lint_settings=lint_settings)]
    locks = lock_trees(output_lock_trees(roots, trees))
    if isinstance(locks, TargetLockBusy):
        print(f"lint sweep: a cargo build holds {locks.path}; skipped")
        return tmp_sweep.SkippedSweepAssessment()
    try:
        doc_status = prune_doc_index(roots, doc_budget, dry_run, lint_settings=lint_settings)
        status = sweep(roots, trees, budget, source, dry_run, recent_minutes,
                       lint_settings=lint_settings, trim_recovery=trim_recovery, proc=proc)
        if status is WorkspaceSweepSkip.BUSY_TRIM:
            if doc_status:
                return tmp_sweep.CompletedSweepAssessment(doc_status)
            return tmp_sweep.SkippedSweepAssessment()
        return tmp_sweep.CompletedSweepAssessment(status or doc_status)
    finally:
        release(locks.held)


def run_command(argv: list[str]) -> int:
    """Run one typed command. A cleanup run can last longer than one version of the installed code (List 2901)."""
    if argv[:1] == ["--unused-folders"]:
        from scripts.production.gate import pin_checkout_code

        pin_checkout_code()
    return main(argv)


if __name__ == "__main__":
    sys.exit(run_command(sys.argv[1:]))
