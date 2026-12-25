"""List the reviewed folders outside the folder model for one cleanup (List 969). This program removes nothing.

A review gives each path to one group. `outside_sweep.py list --review <file>` checks each path again and writes one
removal list, `outside-<hex>.jsonl`. It prints a summary of each group and each path that stays, with the reason.
The program never adds a path of its own.

The review file is JSON:

    {"reviewed_at": "2026-12-26T01:27:00+07:00",
     "groups": [{"name": "...", "what": "...", "not_in_it": "...", "paths": ["/tmp/...", ...]}]}

A path stays when one of these checks fails:

1. The path is absolute, exists, has no link in it, and is a folder or a regular file.
2. It is not the home folder, a root of temporary data, a unit worktree, the folder of a running session, a mount point,
   or a folder above one of them.
3. It is not in another path of the review.
4. It holds no Git repository and no Git objects, and it is not in one. The saved results of cloud tests are the one exception.
5. Each entry in it belongs to this user, and none changed after the review. The check reads the change time, which a
   program cannot set back.
   No program accepts connections on a socket in it. A connection to each socket shows this.
6. No process of this user that the scan can read uses it.

Checks 2, 3 and 6 compare files, not names, because one folder can have two names (/session).

`sweep.py first-run outside` shows the list, and `sweep.py approve` records nate's yes for its code. The yes covers
exactly the paths of that list. A new list has a new code and needs a new yes.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
from typing import cast

from scripts.agents import remote
from scripts.lib import folder_publication, removal_guard, removal_proof, session_folder
from scripts.lib.removal_approval import RemovalKind
from scripts.lint import tmp_sweep
from scripts.production import staff

REASON = "outside the folder model, no work of a person"
RULE = removal_proof.RemovalProof(
    RemovalKind.OUTSIDE.value, f"{RemovalKind.OUTSIDE.value}-removal-proof.json", frozenset({REASON}))
# These folders hold temporary data. The folder itself never goes.
TEMPORARY_ROOTS = tuple(Path(name) for name in (
    "/build", tmp_sweep.MEMORY_ROOT, "/session", "/tmp", tmp_sweep.TMP_ROOT, "/var/tmp"))
# Cloud tests save results in the Git folder of ~/.claude. No Git command reads them.
CLOUD_RESULTS = ".claude/.git/worktrees/*/cloud-gates/*"
OPEN_SOCKET = "a program can have a socket in it open"
# A repository in another folder can read its objects here.
OBJECT_FOLDERS = frozenset({"info", "pack"})
MUST_STAY = "it is, or it holds, a folder that must stay"
EXAMPLES = 3

type FileId = tuple[int, int]


class ReviewRefused(ValueError):
    """The review file does not have the form of a review."""


@dataclass(frozen=True)
class Group:
    """Paths with one maker and one kind of contents, as the review describes them."""

    name: str
    what: str
    not_in_it: str
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class Review:
    reviewed_at: datetime
    groups: tuple[Group, ...]


@dataclass(frozen=True)
class Going:
    """A path that passed each check."""

    path: Path
    size: int
    fingerprint: str
    file: FileId


@dataclass(frozen=True)
class Staying:
    """A path that failed one check."""

    path: Path
    reason: str


@dataclass
class JudgedGroup:
    group: Group
    going: list[Going] = field(default_factory=list)
    staying: list[Staying] = field(default_factory=list)


def _items(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def _strings(value: object) -> tuple[str, ...]:
    items = _items(value)
    texts = tuple(item for item in items if isinstance(item, str))
    if not texts or len(texts) != len(items):
        raise ReviewRefused("a group needs a list of paths")
    return texts


def _group(value: object) -> Group:
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    match fields:
        case {"name": str(name), "what": str(what), "not_in_it": str(not_in_it)}:
            return Group(name, what, not_in_it, tuple(Path(path) for path in _strings(fields.get("paths"))))
        case _:
            raise ReviewRefused("a group needs name, what, not_in_it and paths")


def read_review(path: Path) -> Review:
    data = cast(object, json.loads(path.read_text(encoding="utf-8")))
    match cast(dict[str, object], data) if isinstance(data, dict) else {}:
        case {"reviewed_at": str(reviewed_at), "groups": groups}:
            moment = datetime.fromisoformat(reviewed_at)
            if moment.utcoffset() is None:
                raise ReviewRefused("reviewed_at needs a zone")
            if moment > datetime.now(UTC):
                raise ReviewRefused("reviewed_at is in the future")
            review = Review(moment, tuple(_group(group) for group in _items(groups)))
        case _:
            raise ReviewRefused("the review needs reviewed_at and groups")
    paths = [path for group in review.groups for path in group.paths]
    if len(set(paths)) != len(paths):
        raise ReviewRefused("a path is in the review two times")
    return review


def file_id(path: Path) -> FileId:
    info = os.stat(path)
    return info.st_dev, info.st_ino


def reasons_by_file(places: Iterable[tuple[Path, str]]) -> dict[FileId, str]:
    """The first reason to keep each file and folder of these places, and each folder above it."""
    reasons: dict[FileId, str] = {}
    known: set[Path] = set()
    for path, reason in places:
        for place in (path, *path.parents):
            if place in known:
                break
            known.add(place)
            try:
                _ = reasons.setdefault(file_id(place), reason)
            except OSError:
                continue
    return reasons


def running_session_folders() -> Iterator[Path]:
    root = session_folder.configured_root()
    running = tmp_sweep.running_session_ids()
    if running is None:
        raise OSError("the running sessions cannot be read")
    for session in running:
        if folder := session_folder.folder_for(root, session):
            yield folder


def protected_folders() -> dict[FileId, str]:
    """The folders that never go, with each folder above them."""
    home = Path.home()
    machine = remote.local_machine()
    worktrees = [row.worktree.path for row in staff.snapshot().rows
                 if isinstance(row.worktree, staff.PresentWorktree) and row.worktree.machine == machine]
    kept = (home, home / ".claude", home / removal_guard.LIST_DIRECTORY, *TEMPORARY_ROOTS, *worktrees,
            *running_session_folders(), *folder_publication.linux_mount_points())
    return reasons_by_file((place, MUST_STAY) for path in kept for place in (path, path.resolve()))


def in_repository(path: Path) -> bool:
    if path.full_match(Path.home() / CLOUD_RESULTS):
        return False
    return any(parent.name.casefold() == ".git" or os.path.lexists(parent / ".git")
               or any(all(os.path.lexists(parent / name) for name in names)
                      for names in (removal_guard.BARE_REPOSITORY_NAMES, OBJECT_FOLDERS))
               for parent in path.parents)


def socket_is_open(path: Path) -> bool:
    """Ask the socket file itself, because the list of sockets has only the names that the programs gave.

    A connection of the datagram type does not reach a program that listens for streams, and it sends no data.
    """
    # An address has 108 bytes at most, so it names the folder by its descriptor.
    folder = os.open(path.parent, os.O_PATH | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
            probe.connect(f"/proc/self/fd/{folder}/{path.name}")
    except ConnectionRefusedError:
        return False
    except OSError:
        return True
    finally:
        os.close(folder)
    return True


def entry_fault(path: Path, reviewed_ns: int) -> str:
    """Why one entry of the path keeps it, or an empty text."""
    pending = [path]
    while pending:
        entry = pending.pop()
        info = entry.lstat()
        if info.st_uid != os.getuid():
            return "another user owns an entry in it"
        if info.st_ctime_ns > reviewed_ns:
            return "it changed after the review"
        if stat.S_ISSOCK(info.st_mode) and socket_is_open(entry):
            return OPEN_SOCKET
        if not stat.S_ISDIR(info.st_mode):
            continue
        names = os.listdir(entry)
        if entry.name.casefold() == ".git" or any(name.casefold() == ".git" for name in names):
            return "it holds a Git repository"
        if removal_guard.BARE_REPOSITORY_NAMES.issubset(names):
            return "it holds a bare Git repository"
        if OBJECT_FOLDERS.issubset(names):
            return "it holds Git objects"
        pending.extend(entry / name for name in names)
    return ""


def judge(path: Path, reviewed_ns: int, protected: Mapping[FileId, str], reviewed: Mapping[FileId, Path]) -> Going | Staying:
    """Run each check of one path, except the check of its use."""
    if not path.is_absolute() or os.path.normpath(path) != str(path):
        return Staying(path, "the path is not absolute and plain")
    if not os.path.lexists(path):
        return Staying(path, "it does not exist")
    if os.path.realpath(path) != str(path):
        return Staying(path, "the path has a link")
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
            return Staying(path, "it is not a folder or a regular file")
        file = info.st_dev, info.st_ino
        if must_stay := protected.get(file):
            return Staying(path, must_stay)
        if (first := reviewed.get(file, path)) != path:
            return Staying(path, f"it is the same file as {first}, which is in the review")
        if above := next((found for parent in path.parents if (found := reviewed.get(file_id(parent)))), None):
            return Staying(path, f"it is in {above}, which is in the review")
        if in_repository(path):
            return Staying(path, "it is in a Git repository")
        found = removal_guard.survey(path)
        # This check comes after the survey, so the fingerprint is of a state that the review saw.
        if fault := entry_fault(path, reviewed_ns):
            return Staying(path, fault)
    except (OSError, removal_guard.Refused, RecursionError) as error:
        return Staying(path, f"{tmp_sweep.UNREADABLE}: {removal_guard.single_line(error)}")
    # The survey does not count the blocks of the entry itself.
    return Going(path, found.size + info.st_blocks * 512, found.fingerprint, file)


def judge_review(review: Review) -> list[JudgedGroup]:
    """Check each path. The check of its use comes last, so it is the newest check."""
    protected = protected_folders()
    reviewed: dict[FileId, Path] = {}
    for path in (path for group in review.groups for path in group.paths):
        if os.path.lexists(path):
            info = path.lstat()
            _ = reviewed.setdefault((info.st_dev, info.st_ino), path)
    reviewed_ns = int(review.reviewed_at.timestamp() * 1_000_000_000)
    checked = [(group, [judge(path, reviewed_ns, protected, reviewed) for path in group.paths])
               for group in review.groups]
    scan = tmp_sweep.process_uses_with_lsof(tmp_sweep.PROC_DIR, "/")
    if not isinstance(scan, tmp_sweep.ProcessUsesKnown) or tmp_sweep.process_scan_failure(scan):
        raise OSError(tmp_sweep.process_scan_failure(scan))
    uses = reasons_by_file((Path(name), f"pid {pid} {how}") for name, pid, how in scan.paths)
    judged: list[JudgedGroup] = []
    for group, results in checked:
        part = JudgedGroup(group)
        for result in results:
            if isinstance(result, Going) and (use := uses.get(result.file)):
                result = Staying(result.path, use)
            if isinstance(result, Going):
                part.going.append(result)
            else:
                part.staying.append(result)
        judged.append(part)
    return judged


def gib(size: int) -> str:
    return f"{size / tmp_sweep.GIB:.2f} GiB"


def show(judged: Sequence[JudgedGroup]) -> None:
    """Print the summary of each group, then each path that stays."""
    for part in judged:
        size = gib(sum(going.size for going in part.going))
        print(f"{part.group.name}: {len(part.going)} paths, {size}, {len(part.staying)} stay")
        print(f"  what it is: {part.group.what}")
        print(f"  not in it: {part.group.not_in_it}")
        for going in part.going[:EXAMPLES]:
            print(f"  example: {str(going.path)!r}")
    going = [path for part in judged for path in part.going]
    staying = [path for part in judged for path in part.staying]
    print(f"all groups: {len(going)} paths, {gib(sum(path.size for path in going))}, {len(staying)} stay")
    for path in staying:
        print(f"stays {str(path.path)!r}: {path.reason}")


def list_main(review: Path) -> int:
    judged = judge_review(read_review(review))
    listed = removal_guard.RemovalList(removal_guard.Tool.OUTSIDE)
    for part in judged:
        for going in part.going:
            _ = listed.add_reviewed(going.path, going.size, REASON, going.fingerprint)
    show(judged)
    if not listed.rows:
        print("no path passed the checks, so there is no removal list")
        return 0
    listed.report()
    return 0


class Arguments(argparse.Namespace):
    review: Path = Path()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="List reviewed folders outside the folder model. Remove nothing.",
                                     allow_abbrev=False)
    commands = parser.add_subparsers(required=True)
    listing = commands.add_parser("list", help="check each path of a review and write one removal list")
    _ = listing.add_argument("--review", type=Path, required=True, help="the review file (JSON)")
    arguments = parser.parse_args(argv, namespace=Arguments())
    if sys.platform != "linux":
        print("outside sweep: it runs only on Linux", file=sys.stderr)
        return 1
    try:
        return list_main(arguments.review)
    except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        print(f"outside sweep: {removal_guard.single_line(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
