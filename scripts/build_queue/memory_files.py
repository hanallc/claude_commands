"""The Builds page's files: its source, its published folder and its data file. The Disks page reads them too.

The feed calculates the data file only while a browser reads it. Each read marks the folder.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from scripts.lib import conf

PAGE_NAME = "memory_live.html"
DATA_NAME = "memory.json"
VIEWED_NAME = ".viewed"
PAGE_SOURCE = Path(__file__).with_name(PAGE_NAME)
# An open page reads the data once in each feed interval, so this many missed reads mean that no page is open.
MISSED_READS = 4
FIRST_READING_SECONDS = 5.0
FIRST_READING_POLL_SECONDS = 0.1


def configured_output_folder(settings: conf.ConfigRead) -> Path:
    """Expand the configured page folder."""
    return Path(os.path.expandvars(settings.text("output_folder"))).expanduser()


def _changed_at(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def viewer_present(folder: Path, interval_seconds: float) -> bool:
    """Tell if a browser read the data within the last feed intervals."""
    return time.time() - _changed_at(folder / VIEWED_NAME) < MISSED_READS * interval_seconds


def mark_view(folder: Path, interval_seconds: float) -> None:
    """Mark a browser read. The first read after a pause waits for a new reading, so it shows no old numbers."""
    data = folder / DATA_NAME
    before = _changed_at(data)
    paused = not viewer_present(folder, interval_seconds)
    (folder / VIEWED_NAME).touch(mode=0o600)
    # A second page can open while the first one waits.
    if not paused and time.time() - before < MISSED_READS * interval_seconds:
        return
    deadline = time.monotonic() + FIRST_READING_SECONDS
    while _changed_at(data) == before and time.monotonic() < deadline:
        time.sleep(FIRST_READING_POLL_SECONDS)
