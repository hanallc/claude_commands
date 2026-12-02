#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Measure build output and list folders for review.

The workspace assessment compares Cargo output with its configured budget.
The floor assessment measures available space and reports the shortfall.
Cargo output outside the declared forms goes on a manual review list.

The guard approves whole build folders from the declared forms.
The list orders these folders by their last recorded use.
Review the list and pass its SHA-256 to removal_guard.py to remove a folder.
The guard checks the folder, its maker, and its locks again at removal.

Use --target-dir to assess one named folder.
Use --floor-only to omit workspace assessment.
Use --dry-run to print the assessment without writing a list.
Use rebuilds --days N to report cold rebuild costs from the recorded history.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import hashlib
from heapq import heapify, heappop, heappush
import io
import json
import math
import os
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
from typing import TYPE_CHECKING, Literal, NoReturn, Protocol, TypeGuard, cast, overload, override

from scripts.alerts import switch
from scripts.message import send_budget, send_result, session_send
from scripts.message.session_send import session_send_argv
from scripts.lib import file_lock, process_group
from scripts.lib.file_lock import PROC_LOCKS as PROC_LOCKS
from scripts.lib import build_folders, conf, removal_guard
from scripts.lib.display_text import display_field
from scripts.lib.free_space import free_bytes as free_bytes
from scripts.lib.cancellation import CANCELLATION_SIGNALS
from scripts.lib.cargo_target_config import (
    NoCargoManifest,
    cargo_build_folder,
    cargo_folder_settings,
    cargo_home_folder,
)
from scripts.lib.process_failure import failure_detail
from scripts.lib.process_start import ProcessStart, Started, proc_table_start, process_start
from scripts.lib.user_zone import user_zone  # noqa: E402
if TYPE_CHECKING:
    from scripts.production import staff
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
from scripts.lib import copy_record
from scripts.lib.cargo_output import CargoOutputRoots, CargoOutputUnavailable, read_cargo_output_roots
from scripts.mac_test import floor_claims
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.lib.sizes import GIB, MIB, gib, mib

DAY_SECONDS = 86_400
BUDGET_ENV = "LINT_SWEEP_BUDGET_GIB"
BUDGET_KEY = "sweep_budget_gib"
DOC_INDEX_ENV = "LINT_SWEEP_DOC_INDEX_MIB"
DOC_DIR = "doc"
DOC_LOCK_NAME = ".lock"
# The cross-crate stores every rustdoc run reads and rewrites at its end.
MERGE_DIRS = ("search.index", "trait.impl", "type.impl")
TARGET_DIR_FLAG = "--target-dir"
# natedev's installed ~/.claude reflog first contains 2ae242c18 at this time:
# 1548db836 HEAD@{2026-11-05T03:31:36-05:00}: merge 1548db8365b32844fb8543dcaa73cfa14a2b8d20: Fast-forward
TARGET_OVERRIDE_RECORDER_CUT = datetime(2026, 11, 5, 8, 31, 36, tzinfo=UTC)
LOCK_NAMES = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")
PROC_DIR = "/proc"
# The kernel adds this to an exe, cwd or maps path whose file was removed.
DELETED_SUFFIX = " (deleted)"
# cargo runs a subcommand as `cargo-nextest nextest …`; a wrapper may rename argv[0].
NEXTEST_ARG = "nextest"
MAC_BUILD_PS = ("ps", "-axww", "-o", "pid=,ppid=,args=")
MAC_BUILD_PS_TIMEOUT = 10
MAC_TARGET_ARGUMENT = re.compile(rf"(?:^|\s){TARGET_DIR_FLAG}(?:=|\s+)(\S+)")
HASHED_DIRS = (".fingerprint", "build", "deps", "examples")
FINGERPRINT_DIR = ".fingerprint"
BUILD_DIR = "build"
# Cargo's newer layout keeps a build script unit in build/<package>/<hash>/, with this fingerprint folder inside.
UNIT_FINGERPRINT_DIR = "fingerprint"
INCREMENTAL_DIR = "incremental"
# The hashed directory a unit's own file stays in, and the directory, relative
# to the build tree, that cargo copies it up into.
COPY_DIRS = {"deps": "", "examples": "examples"}
DEP_INFO_SUFFIX = ".d"
# A dep-info file's first line starts with the output it describes.
# target/debug, target/<triple>/debug, target/<custom>/<triple>/debug.
FLOOR_KEY = "sweep_free_floor_gib"
BUILD_FLOOR_KEY = "sweep_build_floor_gib"
RECENT_KEY = "recent_minutes"
FLOOR_LOCK_ALERT_KEY = "floor_lock_alert_minutes"
FLOOR_ONLY_FLAG = "--floor-only"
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
RUSTC_INFO = ".rustc_info.json"
CACHE_TAG = scratch.CACHE_TAG
CARGO_TAG_LINE = scratch.CARGO_TAG_LINE
HASH_LENGTH = 16
HEX_DIGITS = frozenset("0123456789abcdef")

InodeKey = tuple[int, int]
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


@dataclass(frozen=True)
class FilesystemFloor:
    device: int
    probe_path: str
    floor_bytes: int
    targets: tuple[str, ...]
    root_device: bool
    legacy_history_safe: bool = True

    @property
    def key(self) -> str:
        return f"{os.major(self.device)}-{os.minor(self.device)}"

    @property
    def record_stem(self) -> str:
        return "floor" if self.root_device else f"floor-{self.key}"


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

    return tmp_sweep.state_dir() / "cargo-output-roots.json"


def _cargo_mapping_rows(rows: object) -> tuple[CargoOutputRoots, ...]:
    if not isinstance(rows, list):
        return ()
    mappings: list[CargoOutputRoots] = []
    for value in cast(list[object], rows):
        if not isinstance(value, dict):
            continue
        row = cast(dict[str, object], value)
        paths = [row.get(key) for key in ("workspace_root", "target_directory", "build_directory")]
        if all(isinstance(path, str) and os.path.isabs(path) for path in paths):
            mappings.append(CargoOutputRoots(*(Path(cast(str, path)) for path in paths)))
    return tuple(mappings)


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
    try:
        rows = cast(object, json.loads(cargo_output_cache_path().read_text()))
        if isinstance(rows, list):
            return CargoOutputIndex(_cargo_mapping_rows(cast(list[object], rows)))
        if isinstance(rows, dict):
            fields = cast(dict[str, object], rows)
            return CargoOutputIndex(_cargo_mapping_rows(fields.get("workspaces")),
                                    history=_cargo_mapping_rows(fields.get("history")))
    except (OSError, ValueError):
        pass
    return CargoOutputIndex()


