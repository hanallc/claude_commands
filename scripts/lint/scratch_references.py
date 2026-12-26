"""Find references to Astra reviews, sessions and change pictures (List 6591).

A session id is a path component when a slash is next to it: `/<id>` or `<id>/scratchpad`. An id alone names no folder.
Quotes, `*`, a backslash or a brace list can be between them: `/"<id>"/x`, `/{<id>,<id>}/x`.
The transcript name `<id>.jsonl` names no folder either.
The folder scan reads the vault, List records and repository documents. Only Astra names count in the documents.
Both scans read origin/main, account memory, session state, unit notes and queues.
In the vault, it reads a linked file and skips a linked folder and a broken link. A link in a List folder is a fault.
Unreadable sources and damaged List items stop removal. A live file can move or change during the read.
A name that one read found stays for the life of the process, also when its note moves or changes.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from errno import ELOOP, ENOENT, ENOTDIR
from pathlib import Path
from typing import BinaryIO

from scripts.issue_score import vault
from scripts.lib import conf, session_folder, transcripts
from scripts.lib.file_stamps import MISSING_STAMP, FileStamp, stat_stamp
from scripts.lint import astra_sweep
from scripts.production import change_review, list_records, record_store, staff, unit_queue_map
from scripts.review_links import image_store
from scripts.worktree import worktree_records

DOCS = Path(__file__).resolve().parents[2] / "docs"
# Consume only the prefix. A suffix can start another name.
ASTRA = re.compile(astra_sweep.PREFIX + rb"(?=(" + astra_sweep.SUFFIX + rb"))|" + astra_sweep.STAMP, re.I)
EXCLUDED_OWNERS = {"behavior_checks", "family-moves"}
LIST_FOLDER = "list"
# The archive holds old questions and investigations. A question waits in unallocated-list for its List number.
RECORD_FOLDERS = (LIST_FOLDER, "unallocated-list", "questions", "investigations", "proposals", "archive")
# The search starts at a hyphen, because few bytes of a picture are hyphens.
SESSION_ID = re.compile(rb"-(?<=[0-9a-fA-F]{8}-)[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
ID_START = 8
# A link can escape the slash. The slash of `<x id="<id>"/>` is markup.
SLASH_BEFORE = re.compile(rb"""(?:/|%2[Ff])["'*{\\]*(?:\{[^{}/\s]*)?\Z""")
SLASH_AFTER = re.compile(rb"""(?!\\?["']/>)(?:[^{}/\s]*\})?["'*}\\]*(?:/|%2[Ff])""")
# The most bytes between an id and its slash. A brace list can hold other ids.
REACH_BYTES = 256
TRANSCRIPT = b".jsonl"
BLOCK_BYTES = 4 << 20
# Keep a full 4096-byte Linux path with one escape per byte. This also covers session IDs and their slashes.
OVERLAP_BYTES = 8 << 10
# A program can replace or move a file during the read.
READS = 3


class Source(Enum):
    VAULT = "the notes and issues"
    LIST = "the records of the List"
    DOCS = "the repository documents"
    MEMORY = "account memory"
    STATE = "session state"
    UNIT = "unit notes"
    QUEUE = "unit queues"


class FileChanged(OSError):
    """A file changed during its read."""


@dataclass(frozen=True)
class References:
    """The file that names each folder, or the fault that keeps all of them."""

    files: dict[str, str] = field(default_factory=dict)
    fault: str = ""
    docs_fault: str = ""
    root: Path = Path()
    paths: tuple[tuple[str, str], ...] = ()

    def path_reason(self, path: Path) -> str:
        """A trailing slash separates a folder from a sibling with the same prefix."""
        if self.fault:
            return self.fault
        prefix = str(path.relative_to(self.root)) + "/"
        index = bisect_left(self.paths, (prefix, ""))
        if index < len(self.paths) and self.paths[index][0].startswith(prefix):
            return _reason(self.paths[index][1])
        return ""

    def keep_reason(self, session: str) -> str:
        if self.fault:
            return self.fault
        if self.docs_fault and astra_sweep.NAME.fullmatch(os.fsencode(session)):
            return self.docs_fault
        file = self.files.get(session)
        return _reason(file) if file else ""


def _reason(file: str) -> str:
    return f"a note names a path in this folder: {_shown(file)}"


