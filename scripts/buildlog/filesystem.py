"""Read file allocation, filesystem capacity, and disk floors."""

from __future__ import annotations

import os
import socket
import stat
import sys
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from scripts.buildlog import cgroup_capture
from scripts.lib import conf
from scripts.lib.sizes import GIB, size_bytes

FLOOR_KEY = "sweep_free_floor_gib"
BUILD_FLOOR_KEY = "sweep_build_floor_gib"


@dataclass(frozen=True)
class FilesystemUsage:
    used: int
    free: int
    total: int | Literal["unavailable"] = "unavailable"
    device: str = "unavailable"
    device_name: str = "unavailable"


def filesystem_usage(path: str) -> FilesystemUsage:
    stat = os.statvfs(path)
    identity = os.stat(path).st_dev
    device = f"{os.major(identity)}:{os.minor(identity)}"
    return FilesystemUsage(
        used=(stat.f_blocks - stat.f_bfree) * stat.f_frsize,
        free=stat.f_bavail * stat.f_frsize,
        total=stat.f_blocks * stat.f_frsize,
        device=device,
        device_name=cgroup_capture.device_name(device),
    )


@dataclass(frozen=True)
class FilesystemFloor:
    device: int
    probe_path: str
    floor_bytes: int
    targets: tuple[str, ...]
    root_device: bool
    legacy_history_safe: bool = True

    @property
    def key(self) -> str:
        return f"{os.major(self.device)}-{os.minor(self.device)}"

    @property
    def record_stem(self) -> str:
        return "floor" if self.root_device else f"floor-{self.key}"


def floor_setting_key(keys: Collection[str], base: str, host: str) -> str:
    override_key = f"{base}.{conf.host_key_name(host)}"
    return override_key if override_key in keys else base


def floor_bytes(values: dict[str, str], host: str) -> tuple[int | None, str | None]:
    """Return the free-space floor and its key. Return no floor for a missing or invalid value."""
    key = floor_setting_key({key for key, value in values.items() if value}, FLOOR_KEY, host)
    if value := values.get(key):
        return size_bytes(value, GIB), key
    return None, None


class InvalidFloor(ValueError):
    """A configured disk floor that cannot be measured in GiB."""


def read_floor() -> int | None:
    config = str(conf.path("lint"))
    floor, key = floor_bytes(conf.read(Path(config)).values(), socket.gethostname())
    if floor is None and key is not None:
        raise InvalidFloor(f"{key} in {config} must be a non-negative number of GiB")
    return floor


def output_device(path: str) -> int:
    return os.stat(path).st_dev


def filesystem_floors(floor: int, targets: Sequence[str], *, lint_settings: conf.ConfigRead,
                      device_for: Callable[[str], int] = output_device) -> list[FilesystemFloor]:
    settings = lint_settings.settings
    live_keys = settings.keys() if isinstance(settings, dict) else ()
    build_key = floor_setting_key(live_keys, BUILD_FLOOR_KEY, socket.gethostname())
    fixed_floor = build_key in live_keys
    key = build_key if fixed_floor else "sweep_free_floor_percent"
    origin = lint_settings.origin(key, float)
    upper = sys.float_info.max / GIB if fixed_floor else 100
    if not isinstance(origin, conf.UsableLiveValue) or not 0 <= origin.value <= upper:
        requirement = "a live non-negative number of GiB" if fixed_floor else "a live number from 0 to 100"
        raise conf.Unusable(f"lint.conf: {key} must be {requirement}")
    home = os.path.expanduser("~")
    root_device = device_for(home)
    devices: dict[int, list[str]] = {root_device: []}
    probes = {root_device: home}
    for path in (*targets, *lint_settings.words("sweep_ci_targets")):
        path = os.path.realpath(os.path.expanduser(path))
        if not os.path.isdir(path):
            continue
        try:
            device = device_for(path)
        except FileNotFoundError:
            continue
        _ = devices.setdefault(device, [])
        _ = probes.setdefault(device, path)
        if path in targets:
            devices[device].append(path)
    floors: list[FilesystemFloor] = []
    for device, device_targets in devices.items():
        probe = probes[device]
        if device == root_device:
            threshold = floor
        elif fixed_floor:
            threshold = int(origin.value * GIB)
        else:
            usage = os.statvfs(probe)
            threshold = int(usage.f_blocks * usage.f_frsize * origin.value / 100)
        floors.append(FilesystemFloor(device, probe, threshold, tuple(device_targets), device == root_device,
                                      len(devices) == 1))
    return floors


InodeKey = tuple[int, int]


def ignore_error(_error: OSError) -> None:
    """Continue the walk without the entry that cannot be read."""


def folder_file_blocks(directory: str, excluded: Collection[str] = (),
                       on_error: Callable[[OSError], None] = ignore_error) -> Iterator[tuple[InodeKey, int]]:
    frontier = [directory]
    while frontier:
        try:
            with os.scandir(frontier.pop()) as entries:
                listed = list(entries)
        except OSError as error:
            on_error(error)
            continue
        for entry in listed:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as error:
                on_error(error)
                continue
            if stat.S_ISDIR(info.st_mode):
                if entry.path not in excluded:
                    frontier.append(entry.path)
            else:
                yield (info.st_dev, info.st_ino), info.st_blocks * 512


def directory_blocks(directory: str, seen: set[InodeKey] | None = None,
                     excluded: Collection[str] = (), on_error: Callable[[OSError], None] = ignore_error) -> int:
    """Count each file inode once across the measured directories. on_error gets each entry that cannot be read."""
    found: dict[InodeKey, int] = {}
    for key, size in folder_file_blocks(directory, excluded, on_error):
        _ = found.setdefault(key, size)
    if seen is None:
        return sum(found.values())
    total = sum(size for key, size in found.items() if key not in seen)
    seen.update(found)
    return total
