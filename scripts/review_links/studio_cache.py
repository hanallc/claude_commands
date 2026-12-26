"""Keep recent Studio renders for refresh requests."""

from __future__ import annotations

import ctypes
import gzip
import html
import json
import logging
import math
import os
import re
import select
import stat
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Iterable, Mapping
from concurrent.futures import Future, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from enum import Enum, auto
from functools import cache, cached_property, lru_cache
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast, final
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.production import record_store, staff, the_list
from scripts.production.staff import StaffSnapshot
from scripts.review_links import full_cleanup, item_details, page_frame, record_table, settings_page, studio_page
from scripts.review_links.start_order import StartJob, StartOrder

if TYPE_CHECKING:
    from scripts.review_links.review_items import ReviewItem
    from scripts.review_links.sequence_unlinks import HeldSequenceUnlinks


type ReadStamps = dict[Path, record_store.FileStamp]

SOURCE_SAFETY_SECONDS = 30.0
_ENTRY_CHANGE = 0x000000C0 | 0x00000300  # Move, create and delete.
_FILE_CHANGE = 0x00000002 | 0x00000004 | 0x00000008  # Write, attributes and close after a write.
_DIRECTORY_LOST = 0x00000400 | 0x00000800 | 0x00002000  # Delete, move and unmount.
_QUEUE_OVERFLOW = 0x00004000
_ONLY_DIRECTORY = 0x01000000
_ADD_EVENTS = 0x20000000  # Paths to the same inode share their events.
_DIRECTORY_EVENTS = _ENTRY_CHANGE | _DIRECTORY_LOST | _ONLY_DIRECTORY
_EVENT_HEADER = struct.Struct("=iIII")
_SCAN_LINKS_AFTER = 16


class StampPolling(Enum):
    """Check sources on the original timer when there is no inotify reader."""
    ACTIVE = auto()


@dataclass
class DirectoryInterest:
    files: set[str] = field(default_factory=set)
    anchors: set[str] = field(default_factory=set)
    entries: bool = False

    def covers(self, other: DirectoryInterest) -> bool:
        return self.files >= other.files and self.anchors >= other.anchors and (self.entries or not other.entries)


@dataclass
class _DirectoryWalk:
    """Follow the links in a path to its real directory.

    This is a class because an inner function that calls itself keeps its results until a full memory cleanup.
    """
    directories: dict[str, DirectoryInterest] = field(default_factory=dict)
    _followed: dict[str, str | None] = field(default_factory=dict, init=False)
    _active_links: set[str] = field(default_factory=set, init=False)

    def follow(self, path: str) -> str | None:
        if path not in self._followed:
            self._followed[path] = self._find(path)
        return self._followed[path]

    def _find(self, path: str) -> str | None:
        folder: str
        name: str
        folder, name = os.path.split(path)
        if path == folder:
            target = path
        elif (parent := self.follow(folder)) is not None:
            self.directories[parent].anchors.add(name)
            target = os.path.dirname(parent) if name == ".." else os.path.join(parent, name)
        else:
            return None
        if target in self.directories:
            return target
        try:
            mode = os.lstat(target).st_mode
            if stat.S_ISLNK(mode):
                if target in self._active_links:
                    return None
                self._active_links.add(target)
                try:
                    link = Path(target)
                    return self.follow(str(link.parent / link.readlink()))
                finally:
                    self._active_links.remove(target)
            if stat.S_ISDIR(mode):
                self.directories[target] = DirectoryInterest()
                return target
        except (OSError, RuntimeError, ValueError):
            pass
        return None


def source_directories(stamps: Mapping[Path, record_store.FileStamp],
                       inputs: Iterable[Path]) -> dict[Path, DirectoryInterest]:
    """Find directories that can report changes to the current sources."""
    walk = _DirectoryWalk()
    directories, follow_directory = walk.directories, walk.follow
    try:
        link_scan_entries = _watch_settings().whole("source_link_scan_entries")
    except conf.Unusable:
        # Check each source for a link if the shared scan bound is unavailable.
        link_scan_entries = 0

    @cache
    def child_links(parent: str) -> set[str] | None:
        if not link_scan_entries:
            return None
        try:
            with os.scandir(parent) as entries:
                links: set[str] = set()
                for index, entry in enumerate(entries):
                    if index == link_scan_entries:
                        return None
                    if entry.is_symlink():
                        links.add(entry.name)
                return links
        except OSError:
            return None

    def follow_file(path: str, *, may_appear: bool) -> None:
        followed_links: set[str] = set()
        folder: str
        name: str
        try:
            folder, name = os.path.split(path)
            while (parent := follow_directory(folder)) is not None:
                interest = directories[parent]
                interest.files.add(name)
                links = child_links(parent) if len(interest.files) > _SCAN_LINKS_AFTER else None
                linked = os.path.islink(path) if links is None else name in links
                if linked or may_appear:
                    interest.anchors.add(name)
                if not linked:
                    return
                target = os.path.join(parent, name)
                if target in followed_links:
                    return
                followed_links.add(target)
                path = str(Path(parent) / Path(target).readlink())
                folder, name = os.path.split(path)
        except (OSError, RuntimeError, ValueError):
            # The safety poll checks paths that the watch cannot reach.
            pass

    for path, stamp in stamps.items():
        absolute = str(path.absolute())
        if stat.S_ISDIR(stamp[0]):
            if (directory := follow_directory(absolute)) is not None:
                directories[directory].entries = True
        else:
            follow_file(absolute, may_appear=stamp == record_store.MISSING_STAMP)
    for path in inputs:
        follow_file(os.fspath(path.absolute()), may_appear=True)
    child_links.cache_clear()
    return {Path(path): interest for path, interest in directories.items()}


@dataclass(eq=False)
class SourceWatch:
    """Wake the Review cache to check the sources it uses."""
    reader: SourceWatcher
    ready: threading.Event = field(default_factory=threading.Event, init=False)
    rearm: threading.Event = field(default_factory=threading.Event, init=False)
    armed: threading.Event = field(default_factory=threading.Event, init=False)
    _refresh_at: float = field(default=0, init=False)

    def needs_rearm(self) -> bool:
        return self.reader.available and (self.rearm.is_set() or time.monotonic() >= self._refresh_at)

    def follow(self, stamps: Mapping[Path, record_store.FileStamp], inputs: Iterable[Path] = ()) -> bool:
        self.rearm.clear()
        if not self.reader.available:
            return False
        input_paths = tuple(inputs)
        directories = source_directories(stamps, input_paths)
        changed = self.reader.follow(self, directories)
        if changed:
            # A dangling link can appear before registration without changing the source stamp.
            missing = {path: stamp for path, stamp in stamps.items() if stamp == record_store.MISSING_STAMP}
            for path, interest in source_directories(missing, input_paths).items():
                if path not in directories or not directories[path].covers(interest):
                    _ = self.reader.follow(self, source_directories(stamps, input_paths))
                    self.rearm.set()
                    self.notify()
                    break
        self._refresh_at = time.monotonic() + SOURCE_SAFETY_SECONDS
        return changed

    def notify(self) -> None:
        self.ready.set()

    def pause(self, fallback: float, limit: float = SOURCE_SAFETY_SECONDS) -> None:
        seconds = min(limit, SOURCE_SAFETY_SECONDS if self.reader.available and self.armed.is_set() else fallback)
        _ = self.ready.wait(seconds)
        self.ready.clear()