def save_cargo_output_roots(index: CargoOutputIndex) -> None:
    path = cargo_output_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = saved_cargo_output_roots()
        merged = {item.workspace_root: item for item in saved.workspaces}
        history = set(saved.history) | set(index.history)
        current: set[Path] = set()
        for item in index.workspaces:
            if item.workspace_root in current:
                history.add(item)
                continue
            current.add(item.workspace_root)
            old = merged.get(item.workspace_root)
            if old is not None and old != item:
                history.add(old)
            merged[item.workspace_root] = item
        def rows(mappings: Sequence[CargoOutputRoots]) -> list[dict[str, str]]:
            return [{"workspace_root": str(item.workspace_root), "target_directory": str(item.target_directory),
                     "build_directory": str(item.build_directory)} for item in mappings]
        write_text_atomic(path, json.dumps({
            "workspaces": rows([item for _, item in sorted(merged.items())]),
            "history": rows(sorted(history, key=lambda item: (str(item.workspace_root), str(item.build_directory),
                                                               str(item.target_directory)))),
        }) + "\n")


def discover_cargo_outputs(roots: Sequence[str], *,
                           lint_settings: conf.ConfigRead) -> tuple[list[str], CargoOutputIndex]:
    """Map recorded step pairs first, then saved pairs. Protect every other target."""
    from scripts.buildlog import index as build_index

    known_trees: dict[str, list[str]] = {}
    checkouts: list[str] = []
    discovered = target_dirs(roots, lint_settings=lint_settings, known_trees=known_trees, checkouts=checkouts)
    recorded = recorded_output_roots(build_index.index_path(), store.host_name())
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
    """Natedev received the alert for this unreadable hold."""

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
    """Directories under root that hold a .fingerprint/ dir."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return _build_trees(root, lint_settings.whole("sweep_max_tree_depth"), lint_settings=lint_settings)


def _build_trees(root: str, depth: int, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    profile_markers: tuple[str, ...] = (FINGERPRINT_DIR,),
) -> list[str]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    trees: list[str] = []
    frontier = [root]
    for _ in range(depth + 1):
        next_frontier: list[str] = []
        for directory in frontier:
            check_mac_floor_reader()
            if directory != root and is_cargo_target(directory, lint_settings=lint_settings):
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
    try:
        with open(os.path.join(directory, CACHE_TAG), "rb") as handle:
            return CARGO_TAG_LINE in handle.read(512).decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False


def is_cargo_target(directory: str, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> bool:
    """Check whether Cargo built output in this directory."""
    return (os.path.isfile(os.path.join(directory, RUSTC_INFO))
            or (os.path.isfile(os.path.join(directory, CACHE_TAG)) and has_cargo_tag(directory)
                and bool(build_trees(directory, lint_settings=lint_settings))))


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


@dataclass(frozen=True)
class TargetLocksAcquired:
    held: list[int]


@dataclass(frozen=True)
class TargetLockBusy:
    path: str


def target_lock_paths(trees: list[str]) -> list[str]:
    """Cargo's locks and the style lock held between Cargo commands."""
    paths = [os.path.join(tree, name) for tree in trees for name in LOCK_NAMES]
    style_targets = {parent for tree in trees for parent in (Path(tree), *Path(tree).parents)
                     if parent.name == scratch.STYLE_TARGET_NAME}
    paths.extend(str(target / scratch.STYLE_LOCK_NAME) for target in sorted(style_targets))
    return paths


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
class UnobservedHolderStart:
    """The target record does not contain a process start identity."""


@dataclass(frozen=True)
class TargetUse:
    """A live process using a target directory, and how."""

    pid: int
    how: str
    start: ProcessStart | UnobservedHolderStart = field(default=UnobservedHolderStart(), compare=False)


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


def process_uses(targets: Sequence[str], proc: str = PROC_DIR) -> dict[str, TargetUse]:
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
        start = proc_table_start(pid, proc_root) if owners.identify_holders else UnobservedHolderStart()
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
            if data.get("pid") == pid and _finite_number(started) and started >= 0:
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
    from scripts.agents import worker_lifecycle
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
            records = [Path(arguments[index + 2]) for index, argument in enumerate(arguments[:-2])
                       if Path(argument).name == "detached_runs.py" and arguments[index + 1] == "supervise"]
            if records:
                owner = detached_owner(process.pid, records[0])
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
class PairedTrimDeferred:
    """The saved trim stays because one of its outputs is in use."""

    roots: tuple[str, ...]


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
            or not all(isinstance(value, int) and value >= 0 for value in counts) or not _finite_number(at)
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


def build_log_rows(paths: Iterable[Path], start: int = 0) -> Iterator[dict[str, object]]:
    """Read rows of each build-log file through store.locked_rows for rebuild evidence."""
    for path in paths:
        yield from store.locked_rows(path, start)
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


@contextmanager
def form_folder_locks(path: Path) -> Generator[str | build_folders.FreeFolderRemovalLease]:
    """Check existing leases, busy marks, and Cargo locks without adding files."""
    with build_folders.folder_removal_lease(path, children=True, wait=False) as lease:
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


def form_folder_use(path: Path, guard: removal_guard.RemovalGuard,
                    uses: Mapping[str, TargetUse] | None = None) -> str:
    """Give the reason that a whole build folder is in use, or an empty text.

    A caller that checks many folders passes one process scan for all of them in uses.
    """
    from scripts.lint import tmp_sweep

    target = str(path)
    if sys.platform == "darwin":
        settings = conf.read("mac_test")
        claims = floor_claims.read_claims(settings.number("probe_timeout_s"))
        if path.relative_to(guard.root).parts[0] in claims.repositories or claims.holds(
                target, MacMirrorRoot.read(settings).local_path()):
            return "a Mac claim protects this folder"
    elif build_hold_targets([target], {}):
        return "a build hold protects this folder"
    if use := tmp_sweep.live_entry_use(path):
        return use
    if sys.platform == "darwin":
        mac_use = mac_build_process_use(path)
        if isinstance(mac_use, BuildProcessScanUnavailable):
            return mac_use.reason
        if isinstance(mac_use, TargetUse):
            return f"pid {mac_use.pid} {mac_use.how}"
    elif use := (process_uses([target]) if uses is None else uses).get(target):
        return f"pid {use.pid} {use.how}"
    return ""


def form_last_used(path: Path, mtime: float) -> float:
    try:
        return max(mtime, (path / USE_STAMP).lstat().st_mtime)
    except FileNotFoundError:
        return mtime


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
        assess_whole_folder(guard, path, plan, "idle build folder")


