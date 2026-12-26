"""Read worktree records and the checkouts they name.

This module imports no scratch, sweep or session-move code, so phase_reservation can read records without a cycle.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable, Generator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, cast

from scripts.lib import build_folders, conf, git_files
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_failure import failure_detail


@dataclass(frozen=True)
class UnassignedOutput:
    """The worktree has no recorded output in the build layout."""


@dataclass(frozen=True)
class RecordedWorktreeOutput:
    """The record gives the unit, short name, and output path."""

    unit: str
    short_name: str
    output: Path


class MakeStage(Enum):
    MAKING = "making"
    DONE = "done"


@dataclass(frozen=True)
class WorktreeRecord:
    version: int
    path: str
    branch: str
    repo: str
    base: str
    merge_branch: str
    owner: str
    made_at: str
    layout: RecordedWorktreeOutput | UnassignedOutput = UnassignedOutput()
    stage: MakeStage = MakeStage.DONE


class Refused(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code: int = code


def git(repo: Path, *arguments: str, check: bool = True,
        environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["git", "-C", str(repo), *arguments],
                            capture_output=True, text=True, check=False, env=environment)
    if check and result.returncode:
        raise Refused(1, failure_detail(result))
    return result


def read_worktree_list(
    repo: Path, read: Callable[[], subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    """Read again one time when Git names a lock file that went away between its check and its read."""
    result = read()
    failure = re.fullmatch(r"fatal: failed to read '((?:.*/)?worktrees/[^/]+/locked)': No such file or directory\n?",
                           result.stderr)
    if result.returncode == 128 and failure and not os.path.lexists(repo / failure[1]):
        return read()
    return result


def worktree_list(repo: Path) -> str:
    environment = {**os.environ, "LC_ALL": "C"}
    result = read_worktree_list(repo, lambda: git(repo, "worktree", "list", "--porcelain", "-z", check=False,
                                                  environment=environment))
    if result.returncode:
        raise Refused(1, failure_detail(result))
    return result.stdout


def state_folder() -> Path:
    return Path(os.environ.get("WORKTREES_STATE_DIR", str(Path.home() / ".local/state/worktrees"))) / "made"


def record_file(path: Path) -> Path:
    return state_folder() / (hashlib.sha256(str(path).encode()).hexdigest() + ".json")


class MoveStage(Enum):
    PLANNED = "planned"
    RELOCATED = "relocated"
    FINISHED = "finished"


class MoveOutput(Enum):
    LIVE_UNIT = "live-unit"
    RETIRED_UNIT = "retired-unit"


@dataclass(frozen=True)
class FolderIdentity:
    device: int
    inode: int

    @classmethod
    def read(cls, folder: Path) -> FolderIdentity:
        status = folder.lstat()
        if not stat.S_ISDIR(status.st_mode):
            raise ValueError(f"{folder}: expected a real folder")
        return cls(status.st_dev, status.st_ino)

    def matches(self, folder: Path) -> bool:
        try:
            return self == FolderIdentity.read(folder)
        except (FileNotFoundError, ValueError):
            return False


@dataclass(frozen=True)
class WorktreeMove:
    old: Path
    new: Path
    repo: str
    unit: str
    short_name: str
    output: MoveOutput


class MoveRecordKey(Enum):
    """The former worktree path identifies the journal."""

    FROM_FORMER_PATH = "from-former-path"


@dataclass(frozen=True)
class MoveJournal:
    move: WorktreeMove
    source: FolderIdentity
    destination: FolderIdentity
    copy_tag: str
    git_entry: Path
    clone_members: tuple[Path, ...]
    stage: MoveStage = MoveStage.PLANNED
    record_source: Path | MoveRecordKey = MoveRecordKey.FROM_FORMER_PATH
    require_branch: bool = False

    @property
    def source_key(self) -> Path:
        return self.record_source if isinstance(self.record_source, Path) else self.move.old

    @property
    def staging(self) -> Path:
        return self.move.new.with_name(f".worktree-move-{self.copy_tag}")

    @property
    def backup(self) -> Path:
        return self.move.old.with_name(f".worktree-move-{self.copy_tag}")


def move_folder() -> Path:
    return state_folder().parent / "moves"


def move_file(path: Path) -> Path:
    return move_folder() / record_file(path).name


def read_move(path: Path) -> MoveJournal:
    fields = cast(dict[str, object], json.loads(path.read_text()))
    move = WorktreeMove(
        Path(cast(str, fields["old"])), Path(cast(str, fields["new"])),
        cast(str, fields["repo"]), cast(str, fields["unit"]), cast(str, fields["short_name"]),
        MoveOutput(fields["output"]))
    record_source = fields.get("record_source")
    if record_source is not None and (not isinstance(record_source, str) or not Path(record_source).is_absolute()):
        raise ValueError(f"{path}: invalid move record source")
    require_branch = fields.get("require_branch", False)
    if not isinstance(require_branch, bool):
        raise ValueError(f"{path}: invalid move branch requirement")
    journal = MoveJournal(
        move, FolderIdentity(*cast(tuple[int, int], fields["source"])),
        FolderIdentity(*cast(tuple[int, int], fields["destination"])), cast(str, fields["copy_tag"]),
        Path(cast(str, fields["git_entry"])), tuple(Path(item) for item in cast(list[str], fields["clone_members"])),
        MoveStage.RELOCATED if fields["stage"] == "linked" else MoveStage(fields["stage"]),
        Path(record_source) if isinstance(record_source, str) else MoveRecordKey.FROM_FORMER_PATH,
        require_branch=require_branch)
    if path != move_file(journal.source_key) or not re.fullmatch(r"[0-9a-f]{32}|", journal.copy_tag):
        raise ValueError(f"{path}: invalid move record")
    return journal


def write_move(journal: MoveJournal) -> None:
    move = journal.move
    fields = {
        "old": str(move.old), "new": str(move.new), "repo": move.repo, "unit": move.unit,
        "short_name": move.short_name, "output": move.output.value, "copy_tag": journal.copy_tag,
        "source": (journal.source.device, journal.source.inode),
        "destination": (journal.destination.device, journal.destination.inode),
        "git_entry": str(journal.git_entry), "clone_members": list(map(str, journal.clone_members)),
        "stage": journal.stage.value, "require_branch": journal.require_branch,
    }
    if isinstance(journal.record_source, Path):
        fields["record_source"] = str(journal.record_source)
    write_text_atomic(move_file(journal.source_key), json.dumps(fields, indent=2) + "\n")


def existing_move(path: Path) -> MoveJournal | None:
    try:
        return read_move(move_file(path))
    except FileNotFoundError:
        return None


def moved_launch_folder(folder: Path) -> Path:
    """Use the verified destination for a saved path inside a moved checkout."""
    if not folder.is_absolute() or ".." in folder.parts:
        return folder
    try:
        for former in (folder, *folder.parents):
            if (journal := existing_move(former)) is not None:
                current = moved_destination(former, journal)
                return current / folder.relative_to(former) if current is not None else folder
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    return folder


def moved_destination(former: Path, journal: MoveJournal) -> Path | None:
    """Follow verified moves and refuse a path that has a new occupant."""
    seen: set[Path] = set()
    while former not in seen and journal.stage is not MoveStage.PLANNED:
        current = journal.move.new
        if not current.is_absolute() or ".." in current.parts:
            return None
        if os.path.lexists(former) and (not former.is_symlink() or former.resolve() != current.resolve()):
            return None
        if journal.destination.matches(current):
            return current
        later = existing_move(current)
        if later is None or later.source != journal.destination:
            return None
        seen.add(former)
        former, journal = current, later
    return None


def resolve_saved_path(path: Path) -> Path:
    """Use the move journal when a saved path is no longer present."""
    return moved_launch_folder(path) if path.is_absolute() and not path.exists() else path


def read_record(path: Path) -> WorktreeRecord:
    try:
        decoded = cast(object, json.loads(path.read_text()))
    except ValueError as error:
        raise ValueError(f"{path}: invalid worktree record: {error}") from error
    if not isinstance(decoded, dict):
        raise ValueError(f"{path}: worktree record must be an object")
    fields = cast(dict[str, object], decoded)

    def text_field(name: str) -> str:
        value = fields.get(name)
        if not isinstance(value, str):
            raise ValueError(f"{path}: worktree record field {name!r} must be text")
        return value

    version = fields.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise ValueError(f"{path}: worktree record field 'version' must be an integer")
    try:
        stage = MakeStage(fields.get("stage", MakeStage.DONE.value))
    except ValueError as error:
        raise ValueError(f"{path}: invalid worktree record field 'stage'") from error
    layout: RecordedWorktreeOutput | UnassignedOutput = UnassignedOutput()
    if {"unit", "short_name", "output"} & fields.keys():
        unit, short_name, output = fields.get("unit"), fields.get("short_name"), fields.get("output")
        if not isinstance(unit, str) or not isinstance(short_name, str) or not isinstance(output, str):
            raise ValueError(f"{path}: incomplete worktree output record")
        layout = RecordedWorktreeOutput(unit, short_name, Path(output))
    return WorktreeRecord(
        version=version, path=text_field("path"), branch=text_field("branch"), repo=text_field("repo"),
        base=text_field("base"), merge_branch=text_field("merge_branch"), owner=text_field("owner"),
        made_at=text_field("made_at"), layout=layout, stage=stage)


def has_unit_word(owner: str, unit: str) -> bool:
    """Check if a completed record for this owner uses the unit word."""
    for path in state_folder().glob("*.json"):
        try:
            record = read_record(path)
        except (OSError, ValueError):
            continue
        if (record.owner == owner and record.stage is MakeStage.DONE
                and isinstance(record.layout, RecordedWorktreeOutput) and record.layout.unit == unit):
            return True
    return False


def checkout_record(path: Path) -> WorktreeRecord | None:
    """Read the record for this checkout path if it exists."""
    try:
        value = read_record(record_file(path))
    except FileNotFoundError:
        return None
    if value.path != str(path):
        raise ValueError(f"{path}: worktree record names a different path")
    return value


class ConflictingWorktreeOutputs(ValueError):
    """Keep both outputs when the record disagrees with Git."""

    def __init__(self, checkout: Path, recorded: Path, expected: Path) -> None:
        super().__init__(f"{checkout}: recorded output {recorded} differs from {expected}")
        self.outputs: tuple[Path, Path] = (recorded, expected)


def checked_assignment(checkout: Path) -> Path | UnassignedOutput:
    """Verify the recorded output against the checkout's Git registration."""
    record = checkout_record(checkout)
    if record is None:
        return UnassignedOutput()
    if record.stage is not MakeStage.DONE:
        raise ValueError(f"{checkout}: worktree creation is incomplete")
    layout = record.layout
    if isinstance(layout, UnassignedOutput):
        return layout
    repository = Path(record.repo)
    if checkout.resolve(strict=True) != checkout or not repository.is_absolute():
        raise ValueError(f"{checkout}: the recorded Git repository cannot be verified")
    try:
        _ = build_folders.linked_build_checkout(checkout, repository)
    except (OSError, ValueError) as error:
        raise ValueError(f"{checkout}: cannot verify the Git worktree link: {error}") from error
    try:
        fields = worktree_list(repository).split("\0")
    except Refused as error:
        raise ValueError(f"{checkout}: cannot read Git worktree registration: {error}") from error
    if f"worktree {checkout}" not in fields:
        raise ValueError(f"{checkout}: Git has no registration for the recorded checkout")
    expected = build_folders.output_path(build_folders.repo_word(checkout), layout.unit, layout.short_name)
    if layout.output != expected:
        raise ConflictingWorktreeOutputs(checkout, layout.output, expected)
    return expected


