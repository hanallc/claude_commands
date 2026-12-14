#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""The session root in the one unused-folder sweep (List 2828, bob's rule set m2196).

A session folder is <session root>/<folder> (scripts/lib/session_folder.py). The sweep does not read a dot name,
claude-<uid> (tmp_sweep) or run (unit_runs). An unreadable folder is skipped.

Rule A: an ended session folder goes whole. The session ended when all of these hold:
1. No process holds the folder lock.
2. The folder record in .holds is readable and older than build_folders.conf folders.unused_days.
3. No staff row has the record owner's id or the record session as its id or current session. An open pass
   belongs to a worker, which has a staff row.
4. The recorded session does not run. Unknown counts as running.
5. No process of this user uses a path in the folder. Session folders belong to this user. As on /build, the scan
   reads only this user's processes, and a process that it cannot read does not count (nate, Dec 14).
6. Each Git repository in the folder has no work that is not on a remote. A bare repository keeps the folder.

Rule B: in each other folder, only an old Cargo target of a clone goes, by the finished-build-folder rule.
A clone is a folder one to removal_guard.SESSION_CLONE_DEPTH levels down that holds .git and Cargo.toml.
Its target holds CACHEDIR.TAG. The target goes when no process uses the clone (rule 5 scan), no Cargo lock in it is held,
and its last use is older than folders.unused_days. The last use is the newest mtime in the target or of its use
stamp (finished_output.form_last_used, as on /build). No rule reads ctime. Large files and other output stay.

Session rows stay report rows until the session proof record exists, as the Mac rows wait for the macOS
sandbox proof. Run `session_sweep.py prove <list> <list> <list>` after the tests are on main and testcut
passed three report runs in a row; the record names those three removal lists. With the record and
removal.mode=remove, removal holds the folder lock, checks each rule again, and removes through
removal_guard.check_session.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import cast

from scripts.lib import cargo_output, conf, finished_output, removal_guard, session_folder
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lint import tmp_sweep
from scripts.message import session_records
from scripts.production import staff

SESSION_PROOF = "session-removal-proof.json"
PROOF_RUNS = 3
LIST_NAME = re.compile(r"[a-z]+-[0-9a-f]+\.jsonl")
ENDED_REASON = "ended session folder"
TARGET_REASON = "old session clone target"
RECENT = "it was written within folders.unused_days"
CARGO_TAG = "CACHEDIR.TAG"
GIT = ".git"


class SessionKeepReason(Enum):
    NO_RECORD = "the session folder record is absent or cannot be read"
    FOLDER_HELD = "a session holds the folder lock"
    RECENT_RECORD = "the session started within folders.unused_days"
    STAFF_OWNER = "a staff row owns the folder"
    STAFF_UNREADABLE = "the staff record cannot be read"
    SESSION_RUNS = "its session runs, or the session state cannot be read"
    IN_USE = "a process uses it"
    GIT_WORK = "it holds Git work that is not on a remote, or Git cannot read it"


@dataclass(frozen=True)
class SessionTarget:
    folder: Path
    clone: Path
    path: Path


@dataclass(frozen=True)
class SessionRows:
    """The listed ended folders (rule A) and old clone targets (rule B)."""

    folders: list[Path] = field(default_factory=list)
    targets: list[SessionTarget] = field(default_factory=list)


@dataclass(frozen=True)
class Removed:
    size: int


