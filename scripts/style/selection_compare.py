#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Compare or measure selection on private copies of one unit's inputs."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from functools import partial, wraps
from io import BufferedReader
from pathlib import Path
from typing import cast, overload

from scripts.copies import copies
from scripts.copies.copies import CapturedMount
from scripts.lib import berth_board, build_folders, cancellation, conf, conf_reads, git_files
from scripts.lib.process_failure import failure_detail
from scripts.lib.process_group import send_process_group
from scripts.lib.user_zone import user_zone
from scripts.production import production_doc, record_store, staff, unit_lookup
from scripts.style import style_config, style_ledger, style_next_adapter, style_plan, style_reader, style_rules, style_stage_times
from scripts.style.style_selection_compare_support import (
    ComparisonPath, ComparisonReport, ComparisonResult, ComparisonStatus, ComparisonTrial,
    PYTHON_REFILL_MEMO, MeasurementReport, Scenario, ScenarioReport, SelectionEffects, Trial, WarmupStatus,
    differences, effect_files, ledger_rows, normalize_reply, quote_identifier, read_scope_measurement, reply_kind,
    restore_python_memo, save_python_memo, summarize_trials,
)
from scripts.style.unit_files import unit_worktrees
from scripts.style.unit_plans import unit_plan_path

COMPARE_LOG = "selection_compare.log"
DIFFERENCES_LOG = "selection_compare_differences.log"
STAFF_COPY = "staff.json"
SELECTION_EXIT_CODES = frozenset({0, 3, 4, 5, 6})
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)
type TrialScope = Callable[[list[str], dict[str, str], Path], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class SelectionRun:
    effects: SelectionEffects
    seconds: float
    memory_peak_bytes: int | None = None

    def summary(self) -> ComparisonTrial:
        kind = reply_kind(self.effects.output, self.effects.status)
        paths: list[ComparisonPath] = ["new-work"] if kind == "assigned" else []
        # An assignment can list existing tickets without a resume call.
        if self.effects.status == 0 and kind == "resume":
            paths.append("resume")
        return {"seconds": self.seconds, "memory_peak_bytes": self.memory_peak_bytes,
                "reply_kind": kind, "refill_paths": paths}


@dataclass(frozen=True)
class FailedSelectionRun:
    exit_code: int
    diagnostic: str
    seconds: float
    memory_peak_bytes: int | None

    def summary(self) -> ComparisonTrial:
        return {"seconds": self.seconds, "memory_peak_bytes": self.memory_peak_bytes, "reply_kind": "failed",
                "refill_paths": [], "failure": {"exit_code": self.exit_code, "diagnostic": self.diagnostic}}


type SelectionTrial = SelectionRun | FailedSelectionRun


class CaptureStart(Enum):
    CURRENT = "current"
    NEW_WORK = "new-work"


@dataclass(frozen=True)
class SelectionSnapshot:
    """One starting state for both selection runs."""

    repo: Path
    plan: Path
    unit: str
    staff_id: staff.StaffId
    worktree: Path
    tip: str
    ledger_relative: Path
    staff_file: Path
    staff_copy: Path
    binary: Path
    capture: copies.LiveWorktreeCapture
    checkouts: copies.CapturedWorktrees
    mounts: tuple[CapturedMount, ...]
    configuration: tuple[CapturedMount, ...]
    configuration_directory: Path
    configuration_uses_default: bool
    configuration_commits: dict[str, str]
    effect_paths: tuple[Path, ...]

    def private_path(self, root: Path, path: Path) -> Path:
        mount = max((mount for mount in self.mounts if path.is_relative_to(mount.live)),
                    key=lambda mount: len(mount.live.parts))
        return root / mount.stored / path.relative_to(mount.live)


def git(repo: Path, *arguments: str) -> bytes:
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *arguments],
                          capture_output=True, check=True).stdout


