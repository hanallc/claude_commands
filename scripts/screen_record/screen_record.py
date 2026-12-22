#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Record a short MP4 of one X11 window selected by title."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import IO, NamedTuple

from scripts.lib import conf
from scripts.lib.sizes import GIB


GROUP_WIDTH = 32
# Convert each FFmpeg area average to a count, including a fully dark group.
LOST_COUNTS = bytes(round(value * GROUP_WIDTH / 255) for value in range(256))
FPS = 60
MAX_SECONDS = 60
MAX_AGE_SECONDS = 604_800
WINDOW_IDS: re.Pattern[str] = re.compile(r"0x[0-9a-fA-F]+")
WINDOW_NAME = re.compile(r'WM_NAME\((?:STRING|UTF8_STRING)\)\s*=\s*"((?:\\.|[^"\\])*)"')
TREE_WINDOW = re.compile(r'^\s*(0x[0-9a-fA-F]+)\s+"(.*)": \(', re.MULTILINE)
CLIP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class ScreenRecordArguments(argparse.Namespace):
    """Requested window, duration, and clip label."""

    window: str | None = None
    seconds: str | None = None
    name: str = "clip"


class FoundWindow(NamedTuple):
    """The X11 window selected for recording and its displayed title."""

    window_id: str
    title: str


class WindowLookupFailure(Exception):
    """A window lookup that cannot select one window."""


def arguments() -> ScreenRecordArguments:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--window", default=None)
    _ = parser.add_argument("--seconds", default=None)
    _ = parser.add_argument("--name", default="clip")
    return parser.parse_args(namespace=ScreenRecordArguments())


def error(message: str, code: int) -> int:
    print(f"screen_record: {message}", file=sys.stderr)
    return code