def assess_whole_folder(guard: removal_guard.RemovalGuard, path: Path,
                        plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
                        uses: Mapping[str, TargetUse] | None = None) -> None:
    """List one whole folder that passes the guard, the folder locks and the use check."""
    try:
        with guard.check(path) as checked, form_folder_locks(path) as lease:
            checked.recheck()
            kept = lease if isinstance(lease, str) else form_folder_use(path, guard, uses)
            if kept:
                print(f"kept {str(path)!r}: {kept}")
                return
            size = directory_blocks(str(path))
            stamp = removal_guard.fingerprint(path, checked)
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_checked(checked, size, reason, stamp)
            print(f"would remove {path}: {gib(size)}" + ("" if reason == "idle build folder" else f" ({reason})"))
    except (OSError, removal_guard.Refused) as error:
        print(f"kept {path}: {removal_guard.single_line(error)}")


def remove_listed_output(row: removal_guard.ListedEntry, guard: removal_guard.RemovalGuard,
                         ) -> removal_guard.Removed | removal_guard.Kept:
    if row.path != row.anchor:
        return removal_guard.Kept("a whole build folder must match the selected path")
    path = str(row.path)
    settings = conf.read("lint")
    with guard.check(row.path) as checked, form_folder_locks(row.path) as lease:
        checked.recheck()
        if isinstance(lease, str):
            return removal_guard.Kept(lease)
        if reason := form_folder_use(row.path, guard):
            return removal_guard.Kept(reason)
        if form_last_used(row.path, checked.info.st_mtime) > row.assessed_ns / 1_000_000_000:
            return removal_guard.Kept("the build folder was used after assessment")
        row.verify(checked)
        account = remove_checked_entry(checked, lease)
        cause: Literal["budget take", "floor take", "finished worktree"] = (
            "floor take" if row.reason == "below the free-space floor"
            else "finished worktree" if row.reason == FINISHED_REASON else "budget take")
        extent = "partial" if account.failures else "whole"
        stamp_error = ""
        if account.removed and not account.failures:
            try:
                record_target_deletes([path], known_targets=[path], lint_settings=settings)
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


def directory_blocks(directory: str, seen: set[InodeKey] | None = None,
                     excluded: Collection[str] = ()) -> int:
    """Return disk blocks without counting an inode twice."""
    walk = CacheFolderWalk()
    counted: Collection[InodeKey] = () if seen is None else seen
    measurement = measure_directory(directory, walk, excluded, counted_inodes=counted)
    if seen is not None:
        seen.update(walk.first_folder)
    return measurement.unique_bytes


def measure_directory(directory: str, walk: CacheFolderWalk,
                      excluded: Collection[str] = (), *,
                      counted_inodes: Collection[InodeKey] = ()) -> DirectoryMeasurement:
    """Measure each inode once per folder and retain its first folder."""
    if directory in walk.folders:
        return DirectoryMeasurement(0, walk.folders[directory].folder_bytes)
    total = 0
    folder_total = 0
    frontier = [directory]
    while frontier:
        try:
            with os.scandir(frontier.pop()) as entries:
                listed = list(entries)
        except OSError:
            continue
        for entry in listed:
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.path not in excluded:
                    frontier.append(entry.path)
                continue
            key = (stat.st_dev, stat.st_ino)
            size = stat.st_blocks * 512
            first = key not in walk.first_folder
            if not walk.observe(key, directory, size):
                continue
            folder_total += size
            if first and key not in counted_inodes:
                total += size
    return DirectoryMeasurement(total, folder_total)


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


@dataclass
class TargetRootSearch:
    """One directory branch, with its targets and Cargo build-tree exclusions."""

    frontier: list[tuple[str, int]]
    owned_trees: set[str] = field(default_factory=set)
    targets: set[str] = field(default_factory=set)
    checkouts: list[str] = field(default_factory=list)
    known_trees: dict[str, list[str]] = field(default_factory=dict)