def registered_worktree_branches(repo: Path) -> Generator[tuple[Path, str]]:
    path = repo
    for field in worktree_list(repo).split("\0"):
        if field.startswith("worktree "):
            path = Path(field.removeprefix("worktree "))
        elif field.startswith("branch refs/heads/"):
            yield path, field.removeprefix("branch refs/heads/")


def worktree_branches(repo: Path) -> dict[Path, str]:
    return {path.resolve(): branch for path, branch in registered_worktree_branches(repo)}


def main_checkout(repo: Path) -> Path:
    try:
        return git_files.standard_checkout(repo)[0].common_dir.parent
    except git_files.GitFilesError:
        pass
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.removesuffix("\n")
    storage = Path(common).resolve()
    return storage.parent if storage.name == ".git" else storage


def registered_checkout(path: Path, repo: Path, branch: str) -> bool:
    if path.is_symlink() or path == repo or worktree_branches(repo).get(path.resolve()) != branch:
        return False
    try:
        return git_files.at(path).common_dir == git_files.at(repo).common_dir
    except git_files.GitFilesError:
        return False


_MAIN_CHECKOUT_PREFIX = "main_checkout."


def main_checkout_path(repo: str) -> Path:
    """Return the main checkout of a repo word: its main_checkout key, ~/.claude for claude, else ~/rust/<word>.

    Only a lower-case word with no dot can have a key; a dot starts a host override.
    """
    alias_key = "repo_word.claude_commands"
    checkout_key = f"{_MAIN_CHECKOUT_PREFIX}{repo}"
    keyed = repo == repo.lower() and "." not in repo
    settings = conf.read_or_repository("build_folders").values(alias_key, *((checkout_key,) if keyed else ()))
    if checkout := settings.get(checkout_key):
        return Path(checkout).expanduser()
    return Path.home() / (".claude" if repo == settings.get(alias_key) else f"rust/{repo}")


