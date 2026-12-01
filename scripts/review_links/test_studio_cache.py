"""Test that the Studio page cache serves a kept page only while its inputs stay the same."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import threading
import unittest
from typing import cast
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.production import staff
from scripts.review_links import list_page, studio_cache

ZONE = ZoneInfo("America/New_York")


class Inputs:
    """Hold the non-List inputs that a test changes."""

    def __init__(self) -> None:
        self.members: staff.StaffSnapshot = cast(staff.StaffSnapshot, object())
        self.zone: ZoneInfo = ZONE
        self.reviews: dict[str, object] = {}

    def read(self) -> studio_cache.StudioInputs:
        return studio_cache.StudioInputs(self.members, self.zone, cast(list_page.ReviewRecords, self.reviews))


class Renderer:
    """Count renders and name one List file as a source of each render."""

    def __init__(self, record: Path) -> None:
        self.record: Path = record
        self.renders: int = 0
        self.failure: Exception | None = None
        self.rendered: threading.Event = threading.Event()

    def build(self, query: str) -> bytes:
        text = self.record.read_text(encoding="utf-8")
        if self.failure is not None:
            raise self.failure
        self.renders += 1
        self.rendered.set()
        return f"{query}:{text}:{self.renders}".encode()


def write(path: Path, text: str) -> None:
    """Replace the file in one step, as the List writer does."""
    staged = path.with_suffix(".tmp")
    _ = staged.write_text(text, encoding="utf-8")
    _ = staged.replace(path)


@contextmanager
def periods(refresh: float, warm: float = 3600.0) -> Generator[None]:
    with (patch.object(studio_cache, "refresh_seconds", return_value=refresh),
          patch.object(studio_cache, "warm_seconds", return_value=warm)):
        yield


class Fixture:
    """One List file, its renderer, the other inputs and a cache that reads them."""

    def __init__(self, folder: Path, *, interval: float = 1.0) -> None:
        self.record: Path = folder / "item.md"
        _ = self.record.write_text("first", encoding="utf-8")
        self.renderer: Renderer = Renderer(self.record)
        self.inputs: Inputs = Inputs()
        self.cache: studio_cache.StudioPageCache = studio_cache.StudioPageCache(
            self.renderer.build, self.inputs.read, interval=interval)


class StudioPageCacheTests(unittest.TestCase):
    def fixture(self, *, interval: float = 1.0) -> Fixture:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        made = Fixture(Path(folder.name), interval=interval)
        self.addCleanup(made.cache.close)
        return made

    def test_a_second_read_serves_the_kept_page_and_its_gzip_copy(self) -> None:
        case = self.fixture()
        with periods(60):
            first = case.cache.read("")
            second = case.cache.read("")
        self.assertIs(second, first)
        self.assertEqual(case.renderer.renders, 1)
        self.assertTrue(first.gzip_body.startswith(b"\x1f\x8b"))

    def test_each_query_keeps_its_own_page(self) -> None:
        case = self.fixture()
        with periods(60):
            self.assertEqual(case.cache.read("").body, b":first:1")
            self.assertEqual(case.cache.read("show=answered").body, b"show=answered:first:2")
            self.assertEqual(case.cache.read("").body, b":first:1")

    def test_a_list_write_makes_the_next_read_render_again(self) -> None:
        case = self.fixture()
        with periods(60):
            _ = case.cache.read("")
            write(case.record, "second")
            page = case.cache.read("")
            case.cache.close()
        self.assertEqual(page.body, b":second:2")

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
                   lambda: setattr(case.inputs, "reviews", {}))
        with periods(60):
            _ = case.cache.read("")
            for count, change in enumerate(changes, start=2):
                change()
                self.assertEqual(case.cache.read("").body, f":first:{count}".encode())

    def test_a_page_older_than_one_refresh_period_renders_again(self) -> None:
        case = self.fixture()
        with periods(0):
            _ = case.cache.read("")
            _ = case.cache.read("")
        self.assertEqual(case.renderer.renders, 2)

    def test_a_failed_render_keeps_no_page_and_the_next_read_tries_again(self) -> None:
        case = self.fixture()
        case.renderer.failure = OSError("The List folder is unavailable.")
        with periods(60):
            with self.assertRaises(OSError):
                _ = case.cache.read("")
            case.renderer.failure = None
            self.assertEqual(case.cache.read("").body, b":first:1")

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
        self.assertEqual(page.body, b":second:2")
        self.assertEqual(case.renderer.renders, 2)

    def test_the_background_worker_drops_a_query_after_the_warm_period(self) -> None:
        case = self.fixture(interval=0.01)
        with periods(60, warm=0):
            _ = case.cache.read("")
            case.renderer.rendered.clear()
            case.cache.start()
            write(case.record, "second")
            self.assertFalse(case.renderer.rendered.wait(0.3))
            case.cache.close()
        self.assertEqual(case.renderer.renders, 1)

if __name__ == "__main__":
    _ = unittest.main()
