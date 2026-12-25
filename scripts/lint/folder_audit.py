#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Find loose folders in ~/rust, ~/rust/scratch, /tmp, /tmp/claude and $TMPDIR once a day.
Remove idle folders that hold no unsaved work. Tell their makers.

The scratch guard prevents the creation of most loose folders.
The hourly tmp sweep lists eligible entries for vetted manual removal.
These include tempfile folders, folders that hold only folders, verify.sh run folders and invoke.sh logs.
This audit checks the remaining loose folders. A folder is loose when it is none of these:

  * in ~/rust: a name in config/rust_roots.txt (one per line, `#` starts a comment), or the scratch
    root ~/rust/scratch;
  * in ~/rust/scratch: nothing; every folder there is loose, since scratch.py never makes one there;
  * in /tmp, /tmp/claude and $TMPDIR: a name the system or a tool owns (KEPT_NAMES, KEPT_PREFIXES),
    a session scratchpad (/tmp/claude-<uid>), a run folder root, a scratch root, a folder that holds
    only folders, a verify.sh run folder or a tempfile folder, which the sweep judges.

The audit names only owned folders idle for lint.conf folder_min_age_seconds. The initial scan includes
folder mtimes and each git repo's HEAD, index and HEAD log, so a commit counts. The shared tmp-sweep
change-time scan also checks mtime and ctime throughout the tree, so copying files with preserved
mtimes starts a new idle period. Removal uses lint.conf folder_remove_after_seconds.

The audit only lists registered clones in the build root. It keeps their targets.
Other registered test clones use clone_max_hours from hana_instances.conf.
Other folders use folder_remove_after_seconds from lint.conf.
On the Mac, free_floor_gib from mac_test.conf can select younger idle clones too, oldest first.
Under that floor, unsaved clones lose only target. These rules share all of the following keeps:

  * no open hold (`scratch.py hold`) names it, a folder in it, or a folder that holds it;
  * no process works in it, holds a file in it open or maps one (one /proc scan; lsof on the Mac);
  * no socket in it is bound by a live process (/proc/net/unix; on the Mac any socket keeps it);
  * no git repo in it holds work on no remote: uncommitted changes, a stash, commits on no remote
    (tmp_sweep.git_work, shared with the temp sweep). A failed git check keeps the folder.

A removed linked worktree is pruned from its source repo. Removal runs only once armed
(`folder_audit.py arm` writes ARMED_NAME in the folder-sweep state folder; `disarm` removes it);
until then each line says "would remove". When config/rust_roots.txt cannot be read, nothing in
~/rust is judged (an old checkout on the Mac has none). Each removal appends one JSON line to
REMOVED_LOG in the state folder.

