#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Bring the files of a lint fix pass back into the worktree that was copied.

Two fix passes run on a copy of the worktree:

1. The Mac fix pass. offload.py lists the mirror files that differ from the
   worktree, fetches them to a staging folder, and calls apply_fix.
2. The local fix pass in a repository that cargo-berth configures. verify.sh
   runs mend, clippy --fix, fmt and taplo on a private copy (`copy`), then
   brings the changes back (`return-copy`). A rewrite in place can write a path
   that another reservation holds, and berth records that as an incursion.

apply_fix writes the files only when the worktree is unchanged since the copy.
It reads `cargo-berth board --json` and writes only the paths that this
worktree's reservations hold. It does not write any other fixed path, and
that path keeps its findings in the worktree. So each such path fails the
pass and is named with its holder and its fix diff. A path that no
reservation holds also gets the cargo-berth check command.

A record in the Git folder tracks the return.

1. The record lists the temporary siblings, in state staging.
2. Every fixed file goes to its temporary sibling.
3. The record changes to state commit.
4. The renames and removals run, then the record is deleted.

If the record remains, the next verify.sh run calls `fix_return.py finish`.
Lint does this after it reads its start commit. A staging record removes its siblings, so the tree is
unchanged. A commit record finishes pending renames and removals only
when the destination still matches its original content.

Usage:
  fix_return.py finish --repo-root DIR
  fix_return.py copy --repo-root DIR --owner PID < cargo-metadata.json
  fix_return.py return-copy --repo-root DIR --folder DIR [--allocation-id ID] [--copy-identity DEV:INO]
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import difflib
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import filecmp
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
from typing import Literal, NotRequired, TypedDict, cast

from scripts.buildlog import repository, store
from scripts.lib import berth_board, build_folders, removal_guard


@dataclass(frozen=True)
class Withheld:
    """A fixed path that this worktree does not hold, so the fix is not written.

    holder names the reservation that holds the path. It is empty when no
    reservation holds the path. fix is the unified diff from the worktree file
    to the fixed file: the findings that stay in the worktree.
    """

    path: str
    holder: str
    fix: tuple[str, ...] = ()


@dataclass(frozen=True)
class FixApplied:
    """The worktree received the held changed files and lost the held removed files."""

    changed: tuple[str, ...]
    removed: tuple[str, ...]
    withheld: tuple[Withheld, ...] = ()

    def unheld(self) -> tuple[Withheld, ...]:
        """The withheld paths that no reservation holds; cargo-berth check can claim them."""
        return tuple(item for item in self.withheld if not item.holder)


@dataclass(frozen=True)
class FixNone:
    """The Mac fix pass changed no file."""


@dataclass(frozen=True)
class FixRefused:
    """The worktree changed after the copy, so no file was written."""

    reason: str


@dataclass(frozen=True)
class FixFailed:
    """The fix failed before it wrote or removed any worktree file."""

    reason: str


@dataclass(frozen=True)
class FixStopped:
    """The commit stopped after it changed at least one worktree file."""

    reason: str
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    total: int

    def report(self) -> str:
        names = [*self.changed, *(f"{name} (removed)" for name in self.removed)]
        files = "file" if self.total == 1 else "files"
        return (f"stopped after it changed {len(names)} of {self.total} {files} in the worktree: "
                + f"{', '.join(names)}. Cause: {self.reason}.")


@dataclass(frozen=True)
class FixNotRun:
    """The run made no fix pass, or its fix pass did not pass."""


FixResult = FixApplied | FixNone | FixRefused | FixFailed | FixStopped | FixNotRun
FIX_NOT_RUN = FixNotRun()


@dataclass(frozen=True)
class MirrorChanges:
    """Repository-relative files that the fix pass changed, added or removed."""

    changed: tuple[str, ...]
    removed: tuple[str, ...]


# rsync --itemize-changes: the update type, the file type, then nine attribute letters.
ITEMIZED_LINE = re.compile(r"([<>ch.*])([fdLDS])([^ ]{9}) (.+)")
DELETED_LINE = re.compile(r"\*deleting +(.+)")


def fix_word(result: FixResult) -> str:
    if isinstance(result, FixApplied):
        return "withheld" if result.withheld else "applied"
    if isinstance(result, FixNone):
        return "none"
    if isinstance(result, FixRefused):
        return "refused"
    if isinstance(result, (FixFailed, FixStopped)):
        return "failed"
    return "not_run"


def fix_passed(result: FixResult) -> bool:
    """A fix pass passes only when the worktree now has every fix.

    A fix that is not written leaves its findings in the worktree, so a
    withheld path fails the pass, whoever holds it.
    """
    return isinstance(result, FixNone) or (isinstance(result, FixApplied) and not result.withheld)


# The most diff lines shown for one withheld file.
WITHHELD_FIX_LINES = 40


