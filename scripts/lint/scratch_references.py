"""Find the Astra reviews and session folders that an issue, a note or a List record names (List 6245).

A session id is a path component when a slash is next to it: `/<id>` or `<id>/scratchpad`. An id alone names no folder.
Quotes, `*`, a backslash or a brace list can be between them: `/"<id>"/x`, `/{<id>,<id>}/x`.
The transcript name `<id>.jsonl` names no folder either.
The scan reads each file of the vault except the Git history, and the records of the List.
In the vault, it reads a linked file and skips a linked folder and a broken link. A link in a List folder is a fault.
A file that is missing, unreadable or changing, and a damaged List item, make the whole result a fault.
A name that one read found stays for the life of the process, also when its note moves or changes.
"""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from errno import ELOOP, ENOENT, ENOTDIR
from pathlib import Path

from scripts.issue_score import vault
from scripts.lib import conf
from scripts.lib.file_stamps import FileStamp, stat_stamp
from scripts.lint import astra_sweep
from scripts.production import list_records, record_store, staff

DOCS = Path(__file__).resolve().parents[2] / "docs"
# Consume only the prefix. A suffix can start another name.
ASTRA = re.compile(astra_sweep.PREFIX + rb"(?=(" + astra_sweep.SUFFIX + rb"))|" + astra_sweep.STAMP, re.I)
LIST_FOLDER = "list"
# The archive holds old questions and investigations. A question waits in unallocated-list for its List number.
RECORD_FOLDERS = (LIST_FOLDER, "unallocated-list", "questions", "investigations", "proposals", "archive")
# The search starts at a hyphen, because few bytes of a picture are hyphens.
SESSION_ID = re.compile(rb"-(?<=[0-9a-fA-F]{8}-)[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
ID_START = 8
ID_LENGTH = 36
# A link can escape the slash. The slash of `<x id="<id>"/>` is markup.
SLASH_BEFORE = re.compile(rb"""(?:/|%2[Ff])["'*{\\]*(?:\{[^{}/\s]*)?\Z""")
SLASH_AFTER = re.compile(rb"""(?!\\?["']/>)(?:[^{}/\s]*\})?["'*}\\]*(?:/|%2[Ff])""")
# The most bytes between an id and its slash. A brace list can hold other ids.
REACH_BYTES = 256
TRANSCRIPT = b".jsonl"
BLOCK_BYTES = 4 << 20
# The next block starts with these last bytes, so a path across two blocks is whole.
OVERLAP_BYTES = 2 * REACH_BYTES + ID_LENGTH
# A program can replace or move a file during the read.
READS = 3


class Source(Enum):
    VAULT = "the notes and issues"
    LIST = "the records of the List"
    DOCS = "the repository documents"


class FileChanged(OSError):
    """A file changed during its read."""


@dataclass(frozen=True)
class References:
    """The file that names each folder, or the fault that keeps all of them."""

    files: dict[str, str] = field(default_factory=dict)
    fault: str = ""
    docs_fault: str = ""

    def keep_reason(self, session: str) -> str:
        if self.fault:
            return self.fault
        if self.docs_fault and astra_sweep.NAME.fullmatch(os.fsencode(session)):
            return self.docs_fault
        file = self.files.get(session)
        return f"a note names a path in this folder: {_shown(file)}" if file else ""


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


def _references() -> References:
    settings = conf.read_or_repository("issue_score")
    # An empty mount folder is not the vault.
    _ = vault.issue_directory(scoring_config=settings).stat()
    records = tuple(record_store.owner_state_paths(record_store.list_root(), *RECORD_FOLDERS, strict=True))
    if not any(folder.name == LIST_FOLDER for folder in records):
        raise FileNotFoundError(f"no List in {record_store.list_root()}")
    docs_fault = ""
    for root, source in ((vault.vault_root(settings), Source.VAULT), *((folder, Source.LIST) for folder in records),
                         (DOCS, Source.DOCS)):
        try:
            for path, stamp in _files(root.resolve(strict=True), source):
                last, names = read_files.get(path, (None, frozenset[str]()))
                if last != stamp:
                    read_files[path] = stamp, names | _file_sessions(Path(path), stamp, source)
        except (OSError, ValueError) as error:
            if source is not Source.DOCS:
                raise
            docs_fault = f"the repository documents cannot be read: {_shown(error)}"
    named: dict[str, str] = {}
    for path, (_, sessions) in read_files.items():
        for session in sessions:
            _ = named.setdefault(session, path)
    return References(named, docs_fault=docs_fault)


# Each file that this process read: its last stamp, and each folder name that a read found in it.
read_files: dict[str, tuple[FileStamp, frozenset[str]]] = {}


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


def _file_sessions(path: Path, stamp: FileStamp, source: Source) -> frozenset[str]:
    found: set[str] = set()
    with path.open("rb") as stream:
        text = b""
        while block := stream.read(BLOCK_BYTES):
            text = text[-OVERLAP_BYTES:] + block
            if source is not Source.DOCS:
                found |= named_sessions(text)
            for match in ASTRA.finditer(text.replace(rb"\_", b"_")):
                prefix = match.group().decode()
                found.add((prefix + match[1].decode()).lower() if match[1] else prefix.upper())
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
