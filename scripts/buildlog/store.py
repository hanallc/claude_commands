"""Where the build log lives and how a record reaches it.

The permanent record is JSON lines, one file per host per month, appended and
never edited: ~/.local/state/buildlog/<host>/<YYYY-MM>.jsonl, with the logs of
failed steps beside it under <host>/logs/<YYYY-MM>/ and cloud gate results under
<host>/results/<YYYY-MM>/. CI timings sit in ci/ the same way. index.py derives the SQLite index from these lines and can rebuild it
from nothing. BUILDLOG_DIR moves the root, for tests.

Many processes append at once (every lint step on the machine). Each append
cuts an unfinished tail back to the last newline, writes its line and fsyncs
under an exclusive flock. Even a complete JSON object needs its final newline.
Row-end captures take a shared flock; tail mappings cannot race with a cut.
"""

from __future__ import annotations

import fcntl
import json
import mmap
import os
import re
import socket
import sys
import traceback
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import BinaryIO, TypedDict, cast

UNKNOWN_IDENTITY = "unknown"
CI_DIR = "ci"
# Every AWS gate box records into one place, so the history counts AWS as one machine.
CLOUD_GATE_PLACE = "aws"
CLOUD_GATE_SOURCE = "cloud-gate"
LOGS_DIR = "logs"
RESULTS_DIR = "results"
ERRORS_NAME = "errors.log"
SYNC_STATUS_NAME = "sync.json"
SYNC_PAUSED_NAME = "sync_paused.json"
CI_POLLED_NAME = "polled.json"
DISK_NAME = "disk.json"
DISK_WALK_REQUEST_NAME = "disk-walk-request.json"
DEFAULT_ROOT_DISPLAY = "~/.local/state/buildlog"
ERRORS_DISPLAY_PATH = f"{DEFAULT_ROOT_DISPLAY}/{ERRORS_NAME}"
# An episode id that can name a file in admission/episodes: no path separator, and no "." or ".." name.
EPISODE_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def live_root() -> Path:
    """The build log of this machine."""
    return Path(DEFAULT_ROOT_DISPLAY).expanduser()


def root() -> Path:
    """The selected build log: the live one, or the folder of a test or a trial."""
    override = os.environ.get("BUILDLOG_DIR")
    return Path(override) if override else live_root()


class DiskWalkRequest(TypedDict):
    requested_at: str
    alert_at: str
    unnamed_bytes: int


class DiskWalkRequestState(Enum):
    ABSENT = "no walk requested"
    UNREADABLE = "walk request cannot be read"


def read_disk_walk_request() -> DiskWalkRequest | DiskWalkRequestState:
    path = root() / DISK_WALK_REQUEST_NAME
    try:
        raw = cast(object, json.loads(path.read_text()))
        if not isinstance(raw, dict):
            raise ValueError("expected an object")
        data = cast(dict[str, object], raw)
        requested_at, alert_at, unnamed_bytes = data["requested_at"], data["alert_at"], data["unnamed_bytes"]
        if not isinstance(requested_at, str) or not isinstance(alert_at, str):
            raise ValueError("invalid request times")
        for stamp in (requested_at, alert_at):
            if datetime.fromisoformat(stamp).tzinfo is None:
                raise ValueError("request time lacks a zone")
        if type(unnamed_bytes) is not int:
            raise ValueError("invalid unnamed_bytes")
        return {"requested_at": requested_at, "alert_at": alert_at, "unnamed_bytes": unnamed_bytes}
    except FileNotFoundError:
        return DiskWalkRequestState.ABSENT
    except (OSError, UnicodeError, ValueError, KeyError) as error:
        print(f"buildlog: cannot read {path}: {error}", file=sys.stderr)
        return DiskWalkRequestState.UNREADABLE


def write_disk_walk_request(request: DiskWalkRequest) -> None:
    from scripts.lib.atomic_file import write_text_atomic

    write_text_atomic(root() / DISK_WALK_REQUEST_NAME, json.dumps(request) + "\n")


def host_name() -> str:
    """The short host name, as verify.sh's ledger and send.py name machines."""
    return socket.gethostname().split(".")[0]


def utc_iso(epoch: float) -> str:
    """Milliseconds, UTC, with the Z suffix SQLite's date functions accept."""
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="milliseconds").removesuffix("+00:00") + "Z"