def withheld_fix(repo_root: Path, staging: Path, relative: str) -> tuple[str, ...]:
    """The diff from the worktree file to the fixed file, at most WITHHELD_FIX_LINES lines."""
    def read(path: Path) -> list[str]:
        try:
            return path.read_text(encoding="utf-8").splitlines(keepends=True)
        except (OSError, ValueError):
            return []

    diff = [line.rstrip("\n") for line in difflib.unified_diff(
        read(repo_root / relative), read(staging / relative),
        fromfile=f"worktree/{relative}", tofile=f"fixed/{relative}", n=0)]
    if len(diff) > WITHHELD_FIX_LINES:
        diff = [*diff[:WITHHELD_FIX_LINES], f"... {len(diff) - WITHHELD_FIX_LINES} more diff lines"]
    return tuple(diff)


def withheld_lines(result: FixResult, prefix: str = "", stop: str = "") -> list[str]:
    """For each fixed path that was not written: the cause, then the findings it keeps.

    prefix and stop wrap each message line; the diff lines stay as the diff gives them.
    """
    if not isinstance(result, FixApplied):
        return []

    def message(text: str) -> str:
        return f"{prefix}{text}{stop}"

    lines: list[str] = []
    for item in result.withheld:
        lines.append(message(f"not written: {item.path} is held by reservation {item.holder}" if item.holder
                             else f"not written: no reservation holds {item.path}"))
        lines.extend(f"  {line}" for line in item.fix)
    unheld = [item.path for item in result.unheld()]
    if unheld:
        lines.append(message("not written: run `cargo-berth check " + " ".join(unheld) + "`, then run lint again"))
    if result.withheld:
        count = len(result.withheld)
        lines.append(message(f"lint fails: the worktree keeps the findings above in {count} file{'s' if count != 1 else ''}"))
    return lines


def parse_itemized(output: str) -> MirrorChanges | FixFailed:
    """Read a dry-run listing from the mirror to the worktree.

    A file counts as changed when it is new or its content differs (-c). A
    change of mode alone does not count. A directory line has no content.
    """
    changed: list[str] = []
    removed: list[str] = []
    for line in output.splitlines():
        if deleted := DELETED_LINE.fullmatch(line):
            path = deleted.group(1)
            if not path.endswith("/"):
                removed.append(path)
            continue
        itemized = ITEMIZED_LINE.fullmatch(line)
        if itemized is None:
            continue
        update, kind, attributes, path = itemized.groups()
        if kind == "d":
            continue
        if kind != "f":
            return FixFailed(f"the fix pass changed {path}, which is not a regular file")
        if update == ">" and (attributes[:2] == "++" or attributes[0] == "c" or attributes[1] == "s"):
            changed.append(path)
    return MirrorChanges(tuple(changed), tuple(removed))


def without_ignored(repo_root: Path, changes: MirrorChanges) -> MirrorChanges | FixFailed:
    """Drop the paths that git ignores, such as files the Mac build wrote."""
    paths = (*changes.changed, *changes.removed)
    if not paths:
        return changes
    try:
        listed = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "--stdin", "-z"],
            input="\0".join(paths) + "\0", capture_output=True, text=True, check=False,
        )
    except OSError as error:
        return FixFailed(f"git check-ignore: {error}")
    # check-ignore exits 1 when no path is ignored.
    if listed.returncode not in (0, 1):
        return FixFailed("git check-ignore failed: " + listed.stderr.strip())
    ignored = {path for path in listed.stdout.split("\0") if path}
    return MirrorChanges(tuple(path for path in changes.changed if path not in ignored),
                         tuple(path for path in changes.removed if path not in ignored))


def worktree_path(repo_root: Path, relative: str) -> Path:
    """Resolve a mirror path in the worktree; refuse a path that leaves it."""
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise OSError(f"{relative} is not inside the worktree")
    path = repo_root / relative
    if path.is_symlink() or not path.parent.resolve().is_relative_to(repo_root.resolve()):
        raise OSError(f"{relative} is not inside the worktree")
    return path


RECORD_NAME = "mac-fix.json"
LOCK_NAME = "mac-fix.lock"
TEMPORARY_MARK = ".mac-fix-"


class FixRecord(TypedDict):
    """The roll-forward record: repository-relative paths only."""

    state: Literal["staging", "commit"]
    renames: list[tuple[str, str]]
    removals: list[str]
    digests: NotRequired[dict[str, str]]


def destination_digest(path: Path) -> str:
    """Distinguish an absent destination from an empty file."""
    try:
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except FileNotFoundError:
        return "absent"


def matches_original(path: Path, relative: str, digests: dict[str, str]) -> bool:
    return relative in digests and destination_digest(path) == digests[relative]


def git_folder_path(repo_root: Path, name: str) -> Path:
    """Resolve a file in the worktree's own git folder."""
    listed = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "--git-path", name],
                            capture_output=True, text=True, check=False)
    if listed.returncode != 0:
        raise OSError("git rev-parse --git-path failed: " + listed.stderr.strip())
    return repo_root / listed.stdout.strip()


@contextmanager
def record_lock(repo_root: Path) -> Generator[Path, None, None]:
    """Hold the worktree's fix lock; yield the record path."""
    lock_path = git_folder_path(repo_root, LOCK_NAME)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield git_folder_path(repo_root, RECORD_NAME)


