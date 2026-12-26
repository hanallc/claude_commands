"""Keep one row for each file of a folder in one saved file.

A program that starts again reads the saved file, and then only the files whose stamp changed.
The files are the source of each row, so the saved file can always be made again.
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, cast

from scripts.lib.atomic_file import write_rebuildable_locked_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.file_stamps import FileStamp, file_stamp, read_stamp


class StampedRow(NamedTuple):
    """The JSON value that a caller made from one revision of a file."""

    stamp: FileStamp
    value: object


# The rows of one folder by file name.
FolderRows = Mapping[str, StampedRow]
# The JSON values that must be equal before a saved row can be used, such as a version.
RowsHead = Mapping[str, object]


class FolderLoad:
    """Share one saved revision across a sequence of folder reads under the caller's lock."""

    def __init__(self) -> None:
        self._revision: tuple[Path, FileStamp, RowsHead] | None = None
        self._folders: dict[str, object] = {}

    def read(self, path: Path, head: RowsHead, folder: Path) -> FolderRows:
        try:
            revision = path, file_stamp(path), head
            if revision != self._revision:
                self._folders = _parse_folders(path.read_text(encoding="utf-8"), head)
                self._revision = revision
        except (OSError, ValueError, RecursionError):
            return {}
        return _rows(self._folders.get(str(folder)))


def read_folder(path: Path, head: RowsHead, folder: Path) -> FolderRows:
    """Give the saved rows of one folder. A missing, damaged or old file gives no rows."""
    return _rows(_folders(_text(path), head).get(str(folder)))


def save(path: Path, head: RowsHead, folders: Mapping[Path, FolderRows]) -> None:
    """Save the rows of these folders. Keep the saved rows of each other folder that exists.

    The file stays as it is when its rows are the same, or when a different process writes it now.
    """
    if not folders:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(path.with_name(f"{path.name}.lock"), wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        saved = _text(path)
        # os.path.isdir refuses a damaged path without an error. Path.is_dir can raise.
        rows = {folder: _rows(entries) for folder, entries in _folders(saved, head).items() if os.path.isdir(folder)}
        rows.update((str(folder), entries) for folder, entries in folders.items())
        text = json.dumps({"head": head, "folders": {folder: dict(sorted(entries.items()))
                                                     for folder, entries in sorted(rows.items())}},
                          separators=(",", ":")) + "\n"
        if text != saved:
            write_rebuildable_locked_atomic(path, text, mode=0o600)


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _folders(text: str, head: RowsHead) -> dict[str, object]:
    try:
        return _parse_folders(text, head)
    except (ValueError, RecursionError):
        return {}


def _parse_folders(text: str, head: RowsHead) -> dict[str, object]:
    """A different head gives no rows. A failed parse raises so the next folder can retry."""
    value = cast(object, json.loads(text))
    saved = cast(dict[str, object], value) if isinstance(value, dict) else {}
    folders = saved.get("folders")
    return cast(dict[str, object], folders) if saved.get("head") == head and isinstance(folders, dict) else {}


def _rows(entries: object) -> FolderRows:
    """Leave out a row of a different form. Its file is then read again."""
    rows: dict[str, StampedRow] = {}
    for name, entry in cast(dict[str, object], entries).items() if isinstance(entries, dict) else ():
        try:
            stamp, value = cast(tuple[object, object], entry)
            rows[name] = StampedRow(read_stamp(stamp), value)
        except (TypeError, ValueError):
            continue
    return rows