The maker is the earliest-started session whose transcript (~/.claude*/projects/*/<session>.jsonl)
holds a command that makes the folder. Read-only commands and message text do not count.
`folder_audit.py [arm|disarm] [--send]` prints one line per loose folder and what happened to it;
with --send, each maker session also gets one message that lists its folders.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import importlib
import json
import os
import re
import stat
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from scripts.lib.transcripts import open_transcript, transcript_paths, uncompressed_path
from typing import Protocol, cast

from scripts.alerts import switch
from scripts.lint import sweep, tmp_sweep
from scripts.message import session_send
from scripts.lint.tmp_sweep import SYSTEM_TEMP_NAMES, SYSTEM_TEMP_PREFIXES, TEMPFILE_NAME
from scripts.lib import git_files
from scripts.lib import build_folders, cargo_output, conf, copy_record, scratch, unit_runs
from scripts.lib.conf import UseConfiguredValue
from scripts.lint.tmp_sweep import ProcessUsesUnavailable as ProcessUsesUnavailable

# The Loose folders row on the Alerts page (scripts/alerts/registry.py).
LOOSE_ALERT = 13
RUST_ROOTS_FILE = Path(__file__).resolve().parents[2] / "config" / "rust_roots.txt"
RUST_SCRATCH_NAME = "scratch"
TEMP_SCAN_ROOTS = (Path("/tmp"), Path("/tmp/claude"))
KEPT_NAMES = SYSTEM_TEMP_NAMES | {
    unit_runs.RUN_ROOT.name, unit_runs.FORMER_RUN_ROOT.name, copy_record.root().name,
    copy_record.copies_root().name, Path(tmp_sweep.SESSION_TEMP_ROOT).name,
}
KEPT_PREFIXES = (*SYSTEM_TEMP_PREFIXES, "codex-daemon-")
GIT_TIME_FILES = ("HEAD", "index", os.path.join("logs", "HEAD"))
UNIX_SOCKETS = "/proc/net/unix"
STATE_ENV = "FOLDER_SWEEP_STATE_DIR"
ARMED_NAME = "armed"
REMOVED_LOG = "removed.jsonl"
# The shared parser must prove each creation target.
COMMAND_START = r'"command"\s*:\s*"(?:[^"\\]|\\.)*?'
COMMAND_REST = r'(?:[^"\\]|\\.)*"'
TRANSCRIPT_TIME = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')

REMOVED = "removed"
WOULD_REMOVE = "would remove"
HELD = "a hold keeps it"
TOO_LARGE = "too many entries to read"
LIVE_SOCKET = "a live process binds a socket in it"
TARGET_REMOVED = "removed target; kept unsaved source"
NO_SPACE_FREED = "no space freed. Unsaved source stays"
WOULD_REMOVE_TARGET = "would remove target; keep unsaved source"


def listed(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> str:
    """Describe the configured age required for ordinary folder removal."""
    days = tmp_sweep.wide_idle_seconds(lint_settings=lint_settings) / 86400
    return f"idle less than {days:g} days"


@dataclass(frozen=True)
class ClonePolicy:
    max_idle_seconds: float
    free_floor_bytes: float


def clone_policy() -> ClonePolicy:
    """Read clone age and the Mac floor through the shared reader."""
    hana_instances_settings = conf.read("hana_instances")
    mac_test_settings = conf.read("mac_test")
    return ClonePolicy(hana_instances_settings.number("clone_max_hours") * 3600,
                       mac_test_settings.number("free_floor_gib") * 1024**3)


def is_clone(path: Path, *, scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> bool:
    """Use the clone maker's record to identify a test clone, including a partial clone."""
    if copy_record.is_build_clone(path):
        return True
    # A person or an owner finishes a stopped removal there. A scratch root in the build root keeps its own rule.
    if (path.parent == copy_record.build_root()
            or path.parent != copy_record.root().resolve() and scratch.pending_build_clone(path)):
        return False
    record = scratch.task_of(path, scratch_settings=scratch_settings)
    return (isinstance(record, copy_record.Registered) and record.fields.get("test_hana_clone") is True
            and record.fields.get("clone_path") == str(path.resolve()))


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def remove_clone_targets(path: Path, removing: bool, *,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    """Keep unsaved source. Delete only build output from its independent clones."""
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    targets = [repo / "target" for repo in scratch.repos(path, scratch_settings=scratch_settings)
               if (repo / "target").is_dir() and not (repo / "target").is_symlink()]
    # clean_cargo_outputs only lists external outputs. Only targets are deleted.
    unsaved_target = False
    for repo, result in tmp_sweep.git_checks(path):
        if result is tmp_sweep.GitWork.UNREADABLE:
            return result.value
        if result is tmp_sweep.GitWork.UNSAVED and any(repo.is_relative_to(target) for target in targets):
            unsaved_target = True
    if unsaved_target:
        return tmp_sweep.GitWork.UNSAVED.value
    saved = scratch.save_cargo_outputs(path) if removing else ()
    if not targets and not saved:
        return tmp_sweep.GitWork.UNSAVED.value
    if not removing:
        return WOULD_REMOVE_TARGET
    try:
        scratch.clean_cargo_outputs(path, saved)
        for target in targets:
            tmp_sweep.delete_tree(str(target))
        scratch.cargo_removal_mark(path.resolve()).unlink(missing_ok=True)
    except OSError as error:
        return f"target removal failed: {error}"
    return TARGET_REMOVED if targets else NO_SPACE_FREED


@dataclass(frozen=True)
class Loose:
    path: Path
    changed: float
    maker: str
    outcome: str = field(default_factory=listed)


def expected_rust_names(path: Path = RUST_ROOTS_FILE) -> frozenset[str] | None:
    """The names expected in ~/rust, or None when the file cannot be read."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return frozenset(name for line in lines if (name := line.split("#", 1)[0].strip()))


def kept_in_temp(entry: Path, verify_name: re.Pattern[str]) -> bool:
    name = entry.name
    managed_names = {copy_record.root().name, copy_record.copies_root().name}
    if name in KEPT_NAMES or name in managed_names or name.startswith(KEPT_PREFIXES) or TEMPFILE_NAME.fullmatch(name):
        return True
    return tmp_sweep.holds_no_file(str(entry)) or verify_name.fullmatch(name) is not None


@dataclass(frozen=True)
class DirectoryIdentity:
    device: int
    inode: int


def directory_identity(info: os.stat_result) -> DirectoryIdentity:
    return DirectoryIdentity(info.st_dev, info.st_ino)


def checked_scan_roots(roots: Iterable[Path]) -> dict[Path, tuple[Path, DirectoryIdentity]]:
    """Resolve all roots and refuse the home directory and its ancestors by identity."""
    home = Path.home().resolve()
    protected = {directory_identity(path.stat()) for path in (home, *home.parents)}
    checked: dict[Path, tuple[Path, DirectoryIdentity]] = {}
    for root in dict.fromkeys(roots):
        resolved = root.resolve()
        try:
            info = resolved.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        identity = directory_identity(info)
        if identity in protected:
            raise ValueError(f"unsafe scan root {root} (resolves to {resolved}): contains the home directory")
        if stat.S_ISDIR(info.st_mode):
            checked[root] = (resolved, identity)
    return checked


@dataclass(frozen=True)
class DiscoveredFolder:
    path: Path
    scan_root: Path


def candidates(rust: Path, temps: list[Path], expected: frozenset[str] | None, *,
    clone_roots: Sequence[Path] = (),
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[DiscoveredFolder]:
    """Every loose folder this user owns, before the age rule."""
    def kept_in_rust(entry: Path) -> bool:
        return expected is None or entry.name in expected or entry.name in KEPT_NAMES

    verify_name = tmp_sweep.verify_temp_name()
    roots: list[tuple[Path, Callable[[Path], bool]]] = [
        (rust, kept_in_rust), (rust / RUST_SCRATCH_NAME, lambda _entry: False),
        *((temp, lambda entry: kept_in_temp(entry, verify_name)) for temp in temps),
        *((root, lambda entry: not is_clone(entry, scratch_settings=scratch_settings)) for root in clone_roots)]
    checked = checked_scan_roots(root for root, _ in roots)
    scans: dict[DirectoryIdentity, tuple[Path, list[Callable[[Path], bool]]]] = {}
    for root, keep in roots:
        if root in checked:
            resolved, identity = checked[root]
            scans.setdefault(identity, (resolved, []))[1].append(keep)
    found: list[DiscoveredFolder] = []
    for root, keep_checks in scans.values():
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_dir() or entry.stat().st_uid != os.getuid():
                    continue
            except OSError:
                continue
            if not all(keep(entry) for keep in keep_checks):
                found.append(DiscoveredFolder(entry, root))
    return found


@dataclass(frozen=True)
class FolderScanLimits:
    depth: int
    entry_limit: int
    skipped: tuple[str, ...]


def folder_scan_limits(*,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> FolderScanLimits:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    return FolderScanLimits(lint_settings.whole("folder_idle_depth"),
                            lint_settings.whole("folder_idle_entry_limit"), scratch_settings.words("repo_skip"))


def _walk(path: Path, limits: FolderScanLimits) -> Iterator[os.DirEntry[str]]:
    """Read entries to the configured depth. Exclude configured folder names and symbolic links."""
    frontier = [(str(path), limits.depth)]
    while frontier:
        folder, left = frontier.pop()
        for entry in tmp_sweep.listing(folder):
            yield entry
            try:
                if left and entry.name not in limits.skipped and entry.is_dir(follow_symlinks=False):
                    frontier.append((entry.path, left - 1))
            except OSError:
                continue


def last_change(path: Path, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> float | str:
    """The newest mtime in path (see the module text), or TOO_LARGE."""
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    return _last_change(path, folder_scan_limits(lint_settings=lint_settings, scratch_settings=scratch_settings), scratch_settings=scratch_settings)


def _last_change(path: Path, limits: FolderScanLimits, *,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> float | str:
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    newest = _mtime(path)
    for count, entry in enumerate(_walk(path, limits)):
        if count >= limits.entry_limit:
            return TOO_LARGE
        try:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
        except OSError:
            continue
    for repo in scratch.repos(path, scratch_settings=scratch_settings):
        git = scratch.git_directory(repo)
        if isinstance(git, scratch.GitDirectory):
            newest = max([newest, *(_mtime(git.checkout.git_dir / name) for name in GIT_TIME_FILES)])
    return float(newest)


def bound_sockets(table: str = UNIX_SOCKETS) -> frozenset[str] | None:
    """The path of every unix socket a live process binds, or None where the table cannot be read."""
    try:
        lines = Path(table).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
    except OSError:
        return None
    return frozenset(parts[7] for line in lines if len(parts := line.split()) >= 8 and parts[7].startswith("/"))


def live_socket(path: Path, bound: frozenset[str] | None) -> bool:
    """Check whether a socket is live. All sockets count when the table is unavailable."""
    return _live_socket(path, bound, folder_scan_limits())


def _live_socket(path: Path, bound: frozenset[str] | None, limits: FolderScanLimits) -> bool:
    for entry in _walk(path, limits):
        try:
            if stat.S_ISSOCK(entry.stat(follow_symlinks=False).st_mode):
                if bound is None or entry.path in bound or os.path.realpath(entry.path) in bound:
                    return True
        except OSError:
            continue
    return False


def held(path: Path, holds: dict[str, scratch.Hold]) -> bool:
    inside = str(path) + os.sep
    return any(not hold["ended"] and (held_path == str(path) or held_path.startswith(inside)
                                      or str(path).startswith(held_path + os.sep))
               for held_path, hold in holds.items())


def process_uses(paths: list[Path], proc: str = tmp_sweep.PROC_DIR) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
    """Process paths from /proc, or lsof where /proc is missing; unavailable when neither can run."""
    if not paths:
        return tmp_sweep.ProcessUsesKnown([])
    prefixes = tuple(dict.fromkeys(str(path.parent) + os.sep for path in paths))
    return tmp_sweep.process_uses_with_lsof(proc, prefixes)


def worktree_sources(path: Path, *,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[Path]:
    """The source repo of each linked worktree in path, to prune once path is gone."""
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    sources: list[Path] = []
    for repo in scratch.repos(path, scratch_settings=scratch_settings):
        if (repo / ".git").is_file():
            result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute",
                                     "--git-common-dir"], capture_output=True, text=True, check=False)
            if not result.returncode and result.stdout.strip():
                sources.append(Path(result.stdout.strip()))
    return sources


def state_dir(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> Path:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    return Path(os.path.expanduser(os.environ.get(STATE_ENV) or lint_settings.text("folder_state_dir")))


def armed(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> bool:
    return (state_dir(lint_settings=lint_settings) / ARMED_NAME).is_file()


@dataclass(frozen=True)
class PendingWorktreePrune:
    removed_path: Path
    sources: list[Path]


@dataclass(frozen=True)
class WorktreePruneReview:
    sources: list[Path]


@dataclass(frozen=True)
class SelectWorktreePruneReview:
    """Select the Git stores before removal."""


SELECT_WORKTREE_PRUNE_REVIEW = SelectWorktreePruneReview()


def read_pending_prune(record: Path) -> PendingWorktreePrune:
    value = cast(object, json.loads(record.read_text()))
    if isinstance(value, dict):
        row = cast(dict[str, object], value)
        path, sources = row.get("path"), row.get("sources")
        if isinstance(path, str) and Path(path).is_absolute() and isinstance(sources, list):
            entries = cast(list[object], sources)
            if all(isinstance(source, str) and Path(source).is_absolute() for source in entries):
                return PendingWorktreePrune(Path(path), [Path(str(source)) for source in entries])
    raise ValueError(f"invalid pending prune record: {record}")


def finish_pending_prune(record: Path, pending: PendingWorktreePrune) -> None:
    """Prune Git registrations while the store names are held."""
    with build_folders.child_publication_descriptors(pending.sources) as descriptors:
        for source in pending.sources:
            try:
                before = source.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(before.st_mode):
                raise ValueError(f"{source}: expected a Git store directory")
            with build_folders.authorized_removal_parent(source, root=source.parent) as parent:
                with parent.open_child(source.name, before) as store:
                    location = git_files.child_directory_path(store.directory)
                    with git_files.check_child_directory(location, store.directory):
                        _ = subprocess.run(
                            ["git", "--git-dir", str(location), "worktree", "prune"],
                            capture_output=True, check=True, pass_fds=(*descriptors, store.directory))
        record.unlink()


def resume_pending_prunes(*, lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> None:
    directory = state_dir(lint_settings=lint_settings)
    if not directory.exists():
        return
    for record in directory.glob("*.prune"):
        try:
            pending = read_pending_prune(record)
            if os.path.lexists(pending.removed_path):
                continue
            with (build_folders.hold_path_changes((pending.removed_path, *pending.sources)),
                  scratch.removal_lock(pending.removed_path) as idle):
                if not idle:
                    continue
                with (directory / "prune.lock").open("a+") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if read_pending_prune(record) != pending:
                        continue
                    # The remover checks Cargo output before it deletes the source.
                    scratch.finish_removal(pending.removed_path, cargo_cleaned=True)
                    finish_pending_prune(record, pending)
        except (OSError, ValueError, scratch.ScratchError, subprocess.SubprocessError) as error:
            print(f"folder audit: pending prune {record}: {error}", file=sys.stderr)


def remove(path: Path, changed: float, now: float, *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    review: WorktreePruneReview | SelectWorktreePruneReview = SELECT_WORKTREE_PRUNE_REVIEW,
) -> str:
    """Remove path and prune its worktrees; REMOVED, or why it stays."""
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    directory = state_dir(lint_settings=lint_settings)
    directory.mkdir(parents=True, exist_ok=True)
    record = pending_prune_record(directory, path)
    try:
        if isinstance(review, SelectWorktreePruneReview):
            review = review_worktree_prune(path, scratch_settings, record)
        sources = review.sources
        with build_folders.hold_path_changes((path, *sources)), scratch.removal_lock(path) as idle:
            if not idle:
                return f"removal failed: {path}: {scratch.BUSY_REASON}"
            with (directory / "prune.lock").open("a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if review_worktree_prune(path, scratch_settings, record) != review:
                    raise ValueError(f"{path}: the Git stores changed before removal")
                if sources:
                    temporary = record.with_suffix(".tmp")
                    try:
                        _ = temporary.write_text(json.dumps({"path": str(path), "sources": [str(source) for source in sources]}))
                        os.replace(temporary, record)
                    finally:
                        temporary.unlink(missing_ok=True)
                scratch.remove_marked(path, source_deletion=scratch.SourceDeletion.SWEEP, scratch_settings=scratch_settings)
                if sources:
                    finish_pending_prune(record, PendingWorktreePrune(path, sources))

            log = directory / REMOVED_LOG
            try:
                with log.open("a", encoding="utf-8") as handle:
                    _ = handle.write(json.dumps({"at": now, "path": str(path), "changed": changed}) + "\n")
            except OSError:
                pass
    except (OSError, ValueError, scratch.ScratchError, subprocess.SubprocessError) as error:
        return f"removal failed: {error}"
    return REMOVED


def pending_prune_record(directory: Path, path: Path) -> Path:
    return directory / (hashlib.sha256(os.fsencode(path)).hexdigest() + ".prune")


def review_worktree_prune(path: Path, scratch_settings: conf.ConfigRead, record: Path) -> WorktreePruneReview:
    saved: list[Path] = []
    try:
        pending = read_pending_prune(record)
    except FileNotFoundError:
        pass
    else:
        if pending.removed_path != path:
            raise ValueError(f"pending prune path differs: {record}")
        saved = pending.sources
    discovered = worktree_sources(path, scratch_settings=scratch_settings)
    root = path.resolve()
    sources = dict.fromkeys(source for source in (*saved, *discovered) if not source.resolve().is_relative_to(root))
    return WorktreePruneReview(list(sources))


def judge(found: list[tuple[Path, float]], now: float, removing: bool, proc: str = tmp_sweep.PROC_DIR,
          sockets: str = UNIX_SOCKETS, *, mac: bool | None = None,
          free_space: Callable[[Path], int] | None = None,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> dict[Path, str]:
    """Apply the same keep checks to aged folders and clones selected by age or Mac floor."""
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    policy = clone_policy()
    on_mac = sys.platform == "darwin" if mac is None else mac
    space = free_bytes if free_space is None else free_space
    clones = {path for path, _ in found if is_clone(path, scratch_settings=scratch_settings)}
    pending = {path for path, _ in found if isinstance(scratch.pending_removal(path, scratch_settings=scratch_settings), copy_record.Registered)}
    remove_after = tmp_sweep.wide_idle_seconds(lint_settings=lint_settings)
    limits = folder_scan_limits(lint_settings=lint_settings, scratch_settings=scratch_settings)
    due = [path for path, changed in found
           if now - changed >= (policy.max_idle_seconds if path in clones else remove_after)
           or on_mac and path in clones or path in pending]
    listed_outcome = listed(lint_settings=lint_settings)
    outcomes = {path: listed_outcome for path, _ in found}
    if not due:
        return outcomes
    holds = scratch.holds(scratch_settings=scratch_settings)
    uses = process_uses(due, proc)
    used_entries = (tmp_sweep.entry_uses(uses.paths, sorted({str(path.parent) for path in due}))
                    if isinstance(uses, tmp_sweep.ProcessUsesKnown) else {})
    bound = bound_sockets(sockets)
    changed = dict(found)
    for path in sorted(due, key=lambda candidate: changed[candidate]):
        try:
            below_floor = on_mac and path in clones and space(path) < policy.free_floor_bytes
        except OSError as error:
            outcomes[path] = f"free space cannot be read: {error}"
            continue
        if path in clones and now - changed[path] < policy.max_idle_seconds and not below_floor and path not in pending:
            continue
        if held(path, holds):
            outcomes[path] = HELD
            continue
        if copy_record.is_build_clone(path):
            continue
        if isinstance(uses, tmp_sweep.ProcessUsesUnavailable):
            outcomes[path] = tmp_sweep.NO_PROC
            continue
        if str(path) in used_entries:
            outcomes[path] = used_entries[str(path)]
            continue
        if _live_socket(path, bound, limits):
            outcomes[path] = LIVE_SOCKET
            continue
        with ExitStack() as locks:
            review = SELECT_WORKTREE_PRUNE_REVIEW
            try:
                if removing:
                    record = pending_prune_record(state_dir(lint_settings=lint_settings), path)
                    review = review_worktree_prune(path, scratch_settings, record)
                    _ = locks.enter_context(build_folders.hold_path_changes((path, *review.sources)))
                    if review_worktree_prune(path, scratch_settings, record) != review:
                        raise ValueError(f"{path}: the Git stores changed before removal")
            except (OSError, ValueError) as error:
                outcomes[path] = f"removal failed: {error}"
                continue
            idle = locks.enter_context(scratch.removal_lock(path) if removing else scratch.judgment_lock(path))
            if not idle:
                outcomes[path] = scratch.BUSY_REASON
                continue
            # This certificate was published only after the original Git check.
            # A partial deletion can no longer pass that check, but all live-use guards still apply.
            resuming = isinstance(scratch.pending_removal(path, scratch_settings=scratch_settings), copy_record.Registered)
            git = tmp_sweep.GitWork.SAVED if resuming else tmp_sweep.git_work(path)
            if git is not tmp_sweep.GitWork.SAVED:
                outcomes[path] = (remove_clone_targets(path, removing, scratch_settings=scratch_settings)
                                  if below_floor and git is tmp_sweep.GitWork.UNSAVED else git.value)
            else:
                outcomes[path] = (remove(path, changed[path], now, lint_settings=lint_settings,
                                         scratch_settings=scratch_settings, review=review) if removing else WOULD_REMOVE)

    return outcomes


def transcripts() -> list[Path]:
    """Every session transcript once; the account homes link the same projects folder."""
    folders = dict.fromkeys(folder.resolve() for folder in sorted(Path.home().glob(".claude*/projects")))
    return [path for folder in folders for path in transcript_paths(folder, "*/*.jsonl")]


class CreationTarget(Protocol):
    """A resolved folder creation from the scratch guard."""

    @property
    def path(self) -> Path: ...


class ScratchCommandParser(Protocol):
    """The scratch guard's command walk and destination rules."""

    def creation_targets(self, text: str, cwd: Path) -> Iterator[CreationTarget]: ...


SCRATCH_COMMANDS = cast(ScratchCommandParser, cast(object, importlib.import_module(
    "scripts.hooks.pre-tool-use-scratch-guard")))


def transcript_commands(row: dict[str, object]) -> Iterator[str]:
    """Read commands from this transcript row's own tool inputs."""
    inputs = [row.get("input"), row.get("tool_input")]
    message = row.get("message")
    if isinstance(message, dict):
        content = cast(dict[str, object], message).get("content")
        if isinstance(content, list):
            for block in cast(list[object], content):
                if isinstance(block, dict):
                    tool = cast(dict[str, object], block)
                    if tool.get("type") == "tool_use":
                        inputs.append(tool.get("input"))
    for value in inputs:
        if isinstance(value, dict):
            command = cast(dict[str, object], value).get("command")
            if isinstance(command, str):
                yield command


def makers(paths: list[Path], files: list[Path], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> dict[Path, str]:
    """Find the earliest-started session whose own command makes each folder.

    The folder names select possible rows. The scratch guard's parser proves
    each target against that row's cwd. A row without a cwd proves no target.
    """
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if not paths or not files:
        return {}
    alternatives = "|".join(re.escape(name) for name in sorted({path.name for path in paths}, key=len, reverse=True))
    pattern = re.compile((COMMAND_START + "(?:" + alternatives + ")" + COMMAND_REST).encode())
    earliest: dict[Path, tuple[float, str]] = {}
    started: dict[str, float] = {}
    start_lines = lint_settings.whole("folder_start_lines")
    start_bytes = lint_settings.whole("folder_start_bytes")
    for file in files:
        with open_transcript(file) as source:
            for raw in source:
                if pattern.search(raw) is None:
                    continue
                try:
                    value = cast(object, json.loads(raw))
                except ValueError:
                    continue
                if not isinstance(value, dict):
                    continue
                row = cast(dict[str, object], value)
                cwd = row.get("cwd")
                if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                    continue
                targets = [target.path for command in transcript_commands(row)
                           for target in SCRATCH_COMMANDS.creation_targets(command, Path(cwd))]
                for path in paths:
                    if path not in targets:
                        continue
                    key = str(uncompressed_path(file))
                    if key not in started:
                        started[key] = _started(file, start_lines, start_bytes)
                    if started[key] < earliest.get(path, (float("inf"), ""))[0]:
                        earliest[path] = (started[key], uncompressed_path(file).stem)
    return {path: earliest[path][1] for path in paths if path in earliest}


def _started(path: Path, start_lines: int, start_bytes: int) -> float:
    """The first timestamp in a transcript's opening lines, else its file time."""
    try:
        with open_transcript(path) as handle:
            for _ in range(start_lines):
                found = TRANSCRIPT_TIME.search(handle.readline(start_bytes))
                if found:
                    return datetime.fromisoformat(found.group(1).decode().replace("Z", "+00:00")).timestamp()
    except (OSError, ValueError):
        pass
    return _mtime(path)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def audit(rust: Path, temps: list[Path], expected: frozenset[str] | None, now: float,
          files: list[Path] | None = None, removing: bool = False, proc: str = tmp_sweep.PROC_DIR,
          sockets: str = UNIX_SOCKETS, *, clone_roots: list[Path] | None = None,
          mac: bool | None = None, free_space: Callable[[Path], int] | None = None,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    scratch_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[Loose]:
    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    if isinstance(scratch_settings, UseConfiguredValue):
        scratch_settings = conf.read("scratch")
    if clone_roots is None:
        build = copy_record.build_root()
        clone_roots = [copy_record.root(), build]
        # The unit list reads the build root. An unsafe root must stop the audit first.
        _ = checked_scan_roots((rust, rust / RUST_SCRATCH_NAME, *temps, *clone_roots))
        units = build_folders.copy_unit_folders(build, exclude_root_child=build_folders.copy_exclusions())
        clone_roots.extend(unit for unit in units if isinstance(unit, Path))
    discovered = candidates(rust, temps, expected, clone_roots=clone_roots,
                            scratch_settings=scratch_settings)
    if removing:
        resume_pending_prunes(lint_settings=lint_settings)
    changes: dict[Path, float | str] = {}
    limits = folder_scan_limits(lint_settings=lint_settings, scratch_settings=scratch_settings)
    listed_outcome = listed(lint_settings=lint_settings)
    minimum_folder_age = lint_settings.whole("folder_min_age_seconds")
    # Resolve aliases before the age and live-use checks.
    for candidate in discovered:
        entry = candidate.path.resolve()
        if entry == candidate.scan_root or not entry.is_relative_to(candidate.scan_root):
            print(f"folder audit: skipped {candidate.path}: resolves outside its scan root {candidate.scan_root}",
                  file=sys.stderr)
            continue
        if entry in changes:
            continue
        when = _last_change(entry, limits, scratch_settings=scratch_settings)
        if isinstance(when, float):
            minimum_age = 0 if is_clone(entry, scratch_settings=scratch_settings) else minimum_folder_age
            change = tmp_sweep.last_change(str(entry), tmp_sweep.Limit(now - minimum_age, listed_outcome))
            when = change if isinstance(change, str) else max(when, change[0])
        changes[entry] = when
    found = [(entry, when) for entry, when in changes.items()
             if isinstance(when, float) and when and (is_clone(entry, scratch_settings=scratch_settings) or now - when >= minimum_folder_age)]
    outcomes = judge(found, now, removing, proc, sockets, mac=mac, free_space=free_space, lint_settings=lint_settings, scratch_settings=scratch_settings)
    too_large = [entry for entry, when in changes.items() if when == TOO_LARGE]
    named_paths = [entry for entry, _ in found] + too_large
    sessions = transcripts() if files is None and named_paths else (files or [])
    named = makers(named_paths, sessions, lint_settings=lint_settings)
    return ([Loose(entry, when, named.get(entry, ""), outcomes[entry]) for entry, when in found]
            + [Loose(entry, 0.0, named.get(entry, ""), TOO_LARGE) for entry in too_large])


def message(folders: list[Loose], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    shown = "; ".join(f"{folder.path} ({folder.outcome})" for folder in folders)
    return (f"folder audit: loose folder(s) you made: {shown}. The audit keeps build clones and their targets. It uses hana_instances.conf clone_max_hours "
            + f"for other clones and {tmp_sweep.wide_idle_seconds(lint_settings=lint_settings) / 86400:g} idle days for other folders. The Mac floor can remove idle clones sooner, "
            + "or just their targets when source is unsaved. Holds and live processes keep them. Move each you need into a "
            + "task's scratch (`~/.claude/scripts/lib/py ~/.claude/scripts/lib/scratch.py adopt <path> --task "
            + "<task>`) or hold it (`scratch.py hold <path> --reason <why>`). Make new scratch only with "
            + "`scratch.py new`.")


def check_cargo_output_location(path: Path) -> None:
    """Keep output in the home directory outside the configured build root."""
    resolved = path.resolve()
    parents = {directory_identity(parent.stat()) for parent in resolved.parents}
    home = Path.home().resolve()
    home_identity = directory_identity(home.stat())
    if home_identity not in parents:
        return
    settings = conf.read("build_folders")
    build = Path(settings.text("roots.build")).expanduser().resolve()
    protected = {directory_identity(parent.stat()) for parent in (home, *home.parents)}
    try:
        build_identity = directory_identity(build.stat())
    except FileNotFoundError:
        pass
    else:
        if build_identity in parents and build_identity not in protected:
            return
    raise ValueError(f"unsafe Cargo output root {path}: outside the configured build root {build}")


def clean_checkout_cargo_output(path: Path) -> None:
    """Report external output after checking ownership, use stamps, locks and processes."""
    attempt_started = time.time()
    saved = scratch.save_cargo_outputs(path)
    outputs = [output for output in saved if not output.roots.build_directory.is_relative_to(path)
               and output.roots.build_directory.exists() and not output.borrows_build_directory()]
    if not outputs:
        return
    _ = checked_scan_roots(output.roots.build_directory for output in outputs)
    for output in outputs:
        check_cargo_output_location(output.roots.build_directory)
    index = sweep.saved_cargo_output_roots()
    if not index.workspaces:
        raise OSError("the saved mapping index is empty or unreadable")
    known = list(index.workspaces) + list(index.history)
    for output in saved:
        for peer in output.other_checkouts:
            # Cargo finds no workspace without a manifest in the checkout or a parent.
            if (peer.is_relative_to(path) or not peer.exists()
                    or not any((folder / "Cargo.toml").is_file() for folder in (peer, *peer.parents))):
                continue
            mapping = cargo_output.read_cargo_output_roots(peer)
            if isinstance(mapping, cargo_output.CargoOutputUnavailable):
                # Cargo cannot build where it cannot read; the saved rows keep any earlier mapping.
                print(f"skip unreadable checkout {peer}: {mapping.reason}", file=sys.stderr)
                continue
            known.append(mapping)
    for output in outputs:
        root = output.roots.build_directory
        if not root.exists():
            continue
        if path.is_relative_to(root) or root == output.roots.workspace_root:
            raise OSError(f"unsafe Cargo output root: {root}")
        shared = any(other.workspace_root != output.roots.workspace_root
                     and not other.workspace_root.is_relative_to(path)
                     and (root.is_relative_to(other.target_directory)
                          or other.target_directory.is_relative_to(root)
                          or root.is_relative_to(other.build_directory)
                          or other.build_directory.is_relative_to(root)) for other in known)
        if shared:
            continue
        if not build_folders.may_remove_build_path(root):
            raise OSError(f"Cargo output is protected: {root}")
        with build_folders.folder_removal_lease(root, wait=False, create=False) as lease:
            if isinstance(lease, build_folders.RefusedRemovalLease):
                raise OSError(f"Cargo output is locked: {root}")
            remove_locked_cargo_output(root, attempt_started)


def remove_locked_cargo_output(root: Path, attempt_started: float) -> None:
    """Report this Cargo output while its folder lock is held."""
    trees = list(dict.fromkeys([str(root), *sweep.build_trees(str(root))]))
    locked = sweep.lock_trees(trees)
    if isinstance(locked, sweep.TargetLockBusy):
        raise OSError(f"Cargo output is locked: {locked.path}")
    try:
        uses = process_uses([root])
        if isinstance(uses, ProcessUsesUnavailable) or any(
                pid != os.getpid() and Path(used).resolve().is_relative_to(root) for used, pid, _ in uses.paths):
            raise OSError(f"Cargo output is busy or unreadable: {root}")
        stamp = root / scratch.USE_STAMP
        if stamp.exists() and stamp.stat().st_mtime > attempt_started:
            raise OSError(f"Cargo output was used after cleanup started: {root}")
        if not build_folders.may_remove_folder_tree(root):
            raise OSError(f"Cargo output is mounted or could not be verified: {root}")
        print(f"kept for a manual removal list: {root} (folder_audit, checkout Cargo output)", file=sys.stderr)
    finally:
        sweep.release(locked.held)

def remove_empty_mirror_parents(root: Path, workspace: Path, path: Path) -> None:
    """Report the former mirror parent without removing it."""
    tail = workspace.parts[1:]
    if tail and root.parts[-len(tail):] == tail:
        top = Path(*root.parts[:-len(tail)]).joinpath(*path.parts[1:])
        if not path.is_relative_to(top) and top.is_dir():
            print(f"kept for a manual removal list: {top} (folder_audit, former mirror parent)", file=sys.stderr)


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--clean-cargo-output":
        try:
            clean_checkout_cargo_output(Path(argv[1]).resolve())
            return 0
        except (OSError, ValueError) as error:
            print(f"Cargo output kept: {error}", file=sys.stderr)
            return scratch.CARGO_OUTPUT_KEPT_STATUS
    lint_settings = conf.read("lint")
    scratch_settings = conf.read("scratch")
    parser = argparse.ArgumentParser(prog="folder_audit.py", description="Find loose folders, remove the idle ones "
                                     + "that lose no work, and tell their makers.")
    _ = parser.add_argument("action", nargs="?", choices=("arm", "disarm"))
    _ = parser.add_argument("--send", action="store_true")
    arguments = parser.parse_args(argv)
    action = cast(str | None, arguments.action)
    marker = state_dir(lint_settings=lint_settings) / ARMED_NAME
    if action == "arm":
        marker.parent.mkdir(parents=True, exist_ok=True)
        _ = marker.write_text(f"{time.time()}\n", encoding="utf-8")
        print(f"folder audit: armed ({marker}); the next run removes folders")
        return 0
    if action == "disarm":
        marker.unlink(missing_ok=True)
        print("folder audit: disarmed; runs only list what they would remove")
        return 0
    send = cast(bool, arguments.send)
    expected = expected_rust_names()
    if expected is None:
        print(f"folder audit: {RUST_ROOTS_FILE} cannot be read; ~/rust is not judged")
    temps = list(TEMP_SCAN_ROOTS)
    if temporary := os.environ.get("TMPDIR"):
        temps.append(Path(temporary))
    now = time.time()
    removing = armed(lint_settings=lint_settings)
    try:
        loose = audit(Path.home() / "rust", temps, expected, now, removing=removing, lint_settings=lint_settings, scratch_settings=scratch_settings)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"folder audit: {error}", file=sys.stderr)
        return 2
    by_maker: dict[str, list[Loose]] = {}
    for folder in loose:
        age = (now - folder.changed) / 86400 if folder.changed else float("nan")
        print(f"loose: {folder.path} ({age:.1f} d idle) maker {folder.maker or 'unknown'}: {folder.outcome}")
        by_maker.setdefault(folder.maker, []).append(folder)
    gone = sum(folder.outcome in (REMOVED, WOULD_REMOVE) for folder in loose)
    print(f"folder audit: {len(loose)} loose folder(s), {gone} {'removed' if removing else 'would be removed (dry run)'}")
    if send and switch.allowed(LOOSE_ALERT):
        for maker, folders in by_maker.items():
            if maker:
                _ = subprocess.run(session_send.send_argv("--to", f"session:{maker}", "--from", "folder-audit",
                                    "--text", message(folders, lint_settings=lint_settings), urgent=False), check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
