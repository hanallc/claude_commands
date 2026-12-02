#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Compare Python and Rust selection on private copies of one unit's inputs."""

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
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from scripts.lib import conf, git_files
from scripts.lib.process_failure import failure_detail
from scripts.lib.user_zone import user_zone
from scripts.production import production_doc, record_store, staff, unit_lookup
from scripts.style import style_config, style_ledger, style_plan, style_reader, style_rules
from scripts.style.style_selection_compare_support import SelectionEffects, differences, effect_files, ledger_rows, normalize_reply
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
    return SelectionSnapshot(repo, plan, row.unit, tip, location,
                             staff_file, style_reader.reader_binary().resolve(), mounts, tuple(configuration),
                             configuration_directory, "CONF_DIR" not in os.environ, configuration_commits, objects, effects)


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
                    os.killpg(child.pid, signal.SIGKILL)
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


def run_selection(saved: SelectionSnapshot, folder: Path, source: style_config.ReaderSource, bwrap: str) -> SelectionRun:
    private = folder / source.value
    _ = shutil.copytree(folder / "before", private, symlinks=True)
    temporary = private / "tmp"
    temporary.mkdir()
    arguments = [bwrap, "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    arguments.extend(("--overlay-src", "/tmp", "--tmp-overlay", "/tmp"))
    arguments.extend(("--bind", str(private), str(private)))
    for objects in saved.objects:
        arguments.extend(("--ro-bind", str(objects.live), str(objects.private_name)))
    for mount in saved.mounts:
        arguments.extend(mount.bind(private))
    for mount in saved.configuration:
        arguments.extend(mount.bind(folder, read_only=True))
    for objects in saved.objects:
        alternates = saved.private_path(private, objects.live) / "info" / "alternates"
        _ = alternates.write_bytes(os.fsencode(objects.private_name) + b"\n")
    report = private / "effect-files.json"
    runner = ("import sys; from pathlib import Path\n"
              + "sys.path.insert(0, sys.argv[1])\n"
              + "from scripts.style.selection_compare import run_and_record_files\n"
              + "split = sys.argv.index('--')\n"
              + "raise SystemExit(run_and_record_files(Path(sys.argv[2]), tuple(map(Path, sys.argv[3:split])), "
              + "sys.argv[split + 1:]))")
    command = [sys.executable, "-c", runner, str(Path(__file__).resolve().parents[2]), str(report),
               *(str(path) for path in saved.effect_paths), "--",
               sys.executable, str(Path(style_plan.__file__).resolve()), "next-phase", "--unit", saved.unit,
               "--plan", str(saved.plan), "--repo", str(saved.repo)]
    environment = {**os.environ, "STAFF_FILE": str(saved.staff_file), "STYLE_READER_BINARY": str(saved.binary),
                   "STYLE_TEST_SELECTION_SOURCE": source.value, "STYLE_LEDGER_STATE_DIR": str(private / "ledger"),
                   "XDG_CACHE_HOME": str(private / "cache"), "GIT_OPTIONAL_LOCKS": "0",
                   "TMPDIR": str(temporary),
                   "CONF_DIR": str(saved.configuration_directory),
                   conf.RECOVERY_REPOSITORY_FALLBACK_ENV: "1" if saved.configuration_uses_default else "0",
                   conf.RECOVERY_COMMITS_ENV: json.dumps(saved.configuration_commits),
                   "PYTHONDONTWRITEBYTECODE": "1"}
    started = time.monotonic()
    result = selection_process([*arguments, "--", *command], environment)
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


def compare(repo: Path, unit: str) -> str:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise ValueError("selection comparison requires bubblewrap (bwrap) to protect live files")
    live = style_ledger.ledger_location(repo)
    with tempfile.TemporaryDirectory(prefix="selection-compare-") as temporary:
        folder = Path(temporary).resolve()
        saved = snapshot(folder, live.repo, unit, live)
        python = run_selection(saved, folder, style_config.ReaderSource.PYTHON, bwrap)
        rust = run_selection(saved, folder, style_config.ReaderSource.RUST, bwrap)
        changes = tuple(differences(python.effects, rust.effects))
    status = "differ" if changes else "same"
    stamp = datetime.now(user_zone()).isoformat(timespec="seconds")
    label = f"{stamp} tip {saved.tip}"
    if changes:
        append_log(live.database.parent / DIFFERENCES_LOG, label + "\n" + "".join(changes))
    line = f"{label} python {python.seconds:.2f} s rust {rust.seconds:.2f} s {status}"
    append_log(live.database.parent / COMPARE_LOG, line + "\n")
    return line


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    run = commands.add_parser("run")
    _ = run.add_argument("--repo", type=Path, required=True)
    _ = run.add_argument("--unit", required=True)
    args = parser.parse_args(argv)
    try:
        with stop_on_signal():
            print(compare(cast(Path, args.repo), cast(str, args.unit)))
    except SelectionInterrupted as stop:
        return 128 + stop.signum
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError,
            production_doc.Refusal, style_reader.ReaderError) as error:
        print(f"selection_compare: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
