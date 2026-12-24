"""Tell which month files on a peer need only their new rows.

A peer runs this file to print the end of each copy that it holds. The sender compares that end with its own file.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.buildlog import index, store

MONTH_FILE = re.compile(r"(?:samples-)?\d{4}-\d{2}\.jsonl")
REPLY_PREFIX = "copied-end "


@dataclass(frozen=True)
class CopiedEnd:
    """The size of a copy that ends with a whole row, and the bytes at its two ends."""
    size: int
    marks: str


def month_files(root: Path, folders: Iterable[str]) -> dict[str, int]:
    """Map each month file, relative to the root, to its inode. A rewritten file gets a new inode."""
    found: dict[str, int] = {}
    for folder in folders:
        directory = root / folder
        if directory.is_dir():
            with os.scandir(directory) as entries:
                found.update({f"{folder}/{entry.name}": entry.inode() for entry in entries
                              if MONTH_FILE.fullmatch(entry.name)})
    return dict(sorted(found.items()))


def copied_ends(root: Path, names: Iterable[str]) -> dict[str, CopiedEnd]:
    """Read the end of each copy. A missing copy, an empty copy and a copy that ends inside a row have no end."""
    ends: dict[str, CopiedEnd] = {}
    for name in names:
        try:
            with (root / name).open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if not size:
                    continue
                _ = handle.seek(size - 1)
                if handle.read(1) == b"\n":
                    ends[name] = CopiedEnd(size, index.marks(handle, size))
        except OSError:
            continue
    return ends


def read_reply(output: str) -> dict[str, CopiedEnd]:
    """Read the ends that a peer printed. An unreadable line gives no end, so that file gets a full copy."""
    ends: dict[str, CopiedEnd] = {}
    for line in output.splitlines():
        if not line.startswith(REPLY_PREFIX):
            continue
        try:
            fields = cast(object, json.loads(line.removeprefix(REPLY_PREFIX)))
        except ValueError:
            continue
        match fields:
            case [str(name), int(size), str(marks)]:
                ends[name] = CopiedEnd(size, marks)
            case _:
                continue
    return ends


def grown_files(root: Path, sent: Mapping[str, int], ends: Mapping[str, CopiedEnd]) -> list[str]:
    """Name each file that the peer holds unchanged up to its end, with new rows after that end.

    `sent` holds the inode of each file at the last complete exchange.
    """
    grown: list[str] = []
    for name, end in ends.items():
        if name not in sent:
            continue
        try:
            with (root / name).open("rb") as handle:
                found = os.fstat(handle.fileno())
                if found.st_ino == sent[name] and end.size < found.st_size and index.marks(handle, end.size) == end.marks:
                    grown.append(name)
        except OSError:
            continue
    return grown


def main(names: Sequence[str]) -> int:
    for name, end in copied_ends(store.root(), names).items():
        print(REPLY_PREFIX + json.dumps([name, end.size, end.marks]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