def write_record(path: Path, record: FixRecord) -> None:
    """Replace the record in one rename, with its data and its folder on disk."""
    temporary = path.with_name(path.name + ".new")
    with temporary.open("w", encoding="utf-8") as output:
        _ = output.write(json.dumps(record))
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def read_record(path: Path) -> FixRecord:
    record = cast(FixRecord, json.loads(path.read_text(encoding="utf-8")))
    if record["state"] not in ("staging", "commit"):
        raise OSError(f"{path} has an unknown state")
    return record


def stage_file(source: Path, temporary: Path, destination: Path) -> None:
    """Write the staged content to the temporary sibling, with the mode of the file it replaces."""
    mode = destination.stat().st_mode if destination.exists() else source.stat().st_mode
    with temporary.open("xb") as output:
        _ = output.write(source.read_bytes())
    os.chmod(temporary, mode & 0o7777)


class PartialWriteError(OSError):
    """The write stopped after at least one rename or removal succeeded."""

    def __init__(self, result: FixStopped) -> None:
        super().__init__(result.reason)
        self.result: FixStopped = result


def finish_record(repo_root: Path, path: Path) -> str:
    """Complete the record at path; the caller holds the lock. Return what was done."""
    if not path.exists():
        return ""
    record = read_record(path)
    renames = [(worktree_path(repo_root, temporary), worktree_path(repo_root, destination))
               for temporary, destination in record["renames"]]
    if record["state"] == "staging":
        for temporary, _ in renames:
            temporary.unlink(missing_ok=True)
        path.unlink()
        return f"removed {len(renames)} staged file(s) of a stopped Mac fix; the worktree is unchanged"
    changed: list[str] = []
    removed: list[str] = []
    kept: list[str] = []
    kept_siblings: list[Path] = []
    digests = record.get("digests", {})
    written_count = len(renames)
    removed_count = len(record["removals"])
    try:
        for temporary, destination in renames:
            if not temporary.exists():
                continue
            relative = str(destination.relative_to(repo_root))
            if not matches_original(destination, relative, digests):
                kept_siblings.append(temporary)
                kept.append(relative)
                written_count -= 1
                continue
            os.replace(temporary, destination)
            changed.append(relative)
        for relative in record["removals"]:
            target = worktree_path(repo_root, relative)
            if not target.exists():
                continue
            if not matches_original(target, relative, digests):
                kept.append(relative)
                removed_count -= 1
                continue
            try:
                target.unlink()
            except FileNotFoundError:
                continue
            removed.append(relative)
        for sibling in kept_siblings:
            sibling.unlink()
        path.unlink()
    except OSError as error:
        if not changed and not removed:
            raise
        total = len(renames) + len(record["removals"])
        raise PartialWriteError(FixStopped(str(error), tuple(changed), tuple(removed), total)) from error
    summary = f"finished a stopped Mac fix: {written_count} file(s) written, {removed_count} removed"
    if kept:
        noun = "file" if len(kept) == 1 else "files"
        summary += f"; kept {len(kept)} newer {noun}: {', '.join(kept)}"
    return summary


def finish(repo_root: Path) -> str:
    """Complete a stopped fix return in this worktree, if one is left."""
    with record_lock(repo_root) as path:
        return finish_record(repo_root, path)


BoardReader = Callable[[Path], berth_board.Board | berth_board.BoardUnavailable]


def read_board(repo_root: Path) -> berth_board.Board | berth_board.BoardUnavailable:
    """Read the reservations. A host without cargo-berth has an unconfigured board.

    A repository with no cargo-berth ledger, such as a copies.py clone, also has
    an unconfigured board. No reservation can hold a path there, so the fix pass
    writes the worktree in place.
    """
    if shutil.which("cargo-berth") is None:
        return berth_board.Board((), configured=False)
    board = berth_board.read_board(repo_root)
    if isinstance(board, berth_board.BoardUnavailable) and board.ledger_missing:
        return berth_board.Board((), configured=False)
    return board


# cargo-berth's lifecycle stage for a reservation that protects a tip until it merges.
OUTSTANDING = "outstanding"


def in_head_history(repo_root: Path, commit: str) -> bool:
    """Whether commit is HEAD or an ancestor of HEAD; an unknown commit is not."""
    try:
        listed = subprocess.run(["git", "-C", str(repo_root), "merge-base", "--is-ancestor", commit, "HEAD"],
                                capture_output=True, check=False)
    except OSError:
        return False
    return listed.returncode == 0