def read() -> References:
    """Read the files. A second call in the same process reads only the files that changed."""
    problem: OSError | ValueError = FileChanged("no read")
    for _ in range(READS):
        try:
            return _references()
        except (FileNotFoundError, FileChanged) as error:
            problem = error
        except (OSError, ValueError) as error:
            problem = error
            break
    return References(fault=f"the notes and the List cannot be read: {_shown(problem)}")


def named_sessions(text: bytes) -> set[str]:
    """Give each session id that is a path component in the text."""
    found: set[str] = set()
    for match in SESSION_ID.finditer(text):
        start, end = match.start() - ID_START, match.end()
        if (SLASH_AFTER.match(text, end, end + REACH_BYTES)
                or not text.startswith(TRANSCRIPT, end) and SLASH_BEFORE.search(text[max(start - REACH_BYTES, 0):start])):
            found.add(text[start:end].decode().lower())
    return found


def _record_folders() -> Iterator[Path]:
    # Exclude tool records before even checking their children.
    for owner in record_store.list_root().iterdir():
        if owner.name in EXCLUDED_OWNERS:
            continue
        for name in RECORD_FOLDERS:
            path = owner / name
            try:
                _ = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            yield path


def _references() -> References:
    settings = conf.read_or_repository("issue_score")
    # An empty mount folder is not the vault.
    _ = vault.issue_directory(scoring_config=settings).stat()
    records = tuple(_record_folders())
    session_root = session_folder.configured_root()
    pattern = _path_pattern(session_root)
    if not any(folder.name == LIST_FOLDER for folder in records):
        raise FileNotFoundError(f"no List in {record_store.list_root()}")
    docs_fault = ""
    for root, source in ((vault.vault_root(settings), Source.VAULT), *((folder, Source.LIST) for folder in records),
                         (DOCS, Source.DOCS)):
        try:
            for path, stamp in _files(root.resolve(strict=True), source):
                last, names = read_files.get(path, (None, frozenset[str | Path]()))
                if last != stamp:
                    read_files[path] = stamp, names | _file_sessions(Path(path), stamp, source, pattern)
        except (OSError, ValueError) as error:
            if source is not Source.DOCS:
                raise
            docs_fault = f"the repository documents cannot be read: {_shown(error)}"
    found: dict[str | Path, str] = {}
    for names in _shared_references(session_root, pattern):
        for name, file in names.folders.items():
            _ = found.setdefault(name, file)
    for path, (_, sessions) in read_files.items():
        for session in sessions:
            _ = found.setdefault(session, path)
    named = {name: file for name, file in found.items() if isinstance(name, str)}
    paths = sorted((str(name) + "/", file) for name, file in found.items() if isinstance(name, Path))
    return References(named, docs_fault=docs_fault, root=session_root, paths=tuple(paths))


# Each file retains the names from every read in this process.
read_files: dict[str, tuple[FileStamp, frozenset[str | Path]]] = {}


def _files(root: Path, source: Source) -> Iterator[tuple[str, FileStamp]]:
    def stop(error: OSError) -> None:
        raise error

    for folder, folders, names in os.walk(root, onerror=stop):
        folders[:] = sorted(name for name in folders if name != ".git")
        if source is Source.LIST:
            for link in filter(os.path.islink, (os.path.join(folder, name) for name in (*folders, *names))):
                raise ValueError(f"{link}: a List folder holds a link")
        for name in sorted(names):
            path = os.path.join(folder, name)
            status = os.lstat(path)
            if stat.S_ISLNK(status.st_mode):
                try:
                    status = os.stat(path)
                except OSError as error:
                    if error.errno in (ENOENT, ENOTDIR, ELOOP):
                        continue
                    raise
            if stat.S_ISREG(status.st_mode):
                yield path, stat_stamp(status)


def _blocks(stream: BinaryIO) -> Iterator[bytes]:
    text = b""
    while block := stream.read(BLOCK_BYTES):
        text = text[-OVERLAP_BYTES:] + block
        yield text


def _file_sessions(path: Path, stamp: FileStamp, source: Source, pattern: re.Pattern[bytes]) -> frozenset[str | Path]:
    found: set[str | Path] = set()
    with path.open("rb") as stream:
        for text in _blocks(stream):
            _collect(text, found, pattern, source is Source.DOCS)
        if source is Source.LIST and path.parent.name == LIST_FOLDER:
            _ = stream.seek(0)
            _check_item(path, stream.read())
        if stat_stamp(os.fstat(stream.fileno())) != stamp:
            raise FileChanged(f"{path} changed during the read")
    return frozenset(found)