@final
class SourceWatcher:
    """Use one Linux inotify descriptor for all source watches."""
    def __init__(self) -> None:
        if sys.platform != "linux":
            raise OSError("inotify requires Linux")
        libc = ctypes.CDLL(None, use_errno=True)
        init = cast(Callable[[int], int], libc.inotify_init1)
        self._add = cast(Callable[[int, bytes, int], int], libc.inotify_add_watch)
        self._remove = cast(Callable[[int, int], int], libc.inotify_rm_watch)
        self._fd = init(os.O_CLOEXEC | os.O_NONBLOCK)
        if self._fd < 0:
            raise OSError(ctypes.get_errno(), "Cannot open inotify")
        try:
            self._stop_read, self._stop_write = os.pipe2(os.O_CLOEXEC)
        except OSError:
            os.close(self._fd)
            raise
        self._lock = threading.Lock()
        self._sources: dict[SourceWatch, dict[Path, DirectoryInterest]] = {}
        self._descriptors: dict[Path, int] = {}
        self._directories: dict[int, list[tuple[SourceWatch, DirectoryInterest]]] = {}
        self._file_descriptors: set[int] = set()
        self._closed = threading.Event()
        self._failed = threading.Event()
        self._reader = threading.Thread(target=self._read, name="console-source-watch", daemon=True)
        try:
            self._reader.start()
        except RuntimeError:
            self.close()
            raise

    @classmethod
    def open(cls) -> SourceWatcher | StampPolling:
        try:
            return cls()
        except (OSError, AttributeError, RuntimeError):
            return StampPolling.ACTIVE

    @property
    def available(self) -> bool:
        return not (self._closed.is_set() or self._failed.is_set())

    def subscribe(self) -> SourceWatch:
        watch = SourceWatch(self)
        with self._lock:
            self._sources[watch] = {}
        return watch

    def follow(self, watch: SourceWatch, sources: dict[Path, DirectoryInterest]) -> bool:
        with self._lock:
            if not self.available:
                return False
            changed = self._sources[watch] != sources
            self._sources[watch] = sources
            by_path: dict[Path, int] = {}
            by_descriptor: dict[int, list[tuple[SourceWatch, DirectoryInterest]]] = {}
            file_descriptors: set[int] = set()
            mask_replacements: dict[int, bytes] = {}
            file_events = {path for directories in self._sources.values() for path, interest in directories.items()
                           if interest.files or interest.entries}
            for listener, directories in self._sources.items():
                complete = bool(directories)
                descriptors_changed = False
                for path, interest in directories.items():
                    if path not in by_path:
                        encoded = os.fsencode(path)
                        needs_file_events = path in file_events
                        events = _DIRECTORY_EVENTS | _ADD_EVENTS | (_FILE_CHANGE if needs_file_events else 0)
                        descriptor = self._add(self._fd, encoded, events)
                        by_path[path] = descriptor
                        if descriptor >= 0:
                            if needs_file_events:
                                file_descriptors.add(descriptor)
                            elif descriptor in self._file_descriptors:
                                mask_replacements[descriptor] = encoded
                    descriptor = by_path[path]
                    descriptors_changed |= descriptor != self._descriptors.get(path)
                    if descriptor >= 0:
                        by_descriptor.setdefault(descriptor, []).append((listener, interest))
                    else:
                        complete = False
                if complete:
                    listener.armed.set()
                else:
                    listener.armed.clear()
                if listener is watch:
                    changed |= descriptors_changed
                elif descriptors_changed:
                    listener.notify()
            for descriptor in mask_replacements.keys() - file_descriptors:
                actual = self._add(self._fd, mask_replacements[descriptor], _DIRECTORY_EVENTS)
                if actual != descriptor:
                    # The path moved during registration. Check stamps and register again.
                    file_descriptors.add(descriptor)
                    if actual >= 0 and actual not in by_descriptor:
                        _ = self._remove(self._fd, actual)
                    for listener in self._sources:
                        listener.rearm.set()
                        listener.notify()
                    changed = True
            for descriptor in self._directories.keys() - by_descriptor.keys():
                _ = self._remove(self._fd, descriptor)
            self._descriptors = by_path
            self._directories = by_descriptor
            self._file_descriptors = file_descriptors
            return changed

    def dispatch(self, data: bytes) -> None:
        """Notify the caches that must check stamps after an inotify event."""
        offset = 0
        with self._lock:
            while offset < len(data):
                descriptor, mask, _, length = cast(tuple[int, int, int, int], _EVENT_HEADER.unpack_from(data, offset))
                offset += _EVENT_HEADER.size
                start = offset
                offset += length
                if mask & _QUEUE_OVERFLOW:
                    for watch in self._sources:
                        watch.rearm.set()
                        watch.notify()
                    continue
                interested = self._directories.get(descriptor)
                if not interested:
                    continue
                name = os.fsdecode(data[start:offset].partition(b"\0")[0]) if length else ""
                for watch, interest in interested:
                    rearm = bool(mask & _DIRECTORY_LOST or mask & _ENTRY_CHANGE and name in interest.anchors)
                    if rearm:
                        watch.rearm.set()
                    if rearm or name in interest.files or (interest.entries and (not name or mask & _ENTRY_CHANGE)):
                        watch.notify()

    def _read(self) -> None:
        poll = select.poll()
        poll.register(self._fd, select.POLLIN)
        poll.register(self._stop_read, select.POLLIN)
        try:
            while not self._closed.is_set():
                for fd, events in poll.poll():
                    if fd == self._stop_read:
                        return
                    if not events & select.POLLIN:
                        raise OSError("inotify is unavailable")
                    try:
                        data = os.read(self._fd, 65536)
                    except BlockingIOError:
                        continue
                    if not data:
                        raise OSError("The inotify descriptor closed")
                    self.dispatch(data)
        except OSError as error:
            self._failed.set()
            logging.getLogger(__name__).warning("Source watch: %s", error)
            with self._lock:
                for watch in self._sources:
                    watch.notify()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        if self._reader.ident is not None:
            _ = os.write(self._stop_write, b"\0")
            self._reader.join()
        with self._lock:
            os.close(self._fd)
            os.close(self._stop_read)
            os.close(self._stop_write)
            for watch in self._sources:
                watch.notify()
            self._sources.clear()
            self._descriptors.clear()
            self._directories.clear()
            self._file_descriptors.clear()


# Cached reads can report a source without opening it.
_PATH_ONLY: int = getattr(os, "O_PATH", 0)
_READ_EVENTS = frozenset(("open", "os.listdir", "os.scandir", "review_links.source"))