@dataclass(frozen=True)
class SessionOwners:
    """The facts that rules 2 to 4 read, read once per sweep."""

    members: frozenset[str] | SessionKeepReason
    registry: session_records.RegistryRead | None

    @staticmethod
    def read() -> SessionOwners:
        try:
            # A worker folder can keep its launch id as owner when its staff publication failed (List 2828),
            # so a row's current session also owns a folder.
            members: frozenset[str] | SessionKeepReason = frozenset(
                str(value) for row in staff.snapshot().all_rows for value in (row.id, row.current_session))
        except staff.StaffAbsent:
            members = frozenset()
        except (OSError, ValueError, staff.StaffRefused, staff.StaffUnreadable):
            members = SessionKeepReason.STAFF_UNREADABLE
        try:
            registry: session_records.RegistryRead | None = session_records.read_registry()
        except (OSError, ValueError, TimeoutError):
            registry = None
        return SessionOwners(members, registry)

    def keep(self, folder: Path, cutoff: float) -> SessionKeepReason | None:
        """Why the folder's session has not ended by rules 2 to 4."""
        record = session_folder.read_record(folder)
        started = record_time(folder)
        if record is None or started is None:
            return SessionKeepReason.NO_RECORD
        if started >= cutoff:
            return SessionKeepReason.RECENT_RECORD
        if isinstance(self.members, SessionKeepReason):
            return self.members
        if record["owner"] in self.members or record["session_id"] in self.members:
            return SessionKeepReason.STAFF_OWNER
        if self.registry is None:
            return SessionKeepReason.SESSION_RUNS
        liveness = session_records.session_liveness(record["session_id"], self.registry)
        return None if isinstance(liveness, session_records.SessionNotLive) else SessionKeepReason.SESSION_RUNS


def record_time(folder: Path) -> float | None:
    """The mtime of the folder record. The launcher writes it when a session starts in the folder."""
    for path in (session_folder.record_path(folder), folder / session_folder.LEGACY_RECORD):
        try:
            return path.lstat().st_mtime
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return None


def session_root() -> Path | None:
    try:
        root = session_folder.configured_root()
    except conf.Unusable as error:
        print(f"kept every session folder: {removal_guard.single_line(error)}")
        return None
    return root if removal_guard.is_real_directory(root) else None


def session_folders(root: Path) -> list[Path]:
    return [folder for folder in sorted(root.iterdir())
            if removal_guard.SessionForm.FOLDER.fits((folder.name,)) and removal_guard.is_real_directory(folder)]