def hold_filter(repo_root: Path, changes: MirrorChanges,
                board: berth_board.Board) -> tuple[MirrorChanges, tuple[Withheld, ...]]:
    """Keep the paths that this worktree holds; withhold every other path.

    Use declared scopes for local ownership and merge protection for foreign holders.
    An exact local file scope permits the write even when a foreign holder protects the file.
    A foreign hold takes precedence over a local tree scope.
    Ignore an outstanding reservation if its protected tip is in HEAD history.
    Withhold an unheld path with no holder. An unconfigured board keeps every path.
    """
    if not board.configured:
        return changes, ()
    root = repo_root.resolve()
    reservations = [(reservation, reservation.holder_worktree_root.resolve() == root)
                    for reservation in board.reservations()
                    if not (reservation.lifecycle == OUTSTANDING and reservation.protected_tip
                            and in_head_history(repo_root, reservation.protected_tip))]
    withheld: list[Withheld] = []

    def kept(paths: tuple[str, ...]) -> tuple[str, ...]:
        result: list[str] = []
        for path in paths:
            holders = [(reservation, own) for reservation, own in reservations
                       if (reservation.blocks(path) if own else reservation.blocks_foreign(path))]
            foreign = [reservation for reservation, own in holders if not own]
            if any(own and reservation.names_file(path) for reservation, own in holders):
                result.append(path)
            elif foreign:
                withheld.append(Withheld(path, f"{foreign[0].reservation_id} ({foreign[0].holder_branch})"))
            elif holders:
                result.append(path)
            else:
                withheld.append(Withheld(path, ""))
        return tuple(result)

    return MirrorChanges(kept(changes.changed), kept(changes.removed)), tuple(withheld)


def apply_fix(repo_root: Path, staging: Path, changes: MirrorChanges,
              worktree_unchanged: Callable[[], bool], board_reader: BoardReader | None = None) -> FixResult:
    """Write the held staged files when the worktree is unchanged since the copy.

    board_reader defaults to read_board, looked up at each call.
    """
    board = (board_reader or read_board)(repo_root)
    if isinstance(board, berth_board.BoardUnavailable):
        return FixFailed(f"cargo-berth board: {board.reason}")
    changes, withheld = hold_filter(repo_root, changes, board)
    try:
        digests = {name: destination_digest(worktree_path(repo_root, name))
                   for name in (*changes.changed, *changes.removed)}
    except OSError as error:
        return FixFailed(str(error))
    if not worktree_unchanged():
        return FixRefused("the worktree changed after the copy")
    withheld = tuple(Withheld(item.path, item.holder, withheld_fix(repo_root, staging, item.path))
                     for item in withheld)
    if not changes.changed and not changes.removed:
        return FixApplied((), (), withheld) if withheld else FixNone()
    try:
        token = secrets.token_hex(4)
        renames = [(str(Path(relative).with_name(f".{Path(relative).name}{TEMPORARY_MARK}{token}")), relative)
                   for relative in changes.changed]
        targets = [(staging / destination, worktree_path(repo_root, temporary), worktree_path(repo_root, destination))
                   for temporary, destination in renames]
        for source, _, _ in targets:
            if not source.is_file() or source.is_symlink():
                return FixFailed(f"the staged copy of {source.relative_to(staging)} is missing")
        with record_lock(repo_root) as path:
            if path.exists():
                return FixRefused("an earlier write is not complete")
            record = FixRecord(state="staging", renames=renames, removals=list(changes.removed), digests=digests)
            write_record(path, record)
            try:
                for source, temporary, destination in targets:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    stage_file(source, temporary, destination)
                unchanged = all(matches_original(worktree_path(repo_root, name), name, digests) for name in digests)
            except OSError:
                _ = finish_record(repo_root, path)
                raise
            if not unchanged:
                _ = finish_record(repo_root, path)
                return FixRefused("the worktree changed during the write")
            record["state"] = "commit"
            write_record(path, record)
            _ = finish_record(repo_root, path)
    except PartialWriteError as error:
        return error.result
    except OSError as error:
        return FixFailed(str(error))
    return FixApplied(changes.changed, changes.removed, withheld)


COPY_NAME = repository.LINT_COPY_FOLDER_STEM
OWNER_NAME = "owner"
ALLOCATION_NAME = repository.LINT_COPY_ALLOCATION_FILE
SENT_NAME = "sent.json"
TREE_NAME = repository.LINT_COPY_TREE_NAME
FileStat = tuple[int, int, int, int]


class CargoMetadata(TypedDict):
    workspace_root: str
    target_directory: str


@dataclass(frozen=True)
class CopyMade:
    """The private copy: the fix pass runs cargo with manifest and target."""

    folder: Path
    tree: Path
    manifest: Path
    target: Path
    allocation_id: str
    directory_identity: str


@dataclass(frozen=True)
class InPlace:
    """cargo-berth does not configure the repository, or it has no ledger, so the fix pass writes the worktree."""


def listed_files(repo_root: Path) -> list[str]:
    """The tracked and untracked files that git does not ignore, as the Mac mirror copies them."""
    listed = subprocess.run(["git", "-C", str(repo_root), "ls-files", "-z", "-co", "--exclude-standard"],
                            capture_output=True, check=False)
    if listed.returncode != 0:
        raise OSError("git ls-files failed: " + listed.stderr.decode(errors="replace").strip())
    return sorted({os.fsdecode(name) for name in listed.stdout.split(b"\0") if name})


def file_stat(path: Path) -> FileStat | None:
    """Size, modification time, inode and mode; None for a missing path or a folder."""
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(status.st_mode):
        return None
    return (status.st_size, status.st_mtime_ns, status.st_ino, status.st_mode)


def worktree_snapshot(repo_root: Path) -> dict[str, FileStat]:
    snapshot: dict[str, FileStat] = {}
    for relative in listed_files(repo_root):
        status = file_stat(repo_root / relative)
        if status is not None:
            snapshot[relative] = status
    return snapshot