def _check_item(path: Path, saved: bytes) -> None:
    """A damaged item can have lost a path."""
    store = list_records.item_store(staff.StaffId(path.parent.parent.name))
    if path.suffix == ".md" and store.valid_id(path.stem) and not list_records.links_are_whole(store, path.stem, saved):
        raise ValueError(f"{path}: the List item is damaged")


def _shown(value: object) -> str:
    """Give one line that each output can print."""
    return " ".join(str(value).encode(errors="backslashreplace").decode().splitlines())


# Start at the literal hyphen. The matching group gives the start of the prefix.
_ASTRA_MARKER = re.compile(rb"-(?:(?<=(behavior-))|(?<=(consultation-))|(?<=([0-9]{8}T[0-9]{6}Z-)))", re.I)


def _path_pattern(root: Path) -> re.Pattern[bytes]:
    # A brace list can replace the first path component.
    end = rb"""\s"'`<>|;,()\[\]\0"""
    members = rb"""\{([^{}\/\s"'`<>|;()\[\]\0]+)\}(?=/|$|[""" + end + rb".:])"
    return re.compile(re.escape(os.fsencode(root)) + rb"/(?:" + members + rb"|(?!\{))([^" + end + rb"]*)")


def _collect(text: bytes, found: set[str | Path], pattern: re.Pattern[bytes], docs: bool = False) -> None:
    plain = text.replace(b"\\", b"")
    if not docs:
        found.update(named_sessions(text))
        for match in pattern.finditer(plain):
            for member in (match[1] or b"").split(b","):
                relative = (member + match[2]).rstrip(b".:/").lstrip(b"/")
                if relative:
                    found.add(Path(os.fsdecode(relative)))
    for marker in _ASTRA_MARKER.finditer(plain):
        if match := ASTRA.match(plain, marker.start(marker.lastindex or 0)):
            prefix = match.group().decode()
            found.add((prefix + match[1].decode()).lower() if match[1] else prefix.upper())


def repositories() -> Iterator[Path]:
    """Use the same verified checkouts for commit messages and trees."""
    words = (*worktree_records.built_repository_words(), *worktree_records.main_checkout_words())
    seen: set[Path] = set()
    for word in dict.fromkeys(words):
        try:
            repo = worktree_records.main_checkout_for_word(word)
        except (OSError, ValueError, worktree_records.Refused) as error:
            raise ValueError(f"{word}: {error}") from error
        if repo not in seen:
            seen.add(repo)
            yield repo


MAIN = "refs/remotes/origin/main"
# Keep whole runs for later picture selections. A long hash can contain many overlapping names.
_HEX = re.compile(image_store.IDENTITY.pattern.encode() + rb"[0-9a-f]*")
_PICTURE = re.compile(f"(?=({image_store.IDENTITY.pattern}))".encode())


@dataclass
class _SourceNames:
    folders: dict[str | Path, str] = field(default_factory=dict)
    runs: set[bytes] = field(default_factory=set)
    pictures: set[str] = field(default_factory=set)
    checked: frozenset[str] = field(default_factory=frozenset)

    def collect(self, text: bytes, path: str, pattern: re.Pattern[bytes]) -> None:
        found: set[str | Path] = set()
        _collect(text, found, pattern)
        for name in found:
            _ = self.folders.setdefault(name, path)
        self.runs.update(_HEX.findall(text))
        self.checked = frozenset()

    def match(self, pictures: frozenset[str]) -> None:
        if pictures <= self.checked:
            return
        for run in self.runs:
            for match in _PICTURE.finditer(run):
                name = match[1].decode()
                if name in pictures:
                    self.pictures.add(name)
        self.checked = pictures


main_trees: dict[str, _SourceNames] = {}
live_files: dict[Path, tuple[FileStamp, _SourceNames]] = {}