DISCOVERY_BRANCH_LEVELS = 3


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
    """Every cargo target directory under roots."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    found: set[str] = set()
    owned_trees: set[str] = set()
    search_depth = lint_settings.whole("sweep_floor_search_depth")
    tree_depth = lint_settings.whole("sweep_max_tree_depth")
    skipped = frozenset(lint_settings.words("sweep_floor_skip"))
    marker_names = frozenset(("Cargo.toml", RUSTC_INFO, CACHE_TAG))
    session = MAC_FLOOR_SESSION.get()

    def visit(search: TargetRootSearch, directory: str, depth: int) -> None:
        check_mac_floor_reader()
        if directory in search.owned_trees:
            return
        children: list[os.DirEntry[str]] = []
        markers: set[str] = set()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name == GIT_DIR:
                            markers.add(GIT_DIR)
                        if name not in skipped:
                            children.append(entry)
                    elif name in marker_names and entry.is_file():
                        markers.add(name)
        except OSError:
            # Marker reads can still succeed when the directory cannot be listed.
            markers.update(name for name in marker_names if os.path.isfile(os.path.join(directory, name)))
            git_directory = os.path.join(directory, GIT_DIR)
            if os.path.isdir(git_directory) and not os.path.islink(git_directory):
                markers.add(GIT_DIR)
        if "Cargo.toml" in markers:
            search.checkouts.append(directory)
        if RUSTC_INFO in markers or (CACHE_TAG in markers and has_cargo_tag(directory)):
            trees = _build_trees(directory, tree_depth, lint_settings=lint_settings)
            if RUSTC_INFO in markers or trees:
                target = os.path.realpath(directory)
                search.targets.add(target)
                search.known_trees[target] = trees
                # Exclude Cargo build trees when searching for nested targets.
                depth = 0
                search.owned_trees.update(trees)
                if directory in search.owned_trees:
                    return
        if depth < search_depth:
            # Style keeps its cache under .git. Do not search Git objects.
            retained = os.path.join(directory, GIT_DIR, scratch.STYLE_TARGET_NAME)
            if (GIT_DIR in markers
                    and not os.path.islink(retained) and is_cargo_target(retained, lint_settings=lint_settings)):
                search.targets.add(os.path.realpath(retained))
            search.frontier.extend((entry.path, depth + 1) for entry in children if entry.path not in search.owned_trees)

    def search_branch(search: TargetRootSearch) -> TargetRootSearch:
        token = MAC_FLOOR_SESSION.set(session)
        try:
            while search.frontier:
                directory, depth = search.frontier.pop()
                visit(search, directory, depth)
            return search
        finally:
            MAC_FLOOR_SESSION.reset(token)

    def collect(search: TargetRootSearch) -> None:
        found.update(search.targets)
        owned_trees.update(search.owned_trees)
        if isinstance(known_trees, dict):
            known_trees.update(search.known_trees)
        if isinstance(checkouts, list):
            checkouts.extend(search.checkouts)

    # Branches share no directory traversal state. Preserve the depth from each configured root.
    with ThreadPoolExecutor(max_workers=lint_settings.whole("sweep_discovery_workers")) as workers:
        for root in roots:
            search = TargetRootSearch([(os.path.expanduser(root), 0)], set(owned_trees))
            for _ in range(DISCOVERY_BRANCH_LEVELS):
                frontier, search.frontier = search.frontier, []
                for directory, depth in frontier:
                    visit(search, directory, depth)
            collect(search)
            branches = (TargetRootSearch([branch], set(search.owned_trees)) for branch in search.frontier)
            for result in workers.map(search_branch, branches):
                collect(result)
    return sorted(found)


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


def floor_setting_key(keys: Collection[str], base: str, host: str) -> str:
    override_key = f"{base}.{conf.host_key_name(host)}"
    return override_key if override_key in keys else base


def floor_bytes(values: dict[str, str], host: str) -> tuple[int | None, str | None]:
    """The free-space floor and the key it came from: (None, None) when none is
    set, (None, key) when its value is malformed."""
    key = floor_setting_key({key for key, value in values.items() if value}, FLOOR_KEY, host)
    if value := values.get(key):
        return size_bytes(value, GIB), key
    return None, None


def floor_record_path() -> Path:
    from scripts.lint import tmp_sweep

    filesystem = FLOOR_FILESYSTEM.get()
    stem = filesystem.record_stem if isinstance(filesystem, FilesystemFloor) else "floor"
    return tmp_sweep.state_dir() / f"{stem}.json"


def _finite_number(value: object) -> TypeGuard[int | float]:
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
            if _finite_number(at) and now - DAY_SECONDS <= at <= now}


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
    if not _finite_number(measured) or not _finite_number(free) or not _finite_number(caches):
        return NoFloorRecord()
    if alert is not None and not _finite_number(alert):
        return NoFloorRecord()
    if push is not None and not _finite_number(push):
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
            if _finite_number(started):
                lock_alert = DeliveredFloorLockAlert(pid, float(started))
            observed = saved.get("first_observed_at")
            delivered = saved.get("alert_delivered")
            if _finite_number(observed) and observed >= 0 and isinstance(delivered, bool):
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
            rearm = AboveRearmLine(float(since)) if _finite_number(since) else BelowRearmLine()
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
        recommendation = recommendation.removesuffix(".") + "; the natedev session lists every folder."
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
    command = session_send_argv(session, lint_settings=lint_settings) + crossing_send_argv(repeat)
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
    """Send the phone channel independently of the natedev receipt."""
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
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> FloorChannelOutcome:
    """Send the natedev message and return its channel outcome."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    plan = BUILD_LIST.get()
    if isinstance(plan, removal_guard.RemovalList):
        message += f"\nRemoval list: {plan.publish()}"
    filesystem = FLOOR_FILESYSTEM.get()
    if isinstance(filesystem, FilesystemFloor) and not filesystem.root_device:
        message = f"Filesystem {filesystem.key} at {filesystem.probe_path}:\n{message}"
    return send_holder_message("natedev", message, repeat=repeat, lint_settings=lint_settings)


def retire_floor_fall(identity: str, *, machine: FloorMachine,
                      lint_settings: conf.ConfigRead) -> bool:
    """Retire the fall key on natedev, where silence keeps both machines' pushes."""
    from scripts.notify import silence

    command = session_send.send_argv("retire", "--to", "user", "--from", "disk_floor", "--key", f"phone:{identity}")
    if machine is FloorMachine.MAC:
        remote = ('"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/message/send.py" '
                  + shlex.join(command[2:]))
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


from scripts.message import sessions


@dataclass(frozen=True)
class BuildHoldTarget:
    """A target reserved for a named build hold holder, including between steps."""

    holder: str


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
    """Protect session workspaces and recently written build trees without reading build output."""
    from scripts.build_hold import build_hold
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
            index = OUTPUT_ROOTS.get()
            mapped_hold = any(
                any(folder == mapping.workspace_root or folder.is_relative_to(mapping.workspace_root)
                    for folder in folders)
                for position in index.output_owners.get(Path(root), ())
                for mapping in (index.workspaces[position],))
            if mapped_hold or any(Path(root).resolve().is_relative_to(folder) for folder in folders):
                protected[root] = BuildHoldTarget(holder.name)
                continue
            if root not in known_trees:
                known_trees[root] = _build_trees(root, tree_depth, lint_settings=lint_settings)
            own_delete = own_deletes.get(str(Path(root).resolve()), float("-inf"))
            paths = [os.path.join(root, USE_STAMP)]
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
    CHANGED = "the Cargo group changed after the scan"
    REPOSITORY_BUSY = "a run or claim prevents further removal in this repository"


# Tests keep scratch checkouts in CARGO_TARGET_TMPDIR. The trim keeps that folder: the guard never removes Git work.
MAC_TARGET_TMP_DIR = "tmp"
MAC_LOOSE_CARGO_DIRS = (FINGERPRINT_DIR, "build", "deps", INCREMENTAL_DIR)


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
    for repo in mac_child_directories(build):
        check_mac_floor_reader()
        if repo.name in build_folders.BUILD_ROOT_EXCEPTIONS:
            continue
        outputs.extend(mac_repository_build_outputs(repo, build))
    return outputs


def mac_mirror_output(checkout: Path, mirror: Path) -> tuple[MacBuildOutput, ...]:
    target = checkout / "target"
    if (removal_guard.is_real_directory(checkout) and build_folders.has_mac_mirror_mark(checkout)
            and removal_guard.is_real_directory(target)):
        return (MacBuildOutput(target, checkout.name, MacOutputLocation.MIRROR, mirror),)
    return ()


def mac_repository_build_outputs(repo: Path, build: Path) -> list[MacBuildOutput]:
    # A legacy target can sit directly under ~/build.
    if (repo / RUSTC_INFO).is_file() and not (repo / RUSTC_INFO).is_symlink():
        return [MacBuildOutput(repo, repo.name, MacOutputLocation.BUILD, build)]
    outputs: list[MacBuildOutput] = []
    for unit in mac_child_directories(repo):
        if unit.name == "main":
            outputs.append(MacBuildOutput(unit, repo.name, MacOutputLocation.BUILD, build))
            continue
        for folder in mac_child_directories(unit):
            form = build_folders.parse_resolved_form(folder, build)
            if isinstance(form, build_folders.WorktreeOutput):
                outputs.append(MacBuildOutput(folder, repo.name, MacOutputLocation.BUILD, build))
            elif isinstance(form, build_folders.BuildCopy):
                target = folder / "target"
                if removal_guard.is_real_directory(target) and is_cargo_target(str(target)):
                    outputs.append(MacBuildOutput(target, repo.name, MacOutputLocation.NUMBERED_COPY, build))
    return outputs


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
            if _finite_number(run):
                last_use = max(last_use, run)
    return MacOutputObservation(removal_guard.identity(checked.info), accessed, last_use, tuple(sorted(locks)))


