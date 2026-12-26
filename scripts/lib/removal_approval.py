"""nate's approval of one removal kind (List 2828, List 2858).

A sweep kind removes only when its own approval record exists. A proof record alone does not start a kind.
The record holds nate's words and the SHA-256 of the first-run list that `sweep.py first-run <kind>` printed.
Two records can approve a kind:

1. The root record. Root owns the record, its folder and each folder above it. An agent runs as the user and has
   no sudo, so an agent alone cannot write it. `sudo sweep.py approve <kind>` writes it at a terminal.
2. The yes record (`scripts/production/removal_yes.py`, List 6245). `sweep.py approve --words` writes it as the
   user. The record alone proves nothing: each check finds nate's typed yes in the transcript again.

A stop file switches off each approval that is older than the stop.

Inside a user namespace (a bubblewrap proof), root is not the real root and cannot be checked. There the sweep
trusts a record of its own user under its home folder, so the proofs can show removal. The live sweep runs in the
first user namespace and trusts only root.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, StrEnum
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Protocol, cast

from scripts.lib.atomic_file import write_text_atomic

APPROVAL_DIRECTORY = Path("/var/lib/claude-removal/approvals")
SANDBOX_APPROVALS = Path(".local/state/removal-approvals")
YES_DIRECTORY = Path(".local/state/removal-yes")
ROOT_OWNER = 0
DIGEST = re.compile(r"[0-9a-f]{64}")
INITIAL_UID_MAP = ["0", "0", "4294967295"]


class SweepCause(StrEnum):
    UNUSED_PICTURE = "unused change picture"
    LEFT_LIST_BASE = "Old base folder of a List copy"
    AWS_TEST_PACKAGE = "unused AWS test package"


class RemovalKind(Enum):
    BUILD_OUTPUT = "build-output"
    IDLE_WORKTREE_OUTPUT = "idle-worktree-output"
    CARGO_BERTH_OUTPUT = "cargo-berth-output"
    RETIRED_UNIT_BUILD = "retired-unit-build"
    FINISHED_WORKTREE = "finished-worktree"
    FINISHED_WORKTREE_EQUAL = "finished-worktree-equal"
    IDLE_COPY = "idle-copy"
    SESSION = "session"
    UNUSED_PICTURE = "unused-picture"
    LEFT_LIST_BASE = "left-list-base"
    AWS_TEST_PACKAGE = "aws-test-package"
    OLD_UNIT = "old-unit"
    MAC = "mac"
    OUTSIDE = "outside"
    RETIRED_UNIT_RUN = "retired-unit-run"
    ASTRA_REVIEW = "astra-review"
    ENDED_WORK_FOLDER = "ended-work-folder"
    SCRATCH = "scratch"
    DATACLASS_CODE = "dataclass-code"

    @property
    def words(self) -> str:
        """The kind in plain words, as nate sees it."""
        return KIND_WORDS[self]


KINDS_BY_NAME = {kind.value: kind for kind in RemovalKind}
KIND_WORDS = {
    RemovalKind.BUILD_OUTPUT: "old build output on the build disk",
    RemovalKind.IDLE_WORKTREE_OUTPUT: "unused build output of open worktrees",
    RemovalKind.CARGO_BERTH_OUTPUT: "build output with test repositories of cargo-berth",
    RemovalKind.RETIRED_UNIT_BUILD: "build folders of retired units, with a hidden copy of commits that are not on main",
    RemovalKind.FINISHED_WORKTREE:
        "finished worktrees: the checkout, the build folder, the local branch and the branch on origin",
    RemovalKind.FINISHED_WORKTREE_EQUAL:
        "finished worktrees whose changes are on main in other commits: "
        + "the checkout, the build folder, the local branch and the branch on origin",
    RemovalKind.IDLE_COPY: "idle build copies",
    RemovalKind.SESSION: "ended session folders",
    RemovalKind.UNUSED_PICTURE: "unused pictures of changes",
    RemovalKind.LEFT_LIST_BASE: "old base folders of List copies",
    RemovalKind.AWS_TEST_PACKAGE: "AWS test packages that no test run used for 2 days",
    RemovalKind.OLD_UNIT: "old build parts",
    RemovalKind.MAC: "the Mac",
    RemovalKind.OUTSIDE: "folders outside the model",
    RemovalKind.RETIRED_UNIT_RUN: "retired unit runs",
    RemovalKind.ASTRA_REVIEW: "folders of old Astra reviews",
    RemovalKind.ENDED_WORK_FOLDER: "folders of ended work",
    RemovalKind.SCRATCH: "scratch folders of ended sessions",
    RemovalKind.DATACLASS_CODE: "expired dataclass code cache files",
}


@dataclass(frozen=True)
class ApprovalPlace:
    """The record folder, its trusted owner, and the top folder of the ownership check."""

    folder: Path
    owner: int
    top: Path


def approval_place() -> ApprovalPlace:
    if initial_user_namespace():
        return ApprovalPlace(APPROVAL_DIRECTORY, ROOT_OWNER, Path("/"))
    home = Path.home()
    return ApprovalPlace(home / SANDBOX_APPROVALS, os.getuid(), home)


def record_path(kind: RemovalKind) -> Path:
    return approval_place().folder / f"{kind.value}.json"


def initial_user_namespace() -> bool:
    """Whether root here is the real root. A user namespace can show its own files as owned by root."""
    if sys.platform == "darwin":
        return True
    try:
        with open("/proc/self/uid_map", encoding="ascii") as uid_map:
            return uid_map.read().split() == INITIAL_UID_MAP
    except OSError:
        return False


def _trusted(info: os.stat_result, owner: int) -> bool:
    return info.st_uid == owner and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def list_digest(lines: Iterable[str]) -> str:
    """The SHA-256 of the removal list lines of one kind."""
    return hashlib.sha256("".join(f"{line}\n" for line in lines).encode()).hexdigest()


def list_mark(kind: RemovalKind, digest: str) -> str:
    """The text in the producer's message that names one list of one kind."""
    return f"({kind.value} {digest[:12]})"


