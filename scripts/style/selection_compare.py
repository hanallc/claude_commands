#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Compare or measure selection on private copies of one unit's inputs."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import cast

from scripts.lib import build_folders, conf, conf_reads, git_files
from scripts.lib.process_failure import failure_detail
from scripts.lib.process_group import send_process_group
from scripts.lib.user_zone import user_zone
from scripts.production import production_doc, record_store, staff, unit_lookup
from scripts.style import style_config, style_ledger, style_plan, style_reader, style_rules, style_stage_times
from scripts.style.style_selection_compare_support import (
    MeasurementReport, Scenario, ScenarioReport, SelectionEffects, Trial, WarmupStatus,
    differences, effect_files, ledger_rows, normalize_reply, quote_identifier, read_scope_measurement, reply_kind,
    summarize_trials,
)
from scripts.style.unit_files import unit_worktrees
from scripts.style.unit_plans import unit_plan_path

COMPARE_LOG = "selection_compare.log"
DIFFERENCES_LOG = "selection_compare_differences.log"
SELECTION_EXIT_CODES = frozenset({0, 3, 4, 5, 6})
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)


@dataclass(frozen=True)
class SelectionRun:
    effects: SelectionEffects
    seconds: float


class CaptureStart(Enum):
    CURRENT = "current"
    NEW_WORK = "new-work"


@dataclass(frozen=True)
class MountedCopy:
    live: Path
    stored: Path

    def bind(self, root: Path, *, read_only: bool = False) -> list[str]:
        return ["--ro-bind" if read_only else "--bind", str(root / self.stored), str(self.live)]


@dataclass(frozen=True)
class SharedObjects:
    live: Path
    private_name: Path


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
    binary: Path
    mounts: tuple[MountedCopy, ...]
    configuration: tuple[MountedCopy, ...]
    configuration_directory: Path
    configuration_uses_default: bool
    configuration_commits: dict[str, str]
    objects: tuple[SharedObjects, ...]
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