def clone_targets(folder: Path) -> Iterator[SessionTarget]:
    """Each Cargo target of a clone in the folder. A link or an unreadable folder is not read."""
    frontier = [(folder, 0)]
    while frontier:
        path, depth = frontier.pop()
        if depth and (path / GIT).exists() and (path / "Cargo.toml").is_file():
            target = path / removal_guard.SESSION_TARGET
            if removal_guard.is_real_directory(target) and (target / CARGO_TAG).is_file():
                yield SessionTarget(folder, path, target)
            continue
        if depth == removal_guard.SESSION_CLONE_DEPTH:
            continue
        try:
            with os.scandir(path) as entries:
                children = sorted(Path(entry.path) for entry in entries
                                  if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."))
        except OSError:
            continue
        frontier.extend((child, depth + 1) for child in reversed(children))


def path_use(uses: tmp_sweep.ProcessUsesKnown, path: Path) -> str:
    inside = str(path) + os.sep
    return next((f"pid {pid} {how}" for name, pid, how in uses.paths
                 if (name == str(path) or name.startswith(inside)) and (pid != os.getpid() or how == tmp_sweep.WORKS_IN)),
                "")


def live_use(path: Path) -> str:
    """The process of this user that uses the path, or why the scan failed. Unreadable processes do not count."""
    uses = finished_output.user_process_uses(str(path))
    return uses if isinstance(uses, str) else path_use(uses, path)


def target_age(path: Path, cutoff: float) -> str | int:
    """The disk size of the target, or why it stays by its last use. Links are not followed."""
    if finished_output.form_last_used(path, 0.0) >= cutoff:
        return RECENT
    total = 0
    seen: set[tuple[int, int]] = set()
    frontier = [str(path)]
    try:
        while frontier:
            with os.scandir(frontier.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if info.st_mtime >= cutoff:
                        return RECENT
                    if stat.S_ISDIR(info.st_mode):
                        frontier.append(entry.path)
                    elif (info.st_dev, info.st_ino) not in seen:
                        seen.add((info.st_dev, info.st_ino))
                        total += info.st_blocks * 512
    except OSError:
        return tmp_sweep.UNREADABLE
    return total


def folder_git_work(folder: Path) -> str | int:
    """The disk size of the folder, or why it stays by its Git repositories (rule 6). Links are not followed."""
    total = 0
    seen: set[tuple[int, int]] = set()
    repositories: list[Path] = []
    frontier = [str(folder)]
    try:
        while frontier:
            path = frontier.pop()
            with os.scandir(path) as entries:
                listed = list(entries)
            names = {entry.name.casefold() for entry in listed}
            in_git = GIT in Path(path).relative_to(folder).parts
            if not in_git and GIT in names:
                repositories.append(Path(path))
            elif not in_git and {"head", "objects", "refs"} <= names:
                return f"{SessionKeepReason.GIT_WORK.value} (a bare repository at {path})"
            for entry in listed:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    frontier.append(entry.path)
                elif (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += info.st_blocks * 512
    except OSError:
        return tmp_sweep.UNREADABLE
    for repository in repositories:
        try:
            work = tmp_sweep.repo_git_work(repository)
        except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
            work = tmp_sweep.GitWork.UNREADABLE
        if work is not tmp_sweep.GitWork.SAVED:
            return f"{SessionKeepReason.GIT_WORK.value} ({repository})"
    return total


def ended_folder(folder: Path, owners: SessionOwners, uses: tmp_sweep.ProcessUsesKnown, cutoff: float) -> str | int:
    """The size of an ended folder by rule A, or why it stays."""
    try:
        with session_folder.ended_folder_hold(folder) as free:
            reason = owners.keep(folder, cutoff) if free else SessionKeepReason.FOLDER_HELD
    except OSError as error:
        return removal_guard.single_line(error)
    if reason is not None:
        return reason.value
    if use := path_use(uses, folder):
        return f"{SessionKeepReason.IN_USE.value} ({use})"
    return folder_git_work(folder)


def old_target(row: SessionTarget, cutoff: float, use: str) -> str | int:
    """The size of an old clone target by rule B, or why it stays. Hold the Cargo locks while it is read."""
    if use:
        return f"{SessionKeepReason.IN_USE.value} ({use})"
    with ExitStack() as held:
        try:
            locks = finished_output.hold_idle_target(row.path, held)
        except OSError as error:
            return removal_guard.single_line(error)
        return locks if isinstance(locks, str) else target_age(row.path, cutoff)


def session_rows(plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float) -> SessionRows:
    """List each ended session folder and each other old clone target, and print why each other one stays."""
    rows = SessionRows()
    root = session_root()
    if root is None:
        return rows
    folders = session_folders(root)
    if not folders:
        return rows
    uses = finished_output.user_process_uses(str(root) + os.sep)
    if isinstance(uses, str):
        print(f"kept every session folder: {uses}")
        return rows
    owners = SessionOwners.read()
    for folder in folders:
        ended = ended_folder(folder, owners, uses, cutoff)
        if isinstance(ended, int):
            rows.folders.append(folder)
            print(f"kept for a manual removal list: {folder} (sweep, {ENDED_REASON})")
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, folder, folder, ended, ENDED_REASON)
            continue
        print(f"kept {folder}: {ended}")
        for row in clone_targets(folder):
            old = old_target(row, cutoff, path_use(uses, row.clone))
            if isinstance(old, str):
                print(f"kept {row.path}: {old}")
                continue
            rows.targets.append(row)
            print(f"kept for a manual removal list: {row.path} (sweep, {TARGET_REASON})")
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, row.path, row.path, old, TARGET_REASON)
    return rows


def removal_guard_for(path: Path) -> removal_guard.RemovalGuard | str:
    root = session_root()
    if root is None or not path.is_relative_to(root):
        return "the session root changed"
    return removal_guard.read_session_root(root)


def remove_ended_folder(folder: Path, cutoff: float) -> Removed | str:
    """Check rule A again under the folder lock, then remove the whole folder. Return why it stays."""
    guard = removal_guard_for(folder)
    if isinstance(guard, str):
        return guard
    with session_folder.ended_folder_hold(folder, create=True) as free:
        if not free:
            return SessionKeepReason.FOLDER_HELD.value
        if (reason := SessionOwners.read().keep(folder, cutoff)) is not None:
            return reason.value
        if use := live_use(folder):
            return f"{SessionKeepReason.IN_USE.value} ({use})"
        size = folder_git_work(folder)
        if isinstance(size, str):
            return size
        with guard.check_session(folder, removal_guard.SessionForm.FOLDER) as checked:
            removal_guard.remove_session_folder(checked)
    return Removed(size)


def remove_old_target(row: SessionTarget, cutoff: float) -> Removed | str:
    """Check rule B again under the Cargo locks, then remove the target. Return why it stays."""
    guard = removal_guard_for(row.path)
    if isinstance(guard, str):
        return guard
    with ExitStack() as held:
        locks = finished_output.hold_idle_target(row.path, held)
        if isinstance(locks, str):
            return locks
        if use := live_use(row.clone):
            return f"{SessionKeepReason.IN_USE.value} ({use})"
        size = target_age(row.path, cutoff)
        if isinstance(size, str):
            return size
        with guard.check_session(row.path, removal_guard.SessionForm.TARGET) as checked:
            removal_guard.remove(checked)
    return Removed(size)


def session_proof_path() -> Path:
    return cargo_output.sweep_state_dir() / SESSION_PROOF


def session_removal_proved() -> bool:
    """Whether the session proof record names PROOF_RUNS removal lists."""
    try:
        with session_proof_path().open("rb") as record:
            data = cast(object, json.loads(record.read(4096)))
    except (OSError, ValueError):
        return False
    lists = cast(dict[str, object], data).get("removal_lists") if isinstance(data, dict) else None
    if not isinstance(lists, list):
        return False
    names = cast(list[object], lists)
    return (len(names) == PROOF_RUNS == len(set(map(str, names)))
            and all(isinstance(name, str) and LIST_NAME.fullmatch(name) for name in names))


def proof_list_fault(path: Path) -> str:
    """Why a removal list cannot stand for a clean report run with session rows."""
    folder = Path.home() / removal_guard.LIST_DIRECTORY
    if path.parent.resolve() != folder.resolve() or not LIST_NAME.fullmatch(path.name):
        return f"{path}: not a removal list in {folder}"
    try:
        rows = [removal_guard.ListedEntry.parse(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f"{path}: {removal_guard.single_line(error)}"
    if not any(row.reason in (ENDED_REASON, TARGET_REASON) for row in rows):
        return f"{path}: it holds no session row"
    return ""


def record_session_proof(lists: Sequence[Path]) -> int:
    """Write the session proof record that names the removal lists of three clean report runs."""
    names = sorted({path.name for path in lists})
    if len(names) != PROOF_RUNS or len(lists) != PROOF_RUNS:
        print(f"session proof: name {PROOF_RUNS} different removal lists", file=sys.stderr)
        return 2
    if faults := [fault for path in lists if (fault := proof_list_fault(path))]:
        print("\n".join(f"session proof: {fault}" for fault in faults), file=sys.stderr)
        return 1
    path = session_proof_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_bytes_atomic(path, (json.dumps({"removal_lists": names}) + "\n").encode(), mode=0o600)
    print(f"session proof recorded: {path}")
    return 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Record the proof that lets the sweep remove session rows.")
    commands = parser.add_subparsers(dest="command", required=True)
    prove = commands.add_parser("prove", help="name the removal lists of three clean report runs")
    _ = prove.add_argument("lists", nargs=PROOF_RUNS, type=Path)
    arguments = parser.parse_args(argv)
    return record_session_proof(cast(list[Path], arguments.lists))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