@dataclass(frozen=True)
class ListFolders:
    """The owners whose List folders the Studio scan can read."""

    root: Path
    owners: frozenset[tuple[str, int, int]]

    @staticmethod
    def candidates(root: Path) -> frozenset[Path]:
        """Watch for a List even if the owner folder appears first."""
        try:
            with os.scandir(root) as entries:
                return frozenset(root / entry.name / "list" for entry in entries if entry.is_dir(follow_symlinks=False))
        except FileNotFoundError:
            return frozenset()

    @classmethod
    def read(cls, root: Path) -> ListFolders:
        # A List link can point to a different folder with the same owner name.
        owners: set[tuple[str, int, int]] = set()
        for path in cls.candidates(root):
            try:
                status = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(status.st_mode):
                owners.add((path.parent.name, status.st_dev, status.st_ino))
        return cls(root, frozenset(owners))


class StudioSources(the_list.ListProjectionSources):
    """Keep the file and Review reads of one Studio render."""

    def __init__(self) -> None:
        super().__init__()
        self.inputs: StudioInputs | None = None
        self.root: Path = record_store.list_root()
        self.folders: ListFolders | None = None
        self.reviews: Callable[[Mapping[str, ReviewItem]], bool] | None = None


class _ReadCapture(threading.local):
    stamps: StudioSources | None = None


_reads = _ReadCapture()
_hook_lock = threading.Lock()
_hook_installed = False
_NO_STAMP: record_store.FileStamp = (-1, -1, -1, -1, -1, -1)


def _record_read(event: str, args: tuple[object, ...]) -> None:
    """Stamp each file and folder that the recording thread reads, before it reads it."""
    stamps = _reads.stamps
    if stamps is None or event not in _READ_EVENTS or not args:
        return
    target = args[0]
    # The write guard uses O_PATH to resolve a path without reading the file.
    if event == "open" and len(args) >= 3:
        flags = args[2]
        if isinstance(flags, int) and (flags & _PATH_ONLY or flags & os.O_ACCMODE == os.O_WRONLY):
            return
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(target))
    if path not in stamps:
        try:
            stamps[path] = record_store.file_stamp(path)
            if path == stamps.root and event in ("os.listdir", "os.scandir"):
                # Save the stamp first so the nested scan cannot enter this branch again.
                stamps.folders = ListFolders.read(path)
        except OSError:
            # No file stamp matches this one, so a page with an unreadable source is not kept.
            stamps[path] = _NO_STAMP


def _install_hook() -> None:
    global _hook_installed
    with _hook_lock:
        if not _hook_installed:
            sys.addaudithook(_record_read)
            _hook_installed = True


@contextmanager
def recorded_reads(inputs: StudioInputs | None = None) -> Generator[StudioSources]:
    """Record the stamp of each file and folder that this thread reads in the block."""
    _install_hook()
    stamps = StudioSources()
    stamps.inputs = inputs
    _reads.stamps = stamps
    try:
        _ = record_store.current_list_view()
        yield stamps
    finally:
        _reads.stamps = None
        stamps.inputs = None


def source_stamps() -> StudioSources | None:
    """Give the active capture for reads that only check a file stamp."""
    return _reads.stamps


# StaffNames uses every row for aliases. Ignore only worker dispatch and message bookkeeping.
_STUDIO_FIELDS = tuple(f.name for f in fields(staff.StaffRow)
                       if f.name not in {"role", "home", "delivery_receipts", "delivery_settlements", "pending_deliveries"})


def _same_staff(first: StaffSnapshot, second: StaffSnapshot) -> bool:
    if first is second:
        return True
    if len(first.rows) != len(second.rows) or replace(first, rows=second.rows) != second:
        return False
    return all(left is right or all(getattr(left, key) == getattr(right, key) for key in _STUDIO_FIELDS)
               for left, right in zip(first.rows, second.rows, strict=True))


@dataclass(frozen=True, eq=False)
class StudioInputs:
    """The render inputs that are not List files."""
    members: StaffSnapshot
    zone: ZoneInfo
    # The Undo holds and the List view.
    revision: str
    theme: settings_page.ThemeChoice
    # False while the render reads the linked Review records from disk.
    published: bool = False
    publication: Mapping[str, ReviewItem] | None = None
    held_unlinks: HeldSequenceUnlinks = field(default_factory=lambda: {})
    screenshots: item_details.ScreenshotFailures = field(default_factory=lambda: {})

    @cached_property
    def folders(self) -> ListFolders | None:
        try:
            return ListFolders.read(record_store.list_root())
        except OSError:
            return None

    def same(self, other: StudioInputs) -> bool:
        return (_same_staff(self.members, other.members) and self.zone == other.zone and self.revision == other.revision
                and self.theme == other.theme and self.published == other.published and self.screenshots == other.screenshots)


@dataclass(frozen=True)
class PreviousStudioRender:
    etag: str
    body: bytes
    rendered_at: float = field(default=0.0, compare=False)


class NoPreviousStudioRender(Enum):
    FIRST_RENDER = auto()


class NoStudioDelta(Enum):
    ROWS_UNAVAILABLE = auto()


@dataclass(frozen=True)
class StudioDelta:
    body: bytes
    gzip_body: bytes


class StudioDeltaPayload(TypedDict):
    base: str
    sameShell: bool
    shell: str
    rows: str
    removed: tuple[str, ...]
    order: NotRequired[tuple[tuple[str, int], ...]]


_REFRESH_FACTS = re.compile(r' data-(?:studio-etag|row-search-version|read-at|render-seconds|render-median|render-count)="[^"]*"')
_ROW_START = re.compile(rb'<tbody data-list-item data-key="([^"]+)"[^>]*>')
_ROW_END = b'</tbody>'
_ROW_ORDER = re.compile(rb' data-order="(\d+)"')
_ROW_REQUEST_AND_ORDER = re.compile(rb' data-(?:title-request|title-token|order)="[^"]*"')


@dataclass(frozen=True)
class StudioRow:
    markup: bytes
    order: int

    def content(self) -> bytes:
        # Title requests are fresh on each render. Order travels separately.
        start, end, content = self.markup.partition(b'>')
        return _ROW_REQUEST_AND_ORDER.sub(b'', start) + end + content


@dataclass(frozen=True)
class StudioListMarkup:
    shell: str
    rows: dict[str, StudioRow]


