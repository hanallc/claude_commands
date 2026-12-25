"""List and remove the reviewed folders outside the folder model, for one cleanup (List 969).

A review gives each path to one group. `outside_sweep.py list --review <file>` checks each path again and writes one
removal list, `outside-<hex>.jsonl`. It prints a summary of each group and each path that stays, with the reason.
The program never adds a path of its own, and `list` removes nothing.

The review file is JSON:

    {"unchanged_since": "2026-12-24T01:27:00+07:00",
     "groups": [{"name": "...", "what": "...", "not_in_it": "...", "paths": ["/tmp/...", ...]}]}

A path stays when one of these checks fails:

1. The path is absolute, exists, has no link in it, and is a folder or a regular file.
2. It is not the home folder, a root of temporary data, a unit worktree, the session folder of a staff row or of a running
   session, a mount point, or a folder above one of them. It is not directly in the home folder.
   Neither its name nor the name of an entry in it has the id of a running session.
3. It is not in another path of the review.
4. It holds no Git repository and no Git objects, and it is not in one. The saved results of cloud tests are the one exception.
5. Each entry in it belongs to this user, and none changed after the time `unchanged_since` of the review. The check reads
   the change time, which a program cannot set back.
   No entry is a link into /nix. Such a link can keep a built system in the Nix store.
   No program accepts connections on a socket in it. A connection to each socket shows this.
6. No process of this user that the scan can read uses it, and no process names it in its command line. The check does not
   find a relative path, a variable other than HOME, a pattern, or a path with a space in the text of a shell command.

Checks 2, 3 and 6 compare files, not names, because one folder can have two names (/session).

`sweep.py first-run outside` shows the list, and `sweep.py approve` records nate's yes for its code. The yes covers
exactly the paths of that list. A new list has a new code and needs a new yes.

`outside_sweep.py remove` removes the paths of the list in the yes record, and no other path. It needs removal.mode=remove
and the proof record. Each path gets the checks again immediately before its removal, and these checks:

1. Its fingerprint is the one in the list, so no entry in it changed.
2. No program holds an flock lock on it, when it is a file.

The removal takes only the entries of the last check. An entry that is new or changed stops the removal of that path.
`sweep.py stop outside` ends a run at its next read of the permission. A run after a stopped run continues the list.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import time
from typing import cast

from scripts.agents import remote
from scripts.lib import build_folder_lock, conf, folder_publication, removal_approval, removal_guard, removal_proof, session_folder
from scripts.lib.removal_approval import RemovalKind
from scripts.lint import tmp_sweep
from scripts.production import removal_yes, staff
from scripts.review_links.public_yes import YesRefused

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
RUNNING_SESSION = "its name, or the name of an entry in it, has the id of a running session"
IN_HOME = "it is directly in the home folder"
NIX = "/nix"
NIX_LINK = f"it holds a link into {NIX}"
# A command line can hold a path in a longer text, as in sh -c 'T="/build/x"; run "$T"'.
NAMED_PATH = re.compile(r"""/[^\s'"`=:;,()<>|&$*?{}\[\]]+""")
HOME_FORM = re.compile(r"~(?=/)|\$HOME\b|\$\{HOME\}")
CHANGED = "it changed after the time that the list permits"
ABSENT = "it does not exist"
LOCKED = "a program holds a lock on it"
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
    unchanged_since: datetime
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


@dataclass(frozen=True)
class Protected:
    """These folders must stay, and each path with the id of a running session in its name or in the name of an entry."""

    folders: Mapping[FileId, str] = field(default_factory=dict[FileId, str])
    sessions: frozenset[str] = frozenset()

    def names_session(self, name: str) -> bool:
        return any(session in name for session in self.sessions)

    def reason(self, path: Path, file: FileId) -> str:
        """Why the path must stay, or an empty text."""
        return RUNNING_SESSION if self.names_session(str(path)) else self.folders.get(file, "")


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
        case {"unchanged_since": str(unchanged_since), "groups": groups}:
            moment = datetime.fromisoformat(unchanged_since)
            if moment.utcoffset() is None:
                raise ReviewRefused("unchanged_since needs a zone")
            if moment > datetime.now(UTC):
                raise ReviewRefused("unchanged_since is in the future")
            review = Review(moment, tuple(_group(group) for group in _items(groups)))
        case _:
            raise ReviewRefused("the review needs unchanged_since and groups")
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


def staff_session_folders(root: Path, record: staff.StaffSnapshot) -> Iterator[Path]:
    """The session folders of the staff rows. A folder can have another name than its row, so its record counts too."""
    staff_ids = {str(value) for row in record.all_rows for value in (row.id, row.current_session)}
    for row in record.all_rows:
        yield root / session_folder.member_for(row, record).name
    for folder, owner in session_folder.session_folders(root):
        if owner is None:
            # Many old folders have no record. A record that the program cannot read keeps its folder.
            stays = os.path.lexists(session_folder.record_path(folder))
        else:
            stays = not staff_ids.isdisjoint((owner["owner"], owner["session_id"]))
        if stays:
            yield folder


def protected_places() -> Protected:
    """The folders that never go, with each folder above them, and the ids of the running sessions."""
    home = Path.home()
    machine = remote.local_machine()
    record = staff.snapshot()
    worktrees = [row.worktree.path for row in record.rows
                 if isinstance(row.worktree, staff.PresentWorktree) and row.worktree.machine == machine]
    running = tmp_sweep.running_session_ids()
    if running is None:
        raise OSError("the running sessions cannot be read")
    root = session_folder.configured_root()
    sessions = [folder for session in running if (folder := session_folder.folder_for(root, session))]
    kept = (home, home / ".claude", home / removal_guard.LIST_DIRECTORY, *TEMPORARY_ROOTS, *worktrees, *sessions,
            *staff_session_folders(root, record), *folder_publication.linux_mount_points())
    return Protected(reasons_by_file((place, MUST_STAY) for path in kept for place in (path, path.resolve())), frozenset(running))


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


def entry_fault(path: Path, newest_ns: int, protected: Protected) -> str:
    """Why one entry of the path keeps it, or an empty text."""
    pending = [path]
    while pending:
        entry = pending.pop()
        info = entry.lstat()
        if info.st_uid != os.getuid():
            return "another user owns an entry in it"
        if info.st_ctime_ns > newest_ns:
            return CHANGED
        if protected.names_session(entry.name):
            return RUNNING_SESSION
        if stat.S_ISLNK(info.st_mode) and Path("/", os.path.normpath(entry.parent / os.readlink(entry)).lstrip("/")).is_relative_to(NIX):
            return NIX_LINK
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


def judge(path: Path, newest_ns: int, protected: Protected, reviewed: Mapping[FileId, Path],
          entries: dict[Path, removal_guard.SurveyedEntry] | None = None) -> Going | Staying:
    """Run each check of one path, except the check of its use. entries gets each entry of the path.

    A change after newest_ns keeps the path.
    """
    if not path.is_absolute() or os.path.normpath(path) != str(path):
        return Staying(path, "the path is not absolute and plain")
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return Staying(path, ABSENT)
        if os.path.realpath(path) != str(path):
            return Staying(path, "the path has a link")
        if not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
            return Staying(path, "it is not a folder or a regular file")
        file = info.st_dev, info.st_ino
        if must_stay := protected.reason(path, file):
            return Staying(path, must_stay)
        if path.parent == Path.home():
            return Staying(path, IN_HOME)
        if (first := reviewed.get(file, path)) != path:
            return Staying(path, f"it is the same file as {first}, which is in the review")
        if above := next((found for parent in path.parents if (found := reviewed.get(file_id(parent)))), None):
            return Staying(path, f"it is in {above}, which is in the review")
        if in_repository(path):
            return Staying(path, "it is in a Git repository")
        found = removal_guard.survey(path, entries=entries)
        # This check comes after the survey, so the fingerprint is of a state before newest_ns.
        if fault := entry_fault(path, newest_ns, protected):
            return Staying(path, fault)
    except (OSError, removal_guard.Refused, RecursionError) as error:
        return Staying(path, f"{tmp_sweep.UNREADABLE}: {removal_guard.single_line(error)}")
    # The survey does not count the blocks of the entry itself.
    return Going(path, found.size + info.st_blocks * 512, found.fingerprint, file)


def command_line_paths() -> Iterator[tuple[Path, str]]:
    """The paths in the command line of each process. A program can use such a path later, with no file open in it now.

    The text does not show what a relative path, a variable, a pattern or a quoted path with a space in a longer text names.
    """
    for process in Path(tmp_sweep.PROC_DIR).iterdir():
        if not process.name.isdecimal():
            continue
        try:
            arguments = os.fsdecode((process / "cmdline").read_bytes()).split("\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        for argument in arguments:
            # A folder name can also hold ~ or $HOME itself.
            for text in {argument, HOME_FORM.sub(lambda _match: str(Path.home()), argument)}:
                found = cast(list[str], NAMED_PATH.findall(text))
                whole = [text] if text.startswith("/") else []
                # A path can be the end of a sentence.
                for name in (*whole, *found, *(name.rstrip(".") for name in found if name.endswith("."))):
                    yield Path(name), f"pid {process.name} names it in its command line"


def used_files() -> dict[FileId, str]:
    """The files and folders that a process uses or names, with each folder above them."""
    scan = tmp_sweep.process_uses_with_lsof(tmp_sweep.PROC_DIR, "/")
    if not isinstance(scan, tmp_sweep.ProcessUsesKnown) or tmp_sweep.process_scan_failure(scan):
        raise OSError(tmp_sweep.process_scan_failure(scan))
    return reasons_by_file((*((Path(name), f"pid {pid} {how}") for name, pid, how in scan.paths), *command_line_paths()))


def judge_review(review: Review) -> list[JudgedGroup]:
    """Check each path. The check of its use comes last, so it is the newest check."""
    protected = protected_places()
    reviewed: dict[FileId, Path] = {}
    for path in (path for group in review.groups for path in group.paths):
        if os.path.lexists(path):
            info = path.lstat()
            _ = reviewed.setdefault((info.st_dev, info.st_ino), path)
    newest_ns = int(review.unchanged_since.timestamp() * 1_000_000_000)
    checked = [(group, [judge(path, newest_ns, protected, reviewed) for path in group.paths])
               for group in review.groups]
    uses = used_files()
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


def printable(reason: str) -> str:
    """A reason can hold a file name that is not UTF-8. Print its other bytes as escapes."""
    return reason.encode(errors="backslashreplace").decode()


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
        print(f"stays {str(path.path)!r}: {printable(path.reason)}")


def list_main(review: Path) -> int:
    reviewed = read_review(review)
    judged = judge_review(reviewed)
    listed = removal_guard.RemovalList(removal_guard.Tool.OUTSIDE)
    for part in judged:
        for going in part.going:
            _ = listed.add_reviewed(going.path, going.size, REASON, going.fingerprint)
    show(judged)
    print(f"no entry of a path in the list changed after {reviewed.unchanged_since.isoformat()}")
    if not listed.rows:
        print("no path passed the checks, so there is no removal list")
        return 0
    listed.report()
    return 0


class RunStopped(Exception):
    """The run ends before its next removal."""


def permission() -> removal_yes.YesRecord:
    """The record of nate's yes. Without each permission, the run stops."""
    kind = RemovalKind.OUTSIDE
    try:
        if conf.read_or_repository("build_folders").text("removal.mode", recover_invalid=False) != "remove":
            raise RunStopped("removal.mode is not remove")
        if not RULE.proved():
            raise RunStopped(f"it needs the proof record {RULE.path()}")
        if fault := removal_approval.approval_fault(kind):
            raise RunStopped(fault)
        # An approval of root names no list, so the typed yes must also count.
        record = removal_yes.read_record(kind)
        if fault := removal_yes.yes_fault(kind):
            raise RunStopped(fault)
        if record.time <= removal_approval.stopped_at(kind):
            raise RunStopped(f"the yes for {record.shown.mark} is older than the stop")
    except (OSError, ValueError, YesRefused) as error:
        raise RunStopped(removal_guard.single_line(error)) from error
    return record


def approved_rows(record: removal_yes.YesRecord) -> tuple[removal_guard.ListedEntry, ...]:
    """The rows of the one list that the yes names."""
    try:
        rows = tuple(removal_guard.ListedEntry.parse(line) for line in record.shown.rows)
    except ValueError as error:
        raise RunStopped(removal_guard.single_line(error)) from error
    if any(row.tool is not removal_guard.Tool.OUTSIDE or row.reason != REASON or not row.fingerprint for row in rows):
        raise RunStopped("the list of the yes has a row of another form")
    return rows


@dataclass
class NewestReads:
    """The permission, the folders that must stay and the files in use.

    The permission is read before each removal. The other two are read again when they are older than the time that the
    read took. So a list with many small paths uses about half of its time for them.
    """

    record: removal_yes.YesRecord
    protected: Protected = Protected()
    uses: dict[FileId, str] = field(default_factory=dict)
    good_until: float = 0.0
    signalled: bool = False

    def _check_stop(self) -> None:
        if self.signalled:
            raise RunStopped("a stop signal")
        if permission() != self.record:
            raise RunStopped("the yes record changed")

    def refresh(self) -> None:
        self._check_stop()
        started = time.monotonic()
        if started < self.good_until:
            return
        try:
            self.protected = protected_places()
            self.uses = used_files()
        except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
            raise RunStopped(removal_guard.single_line(error)) from error
        ended = time.monotonic()
        self.good_until = ended + (ended - started)
        # The reads take time, and a stop can come while they run.
        self._check_stop()

    def signal(self, _number: int, _frame: object) -> None:
        self.signalled = True


@contextmanager
def free_file(checked: removal_guard.HeldEntry) -> Generator[None]:
    """Hold the lock of a file, so that no program can hold it at the removal."""
    descriptor = os.open(checked.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=checked.parent)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError as error:
        raise removal_guard.ChangedEntry(LOCKED) from error
    finally:
        os.close(descriptor)


def remove_path(row: removal_guard.ListedEntry, reads: NewestReads) -> str:
    """Check one path again and remove it. Give the reason when it stays."""
    reads.refresh()
    entries: dict[Path, removal_guard.SurveyedEntry] = {}
    found = judge(row.path, row.assessed_ns, reads.protected, {}, entries)
    if isinstance(found, Staying):
        return found.reason
    if found.fingerprint != row.fingerprint:
        return CHANGED

    def check_use() -> None:
        # The checks of a large folder take time, so this check comes last.
        reads.refresh()
        if reason := reads.protected.reason(row.path, found.file) or reads.uses.get(found.file):
            raise removal_guard.ChangedEntry(reason)

    try:
        with build_folder_lock.folder_parent(row.path, Path("/"), create=False) as parent, ExitStack() as held:
            checked = removal_guard.HeldEntry(
                row.path, parent, os.stat(row.path.name, dir_fd=parent, follow_symlinks=False),
                removal_guard.identity(os.fstat(parent)), removal_guard.mount_id(parent))

            def last_check() -> None:
                check_use()
                if stat.S_ISREG(checked.info.st_mode):
                    held.enter_context(free_file(checked))

            removal_guard.remove_cleanup(
                checked, removal_guard.ApprovedCleanup(entries, removal_guard.CleanupRemoval.PLAIN), before_delete=last_check)
    except removal_guard.PartialCleanup as error:
        return f"{len(error.deleted)} of its {len(entries)} entries are removed: {removal_guard.single_line(error)}"
    except (OSError, ValueError, removal_guard.Refused, RecursionError) as error:
        return removal_guard.single_line(error)
    return ""


def remove_main() -> int:
    """Remove the paths of the approved list that pass each check. Print one line for each path."""
    record = permission()
    rows = approved_rows(record)
    reads = NewestReads(record)
    for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        _ = signal.signal(number, reads.signal)
    removed: list[int] = []
    gone = stay = 0
    stopped = ""
    for row in rows:
        try:
            reason = remove_path(row, reads)
        except RunStopped as error:
            stopped = str(error)
            break
        if not reason:
            removed.append(row.size)
            print(f"removed {str(row.path)!r}", flush=True)
        elif reason == ABSENT:
            gone += 1
        else:
            stay += 1
            print(f"stays {str(row.path)!r}: {printable(reason)}", flush=True)
    if stopped:
        print(f"outside sweep: stopped: {stopped}; {len(rows) - len(removed) - gone - stay} paths have no check", file=sys.stderr)
    print(f"{len(removed)} removed, {gib(sum(removed))}; {gone} were gone; {stay} stay")
    return 1 if stopped else 0


class Arguments(argparse.Namespace):
    command: str = ""
    review: Path = Path()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="List and remove the reviewed folders outside the folder model.",
                                     allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="check each path of a review and write one removal list")
    _ = listing.add_argument("--review", type=Path, required=True, help="the review file (JSON)")
    _ = commands.add_parser("remove", help="remove the paths of the list that nate's yes names")
    arguments = parser.parse_args(argv, namespace=Arguments())
    if sys.platform != "linux":
        print("outside sweep: it runs only on Linux", file=sys.stderr)
        return 1
    try:
        return remove_main() if arguments.command == "remove" else list_main(arguments.review)
    except RunStopped as error:
        print(f"outside sweep: nothing is removed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        print(f"outside sweep: {removal_guard.single_line(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
