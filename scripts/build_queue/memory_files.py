"""The Builds page's files: its source, its published folder and its data file. The Disks page reads them too.

Each run with a program memory trace has its chart in its own file in the chart folder.
The feed calculates the data file only while a browser reads it. Each read marks the folder.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from scripts.lib import conf
from scripts.lib.release_waiter import local_release_waiter

PAGE_NAME = "memory_live.html"
DATA_NAME = "memory.json"
VIEWED_NAME = "viewed"
CHART_FOLDER = "program_memory"
PAGE_SOURCE = Path(__file__).with_name(PAGE_NAME)


def configured_output_folder(settings: conf.ConfigRead) -> Path:
    """Expand the configured page folder."""
    return Path(os.path.expandvars(settings.text("output_folder"))).expanduser()


def _changed_at(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def page_age_limit() -> float:
    """The age at which the Builds page shows Late. A mark or a reading older than this does not belong to an open page."""
    return conf.read_or_repository("console").number("status.builds.age_limit_seconds")


def viewer_present(folder: Path) -> bool:
    """Tell if a browser read the data within the age limit of the page."""
    return time.time() - _changed_at(folder / VIEWED_NAME) < page_age_limit()


def _write_mark(viewed: Path) -> None:
    """Give the mark the present time and write it, so the feed sees a file event."""
    viewed.touch(mode=0o600)
    _ = viewed.write_text("")


def mark_view(folder: Path, interval_seconds: float) -> None:
    """Mark a browser read. The first read after a pause waits for a new reading, so it shows no old numbers."""
    data, viewed, limit = folder / DATA_NAME, folder / VIEWED_NAME, page_age_limit()
    before = _changed_at(data)
    # A second page can open while the first one waits, so the age of the data counts too.
    if viewer_present(folder) and time.time() - before < limit:
        _write_mark(viewed)
        return
    with local_release_waiter(folder, folder) as changes:
        changes.arm()
        _write_mark(viewed)
        deadline = time.monotonic() + limit
        while _changed_at(data) == before and (remaining := deadline - time.monotonic()) > 0:
            changes.wait(min(interval_seconds, remaining))