def _list_markup(body: bytes) -> StudioListMarkup | NoStudioDelta:
    start = body.find(b'<div data-list ')
    end = body.find(studio_page.LIST_END.encode(), start)
    table = body.find(studio_page.LIST_TABLE_START.encode(), start, end)
    if min(start, end, table) < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    header = body.find(b'</thead>', table, end)
    if header < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    first = header + len(b'</thead>')
    last = body.find(b'</table>', first, end)
    if last < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    rows: dict[str, StudioRow] = {}
    cursor = first
    while cursor < last:
        row = _ROW_START.match(body, cursor, last)
        if row is None:
            return NoStudioDelta.ROWS_UNAVAILABLE
        key = html.unescape(row[1].decode())
        order = _ROW_ORDER.search(body, cursor, row.end())
        closing = body.find(_ROW_END, row.end(), last)
        if key in rows or order is None or closing < 0:
            return NoStudioDelta.ROWS_UNAVAILABLE
        after = closing + len(_ROW_END)
        rows[key] = StudioRow(body[cursor:after], int(order[1]))
        cursor = after
    return StudioListMarkup((body[start:first] + body[last:end]).decode(), rows)


_ROW_TITLE = re.compile(rb'<td data-label="Item">.*?<strong>([^<]*)</strong>', re.DOTALL)
_ROW_FIELD = re.compile(rb' data-([a-z-]+)="([^"]*)"')


@cache
def _dataset_name(name: bytes) -> str:
    first, *rest = name.decode().split("-")
    return first + "".join(part.capitalize() for part in rest)


@dataclass(frozen=True)
class StudioScreen:
    first: int
    end: int
    visible: tuple[tuple[int, int], ...]
    deferred: tuple[tuple[int, int], ...]
    index: bytes

    def document(self, body: bytes) -> bytes:
        rows = b"".join(body[start:stop] for start, stop in self.visible)
        return (body[:self.first] + rows + b'</table><script type="application/json" data-studio-index>'
                + self.index + b'</script>' + body[self.end + len(b'</table>'):])


def _column(values: list[object]) -> list[object]:
    """Send a value once when all rows share it."""
    return values[:1] if values.count(values[0]) == len(values) else values


def _row_index(rows: list[dict[str, str]]) -> bytes:
    """Keep the filter and sort values in columns. Omit signed requests and card details."""
    sorts = [cast(list[object], json.loads(row.pop("sortValues"))) for row in rows]
    if all(row["key"].endswith("/L" + row["number"]) for row in rows):
        for row in rows:
            row["keeper"] = row.pop("key").rsplit("/", 1)[0]
    fields = dict.fromkeys(name for row in rows for name in row)
    columns = {name: _column([row.get(name) for row in rows]) for name in fields}
    order = [_column(list(column)) for column in zip(*sorts, strict=True)]
    index = json.dumps((len(rows), columns, order), ensure_ascii=False, separators=(',', ':')).encode()
    return index.replace(b'<', b'\\u003c')


def _screen(body: bytes, limit: int) -> StudioScreen | NoStudioDelta:
    """Keep the filter and sort values for rows below the first screen."""
    table = body.find(studio_page.LIST_TABLE_START.encode())
    header = body.find(b'</thead>', table)
    end = body.find(b'</table>', header)
    if min(table, header, end) < 0:
        return NoStudioDelta.ROWS_UNAVAILABLE
    cursor = header + len(b'</thead>')
    visible: list[tuple[int, int]] = []
    deferred: list[tuple[int, int]] = []
    rows: list[dict[str, str]] = []
    while cursor < end:
        start = _ROW_START.match(body, cursor, end)
        if start is None or (close := body.find(_ROW_END, start.end(), end)) < 0:
            return NoStudioDelta.ROWS_UNAVAILABLE
        span = (cursor, close + len(_ROW_END))
        # The Closed loader owns the other Closed rows. Keep an explicit Closed target with the page.
        if b' data-state="Closed"' in start[0] or (len(visible) < limit and not start[0].endswith(b' hidden>')):
            visible.append(span)
        else:
            deferred.append(span)
            rows.append({_dataset_name(match[1]): html.unescape(match[2].decode())
                         for match in _ROW_FIELD.finditer(start[0])
                         if match[1] not in (b'title-request', b'title-token', b'list-card-version',
                                             b'detail-revision', b'list-prose-version')})
            if title := _ROW_TITLE.search(body, start.end(), close):
                rows[-1]["displayTitle"] = html.unescape(title[1].decode())
        cursor = close + len(_ROW_END)
    if not deferred or len(visible) + len(deferred) <= limit:
        return NoStudioDelta.ROWS_UNAVAILABLE
    return StudioScreen(header + len(b'</thead>'), end, tuple(visible), tuple(deferred), _row_index(rows))


@dataclass(frozen=True)
class StudioPage:
    body: bytes
    gzip_body: bytes
    etag: str
    inputs: StudioInputs
    stamps: Mapping[Path, record_store.FileStamp]
    rendered_at: float
    render_seconds: float
    screen: StudioScreen | NoStudioDelta = NoStudioDelta.ROWS_UNAVAILABLE
    history: tuple[PreviousStudioRender, ...] = ()
    pending: tuple[the_list.PendingListRevision, ...] = ()
    folders: ListFolders | None = None
    reviews: Callable[[Mapping[str, ReviewItem]], bool] | None = None
    # The server before a code restart made this page. It names no source, so the first render replaces it.
    inherited: bool = False

    @property
    def previous(self) -> PreviousStudioRender | NoPreviousStudioRender:
        return self.history[0] if self.history else NoPreviousStudioRender.FIRST_RENDER

    def shows_item(self, key: str) -> bool:
        """Check the full table, including rows that the browser loads after the first paint."""
        marker = f'<tbody data-list-item data-key="{record_table.identity_attribute(key)}"'.encode()
        start = self.body.find(marker)
        if start < 0:
            return False
        row = _ROW_START.match(self.body, start)
        return row is not None and not row[0].endswith(b' hidden>')

    def matches(self, inputs: StudioInputs, stamp: Callable[[Path], record_store.FileStamp]) -> bool:
        return (not self.inherited and self.inputs.same(inputs) and not any(revision.rejected() for revision in self.pending)
                and (self.reviews is None or inputs.publication is not None and self.reviews(inputs.publication))
                and (self.folders is None or self.folders == inputs.folders)
                and all(stamp(path) == saved for path, saved in self.stamps.items()
                        if self.folders is None or path != self.folders.root))

    def shows_saves(self, inputs: StudioInputs) -> bool:
        """Check the saves that do not move the save time: Undo holds, the List view and rejected List revisions.

        The render time checks the other saves. A Review copy that changes later is background work.
        """
        return (self.inputs.revision == inputs.revision and self.inputs.screenshots == inputs.screenshots
                and not any(revision.rejected() for revision in self.pending))

    @property
    def delta(self) -> StudioDelta | NoPreviousStudioRender | NoStudioDelta:
        """Prepare the change from the preceding render."""
        base = self.previous
        return base if isinstance(base, NoPreviousStudioRender) else self.delta_from(base)

    def delta_from(self, base: PreviousStudioRender) -> StudioDelta | NoStudioDelta:
        """Compare the current rows with the rows that the tab shows."""
        previous, current = _list_markup(base.body), _list_markup(self.body)
        if isinstance(previous, NoStudioDelta) or isinstance(current, NoStudioDelta):
            return NoStudioDelta.ROWS_UNAVAILABLE
        changed = (row.markup for key, row in current.rows.items()
                   if key not in previous.rows or row.content() != previous.rows[key].content())
        payload: StudioDeltaPayload = {
            "sameShell": _REFRESH_FACTS.sub("", current.shell) == _REFRESH_FACTS.sub("", previous.shell),
            "base": base.etag, "shell": current.shell, "rows": b''.join(changed).decode(),
            "removed": tuple(key for key in previous.rows if key not in current.rows),
        }
        order = tuple((key, row.order) for key, row in current.rows.items())
        if order != tuple((key, row.order) for key, row in previous.rows.items()):
            payload["order"] = order
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        return StudioDelta(body, gzip.compress(body, compresslevel=1, mtime=0))


