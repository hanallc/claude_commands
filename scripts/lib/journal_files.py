"""Find the journal files that can hold new entries."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import subprocess

MACHINE_ID = Path("/etc/machine-id")
JOURNAL_ROOTS = (Path("/var/log/journal"), Path("/run/log/journal"))
JOURNAL_NAME = re.compile(r"(?P<owner>[^@]+?)(?P<archive>@.+)?\.journal~?")
# The clock can step back between an entry and the rotation of its file.
CLOCK_STEP_SECONDS = 60


@dataclass(frozen=True)
class JournalFile:
    """One journal file. A rotation changes the inode of an open file name."""

    path: Path
    inode: int
    open_for_entries: bool


def readable_files(owner: str = "*", *, since: float = 0) -> list[JournalFile]:
    """Name this machine's readable journal files that can hold an entry at or after since.

    An open file always counts, because journald writes through mmap and moves the file times later.
    A rotation renames the file after its last entry, and the rename sets the inode change time.
    An archived file with an older change time thus has no newer entry. The same rule holds for *.journal~.
    The owner is a pattern for the start of the file name, such as system or user-1000.
    journalctl fails on a named file it cannot read, but skips unreadable files it finds itself.
    """
    try:
        machine = MACHINE_ID.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    if not machine:
        return []
    files: list[JournalFile] = []
    for root in JOURNAL_ROOTS:
        for path in sorted((root / machine).glob("*.journal*")):
            name = JOURNAL_NAME.fullmatch(path.name)
            if name is None or not fnmatchcase(name["owner"], owner):
                continue
            try:
                status = path.stat()
            except OSError:
                continue
            open_for_entries = name["archive"] is None
            if (open_for_entries or status.st_ctime >= since - CLOCK_STEP_SECONDS) and os.access(path, os.R_OK):
                files.append(JournalFile(path, status.st_ino, open_for_entries))
    return files


def file_arguments(files: list[JournalFile]) -> list[str]:
    return [f"--file={file.path}" for file in files]


def read_since[Result](since: float, read: Callable[[list[str]], Result], *, owner: str = "*") -> Result:
    """Call read with the --file arguments for the entries at or after since.

    Call read with no file arguments when no file is found, a named file fails, or a rotation occurs during
    the read. journalctl then finds the files itself. A timeout does not start a second read.
    """
    files = readable_files(owner, since=since)
    if files:
        try:
            result = read(file_arguments(files))
        except (OSError, subprocess.CalledProcessError):
            pass
        else:
            if readable_files(owner, since=since) == files:
                return result
    return read([])
