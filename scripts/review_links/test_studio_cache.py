"""Test that the Studio page cache serves a kept page only while its inputs stay the same."""
from __future__ import annotations

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import replace
import os
import re
import struct
import subprocess
import sys
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, call, patch
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import record_store, staff
from scripts.review_links import serve, settings_page, studio_cache

ZONE = ZoneInfo("America/New_York")


class Inputs:
    """Hold the non-List inputs that a test changes."""

    def __init__(self) -> None:
        self.members: staff.StaffSnapshot = staff.StaffSnapshot(())
        self.zone: ZoneInfo = ZONE
        self.reviews: str = "first version"

    def read(self) -> studio_cache.StudioInputs:
        return studio_cache.StudioInputs(self.members, self.zone, self.reviews, settings_page.SystemTheme())


class Renderer:
    """Count renders and name one List file as a source of each render."""

    def __init__(self, record: Path) -> None:
        self.record: Path = record
        self.renders: int = 0
        self.queries: list[str] = []
        self.failure: Exception | None = None
        self.rendered: threading.Event = threading.Event()
        # A test clears this to hold a render until it sets it again.
        self.go: threading.Event = threading.Event()
        self.go.set()
        self.started: threading.Event = threading.Event()

    def build(self, query: str) -> bytes:
        text = self.record.read_text(encoding="utf-8")
        self.started.set()
        _ = self.go.wait(10)
        if self.failure is not None:
            raise self.failure
        self.renders += 1
        self.queries.append(query)
        self.rendered.set()
        return f"{query}:{text}:{self.renders}".encode()


def write(path: Path, text: str) -> None:
    """Replace the file in one step, as the List writer does."""
    staged = path.with_suffix(".tmp")
    _ = staged.write_text(text, encoding="utf-8")
    _ = staged.replace(path)


@contextmanager
def periods(clock: float, warm_minutes: float = 60.0) -> Generator[None]:
    with (patch.object(studio_cache, "clock_seconds", return_value=clock),
          patch.object(studio_cache, "warm_minutes", return_value=warm_minutes)):
        yield


class StudioWatchFixtureCache(studio_cache.StudioPageCache):
    def check_once(self) -> None:
        self._warm_once()


class Fixture:
    """One List file, its renderer, the other inputs and a cache that reads them."""

    def __init__(self, folder: Path, *, interval: float = 1.0, warm_start: bool = True) -> None:
        self.record: Path = folder / "item.md"
        _ = self.record.write_text("first", encoding="utf-8")
        self.renderer: Renderer = Renderer(self.record)
        self.inputs: Inputs = Inputs()
        self.cache: StudioWatchFixtureCache = StudioWatchFixtureCache(
            self.renderer.build, self.inputs.read, interval=interval, warm_start=warm_start)