@contextmanager
def mac_output_locks(outputs: Mapping[MacBuildOutput, MacOutputObservation],
                     ) -> Generator[dict[Path, build_folders.FreeFolderRemovalLease] | MacOutputRemoval]:
    """Hold the folder leases, busy marks, and all existing output locks."""
    paths = {output.path for output in outputs}
    folders = set(paths)
    build = Path.home().resolve() / "build"
    for output in outputs:
        if output.location in (MacOutputLocation.BUILD, MacOutputLocation.NUMBERED_COPY):
            folders.update(parent for parent in output.path.parents if parent != build and parent.is_relative_to(build))
    leases: dict[Path, build_folders.FreeFolderRemovalLease] = {}
    with ExitStack() as resources:
        for folder in sorted(folders):
            lease = resources.enter_context(build_folders.folder_removal_lease(
                folder, children=folder in paths, wait=False))
            if isinstance(lease, build_folders.RefusedRemovalLease):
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
    """Keep the folders when another process uses one of them; one lsof and one ps read serve all of them."""
    from scripts.lint import tmp_sweep

    if not paths:
        return False
    uses = tmp_sweep.lsof_paths(tuple(str(path) for path in paths), require_complete=True)
    if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
        return True
    if any(Path(name).is_relative_to(path)
           and (not entries or any(Path(name).is_relative_to(entry) for entry in entries)
                or how == tmp_sweep.WORKS_IN and any(entry.is_relative_to(name) for entry in entries))
           and (pid != os.getpid() or how == tmp_sweep.WORKS_IN)
           for path in paths for name, pid, how in uses.paths):
        return True
    if sys.platform != "darwin":
        return False
    processes = read_mac_process_table()
    return any(not isinstance(mac_process_table_use(processes, path), NoBuildProcessUse) for path in paths)


def remove_mac_output_entries(output: MacBuildOutput, observed: MacOutputObservation,
                              paths: Sequence[Path], lease: build_folders.FreeFolderRemovalLease | LeasedCargoGroup,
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
        if mac_output_in_use(output.path, entries=paths):
            return MacOutputRemoval.IN_USE
        for entry in checked:
            check_mac_floor_reader()
            result = remove_checked_entry(entry, lease)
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


MacGroupRemoval = Callable[
    [MacBuildOutput, MacOutputObservation, Group, Sequence[Path]], ConfirmedDeletion | MacOutputRemoval]


def remove_mac_trim_group(output: MacBuildOutput, observed: MacOutputObservation,
                          group: Group, paths: Sequence[Path]) -> ConfirmedDeletion | MacOutputRemoval:
    if not group_unchanged(group):
        return MacOutputRemoval.CHANGED
    return remove_mac_output_entries(output, observed, paths, LeasedCargoGroup.MAC_OUTPUT)


def trim_mac_outputs(outputs: Mapping[MacBuildOutput, MacOutputObservation], budget: int, recent_minutes: float,
                     *, cause: Literal["budget take", "floor take"], lint_settings: conf.ConfigRead,
                     stop: Callable[[], bool], remove_group: MacGroupRemoval = remove_mac_trim_group) -> MacTrimOutcome:
    """Remove one Cargo group at a time until the outputs meet their budget; each output that freed space gets a row."""
    freed_by_output: dict[MacBuildOutput, int] = {}
    try:
        return _trim_mac_outputs(outputs, budget, recent_minutes, freed_by_output, lint_settings=lint_settings,
                                 stop=stop, remove_group=remove_group)
    finally:
        for output, bytes_freed in freed_by_output.items():
            if bytes_freed:
                _ = record_sweep_removal(str(output.path), cause, bytes_freed, "partial", time.time())


def _trim_mac_outputs(outputs: Mapping[MacBuildOutput, MacOutputObservation], budget: int, recent_minutes: float,
                      freed_by_output: dict[MacBuildOutput, int], *, lint_settings: conf.ConfigRead,
                      stop: Callable[[], bool], remove_group: MacGroupRemoval) -> MacTrimOutcome:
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
    reached_floor = False
    for output, group in groups:
        if left <= budget:
            break
        reached_floor = stop()
        if reached_floor:
            break
        paths = tuple(Path(path) for path in sorted(set(group.entries), key=fingerprint_first)
                      if path in group.observed)
        if not paths:
            continue
        result = remove_group(output, outputs[output], group, paths)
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
        left -= freed_by(group, scans[output], remaining[output]).bytes
    if left > budget and not reached_floor and not failures:
        print(f"lint sweep: over budget: {left} bytes, budget {budget} bytes")
    return MacTrimOutcome(ConfirmedDeletion(freed, failures, removed), left)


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
                _ = mirror_lease.enter_context(build_folders.mac_mirror_hold(checkout, build_folders.MacMirrorHold.UPGRADE,
                    root=checkout.parent))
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
                                          lint_settings=lint_settings, stop=lambda: time.monotonic() >= deadline)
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

    @property
    def status(self) -> int:
        return self.assessment.status


def mac_repository_is_held(outputs: Sequence[MacBuildOutput], names: frozenset[str],
                           claims: floor_claims.ClaimSnapshot, policy: MacFloor) -> bool:
    """Protect all outputs of a repository with a claim or a busy mirror."""
    if "*" in claims.repositories or names & claims.repositories:
        return True
    if any(mirror.name in names for mirror in policy.busy_mirrors):
        return True
    return (any(claims.holds(str(output.path), policy.mirror) for output in outputs)
            or mac_outputs_in_use([output.path for output in outputs]))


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
    try:
        with build_folders.mac_mirror_hold(mirror, build_folders.MacMirrorHold.SHARED, root=mirror.parent) as group:
            if isinstance(group, int):
                os.set_inheritable(group, True)
                descriptors = tuple(dict.fromkeys((*floor_claims.inherited_mirror_descriptors(), group)))
                os.environ[floor_claims.MIRROR_LEASE_FDS] = ",".join(map(str, descriptors))
            os.execvp(argv[0], argv)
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

    aliases = {key.removeprefix("repo_word."): value
               for key, value in conf.read_or_repository("build_folders").values().items()
               if key.startswith("repo_word.")}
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
        if dry_run:
            for output in outputs:
                if output.location is not MacOutputLocation.NUMBERED_COPY:
                    print(f"lint sweep: the floor lists {output.path}, last used {when(last_use)}")
            continue
        try:
            result = cull_mac_repository(repository, outputs, names(repository), policy, settings,
                                         last_use, cutoff, recent_minutes, lint_settings, floor_reached, busy)
            if isinstance(result, RefreshedMacRepositoryAge):
                heappush(idle, (result.last_use, repository))
                continue
            deletion = result.deletion if isinstance(result, MacWholeFolderRemoved) else result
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
    return FloorOutcome(tmp_sweep.CompletedSweepAssessment(int(bool(failures) and free < floor)),
                        removed, before, free, len(busy), held_targets=tuple(sorted(busy)),
                        targets=SearchedFloorTargets(str(output.path) for output in targets
                                                     if output.location is not MacOutputLocation.NUMBERED_COPY))


