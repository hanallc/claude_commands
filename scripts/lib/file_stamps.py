"""Name one revision of a file."""
from __future__ import annotations

import os
from pathlib import Path
from typing import cast

FileStamp = tuple[int, int, int, int, int, int]
MISSING_STAMP: FileStamp = (0, 0, 0, 0, 0, 0)


def file_stamp(path: Path) -> FileStamp:
    """Stamp a file without its access time."""
    try:
        status = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return MISSING_STAMP
    return stat_stamp(status)


def stat_stamp(status: os.stat_result) -> FileStamp:
    """Give the same revision for a path and its open file."""
    return (status.st_mode, status.st_dev, status.st_ino, status.st_size,
            status.st_mtime_ns, status.st_ctime_ns)


def read_stamp(value: object) -> FileStamp:
    """Read a stamp from decoded JSON. A value of a different form raises ValueError."""
    entries = cast(list[object], value) if isinstance(value, list) else []
    numbers = [number for number in entries if type(number) is int]
    if len(numbers) != 6 or len(entries) != 6:
        raise ValueError("a file stamp must hold six numbers")
    return numbers[0], numbers[1], numbers[2], numbers[3], numbers[4], numbers[5]