def copy_entry(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink() or source.is_file():
        _ = shutil.copy2(source, target, follow_symlinks=False)


def proposal_folders(record: staff.StaffSnapshot, database: Path, configured: Path) -> tuple[Path, ...]:
    """Give proposal writers private folders at their recorded paths."""
    kind = record_store.RecordKind.PROPOSAL
    folders = {folder for owner, member in record_store.store_owners(kind, record).items()
               for folder in record_store.known_folders(kind, owner, document=record_store.local_document(member))}
    folders.add(configured)
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        tables = cast(list[tuple[str]], connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        if ("held_findings",) in tables:
            proposals = cast(list[tuple[str]], connection.execute(
                "SELECT DISTINCT proposal FROM held_findings WHERE proposal<>''").fetchall())
            folders.update(Path(proposal).parent for (proposal,) in proposals if Path(proposal).is_absolute())
    folders.update(record_store.archive_folders(folders))
    return tuple(sorted({path.resolve() for path in folders}))


def freeze_folders(root: Path, mounts: tuple[CapturedMount, ...], proposals: tuple[Path, ...],
                   catalog: Path, vault: Path, state: Path, excluded_file: Path) -> tuple[CapturedMount, ...]:
    """Save the rules and records once, also when Git ignores a proposal folder."""
    captured = {mount.live: mount for mount in mounts}
    folders: dict[Path, frozenset[str]] = {
        vault: frozenset({"issues", "prioritization goals.md", "backlog-rankings.jsonl"}),
        state: frozenset({"review-folders", "record-ids"}),
        **{path: frozenset() for path in (*proposals, catalog)},
    }
    def remove_unrelated_entries(directory: str, names: list[str]) -> set[str]:
        path = Path(directory)
        selected = folders.get(path, frozenset())
        excluded = {".git", "target"} if path == catalog else {".git"}
        return {name for name in names if name in excluded or (selected and name not in selected)
                or path / name == excluded_file}

    for path in sorted(folders):
        if not path.is_dir():
            continue
        mount = captured.get(path)
        if mount is None:
            mount = CapturedMount(path, Path("mounts") / str(len(captured)))
            captured[path] = mount
        target = root / "before" / mount.stored
        _ = shutil.copytree(path, target, symlinks=True, dirs_exist_ok=True, ignore=remove_unrelated_entries)

    # Keep a rule or proposal symlink's target at its original path.
    for path in sorted(folders.keys() - {vault, state}):
        if path not in captured:
            continue
        directory = root / "before" / captured[path].stored
        for entry in directory.rglob("*.md"):
            if not entry.is_symlink():
                continue
            resolved = (path / entry.relative_to(directory)).resolve()
            if resolved == excluded_file:
                continue
            parent = max((mount for mount in captured.values() if resolved.is_relative_to(mount.live)),
                         key=lambda mount: len(mount.live.parts), default=None)
            if parent is not None:
                target = root / "before" / parent.stored / resolved.relative_to(parent.live)
                if not target.exists():
                    copy_entry(resolved, target)
            elif resolved.is_file():
                mount = CapturedMount(resolved, Path("mounts") / str(len(captured)))
                captured[resolved] = mount
                copy_entry(resolved, root / "before" / mount.stored)
    return tuple(sorted(captured.values(), key=lambda mount: mount.live.parts))


def snapshot(capture: copies.LiveWorktreeCapture, repo: Path, unit: str,
             live: style_ledger.LedgerLocation, staff_file: Path) -> SelectionSnapshot:
    root = capture.root
    tip = git(repo, "rev-parse", "HEAD").decode().strip()
    record = staff.snapshot()
    config = style_config.config_for_unit(unit, record)
    with staff.supplied_snapshot(record):
        rows = unit_worktrees(config.route.doc)
    row = next((row for row in rows if row.unit == unit or row.staff_id == unit), None)
    if row is None:
        raise style_ledger.LedgerError(f"{unit}: no local unit worktree")
    owner = unit_lookup.doc_owner(config.route.doc, record)
    parent = record.parent_of(owner)
    peers = tuple(record.find(kind="unit", parent=parent.id)) if parent is not None else ()
    paths = {repo, config.route.checkout.resolve(), row.worktree.resolve(),
             git_files.locate(config.route.doc.parent).toplevel}
    documents = {config.route.doc.resolve()}
    for other in rows:
        paths.add(other.worktree.resolve())
        try:
            documents.add(unit_plan_path(other.unit, other.worktree).resolve())
        except style_ledger.LedgerError:
            if other == row:
                raise
    for peer in peers:
        if isinstance(peer.worktree, staff.PresentWorktree) and (peer.worktree.path / ".git").exists():
            paths.add(peer.worktree.path.resolve())
    plan = unit_plan_path(row.unit, row.worktree).resolve()
    location = Path("ledger") / live.database.parent.name / live.database.name
    database = root / "before" / location
    style_ledger.backup_ledger(live.database, database)
    catalog = style_rules.NATE_STYLE_DIR.resolve()
    if (catalog / ".git").exists():
        paths.add(catalog)
    excluded_file = staff_file.resolve()
    checkouts = capture.save_checkouts(paths, documents, excluded_file)
    proposals = proposal_folders(record, database, style_config.proposals_folder(config.route.doc))
    vault = (Path.home() / "rust/hanadocs").resolve()
    state = record_store.state_root().resolve()
    mounts = freeze_folders(root, checkouts.mounts, proposals, catalog, vault, state, excluded_file)
    configuration: list[CapturedMount] = []
    # Git recovery uses the original checkout of the resolved directory.
    configuration_directory = conf.directory().resolve()
    config_paths = tuple(sorted({configuration_directory, (conf.repository_root() / "config").resolve()}))
    configuration_commits = conf.capture_recovery_commits(config_paths)
    def exclude_staff(directory: str, names: list[str]) -> set[str]:
        return {name for name in names if (Path(directory) / name).resolve() == excluded_file}

    for path in config_paths:
        if path.is_dir():
            mount = CapturedMount(path, Path("configuration") / str(len(configuration)))
            _ = shutil.copytree(path, root / mount.stored, ignore_dangling_symlinks=True, ignore=exclude_staff)
            configuration.append(mount)
    pending = style_ledger.publication_path(row.worktree, "pending-sync")
    effects = (*proposals, pending, plan.parent.parent / "rules",
               vault / "issues", vault / "backlog-rankings.jsonl", state / "record-ids")
    if git(repo, "rev-parse", "HEAD").decode().strip() != tip:
        raise style_ledger.LedgerError(f"{repo}: HEAD changed while copying the selection inputs")
    return SelectionSnapshot(repo, plan, row.unit, row.staff_id, row.worktree.resolve(), tip, location,
                             staff_file, root / STAFF_COPY, style_reader.reader_binary().resolve(), capture, checkouts, mounts,
                             tuple(configuration), configuration_directory, "CONF_DIR" not in os.environ,
                             configuration_commits, effects)


@dataclass(frozen=True)
class StaffRecordIdentity:
    device: int
    inode: int
    digest: bytes

    @classmethod
    def read(cls, record: BufferedReader) -> StaffRecordIdentity:
        status = os.fstat(record.fileno())
        return cls(status.st_dev, status.st_ino, hashlib.file_digest(record, "sha256").digest())


@dataclass(frozen=True)
class LiveStaffRecord:
    path: Path
    initial: StaffRecordIdentity

    def changed(self) -> bool:
        try:
            with self.path.open("rb") as record:
                return StaffRecordIdentity.read(record) != self.initial
        except OSError as error:
            raise style_ledger.LedgerError(f"inconclusive: cannot read the live staff record {self.path}: {error}") from error


def save_staff_copy(record: LiveStaffRecord, target: Path) -> bool:
    """Copy the live staff record for the trials. Return whether it changed after the capture began."""
    try:
        with record.path.open("rb") as source:
            identity = StaffRecordIdentity.read(source)
            _ = source.seek(0)
            with target.open("xb") as copy:
                shutil.copyfileobj(source, copy)
    except OSError as error:
        raise style_ledger.LedgerError(f"inconclusive: cannot copy the live staff record {record.path}: {error}") from error
    return identity != record.initial


@contextmanager
def live_staff_record() -> Generator[LiveStaffRecord]:
    if not staff.is_owner():
        raise style_ledger.LedgerError("selection requires a local staff authority. Run on the staff owner host.")
    path = staff.record_path().absolute()
    try:
        record = path.open("rb")
    except OSError as error:
        raise style_ledger.LedgerError(f"inconclusive: cannot open the live staff record {path}: {error}") from error
    with record:
        try:
            identity = StaffRecordIdentity.read(record)
        except OSError as error:
            raise style_ledger.LedgerError(f"inconclusive: cannot read the live staff record {path}: {error}") from error
        yield LiveStaffRecord(path, identity)


@contextmanager
def private_snapshot(repo: Path, unit: str) -> Generator[
        tuple[style_ledger.LedgerLocation, SelectionSnapshot, bool]]:
    """Capture the selection inputs and a private staff copy. The flag reports a staff change during the capture."""
    with live_staff_record() as record, copies.live_worktree_capture() as capture:
        with conf_reads.record_reads(capture.root / "snapshot-config-reads"):
            shift_log = str(capture.root / "snapshot-config-shifts") if conf_reads.shift_reads_enabled() else ""
            previous = conf_reads.set_shift_read_log(shift_log)
            try:
                live = style_ledger.ledger_location(repo)
                saved = snapshot(capture, live.repo, unit, live, record.path)
            finally:
                _ = conf_reads.set_shift_read_log(previous)
        yield live, saved, save_staff_copy(record, saved.staff_copy)


class SelectionInterrupted(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum: int = signum


@contextmanager
def stop_on_signal() -> Generator[None]:
    def stop(signum: int, frame: object) -> None:
        del frame
        for item in STOP_SIGNALS:
            _ = signal.signal(item, signal.SIG_IGN)
        cancellation.stop(SelectionInterrupted(signum))

    previous = {item: signal.signal(item, stop) for item in STOP_SIGNALS}
    try:
        yield
    finally:
        for item, handler in previous.items():
            _ = signal.signal(item, handler)


def selection_process(command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    unblocked = ",".join(item.name for item in STOP_SIGNALS if item not in previous)
    launch = ["env", f"--default-signal={unblocked}", *command] if unblocked else command
    try:
        _ = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        with subprocess.Popen(launch, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as child:
            try:
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous)
                output, errors = child.communicate()
            except BaseException:
                try:
                    send_process_group(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            return subprocess.CompletedProcess(command, child.returncode, output, errors)
    finally:
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def run_and_record_files(report: Path, paths: tuple[Path, ...], command: list[str]) -> int:
    """Run selection and read its files from the same mount namespace."""
    result = subprocess.run(command, check=False)
    if result.returncode in SELECTION_EXIT_CODES:
        files = effect_files((path, path) for path in paths)
        rows = [(str(path), "bytes", data.hex()) if isinstance(data, bytes) else (str(path), "link", data)
                for path, data in files.items()]
        _ = report.write_text(json.dumps(rows), encoding="utf-8")
    return result.returncode


def read_effect_files(report: Path) -> dict[Path, bytes | str]:
    rows = cast(list[tuple[str, str, str]], json.loads(report.read_text(encoding="utf-8")))
    return {Path(path): bytes.fromhex(data) if kind == "bytes" else data for path, kind, data in rows}


def prepare_worktree_copy(saved: SelectionSnapshot, private: Path) -> None:
    saved.capture.copy_trial_mounts(private, saved.checkouts)
    (private / "tmp").mkdir()


def prepare_copy(saved: SelectionSnapshot, folder: Path, private: Path) -> None:
    prepare_worktree_copy(saved, private)
    _ = shutil.copytree(folder / "before" / "ledger", private / "ledger")


@dataclass(frozen=True)
class SelectionView:
    mounts: list[str]
    environment: dict[str, str]
    entrypoint: list[str]


def selection_view(saved: SelectionSnapshot, folder: Path, private: Path,
                   source: style_config.ReaderSource, bwrap: str) -> SelectionView:
    arguments = [bwrap, "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    # Keep the private test files visible when the device mount hides them.
    test_folder = build_folders.active_test_run_folder() or folder
    device_root = Path("/dev")
    if test_folder != device_root and test_folder.is_relative_to(device_root):
        arguments.extend(("--ro-bind", str(test_folder), str(test_folder)))
    arguments.extend(("--overlay-src", "/tmp", "--tmp-overlay", "/tmp"))
    locks = Path.home() / ".local/state/proposal-issue/locks"
    if not locks.is_dir():
        parent = locks.parent
        while not parent.is_dir():
            parent = parent.parent
        # Bubblewrap needs a writable parent to create the missing mount point.
        arguments.extend(("--overlay-src", str(parent), "--tmp-overlay", str(parent)))
    arguments.extend(("--bind", str(private), str(private)))
    arguments.extend(saved.checkouts.bind_objects())
    for mount in saved.mounts:
        arguments.extend(mount.bind(private))
    for mount in saved.configuration:
        arguments.extend(mount.bind(folder, read_only=True))
    arguments.extend(("--tmpfs", str(locks)))
    # Each trial reads the staff copy from the capture, so a live staff change cannot reach it.
    arguments.extend(("--ro-bind", str(saved.staff_copy), str(saved.staff_file)))
    # Redirect config traces inside the namespace, where the trial can write them.
    for name in (conf_reads.CONF_READ_LOG, conf_reads.CONF_SHIFT_READ_LOG):
        if os.environ.get(name):
            arguments.extend(("--setenv", name, str(private / "tmp" / name)))
    environment = {**os.environ, "STYLE_READER_BINARY": str(saved.binary),
                   "STYLE_TEST_SELECTION_SOURCE": source.value, "STYLE_LEDGER_STATE_DIR": str(private / "ledger"),
                   "XDG_CACHE_HOME": str(private / "cache"), "GIT_OPTIONAL_LOCKS": "0",
                   "TMPDIR": str(private / "tmp"),
                   "CONF_DIR": str(saved.configuration_directory),
                   conf.RECOVERY_REPOSITORY_FALLBACK_ENV: "1" if saved.configuration_uses_default else "0",
                   conf.RECOVERY_COMMITS_ENV: json.dumps(saved.configuration_commits),
                   "PYTHONDONTWRITEBYTECODE": "1"}
    entrypoint = [sys.executable, str(Path(style_plan.__file__).resolve()), "next-phase", "--unit", saved.unit,
                  "--plan", str(saved.plan), "--repo", str(saved.repo)]
    return SelectionView([*arguments, "--"], environment, entrypoint)


def python_runner(code: str, *arguments: str) -> list[str]:
    return [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv.pop(1))\n" + code,
            str(Path(__file__).resolve().parents[2]), *arguments]


def drop_open_tickets(repo: Path, unit: staff.StaffId) -> None:
    with style_ledger.open_ledger(repo) as ledger:
        for ticket in ledger.ticket_open(unit):
            ledger.ticket_drop(ticket["id"])


def prepare_new_work(saved: SelectionSnapshot, folder: Path) -> None:
    """Drop open tickets and clear the pending sync in the private capture."""
    private = folder / "new-work"
    prepare_worktree_copy(saved, private)
    ledger = private / "ledger"
    ledger.mkdir()
    view = selection_view(saved, folder, private, style_config.ReaderSource.PYTHON, _bubblewrap())
    runner = ("from pathlib import Path\n"
              + "from scripts.production.staff import StaffId\n"
              + "from scripts.style.selection_compare import drop_open_tickets\n"
              + "drop_open_tickets(Path(sys.argv[1]), StaffId(sys.argv[2]))")
    mounts = [*view.mounts[:-1], "--bind", str(folder / "before" / "ledger"), str(ledger), "--"]
    result = selection_process([*mounts, *python_runner(runner, str(saved.repo), saved.staff_id)], view.environment)
    if result.returncode:
        raise style_ledger.LedgerError(f"new-work capture: {failure_detail(result)}")
    pending = style_ledger.publication_path(saved.worktree, "pending-sync")
    saved.private_path(folder / "before", pending).unlink(missing_ok=True)
    shutil.rmtree(private)


@overload
def run_selection(saved: SelectionSnapshot, folder: Path, source: style_config.ReaderSource, bwrap: str, *,
                  trial_scope: None = None) -> SelectionRun: ...


@overload
def run_selection(saved: SelectionSnapshot, folder: Path, source: style_config.ReaderSource, bwrap: str, *,
                  trial_scope: TrialScope) -> SelectionTrial: ...


def run_selection(saved: SelectionSnapshot, folder: Path, source: style_config.ReaderSource, bwrap: str, *,
                  trial_scope: TrialScope | None = None) -> SelectionTrial:
    private = folder / source.value
    prepare_copy(saved, folder, private)
    view = selection_view(saved, folder, private, source, bwrap)
    report = private / "effect-files.json"
    runner = ("from pathlib import Path\n"
              + "from scripts.style.selection_compare import run_and_record_files\n"
              + "split = sys.argv.index('--')\n"
              + "raise SystemExit(run_and_record_files(Path(sys.argv[1]), tuple(map(Path, sys.argv[2:split])), "
              + "sys.argv[split + 1:]))")
    command = python_runner(runner, str(report), *(str(path) for path in saved.effect_paths), "--", *view.entrypoint)
    command = [*view.mounts, *command]
    started = time.monotonic()
    memory_peak = None
    if trial_scope is None:
        result = selection_process(command, view.environment)
        seconds = time.monotonic() - started
        if result.returncode not in SELECTION_EXIT_CODES:
            raise style_ledger.LedgerError(f"{source} selection: {failure_detail(result)}")
    else:
        metrics = private / "scope.json"
        result = trial_scope(command, view.environment, metrics)
        seconds = time.monotonic() - started
        try:
            measurement = read_scope_measurement(metrics)
        except (OSError, ValueError) as error:
            diagnostic = f"cannot read comparison scope measurements: {error} ({failure_detail(result)})"
            return FailedSelectionRun(result.returncode, diagnostic, seconds, None)
        seconds = measurement["seconds"]
        memory_peak = measurement["memory_peak_bytes"]
        if result.returncode not in SELECTION_EXIT_CODES:
            return FailedSelectionRun(result.returncode, failure_detail(result), seconds, memory_peak)
    effects = SelectionEffects(result.returncode, normalize_reply(result.stdout),
                               saved.private_path(private, saved.plan).read_text(encoding="utf-8"),
                               ledger_rows(private / saved.ledger_relative), read_effect_files(report))
    return SelectionRun(effects, seconds, memory_peak)


def append_log(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as log:
        _ = log.write(text)


def _bubblewrap() -> str:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ValueError("selection comparison requires bubblewrap (bwrap) to protect live files")
    return bwrap


type SelectionRunner = Callable[[SelectionSnapshot, Path, style_config.ReaderSource, str], SelectionTrial]
COMPARISON_PATHS: tuple[tuple[ComparisonPath, CaptureStart], ...] = (
    ("new-work", CaptureStart.NEW_WORK),
    ("resume", CaptureStart.CURRENT),
)


def compare_trials(repo: Path, unit: str, start: CaptureStart, run: SelectionRunner, *,
                   reject_queued_sync: bool = False) -> tuple[str, ComparisonResult]:
    bwrap = _bubblewrap()
    with private_snapshot(repo, unit) as (live, saved, staff_changed):
        folder = saved.capture.root
        if start is CaptureStart.NEW_WORK:
            prepare_new_work(saved, folder)
        python = run(saved, folder, style_config.ReaderSource.PYTHON, bwrap)
        rust = run(saved, folder, style_config.ReaderSource.RUST, bwrap)
        changes: tuple[str, ...] = ()
        status: ComparisonStatus = "reader failed"
        if isinstance(python, SelectionRun) and isinstance(rust, SelectionRun):
            if reject_queued_sync and start is CaptureStart.NEW_WORK and any(
                    trial.effects.output.rstrip().endswith("queued main sync") for trial in (python, rust)):
                raise style_ledger.LedgerError("new-work capture: queued main sync blocked selection")
            changes = tuple(differences(python.effects, rust.effects))
            status = ("staff changed" if staff_changed else "differ") if changes else "same"
    stamp = datetime.now(user_zone()).isoformat(timespec="seconds")
    label = f"{stamp} tip {saved.tip}"
    if changes:
        append_log(live.database.parent / DIFFERENCES_LOG, label + "\n" + "".join(changes))
    line = f"{label} python {python.seconds:.2f} s rust {rust.seconds:.2f} s {status}"
    append_log(live.database.parent / COMPARE_LOG, line + "\n")
    return line, {"stamp": stamp, "tip": saved.tip, "status": status,
                  "python": python.summary(), "rust": rust.summary()}


def compare(repo: Path, unit: str, start: CaptureStart = CaptureStart.CURRENT) -> str:
    line, _ = compare_trials(repo, unit, start, run_selection, reject_queued_sync=True)
    return line


def compare_batch(repo: Path, unit: str, count: int, staff_retries: int, report_path: Path,
                  trial_scope: TrialScope) -> int:
    report: ComparisonReport = {
        "schema": 1, "unit": unit, "requested_per_path": count, "staff_retry_limit": staff_retries,
        "status": "incomplete", "runs": [], "staff_changed": 0, "unresolved": [],
        "totals": {path: {"same": 0, "differ": 0, "unresolved": 0} for path, _ in COMPARISON_PATHS},
    }
    run = partial(run_selection, trial_scope=trial_scope)
    with report_path.expanduser().open("x", encoding="utf-8") as output:
        try:
            for path, start in COMPARISON_PATHS:
                totals = report["totals"][path]
                for number in range(1, count + 1):
                    for attempt in range(staff_retries + 1):
                        _, result = compare_trials(repo, unit, start, run)
                        report["runs"].append({**result, "path": path, "number": number})
                        if result["status"] == "staff changed":
                            report["staff_changed"] += 1
                            if attempt < staff_retries:
                                continue
                            reason = "staff retry limit"
                        elif result["status"] == "differ":
                            totals["differ"] += 1
                            report["status"] = "differ"
                            return 1
                        elif result["status"] == "reader failed":
                            reason = "reader failed"
                        elif path in result["python"]["refill_paths"] and path in result["rust"]["refill_paths"]:
                            totals["same"] += 1
                            break
                        else:
                            reason = "path not reached"
                        totals["unresolved"] += 1
                        report["unresolved"].append({"path": path, "number": number, "reason": reason})
                        break
            report["status"] = "unresolved" if report["unresolved"] else "same"
            return 2 if report["unresolved"] else 0
        finally:
            json.dump(report, output, indent=2)
            _ = output.write("\n")



FACT_DATABASE = "selection.sqlite"
FACT_STORE_FILES = tuple(FACT_DATABASE + suffix for suffix in ("", "-wal", "-shm", "-journal"))
SCENARIOS: tuple[tuple[Scenario, int, float], ...] = (
    ("cold", 3, 10.0), ("no_change", 20, 1.0), ("one_commit", 20, 3.0), ("assign", 20, 3.0),
)


def transfer_fact_store(source: Path, target: Path, *, preserve_source: bool = False) -> None:
    for name in FACT_STORE_FILES:
        entry = source / name
        if entry.is_file():
            if preserve_source:
                _ = shutil.copyfile(entry, target / name)
            else:
                _ = entry.rename(target / name)


def warmup_status(trial: Trial, database: Path, source: style_config.ReaderSource) -> WarmupStatus:
    if trial["exit_code"] not in SELECTION_EXIT_CODES:
        return "failed"
    if trial["reply_kind"] in ("repair_first", "unavailable"):
        return "blocked"
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            tables = cast(list[tuple[str]], connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND substr(name, 1, 7) != 'sqlite_'"
            ).fetchall())
            if any(connection.execute(f"SELECT 1 FROM {quote_identifier(name)} LIMIT 1").fetchone()
                   for name, in tables if source is style_config.ReaderSource.RUST
                   or name in PYTHON_REFILL_MEMO - {"refill_tables"}):
                return "ready"
    except sqlite3.Error:
        pass
    return "store unusable"


def commit_trial_change(repo: Path, number: str) -> None:
    """Commit a change to one clean Rust file in the private unit worktree."""
    _ = git(repo, "symbolic-ref", "--quiet", "HEAD")
    files = git(repo, "ls-files", "-z", "--", "*.rs").split(b"\0")
    for entry in files:
        if not entry:
            continue
        name = os.fsdecode(entry)
        path = repo / name
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(repo):
            continue
        if git(repo, "diff", "--name-only", "HEAD", "--", name):
            continue
        if not any((parent / "Cargo.toml").is_file() for parent in path.parents if parent.is_relative_to(repo)):
            continue
        with path.open("ab") as source:
            _ = source.write(f"\n// Selection measurement {number}\n".encode())
        _ = git(repo, "-c", "user.name=Selection measurement", "-c", "user.email=selection-measure@example.invalid",
                "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "--no-verify", "--only",
                "-m", "Selection measurement", "--", name)
        return
    raise ValueError(f"{repo}: no clean tracked Rust file in a crate for the one_commit trial")


def run_trial_scope(command: list[str], environment: dict[str, str], metrics: Path, *,
                    memory_limit: int = 2**31) -> subprocess.CompletedProcess[str]:
    runner = ("from pathlib import Path\n"
              + "from scripts.style.style_selection_compare_support import run_in_scope\n"
              + "raise SystemExit(run_in_scope(Path(sys.argv[1]), sys.argv[3:], memory_limit=int(sys.argv[2])))")
    scoped = ["systemd-run", "--user", "--scope", "--slice-inherit", "--collect", "--quiet",
              "-p", "MemoryAccounting=yes", "-p", "TasksAccounting=yes", "-p", f"MemoryMax={memory_limit}",
              "-p", "MemorySwapMax=0", "-p", "OOMPolicy=continue", "--",
              *python_runner(runner, str(metrics), str(memory_limit), *command)]
    return selection_process(scoped, environment)


def run_python_measurement(arguments: list[str]) -> int:
    """Time the Python selector in the private trial process."""
    with style_next_adapter.record_next_phase(time.monotonic()):
        times = style_next_adapter.next_stage_times.get()
        assert times is not None
        times.measured = True

        def timed[R, **P](stage: style_stage_times.AdapterStage, action: Callable[P, R]) -> Callable[P, R]:
            @wraps(action)
            def call(*args: P.args, **kwargs: P.kwargs) -> R:
                return times.call(stage, action, *args, **kwargs)

            return call

        setattr(berth_board, "read_board", timed("board", berth_board.read_board))
        setattr(style_plan, "busy_files", timed("dirty_paths", style_plan.busy_files))
        # Use the adapter's selection slot. The measurement labels it as Python selection.
        setattr(style_plan, "select_family_work", timed("cargo_style", style_plan.select_family_work))
        return style_plan.main(arguments)


def measure_trial(view: SelectionView, private: Path, trial_scope: TrialScope,
                  source: style_config.ReaderSource) -> Trial:
    timing = private / "stages"
    timing.mkdir()
    view.environment[style_stage_times.STAGE_DIRECTORY] = str(timing)
    metrics = private / "scope.json"
    entrypoint = view.entrypoint
    if source is style_config.ReaderSource.PYTHON:
        runner = ("from scripts.style.selection_compare import run_python_measurement\n"
                  + "raise SystemExit(run_python_measurement(sys.argv[1:]))")
        entrypoint = python_runner(runner, *entrypoint[2:])
    load_average_1m = os.getloadavg()[0]
    result = trial_scope([*view.mounts, *entrypoint], view.environment, metrics)
    if not metrics.is_file():
        raise ValueError(f"trial scope: {failure_detail(result)}")
    measured = read_scope_measurement(metrics)
    adapter = style_stage_times.read_reports(sorted(timing.glob("adapter-*.json")), style_stage_times.ADAPTER_STAGES)
    if source is style_config.ReaderSource.PYTHON:
        for report in adapter:
            for stage in report["stages"]:
                if stage["name"] == "cargo_style":
                    stage["name"] = "selection"
    rust = style_stage_times.read_reports(sorted(timing.glob("cargo-style-*.json")), style_stage_times.RUST_STAGES)
    return {**measured, "load_average_1m": load_average_1m,
            "exit_code": result.returncode, "reply_kind": reply_kind(result.stdout, result.returncode),
            "adapter_stages": adapter or "not measured", "rust_stages": rust or "not measured",
            "diagnostic": failure_detail(result) if result.returncode not in SELECTION_EXIT_CODES else ""}


def measure_scenario_trial(saved: SelectionSnapshot, folder: Path, bwrap: str, scenario: Scenario, index: int,
                           trial_scope: TrialScope, source: style_config.ReaderSource,
                           cache: Path, report: ScenarioReport) -> None:
    private = folder / "trial"
    memo = cache / "python.sqlite"
    python = source is style_config.ReaderSource.PYTHON
    prepare_copy(saved, folder, private)
    try:
        view = selection_view(saved, folder, private, source, bwrap)
        ledger = private / saved.ledger_relative
        if python:
            restore_python_memo(ledger, memo)
        else:
            transfer_fact_store(cache, ledger.parent, preserve_source=scenario == "one_commit")
        if scenario == "one_commit" and index != 0:
            runner = ("from pathlib import Path\n"
                      + "from scripts.style.selection_compare import commit_trial_change\n"
                      + "commit_trial_change(Path(sys.argv[1]), sys.argv[2])")
            result = selection_process([*view.mounts, *python_runner(runner, str(saved.worktree), str(index))],
                                       view.environment)
            if result.returncode:
                raise ValueError(f"one_commit setup: {failure_detail(result)}")
        trial = measure_trial(view, private, trial_scope, source)
        kind = trial["reply_kind"]
        if kind in ("repair_first", "unavailable"):
            report["blocked"][kind] = report["blocked"].get(kind, 0) + 1
        if index == 0:
            status = warmup_status(trial, ledger if python else ledger.with_name(FACT_DATABASE), source)
            report["warmup"] = {"status": status, "trial": trial}
            if status != "ready":
                return
        else:
            report["trials"].append(trial)
        if index == 0 or scenario in ("no_change", "assign"):
            if python:
                save_python_memo(ledger, memo)
            else:
                transfer_fact_store(ledger.parent, cache)
    finally:
        shutil.rmtree(private)


def measure_scenario(saved: SelectionSnapshot, folder: Path, bwrap: str, scenario: Scenario, count: int,
                     target: float, trial_scope: TrialScope,
                     sources: tuple[style_config.ReaderSource, ...]) -> dict[style_config.ReaderSource, ScenarioReport]:
    reports: dict[style_config.ReaderSource, ScenarioReport] = {
        source: {"summary": {"trials": 0, "target_seconds": target, "status": "not reached"},
                 "trials": [], "blocked": {}}
        for source in sources
    }
    cache_root = folder / "warm-store"
    for source in sources:
        (cache_root / source.value).mkdir(parents=True)
    try:
        for index in range(1 if scenario == "cold" else 0, count + 1):
            for source, report in reports.items():
                if "warmup" in report and report["warmup"]["status"] != "ready":
                    continue
                measure_scenario_trial(saved, folder, bwrap, scenario, index, trial_scope, source,
                                       cache_root / source.value, report)
    finally:
        shutil.rmtree(cache_root)
    for report in reports.values():
        if "warmup" not in report or report["warmup"]["status"] == "ready":
            report["summary"] = summarize_trials(report["trials"], target, scenario, count)
    return reports


def measure(repo: Path, unit: str, count: int | None, report: Path, trial_scope: TrialScope = run_trial_scope, *,
            start: CaptureStart = CaptureStart.CURRENT,
            source: style_config.ReaderSource = style_config.ReaderSource.RUST,
            python_report: Path | None = None, warm_count: int | None = None) -> int:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ValueError("selection measurement requires bubblewrap (bwrap) to protect live files")
    if not sys.platform.startswith("linux"):
        raise ValueError("selection measurement requires Linux cgroup v2")
    outputs = [(source, report.expanduser())]
    if python_report is not None:
        python_report = python_report.expanduser()
        if source is style_config.ReaderSource.PYTHON or report.expanduser().resolve() == python_report.resolve():
            raise ValueError("--python-report requires a separate Rust report")
        outputs.insert(0, (style_config.ReaderSource.PYTHON, python_report))
    for _, path in outputs:
        if path.exists():
            raise FileExistsError(f"measurement report already exists: {path}")
    with private_snapshot(repo, unit) as (_, saved, _record):
        folder = saved.capture.root
        if start is CaptureStart.NEW_WORK:
            prepare_new_work(saved, folder)
        failed = measure_capture(saved, folder, bwrap, count, warm_count, outputs, trial_scope)
    return 2 if failed else 0


def measure_capture(saved: SelectionSnapshot, folder: Path, bwrap: str, count: int | None, warm_count: int | None,
                    outputs: list[tuple[style_config.ReaderSource, Path]], trial_scope: TrialScope) -> bool:
    failed = False
    sources = tuple(source for source, _ in outputs)
    measurements: dict[style_config.ReaderSource, MeasurementReport] = {
        source: {"schema": 1, "tip": saved.tip, "unit": saved.unit, "source": source, "scenarios": {}}
        for source in sources
    }
    for name, default_count, target in SCENARIOS:
        trials = count if count is not None else default_count
        if name != "cold" and warm_count is not None:
            trials = warm_count
        groups = measure_scenario(saved, folder, bwrap, name, trials, target, trial_scope, sources)
        for source, group in groups.items():
            measurements[source]["scenarios"][name] = group
            summary = group["summary"]
            failed |= any(trial["exit_code"] not in SELECTION_EXIT_CODES for trial in group["trials"])
            prefix = f"{source.value} " if len(sources) > 1 else ""
            line = f"{prefix}{name} {summary['trials']} trials"
            if summary["status"] == "met" or summary["status"] == "missed":
                line += (f" median {summary['median_seconds']:.3f} s p95 {summary['p95_seconds']:.3f} s"
                         + f" max {summary['max_seconds']:.3f} s")
            else:
                line += " median n/a p95 n/a max n/a"
            line += f" target < {target:g} s {summary['status']}"
            if summary["status"] == "insufficient samples":
                line += f" ({summary['trials']} eligible of {summary['requested_trials']} requested)"
            if "warmup" in group and group["warmup"]["status"] != "ready":
                status = group["warmup"]["status"]
                failed |= status == "failed"
                line += f", warmup {status}"
            for kind, blocked in group["blocked"].items():
                line += f", {kind} {blocked}"
            print(line, flush=True)
    for source, path in outputs:
        with path.open("x", encoding="utf-8") as output:
            json.dump(measurements[source], output, indent=2)
            _ = output.write("\n")
    return failed


def positive_integer(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("enter a positive integer")
    return number


def nonnegative_retries(value: str) -> int:
    retries = int(value)
    if retries < 0:
        raise argparse.ArgumentTypeError("staff retries must be nonnegative")
    return retries


class Arguments(argparse.Namespace):
    command: str = ""
    repo: Path = Path()
    unit: str = ""
    trials: int | None = None
    warm_trials: int | None = None
    report: Path = Path()
    source: style_config.ReaderSource = style_config.ReaderSource.RUST
    python_report: Path | None = None
    start: CaptureStart = CaptureStart.CURRENT
    count: int = 10
    staff_retries: int = 2
    memory_gib: int = 4


def main(argv: list[str], *, trial_scope: TrialScope | None = None,
         comparison_scope: TrialScope | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    benchmark = commands.add_parser("measure")
    batch = commands.add_parser("batch", help="compare both refill paths")
    for command in (run, benchmark, batch):
        _ = command.add_argument("--repo", type=Path, required=True)
        _ = command.add_argument("--unit", required=True)
    for command in (run, benchmark):
        _ = command.add_argument("--new-work", dest="start", action="store_const", const=CaptureStart.NEW_WORK,
                                 default=CaptureStart.CURRENT, help="drop open tickets in the private capture")
    _ = benchmark.add_argument("--trials", type=positive_integer)
    _ = benchmark.add_argument("--warm-trials", type=positive_integer, help="override the trial count for warm cases")
    _ = benchmark.add_argument("--memory-gib", type=positive_integer, default=2,
                               help="memory limit in GiB for each trial (default: %(default)s)")
    _ = benchmark.add_argument("--source", type=style_config.ReaderSource, choices=list(style_config.ReaderSource),
                               default=Arguments.source, help="ticket selector (default: %(default)s)")
    _ = benchmark.add_argument("--python-report", type=Path, help="alternate Python and Rust on the same private capture")
    for command in (benchmark, batch):
        _ = command.add_argument("--report", type=Path, required=True)
    _ = batch.add_argument("--trials", dest="count", type=positive_integer, default=Arguments.count,
                           help="comparisons per path (default: %(default)s)")
    _ = batch.add_argument("--staff-retries", type=nonnegative_retries, default=Arguments.staff_retries,
                           help="retries per comparison after a staff change (default: %(default)s)")
    _ = batch.add_argument("--memory-gib", type=positive_integer, default=Arguments.memory_gib,
                           help="memory limit in GiB for each trial (default: %(default)s)")
    args = parser.parse_args(argv, namespace=Arguments())
    try:
        with stop_on_signal():
            if args.command == "batch":
                scope = comparison_scope or partial(run_trial_scope, memory_limit=args.memory_gib * 2**30)
                return compare_batch(args.repo, args.unit, args.count, args.staff_retries, args.report, scope)
            if args.command == "measure":
                scope = trial_scope or partial(run_trial_scope, memory_limit=args.memory_gib * 2**30)
                return measure(args.repo, args.unit, args.trials, args.report, scope, start=args.start,
                               source=args.source, python_report=args.python_report, warm_count=args.warm_trials)
            print(compare(args.repo, args.unit, args.start))
    except SelectionInterrupted as stop:
        return 128 + stop.signum
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, copies.CopyError,
            production_doc.Refusal, style_reader.ReaderError) as error:
        print(f"selection_compare: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