def cull_mac_repository(
    repository: str, outputs: Sequence[MacBuildOutput], names: frozenset[str], policy: MacFloor, settings: MacCullSettings,
    last_use: float, cutoff: float, recent_minutes: float, lint_settings: conf.ConfigRead, floor_reached: Callable[[], bool],
    busy: set[str],
) -> ConfirmedDeletion | RefreshedMacRepositoryAge | MacWholeFolderRemoved:
    """Release the repository's lease after each removal."""
    mirrors = {policy.mirror / name for name in names if Path(name).name == name}
    removable = [output for output in outputs if output.location is not MacOutputLocation.NUMBERED_COPY]
    available = list(outputs)
    timeout = settings.configuration.number("probe_timeout_s")

    def repository_is_held() -> bool:
        claims = floor_claims.read_claims(timeout)
        held = mac_repository_is_held(available, names, claims, policy)
        if held:
            busy.update(str(output.path) for output in available)
        return held

    @contextmanager
    def group_lease() -> Generator[bool]:
        with mac_floor_mirror_leases(mirrors) as acquired:
            if not acquired:
                busy.update(str(output.path) for output in available)
            yield acquired

    def remove_group(output: MacBuildOutput, observed: MacOutputObservation, group: Group,
                     paths: Sequence[Path]) -> ConfirmedDeletion | MacOutputRemoval:
        with group_lease() as acquired:
            if not acquired:
                return MacOutputRemoval.REPOSITORY_BUSY
            with mac_output_locks({output: observed}) as locked:
                if isinstance(locked, MacOutputRemoval) or observe_mac_output(output).locks != observed.locks:
                    busy.add(str(output.path))
                    return MacOutputRemoval.REPOSITORY_BUSY
                if repository_is_held():
                    return MacOutputRemoval.REPOSITORY_BUSY
                return remove_mac_trim_group(output, observed, group, paths)

    def trim_recent(observations: Mapping[MacBuildOutput, MacOutputObservation]) -> ConfirmedDeletion:
        configuration = settings.configuration
        values = configuration.values()
        keys = (f"mac_budget_gib.{name}" for name in (repository, *sorted(names)))
        key = next((key for key in keys if key in values), "mac_budget_gib")
        budget = int(configuration.number(key) * GIB)
        return trim_mac_outputs(observations, budget, recent_minutes, cause="floor take", lint_settings=lint_settings,
                                stop=floor_reached, remove_group=remove_group).deletion

    build = Path.home().resolve() / "build"

    def repository_outputs() -> list[MacBuildOutput]:
        current = [item for mirror in sorted(mirrors) for item in mac_mirror_output(mirror, policy.mirror)]
        if not build.is_symlink():
            for name in sorted(names - build_folders.BUILD_ROOT_EXCEPTIONS):
                repo = build / name
                if repo.parent == build and removal_guard.is_real_directory(repo):
                    current.extend(mac_repository_build_outputs(repo, build))
        return current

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
            with mac_output_locks(observed) as locked:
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
                result = remove_mac_output_entries(output, checked[output], (output.path,), locked[output.path])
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


def output_device(path: str) -> int:
    return os.stat(path).st_dev


def filesystem_floors(floor: int, targets: Sequence[str], *, lint_settings: conf.ConfigRead) -> list[FilesystemFloor]:
    settings = lint_settings.settings
    live_keys = settings.keys() if isinstance(settings, dict) else ()
    build_key = floor_setting_key(live_keys, BUILD_FLOOR_KEY, socket.gethostname())
    fixed_floor = build_key in live_keys
    key = build_key if fixed_floor else "sweep_free_floor_percent"
    origin = lint_settings.origin(key, float)
    upper = sys.float_info.max / GIB if fixed_floor else 100
    if not isinstance(origin, conf.UsableLiveValue) or not 0 <= origin.value <= upper:
        requirement = "a live non-negative number of GiB" if fixed_floor else "a live number from 0 to 100"
        raise conf.Unusable(f"lint.conf: {key} must be {requirement}")
    home = os.path.expanduser("~")
    root_device = output_device(home)
    devices: dict[int, list[str]] = {root_device: []}
    probes = {root_device: home}
    for path in (*targets, *lint_settings.words("sweep_ci_targets")):
        path = os.path.realpath(os.path.expanduser(path))
        if not os.path.isdir(path):
            continue
        try:
            device = output_device(path)
        except FileNotFoundError:
            continue
        _ = devices.setdefault(device, [])
        _ = probes.setdefault(device, path)
        if path in targets:
            devices[device].append(path)
    floors: list[FilesystemFloor] = []
    for device, device_targets in devices.items():
        probe = probes[device]
        if device == root_device:
            threshold = floor
        elif fixed_floor:
            threshold = int(origin.value * GIB)
        else:
            usage = os.statvfs(probe)
            threshold = int(usage.f_blocks * usage.f_frsize * origin.value / 100)
        floors.append(FilesystemFloor(device, probe, threshold, tuple(device_targets), device == root_device,
                                      len(devices) == 1))
    return floors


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
        phone_pending = phone_due and disk_floor_channels() is FloorAlertChannels.NATEDEV_AND_PHONE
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
                    f"Cleanup removed {gib(removed)}." if removed else "The cleanup run freed nothing.",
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
            delivery = (send_floor_alert(message, repeat=repeat, lint_settings=lint_settings) if allowed
                        else FloorChannelOutcome.SWITCHED_OFF)
            save_delivery(FloorAlertDelivery(delivery, FloorChannelOutcome.NOT_ATTEMPTED))
        if phone_pending and identity_saved and isinstance(crossing, OpenPhoneCrossing):
            phone = fit_disk_floor_push(free, phone_floor, choices, lint_settings=lint_settings, machine=machine)
            if not switch.allowed(DISK_FLOOR_ALERT):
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