class StudioPageCacheTests(unittest.TestCase):
    def fixture(self, *, interval: float = 1.0, warm_start: bool = True) -> Fixture:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        made = Fixture(Path(folder.name), interval=interval, warm_start=warm_start)
        self.addCleanup(made.cache.close)
        return made

    @unittest.skipUnless(hasattr(os, "O_PATH"), "This system has no O_PATH.")
    def test_only_a_content_read_records_the_source_after_an_o_path_open(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "item.md"
            _ = path.write_bytes(b"first")
            with studio_cache.recorded_reads() as sources:
                os.close(os.open(path, os.O_PATH))
                self.assertNotIn(path, sources)
                self.assertEqual(path.read_bytes(), b"first")
                self.assertEqual(sources[path], record_store.file_stamp(path))

    def test_read_crossing_the_reader_deadline_wakes_the_worker(self) -> None:
        reader = studio_cache.PageReader()
        now = 0.0
        number = conf.ConfigRead.number

        def read_number(settings: conf.ConfigRead, key: str) -> float:
            nonlocal now
            now = 301
            return number(settings, key)

        with patch.object(time, "monotonic", side_effect=lambda: now):
            reader.read()
            reader.ready.clear()
            now = 299
            with patch.object(conf.ConfigRead, "number", read_number):
                reader.read()
            self.assertTrue(reader.ready.is_set())

    def test_a_new_item_makes_one_page_in_15_minutes_while_no_browser_reads_studio(self) -> None:
        case = self.fixture()
        lines: list[str] = []
        case.cache.report = lines.append
        now = 0.0
        with periods(60), patch.object(time, "monotonic", side_effect=lambda: now):
            _ = case.cache.read("")
            for minute in range(1, 45):
                now = 60.0 * minute
                if minute <= 30:
                    write(case.record, f"item of minute {minute}")
                case.cache.check_once()
                with self.subTest(minute=minute):
                    self.assertEqual(case.renderer.renders, 1 + min(minute // 15, 2))
            self.assertEqual([line.rpartition("(")[2] for line in lines],
                             ["read)", "no reader, 15 minutes)", "no reader, 15 minutes)"])
            now += 60
            # A check that finds no change renders nothing.
            case.cache.check_once()
            self.assertEqual(case.renderer.renders, 3)
            write(case.record, "new")
            self.assertEqual(self.loaded(case.cache.load("")), (":item of minute 30:3", "old"))
            _ = case.cache.refresh("", now, now + 60)
            self.assertEqual(self.loaded(case.cache.load("")), (":new:4", "current"))

    def test_an_open_tab_renders_each_new_version_at_its_own_refresh(self) -> None:
        case = self.fixture()
        now = 0.0

        def refresh() -> bytes:
            page = case.cache.refresh("", now, now + 60)
            assert isinstance(page, studio_cache.StudioPage)
            return page.body

        with periods(60), patch.object(time, "monotonic", side_effect=lambda: now):
            self.assertEqual(refresh(), b":first:1")
            count = 1
            for count in range(2, 12):
                for second in (5, 10):
                    write(case.record, f"change {count} {second}")
                    now += second - now % 15
                    case.cache.check_once()
                self.assertEqual(case.renderer.renders, count - 1)
                now += 5
                self.assertEqual(refresh(), f":change {count} 10:{count}".encode())
            # An unchanged page renders again only for its clock text.
            for _ in range(3):
                now += 15
                self.assertEqual(refresh(), f":change {count} 10:{count}".encode())
            now += 15
            self.assertEqual(refresh(), f":change {count} 10:{count + 1}".encode())

    def test_a_save_makes_one_page_for_each_open_tab(self) -> None:
        case = self.fixture()
        now = 0.0
        with periods(60), patch.object(time, "monotonic", side_effect=lambda: now):
            _ = case.cache.read("")
            now = 1.0
            with case.cache.saving():
                write(case.record, "saved")
            case.cache.check_once()
            for now in (1.0, 2.0, 16.0):
                page = case.cache.refresh("", now, now + 60)
                assert isinstance(page, studio_cache.StudioPage)
                self.assertEqual(page.body, b":saved:2")

    def test_a_second_read_serves_the_kept_page_and_its_gzip_copy(self) -> None:
        case = self.fixture()
        with periods(60):
            first = case.cache.read("")
            second = case.cache.read("")
        self.assertIs(second, first)
        self.assertEqual(second.etag, first.etag)
        self.assertEqual(case.renderer.renders, 1)
        self.assertTrue(first.gzip_body.startswith(b"\x1f\x8b"))

    def test_each_query_keeps_its_own_page(self) -> None:
        case = self.fixture()
        with periods(60):
            self.assertEqual(case.cache.read("").body, b":first:1")
            self.assertEqual(case.cache.read("show=answered").body, b"show=answered:first:2")
            self.assertEqual(case.cache.read("").body, b":first:1")

    def test_queries_share_a_source_map_until_a_source_changes(self) -> None:
        case = self.fixture()
        first = case.cache.read("")
        other = case.cache.read("show=answered")
        self.assertIs(first.stamps, other.stamps)
        write(case.record, "second")
        updated = case.cache.read("show=answered")
        self.assertNotEqual(first.stamps, updated.stamps)
        self.assertIs(case.cache.read("").stamps, updated.stamps)

    def test_byte_limit_releases_the_prior_render_before_the_current_page(self) -> None:
        case = self.fixture()
        first = case.cache.read("")
        limit = len(first.body) + len(first.gzip_body)
        with patch.object(studio_cache, "render_byte_limit", return_value=limit):
            write(case.record, "first")
            fresh = case.cache.read("")
            self.assertIsNot(fresh, first)
            self.assertIs(fresh.previous, studio_cache.NoPreviousStudioRender.FIRST_RENDER)
            self.assertIs(case.cache.read(""), fresh)

        with patch.object(studio_cache, "render_byte_limit", return_value=limit + 2 * len(first.body)):
            pages = [fresh]
            for generation in range(3):
                with self.subTest(generation=generation):
                    write(case.record, "first")
                    current = case.cache.read("")
                    expected = tuple(studio_cache.PreviousStudioRender(page.etag, page.body)
                                     for page in reversed(pages[-2:]))
                    pages.append(current)
                    self.assertEqual(current.history, expected)
                    self.assertIs(case.cache.read(""), current)

    def test_page_larger_than_the_byte_limit_is_served_and_not_retained(self) -> None:
        case = self.fixture()
        with patch.object(studio_cache, "render_byte_limit", return_value=1):
            first = case.cache.read("")
            self.assertEqual(first.body, b":first:1")
            self.assertEqual(case.cache.read("").body, b":first:2")

    def test_the_cache_reports_each_missing_limit(self) -> None:
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, {"CONF_DIR": str(config)}):
            settings = conf.path("review_links")
            for key in ("studio_cache_query_slots", "studio_cache_render_bytes"):
                with self.subTest(key=key):
                    _ = write_config_fixture(settings)
                    kept = [line for line in settings.read_text().splitlines() if not line.startswith(f"{key}=")]
                    write(settings, "\n".join(kept) + "\n")
                    case = self.fixture()
                    with self.assertRaisesRegex(conf.Unusable, rf"review_links\.conf: {key}='<missing>'"):
                        _ = case.cache.read("")

    def test_the_worker_reuses_settings_until_the_next_config_write(self) -> None:
        case = self.fixture()
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, {"CONF_DIR": str(config)}):
            settings = conf.path("review_links")
            _ = write_config_fixture(settings, "studio_cache_clock_seconds=3600\n")
            with patch.object(conf, "read", wraps=conf.read) as read:
                _ = case.cache.read("")
                case.cache.check_once()
                case.cache.check_once()
                read.assert_called_once()
                write(settings, settings.read_text().replace("studio_cache_clock_seconds=3600",
                                                             "studio_cache_clock_seconds=5"))
                case.cache.check_once()
                self.assertEqual(read.call_count, 2)
                self.assertEqual(studio_cache.clock_seconds(), 5)

    def test_the_query_cap_drops_the_least_recent_read_and_keeps_the_start_page(self) -> None:
        case = self.fixture()
        with (patch.object(studio_cache, "query_slots", return_value=3),
              patch.object(time, "monotonic", return_value=1.0)):
            start = case.cache.read(studio_cache.START_QUERY)
            answered = case.cache.read("show=answered")
            parked = case.cache.read("show=parked")
            self.assertIs(case.cache.read("show=answered"), answered)
            working = case.cache.read("show=working")
            self.assertIs(case.cache.read(studio_cache.START_QUERY), start)
            self.assertIs(case.cache.read("show=answered"), answered)
            self.assertIs(case.cache.read("show=working"), working)
            self.assertIsNot(case.cache.read("show=parked"), parked)

    def test_a_dropped_query_renders_the_same_page_again(self) -> None:
        case = self.fixture()

        def build(query: str) -> bytes:
            return case.renderer.build(query).rpartition(b":")[0]

        cache = studio_cache.StudioPageCache(build, case.inputs.read)
        with patch.object(studio_cache, "query_slots", return_value=2):
            _ = cache.read(studio_cache.START_QUERY)
            first = cache.read("show=answered")
            _ = cache.read("show=parked")
            fresh = cache.read("show=answered")
        self.assertEqual(case.renderer.queries, [studio_cache.START_QUERY, "show=answered", "show=parked", "show=answered"])
        self.assertEqual(fresh.body, first.body)
        self.assertEqual(fresh.gzip_body, first.gzip_body)
        self.assertNotEqual(fresh.etag, first.etag)
        self.assertIs(fresh.previous, studio_cache.NoPreviousStudioRender.FIRST_RENDER)

    def test_the_query_cap_keeps_a_rendering_slot_and_trims_after_a_render(self) -> None:
        case = self.fixture()
        parked: list[studio_cache.StudioPage] = []

        def build(query: str) -> bytes:
            if query == "show=answered":
                parked.append(case.cache.read("show=parked"))
            return case.renderer.build(query)

        with patch.object(studio_cache, "query_slots", return_value=2):
            start = case.cache.read(studio_cache.START_QUERY)
            with patch.object(case.cache, "build", side_effect=build):
                answered = case.cache.read("show=answered")
            self.assertIs(case.cache.read("show=answered"), answered)
            self.assertEqual(case.renderer.queries, [studio_cache.START_QUERY, "show=parked", "show=answered"])
            self.assertIs(case.cache.read(studio_cache.START_QUERY), start)
            self.assertIsNot(case.cache.read("show=parked"), parked[0])

    def test_a_read_keeps_its_render_after_the_warm_pass_drops_its_slot(self) -> None:
        case = self.fixture()
        page = case.cache._page  # pyright: ignore[reportPrivateUsage]
        warm = case.cache._warm_once  # pyright: ignore[reportPrivateUsage]

        def expire_then_read(query: str, slot: studio_cache._QuerySlot, cause: str,  # pyright: ignore[reportPrivateUsage]
                             **timing: float) -> studio_cache.StudioPage | studio_cache.PendingRefresh:
            with patch.object(time, "monotonic", return_value=301.0):
                warm()
                return page(query, slot, cause, **timing)

        with periods(60, warm_minutes=5):
            with (patch.object(time, "monotonic", return_value=0.0),
                  patch.object(case.cache, "_page", side_effect=expire_then_read)):
                first = case.cache.read("show=answered")
            self.assertIs(case.cache.read("show=answered"), first)
        self.assertEqual(case.renderer.queries, ["show=answered"])

    def test_a_cap_of_one_keeps_the_start_page_and_serves_other_queries(self) -> None:
        case = self.fixture()

        def build(query: str) -> bytes:
            self.assertIs(case.cache.read(studio_cache.START_QUERY), start)
            return case.renderer.build(query)

        with patch.object(studio_cache, "query_slots", return_value=1):
            start = case.cache.read(studio_cache.START_QUERY)
            with patch.object(case.cache, "build", side_effect=build):
                first = case.cache.read("show=answered")
                self.assertIsNot(case.cache.read("show=answered"), first)
        self.assertEqual(case.renderer.queries, [studio_cache.START_QUERY, "show=answered", "show=answered"])

    def test_a_list_write_makes_the_next_read_render_again(self) -> None:
        case = self.fixture()
        with periods(60):
            first = case.cache.read("")
            write(case.record, "second")
            page = case.cache.read("")
            case.cache.close()
        self.assertEqual(page.body, b":second:2")
        self.assertIs(first.previous, studio_cache.NoPreviousStudioRender.FIRST_RENDER)
        self.assertIs(first.delta, first.previous)
        self.assertEqual(page.previous, studio_cache.PreviousStudioRender(first.etag, first.body))
        self.assertIs(page.delta, studio_cache.NoStudioDelta.ROWS_UNAVAILABLE)

    def test_source_watch_reuses_resolved_parents(self) -> None:
        case = self.fixture()
        root = case.record.parent.resolve()
        actual = root / "actual"
        nested = actual / "nested"
        nested.mkdir(parents=True)
        link = root / "link"
        link.symlink_to(actual, target_is_directory=True)
        source = link / "nested" / "item.md"
        other = source.with_name("other.md")
        checked: list[Path] = []
        readlink = Path.readlink

        def record_readlink(path: Path) -> Path:
            checked.append(path)
            return readlink(path)

        with patch.object(Path, "readlink", record_readlink):
            directories = studio_cache.source_directories(
                {path: record_store.MISSING_STAMP for path in (source, other)}, ())

        direct = studio_cache.source_directories(
            {nested / path.name: record_store.MISSING_STAMP for path in (source, other)}, ())
        self.assertNotIn(link.name, direct[root].anchors)
        direct[root].anchors.add(link.name)
        self.assertEqual(directories, direct)
        self.assertEqual(directories[nested].files, {source.name, other.name})
        self.assertEqual([path for path in checked if path.is_relative_to(root)], [link])

    def test_source_watch_follows_the_parent_of_a_missing_link_target(self) -> None:
        root = self.fixture().record.parent.resolve()
        actual = root / "actual"
        actual.mkdir()
        link = root / "link"
        link.symlink_to(actual / "missing" / "nested", target_is_directory=True)
        source = link / "item.md"

        directories = studio_cache.source_directories({source: record_store.MISSING_STAMP}, ())

        self.assertIn(link.name, directories[root].anchors)
        self.assertIn("missing", directories[actual].anchors)

    def test_source_watch_follows_a_file_link_in_a_scanned_folder(self) -> None:
        case = self.fixture()
        root = case.record.parent.resolve()
        nested = root / "nested"
        nested.mkdir()
        target = nested / "item.md"
        _ = target.write_text("linked source")
        link = root / "link.md"
        link.symlink_to(target)
        stamps = {root / f"item-{index}.md": record_store.MISSING_STAMP for index in range(20)}
        stamps[link] = record_store.file_stamp(link)

        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, {"CONF_DIR": str(config)}):
            settings = conf.path("review_links")
            for overrides, checks_each_link in (("", False), ("source_link_scan_entries=1\n", True)):
                with self.subTest(checks_each_link=checks_each_link):
                    _ = write_config_fixture(settings, overrides)
                    with patch.object(os.path, "islink", wraps=os.path.islink) as check:
                        directories = studio_cache.source_directories(stamps, ())
                    self.assertEqual(call(str(link)) in check.call_args_list, checks_each_link)
                    self.assertIn(link.name, directories[root].anchors)
                    self.assertIn(target.name, directories[nested].files)

    def test_source_watch_follows_a_dangling_link_created_before_registration(self) -> None:
        case = self.fixture()
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        watch = reader.subscribe()
        root = case.record.parent.resolve()
        sources = root / "sources"
        targets = root / "targets"
        sources.mkdir()
        targets.mkdir()
        link = sources / "link.md"
        target = targets / "target.md"
        stamps = {sources / f"item-{index}.md": record_store.MISSING_STAMP for index in range(20)}
        stamps[link] = record_store.MISSING_STAMP
        add = reader._add  # pyright: ignore[reportPrivateUsage]

        def register(fd: int, path: bytes, events: int) -> int:
            if path == os.fsencode(sources) and not link.is_symlink():
                link.symlink_to(target)
            return add(fd, path, events)

        with patch.object(reader, "_add", side_effect=register):
            self.assertTrue(watch.follow(stamps))

        self.assertTrue(link.is_symlink())
        self.assertEqual(record_store.file_stamp(link), record_store.MISSING_STAMP)
        watch.ready.clear()
        write(target, "new source")
        self.assertTrue(watch.ready.wait(1), "Creating the link target did not wake the source watch.")

    def test_a_partial_registration_keeps_the_watch_on_its_stamp_poll(self) -> None:
        case = self.fixture()
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        watch = reader.subscribe()
        blocked = os.fsencode(case.record.parent.resolve())

        def register(_fd: int, path: bytes, _mask: int) -> int:
            return -1 if path == blocked else 1

        with patch.object(reader, "_add", side_effect=register):
            _ = watch.follow({case.record: record_store.file_stamp(case.record)})
        self.assertFalse(watch.armed.is_set())
        with patch.object(watch.ready, "wait") as wait:
            watch.pause(0.05)
        wait.assert_called_once_with(0.05)

    def test_source_watch_requests_file_events_when_any_subscriber_needs_them(self) -> None:
        case = self.fixture()
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        ancestor, file_watch = reader.subscribe(), reader.subscribe()
        root = case.record.parent.resolve()
        nested = root / "nested"
        nested.mkdir()
        masks: dict[bytes, int] = {}
        file_changes = 0x00000002 | 0x00000004 | 0x00000008

        def register(_fd: int, path: bytes, events: int) -> int:
            masks[path] = events
            return 1

        with patch.object(reader, "_add", side_effect=register):
            _ = ancestor.follow({}, (nested / "item.md",))
            self.assertFalse(masks[os.fsencode(root)] & file_changes)
            self.assertEqual(masks[os.fsencode(nested)] & file_changes, file_changes)
            _ = file_watch.follow({}, (case.record,))
            self.assertEqual(masks[os.fsencode(root)] & file_changes, file_changes)

    def test_source_watch_drops_file_events_after_the_last_file_subscriber(self) -> None:
        case = self.fixture()
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        ancestor, file_watch, other_file_watch = (reader.subscribe() for _ in range(3))
        root = case.record.parent.resolve()
        nested = root / "nested"
        nested.mkdir()
        fdinfo = Path(f"/proc/self/fdinfo/{reader._fd}")  # pyright: ignore[reportPrivateUsage]
        if not fdinfo.is_file():
            self.skipTest("The kernel watch masks are unavailable.")
        file_changes = 0x00000002 | 0x00000004 | 0x00000008

        def root_mask() -> int:
            inode = root.stat().st_ino
            for line in fdinfo.read_text().splitlines():
                if line.startswith("inotify "):
                    fields = dict(word.split(":", 1) for word in line.split()[1:])
                    if int(fields["ino"], 16) == inode:
                        return int(fields["mask"], 16)
            self.fail("The root directory needs an ancestor watch.")

        _ = ancestor.follow({}, (nested / "item.md",))
        _ = file_watch.follow({}, (case.record,))
        _ = other_file_watch.follow({}, (root / "other.md",))
        self.assertEqual(root_mask() & file_changes, file_changes)
        _ = file_watch.follow({})
        self.assertEqual(root_mask() & file_changes, file_changes)
        _ = other_file_watch.follow({})
        self.assertFalse(root_mask() & file_changes)

    def test_a_new_watch_descriptor_reports_a_changed_registration(self) -> None:
        case = self.fixture()
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        watch = reader.subscribe()
        directory = os.fsencode(case.record.parent.resolve())
        descriptor = 2

        def register(_fd: int, path: bytes, _mask: int) -> int:
            return descriptor if path == directory else 1

        stamps = {case.record: record_store.file_stamp(case.record)}
        with patch.object(reader, "_add", side_effect=register):
            self.assertTrue(watch.follow(stamps))
            self.assertFalse(watch.follow(stamps))
            descriptor = 3
            self.assertTrue(watch.follow(stamps))

    def test_source_watch_reports_a_missing_source_folder_and_a_retargeted_link(self) -> None:
        case = self.fixture()
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        root = case.record.parent
        route = root / "route"
        route.mkdir()
        (root / "old").mkdir()
        (root / "new" / "nested").mkdir(parents=True)
        intermediate = route / "current"
        intermediate.symlink_to("../old", target_is_directory=True)
        alias = root / "alias"
        alias.symlink_to("route/current/nested", target_is_directory=True)

        def make_folder() -> None:
            (root / "later").mkdir()

        def retarget() -> None:
            replacement = route / "replacement"
            replacement.symlink_to("../new", target_is_directory=True)
            _ = replacement.replace(intermediate)

        for path, change in ((root / "later" / "item.md", make_folder), (alias / "item.md", retarget)):
            with self.subTest(change=change.__name__):
                watch = reader.subscribe()
                self.assertTrue(watch.follow({path: record_store.MISSING_STAMP}))
                self.assertTrue(watch.armed.is_set())
                watch.ready.clear()
                watch.rearm.clear()
                change()
                self.assertTrue(watch.ready.wait(2))
                self.assertTrue(watch.rearm.is_set())

    def test_inotify_overflow_wakes_all_source_subscribers(self) -> None:
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest("inotify is unavailable.")
        self.addCleanup(reader.close)
        watches = reader.subscribe(), reader.subscribe()
        # The kernel sends IN_Q_OVERFLOW with no watch descriptor or name.
        reader.dispatch(struct.pack("=iIII", -1, 0x00004000, 0, 0))
        for watch in watches:
            self.assertTrue(watch.ready.is_set())
            self.assertTrue(watch.rearm.is_set())

    def test_without_inotify_the_watcher_selects_stamp_polling(self) -> None:
        with patch.object(ctypes, "CDLL", side_effect=OSError("inotify failed")):
            self.assertIs(studio_cache.SourceWatcher.open(), studio_cache.StampPolling.ACTIVE)

    def test_a_new_file_in_a_read_folder_makes_the_next_read_render_again(self) -> None:
        case = self.fixture()
        listed: list[list[str]] = []

        def build(query: str) -> bytes:
            listed.append(sorted(os.listdir(case.record.parent)))
            return case.renderer.build(query)

        cache = studio_cache.StudioPageCache(build, case.inputs.read)
        with periods(60):
            _ = cache.read("")
            _ = cache.read("")
            write(case.record.parent / "other.md", "new")
            _ = cache.read("")
        self.assertEqual(listed, [["item.md"], ["item.md", "other.md"]])

    def test_a_staff_zone_or_review_change_makes_the_next_read_render_again(self) -> None:
        case = self.fixture()
        member = staff.StaffRow(staff.StaffId("keeper"), "producer", "morty", staff.StaffRoot(),
                                current_session=staff.StaffId("session"))
        changes = (lambda: setattr(case.inputs, "members", staff.StaffSnapshot((member,))),
                   lambda: setattr(case.inputs, "zone", ZoneInfo("Europe/Berlin")),
                   lambda: setattr(case.inputs, "reviews", "second version"))
        with periods(60):
            _ = case.cache.read("")
            for count, change in enumerate(changes, start=2):
                change()
                self.assertEqual(case.cache.read("").body, f":first:{count}".encode())

    def test_a_review_rebuild_with_the_same_version_keeps_the_page(self) -> None:
        case = self.fixture()
        with periods(60):
            first = case.cache.read("")
            # A rebuild publishes new objects with the same version.
            case.inputs.reviews = "".join(["first", " version"])
            self.assertIs(case.cache.read(""), first)
        self.assertEqual(case.renderer.renders, 1)

    def test_a_read_serves_a_page_past_its_clock_age_without_a_render(self) -> None:
        case = self.fixture()
        with periods(0):
            first = case.cache.read("")
            self.assertIs(case.cache.read(""), first)
        self.assertEqual(case.renderer.renders, 1)

    def test_the_background_worker_renders_the_start_query_before_any_read(self) -> None:
        case = self.fixture(interval=0.01)
        with periods(60):
            case.cache.start()
            self.assertTrue(case.renderer.rendered.wait(10))
            page = case.cache.read("")
            case.cache.close()
        self.assertEqual(page.body, b":first:1")
        self.assertEqual(case.renderer.queries, [""])

    def test_a_worker_without_warm_start_renders_and_reads_no_settings_before_a_read(self) -> None:
        case = self.fixture(interval=0.01, warm_start=False)
        with (patch.object(studio_cache, "clock_seconds", return_value=60.0) as clock,
              patch.object(studio_cache, "warm_minutes", return_value=60.0) as warm):
            case.cache.start()
            self.assertFalse(case.renderer.rendered.wait(0.2))
            case.cache.close()
        self.assertEqual(case.renderer.queries, [])
        self.assertEqual((clock.call_count, warm.call_count), (0, 0))

    def test_a_read_during_a_clock_age_refresh_gets_the_kept_page(self) -> None:
        case = self.fixture()
        with periods(0):
            kept = case.cache.read("show=answered")
            case.renderer.go.clear()
            case.renderer.started.clear()
            now = time.monotonic()
            # The refresh leaves its render running.
            self.assertIsInstance(case.cache.refresh("show=answered", now, now + 0.05), studio_cache.PendingRefresh)
            self.assertTrue(case.renderer.started.wait(10))
            self.assertIs(case.cache.read("show=answered"), kept)
            case.renderer.go.set()
            # A later start time asks for one more render when the first render is already done.
            renewed = case.cache.refresh("show=answered", now, time.monotonic() + 10)
        assert isinstance(renewed, studio_cache.StudioPage)
        self.assertEqual(renewed.previous, studio_cache.PreviousStudioRender(kept.etag, kept.body))

    def test_a_read_ends_when_a_list_stop_changes_the_view(self) -> None:
        case = self.fixture()
        view = record_store.ListView()
        self.addCleanup(record_store.show_lists_from(lambda: view))

        def inputs() -> studio_cache.StudioInputs:
            return replace(case.inputs.read(), revision=repr(record_store.list_view()))

        def build(query: str) -> bytes:
            nonlocal view
            body = case.renderer.build(query)
            self.assertLess(case.renderer.renders, 5, "The read does not end.")
            view = record_store.ListView(released=case.record.parent)
            return body

        cache = studio_cache.StudioPageCache(build, inputs)
        page = record_store.stable_list_read(lambda: cache.read(""))
        self.assertEqual(page.inputs.revision, repr(view))
        self.assertEqual(case.renderer.renders, 2)

    def test_the_start_page_of_a_new_list_view_is_ready_for_the_next_load(self) -> None:
        case = self.fixture()
        view = record_store.ListView()
        self.addCleanup(record_store.show_lists_from(lambda: view))
        cache = studio_cache.StudioPageCache(
            case.renderer.build, lambda: replace(case.inputs.read(), revision=repr(record_store.list_view())))
        # No page and no reader: the server renders nothing.
        cache.read_new_view()
        self.assertEqual(case.renderer.renders, 0)
        _ = cache.load("")
        view = record_store.ListView(released=case.record.parent)
        record_store.stable_list_read(cache.read_new_view)
        record_store.stable_list_read(cache.read_new_view)
        self.assertEqual(case.renderer.renders, 2)
        lines: list[str] = []
        cache.report = lines.append
        page = cache.load("")
        assert isinstance(page, studio_cache.StudioPage)
        self.assertEqual(page.inputs.revision, repr(view))
        self.assertEqual(case.renderer.renders, 2)
        self.assertIn("(kept page)", lines[0])

    def test_a_failed_render_of_a_new_list_view_does_not_stop_the_review_worker(self) -> None:
        case = self.fixture()
        revision = "first"
        cache = studio_cache.StudioPageCache(
            case.renderer.build, lambda: replace(case.inputs.read(), revision=revision))
        _ = cache.load("")
        revision, case.renderer.failure = "second", OSError("The render fails.")
        with self.assertLogs(studio_cache.__name__, level="WARNING") as logs:
            cache.read_new_view()
        self.assertIn("The render fails.", logs.output[0])

    def pending_read(self, case: Fixture, query: str = "") -> str:
        case.renderer.go.clear()
        self.addCleanup(case.renderer.go.set)
        now = time.monotonic()
        result = case.cache.refresh(query, now, now)
        assert isinstance(result, studio_cache.PendingRefresh)
        self.assertTrue(case.renderer.started.wait(10))
        future = case.cache._slots[query].rendering  # pyright: ignore[reportPrivateUsage]
        assert future is not None
        case.renderer.go.set()
        _ = future.exception(timeout=10)
        return result.header

    def test_invalid_refresh_headers_begin_a_new_read(self) -> None:
        case = self.fixture()
        other = self.pending_read(self.fixture())
        server = self.pending_read(case).partition(":")[0]
        for header in (other, f"{server}:nan", f"{server}:-inf", f"{server}:bad", f"{server}:1e99"):
            with self.subTest(header=header):
                write(case.record, header)
                now = time.monotonic()
                page = case.cache.refresh("", now, now + 10, header)
                assert isinstance(page, studio_cache.StudioPage)
                self.assertIn(header.encode(), page.body)

    def test_idle_studio_builds_only_after_a_browser_save_ends(self) -> None:
        for fails in (False, True):
            with self.subTest(fails=fails), periods(60):
                case = self.fixture()
                cache = case.cache
                self.assertEqual(cache.read("").body, b":first:1")
                reader = cache.readers.studio
                reader.last_read -= 600
                reader.ready.clear()
                case.renderer.started.clear()
                waiting = threading.Event()
                wait_for_signal = reader.ready.wait

                def worker_wait(delay: float) -> bool:
                    waiting.set()
                    return wait_for_signal(min(delay, 1))

                with patch.object(reader.ready, "wait", worker_wait):
                    cache.start()
                    try:
                        self.assertTrue(waiting.wait(1))
                        waiting.clear()
                        with self.assertRaises(OSError) if fails else nullcontext():
                            with cache.saving():
                                write(case.record, "saved")
                                cache.before_save_reply()
                                cache.wake_worker()  # Review publishes a snapshot.
                                self.assertTrue(waiting.wait(1))
                                self.assertFalse(case.renderer.started.is_set())
                                self.assertFalse(reader.active())
                                waiting.clear()
                                if fails:
                                    raise OSError("Delivery failed after the write.")
                        self.assertTrue(waiting.wait(1))
                        self.assertFalse(reader.active())
                        self.assertTrue(cache.readers.review.active())
                        self.assertEqual(case.renderer.renders, 2)
                        self.assertEqual(self.loaded(cache.load("")), (":saved:2", "current"))
                        self.assertEqual(case.renderer.renders, 2)
                    finally:
                        cache.close()

    def test_refresh_includes_a_save_during_the_first_request(self) -> None:
        case = self.fixture()

        def build(query: str) -> bytes:
            body = case.renderer.build(query)
            if case.renderer.renders == 1:
                with case.cache.saving():
                    case.inputs.reviews = "saved"
                    write(case.record, "saved")
            return body

        case.cache.build = build
        now = time.monotonic()
        page = case.cache.refresh("", now, now + 10)
        assert isinstance(page, studio_cache.StudioPage)
        self.assertTrue(page.shows_saves(case.inputs.read()))
        self.assertEqual(page.body, b":saved:2")

    def test_unchanged_saves_do_not_prolong_a_refresh(self) -> None:
        case = self.fixture()

        def build(query: str) -> bytes:
            body = case.renderer.build(query)
            if case.renderer.renders <= 4:
                with case.cache.saving():
                    if case.renderer.renders == 1:
                        write(case.record, "saved")
            return body

        case.cache.build = build
        now = time.monotonic()
        page = case.cache.refresh("", now, now + 10)
        assert isinstance(page, studio_cache.StudioPage)
        self.assertEqual(page.body, b":saved:2")
        self.assertEqual(case.renderer.renders, 2)

    def test_refresh_accepts_a_later_render_for_another_tab(self) -> None:
        case = self.fixture()
        header = self.pending_read(case)
        write(case.record, "second")
        second = case.cache.read("")
        write(case.record, "third")
        now = time.monotonic()
        self.assertIs(case.cache.refresh("", now, now + 10, header), second)
        self.assertEqual(case.renderer.renders, 2)

    def test_refresh_survives_query_pressure_and_slot_replacement(self) -> None:
        case = self.fixture()
        with patch.object(studio_cache, "query_slots", return_value=1):
            header = self.pending_read(case, "delivery")
            _ = case.cache.read("")
            write(case.record, "second")
            now = time.monotonic()
            page = case.cache.refresh("delivery", now, now + 10, header)
            assert isinstance(page, studio_cache.StudioPage)
            self.assertEqual(page.body, b"delivery:first:1")
        with periods(60, warm_minutes=0):
            case.cache.check_once()
        newer = case.cache.read("delivery")
        write(case.record, "third")
        now = time.monotonic()
        self.assertIs(case.cache.refresh("delivery", now, now + 10, header), newer)

    def test_refresh_returns_a_failure_between_requests(self) -> None:
        case = self.fixture()
        case.renderer.failure = ValueError("render failed")
        header = self.pending_read(case)
        case.renderer.failure = None
        now = time.monotonic()
        with self.assertRaisesRegex(ValueError, "render failed"):
            _ = case.cache.refresh("", now, now + 10, header)
        self.assertEqual(case.cache.read("").body, b":first:1")

    def test_refresh_skips_source_checks_for_a_new_page_and_after_the_deadline(self) -> None:
        case = self.fixture()
        with patch.object(case.cache, "current", wraps=case.cache.current) as check:
            now = time.monotonic()
            self.assertIsInstance(case.cache.refresh("", now, now + 10), studio_cache.StudioPage)
            check.assert_not_called()
            now = time.monotonic()
            _ = case.cache.refresh("", now, now)
            check.assert_not_called()

    def test_refresh_cannot_start_a_render_after_close(self) -> None:
        case = self.fixture()
        _ = case.cache.read("")

        def close(_page: studio_cache.StudioPage) -> bool:
            case.cache.close()
            return False

        with patch.object(case.cache, "current", side_effect=close):
            now = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "closed"):
                _ = case.cache.refresh("", now, now + 10)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            _ = case.cache.refresh("other", now, now + 10)
        self.assertEqual(case.renderer.renders, 1)

    def test_a_read_includes_a_save_even_when_each_render_changes_its_source(self) -> None:
        case = self.fixture()
        renderer = case.renderer
        renderer.go.clear()

        def changing(query: str) -> bytes:
            if renderer.renders >= 2:
                self.fail("The read asked for a third render.")
            body = renderer.build(query)
            if renderer.renders == 2:
                write(case.record, "later")
            return body

        case.cache.build = changing
        now = time.monotonic()
        self.assertIsInstance(case.cache.refresh("", now, now), studio_cache.PendingRefresh)
        self.assertTrue(renderer.started.wait(10))
        with case.cache.saving():
            write(case.record, "saved")
        started = time.monotonic()
        renderer.go.set()
        page = case.cache.refresh("", started, started + 10)
        assert isinstance(page, studio_cache.StudioPage)
        self.assertEqual(page.body, b":saved:2")
        self.assertFalse(case.cache.current(page))

    def test_a_page_load_gets_the_kept_page_at_once_while_its_new_version_renders(self) -> None:
        case = self.fixture()
        with periods(60):
            first = case.cache.load("")
            self.assertEqual(self.loaded(first), (":first:1", "current"))
            self.assertIs(case.cache.load(""), first)
            write(case.record, "second")
            case.renderer.go.clear()
            case.renderer.started.clear()
            refresh = threading.Thread(target=case.cache.read, args=("",))
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "old"))
            refresh.start()
            self.assertTrue(case.renderer.started.wait(10))
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "old"))
            case.renderer.go.set()
            refresh.join(10)
            self.assertEqual(self.loaded(case.cache.load("")), (":second:2", "current"))

    def test_a_refresh_confirms_the_kept_page_that_a_load_marks_old(self) -> None:
        case = self.fixture()
        read, published = case.inputs.read, True
        case.cache.inputs = lambda: replace(read(), published=published)
        with periods(60):
            page = case.cache.read("")
            # After a save, the Review copies are not available until Review checks the save.
            published = False
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "old"))
            published = True
            started = time.monotonic()
            self.assertIs(case.cache.refresh("", started, started + 10), page)
        self.assertEqual(case.renderer.renders, 1)

    def test_a_page_load_after_a_save_waits_for_a_page_that_has_it(self) -> None:
        case = self.fixture()
        with periods(60):
            _ = case.cache.read("")
            with case.cache.saving():
                write(case.record, "second")
                self.assertEqual(self.loaded(case.cache.load("")), (":second:2", "current"))
                write(case.record, "third")
            self.assertEqual(self.loaded(case.cache.load("")), (":third:3", "current"))
            write(case.record, "changed by a unit")
            self.assertEqual(self.loaded(case.cache.load("")), (":third:3", "old"))
            # A new Undo hold does not move the save time.
            case.inputs.reviews = "second version"
            self.assertEqual(self.loaded(case.cache.load("")), (":changed by a unit:4", "current"))

    def test_a_save_renders_the_start_page_once_and_saves_during_it_ask_for_one_more(self) -> None:
        case = self.fixture()
        cache = case.cache
        lines: list[str] = []
        cache.report = lines.append

        def build(query: str) -> bytes:
            body = case.renderer.build(query)
            if case.renderer.renders == 3:
                for text in ("second", "third"):
                    with cache.saving():
                        write(case.record, text)
            return body

        with periods(60):
            _ = cache.read("")
            _ = cache.read("show=answered")
            cache.readers.studio.last_read -= 600
            cache.build = build
            with cache.saving():
                write(case.record, "first save")
            for expected in (3, 4, 4):
                cache.check_once()
                self.assertEqual(case.renderer.renders, expected)
            write(case.record, "changed by a unit")
            cache.check_once()
        self.assertEqual(case.renderer.queries, ["", "show=answered", "", ""])
        self.assertTrue(all(line.endswith("(save)") for line in lines[2:]), lines)
        self.assertFalse(cache.readers.studio.active())
        self.assertEqual(self.loaded(cache.load("")), (":third:4", "old"))

    def test_a_page_load_does_not_wait_for_background_review_work(self) -> None:
        case = self.fixture()
        shown = True

        def build(query: str) -> bytes:
            sources = studio_cache.source_stamps()
            assert sources is not None and sources.inputs is not None
            if sources.inputs.published:
                sources.reviews = lambda _records: shown
            return case.renderer.build(query)

        inputs = case.inputs.read
        case.cache.build = build
        case.cache.inputs = lambda: replace(inputs(), published=True, publication={})
        with periods(60):
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "current"))
            shown = False
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "old"))
            case.cache.inputs = inputs
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "old"))
            with case.cache.saving():
                pass
            self.assertEqual(self.loaded(case.cache.load("")), (":first:2", "current"))

    def test_a_page_load_takes_the_first_render_that_started_after_the_save(self) -> None:
        for joins in (False, True):
            with self.subTest(joins=joins), periods(60), ThreadPoolExecutor(max_workers=2) as workers:
                case = self.fixture()
                renderer = case.renderer
                self.addCleanup(renderer.go.set)
                _ = case.cache.read("")
                if joins:
                    with case.cache.saving():
                        write(case.record, "saved")
                else:
                    write(case.record, "before")
                renderer.go.clear()
                renderer.started.clear()
                running = workers.submit(case.cache.read, "")
                self.assertTrue(renderer.started.wait(10))
                if not joins:
                    with case.cache.saving():
                        write(case.record, "saved")
                load = workers.submit(case.cache.load, "")
                with self.assertRaises(TimeoutError):
                    _ = load.result(timeout=0.1)
                if joins:
                    write(case.record, "changed by a unit")
                renderer.go.set()
                _ = running.result(timeout=10)
                self.assertEqual(self.loaded(load.result(timeout=10)),
                                 (":saved:2", "old") if joins else (":saved:3", "current"))

    def test_a_save_during_a_render_does_not_leave_an_old_page_for_a_load(self) -> None:
        case = self.fixture()
        with periods(60):
            _ = case.cache.read("")
            write(case.record, "second")
            case.renderer.go.clear()
            case.renderer.started.clear()
            render = threading.Thread(target=case.cache.read, args=("",))
            render.start()
            self.assertTrue(case.renderer.started.wait(10))
            with case.cache.saving():
                write(case.record, "answered")
            case.renderer.go.set()
            render.join(10)
            page, state = self.loaded(case.cache.load(""))
        self.assertEqual((page.split(":")[1], state), ("answered", "current"))

    def test_a_tab_finds_the_version_that_it_shows(self) -> None:
        case = self.fixture()
        with periods(60):
            first = case.cache.read("")
            write(case.record, "second")
            self.assertIs(case.cache.kept_version(first.etag), first)
            _ = case.cache.read("")
            self.assertIsNone(case.cache.kept_version(first.etag))

    @staticmethod
    def loaded(page: studio_cache.StudioPage | studio_cache.OldStudioPage) -> tuple[str, str]:
        if isinstance(page, studio_cache.OldStudioPage):
            return page.page.body.decode(), "old"
        return page.body.decode(), "current"

    def restarted(self, before: Fixture) -> tuple[Fixture, list[str]]:
        """Give the start page to a new cache, as an exec does. Return that cache and its report lines."""
        after, lines = self.fixture(interval=0.01), list[str]()
        after.cache.report = lines.append
        _ = after.record.write_text("changed during the restart", encoding="utf-8")
        with before.cache.page_for_restart() as passed:
            assert passed is not None
            after.cache.inherit_page(os.dup(passed))
        return after, lines

    @unittest.skipUnless(sys.platform == "linux", "The memory file needs Linux.")
    def test_a_page_load_after_a_restart_gets_the_page_of_the_old_server_until_the_first_render(self) -> None:
        before = self.fixture()
        with periods(60):
            kept = before.cache.read("")
            case, lines = self.restarted(before)
            self.assertEqual(self.loaded(case.cache.load("")), (":first:1", "old"))
            self.assertIsNotNone(case.cache.kept_version(kept.etag))
            self.assertIn("(page before the restart)", lines[-1])
            case.cache.start()
            self.assertTrue(case.renderer.rendered.wait(10))
            current = case.cache.read("")
            self.assertEqual(current.body, b":changed during the restart:1")
            self.assertIn("(start)", next(line for line in lines if "Studio render 1" in line))
            # The page program can be new, so a tab gets the full page and no list of changes.
            self.assertEqual(current.history, ())
            self.assertEqual(self.loaded(case.cache.load("")), (":changed during the restart:1", "current"))

    @unittest.skipUnless(sys.platform == "linux", "The memory file needs Linux.")
    def test_a_save_or_a_view_change_after_a_restart_waits_for_a_new_page(self) -> None:
        for change in ("save", "view change"):
            with self.subTest(change), periods(60):
                before = self.fixture()
                _ = before.cache.read("")
                case, lines = self.restarted(before)
                if change == "save":
                    with case.cache.saving():
                        write(case.record, "saved")
                else:
                    write(case.record, "saved")
                    case.inputs.reviews = "second version"
                self.assertEqual(self.loaded(case.cache.load("")), (":saved:1", "current"))
                self.assertIn(f"({change})", lines[-1])

    def test_a_restart_passes_on_no_page_that_can_miss_a_save(self) -> None:
        case = self.fixture()
        with periods(60):
            with case.cache.page_for_restart() as passed:
                self.assertIsNone(passed)
            _ = case.cache.read("")
            with case.cache.saving():
                with case.cache.page_for_restart() as passed:
                    self.assertIsNone(passed)
            with case.cache.page_for_restart() as passed:
                self.assertIsNone(passed)

    @unittest.skipUnless(sys.platform == "linux", "The memory file needs Linux.")
    def test_a_failed_restart_closes_the_memory_file_and_accepts_saves_again(self) -> None:
        case = self.fixture()
        passed: list[int] = []

        def refuse(_program: str, _arguments: list[str], environment: dict[str, str]) -> None:
            passed.append(int(environment[serve.STUDIO_PAGE_FD]))
            self.assertTrue(os.get_inheritable(passed[0]))
            raise OSError("The new program cannot start.")

        with periods(60), socket.socket() as listener:
            _ = case.cache.read("")
            server = MagicMock(spec=serve.ReviewLinksServer)
            server.socket, server.studio_cache = listener, case.cache
            with patch.object(os, "execve", side_effect=refuse), self.assertRaisesRegex(OSError, "cannot start"):
                serve.restart(server)
            with self.assertRaises(OSError):
                _ = os.fstat(passed[0])
            with case.cache.saving():
                write(case.record, "saved after the failed restart")
            self.assertEqual(self.loaded(case.cache.load("")), (":saved after the failed restart:2", "current"))

    @unittest.skipUnless(sys.platform == "linux", "The memory file needs Linux.")
    def test_the_page_stays_through_a_real_exec(self) -> None:
        program = '''import os, sys
from zoneinfo import ZoneInfo
from scripts.production import staff
from scripts.review_links import serve, settings_page, studio_cache

restarted = serve.STUDIO_PAGE_FD in os.environ
inputs = studio_cache.StudioInputs(staff.StaffSnapshot(()), ZoneInfo("UTC"), "same", settings_page.SystemTheme())
cache = studio_cache.StudioPageCache(lambda _query: b"new" if restarted else b"old", lambda: inputs)
if restarted:
    serve.inherit_studio_page(cache)
    shown = cache.load("")
    assert isinstance(shown, studio_cache.OldStudioPage)
    print(shown.page.body.decode(), cache.read("").body.decode(), serve.STUDIO_PAGE_FD in os.environ)
else:
    cache.read("")
    with cache.page_for_restart() as page:
        os.execve(sys.executable, sys.orig_argv, os.environ | {serve.STUDIO_PAGE_FD: str(page)})
'''
        source = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-B", "-c", program], cwd=source, capture_output=True, text=True,
                                env=os.environ | {"PYTHONPATH": str(source)}, timeout=60)
        self.assertEqual((result.stdout, result.returncode), ("old new False\n", 0), result.stderr)

    def test_a_failed_render_keeps_no_page_and_the_next_read_tries_again(self) -> None:
        case = self.fixture()
        case.renderer.failure = OSError("The List folder is unavailable.")
        with periods(60):
            with self.assertRaises(OSError):
                _ = case.cache.read("")
            case.renderer.failure = None
            self.assertEqual(case.cache.read("").body, b":first:1")

    def test_each_render_writes_one_report_line_with_its_count_query_seconds_and_cause(self) -> None:
        case = self.fixture(interval=0.01)
        lines: list[str] = []
        saved = threading.Event()

        def report(line: str) -> None:
            lines.append(line)
            if line.endswith("(save)"):
                saved.set()

        case.cache.report = report
        with periods(60):
            _ = case.cache.read("")
            _ = case.cache.read("")
            _ = case.cache.read("show=answered")
            with case.cache.saving():
                write(case.record, "second")
            case.cache.start()
            self.assertTrue(saved.wait(10))
            case.cache.close()
        shown = [re.sub(r"\d+\.\d\d s", "N s", line) for line in lines[:3]]
        self.assertEqual(shown, ["Studio render 1 of the start query: N s, CPU N s (read)",
                                 "Studio render 2 of 'show=answered': N s, CPU N s (read)",
                                 "Studio render 3 of the start query: N s, CPU N s (save)"])

    def test_each_page_load_writes_one_report_line_with_the_cause_of_its_wait(self) -> None:
        case = self.fixture()
        lines: list[str] = []
        case.cache.report = lines.append
        with periods(60):
            _ = case.cache.load("")
            _ = case.cache.load("")
            _ = case.cache.read("")
            with case.cache.saving():
                write(case.record, "second")
            _ = case.cache.load("")
        self.assertEqual([re.sub(r"\d+\.\d\d s", "N s", line) for line in lines],
                         ["Studio render 1 of the start query: N s, CPU N s (load)",
                          "Studio load of the start query: N s (no kept page)",
                          "Studio load of the start query: N s (kept page)",
                          "Studio render 2 of the start query: N s, CPU N s (load)",
                          "Studio load of the start query: N s (save)"])

    def test_the_worker_drops_a_query_after_the_warm_period_but_keeps_the_start_query(self) -> None:
        case = self.fixture()
        with periods(60, warm_minutes=0):
            for _ in range(2):
                _ = case.cache.read("show=answered")
                _ = case.cache.read("")
                case.cache.check_once()
        self.assertEqual(case.renderer.queries, ["show=answered", "", "show=answered"])

    def test_close_waits_for_a_render_in_progress_and_a_closed_worker_renders_nothing(self) -> None:
        case = self.fixture(interval=0.01)
        case.renderer.go.clear()
        with periods(60):
            case.cache.start()
            self.assertTrue(case.renderer.started.wait(10))
            release = threading.Timer(0.2, case.renderer.go.set)
            release.start()
            case.cache.close()
            self.assertEqual(case.renderer.renders, 1)
            release.join()
            closed = self.fixture(interval=0.01)
            closed.cache.close()
            closed.cache.start()
            closed.cache.close()
        self.assertFalse(closed.renderer.started.is_set())


if __name__ == "__main__":
    _ = unittest.main()
