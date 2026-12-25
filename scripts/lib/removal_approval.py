"""nate's approval of one removal kind (List 2828, List 2858).

A sweep kind removes only when its own approval record exists. A proof record alone does not start a kind.
The record holds nate's words and the SHA-256 of the first-run list that `sweep.py first-run <kind>` printed.
Root owns the record, its folder and each folder above it. An agent runs as the user and has no sudo, so an
agent alone cannot write a record and cannot start a kind. The writer can be a sudo command at a terminal or
a record of nate's word in a session, written as root; this check reads only the record.

Inside a user namespace (a bubblewrap proof), root is not the real root and cannot be checked. There the sweep
trusts a record of its own user under its home folder, so the proofs can show removal. The live sweep runs in the
first user namespace and trusts only root.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import cast

APPROVAL_DIRECTORY = Path("/var/lib/claude-removal/approvals")
SANDBOX_APPROVALS = Path(".local/state/removal-approvals")
ROOT_OWNER = 0
DIGEST = re.compile(r"[0-9a-f]{64}")
INITIAL_UID_MAP = ["0", "0", "4294967295"]


class RemovalKind(Enum):
    BUILD_OUTPUT = "build-output"
    IDLE_WORKTREE_OUTPUT = "idle-worktree-output"
    CARGO_BERTH_OUTPUT = "cargo-berth-output"
    RETIRED_UNIT_BUILD = "retired-unit-build"
    FINISHED_WORKTREE = "finished-worktree"
    FINISHED_WORKTREE_EQUAL = "finished-worktree-equal"
    IDLE_COPY = "idle-copy"
    SESSION = "session"
    OLD_UNIT = "old-unit"
    MAC = "mac"
    OUTSIDE = "outside"
    RETIRED_UNIT_RUN = "retired-unit-run"
    ENDED_WORK_FOLDER = "ended-work-folder"
    SCRATCH = "scratch"
    DATACLASS_CODE = "dataclass-code"

    @property
    def words(self) -> str:
        """The kind in plain words, as nate sees it."""
        return KIND_WORDS[self]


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
    RemovalKind.OLD_UNIT: "old build parts",
    RemovalKind.MAC: "the Mac",
    RemovalKind.OUTSIDE: "folders outside the model",
    RemovalKind.RETIRED_UNIT_RUN: "retired unit runs",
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


def approval_fault(kind: RemovalKind) -> str:
    """Why the kind may not remove. An empty string means that a valid approval record exists."""
    place = approval_place()
    path = place.folder / f"{kind.value}.json"
    missing = f"{kind.value} ({kind.words}) waits for nate's approval: {path} is missing or not valid"
    folder = Path(os.path.realpath(place.folder))
    try:
        if not folder.is_relative_to(place.top):
            return f"{missing}; the record folder is outside {place.top}"
        for parent in (folder, *(above for above in folder.parents if above.is_relative_to(place.top))):
            info = os.lstat(parent)
            if not stat.S_ISDIR(info.st_mode) or not _trusted(info, place.owner):
                return f"{missing}; user {place.owner} does not own {parent} alone"
        descriptor = os.open(folder / path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as record:
            info = os.fstat(record.fileno())
            if not stat.S_ISREG(info.st_mode) or not _trusted(info, place.owner):
                return f"{missing}; user {place.owner} does not own the record alone"
            data = cast(object, json.loads(record.read(65536)))
    except (OSError, ValueError):
        return missing
    fields = cast(dict[str, object], data) if isinstance(data, dict) else {}
    words, digest = fields.get("words"), fields.get("first_run_sha256")
    if (fields.get("kind") != kind.value or not isinstance(words, str) or not words.strip()
            or not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
        return missing
    return ""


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