def size_bytes(raw: str, unit: int) -> int | None:
    """raw as a non-negative number of units, in bytes; None for anything else."""
    try:
        value = float(raw)
    except ValueError:
        return None
    return int(value * unit) if math.isfinite(value) and value >= 0 else None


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
        if (_finite_number(at) and isinstance(path, str) and os.path.isabs(path)
                and cause in ("budget take", "floor take")):
            events.append(SweepRemoval(float(at), path, cast(RebuildCause, cause)))
    return events


def record_sweep_removal(target: str,
                         cause: Literal["budget take", "floor take", "abandoned session", "finished worktree", "copy release"],
                         bytes_freed: int, extent: Literal["whole", "partial"], at: float) -> bool:
    """One build-log row per target take, including when stdout is discarded."""
    from scripts.buildlog import record

    try:
        record.sweep_trim(os.path.abspath(target), bytes_freed, extent, cause, at)
    except OSError as error:
        print(f"lint sweep: could not record removal of {target}: {error}", file=sys.stderr)
        return False
    return True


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


def read_rebuild_evidence(root: Path) -> RebuildEvidence:
    """Read steps and trims together, without creating or refreshing the build-log index."""
    paths = sorted((root / "natedev").glob("????-??.jsonl"))
    if not paths:
        raise ValueError(f"no natedev build log under {root}")
    steps: list[RebuildStep] = []
    trims: list[SweepRemoval] = []
    seen: set[str] = set()
    for row in build_log_rows(paths):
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
        if not _finite_number(seconds):
            seconds = row.get("duration_s")
        workspace = row.get("worktree")
        workspace = workspace if isinstance(workspace, str) and workspace else folder
        steps.append(RebuildStep(os.path.normpath(folder), os.path.normpath(workspace), started, ended,
                                 int(crates) if _finite_number(crates) else 0,
                                 max(0.0, float(seconds)) if _finite_number(seconds) else 0.0))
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


def rebuilds_main(argv: list[str]) -> int:
    lint_settings = conf.read("lint")
    if len(argv) != 2 or argv[0] != "--days" or not argv[1].isdigit() or int(argv[1]) <= 0:
        print("usage: sweep.py rebuilds --days N (N must be a positive integer)", file=sys.stderr)
        return 2
    days = int(argv[1])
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


FINISHED_REASON = "finished build folder"


FINISHED_WORKTREE_REASON = "finished worktree"


@dataclass(frozen=True)
class FinishedWorktree:
    """A finished worktree of a unit, with what the check before its removal needs."""

    source: Path
    unit_folder: Path
    path: Path


class _FinishedWorktreeRule(Protocol):
    def finished_unit_worktrees(self, source: Path, unit_folder: Path, unit: str, snapshot: staff.StaffSnapshot, *,
                                keep_unstarted: bool = False) -> tuple[Path, ...]: ...


def finished_worktree_rule() -> _FinishedWorktreeRule:
    """Load the rule of scripts/worktree/finished_worktrees.py, whose imports lead back to this module."""
    from importlib import import_module

    return cast(_FinishedWorktreeRule, cast(object, import_module("scripts.worktree.finished_worktrees")))


def finished_worktree_rows(plan: removal_guard.RemovalList | removal_guard.ListMode) -> list[FinishedWorktree]:
    """List the finished worktrees of each unit under the worktree root."""
    from scripts.production import staff as staff_record
    from scripts.worktree import worktree_records

    finished_worktrees = finished_worktree_rule()
    root = copy_record.worktree_root()
    if not removal_guard.is_real_directory(root):
        return []
    try:
        snapshot = staff_record.snapshot()
    except staff_record.StaffAbsent:
        return []
    except (OSError, ValueError, staff_record.StaffRefused) as error:
        print(f"kept every finished worktree: {removal_guard.single_line(error)}")
        return []
    units = {row.name for row in snapshot.rows if row.kind == "unit"}
    rows: list[FinishedWorktree] = []
    for repository in sorted(root.iterdir()):
        if repository.name.startswith(".") or not removal_guard.is_real_directory(repository):
            continue
        try:
            source = worktree_records.main_checkout_for_word(repository.name)
        except (OSError, ValueError):
            continue
        for unit_folder in sorted(repository.iterdir()):
            if unit_folder.name not in units or not removal_guard.is_real_directory(unit_folder):
                continue
            try:
                finished = finished_worktrees.finished_unit_worktrees(
                    source, unit_folder, unit_folder.name, snapshot, keep_unstarted=True)
            except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused) as error:
                print(f"kept the worktrees of {unit_folder}: {removal_guard.single_line(error)}")
                continue
            for path in finished:
                rows.append(FinishedWorktree(source, unit_folder, path))
                print(f"kept for a manual removal list: {path} (sweep, {FINISHED_WORKTREE_REASON})")
                if isinstance(plan, removal_guard.RemovalList):
                    _ = plan.add_manual(removal_guard.Tool.BUILD, path, path, 0, FINISHED_WORKTREE_REASON)
    return rows


def remove_finished_worktree(row: FinishedWorktree) -> int:
    """Check the worktree again with a new staff record, then remove it with git worktree remove.

    git worktree remove refuses a changed worktree. The staff record is read again because a unit can take the
    worktree as its home after the list is made.
    """
    from scripts.production import staff as staff_record
    from scripts.worktree import worktree_records

    try:
        still = finished_worktree_rule().finished_unit_worktrees(
            row.source, row.unit_folder, row.unit_folder.name, staff_record.snapshot(), keep_unstarted=True)
    except (OSError, ValueError, subprocess.SubprocessError, worktree_records.Refused, staff_record.StaffAbsent,
            staff_record.StaffRefused) as error:
        print(f"kept {str(row.path)!r}: {removal_guard.single_line(error)}")
        return 1
    if row.path not in still:
        print(f"kept {str(row.path)!r}: it is no longer a finished worktree")
        return 0
    size = directory_blocks(str(row.path))
    result = worktree_records.git(row.source, "worktree", "remove", str(row.path), check=False)
    if result.returncode:
        print(f"kept {str(row.path)!r}: git worktree remove: {removal_guard.single_line(result.stderr)}")
        return 1
    print(f"removed worktree {str(row.path)!r}")
    return 0 if record_sweep_removal(str(row.path), "finished worktree", size, "whole", time.time()) else 1


def worktree_removed(form: build_folders.WorktreeOutput) -> bool:
    """Check that the worktree of an output folder is gone while its repository folder stays."""
    repository = copy_record.worktree_root() / form.repo
    return (not form.unit.startswith(".") and removal_guard.is_real_directory(repository)
            and not os.path.lexists(repository / form.unit / form.short_name))


@dataclass(frozen=True)
class FinishedNumberedCopy:
    """A numbered copy selected for the guarded removal check."""

    path: Path