class InheritedPageFacts(TypedDict):
    """The first line of the memory file. The page body follows it."""
    etag: str
    revision: str
    rendered_at: float
    render_seconds: float


def _page_file(page: StudioPage) -> int | None:
    """Write the page to a memory file that stays open through an exec. No file on the disk keeps the page."""
    if sys.platform != "linux":
        return None
    facts: InheritedPageFacts = {"etag": page.etag, "revision": page.inputs.revision,
                                 "rendered_at": page.rendered_at, "render_seconds": page.render_seconds}
    try:
        descriptor = os.memfd_create("studio-page")
        try:
            with open(descriptor, "wb", closefd=False) as output:
                _ = output.write(json.dumps(facts).encode() + b"\n" + page.body)
            os.set_inheritable(descriptor, True)
        except BaseException:
            os.close(descriptor)
            raise
    except OSError as error:
        logging.getLogger(__name__).warning("Studio page for the restart: %s", error)
        return None
    return descriptor


@dataclass(frozen=True)
class OldStudioPage:
    """A kept page with every save from the browser. Its sources have a newer version."""
    page: StudioPage


@dataclass(frozen=True)
class PendingRefresh:
    """Continue the same read on this server."""
    header: str


@dataclass(frozen=True)
class ReadClock:
    """Put the start of a read in a header that only this server accepts again."""
    _identity: str = field(default_factory=lambda: uuid4().hex, init=False)

    def pending(self, started: float) -> PendingRefresh:
        return PendingRefresh(f"{self._identity}:{started}")

    def first_start(self, header: str, started: float) -> float:
        """Return the start of the first request, or this start for a new read."""
        server, _, value = header.partition(":")
        if server != self._identity:
            return started
        try:
            original = float(value)
        except ValueError:
            return started
        return original if math.isfinite(original) and 0 <= original <= started else started


class StudioClosed(RuntimeError):
    pass


@dataclass(frozen=True)
class RenderFailure:
    started: float
    error: BaseException


@dataclass
class _QuerySlot:
    read_at: float
    read_sequence: int = 0
    page: StudioPage | None = None
    rendering: Future[StudioPage] | None = None
    keep_until: float = -math.inf
    failure: RenderFailure | None = None
    deltas: dict[str, StudioDelta] = field(default_factory=dict)

    def render_bytes(self) -> int:
        if self.page is None:
            return 0
        return (len(self.page.body) + len(self.page.gzip_body)
                + (len(self.page.screen.index) if isinstance(self.page.screen, StudioScreen) else 0)
                + sum(len(base.body) for base in self.page.history)
                + sum(len(delta.body) + len(delta.gzip_body) for delta in self.deltas.values()))


# The query of the Studio page that opens without filters.
START_QUERY = ""


def _shown_query(query: str) -> str:
    return repr(query) if query else "the start query"


# A slot lives studio_cache_warm_minutes after its last read.
# Real use on Dec 2 (03:22-11:30, test queries x= left out) peaked at 2 queries in a 5-minute window,
# with the start query. 8 keeps that peak with room, and caps a change at 8 renders (about 3 s CPU).
def query_slots() -> int:
    return _watch_settings().value("studio_cache_query_slots", conf.positive_whole)


def render_byte_limit() -> int:
    return _watch_settings().value("studio_cache_render_bytes", conf.positive_whole)


@lru_cache(maxsize=1)
def _read_watch_settings(_path: Path, _stamp: conf.ConfigurationStamp, _repository_allowed: bool) -> conf.ConfigRead:
    return conf.read("review_links", load=conf.read_bytes)


def _watch_settings() -> conf.ConfigRead:
    path = conf.path("review_links")
    stamp = conf.file_stamp(path)
    if isinstance(stamp, conf.UnstampedConfiguration):
        return conf.read_or_repository("review_links")
    settings = _read_watch_settings(path, stamp, "CONF_DIR" not in os.environ)
    if settings.stamp != stamp:
        _read_watch_settings.cache_clear()
    return settings


def clock_seconds() -> float:
    """A browser refresh renders a kept page again after this age, so its clock text stays this new."""
    return _watch_settings().number("studio_cache_clock_seconds")


def warm_minutes() -> float:
    return _watch_settings().number("studio_cache_warm_minutes")


def idle_build_seconds() -> float:
    return 60 * _watch_settings().number("page_idle_build_minutes")


@dataclass
class PageReader:
    """Wake the worker on the first read after a quiet period."""
    last_read: float = -math.inf
    last_build: float = -math.inf
    ready: threading.Event = field(default_factory=threading.Event)
    wake_watch: Callable[[], None] = field(default=lambda: None)
    resumed: int = 0
    checked: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def active(self) -> bool:
        return time.monotonic() - self.last_read < 60 * _watch_settings().number("page_reader_minutes")

    def read(self) -> None:
        with self._lock:
            window = 60 * _watch_settings().number("page_reader_minutes")
            previous = self.last_read
            self.last_read = time.monotonic()
            resume = self.last_read - previous >= window
            if resume:
                self.resumed += 1
        if resume:
            self.ready.set()
            self.wake_watch()

    def idle_delay(self) -> float:
        with self._lock:
            if self.last_build == -math.inf or self.active():
                return 0
        return max(0, self.last_build + idle_build_seconds() - time.monotonic())

    def idle_cause(self) -> str:
        minutes = _watch_settings().number("page_idle_build_minutes")
        return f"no reader, {minutes:g} minutes"


@dataclass
class PageReaders:
    studio: PageReader = field(default_factory=PageReader)
    review: PageReader = field(default_factory=PageReader)
    saved_at: float = -math.inf
    saves: int = 0
    start_order: StartOrder = field(default_factory=StartOrder)

    def read_studio(self) -> None:
        self.review.read()
        self.studio.read()


