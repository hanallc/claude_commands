"""The saved session rows of the status line: their file, their file stamps and their reuse check.

statusline.sh and the Codex footer server read the same file; assignment.py writes it (List 2924).
This module uses only the standard library, so the long-lived Codex footer server can hold it.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import cast
else:
    def cast(kind: object, value: object) -> object:
        return value

NO_READ_DEADLINE = 2**63 - 1
MISSING = "missing"
IMPLEMENTATION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assignment.py")


def state_directory() -> str:
    return os.environ.get("SHOWRUNNER_STATE_DIR") or os.path.expanduser("~/.local/state/showrunner")


def cache_path(session_id: str) -> str | None:
    """Give the saved rows file of a session ID that fits a file name."""
    safe_session = len(session_id) <= 128 and all(
        value.isascii() and (value.isalnum() or value in "-_") for value in session_id)
    # Save renders below counts to preserve the watched state directory's modification time.
    return os.path.join(state_directory(), "counts", "statusline-render-v2", f"s-{session_id}") if safe_session else None


def cache_file(session_id: str) -> Path | None:
    from pathlib import Path

    path = cache_path(session_id)
    return Path(path) if path else None


def stat_time(nanoseconds: int) -> str:
    """A stat time as statusline.sh reads it with stat --printf %y in UTC."""
    seconds, fraction = divmod(nanoseconds, 10**9)
    moment = datetime.fromtimestamp(seconds, timezone.utc)
    return f"{moment:%Y-%m-%d %H:%M:%S}.{fraction:09} +0000"


type Sources = tuple[tuple[str, tuple[int, int, int, int] | None], ...]


class SavedRows:
    def __init__(self, key: str, deadline: int, fields: dict[str, str], sources: Sources) -> None:
        self.key: str = key
        self.deadline: int = deadline
        self.fields: dict[str, str] = fields
        self.sources: Sources = sources


def _stamp_nanoseconds(text: str) -> int:
    seconds = datetime.fromisoformat(text[:19]).replace(tzinfo=timezone.utc).timestamp()
    if text[19] != "." or text[29:] != " +0000":
        raise ValueError(f"Unknown stamp time: {text}")
    return int(seconds) * 10**9 + int(text[20:29])


def _stamp(text: str) -> tuple[int, int, int, int] | None:
    if text == MISSING:
        return None
    device, inode, rest = text.split(":", 2)
    # Each time is 35 characters: "YYYY-MM-DD HH:MM:SS.nnnnnnnnn +0000".
    if len(rest) != 71 or rest[35] != ":":
        raise ValueError(f"Unknown stamp: {text}")
    return int(device), int(inode), _stamp_nanoseconds(rest[:35]), _stamp_nanoseconds(rest[36:])


def read_rows(file: str | os.PathLike[str]) -> SavedRows | None:
    """Parse a saved rows file with the rules of statusline.sh, or None when it is not whole."""
    try:
        with open(file, encoding="utf-8") as stream:
            key, deadline, size, fields, *rows = stream.read().split("\n")
        if rows[-1:] != [""] or not deadline.isdecimal() or not size.isdecimal():
            return None
        pairs = [row.split("\t") for row in rows[:-1]]
        if len(pairs) != int(size) or any(len(pair) != 2 or not pair[0].startswith("/") for pair in pairs):
            return None
        sources = tuple((path, _stamp(stamp)) for path, stamp in pairs)
        decoded = cast(object, json.loads(fields))
    except (OSError, UnicodeError, ValueError, IndexError):
        return None
    if not int(deadline) < NO_READ_DEADLINE or not isinstance(decoded, dict):
        return None
    values = cast(dict[str, object], decoded)
    if not all(isinstance(value, str) for value in values.values()):
        return None
    if not any(path == IMPLEMENTATION and stamp is not None for path, stamp in sources):
        return None
    return SavedRows(key, int(deadline), {name: cast(str, value) for name, value in values.items()}, sources)


def _holds(path: str, stamp: tuple[int, int, int, int] | None) -> bool:
    if stamp is None:
        try:
            _ = os.lstat(path)
        except FileNotFoundError:
            return True
        return False
    try:
        stat = os.stat(path)
    except OSError:
        return False
    return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns) == stamp


PARSED_ROWS: dict[str | os.PathLike[str], tuple[tuple[int, int, int, int], SavedRows | None]] = {}


def clear_rows() -> None:
    PARSED_ROWS.clear()


def fresh_rows(file: str | os.PathLike[str]) -> SavedRows | None:
    """The saved rows when each watched file keeps its stamp and the deadline holds.

    A file that keeps its own stamp is parsed once.
    """
    try:
        stat = os.stat(file)
    except OSError:
        return None
    own = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    known = PARSED_ROWS.get(file)
    if known is None or known[0] != own:
        known = own, read_rows(file)
        PARSED_ROWS.clear()
        PARSED_ROWS[file] = known
    rows = known[1]
    if rows is None or not time.time() < rows.deadline:
        return None
    return rows if all(_holds(path, stamp) for path, stamp in rows.sources) else None