def owner_alive(folder: Path, owner: int) -> bool:
    """True when another live process owns the copy folder."""
    try:
        pid = int((folder / OWNER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return pid != owner and process_alive(pid)


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def copy_parent(target: Path) -> Path:
    """The folder for the copies: a folder in the cargo target folder that ends in target/package.

    Cargo looks up the folders for the workspace of a package, and it stops at a
    folder that ends in target/package, where `cargo package` checks its copies.
    Without that stop, a package that the copy's workspace excludes finds the
    worktree's own Cargo.toml, and cargo refuses it as a member that is not listed.
    """
    return (target if target.name == "target" else target / "target") / "package"


@dataclass(frozen=True)
class ClaimedLintCopy:
    """A lint copy made by this process."""

    folder: Path
    directory: os.stat_result
    process: int
    allocation_id: str


_CREATED_LINT_COPIES: dict[Path, ClaimedLintCopy] = {}


def directory_identity(directory: os.stat_result) -> str:
    return f"{directory.st_dev}:{directory.st_ino}"


def claim_folder(parent: Path, owner: int) -> ClaimedLintCopy:
    """Create a lint copy and keep folders from previous claims."""
    parent.mkdir(parents=True, exist_ok=True)
    old_stage = parent / f".{COPY_NAME}-{owner}.new"
    if not old_stage.is_symlink() and old_stage.is_dir():
        report_retained_lint_copy(old_stage, "an earlier lint claim used this path")
    allocation_id = secrets.token_hex(repository.LINT_COPY_ALLOCATION_BYTES)
    for name in repository.lint_copy_folder_names(str(owner), allocation_id):
        folder = parent / name
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            if not owner_alive(folder, owner):
                report_retained_lint_copy(folder, "an earlier lint claim used this path")
            continue
        try:
            _ = (folder / OWNER_NAME).write_text(str(owner), encoding="utf-8")
            _ = (folder / ALLOCATION_NAME).write_text(allocation_id, encoding="utf-8")
            directory = folder.lstat()
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return ClaimedLintCopy(folder, directory, os.getpid(), allocation_id)
    raise OSError(f"{parent / COPY_NAME} is in use by another lint run")


def make_copy(repo_root: Path, metadata: CargoMetadata, owner: int,
              board_reader: BoardReader | None = None) -> CopyMade | InPlace | FixFailed:
    """Copy the worktree for the fix pass in a repository that cargo-berth configures."""
    board = (board_reader or read_board)(repo_root)
    if isinstance(board, berth_board.BoardUnavailable):
        return FixFailed(f"cargo-berth board: {board.reason}")
    if not board.configured:
        return InPlace()
    root = repo_root.resolve()
    workspace = Path(metadata["workspace_root"]).resolve()
    if not workspace.is_relative_to(root):
        return FixFailed(f"the cargo workspace {workspace} is not inside {root}")
    try:
        claimed = claim_folder(copy_parent(Path(metadata["target_directory"])), owner)
    except OSError as error:
        return FixFailed(str(error))
    folder = claimed.folder
    tree = folder / TREE_NAME
    try:
        sent: dict[str, FileStat] = {}
        for relative in listed_files(root):
            source = root / relative
            before = file_stat(source)
            if before is None:
                continue
            destination = tree / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(before[3]):
                os.symlink(os.readlink(source), destination)
            else:
                # copy2 keeps the modification time, so cargo finds unchanged files fresh.
                _ = shutil.copy2(source, destination)
            if file_stat(source) != before:
                raise OSError(f"{relative} changed while the copy was made")
            sent[relative] = before
        _ = (folder / SENT_NAME).write_text(json.dumps(sent), encoding="utf-8")
        source_key = repository.repository_key(str(root))
        if source_key != store.UNKNOWN_IDENTITY:
            marker = folder / repository.LINT_COPY_REPOSITORY_KEY_FILE
            _ = marker.write_text(source_key + "\n", encoding="utf-8")
    except (OSError, ValueError) as error:
        shutil.rmtree(folder, ignore_errors=True)
        return FixFailed(str(error))
    _CREATED_LINT_COPIES[folder.absolute()] = claimed
    return CopyMade(folder, tree, tree / workspace.relative_to(root) / "Cargo.toml",
                    Path(metadata["target_directory"]), claimed.allocation_id, directory_identity(claimed.directory))


def read_sent(folder: Path) -> dict[str, FileStat]:
    tree = folder / TREE_NAME
    if tree.is_symlink() or not tree.is_dir():
        raise ValueError("the lint copy has no real source tree")
    snapshot = folder / SENT_NAME
    descriptor = os.open(snapshot, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("the lint copy snapshot is not a regular file")
        values = cast(object, json.load(stream))
    if not isinstance(values, dict):
        raise ValueError("the lint copy snapshot is invalid")
    sent: dict[str, FileStat] = {}
    for relative, status in cast(dict[str, object], values).items():
        path = Path(relative)
        if (not path.parts or path.is_absolute() or ".." in path.parts or ".git" in path.parts
                or not isinstance(status, list) or len(cast(list[object], status)) != 4
                or any(type(value) is not int for value in cast(list[object], status))):
            raise ValueError("the lint copy snapshot is invalid")
        size, modified, inode, mode = cast(list[int], status)
        sent[relative] = size, modified, inode, mode
    return sent


def copy_changes(repo_root: Path, tree: Path, sent: dict[str, FileStat]) -> MirrorChanges:
    """The regular files that the fix pass changed, added or removed in the copy."""
    changed: list[str] = []
    removed: list[str] = []
    for relative, status in sent.items():
        copied = tree / relative
        if not copied.is_symlink() and not copied.exists():
            removed.append(relative)
        elif not stat.S_ISLNK(status[3]) and not copied.is_symlink() and not filecmp.cmp(
                copied, repo_root / relative, shallow=False):
            changed.append(relative)
    for directory, _, names in os.walk(tree):
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(tree).as_posix()
            if relative not in sent and path.is_file() and not path.is_symlink():
                changed.append(relative)
    return MirrorChanges(tuple(sorted(changed)), tuple(sorted(removed)))


@dataclass(frozen=True)
class SavedLintCopy:
    folder: Path
    directory: os.stat_result


@dataclass(frozen=True)
class KeptLintCopy:
    reason: str


LINT_COPY_NAMES = frozenset((OWNER_NAME, SENT_NAME, TREE_NAME, ALLOCATION_NAME, repository.LINT_COPY_REPOSITORY_KEY_FILE))


def copy_owner(folder: Path) -> int:
    """Read a positive PID. Only a missing owner file means that the copy has no owner."""
    descriptor = os.open(folder / OWNER_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("the owner is not a regular file")
        pid = int(stream.read())
        if pid <= 0:
            raise ValueError("invalid owner PID")
        return pid


def checkout_mode(root: Path, relative: str) -> int:
    """Return zero for a missing path. Never follow a link in a parent folder."""
    path = root
    try:
        for name in Path(relative).parts[:-1]:
            path /= name
            if not stat.S_ISDIR(path.lstat().st_mode):
                return 0
        return (root / relative).lstat().st_mode
    except FileNotFoundError:
        return 0


def blob_ids(path: Path) -> tuple[bytes, bytes]:
    """Compute both Git blob IDs without a separate query for the repository format."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"{path} is not a regular file")
        header = f"blob {before.st_size}\0".encode()
        short, long = hashlib.sha1(header), hashlib.sha256(header)
        while chunk := stream.read(1024 * 1024):
            short.update(chunk)
            long.update(chunk)
        if stream.tell() != before.st_size or os.fstat(descriptor).st_mtime_ns != before.st_mtime_ns:
            raise ValueError(f"{path} changed during the read")
        return short.hexdigest().encode(), long.hexdigest().encode()


def history_groups(paths: Sequence[str]) -> Generator[list[str]]:
    """Leave space for the environment and argument pointers."""
    group: list[str] = []
    size = 0
    for path in paths:
        cost = len(os.fsencode(path)) + 24
        if size + cost > 65536 and group:
            yield group
            group = []
            size = 0
        group.append(f":(literal){path}")
        size += cost
    if group:
        yield group


def absent_from_history(root: Path, pending: dict[str, tuple[bytes, bytes]]) -> set[str]:
    missing = set(pending)
    for group in history_groups(list(pending)):
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "log", "HEAD", "--raw", "--no-abbrev",
             "-m", "--no-renames", "--format=", "-z", "--full-history", "--", *group],
            capture_output=True, timeout=build_folders.repository_git_timeout())
        if result.returncode:
            raise ValueError(result.stderr.decode(errors="replace").strip() or "git log failed")
        fields = result.stdout.split(b"\0")
        if fields.pop() or len(fields) % 2:
            raise ValueError("incomplete git log result")
        for index in range(0, len(fields), 2):
            record = fields[index]
            relative = os.fsdecode(fields[index + 1])
            if not relative or not re.fullmatch(
                    rb":[0-7]{6} [0-7]{6} [0-9a-f]{40}(?:[0-9a-f]{24})? [0-9a-f]{40}(?:[0-9a-f]{24})? [ADMT]",
                    record):
                raise ValueError("invalid git log result")
            old_mode, mode, old, new, _ = record.split()
            if relative in missing and ((mode.startswith(b"100") and new in pending[relative])
                                        or (old_mode.startswith(b":100") and old in pending[relative])):
                missing.remove(relative)
    return missing


def copy_entries(tree: Path) -> Generator[tuple[Path, os.stat_result]]:
    for path in tree.iterdir():
        status = path.lstat()
        if stat.S_ISDIR(status.st_mode):
            yield from copy_entries(path)
        else:
            yield path, status


def unsaved_files(root: Path, tree: Path, sent: dict[str, FileStat], listed_ns: int = 0) -> list[str]:
    """Read each file that changed after the copy. A fix can set the modification time back, but not the change time."""
    missing: set[str] = set()
    pending: dict[str, tuple[bytes, bytes]] = {}
    deleted = set(sent)
    for path, status in copy_entries(tree):
        name = str(path.relative_to(tree))
        deleted.discard(name)
        before = sent.get(name)
        if (before and status.st_ctime_ns <= listed_ns
                and (before[0], before[1], before[3]) == (status.st_size, status.st_mtime_ns, status.st_mode)):
            continue
        mode = checkout_mode(root, name)
        if stat.S_ISREG(status.st_mode):
            ids = blob_ids(path)
            if not stat.S_ISREG(mode) or ids != blob_ids(root / name):
                pending[name] = ids
        elif not (stat.S_ISLNK(status.st_mode) and stat.S_ISLNK(mode)
                  and os.readlink(path) == os.readlink(root / name)):
            missing.add(name)
    missing.update(name for name in deleted if checkout_mode(root, name))
    return sorted(missing | absent_from_history(root, pending))


def unreadable_copy(folder: Path, cause: Exception) -> KeptLintCopy:
    return KeptLintCopy(f"the lint copy {folder} cannot be read: {removal_guard.single_line(cause)}")


def judge_lint_copy(root: Path, folder: Path) -> SavedLintCopy | KeptLintCopy:
    try:
        directory = folder.lstat()
        if not stat.S_ISDIR(directory.st_mode):
            raise ValueError("the copy is not a real folder")
        try:
            pid = copy_owner(folder)
        except FileNotFoundError:
            pid = 0
        if pid and process_alive(pid):
            return KeptLintCopy(f"the lint copy {folder} is in use: its process {pid} runs")
        tree_mode = checkout_mode(folder, TREE_NAME)
        if tree_mode and not stat.S_ISDIR(tree_mode):
            raise ValueError("the lint copy has no real source tree")
        missing = sorted(set(os.listdir(folder)) - LINT_COPY_NAMES)
        # make_copy writes the list before it starts the fix, and a removal deletes the list first.
        if checkout_mode(folder, SENT_NAME):
            sent = read_sent(folder)
            missing += unsaved_files(root, folder / TREE_NAME, sent, (folder / SENT_NAME).lstat().st_mtime_ns)
        elif not pid:
            missing += unsaved_files(root, folder / TREE_NAME, {})
        if missing:
            names = ", ".join(missing[:10])
            if len(missing) > 10:
                names += f" and {len(missing) - 10} more"
            return KeptLintCopy(f"the lint copy {folder} holds changes that are in no other place: {names}")
        return SavedLintCopy(folder, directory)
    except (OSError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError) as error:
        return unreadable_copy(folder, error)


def remove_saved_copies(copies: Sequence[SavedLintCopy]) -> str:
    """Lock all copies before the first removal. Check each identity again before its removal."""
    with ExitStack() as locks:
        for copy in copies:
            try:
                descriptor = os.open(copy.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                _ = locks.callback(os.close, descriptor)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not os.path.samestat(copy.directory, os.fstat(descriptor)):
                    raise ValueError("the folder changed")
            except (OSError, ValueError) as error:
                return unreadable_copy(copy.folder, error).reason
        for copy in copies:
            try:
                if not os.path.samestat(copy.directory, copy.folder.lstat()):
                    raise ValueError("the folder changed")
                # A copy with its owner file and without its list can still go after a stopped removal.
                (copy.folder / SENT_NAME).unlink(missing_ok=True)
                if os.path.lexists(copy.folder / TREE_NAME):
                    shutil.rmtree(copy.folder / TREE_NAME)
                for name in LINT_COPY_NAMES - {OWNER_NAME}:
                    (copy.folder / name).unlink(missing_ok=True)
                shutil.rmtree(copy.folder)
                try:
                    _ = copy.folder.lstat()
                except FileNotFoundError:
                    print(f"removed {copy.folder}: lint copy")
                else:
                    raise OSError("the folder remains")
            except (OSError, ValueError) as error:
                return f"the lint copy {copy.folder} could not be removed: {removal_guard.single_line(error)}"
    return ""


def recorded_allocation_id(folder: Path) -> str:
    try:
        descriptor = os.open(folder / ALLOCATION_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="utf-8") as stream:
            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return stream.read(2 * repository.LINT_COPY_ALLOCATION_BYTES + 1)
    except (OSError, ValueError):
        pass
    return ""


def close_lint_copy(folder: Path, reason: str, *, allocation_id: str | None = None,
                    copy_identity: str | None = None) -> None:
    """Remove a copy when the current run proves its allocation."""
    path = folder.absolute()
    claimed = _CREATED_LINT_COPIES.get(path)
    if copy_identity is None and claimed is not None and claimed.process == os.getpid():
        copy_identity = directory_identity(claimed.directory)
        allocation_id = claimed.allocation_id
    if copy_identity and allocation_id:
        try:
            descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                current = folder.lstat()
                if (os.path.samestat(current, os.fstat(descriptor)) and directory_identity(current) == copy_identity
                        and recorded_allocation_id(folder) == allocation_id):
                    _ = _CREATED_LINT_COPIES.pop(path, None)
                    shutil.rmtree(folder, ignore_errors=True)
                    if not os.path.lexists(folder):
                        return
            finally:
                os.close(descriptor)
        except FileNotFoundError:
            return
        except OSError:
            pass
    report_retained_lint_copy(folder, reason)


def report_retained_lint_copy(folder: Path, reason: str) -> None:
    print(f"kept for a manual removal list: {folder} (fix_return, {reason})", file=sys.stderr)


def return_copy(repo_root: Path, folder: Path, allocation_id: str | None,
                board_reader: BoardReader | None = None, *, copy_identity: str | None = None) -> FixResult:
    """Bring back the held changes and close the lint copy."""
    if copy_identity is not None:
        try:
            current = folder.lstat()
            identity_matches = stat.S_ISDIR(current.st_mode) and directory_identity(current) == copy_identity
        except OSError:
            identity_matches = False
        if not identity_matches or not allocation_id:
            report_retained_lint_copy(folder, "the lint copy identity differs")
            return FixRefused("the lint copy identity differs")
    if allocation_id is not None and (not allocation_id or recorded_allocation_id(folder) != allocation_id):
        report_retained_lint_copy(folder, "the lint copy allocation differs")
        return FixRefused("the lint copy allocation differs")
    try:
        root = repo_root.resolve()
        sent = read_sent(folder)

        def unchanged() -> bool:
            return worktree_snapshot(root) == sent

        if not unchanged():
            return FixRefused("the worktree changed during the lint fix pass")
        changes = without_ignored(root, copy_changes(root, folder / TREE_NAME, sent))
        if isinstance(changes, FixFailed):
            return changes
        if not changes.changed and not changes.removed:
            return FixNone()
        return apply_fix(root, folder / TREE_NAME, changes, unchanged, board_reader)
    except (OSError, ValueError, KeyError, IndexError) as error:
        return FixFailed(str(error))
    finally:
        close_lint_copy(folder, "the lint copy return ended", allocation_id=allocation_id, copy_identity=copy_identity)


def report_copy(result: FixResult) -> None:
    if isinstance(result, FixApplied):
        count = len(result.changed) + len(result.removed)
        print(f"verify.sh: the lint fix pass wrote {count} file{'s' if count != 1 else ''} into the worktree.")
    elif isinstance(result, FixStopped):
        print(f"verify.sh: the lint fix pass {result.report()} The next verify.sh run completes the write.",
              file=sys.stderr)
    elif isinstance(result, (FixRefused, FixFailed)):
        print(f"verify.sh: the lint fix pass wrote no file: {result.reason}.", file=sys.stderr)
    for line in withheld_lines(result, "verify.sh: ", "."):
        print(line, file=sys.stderr)


def main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="fix_return.py")
    commands = parser.add_subparsers(dest="command", required=True)
    finishing = commands.add_parser("finish", help="complete a stopped Mac fix return")
    _ = finishing.add_argument("--repo-root", required=True)
    copying = commands.add_parser("copy", help="copy the worktree for the lint fix pass")
    _ = copying.add_argument("--repo-root", required=True)
    _ = copying.add_argument("--owner", required=True, type=int)
    returning = commands.add_parser("return-copy", help="bring the held changes of the copy back")
    _ = returning.add_argument("--repo-root", required=True)
    _ = returning.add_argument("--folder", required=True)
    _ = returning.add_argument("--allocation-id")
    _ = returning.add_argument("--copy-identity")
    dropping = commands.add_parser("drop-copy", help="close the lint copy without returning changes")
    _ = dropping.add_argument("--repo-root", required=True)
    _ = dropping.add_argument("--folder", required=True)
    _ = dropping.add_argument("--allocation-id")
    _ = dropping.add_argument("--copy-identity")
    parsed = parser.parse_args(arguments)
    command = cast(str, parsed.command)
    if command == "copy":
        try:
            metadata = cast(CargoMetadata, json.loads(sys.stdin.read()))
            made = make_copy(Path(cast(str, parsed.repo_root)), metadata, cast(int, parsed.owner))
        except (ValueError, KeyError, TypeError) as error:
            made = FixFailed(f"cargo metadata: {error}")
        if isinstance(made, FixFailed):
            print(f"verify.sh: the lint fix pass could not copy the worktree: {made.reason}", file=sys.stderr)
            return 2
        if isinstance(made, InPlace):
            print("in-place")
        else:
            print(f"copy\n{made.folder}\n{made.tree}\n{made.manifest}\n{made.target}\n"
                  + f"{made.allocation_id}\n{made.directory_identity}")
        return 0
    if command == "drop-copy":
        close_lint_copy(Path(cast(str, parsed.folder)), "the lint copy was dropped",
                        allocation_id=cast(str | None, parsed.allocation_id),
                        copy_identity=cast(str | None, parsed.copy_identity))
        return 0
    if command == "return-copy":
        result = return_copy(Path(cast(str, parsed.repo_root)), Path(cast(str, parsed.folder)),
                             cast(str | None, parsed.allocation_id), copy_identity=cast(str | None, parsed.copy_identity))
        report_copy(result)
        return 0 if fix_passed(result) else 1
    try:
        done = finish(Path(cast(str, parsed.repo_root)))
    except (OSError, ValueError, KeyError) as error:
        print(f"fix_return.py: the stopped Mac fix could not be finished: {error}", file=sys.stderr)
        return 2
    if done:
        print(f"verify.sh: {done}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