def repository_words(source: Literal["build_targets", "build_folders"]) -> tuple[str, ...]:
    """Return the build targets in order or the distinct words from main checkout keys."""
    if source == "build_targets":
        names = conf.read_or_repository("build_targets").text("repositories").split()
        return tuple("claude" if name == "claude_commands" else name for name in names)
    words = {key.removeprefix(_MAIN_CHECKOUT_PREFIX).split(".", 1)[0]
             for key in conf.read_or_repository("build_folders").keys() if key.startswith(_MAIN_CHECKOUT_PREFIX)}
    return tuple(sorted(words))


def configured_main_checkouts() -> tuple[Path, ...]:
    """Return each verified main checkout that a main_checkout key names on this machine.

    Only the key names are read here, so a fault in another setting does not stop the scan.
    A checkout that is absent, or whose origin names another repo word, is left out.
    """
    checkouts: list[Path] = []
    for word in repository_words("build_folders"):
        try:
            checkouts.append(main_checkout_for_word(word))
        except (ValueError, Refused):
            continue
    return tuple(checkouts)


def main_checkout_for_word(repo: str) -> Path:
    """Verify the main checkout selected by the repo word."""
    source = main_checkout_path(repo)
    if not (source / ".git").is_dir() or source.is_symlink() or main_checkout(source) != source.resolve():
        raise ValueError(f"{source}: no main checkout for {repo!r}")
    if build_folders.repo_word(source) != repo:
        raise ValueError(f"{source}: the repo word {repo!r} differs from origin")
    return source.resolve()