def prune(directory: Path, max_directory_bytes: int) -> None:
    """Remove expired clips, then oldest clips until stored bytes fall below the limit."""
    now = time.time()
    candidates: list[tuple[Path, float, int]] = []
    for path in directory.glob("*.mp4"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            details = path.stat()
        except OSError as exc:
            print(f"screen_record: cannot inspect {path}: {exc}", file=sys.stderr)
            continue
        candidates.append((path, details.st_mtime, details.st_size))

    deleted_bytes = 0
    expired_count = 0
    size_count = 0
    remaining: list[tuple[Path, float, int]] = []

    def remove(path: Path, size: int) -> bool:
        nonlocal deleted_bytes
        try:
            path.unlink()
        except OSError as exc:
            print(f"screen_record: cannot delete {path}: {exc}", file=sys.stderr)
            return False
        deleted_bytes += size
        return True

    for path, modified, size in candidates:
        if now - modified > MAX_AGE_SECONDS and remove(path, size):
            expired_count += 1
        else:
            remaining.append((path, modified, size))

    remaining.sort(key=lambda clip: (clip[1], clip[0].name))
    total = sum(size for _, _, size in remaining)
    for path, _, size in remaining:
        if total < max_directory_bytes:
            break
        if remove(path, size):
            size_count += 1
            total -= size

    if expired_count or size_count:
        cap = (f"{max_directory_bytes // GIB} GiB" if max_directory_bytes % GIB == 0
               else f"{max_directory_bytes:,} bytes")
        print(
            f"screen_record: pruned {expired_count + size_count} clips "
            + f"({round(deleted_bytes / 1_000_000)} MB): "
            + f"{expired_count} older than 7 days, "
            + f"{size_count} to bring the directory under {cap}",
            file=sys.stderr,
        )


def window_title(window_id: str, deadline: float) -> str | None:
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            ["xprop", "-id", window_id, "WM_NAME"],
            capture_output=True,
            text=True,
            check=False,
            timeout=max(0.1, deadline - time.monotonic()),
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    match = WINDOW_NAME.search(result.stdout)
    if match is None:
        return None
    return re.sub(r'\\([\\"])', r"\1", match.group(1))


def find_window(substring: str) -> FoundWindow:
    deadline = time.monotonic() + 10
    seen: list[str] = []

    def no_match() -> WindowLookupFailure:
        titles = ", ".join(repr(title) for title in seen) if seen else "no windows"
        return WindowLookupFailure(
            f"screen_record: no window title contains {substring!r} after 10 s; titles seen: {titles}"
        )

    while True:
        if time.monotonic() >= deadline:
            raise no_match()
        try:
            result: subprocess.CompletedProcess[str] = subprocess.run(
                ["xprop", "-root", "_NET_CLIENT_LIST"],
                capture_output=True,
                text=True,
                check=False,
                timeout=max(0.1, deadline - time.monotonic()),
            )
        except subprocess.TimeoutExpired as exc:
            raise no_match() from exc
        if result.returncode != 0:
            if result.stderr:
                raise WindowLookupFailure(result.stderr.rstrip("\n"))
            raise WindowLookupFailure("screen_record: xprop -root failed")

        ids: list[str] = WINDOW_IDS.findall(result.stdout.split("#", 1)[1]) if "#" in result.stdout else []
        windows: dict[str, str] = {}
        if not ids:
            try:
                result = subprocess.run(
                    ["xwininfo", "-root", "-tree"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=max(0.1, deadline - time.monotonic()),
                )
            except FileNotFoundError as exc:
                raise WindowLookupFailure("screen_record: missing on PATH: xwininfo") from exc
            except subprocess.TimeoutExpired as exc:
                raise no_match() from exc
            if result.returncode != 0:
                raise WindowLookupFailure(result.stderr.rstrip("\n") or "screen_record: xwininfo -root -tree failed")
            windows = {
                match.group(1): match.group(2)
                for match in TREE_WINDOW.finditer(result.stdout)
            }
        matches: list[FoundWindow] = []
        for window_id in ids or windows:
            if time.monotonic() >= deadline:
                raise no_match()
            title = window_title(window_id, deadline) if ids else windows[window_id]
            if title is None:
                continue
            if title not in seen:
                seen.append(title)
            if substring in title:
                matches.append(FoundWindow(window_id, title))

        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            titles = ", ".join(repr(window.title) for window in matches)
            raise WindowLookupFailure(
                f"screen_record: {len(matches)} windows match {substring!r}: "
                + f"{titles}; pass a longer substring"
            )
        if time.monotonic() >= deadline:
            raise no_match()
        time.sleep(min(0.025, max(0, deadline - time.monotonic())))


def clip_path(directory: Path, label: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = f"{label}-{stamp}"
    path = directory / f"{base}.mp4"
    suffix = 2
    while True:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            path = directory / f"{base}-{suffix}.mp4"
            suffix += 1
            continue
        os.close(descriptor)
        return path


class ScanSettings(NamedTuple):
    dark_level: int
    min_drop: int
    min_lost_pixels: int

    @classmethod
    def from_config(cls, settings: conf.ConfigRead) -> ScanSettings:
        return cls(settings.whole("scan.dark_level"), settings.whole("scan.min_drop"),
                   settings.whole("scan.min_lost_pixels"))


def torn_frames(frames: Iterable[bytes], columns: int, min_lost_pixels: int) -> tuple[int, list[int]]:
    """Count masks and retain only the indices of frames with a band."""
    count = 0
    torn: list[int] = []
    for frame in frames:
        losses = frame.translate(LOST_COUNTS)
        if any(sum(losses[start:start + columns]) >= min_lost_pixels
               for start in range(0, len(losses), columns)):
            torn.append(count)
        count += 1
    return count, torn if count > 1 else []


def ffmpeg(limit: int, *options: str) -> list[str]:
    return ["timeout", "--kill-after=5", str(limit), "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-nostdin", "-y", *options]


class RepairFailure(Exception):
    """The scan or encode failed."""


def masks(stream: IO[bytes], header: bytes, size: int) -> Iterator[bytes]:
    while True:
        frame = stream.read(size)
        if len(frame) != size:
            raise RepairFailure("scan: incomplete mask data")
        yield frame
        next_header = stream.read(len(header))
        if not next_header:
            return
        if next_header != header:
            raise RepairFailure("scan: inconsistent mask header")


def scan(source: Path, seconds: int, settings: ScanSettings) -> tuple[int, list[int]]:
    # White stands in for a missing neighbor. The darker neighbor then determines the drop.
    # Use at least four groups for accurate area scaling.
    filters = (
        f"fps={FPS},format=gray,split=3[now][prev][next];"
        + "[prev]tpad=start=1:color=white[a];"
        + "[next]tpad=stop=1:color=white,trim=start_frame=1,setpts=PTS-STARTPTS[b];"
        + "[a][b]blend=all_mode=darken:shortest=1[min];"
        + f"[now][min]lut2=c0='255*lt(x,{settings.dark_level})*gte(y-x,{settings.min_drop})':shortest=1,"
        + f"pad='max(4,ceil(iw/{GROUP_WIDTH}))*{GROUP_WIDTH}':ih,scale=iw/{GROUP_WIDTH}:ih:flags=area"
    )
    command = ffmpeg(seconds + 15, "-i", str(source), "-vf", filters, "-fps_mode", "passthrough",
                     "-c:v", "pgm", "-f", "image2pipe", "-")
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=False) as process:
        stream: IO[bytes] | None = process.stdout
        if stream is None:
            raise RepairFailure("scan: no output stream")
        header = stream.readline() + stream.readline() + stream.readline()
        match = re.fullmatch(rb"P5\n([1-9][0-9]*) ([1-9][0-9]*)\n255\n", header)
        result = None
        if match:
            columns, rows = int(match[1]), int(match[2])
            result = torn_frames(masks(stream, header, columns * rows), columns, settings.min_lost_pixels)
    if process.returncode:
        raise RepairFailure(f"scan: ffmpeg exited {process.returncode}")
    if result is None:
        raise RepairFailure("scan: no mask data")
    return result


def encode(source: Path, path: Path, seconds: int, max_bytes: int, count: int, torn: list[int]) -> None:
    if len(torn) == count:
        raise RepairFailure("encode: no intact frame")
    # Give every frame its exact time before selection. Extend the last kept frame if necessary.
    # libx264 needs even dimensions for yuv420p, so the crop drops an odd last row or column.
    # zerolatency stops x264 from queueing frames for lookahead and frame threads (dozens on
    # a 32-thread machine); on a loaded machine encoding that queue outlasted the timeout.
    filters = [f"fps={FPS}", "crop=trunc(iw/2)*2:trunc(ih/2)*2"]
    if torn:
        reject = "+".join(f"eq(n,{index})" for index in torn)
        filters.extend([f"select='not({reject})'", f"fps={FPS}:start_time=0",
                        f"tpad=stop_mode=clone:stop={len(torn)}"])
    command = ffmpeg(2 * seconds + 15, "-i", str(source), "-fs", str(max_bytes), "-frames:v", str(count),
                     "-vf", ",".join(filters), "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
                     "-crf", "18", "-pix_fmt", "yuv420p", str(path))
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False)
    if result.returncode:
        raise RepairFailure(f"encode: ffmpeg exited {result.returncode}")


def record(window_id: str, title: str, seconds: int, display: str, path: Path, *,
           max_bytes: int, scan_settings: ScanSettings) -> int:
    duration = seconds + 15
    keep = False
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".capture-", suffix=".mkv") as capture:
            source = Path(capture.name)
            # draw_mouse 0: the desktop cursor is not part of the app, so it stays out of the clip.
            # x11grab reads the Xwayland window with no sync to the GPU copy, so a frame can hold
            # 8-row tiles that are not written yet; scan() finds them and encode() replaces them.
            command = ffmpeg(duration, "-f", "x11grab", "-framerate", str(FPS), "-draw_mouse", "0",
                             "-window_id", str(int(window_id, 16)), "-i", display, "-t", str(seconds),
                             "-c:v", "ffv1", "-pix_fmt", "bgr0", str(source))
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False)
            if result.returncode in (124, 137, -9):
                return error(
                    f"stopped by the outer timeout at {duration} s ({seconds} s + 15 s): "
                    + "ffmpeg did not stop at -t; partial clip deleted", 3)
            if result.returncode:
                return error(f"ffmpeg exited {result.returncode}; partial clip deleted", 1)
            count, torn = scan(source, seconds, scan_settings)
            encode(source, path, seconds, max_bytes, count, torn)
        try:
            size = path.stat().st_size
        except OSError as exc:
            return error(f"ffmpeg produced no readable clip: {exc}", 1)
        keep = True
    except RepairFailure as exc:
        return error(f"{exc}; partial clip deleted", 1)
    finally:
        if not keep:
            path.unlink(missing_ok=True)
    count_text = "1 torn frame" if len(torn) == 1 else f"{len(torn)} torn frames"
    numbers = ": " + ", ".join(map(str, torn)) if torn else ""
    if size >= max_bytes:
        cap = f"{max_bytes // 1_000_000} MB" if max_bytes % 1_000_000 == 0 else f"{max_bytes:,} bytes"
        print(path)
        return error(
            f"stopped at the {cap} file cap (ffmpeg -fs); the clip is shorter than {seconds} s"
            + f" ({count_text} detected in the capture{numbers})",
            3,
        )
    print(path)
    print(f"screen_record: recorded {seconds} s of '{title}' ({round(size / 1_000)} KB, {count_text} replaced{numbers})", file=sys.stderr)
    return 0