def copy_worktree(checkout: git_files.Checkout, target: Path, documents: set[Path]) -> None:
    target.mkdir(parents=True)
    names = git(checkout.toplevel, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    files = {checkout.toplevel / os.fsdecode(name) for name in names.split(b"\0") if name}
    files.update(path for path in documents if path.is_relative_to(checkout.toplevel))
    files.update((checkout.toplevel / ".unit.toml", checkout.toplevel / "rustfmt.toml",
                  checkout.toplevel / ".gitignore"))
    dot_git = checkout.toplevel / ".git"
    if dot_git.is_dir():
        (target / ".git").mkdir()
    else:
        files.add(dot_git)
    for path in sorted(files):
        # A replaced directory can contain a symlink in a tracked path's parent.
        if path.parent.resolve() == path.parent:
            copy_entry(path, target / path.relative_to(checkout.toplevel))


def copy_git_directory(source: Path, target: Path, root: Path) -> SharedObjects:
    """Keep the original refs, worktree indexes and private state beside shared objects."""
    _ = git(source.parent, "clone", "--quiet", "--shared", "--mirror", "--", str(source), str(target))
    for entry in target.iterdir():
        if entry.name != "objects":
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
    for entry in source.iterdir():
        if entry.name == "objects" or entry.name.endswith(".lock"):
            continue
        destination = target / entry.name
        if entry.is_dir() and not entry.is_symlink():
            _ = shutil.copytree(entry, destination, symlinks=True, ignore=shutil.ignore_patterns("*.lock"))
        else:
            copy_entry(entry, destination)
    alias = root / "shared-objects" / target.name
    alias.mkdir(parents=True)
    return SharedObjects(source / "objects", alias)


def copy_checkouts(root: Path, paths: set[Path], documents: set[Path]) -> tuple[tuple[MountedCopy, ...], tuple[SharedObjects, ...]]:
    mounts: dict[Path, MountedCopy] = {}
    objects: list[SharedObjects] = []

    def mount(path: Path) -> Path:
        entry = MountedCopy(path, Path("mounts") / str(len(mounts)))
        mounts[path] = entry
        return root / "before" / entry.stored

    (root / "before" / "mounts").mkdir(parents=True)
    for path in sorted(paths):
        checkout = git_files.at(path)
        if checkout.toplevel in mounts:
            continue
        copy_worktree(checkout, mount(checkout.toplevel), documents)
        if checkout.common_dir not in mounts:
            objects.append(copy_git_directory(checkout.common_dir, mount(checkout.common_dir), root))
        if checkout.git_dir != checkout.common_dir and not checkout.git_dir.is_relative_to(checkout.common_dir):
            _ = shutil.copytree(checkout.git_dir, mount(checkout.git_dir), symlinks=True)
    return tuple(sorted(mounts.values(), key=lambda entry: entry.live.parts)), tuple(objects)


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


def freeze_folders(root: Path, mounts: tuple[MountedCopy, ...], proposals: tuple[Path, ...],
                   catalog: Path, vault: Path, state: Path) -> tuple[MountedCopy, ...]:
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
        return {name for name in names if name in excluded or (selected and name not in selected)}

    for path in sorted(folders):
        if not path.is_dir():
            continue
        mount = captured.get(path)
        if mount is None:
            mount = MountedCopy(path, Path("mounts") / str(len(captured)))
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
            parent = max((mount for mount in captured.values() if resolved.is_relative_to(mount.live)),
                         key=lambda mount: len(mount.live.parts), default=None)
            if parent is not None:
                target = root / "before" / parent.stored / resolved.relative_to(parent.live)
                if not target.exists():
                    copy_entry(resolved, target)
            elif resolved.is_file():
                mount = MountedCopy(resolved, Path("mounts") / str(len(captured)))
                captured[resolved] = mount
                copy_entry(resolved, root / "before" / mount.stored)
    return tuple(sorted(captured.values(), key=lambda mount: mount.live.parts))


def snapshot(root: Path, repo: Path, unit: str, live: style_ledger.LedgerLocation) -> SelectionSnapshot:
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
    mounts, objects = copy_checkouts(root, paths, documents)
    staff_file = root / "staff.json"
    _ = staff_file.write_text(record.encode(), encoding="utf-8")
    proposals = proposal_folders(record, database, style_config.proposals_folder(config.route.doc))
    vault = (Path.home() / "rust/hanadocs").resolve()
    state = record_store.state_root().resolve()
    mounts = freeze_folders(root, mounts, proposals, catalog, vault, state)
    configuration: list[MountedCopy] = []
    # Git recovery uses the original checkout of the resolved directory.
    configuration_directory = conf.directory().resolve()
    config_paths = tuple(sorted({configuration_directory, (conf.repository_root() / "config").resolve()}))
    configuration_commits = conf.capture_recovery_commits(config_paths)
    for path in config_paths:
        if path.is_dir():
            mount = MountedCopy(path, Path("configuration") / str(len(configuration)))
            _ = shutil.copytree(path, root / mount.stored, ignore_dangling_symlinks=True)
            configuration.append(mount)
    pending = style_ledger.publication_path(row.worktree, "pending-sync")
    effects = (*proposals, pending, plan.parent.parent / "rules",
               vault / "issues", vault / "backlog-rankings.jsonl", state / "record-ids")
    if git(repo, "rev-parse", "HEAD").decode().strip() != tip:
        raise style_ledger.LedgerError(f"{repo}: HEAD changed while copying the selection inputs")
    return SelectionSnapshot(repo, plan, row.unit, row.staff_id, row.worktree.resolve(), tip, location,
                             staff_file, style_reader.reader_binary().resolve(), mounts, tuple(configuration),
                             configuration_directory, "CONF_DIR" not in os.environ, configuration_commits, objects, effects)


def private_snapshot(folder: Path, repo: Path, unit: str) -> tuple[style_ledger.LedgerLocation, SelectionSnapshot]:
    with conf_reads.record_reads(folder / "snapshot-config-reads"):
        shift_log = str(folder / "snapshot-config-shifts") if conf_reads.shift_reads_enabled() else ""
        previous = conf_reads.set_shift_read_log(shift_log)
        try:
            live = style_ledger.ledger_location(repo)
            return live, snapshot(folder, live.repo, unit, live)
        finally:
            _ = conf_reads.set_shift_read_log(previous)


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
        raise SelectionInterrupted(signum)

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


def prepare_worktree_copy(saved: SelectionSnapshot, folder: Path, private: Path) -> None:
    _ = shutil.copytree(folder / "before" / "mounts", private / "mounts", symlinks=True)
    (private / "tmp").mkdir()
    for objects in saved.objects:
        alternates = saved.private_path(private, objects.live) / "info" / "alternates"
        _ = alternates.write_bytes(os.fsencode(objects.private_name) + b"\n")


def prepare_copy(saved: SelectionSnapshot, folder: Path, private: Path) -> None:
    prepare_worktree_copy(saved, folder, private)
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
    for objects in saved.objects:
        arguments.extend(("--ro-bind", str(objects.live), str(objects.private_name)))
    for mount in saved.mounts:
        arguments.extend(mount.bind(private))
    for mount in saved.configuration:
        arguments.extend(mount.bind(folder, read_only=True))
    arguments.extend(("--tmpfs", str(locks)))
    # Redirect config traces inside the namespace, where the trial can write them.
    for name in (conf_reads.CONF_READ_LOG, conf_reads.CONF_SHIFT_READ_LOG):
        if os.environ.get(name):
            arguments.extend(("--setenv", name, str(private / "tmp" / name)))
    environment = {**os.environ, "STAFF_FILE": str(saved.staff_file), "STYLE_READER_BINARY": str(saved.binary),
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
    prepare_worktree_copy(saved, folder, private)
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


def run_selection(saved: SelectionSnapshot, folder: Path, source: style_config.ReaderSource, bwrap: str) -> SelectionRun:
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
    started = time.monotonic()
    result = selection_process([*view.mounts, *command], view.environment)
    seconds = time.monotonic() - started
    if result.returncode not in SELECTION_EXIT_CODES:
        raise style_ledger.LedgerError(f"{source} selection: {failure_detail(result)}")
    effects = SelectionEffects(result.returncode, normalize_reply(result.stdout),
                               saved.private_path(private, saved.plan).read_text(encoding="utf-8"),
                               ledger_rows(private / saved.ledger_relative), read_effect_files(report))
    return SelectionRun(effects, seconds)


def append_log(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as log:
        _ = log.write(text)


def _bubblewrap() -> str:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ValueError("selection comparison requires bubblewrap (bwrap) to protect live files")
    return bwrap


def compare(repo: Path, unit: str, start: CaptureStart = CaptureStart.CURRENT) -> str:
    bwrap = _bubblewrap()
    with tempfile.TemporaryDirectory(prefix="selection-compare-") as temporary:
        folder = Path(temporary).resolve()
        live, saved = private_snapshot(folder, repo, unit)
        if start is CaptureStart.NEW_WORK:
            prepare_new_work(saved, folder)
        python = run_selection(saved, folder, style_config.ReaderSource.PYTHON, bwrap)
        rust = run_selection(saved, folder, style_config.ReaderSource.RUST, bwrap)
        if start is CaptureStart.NEW_WORK and any(
                run.effects.output.rstrip().endswith("queued main sync") for run in (python, rust)):
            raise style_ledger.LedgerError("new-work capture: queued main sync blocked selection")
        changes = tuple(differences(python.effects, rust.effects))
    status = "differ" if changes else "same"
    stamp = datetime.now(user_zone()).isoformat(timespec="seconds")
    label = f"{stamp} tip {saved.tip}"
    if changes:
        append_log(live.database.parent / DIFFERENCES_LOG, label + "\n" + "".join(changes))
    line = f"{label} python {python.seconds:.2f} s rust {rust.seconds:.2f} s {status}"
    append_log(live.database.parent / COMPARE_LOG, line + "\n")
    return line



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


def warmup_status(trial: Trial, private_ledger: Path) -> WarmupStatus:
    if trial["exit_code"] not in SELECTION_EXIT_CODES:
        return "failed"
    if trial["reply_kind"] in ("repair_first", "unavailable"):
        return "blocked"
    database = private_ledger / FACT_DATABASE
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            tables = cast(list[tuple[str]], connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND substr(name, 1, 7) != 'sqlite_'"
            ).fetchall())
            if any(connection.execute(f"SELECT 1 FROM {quote_identifier(name)} LIMIT 1").fetchone() for name, in tables):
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


type TrialScope = Callable[[list[str], dict[str, str], Path], subprocess.CompletedProcess[str]]


def run_trial_scope(command: list[str], environment: dict[str, str], metrics: Path) -> subprocess.CompletedProcess[str]:
    runner = ("from pathlib import Path\n"
              + "from scripts.style.style_selection_compare_support import run_in_scope\n"
              + "raise SystemExit(run_in_scope(Path(sys.argv[1]), sys.argv[2:]))")
    scoped = ["systemd-run", "--user", "--scope", "--slice-inherit", "--collect", "--quiet",
              "-p", "MemoryAccounting=yes", "-p", "TasksAccounting=yes", "-p", "MemoryMax=2G",
              "-p", "MemorySwapMax=0", "-p", "OOMPolicy=continue", "--",
              *python_runner(runner, str(metrics), *command)]
    return selection_process(scoped, environment)


def measure_trial(view: SelectionView, private: Path, trial_scope: TrialScope) -> Trial:
    timing = private / "stages"
    timing.mkdir()
    view.environment[style_stage_times.STAGE_DIRECTORY] = str(timing)
    metrics = private / "scope.json"
    result = trial_scope([*view.mounts, *view.entrypoint], view.environment, metrics)
    if not metrics.is_file():
        raise ValueError(f"trial scope: {failure_detail(result)}")
    measured = read_scope_measurement(metrics)
    adapter = style_stage_times.read_reports(sorted(timing.glob("adapter-*.json")), style_stage_times.ADAPTER_STAGES)
    rust = style_stage_times.read_reports(sorted(timing.glob("cargo-style-*.json")), style_stage_times.RUST_STAGES)
    return {**measured, "exit_code": result.returncode, "reply_kind": reply_kind(result.stdout, result.returncode),
            "adapter_stages": adapter or "not measured", "rust_stages": rust or "not measured",
            "diagnostic": failure_detail(result) if result.returncode not in SELECTION_EXIT_CODES else ""}


def measure_scenario(saved: SelectionSnapshot, folder: Path, bwrap: str, scenario: Scenario, count: int,
                     target: float, trial_scope: TrialScope) -> ScenarioReport:
    private = folder / "trial"
    cache = folder / "warm-store"
    cache.mkdir()
    trials: list[Trial] = []
    report: ScenarioReport = {"summary": {"trials": 0, "target_seconds": target, "status": "not reached"},
                              "trials": trials, "blocked": {}}
    warm = scenario != "cold"
    for index in range(0 if warm else 1, count + 1):
        prepare_copy(saved, folder, private)
        view = selection_view(saved, folder, private, style_config.ReaderSource.RUST, bwrap)
        private_ledger = (private / saved.ledger_relative).parent
        transfer_fact_store(cache, private_ledger, preserve_source=scenario == "one_commit")
        if scenario == "one_commit" and index != 0:
            runner = ("from pathlib import Path\n"
                      + "from scripts.style.selection_compare import commit_trial_change\n"
                      + "commit_trial_change(Path(sys.argv[1]), sys.argv[2])")
            result = selection_process([*view.mounts, *python_runner(runner, str(saved.worktree), str(index))],
                                       view.environment)
            if result.returncode:
                raise ValueError(f"one_commit setup: {failure_detail(result)}")
        trial = measure_trial(view, private, trial_scope)
        kind = trial["reply_kind"]
        if kind in ("repair_first", "unavailable"):
            report["blocked"][kind] = report["blocked"].get(kind, 0) + 1
        if index == 0:
            status = warmup_status(trial, private_ledger)
            report["warmup"] = {"status": status, "trial": trial}
            if status != "ready":
                shutil.rmtree(private)
                break
        else:
            trials.append(trial)
        if index == 0 or (warm and scenario != "one_commit"):
            transfer_fact_store(private_ledger, cache)
        shutil.rmtree(private)
    shutil.rmtree(cache)
    if "warmup" not in report or report["warmup"]["status"] == "ready":
        report["summary"] = summarize_trials(trials, target, scenario, count)
    return report


def measure(repo: Path, unit: str, count: int | None, report: Path, trial_scope: TrialScope = run_trial_scope, *,
            start: CaptureStart = CaptureStart.CURRENT) -> int:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ValueError("selection measurement requires bubblewrap (bwrap) to protect live files")
    if not sys.platform.startswith("linux"):
        raise ValueError("selection measurement requires Linux cgroup v2")
    report = report.expanduser()
    if report.exists():
        raise FileExistsError(f"measurement report already exists: {report}")
    lines: list[str] = []
    failed = False
    with tempfile.TemporaryDirectory(prefix="selection-measure-") as temporary:
        folder = Path(temporary).resolve()
        _, saved = private_snapshot(folder, repo, unit)
        if start is CaptureStart.NEW_WORK:
            prepare_new_work(saved, folder)
        measurement: MeasurementReport = {"schema": 1, "tip": saved.tip, "unit": saved.unit, "scenarios": {}}
        for name, default_count, target in SCENARIOS:
            group = measure_scenario(saved, folder, bwrap, name, count if count is not None else default_count,
                                     target, trial_scope)
            measurement["scenarios"][name] = group
            summary = group["summary"]
            failed |= any(trial["exit_code"] not in SELECTION_EXIT_CODES for trial in group["trials"])
            line = f"{name} {summary['trials']} trials"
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
            lines.append(line)
    with report.open("x", encoding="utf-8") as output:
        json.dump(measurement, output, indent=2)
        _ = output.write("\n")
    print("\n".join(lines))
    return 2 if failed else 0


def positive_trials(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("trials must be positive")
    return count


class Arguments(argparse.Namespace):
    command: str = ""
    repo: Path = Path()
    unit: str = ""
    trials: int | None = None
    report: Path = Path()
    start: CaptureStart = CaptureStart.CURRENT


def main(argv: list[str], *, trial_scope: TrialScope = run_trial_scope) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    benchmark = commands.add_parser("measure")
    for command in (run, benchmark):
        _ = command.add_argument("--repo", type=Path, required=True)
        _ = command.add_argument("--unit", required=True)
        _ = command.add_argument("--new-work", dest="start", action="store_const", const=CaptureStart.NEW_WORK,
                                 default=CaptureStart.CURRENT, help="drop open tickets in the private capture")
    _ = benchmark.add_argument("--trials", type=positive_trials)
    _ = benchmark.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv, namespace=Arguments())
    try:
        with stop_on_signal():
            if args.command == "measure":
                return measure(args.repo, args.unit, args.trials, args.report, trial_scope, start=args.start)
            print(compare(args.repo, args.unit, args.start))
    except SelectionInterrupted as stop:
        return 128 + stop.signum
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError,
            production_doc.Refusal, style_reader.ReaderError) as error:
        print(f"selection_compare: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