def yes_path(kind: RemovalKind) -> Path:
    return Path.home() / YES_DIRECTORY / f"{kind.value}.json"


def told_path(kind: RemovalKind) -> Path:
    return yes_path(kind).with_suffix(".told")


def _absent(path: Path) -> bool:
    """Whether the path is absent. A path that cannot be read is not absent, so the report names the fault."""
    try:
        _ = path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def needs_yes_report() -> bool:
    """Check for yes records and notices that can remain after removal of a record."""
    return any(not _absent(yes_path(kind)) or not _absent(told_path(kind)) for kind in RemovalKind)


def stop_path(kind: RemovalKind) -> Path:
    return Path.home() / YES_DIRECTORY / f"{kind.value}.stop"


# The stop time of a kind that no person stopped. Each approval is newer.
NEVER_STOPPED = datetime.min.replace(tzinfo=UTC)


def stopped_at(kind: RemovalKind) -> datetime:
    """The time of the last stop, or NEVER_STOPPED. An unreadable stop file raises OSError or ValueError."""
    try:
        text = stop_path(kind).read_text(encoding="ascii")
    except FileNotFoundError:
        return NEVER_STOPPED
    moment = datetime.fromisoformat(text.strip())
    if moment.utcoffset() is None:
        raise ValueError("the stop time has no zone")
    return moment


def write_stop(kind: RemovalKind) -> Path:
    """Switch off each approval of the kind that is older than now."""
    path = stop_path(kind)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_text_atomic(path, datetime.now(UTC).isoformat() + "\n", new_file_mode=0o600)
    return path


@dataclass(frozen=True)
class Approved:
    """A root record or a yes record starts the kind."""


@dataclass(frozen=True)
class NotApproved:
    """No record approves the kind."""

    reason: str


class Stopped(NotApproved):
    """A person stopped the kind after its last approval."""


class BrokenYes(NotApproved):
    """nate said yes, and the check of the yes record fails now."""


type Approval = Approved | NotApproved


def approval(kind: RemovalKind) -> Approval:
    """Read the stop file and the approval records of the kind."""
    try:
        stopped = stopped_at(kind)
    except (OSError, ValueError):
        return Stopped(f"{kind.value} ({kind.words}) is stopped: cannot read the stop file {stop_path(kind)}")
    root = _root_approval(kind)
    if isinstance(root, RootApproval) and (stopped == NEVER_STOPPED or root.is_after(stopped)):
        return Approved()
    # The Mac has no staff record and no producer transcript of its own.
    if kind is not RemovalKind.MAC and os.path.lexists(yes_path(kind)):
        return _yes_approval(kind, stopped)
    return root if isinstance(root, NotApproved) and stopped == NEVER_STOPPED else _stopped(kind, stopped)