def main() -> int:
    args = arguments()
    if sys.platform != "linux":
        return error(f"refused: Linux only; this machine is {sys.platform}", 2)
    if args.seconds is None:
        return error("refused: --seconds is required (1 to 60 s; there is no default)", 2)
    if re.fullmatch(r"[0-9]+", args.seconds) is None:
        return error(
            f"refused: --seconds must be a whole number from 1 to 60, got {args.seconds!r}",
            2,
        )
    numeric_seconds = args.seconds.lstrip("0") or "0"
    if numeric_seconds == "0":
        return error(
            f"refused: --seconds must be a whole number from 1 to 60, got {args.seconds!r}",
            2,
        )
    if len(numeric_seconds) > 2 or int(numeric_seconds) > MAX_SECONDS:
        return error(
            f"refused: --seconds {numeric_seconds} is over the 60 s ceiling, which has no override; "
            + "record at most 60 s per clip",
            2,
        )
    seconds = int(numeric_seconds)
    if not args.window:
        return error("refused: --window needs a non-empty window title substring", 2)
    if CLIP_NAME.fullmatch(args.name) is None:
        return error(
            f"refused: --name must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}, got {args.name!r}",
            2,
        )

    missing = [tool for tool in ("xprop", "timeout", "ffmpeg") if shutil.which(tool) is None]
    if missing:
        return error(f"missing on PATH: {', '.join(missing)}", 1)
    display = os.environ.get("DISPLAY")
    if not display:
        return error("DISPLAY is not set: no X server (Xwayland) to record from", 1)

    directory = Path(os.environ.get("SCREEN_RECORD_DIR") or Path.home() / ".cache" / "screen-record").expanduser().resolve()
    try:
        settings = conf.read("screen_record")
        max_bytes = settings.whole("recording.max_bytes")
        max_directory_bytes = settings.whole("retention.max_directory_bytes")
        scan_settings = ScanSettings.from_config(settings)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        prune(directory, max_directory_bytes)
        found = find_window(args.window)
        return record(found.window_id, found.title, seconds, display, clip_path(directory, args.name),
                      max_bytes=max_bytes, scan_settings=scan_settings)
    except conf.Unusable as exc:
        return error(str(exc), 1)
    except WindowLookupFailure as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        return error(f"could not record: {exc}", 1)


if __name__ == "__main__":
    sys.exit(main())
