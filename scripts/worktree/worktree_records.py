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
from collections.abc import Generator
from dataclasses import dataclass, replace
from dataclasses import field
from enum import Enum
from pathlib import Path
from typing import cast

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


class PurgeMode(Enum):
    REPORT = "report"
    REMOVE = "remove"


@dataclass(frozen=True)
class PolicyUnavailable:
    reason: str


def purge_policy() -> PurgeMode | PolicyUnavailable:
    try:
        settings = conf.read("build_folders")
        if not isinstance(settings.settings, dict):
            return PolicyUnavailable(f"{settings.source}: {settings.settings.reason}")
        # A readable configuration without the key selects report mode.
        enabled = settings.value("folders.purge_finished_worktrees", _parse_purge_switch,
                                 default=False, recover_invalid=False)
    except (OSError, ValueError) as error:
        return PolicyUnavailable(str(error))
    return PurgeMode.REMOVE if enabled else PurgeMode.REPORT


def _parse_purge_switch(value: str) -> bool:
    if value not in ("true", "false"):
        raise ValueError("expected true or false")
    return value == "true"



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



@dataclass(frozen=True)
class WorktreeGenerationRecord(WorktreeRecord):
    generation: str = field(kw_only=True, repr=False)
    checkout_identity: tuple[int, int] | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-f0-9]{64}", self.generation):
            raise ValueError("invalid worktree generation")


