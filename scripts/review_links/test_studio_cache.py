"""Test that the Studio page cache serves a kept page only while its inputs stay the same."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import os
import re
from pathlib import Path
import tempfile
import threading
import time
import unittest
from typing import cast
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.production import staff
from scripts.review_links import page_frame, settings_page, studio_cache

ZONE = ZoneInfo("America/New_York")


class Inputs:
    """Hold the non-List inputs that a test changes."""

    def __init__(self) -> None:
        self.members: staff.StaffSnapshot = cast(staff.StaffSnapshot, object())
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


class Fixture:
    """One List file, its renderer, the other inputs and a cache that reads them."""

    def __init__(self, folder: Path, *, interval: float = 1.0, warm_start: bool = True) -> None:
        self.record: Path = folder / "item.md"
        _ = self.record.write_text("first", encoding="utf-8")
        self.renderer: Renderer = Renderer(self.record)
        self.inputs: Inputs = Inputs()
        self.cache: studio_cache.StudioPageCache = studio_cache.StudioPageCache(
            self.renderer.build, self.inputs.read, interval=interval, warm_start=warm_start)


class StudioPageCacheTests(unittest.TestCase):
    def fixture(self, *, interval: float = 1.0, warm_start: bool = True) -> Fixture:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        made = Fixture(Path(folder.name), interval=interval, warm_start=warm_start)
        self.addCleanup(made.cache.close)
        return made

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
            self.assertEqual(case.cache.read("").body, page_frame.complete_detail(b":first:1"))
            self.assertEqual(case.cache.read("show=answered").body, page_frame.complete_detail(b"show=answered:first:2"))
            self.assertEqual(case.cache.read("").body, page_frame.complete_detail(b":first:1"))

    def test_the_query_cap_drops_the_least_recent_read_and_keeps_the_start_page(self) -> None:
        case = self.fixture()
        with (patch.object(studio_cache, "MAX_QUERY_SLOTS", 3, create=True),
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
        with patch.object(studio_cache, "MAX_QUERY_SLOTS", 2, create=True):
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

        with patch.object(studio_cache, "MAX_QUERY_SLOTS", 2):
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

        def expire_then_read(query: str, slot: studio_cache._QuerySlot, cause: str) -> studio_cache.StudioPage:  # pyright: ignore[reportPrivateUsage]
            with patch.object(time, "monotonic", return_value=301.0):
                warm()
                return page(query, slot, cause)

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

        with patch.object(studio_cache, "MAX_QUERY_SLOTS", 1):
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
        self.assertEqual(page.body, page_frame.complete_detail(b":second:2"))
        self.assertIs(first.previous, studio_cache.NoPreviousStudioRender.FIRST_RENDER)
        self.assertIs(first.delta, first.previous)
        self.assertEqual(page.previous, studio_cache.PreviousStudioRender(first.etag, first.body))
        self.assertIs(page.delta, studio_cache.NoStudioDelta.ROWS_UNAVAILABLE)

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
        changes = (lambda: setattr(case.inputs, "members", object()),
                   lambda: setattr(case.inputs, "zone", ZoneInfo("Europe/Berlin")),
                   lambda: setattr(case.inputs, "reviews", "second version"))
        with periods(60):
            _ = case.cache.read("")
            for count, change in enumerate(changes, start=2):
                change()
                self.assertEqual(case.cache.read("").body, page_frame.complete_detail(f":first:{count}".encode()))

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
        self.assertEqual(page.body, page_frame.complete_detail(b":first:1"))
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

    def test_a_read_during_a_clock_age_render_gets_the_kept_page(self) -> None:
        case = self.fixture(interval=0.01)
        with periods(0):
            kept = case.cache.read("show=answered")
            _ = case.cache.read("")
            case.renderer.go.clear()
            case.renderer.started.clear()
            case.renderer.rendered.clear()
            case.cache.start()
            # The worker holds its clock age render of the first query until the test lets it go.
            self.assertTrue(case.renderer.started.wait(10))
            self.assertIs(case.cache.read("show=answered"), kept)
            case.renderer.go.set()
            self.assertTrue(case.renderer.rendered.wait(10))
            case.cache.close()
            renewed = case.cache.read("show=answered")
        self.assertEqual(case.renderer.queries[:3], ["show=answered", "", "show=answered"])
        self.assertNotEqual(renewed.etag, kept.etag)

    def test_a_failed_render_keeps_no_page_and_the_next_read_tries_again(self) -> None:
        case = self.fixture()
        case.renderer.failure = OSError("The List folder is unavailable.")
        with periods(60):
            with self.assertRaises(OSError):
                _ = case.cache.read("")
            case.renderer.failure = None
            self.assertEqual(case.cache.read("").body, page_frame.complete_detail(b":first:1"))

    def test_the_background_worker_renders_a_read_query_after_a_list_write(self) -> None:
        case = self.fixture(interval=0.01)
        with periods(60):
            _ = case.cache.read("")
            case.renderer.rendered.clear()
            case.cache.start()
            write(case.record, "second")
            self.assertTrue(case.renderer.rendered.wait(10))
            page = case.cache.read("")
            case.cache.close()
        self.assertEqual(page.body, page_frame.complete_detail(b":second:2"))
        self.assertEqual(case.renderer.renders, 2)

    def test_each_render_writes_one_report_line_with_its_count_query_seconds_and_cause(self) -> None:
        case = self.fixture(interval=0.01)
        lines: list[str] = []
        changed = threading.Event()

        def report(line: str) -> None:
            lines.append(line)
            if line.endswith("(change)"):
                changed.set()

        case.cache.report = report
        with periods(60):
            _ = case.cache.read("")
            _ = case.cache.read("")
            _ = case.cache.read("show=answered")
            # Write before the worker starts, so that its first pass finds both queries changed.
            write(case.record, "second")
            case.cache.start()
            self.assertTrue(changed.wait(10))
            case.cache.close()
        shown = [re.sub(r"\d+\.\d\d s", "N s", line) for line in lines[:3]]
        self.assertEqual(shown, ["Studio render 1 of the start query: N s, CPU N s (read)",
                                 "Studio render 2 of 'show=answered': N s, CPU N s (read)",
                                 "Studio render 3 of the start query: N s, CPU N s (change)"])

    def test_the_background_worker_drops_a_query_after_the_warm_period_but_keeps_the_start_query(self) -> None:
        case = self.fixture(interval=0.01)
        with periods(60, warm_minutes=0):
            _ = case.cache.read("show=answered")
            _ = case.cache.read("")
            case.renderer.rendered.clear()
            case.cache.start()
            write(case.record, "second")
            self.assertTrue(case.renderer.rendered.wait(10))
            case.cache.close()
        self.assertEqual(case.renderer.queries, ["show=answered", "", ""])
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
