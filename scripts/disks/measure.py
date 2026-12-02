"""Measure each configured drive into the Disks page data file.

One measure at a time: a second call while a measure runs exits at once.
With a cargo-tonnage size file, the folder sizes come from that file, and the measure reads no drive.
Without one, each drive's du walk runs at the lowest CPU priority under a memory cap.
du holds only the folders on its current path, so its memory does not grow with the number of files.
The drives run at the same time.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePath
from typing import NotRequired, TypedDict, cast

from scripts.buildlog import disk, filesystem
from scripts.disks import disks_page
from scripts.disks.disks_page import DATA_FILE, LOCK_FILE
from scripts.lib import conf, file_lock, process_stop
from scripts.lib.atomic_file import write_text_atomic

LOCK_BUSY_EXIT = 3
TONNAGE_VERSION = 1
# cargo-tonnage states a drive as ready, walking or error. A walking drive has the sizes so far.
READY, WALKING, WALK_ERROR = "ready", "walking", "error"
MOUNT_TABLE = Path("/proc/self/mountinfo")
# The mount table writes a space, a tab, a newline and a backslash in a path as an octal escape.
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


class Folder(TypedDict):
    name: str
    size: int
    other: int
    children: list[Folder]


class Drive(TypedDict):
    mount: str
    total: NotRequired[int]
    used: NotRequired[int]
    free: NotRequired[int]
    floor: NotRequired[int | None]
    tree: NotRequired[Folder]
    error: NotRequired[str]
    # From cargo-tonnage only: ready or walking, and when the last whole walk ended (None before the first).
    sizes: NotRequired[str]
    walked_at: NotRequired[float | None]


class DisksData(TypedDict):
    generation: NotRequired[int]
    measured_at: float
    render_seconds: float
    keep_bytes: int
    drives: list[Drive]
    # From cargo-tonnage only: when it last wrote its size file, when Measure now asked for a walk that has not
    # shown yet, and why the ask failed.
    sizes_at: NotRequired[float]
    rewalk_at: NotRequired[float]
    rewalk_error: NotRequired[str]


@dataclass(frozen=True)
class WalkedDrive:
    """One drive of the cargo-tonnage size file."""

    state: str
    walked_at: float | None
    error: str | None
    folders: dict[str, int]


@dataclass(frozen=True)
class TonnageSizes:
    """The cargo-tonnage size file: when it was written, its least folder size, and each drive by mount."""

    updated_at: float
    keep_bytes: int
    drives: dict[str, WalkedDrive]


@dataclass(frozen=True)
class SizesFault:
    """Why the measure has no folder sizes from cargo-tonnage."""

    reason: str


@dataclass(frozen=True)
class Mount:
    """One line of the mount table: the file system, its folder that the mount shows, and where it shows."""

    device: str
    root: PurePath
    point: PurePath


def read_mounts(table: Path = MOUNT_TABLE) -> tuple[Mount, ...]:
    """Read the mounts in mount order from the Linux table or a supplied file."""
    if sys.platform != "linux" and table == MOUNT_TABLE:
        return ()
    try:
        lines = table.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()

    def path(text: str) -> PurePath:
        return PurePath(MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), text))

    return tuple(Mount(fields[2], path(fields[3]), path(fields[4])) for fields in map(str.split, lines) if len(fields) > 4)


def drive_path(path: PurePath, mounts: Sequence[Mount]) -> PurePath:
    """Where the measure finds a path. A path under a mount of a subfolder, such as /session on natedev,
    is measured under the mount of its whole file system, such as /home/natepiano/session."""
    # The last mount at a point covers the earlier ones.
    holding = max(((len(mount.point.parts), index, mount) for index, mount in enumerate(mounts)
                   if mount.point == path or mount.point in path.parents), default=None)
    if holding is None or holding[2].root == PurePath("/"):
        return path
    mount = holding[2]
    whole = next((other for other in mounts if other.device == mount.device and other.root == PurePath("/")), None)
    return whole.point / mount.root.relative_to("/") / path.relative_to(mount.point) if whole else path


def tree_size(data: DisksData | None, path: PurePath) -> int | None:
    """A path's measured size: 0 when its drive lists no such folder, None when no measured drive holds it."""
    drives = sorted(data["drives"] if data else [], key=lambda drive: len(drive["mount"]), reverse=True)
    for drive in drives:
        mount = PurePath(drive["mount"])
        if path != mount and mount not in path.parents:
            continue
        node: Folder | None = drive.get("tree")
        if node is None:
            return None
        parts = path.relative_to(mount).parts
        while parts:
            # A chain of single children is one node, such as "home/natepiano".
            match = next((child for child in node["children"]
                          if PurePath(child["name"]).parts[:len(parts)] == parts[:len(PurePath(child["name"]).parts)]), None)
            if match is None:
                return 0
            node, parts = match, parts[len(PurePath(match["name"]).parts):]
        return node["size"]
    return None