@dataclass(frozen=True)
class FinishedBuildFolders:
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
        if isinstance(form, build_folders.WorktreeOutput) and worktree_removed(form):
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
    from scripts.lib import build_copies

    path = str(row.path)
    status = 0
    try:
        size = directory_blocks(path)
        try:
            _ = build_copies.remove_numbered_copy(row.path, unused_before=cutoff)
        except build_copies.CopyGitFailure as error:
            print(f"kept Git entry for {path!r}: {removal_guard.single_line(error)}")
            status = 1
    except build_copies.CopyNoLongerExpired as error:
        print(f"kept {path!r}: {error}")
        return 0
    except (build_copies.BuildFolderInUse, OSError, subprocess.SubprocessError) as error:
        print(f"kept {path!r}: {removal_guard.single_line(error)}")
        return 1
    print(f"removed numbered copy {path!r}")
    return status if record_sweep_removal(path, "copy release", size, "whole", time.time()) else 1


def sweep_unused_folders(dry_run: bool, *, now: float, lint_settings: conf.ConfigRead) -> int:
    """List expired build folders, finished worktree output and finished worktrees for review.

    Output is finished at once when its worktree is removed. Other folders expire by their use stamp.
    With removal.mode=remove, remove free finished output, finished worktrees, and idle numbered copies.
    """
    _ = lint_settings
    root = build_folders.build_root()
    settings = conf.read_or_repository("build_folders")
    cutoff = now - settings.whole("folders.unused_days") * 86400
    plan = removal_guard.ListMode.PRINT_ONLY if dry_run else removal_guard.RemovalList(removal_guard.Tool.BUILD)
    finished = finished_build_folders(root, plan, cutoff) if removal_guard.is_real_directory(root) else FinishedBuildFolders()
    worktree_rows = finished_worktree_rows(plan)
    if not isinstance(plan, removal_guard.RemovalList):
        return 0
    listing = plan.publish()
    print(f"removal list: {listing}")
    if not (finished.worktree_outputs or finished.numbered_copies or worktree_rows) or settings.text("removal.mode") != "remove":
        return 0
    # The published list is the record of each removal, and it exists before the first removal.
    status = (removal_guard.remove_list(listing, hashlib.sha256(listing.read_bytes()).hexdigest())
              if finished.worktree_outputs else 0)
    # A removed worktree makes its build output finished; the next sweep removes that output.
    for row in worktree_rows:
        status |= remove_finished_worktree(row)
    for copy in finished.numbered_copies:
        status |= remove_finished_numbered_copy(copy, cutoff=cutoff)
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


def main(argv: list[str]) -> int:
    if argv == ["--switch-removal-list"]:
        return switch_removal_list()
    if argv and argv[0] == "rebuilds":
        return rebuilds_main(argv[1:])
    if argv in (["--unused-folders"], ["--unused-folders", "--dry-run"]):
        return sweep_unused_folders(len(argv) == 2, now=time.time(), lint_settings=conf.read("lint"))
    if argv[:1] == [MAC_FLOOR_WORKER_FLAG]:
        token = MAC_FLOOR_SESSION.set(MacFloorSession(sys.stdin.fileno()))
        try:
            return assess_and_report(argv[1:])
        except MacFloorReaderCancelled:
            return 129
        finally:
            MAC_FLOOR_SESSION.reset(token)
    if argv[:1] == [MAC_FLOOR_DEADLINE_FLAG]:
        sweep_args = argv[2:]
        mac_floor = FLOOR_ONLY_FLAG in sweep_args and ("--host", "mac") in zip(sweep_args, sweep_args[1:])
        if not (mac_floor and os.environ.get("SSH_TTY") and sys.stdin.isatty()):
            print(f"lint sweep: {MAC_FLOOR_DEADLINE_FLAG} requires a Mac floor sweep over SSH", file=sys.stderr)
            return 2
        try:
            expires_at = float(argv[1])
        except ValueError:
            expires_at = math.nan
        if not math.isfinite(expires_at):
            print(f"lint sweep: {MAC_FLOOR_DEADLINE_FLAG} needs a finite Unix time", file=sys.stderr)
            return 2
        try:
            command = [sys.executable, "-u", __file__, MAC_FLOOR_WORKER_FLAG, *sweep_args]
            return supervise_mac_floor(command, expires_at - time.time())
        except OSError as error:
            print(f"lint sweep: {removal_guard.single_line(error)}", file=sys.stderr)
            return 1
    return assess_and_report(argv)


def assess_and_report(argv: list[str]) -> int:
    if "--dry-run" in argv:
        return assess(argv)
    plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
    token = BUILD_LIST.set(plan)
    try:
        status = assess(argv)
        check_mac_floor_reader()
        if plan.rows or ("--host", "mac") not in zip(argv, argv[1:]):
            plan.report()
        return status
    except InterruptedError:
        raise
    except (OSError, removal_guard.Refused) as error:
        print(f"lint sweep: {removal_guard.single_line(error)}", file=sys.stderr)
        return 1
    finally:
        BUILD_LIST.reset(token)


def assess(argv: list[str]) -> int:
    from scripts.lint import tmp_sweep

    dry_run = False
    floor_only = False
    host = ""
    target_dir: str | None = None
    args = iter(argv)
    for arg in args:
        if arg == "--dry-run":
            dry_run = True
        elif arg == FLOOR_ONLY_FLAG:
            floor_only = True
        elif arg == "--host":
            host = next(args, "")
            if host not in ("mac", "natedev"):
                print("lint sweep: --host must be mac or natedev", file=sys.stderr)
                return 2
        elif arg == TARGET_DIR_FLAG:
            target_dir = next(args, None)
            if target_dir is None:
                print(f"lint sweep: {TARGET_DIR_FLAG} needs a directory", file=sys.stderr)
                return 2
        else:
            print(f"lint sweep: unknown argument {arg}", file=sys.stderr)
            return 2
    if host == "mac":
        if not floor_only:
            print("lint sweep: --host mac requires --floor-only", file=sys.stderr)
            return 2
        try:
            with conf.diagnostics(report=False):
                mac_settings = conf.read("mac_test")
                cull = MacCullSettings.read(mac_settings)
                mirror_root = MacMirrorRoot.read(mac_settings)
                mac_floor, mac_roots = mac_floor_settings(mac_settings, mirror_root=mirror_root)
                lint_settings = conf.read("lint")
                timeout = mac_settings.number("probe_timeout_s")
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
        if floor_only:
            print(f"lint sweep: {TARGET_DIR_FLAG} does not go with {FLOOR_ONLY_FLAG}", file=sys.stderr)
            return 2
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


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