def month(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m")


def host_file(host: str, epoch: float) -> Path:
    return root() / host / f"{month(epoch)}.jsonl"


def sample_file(host: str, epoch: float) -> Path:
    return root() / host / f"samples-{month(epoch)}.jsonl"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written == 0:
            raise OSError("build-log append made no progress")
        view = view[written:]


def last_whole_row_end(handle: BinaryIO) -> int:
    """Find the byte after the last newline, without reading an ordinary row.

    The caller must hold this file's shared or exclusive flock so a tail cut
    cannot shrink the read-only mapping. Only bytes after this boundary can
    be cut. The handle's position changes; its contents do not.
    """
    fd = handle.fileno()
    end = os.lseek(fd, 0, os.SEEK_END)
    if not end:
        return 0
    _ = os.lseek(fd, end - 1, os.SEEK_SET)
    if os.read(fd, 1) == b"\n":
        return end
    with mmap.mmap(fd, end, access=mmap.ACCESS_READ) as contents:
        return contents.rfind(b"\n") + 1


def _every_row(_line: bytes) -> bool:
    return True


_READ_BLOCK_BYTES = 1 << 20


def _rows_until(handle: BinaryIO, start: int, end: int,
                may_match: Callable[[bytes], bool] = _every_row) -> Iterator[dict[str, object]]:
    """Decode complete object rows before `end`; skip invalid rows and rows that cannot match.

    A month file can hold many GB, so the reader holds one block and one row at a time. A start inside a
    row skips that row.
    """
    if start >= end:
        return
    position = max(0, start - 1)
    _ = handle.seek(position)
    pending = b""
    skip_first = start > 0
    while position < end:
        block = handle.read(min(_READ_BLOCK_BYTES, end - position))
        if not block:
            return
        position += len(block)
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        for line in lines:
            if skip_first:
                skip_first = False
                continue
            if not may_match(line):
                continue
            try:
                decoded = cast(object, json.loads(line.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(decoded, dict):
                yield cast(dict[str, object], decoded)


def whole_rows(handle: BinaryIO, start: int) -> Iterator[dict[str, object]]:
    """Read complete object rows from an already locked binary file.

    A start inside a row skips that row. Invalid rows and the unfinished tail
    do not count as records. The caller keeps its shared or exclusive flock.
    """
    yield from _rows_until(handle, start, last_whole_row_end(handle))


def locked_rows(path: Path, start: int = 0,
                may_match: Callable[[bytes], bool] = _every_row) -> Iterator[dict[str, object]]:
    """Read rows one line at a time; an absent file has no rows.

    A row whose bytes fail `may_match` is skipped before it is decoded.

    The shared flock covers only the capture of the last whole row end, so a long read never holds back an
    append. Only bytes after that end can be cut, and the open handle keeps the same file.
    """
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return
    with handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        end = last_whole_row_end(handle)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        yield from _rows_until(handle, start, end, may_match)


def _first_reached_row(contents: mmap.mmap, end: int, reached: Callable[[dict[str, object]], bool]) -> int:
    """Search rows appended in order; an unreadable row counts as reached, so the search reads more, never less."""
    low, high = 0, end
    while low < high:
        middle = (low + high) // 2
        start = contents.rfind(b"\n", 0, middle) + 1
        stop = contents.find(b"\n", middle, end)
        try:
            row = cast(object, json.loads(contents[start:stop]))
        except ValueError:
            row = None
        if not isinstance(row, dict) or reached(cast(dict[str, object], row)):
            high = start
        else:
            low = stop + 1
    return low


def locked_rows_in_order(path: Path, reached: Callable[[dict[str, object]], bool],
                         may_match: Callable[[bytes], bool]) -> Iterator[dict[str, object]]:
    """Decode rows from the first reached row of a file appended in that order.

    A row whose bytes fail `may_match` is skipped before it is decoded.
    """
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return
    with handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        end = last_whole_row_end(handle)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        if not end:
            return
        with mmap.mmap(handle.fileno(), end, access=mmap.ACCESS_READ) as mapped:
            start = _first_reached_row(mapped, end, reached)
        yield from _rows_until(handle, start, end, may_match)


def read_last_whole_row_end(path: Path, *, blocking: bool = True) -> int:
    """Capture a recovery boundary under a shared flock; an absent file is 0."""
    try:
        with path.open("rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH if blocking else fcntl.LOCK_SH | fcntl.LOCK_NB)
            return last_whole_row_end(handle)
    except FileNotFoundError:
        return 0


def streamed_rows(path: Path, may_match: Callable[[bytes], bool] = lambda _line: True, *,
                  blocking: bool = True) -> Iterator[dict[str, object]]:
    """Decode complete object rows one line at a time; an absent file has no rows.

    A month file can hold many GB, so only one line is in memory at a time. The shared flock covers
    only the capture of the last whole row end, so a long read never holds back an append. Only bytes
    after that end can be cut. A row whose bytes fail `may_match` is skipped before it is decoded.
    A busy lock raises BlockingIOError when blocking is false.
    """
    end = read_last_whole_row_end(path, blocking=blocking)
    if not end:
        return
    position = 0
    with path.open("rb") as handle:
        for line in handle:
            position += len(line)
            if position > end:
                return
            if not may_match(line):
                continue
            try:
                decoded = cast(object, json.loads(line.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(decoded, dict):
                yield cast(dict[str, object], decoded)


@contextmanager
def locked_append(path: Path) -> Generator[BinaryIO]:
    """Keep tail repair, any recovery scan and publication under one file lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        with os.fdopen(fd, "r+b", buffering=0) as handle:
            fcntl.flock(fd, fcntl.LOCK_EX)
            opened = os.fstat(fd)
            try:
                current = path.stat()
            except FileNotFoundError:
                continue
            if not os.path.samestat(opened, current):
                continue
            end = last_whole_row_end(handle)
            if end != opened.st_size:
                os.ftruncate(fd, end)
            _ = handle.seek(end)
            # Sync the parent while the log is empty so a failure leaves no row.
            if end == 0:
                # The row-id path must not load tempfile or secrets.
                from scripts.lib.atomic_file import sync_folder

                sync_folder(path.parent)
            yield handle
            os.fsync(fd)
            return


def append_locked(handle: BinaryIO, record: object) -> None:
    """Append one row while the caller owns locked_append's file lock."""
    data = (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
    _write_all(handle.fileno(), data)


def append_line(path: Path, record: object) -> None:
    with locked_append(path) as handle:
        append_locked(handle, record)


def note_error(context: str) -> None:
    """A recorder never fails its caller; what went wrong goes here instead."""
    try:
        path = root() / ERRORS_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", errors="backslashreplace") as handle:
            _ = handle.write(f"{utc_iso(datetime.now(UTC).timestamp())} {context}\n{traceback.format_exc()}\n")
    except OSError:
        pass