def read_data() -> DisksData | None:
    """The last measure, or None before the first measure."""
    try:
        return cast(DisksData, json.loads((disks_page.output_folder() / DATA_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class MeasureSettings:
    drives: tuple[str, ...]
    keep_bytes: int
    memory_max: str
    timeout_seconds: int
    output_folder: Path
    max_depth: int
    max_lines: int
    # The cargo-tonnage size file, or None for a du walk.
    tonnage_file: Path | None
    cache_seconds: int


def read_settings() -> MeasureSettings:
    settings = conf.read("disks")
    tonnage_file = settings.value("tonnage_file", str, allow_blank=True)
    return MeasureSettings(settings.words("drives"), settings.whole("measure.keep_bytes"),
                           settings.text("measure.memory_max"), settings.whole("measure.timeout_seconds"),
                           Path(os.path.expanduser(settings.text("output_folder"))),
                           settings.whole("measure.max_depth"), settings.whole("measure.max_lines"),
                           Path(tonnage_file) if tonnage_file else None, settings.whole("cache_seconds"))


def read_tonnage(path: Path) -> TonnageSizes | SizesFault:
    """Read the cargo-tonnage size file. It is in memory, so no file means that the service did not start since boot."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return SizesFault(f"cargo-tonnage has not written {path} since the last boot")
    except OSError as error:
        return SizesFault(f"cannot read {path}: {error.strerror or error}")
    try:
        return parse_tonnage(cast(object, json.loads(text)))
    except ValueError as error:
        return SizesFault(f"{path} is not a cargo-tonnage size file: {error}")


def parse_tonnage(raw: object) -> TonnageSizes:
    """Check each field of the size file; a wrong field raises ValueError with its name."""
    record = _mapping(raw, "the file")
    if record.get("version") != TONNAGE_VERSION:
        raise ValueError(f"version {record.get('version')!r}, not {TONNAGE_VERSION}")
    drives: dict[str, WalkedDrive] = {}
    for entry in _sequence(record.get("drives"), "drives"):
        drive = _mapping(entry, "a drive")
        state = drive.get("state")
        if state not in (READY, WALKING, WALK_ERROR):
            raise ValueError(f"state {state!r}")
        error = drive.get("error")
        if error is not None and not isinstance(error, str):
            raise ValueError("error is not text")
        walked_at = drive.get("walked_at")
        folders = {os.path.normpath(_text(path, "a folder")): _whole(size, "a folder size")
                   for path, size in _mapping(drive.get("folders"), "folders").items()}
        drives[os.path.normpath(_text(drive.get("mount"), "mount"))] = WalkedDrive(
            state, None if walked_at is None else _number(walked_at, "walked_at"), error, folders)
    return TonnageSizes(_number(record.get("updated_at"), "updated_at"), _whole(record.get("keep_bytes"), "keep_bytes"),
                        drives)


def _mapping(value: object, name: str) -> dict[object, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} is not an object")
    return cast(dict[object, object], value)


def _sequence(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{name} is not a list")
    return cast(list[object], value)


def _text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} is not text")
    return value


def _whole(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} is not a whole number")
    return value


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} is not a number")
    return float(value)


def request_rewalk(timeout_seconds: int) -> str | None:
    """Ask cargo-tonnage to walk its drives again. None when it accepts; otherwise the reason."""
    try:
        result = subprocess.run(["cargo-tonnage", "rewalk"], capture_output=True, text=True, timeout=timeout_seconds,
                                check=False)
    except subprocess.TimeoutExpired:
        return f"cargo-tonnage rewalk gave no answer in {timeout_seconds} seconds"
    except OSError as error:
        return f"cargo-tonnage rewalk did not start: {error}"
    if result.returncode == 0:
        return None
    return (result.stderr.strip().splitlines() or [f"cargo-tonnage rewalk exited {result.returncode}"])[-1]


def rewalk_pending(rewalk_at: float, drives: Sequence[Drive], now: float, cache_seconds: int) -> bool:
    """Whether the walk that Measure now asked for has not shown yet: a ready drive's last walk ended before the ask.
    A walking drive shows by its own state. The wait ends after cache_seconds."""
    if now - rewalk_at >= cache_seconds:
        return False
    return any(drive.get("sizes") == READY and (drive.get("walked_at") or 0.0) < rewalk_at for drive in drives)


Runner = Callable[[Sequence[str], int], subprocess.CompletedProcess[str]]


def run_command(argv: Sequence[str], timeout_seconds: int) -> subprocess.CompletedProcess[str]:
    if shutil.which("du") is None:
        raise FileNotFoundError("du is not on PATH")
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout_seconds, check=False)


# du exits 1 when it cannot read some folders; it still prints the sizes of all that it read.
UNREADABLE_FOLDERS_EXIT = 1


def walk_command(mount: str, settings: MeasureSettings) -> list[str]:
    """Walk one filesystem with du under a memory cap at the lowest CPU priority.

    du lists each folder of at least keep_bytes, in bytes of disk use, one entry per NUL.
    """
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect",
            *process_stop.scope_slice_args(), "-p", f"MemoryMax={settings.memory_max}", "--",
            "nice", "-n", "19", "du", "-x", "-B1", "-t", str(settings.keep_bytes),
            "-d", str(settings.max_depth), "-0", mount]


def parse_du(output: str, max_lines: int) -> dict[str, int]:
    """Read the du entries, "<bytes>\t<path>", and keep the max_lines largest folders."""
    sizes: dict[str, int] = {}
    for entry in output.split("\0"):
        if entry:
            size, path = entry.split("\t", 1)
            sizes[os.path.normpath(path)] = int(size)
    return dict(sorted(sizes.items(), key=lambda item: -item[1])[:max_lines])


def folder_tree(mount: str, sizes: dict[str, int], keep_bytes: int) -> Folder:
    """Build the folder tree: each folder's parent is its nearest listed ancestor.

    `other` is the folder's size less its listed children: its own files and its folders below the limit.
    """
    root_path = os.path.normpath(mount)
    nodes: dict[str, Folder] = {root_path: {"name": root_path, "size": sizes.get(root_path, 0), "other": 0,
                                            "children": []}}
    for path in sorted((path for path in sizes if path != root_path), key=lambda path: path.count(os.sep)):
        parent = os.path.dirname(path)
        while parent not in nodes and parent != os.path.dirname(parent):
            parent = os.path.dirname(parent)
        if parent not in nodes:
            continue
        node: Folder = {"name": os.path.relpath(path, parent), "size": sizes[path], "other": 0, "children": []}
        nodes[parent]["children"].append(node)
        nodes[path] = node
    root = nodes[root_path]
    if root_path not in sizes:
        root["size"] = sum(child["size"] for child in root["children"])
    finish(root)
    for child in root["children"]:
        collapse(child, keep_bytes)
    return root


def finish(node: Folder) -> None:
    node["children"].sort(key=lambda child: (-child["size"], child["name"]))
    for child in node["children"]:
        finish(child)
    node["other"] = max(0, node["size"] - sum(child["size"] for child in node["children"]))


def collapse(node: Folder, keep_bytes: int) -> None:
    """Join a folder with its only child when the folder's own files are below the limit, as home/natepiano."""
    while len(node["children"]) == 1 and node["other"] < keep_bytes:
        child = node["children"][0]
        node["name"] = f"{node['name']}/{child['name']}"
        node["other"] += child["other"]
        node["children"] = child["children"]
    for child in node["children"]:
        collapse(child, keep_bytes)


def drive_floors(mounts: Sequence[str]) -> dict[int, int | None]:
    """The sweep's free-space floor of each drive's filesystem, by device."""
    from scripts.lint import sweep

    floor = disk.read_floor()
    floors = sweep.filesystem_floors(floor or 0, mounts, lint_settings=conf.read("lint"))
    return {entry.device: None if entry.root_device and floor is None else entry.floor_bytes for entry in floors}


def tonnage_drive(drive: Drive, sizes: TonnageSizes | SizesFault) -> Drive:
    """Add a drive's folder tree from the cargo-tonnage size file, or the reason that it has none."""
    if isinstance(sizes, SizesFault):
        drive["error"] = sizes.reason
        return drive
    walked = sizes.drives.get(os.path.normpath(drive["mount"]))
    if walked is None:
        drive["error"] = "cargo-tonnage does not measure this drive"
    elif walked.state == WALK_ERROR:
        drive["error"] = f"cargo-tonnage could not walk this drive: {walked.error or 'no reason given'}"
    else:
        drive["tree"] = folder_tree(drive["mount"], walked.folders, sizes.keep_bytes)
        drive["sizes"], drive["walked_at"] = walked.state, walked.walked_at
    return drive


def measure_drive(mount: str, settings: MeasureSettings, floors: dict[int, int | None], runner: Runner,
                  tonnage: TonnageSizes | SizesFault | None = None) -> Drive:
    """Measure one drive: its capacity and floor, then its folder sizes from cargo-tonnage or a du walk."""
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
    if tonnage is not None:
        return tonnage_drive(drive, tonnage)
    try:
        result = runner(walk_command(mount, settings), settings.timeout_seconds)
    except subprocess.TimeoutExpired:
        drive["error"] = f"the measure stopped after {settings.timeout_seconds} seconds"
        return drive
    except OSError as error:
        drive["error"] = f"the measure did not start: {error}"
        return drive
    if result.returncode not in (0, UNREADABLE_FOLDERS_EXIT) or not result.stdout.strip("\0\n"):
        last = (result.stderr.strip().splitlines() or ["no output"])[-1]
        drive["error"] = f"du exited {result.returncode}: {last}"
        return drive
    sizes = parse_du(result.stdout, settings.max_lines)
    drive["tree"] = folder_tree(mount, sizes, settings.keep_bytes)
    return drive


@dataclass(frozen=True)
class MeasureReservation:
    generation: int
    lock: file_lock.ExclusiveLock


class TimerMeasure(Enum):
    REQUEST = "request"


def measure(settings: MeasureSettings, runner: Runner = run_command,
            floors: Callable[[Sequence[str]], dict[int, int | None]] = drive_floors,
            *, reservation: MeasureReservation | TimerMeasure = TimerMeasure.REQUEST, rewalk: bool = False,
            ask_rewalk: Callable[[int], str | None] = request_rewalk) -> int:
    """Measure the drives and publish the data file. Rewalk first asks cargo-tonnage for a new walk."""
    settings.output_folder.mkdir(parents=True, exist_ok=True)
    active = settings.output_folder / disks_page.ACTIVE_FILE
    coordination = settings.output_folder / disks_page.COORD_FILE
    if isinstance(reservation, TimerMeasure):
        with file_lock.exclusive(coordination):
            lock = file_lock.take_exclusive(settings.output_folder / LOCK_FILE)
            if lock is file_lock.LockResult.BUSY:
                print("a measure is already running")
                return LOCK_BUSY_EXIT
            try:
                generation = disks_page.published_generation(settings.output_folder) + 1
                write_text_atomic(active, str(generation) + "\n", new_file_mode=0o644)
            except BaseException:
                lock.release()
                raise
            reservation = MeasureReservation(generation, lock)
    data: DisksData = {"generation": reservation.generation, "measured_at": 0.0, "render_seconds": 0.0,
                       "keep_bytes": settings.keep_bytes, "drives": []}
    complete = False
    try:
        started = time.perf_counter()
        sizes: TonnageSizes | SizesFault | None = None
        rewalk_at: float | None = None
        if settings.tonnage_file is not None:
            rewalk_at = carried_rewalk(settings.output_folder)
            if rewalk:
                asked = time.time()
                if (refused := ask_rewalk(settings.timeout_seconds)) is None:
                    rewalk_at = asked
                else:
                    data["rewalk_error"] = refused
            sizes = read_tonnage(settings.tonnage_file)
            if isinstance(sizes, TonnageSizes):
                data["keep_bytes"], data["sizes_at"] = sizes.keep_bytes, sizes.updated_at
        found = floors(settings.drives)
        with ThreadPoolExecutor(max_workers=len(settings.drives)) as pool:
            drives = [pool.submit(measure_drive, mount, settings, found, runner, sizes) for mount in settings.drives]
            data["drives"] = [drive.result() for drive in drives]
        if rewalk_at is not None and rewalk_pending(rewalk_at, data["drives"], time.time(), settings.cache_seconds):
            data["rewalk_at"] = rewalk_at
        data["render_seconds"] = time.perf_counter() - started
        complete = True
    finally:
        with file_lock.exclusive(coordination):
            try:
                if complete:
                    data["measured_at"] = time.time()
                    write_text_atomic(settings.output_folder / DATA_FILE, json.dumps(data) + "\n", new_file_mode=0o644)
            finally:
                try:
                    active.unlink(missing_ok=True)
                finally:
                    reservation.lock.release()
    print(f"measured {len(settings.drives)} drives on {socket.gethostname()}")
    return 0


def carried_rewalk(folder: Path) -> float | None:
    """The last measure's open rewalk ask, which this measure keeps until the walk shows."""
    try:
        data = cast(object, json.loads((folder / DATA_FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    value = cast(dict[str, object], data).get("rewalk_at") if isinstance(data, dict) else None
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--generation", type=int, default=0)
    _ = parser.add_argument("--lock-fd", type=int, default=-1)
    _ = parser.add_argument("--rewalk", action="store_true", help="ask cargo-tonnage for a new walk first")
    args = parser.parse_args(argv, namespace=MeasureArguments())
    if args.generation == 0 and args.lock_fd == -1:
        return measure(read_settings(), rewalk=args.rewalk)
    if args.generation <= 0 or args.lock_fd < 0:
        parser.error("--generation and --lock-fd must specify one reservation")
    return measure(read_settings(), reservation=MeasureReservation(args.generation, file_lock.ExclusiveLock(args.lock_fd)),
                   rewalk=args.rewalk)


class MeasureArguments(argparse.Namespace):
    generation: int = 0
    lock_fd: int = -1
    rewalk: bool = False


if __name__ == "__main__":
    raise SystemExit(main())