@dataclass
class StudioPageCache:
    """Serve the last render of each Studio query while its inputs and sources stay the same."""
    build: Callable[[str], bytes]
    inputs: Callable[[], StudioInputs]
    interval: float = 1.0
    # The live console renders the start query when it starts; a fixture server renders only the queries it reads.
    warm_start: bool = True
    defer_comparison: Callable[[], bool] = field(default=lambda: False, kw_only=True)
    # The live console writes one line for each render: its count, query, seconds, CPU seconds and cause (List 1104).
    # It also writes one line for each page load: its query, seconds and the cause of a wait (List 765).
    report: Callable[[str], None] | None = field(default=None, kw_only=True)
    normalize_query: Callable[[str], str] = field(default=str, kw_only=True)
    _recent_times: deque[float] = field(default_factory=page_frame.recent_render_times, init=False)
    _renders: int = field(default=0, init=False)
    _clock: ReadClock = field(default_factory=ReadClock, init=False)
    _read_sequence: int = field(default=0, init=False)
    _slots: dict[str, _QuerySlot] = field(default_factory=dict, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    _thread: threading.Thread = field(init=False)
    _start_tried: float = field(default=-math.inf, init=False)
    _checked: float = field(default=-math.inf, init=False)
    _saves: int = field(default=0, init=False)
    # The number of saves that the worker compared with the start page.
    _compared_saves: int = field(default=0, init=False)
    readers: PageReaders = field(default_factory=PageReaders, init=False)

    def __post_init__(self) -> None:
        self._thread = threading.Thread(target=self._warm, name='studio-page', daemon=True)

    def start(self) -> None:
        """Render the start query now when warm_start is set, then after each save and at each quiet check."""
        self._thread.start()

    @contextmanager
    def page_for_restart(self) -> Generator[int | None]:
        """Yield a memory file with the start page for the next server, or None when that page can miss a save.

        The caller replaces the process in this block. No save can start before that, because the block holds the lock.
        If the restart fails, the block closes the file and releases the lock.
        """
        with self._lock:
            slot = self._slots.get(START_QUERY)
            page = None if slot is None else slot.page
            descriptor = (None if page is None or self._saves or page.pending or page.rendered_at <= self.readers.saved_at
                          else _page_file(page))
            try:
                yield descriptor
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    def inherit_page(self, descriptor: int) -> None:
        """Keep the start page of the server before the restart until the first render replaces it."""
        with open(descriptor, "rb") as source:
            _ = source.seek(0)
            facts = cast(InheritedPageFacts, json.loads(source.readline()))
            body = source.read()
        inputs = replace(self.inputs(), revision=facts["revision"], publication=None, held_unlinks={})
        page = StudioPage(body, gzip.compress(body, compresslevel=1, mtime=0), facts["etag"], inputs, {},
                          facts["rendered_at"], facts["render_seconds"], _screen(body, record_table.MIN_WINDOW_ROWS),
                          inherited=True)
        with self._lock:
            self._slot(START_QUERY).page = page

    def close(self) -> None:
        """Stop the worker and wait for a render in progress, so that no render reads after the server closes."""
        with self._lock:
            self._stop.set()
        self.readers.start_order.stop()
        self.wake_worker()
        deadline = time.monotonic() + 5
        if self._thread.ident is not None:
            self._thread.join(max(0, deadline - time.monotonic()))
        with self._lock:
            pending = [slot.rendering for slot in self._slots.values() if slot.rendering is not None]
        if pending:
            _ = wait(pending, timeout=max(0, deadline - time.monotonic()))

    def read(self, query: str) -> StudioPage:
        """Include changes that finished before this read."""
        page = self.refresh(query, time.monotonic(), math.inf)
        assert isinstance(page, StudioPage)
        return page

    def refresh(self, query: str, started: float, deadline: float, continuation: str = "") -> StudioPage | PendingRefresh:
        """Leave the render running if the browser needs another request."""
        self.readers.read_studio()
        query = self.normalize_query(query)
        started = self._clock.first_start(continuation, started)
        with self._lock:
            slot = self._read_slot(query)
        page = self._page(query, slot, "read", started=started, deadline=deadline)
        return page

    @contextmanager
    def saving(self) -> Generator[None]:
        """Keep Review current after a browser save, even if it fails. A save does not read Studio."""
        with self.record_save():
            try:
                yield
            finally:
                self.readers.review.read()

    @contextmanager
    def record_save(self) -> Generator[None]:
        """Keep the save barrier for automatic replays too, and wake the worker for one start page."""
        with self._lock:
            self._saves += 1
        try:
            yield
        finally:
            with self._lock:
                self._saves -= 1
                self._mark_saved()
            self.wake_worker()

    def before_save_reply(self) -> None:
        """Include the store writes before the browser can request another page."""
        with self._lock:
            self._mark_saved()

    def _mark_saved(self) -> None:
        self.readers.saved_at = time.monotonic()
        self.readers.saves += 1
        self.readers.start_order.need(StartJob.REVIEW, StartJob.STUDIO)

    def load(self, query: str) -> StudioPage | OldStudioPage:
        """Return the kept page at once for a page load, also when its sources changed.

        The load waits when there is no kept page or when the kept page can miss a save.
        It then takes the first page whose render started after the last save.
        """
        opened = time.monotonic()
        self.readers.read_studio()
        query = self.normalize_query(query)
        with self._lock:
            slot = self._read_slot(query)
            # A save in progress has no save time yet.
            started = self.readers.saved_at if self._saves == 0 else time.monotonic()
            kept = slot.page
        inputs = self.inputs()
        if kept is None:
            cause = "no kept page"
        elif kept.rendered_at <= started:
            cause = "save"
        else:
            cause = "view change" if not kept.shows_saves(inputs) else "page before the restart" if kept.inherited else "kept page"
        if kept is None or cause in ("save", "view change"):
            page = self._page(query, slot, "load", started=started)
            assert isinstance(page, StudioPage)
            kept, inputs = page, self.inputs()
        if self.report is not None:
            self.report(f"Studio load of {_shown_query(query)}: {time.monotonic() - opened:.2f} s ({cause})")
        if kept.matches(inputs, record_store.file_stamp) and time.monotonic() <= self.clock_deadline(kept, clock_seconds()):
            return kept
        # The browser refreshes this page at once. That read renders the new version.
        return OldStudioPage(kept)

    def kept_version(self, etag: str) -> StudioPage | None:
        """Find the kept page that a tab shows, so the tab can load its other rows."""
        with self._lock:
            page = next((slot.page for slot in self._slots.values()
                         if slot.page is not None and slot.page.etag == etag), None)
        return page if page is not None and page.inputs.revision == self.inputs().revision else None

    def _read_slot(self, query: str) -> _QuerySlot:
        """Record a read while the caller holds the lock."""
        slot = self._slot(query)
        self._read_sequence += 1
        slot.read_sequence = self._read_sequence
        slot.read_at = time.monotonic()
        return slot

    def _slot(self, query: str) -> _QuerySlot:
        """Get or add a slot while the caller holds the lock."""
        if (slot := self._slots.get(query)) is not None:
            return slot
        self._trim_slots(query_slots() - 1)
        slot = _QuerySlot(time.monotonic())
        self._slots[query] = slot
        return slot

    def _trim_slots(self, limit: int) -> None:
        """Drop the oldest eligible slots while the caller holds the lock."""
        now = time.monotonic()
        while len(self._slots) > limit:
            oldest = min((key for key, slot in self._slots.items()
                          if key != START_QUERY and slot.rendering is None and slot.keep_until <= now),
                         key=lambda key: self._slots[key].read_sequence, default=None)
            if oldest is None:
                return
            del self._slots[oldest]

    def _shared_stamps(self, stamps: ReadStamps) -> Mapping[Path, record_store.FileStamp]:
        """Reuse source paths and stamps from the retained pages."""
        biggest: Mapping[Path, record_store.FileStamp] = {}
        for slot in self._slots.values():
            if slot.page is None:
                continue
            other = slot.page.stamps
            if other == stamps:
                return other
            if len(other) > len(biggest):
                biggest = other
        if not biggest:
            return stamps
        paths = {path: path for path in biggest}
        return {paths.get(path, path): saved if (saved := biggest.get(path, stamp)) == stamp else stamp
                for path, stamp in stamps.items()}

    def _trim_renders(self, limit: int) -> None:
        """Release prior renders before removing current pages."""
        used = sum(slot.render_bytes() for slot in self._slots.values())
        if used <= limit:
            return
        # Each page lists the newest base first. Evict the oldest across all queries.
        bases = ((base, slot) for slot in self._slots.values() if slot.page is not None
                 for base in reversed(slot.page.history))
        for base, slot in sorted(bases, key=lambda pair: pair[0].rendered_at):
            assert slot.page is not None
            slot.page = replace(slot.page, history=slot.page.history[:-1])
            used -= len(base.body)
            if (delta := slot.deltas.pop(base.etag, None)) is not None:
                used -= len(delta.body) + len(delta.gzip_body)
            if used <= limit:
                return
        by_age = sorted(self._slots, key=lambda key: (key == START_QUERY, self._slots[key].read_sequence))
        for key in by_age:
            slot = self._slots[key]
            if slot.rendering is None:
                used -= slot.render_bytes()
                slot.page = None
                slot.deltas.clear()
                if used <= limit:
                    return

    def prepared_delta(self, page: StudioPage, etag: str) -> StudioDelta | NoStudioDelta:
        """Reuse a patch only for the same base and current page."""
        base = next((base for base in page.history if base.etag == etag), None)
        if base is None:
            return NoStudioDelta.ROWS_UNAVAILABLE
        with self._lock:
            for slot in self._slots.values():
                if slot.page is page and etag in slot.deltas:
                    return slot.deltas[etag]
        delta = page.delta_from(base)
        if isinstance(delta, StudioDelta):
            limit = render_byte_limit()
            with self._lock:
                used = sum(slot.render_bytes() for slot in self._slots.values())
                if used + len(delta.body) + len(delta.gzip_body) <= limit:
                    for slot in self._slots.values():
                        if slot.page is page:
                            slot.deltas[etag] = delta
                            break
        return delta

    def current(self, page: StudioPage) -> bool:
        """A page is current while its inputs and the stamps of the files it read stay the same."""
        return page.matches(self.inputs(), record_store.file_stamp)

    def _page(self, query: str, slot: _QuerySlot, cause: str, *, started: float = math.inf,
              deadline: float = math.inf) -> StudioPage | PendingRefresh:
        """Check each page once. Only a bounded refresh can leave a render running."""
        bounded = math.isfinite(deadline)
        if not bounded and query == START_QUERY:
            self.readers.start_order.need(StartJob.STUDIO)
        keep_until = (time.monotonic() + _watch_settings().whole("page_request_timeout_seconds")
                      if bounded else -math.inf)

        def acceptable(page: StudioPage) -> bool:
            if record_store.list_view() != record_store.current_list_view():
                # A List stop changed the view. The request discards this page and reads again.
                return True
            now = time.monotonic()
            if now >= deadline:
                return False
            if started <= page.rendered_at <= now and page.shows_saves(self.inputs()):
                with self._lock:
                    includes_saves = page.rendered_at >= self.readers.saved_at
                if includes_saves:
                    return True
            return time.monotonic() < deadline and self.current(page)

        checked: StudioPage | None = None
        while True:
            with self._lock:
                if self._slots.get(query) is not slot:
                    slot = self._read_slot(query)
                if bounded:
                    slot.keep_until = max(slot.keep_until, keep_until)
                if bounded and slot.failure is not None and started <= slot.failure.started:
                    raise slot.failure.error
                kept, pending = slot.page, slot.rendering
            if kept is not None and kept is not checked:
                # A browser refresh renders a page past its clock age.
                needs_render = (bounded and kept.rendered_at < started
                                and (pending is not None or started > self.clock_deadline(kept, clock_seconds())))
                if not needs_render and acceptable(kept):
                    return kept
                checked = kept
            if self._stop.is_set():
                raise StudioClosed("Studio cache is closed")
            if pending is None:
                owned: Future[StudioPage] = Future()
                with self._lock:
                    # The slot can expire or be dropped during the page check.
                    if self._slots.get(query) is not slot:
                        continue
                    if slot.rendering is not None or slot.page is not kept:
                        continue
                    if self._stop.is_set():
                        raise StudioClosed("Studio cache is closed")
                    slot.rendering = owned
                if not bounded:
                    candidate = self._publish(slot, query, owned, cause)
                    if not math.isfinite(started) or acceptable(candidate):
                        return candidate
                    checked = candidate
                    continue
                pending = owned
                worker = threading.Thread(target=self._publish_refresh, args=(slot, query, owned),
                                          name="studio-refresh", daemon=True)
                try:
                    worker.start()
                except RuntimeError as error:
                    with self._lock:
                        slot.rendering = None
                    owned.set_exception(error)
                    raise
            if bounded:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not wait((pending,), timeout=remaining).done:
                    return self._clock.pending(started)
            candidate = pending.result()
            if candidate is not checked and acceptable(candidate):
                return candidate
            if time.monotonic() >= deadline:
                return self._clock.pending(started)
            checked = candidate

    def _publish_refresh(self, slot: _QuerySlot, query: str, owned: Future[StudioPage]) -> None:
        # The tab shows the page before the restart, so its refresh is a start job too.
        if (slot.page is not None and slot.page.inherited
                and not self.readers.start_order.wait_turn(StartJob.STUDIO)):
            with self._lock:
                slot.rendering = None
            owned.set_exception(StudioClosed("Studio cache is closed"))
            return
        try:
            _ = self._publish(slot, query, owned, "read")
        except Exception:
            # _publish gives the error to all readers through the future.
            logging.getLogger(__name__).exception("Studio refresh failed")

    def render_history(self) -> tuple[float, int]:
        """Return the median build time and the number of successful renders in the sample."""
        with self._lock:
            times = tuple(self._recent_times)
        return (median(times), len(times)) if times else (0.0, 0)

    @full_cleanup.PAGE_SERVER.work()
    def _publish(self, slot: _QuerySlot, query: str, owned: Future[StudioPage], cause: str) -> StudioPage:
        slots: int | None = None
        # The start time comes before the first input read. A save that ended before it is on the page.
        started = time.monotonic()
        self.readers.studio.last_build = started
        try:
            slots, limit = query_slots(), render_byte_limit()
            cpu = time.thread_time()

            def render() -> tuple[StudioInputs, StudioSources, bytes]:
                inputs = self.inputs()
                with staff.supplied_snapshot(inputs.members), recorded_reads(inputs) as stamps:
                    return inputs, stamps, self.build(query)

            # A save can replace the Change Review list during this render. The render then runs one more time,
            # because the page read after the save can share its result.
            inputs, stamps, body = record_store.stable_list_read(lambda: record_store.read_again_after_change(render))
            body = settings_page.with_theme(body, inputs.theme)
            etag = f'W/"{uuid4().hex}"'
            marker = f'data-page-facts data-studio-etag="{html.escape(etag, quote=True)}"'
            body = body.replace(b'data-page-facts data-read-at=', f'{marker} data-read-at='.encode(), 1)
            # A navigation has no measured viewport yet. Use the table's minimum window.
            screen = _screen(body, record_table.MIN_WINDOW_ROWS)
            # Keep the selected Review copies without retaining the whole publication.
            page = StudioPage(body, gzip.compress(body, compresslevel=1, mtime=0), etag,
                              replace(inputs, publication=None, held_unlinks={}), stamps,
                              started, time.monotonic() - started, screen, pending=tuple(stamps.pending),
                              folders=stamps.folders, reviews=stamps.reviews)
            if self.report is not None:
                cpu_seconds = time.thread_time() - cpu
                with self._lock:
                    self._renders += 1
                    count = self._renders
                seconds = page.render_seconds
                self.report(f"Studio render {count} of {_shown_query(query)}: {seconds:.2f} s, CPU {cpu_seconds:.2f} s ({cause})")
        except BaseException as error:
            with self._lock:
                slot.rendering = None
                slot.failure = RenderFailure(started, error)
                if slots is not None:
                    self._trim_slots(slots)
            owned.set_exception(error)
            self._finish_start_render(query)
            raise
        with self._lock:
            slot.rendering = None
            slot.failure = None
            kept = slot.page
            # A tab with a page of the old code needs the full page, because the page program can be new.
            history = () if kept is None or kept.inherited else (PreviousStudioRender(kept.etag, kept.body, kept.rendered_at), *kept.history)
            page = replace(page, stamps=self._shared_stamps(stamps), history=history)
            slot.page = page
            self._recent_times.append(page.render_seconds)
            slot.deltas.clear()
            self._trim_slots(slots)
            self._trim_renders(limit)
            page = self._slots.get(query, slot).page or page
        owned.set_result(page)
        self._finish_start_render(query)
        return page

    def _finish_start_render(self, query: str) -> None:
        """Let the next start job run, also after a failed render."""
        if query == START_QUERY:
            self.readers.start_order.finish(StartJob.STUDIO)

    def wake_worker(self) -> None:
        self.readers.studio.ready.set()

    def _save_waits(self) -> bool:
        """A save ended that the worker did not compare with the start page."""
        with self._lock:
            return self._saves == 0 and self.readers.saves != self._compared_saves

    def _warm(self) -> None:
        """Render the start query at the start, after a save, and after changes while no browser reads Studio.

        The refresh of an open tab renders every other version.
        """
        last_failure = ''
        if self.warm_start:
            with self._lock:
                _ = self._slot(START_QUERY)
        ready = self.readers.studio.ready
        while not self._stop.is_set():
            try:
                self._warm_once()
                due = self._next_pass()
                last_failure = ''
            except Exception as error:
                due = time.monotonic() + self.interval
                failure = ' '.join(str(error).splitlines())
                if failure != last_failure:
                    logging.getLogger(__name__).warning('Studio page render: %s', failure)
                    last_failure = failure
            _ = ready.wait(None if math.isinf(due) else max(0, due - time.monotonic()))
            ready.clear()

    def _next_pass(self) -> float:
        """Return the time of the next work if nothing wakes the worker earlier."""
        with self._lock:
            start = self._slots.get(START_QUERY)
            read = min((slot.read_at for query, slot in self._slots.items()
                        if query != START_QUERY and slot.rendering is None), default=math.inf)
        due = math.inf if math.isinf(read) else read + warm_minutes() * 60
        if start is None:
            return due
        if start.page is None or start.page.inherited:
            return min(due, self._start_tried + clock_seconds())
        if self._save_waits():
            # Review wakes the worker when its check of the save ends. The interval covers a check that never ends.
            return min(due, time.monotonic() + (self.interval if self.defer_comparison() else 0))
        return min(due, self._quiet_check())

    def _quiet_check(self) -> float:
        """Return the time of the next check for changes while no browser reads Studio."""
        reader = self.readers.studio
        return max(self._checked, reader.last_read, reader.last_build) + idle_build_seconds()

    def _retire_filters(self) -> None:
        window, now = warm_minutes() * 60, time.monotonic()
        with self._lock:
            # The start query stays, so the first read after a quiet time finds its page.
            for query in [query for query, slot in self._slots.items()
                          if query != START_QUERY and now - slot.read_at >= window and slot.rendering is None]:
                del self._slots[query]

    def _warm_once(self) -> None:
        with self._lock:
            # A pass with no query reads no settings.
            if not self._slots:
                return
        self._retire_filters()
        with self._lock:
            start = self._slots.get(START_QUERY)
        if start is None:
            return
        now = time.monotonic()
        if start.page is None or start.page.inherited:
            # A failed start render tries again at the clock age.
            if now < self._start_tried + clock_seconds():
                return
            if not self.readers.start_order.wait_turn(StartJob.STUDIO):
                return
            self._start_tried = time.monotonic()
            cause = "start"
        elif self._save_waits():
            if self.defer_comparison():
                return
            # A save after this point asks for one more comparison.
            with self._lock:
                self._compared_saves = self.readers.saves
            cause = "save"
        elif now >= self._quiet_check():
            self._checked = now
            cause = self.readers.studio.idle_cause()
        else:
            return
        # This renders only if the inputs or the sources of the kept page changed.
        _ = self._page(START_QUERY, start, cause)

    def read_new_view(self) -> None:
        """Render the start page after a List stop changed the view. A page load at this time shares the render.

        The Review worker calls this before its own build, because a build beside a render doubles the time of both.
        """
        with self._lock:
            start = self._slots.get(START_QUERY)
        if start is None or start.page is None:
            return
        try:
            _ = self._page(START_QUERY, start, "new List view", started=-math.inf)
        except StudioClosed:
            return
        except Exception as error:  # The next page load renders again and shows its own fault.
            logging.getLogger(__name__).warning("Studio page of the new List view: %s", " ".join(str(error).splitlines()))

    def clock_deadline(self, page: StudioPage, clock: float) -> float:
        return page.rendered_at + clock - page.render_seconds - self.interval
