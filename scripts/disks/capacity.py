"""Publish drive capacity and cleanup floors."""
from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import NotRequired, TypedDict

from scripts.buildlog import filesystem
from scripts.lib import conf, file_lock
from scripts.lib.atomic_file import write_text_atomic

DATA_FILE = "disks.json"
LOCK_FILE = "disks.lock"


class Drive(TypedDict):
    mount: str
    total: NotRequired[int]
    used: NotRequired[int]
    free: NotRequired[int]
    floor: NotRequired[int | None]
    error: NotRequired[str]


def drive_floors(mounts: Sequence[str]) -> dict[int, int | None]:
    floor = filesystem.read_floor()
    floors = filesystem.filesystem_floors(floor or 0, mounts, lint_settings=conf.read("lint"))
    return {entry.device: None if entry.root_device and floor is None else entry.floor_bytes for entry in floors}


def measure_drive(mount: str, floors: dict[int, int | None]) -> Drive:
    drive: Drive = {"mount": mount}
    try:
        usage = filesystem.filesystem_usage(mount)
        device = os.stat(mount).st_dev
    except OSError as error:
        drive["error"] = f"cannot read the drive: {error}"
        return drive
    if isinstance(usage.total, int):
        drive["total"] = usage.total
    drive["used"], drive["free"] = usage.used, usage.free
    drive["floor"] = floors.get(device)
    return drive


def publish(settings: conf.ConfigRead, *, force: bool = False) -> bytes:
    """Refresh the capacity file when it is missing or old."""
    folder = Path(os.path.expanduser(settings.text("output_folder")))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / DATA_FILE
    with file_lock.exclusive(folder / LOCK_FILE):
        if not force:
            try:
                if time.time() - path.stat().st_mtime < settings.whole("cache_seconds"):
                    return path.read_bytes()
            except FileNotFoundError:
                pass
        mounts = settings.words("drives")
        try:
            floors = drive_floors(mounts)
        except (OSError, ValueError) as error:
            print(f"disks capacity: {error}", file=sys.stderr)
            floors = {}
        started = time.perf_counter()
        drives = [measure_drive(mount, floors) for mount in mounts]
        data = {"measured_at": time.time(), "render_seconds": time.perf_counter() - started, "drives": drives}
        body = json.dumps(data) + "\n"
        write_text_atomic(path, body, new_file_mode=0o644)
        return body.encode()