def approval_fault(kind: RemovalKind) -> str:
    """Why the kind may not remove. An empty string means that a valid approval record exists."""
    found = approval(kind)
    return found.reason if isinstance(found, NotApproved) else ""


class YesCheck(Protocol):
    """The part of `removal_yes` that this check uses. A plain import makes an import cycle."""

    def yes_time(self, kind: RemovalKind) -> datetime: ...

    def yes_fault(self, kind: RemovalKind) -> str: ...


def _stopped(kind: RemovalKind, since: datetime) -> Stopped:
    return Stopped(f"{kind.value} ({kind.words}) is stopped since {since.isoformat(timespec='seconds')}: "
                   + starts_again(kind))


def starts_again(kind: RemovalKind) -> str:
    """Which approval starts a stopped kind."""
    if kind is RemovalKind.MAC:
        return "only a newer `sudo sweep.py approve mac` of nate starts it again"
    return "a newer yes of nate starts it again"


def _yes_approval(kind: RemovalKind, stopped: datetime) -> Approval:
    try:
        # The evidence code is large. Only a kind with a yes record loads it.
        check = cast(YesCheck, cast(object, import_module("scripts.production.removal_yes")))
        if check.yes_time(kind) <= stopped:
            return _stopped(kind, stopped)
        fault = check.yes_fault(kind)
    except Exception as error:
        # A fault of any type keeps the kind off. It must not end the sweep.
        if not _changed_after(yes_path(kind), stopped):
            return _stopped(kind, stopped)
        fault = " ".join(str(error).split()) or type(error).__name__
    if not fault:
        return Approved()
    return BrokenYes(f"{_missing(kind).reason}; the yes record {yes_path(kind)} does not count: {fault}")


def _changed_after(path: Path, moment: datetime) -> bool:
    try:
        return datetime.fromtimestamp(path.lstat().st_mtime, UTC) > moment
    except OSError:
        return True


def _missing(kind: RemovalKind) -> NotApproved:
    return NotApproved(f"{kind.value} ({kind.words}) waits for nate's approval: {record_path(kind)} is missing or not valid")


@dataclass(frozen=True)
class RootApproval:
    """A valid root record."""

    approved_at: str

    def is_after(self, stop: datetime) -> bool:
        """A record with no readable time counts as older than each stop."""
        try:
            moment = datetime.fromisoformat(self.approved_at)
        except ValueError:
            return False
        return moment.utcoffset() is not None and moment > stop


def _root_approval(kind: RemovalKind) -> RootApproval | NotApproved:
    place = approval_place()
    path = place.folder / f"{kind.value}.json"
    absent = _missing(kind)
    missing = absent.reason
    folder = Path(os.path.realpath(place.folder))
    try:
        if not folder.is_relative_to(place.top):
            return NotApproved(f"{missing}; the record folder is outside {place.top}")
        for parent in (folder, *(above for above in folder.parents if above.is_relative_to(place.top))):
            info = os.lstat(parent)
            if not stat.S_ISDIR(info.st_mode) or not _trusted(info, place.owner):
                return NotApproved(f"{missing}; user {place.owner} does not own {parent} alone")
        descriptor = os.open(folder / path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as record:
            info = os.fstat(record.fileno())
            if not stat.S_ISREG(info.st_mode) or not _trusted(info, place.owner):
                return NotApproved(f"{missing}; user {place.owner} does not own the record alone")
            data = cast(object, json.loads(record.read(65536)))
    except (OSError, ValueError):
        return absent
    fields = cast(dict[str, object], data) if isinstance(data, dict) else {}
    words, digest = fields.get("words"), fields.get("first_run_sha256")
    if (fields.get("kind") != kind.value or not isinstance(words, str) or not words.strip()
            or not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
        return absent
    approved_at = fields.get("approved_at")
    return RootApproval(approved_at if isinstance(approved_at, str) else "")


def write_record(kind: RemovalKind, words: str, digest: str, report: Path) -> Path:
    """Write the approval record as root (`sudo sweep.py approve <kind>`). Only root can write the live folder."""
    path = record_path(kind)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    record = {"kind": kind.value, "words": words, "first_run_sha256": digest, "report": str(report),
              "approved_at": datetime.now(UTC).isoformat(timespec="seconds")}
    staged = path.with_name(f".{path.name}.{os.getpid()}")
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        _ = output.write(json.dumps(record) + "\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(staged, path)
    return path