class Refused(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code: int = code


# A caller's GIT_DIR, GIT_WORK_TREE or object store override would make a proof read another repository.
# These names choose transport or configuration only, so a proof keeps them.
GIT_KEPT_ENVIRONMENT = frozenset({
    "GIT_ALLOW_PROTOCOL", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT",
})


def proof_git_environment() -> dict[str, str]:
    """Return the environment without the GIT_* names that can choose another repository."""
    return {name: value for name, value in os.environ.items()
            if not name.startswith("GIT_") or name in GIT_KEPT_ENVIRONMENT}


def git(repo: Path, *arguments: str, check: bool = True, proof: bool = False) -> subprocess.CompletedProcess[str]:
    """Run Git in repo. A proof run ignores the GIT_* names that can choose another repository."""
    result = subprocess.run(["git", "-C", str(repo), *arguments], env=proof_git_environment() if proof else None,
                            capture_output=True, text=True, check=False)
    if check and result.returncode:
        raise Refused(1, failure_detail(result))
    return result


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
    generation_members: tuple[tuple[Path, FolderIdentity, FolderIdentity], ...] = ()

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
    """Read a move journal. The switch-false path keeps the earlier reader, which ignores generation fields."""
    fields = cast(dict[str, object], json.loads(path.read_text()))
    journal = _read_move_fields(path, fields)
    if purge_policy() is not PurgeMode.REMOVE:
        return journal
    members: list[tuple[Path, FolderIdentity, FolderIdentity]] = []
    values = fields.get("generation_members", [])
    match values:
        case list():
            for value in cast(list[object], values):
                match value:
                    case [str(member), [int(a), int(b)], [int(c), int(d)]] if (
                            all(type(item) is int and item >= 0 for item in (a, b, c, d))):
                        members.append((Path(member), FolderIdentity(a, b), FolderIdentity(c, d)))
                    case _:
                        raise ValueError(f"{path}: invalid checkout move identity")
        case _:
            raise ValueError(f"{path}: invalid checkout move identities")
    names = {member for member, _, _ in members}
    if len(names) != len(members) or not names <= set(journal.clone_members):
        raise ValueError(f"{path}: invalid checkout move members")
    return replace(journal, generation_members=tuple(members))


def _read_move_fields(path: Path, fields: dict[str, object]) -> MoveJournal:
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
    fields: dict[str, object] = {
        "old": str(move.old), "new": str(move.new), "repo": move.repo, "unit": move.unit,
        "short_name": move.short_name, "output": move.output.value, "copy_tag": journal.copy_tag,
        "source": (journal.source.device, journal.source.inode),
        "destination": (journal.destination.device, journal.destination.inode),
        "git_entry": str(journal.git_entry), "clone_members": list(map(str, journal.clone_members)),
        "stage": journal.stage.value, "require_branch": journal.require_branch,
    }
    if isinstance(journal.record_source, Path):
        fields["record_source"] = str(journal.record_source)
    if journal.generation_members:
        fields["generation_members"] = [(str(member), (before.device, before.inode), (after.device, after.inode))
                                        for member, before, after in journal.generation_members]
    write_text_atomic(move_file(journal.source_key), json.dumps(fields, indent=2) + "\n")


def existing_move(path: Path) -> MoveJournal | None:
    try:
        return read_move(move_file(path))
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class GenerationLocation:
    path: Path
    repo: Path
    identity: FolderIdentity | None
    registration: Path | None = None


def prove_checkout_identity(key: str, original: GenerationLocation, current: GenerationLocation, *,
                            branch: str = "", held: Path | None = None,
                            registration_removed: bool = False, successor: bool = False,
                            moves: tuple[MoveJournal, ...] = ()) -> Path | None:
    """Prove the checkout and Git registration under the move lock."""
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("invalid checkout generation")
    location = original
    repo_identity: FolderIdentity | None = None
    visited: set[Path] = set()
    while location.path != current.path:
        if location.path in visited or location.identity is None:
            raise ValueError(f"{location.path}: the checkout move chain is invalid")
        visited.add(location.path)
        for former in (location.path, *location.path.parents):
            move = next((item for item in moves if item.move.old == former), None) or existing_move(former)
            if move is not None and (former == location.path or location.path in move.clone_members):
                break
        else:
            raise ValueError(f"{location.path}: the checkout move record is missing")
        if move.stage is MoveStage.PLANNED or move.move.old != former:
            raise ValueError(f"{former}: the checkout move is incomplete")
        old, new = move.move.old, move.move.new
        target = new / location.path.relative_to(old)
        if os.path.lexists(location.path) and (
                location.path.resolve() == location.path or location.path.resolve() != target.resolve()):
            raise ValueError(f"{location.path}: the former checkout path is occupied")
        if location.path == old:
            if location.identity != move.source or move.git_entry == Path(".git"):
                raise ValueError(f"{old}: the checkout move names another identity")
            if location.registration not in (None, move.git_entry):
                raise ValueError(f"{old}: the checkout move names another registration")
            location = replace(location, path=target, identity=move.destination, registration=move.git_entry)
        else:
            if (move.git_entry != Path(".git") or location.repo != old
                    or repo_identity not in (None, move.source)):
                raise ValueError(f"{old}: the move does not include the checkout repository")
            repo_identity = move.destination
            identity = location.identity
            if move.copy_tag:
                saved = next(((before, after) for member, before, after in move.generation_members
                              if member == location.path), None)
                if saved is None or saved[0] != identity:
                    raise ValueError(f"{location.path}: the copied checkout has no verified move identity")
                identity = saved[1]
            registration = location.registration
            if registration is not None:
                registration = new / registration.relative_to(old)
            location = GenerationLocation(target, new, identity, registration)
    repositories: set[Path] = set()
    while location.repo != current.repo and location.repo not in repositories:
        # A linked checkout outside a moved clone keeps its path. Only its repository moves.
        repositories.add(location.repo)
        move = next((item for item in moves if item.move.old == location.repo), None) or existing_move(location.repo)
        if (move is None or move.stage is MoveStage.PLANNED or move.git_entry != Path(".git")
                or location.path not in move.clone_members or location.path.is_relative_to(move.move.old)
                or repo_identity not in (None, move.source)):
            break
        repo_identity = move.destination
        registration = location.registration
        if registration is not None:
            registration = move.move.new / registration.relative_to(move.move.old)
        location = replace(location, repo=move.move.new, registration=registration)
    if location.repo != current.repo or repo_identity is not None and not repo_identity.matches(current.repo):
        raise ValueError(f"{current.path}: the checkout repository changed")
    if location.identity not in (None, current.identity):
        raise ValueError(f"{current.path}: the checkout identity changed")
    if (location.registration is not None and current.registration is not None
            and location.registration != current.registration):
        raise ValueError(f"{current.path}: the checkout registration changed")
    registration = current.registration or location.registration
    listing = git(current.repo, "worktree", "list", "--porcelain", "-z", check=False, proof=True)
    if listing.returncode:
        raise ValueError(f"{current.repo}: cannot read Git registrations. {failure_detail(listing)}")
    matches = listing.stdout.split("\0").count(f"worktree {current.path}")
    if held is not None and os.path.lexists(held):
        if current.identity is None or not current.identity.matches(held):
            raise ValueError(f"{held}: the held checkout identity changed")
        if git_files.saved_worktree_registration(held, current.path) != registration:
            raise ValueError(f"{held}: the held checkout names another Git registration")
    if registration_removed:
        if (matches or os.path.lexists(current.path)) and not successor:
            raise ValueError(f"{current.path}: Git or the filesystem still names the original checkout")
        return registration
    if os.path.lexists(current.path):
        if current.identity is None or not current.identity.matches(current.path):
            raise ValueError(f"{current.path}: the checkout identity changed")
        entry = git_files.at(current.path)
        if entry.common_dir != current.repo / ".git" or entry.git_dir.parent != entry.common_dir / "worktrees":
            raise ValueError(f"{current.path}: the checkout repository changed")
        if registration is not None and entry.git_dir != registration:
            raise ValueError(f"{current.path}: the checkout registration changed")
        registration = entry.git_dir
    if (matches != 1 or registration is None
            or registration.parent != current.repo / ".git/worktrees"
            or registration.resolve(strict=True) != registration
            or (registration / "gitdir").is_symlink()
            or (registration / (registration / "gitdir").read_text().strip()).resolve() != current.path / ".git"
            or branch and git_files.head(git_files.at(current.path) if os.path.lexists(current.path)
                else git_files.Checkout(current.path, registration, current.repo / ".git",
                                        registration.lstat(), (current.repo / ".git").lstat())) != git_files.OnBranch(branch)):
        raise ValueError(f"{current.path}: Git does not prove the checkout registration")
    return registration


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



def read_record_with_generation(path: Path) -> WorktreeRecord:
    try:
        decoded = cast(object, json.loads(path.read_text()))
    except ValueError as error:
        raise ValueError(f"{path}: invalid worktree record: {error}") from error
    return decode_record_with_generation(path, decoded)


def decode_record_with_generation(path: Path, decoded: object) -> WorktreeRecord:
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
    record = WorktreeRecord(
        version=version, path=text_field("path"), branch=text_field("branch"), repo=text_field("repo"),
        base=text_field("base"), merge_branch=text_field("merge_branch"), owner=text_field("owner"),
        made_at=text_field("made_at"), layout=layout, stage=stage)
    if "generation" in fields:
        key = text_field("generation")
        if key:
            match fields.get("checkout_identity"):
                case None:
                    return record_with_generation(record, key)
                case [int(device), int(inode)] if type(device) is int and type(inode) is int and min(device, inode) >= 0:
                    return record_with_generation(record, key, (device, inode))
                case _:
                    raise ValueError(f"{path}: invalid checkout identity")
    return record


def record_with_generation(record: WorktreeRecord, key: str,
                           identity: tuple[int, int] | None = None) -> WorktreeGenerationRecord:
    return WorktreeGenerationRecord(record.version, record.path, record.branch, record.repo, record.base,
                                    record.merge_branch, record.owner, record.made_at, record.layout,
                                    record.stage, generation=key, checkout_identity=identity)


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



def checkout_record_with_generation(path: Path) -> WorktreeRecord | None:
    """Read the record for this checkout path if it exists."""
    try:
        value = read_record_with_generation(record_file(path))
    except FileNotFoundError:
        return None
    if value.path != str(path):
        raise ValueError(f"{path}: worktree record names a different path")
    return value


def registered_worktree_branches(repo: Path) -> Generator[tuple[Path, str]]:
    path = repo
    for field in git(repo, "worktree", "list", "--porcelain", "-z").stdout.split("\0"):
        if field.startswith("worktree "):
            path = Path(field.removeprefix("worktree "))
        elif field.startswith("branch refs/heads/"):
            yield path, field.removeprefix("branch refs/heads/")


def worktree_branches(repo: Path) -> dict[Path, str]:
    return {path.resolve(): branch for path, branch in registered_worktree_branches(repo)}


def main_checkout(repo: Path) -> Path:
    first = git(repo, "worktree", "list", "--porcelain", "-z").stdout.split("\0", 1)[0]
    return Path(first.removeprefix("worktree ")).resolve()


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


def configured_main_checkouts() -> tuple[Path, ...]:
    """Return each verified main checkout that a main_checkout key names on this machine.

    Only the key names are read here, so a fault in another setting does not stop the scan.
    A checkout that is absent, or whose origin names another repo word, is left out.
    """
    words = {key.removeprefix(_MAIN_CHECKOUT_PREFIX).split(".", 1)[0]
             for key in conf.read_or_repository("build_folders").keys() if key.startswith(_MAIN_CHECKOUT_PREFIX)}
    checkouts: list[Path] = []
    for word in sorted(words):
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