def _read_tree(repo: Path, root: Path, pattern: re.Pattern[bytes]) -> None:
    git = ["git", "-C", str(repo), "--no-replace-objects"]
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1")
    try:
        limit = change_review.git_step_timeout()
        head = subprocess.run([*git, "show-ref", "--verify", "--hash", MAIN], capture_output=True, timeout=limit, env=env)
        if head.returncode or head.stderr:
            raise ValueError(head.stderr.decode(errors="replace").strip() or "cannot resolve commit")
        commit = head.stdout.decode().strip()
        if commit in main_trees:
            return
        kind = subprocess.run([*git, "cat-file", "-t", commit], capture_output=True, timeout=limit, env=env)
        if kind.returncode or kind.stderr or kind.stdout.strip() != b"commit":
            raise ValueError(kind.stderr.decode(errors="replace").strip() or "expected a commit")
        # Markdown can escape a hyphen or any part of the session root.
        escaped_root = r"\\*".join(re.escape(char) for char in str(root) + "/")
        coarse = r"[0-9a-fA-F]{8}-|[rRnNzZ\\]-|" + image_store.IDENTITY.pattern + "|" + escaped_root
        result = subprocess.run([*git, "grep", "--no-color", "-I", "-z", "--full-name", "-E", "-e", coarse, commit, "--"],
                                capture_output=True, timeout=limit, env=env)
        if result.returncode not in (0, 1) or result.stderr:
            raise ValueError(result.stderr.decode(errors="replace").strip() or f"git grep exited {result.returncode}")
        names = _SourceNames()
        offset = 0
        while offset < len(result.stdout):
            end = result.stdout.index(b"\0", offset)
            path = os.fsdecode(result.stdout[offset + len(commit) + 1:end])
            offset = result.stdout.index(b"\n", end) + 1
            names.collect(result.stdout[end + 1:offset], f"{repo} origin/main:{path}", pattern)
        main_trees[commit] = names
    except (OSError, ValueError, subprocess.TimeoutExpired, change_review.ChangeReviewError) as error:
        raise ValueError(f"{repo} {MAIN}: {error}") from error


def _children(folder: Path) -> Iterator[Path]:
    try:
        yield from folder.iterdir()
    except FileNotFoundError:
        return


def _directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _live_roots(session_root: Path) -> Iterator[tuple[Path, Source]]:
    accounts, error = transcripts.discover_claude_config_dirs()
    if error:
        raise ValueError(str(error)) from error
    projects: set[Path] = set()
    for account in accounts:
        try:
            projects.add((account / "projects").resolve(strict=True))
        except OSError as problem:
            if problem.errno not in (ENOENT, ENOTDIR, ELOOP):
                raise
    for root, child, source in (
            *((root, "memory", Source.MEMORY) for root in sorted(projects)),
            (record_store.list_root(), "session", Source.STATE),
            (session_root, session_folder.UNIT, Source.UNIT)):
        for owner in _children(root):
            if source is Source.STATE and owner.name in EXCLUDED_OWNERS:
                continue
            if _directory(owner) and _directory(owner / child):
                yield owner / child, source
    queue = unit_queue_map.state_root()
    try:
        mode = queue.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise ValueError(f"{queue} is not a directory")
    yield queue, Source.QUEUE


def _live_files(folder: Path, source: Source) -> Iterator[Path]:
    for path in _children(folder):
        if source is Source.UNIT and not path.name.endswith(".md"):
            continue
        try:
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                if source is not Source.UNIT:
                    yield from _live_files(path, source)
            elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                yield path
        except FileNotFoundError:
            continue


def _read_live(path: Path, pattern: re.Pattern[bytes]) -> None:
    for _ in range(READS):
        linked = path.is_symlink()
        try:
            target = path.resolve(strict=True) if linked else path
            status = target.stat()
            if not stat.S_ISREG(status.st_mode):
                return
            stamp = stat_stamp(status)
            last, names = live_files[target] if target in live_files else (MISSING_STAMP, _SourceNames())
            if stamp != last:
                live_files[target] = MISSING_STAMP, names
                with target.open("rb") as stream:
                    for text in _blocks(stream):
                        names.collect(text, str(target), pattern)
                    if stamp != stat_stamp(os.fstat(stream.fileno())) or stamp != stat_stamp(target.stat()):
                        continue
                live_files[target] = stamp, names
            if target == path or path.resolve(strict=True) == target:
                return
        except FileNotFoundError:
            continue
        except OSError as error:
            if not linked or error.errno not in (ENOTDIR, ELOOP):
                raise


def _shared_references(session_root: Path, pattern: re.Pattern[bytes]) -> Iterator[_SourceNames]:
    for repo in repositories():
        _read_tree(repo, session_root, pattern)
    for root, source in _live_roots(session_root):
        for path in _live_files(root, source):
            _read_live(path, pattern)
    yield from main_trees.values()
    for _, names in live_files.values():
        yield names


def named_pictures(pictures: frozenset[str]) -> set[str]:
    """Check the shared sources even when there are no old pictures."""
    found: set[str] = set()
    root = session_folder.configured_root()
    for names in _shared_references(root, _path_pattern(root)):
        names.match(pictures)
        found.update(names.pictures.intersection(pictures))
    return found
