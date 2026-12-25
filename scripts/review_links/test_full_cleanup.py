"""The page server reads only new objects in a memory cleanup, and each object only with no page open or at the limit."""
from __future__ import annotations

import gc
import unittest
import weakref
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from typing import override
from unittest.mock import MagicMock, patch

from scripts.lib.conf import Unusable
from scripts.production import record_store
from scripts.review_links import full_cleanup, review_page, serve, studio_cache
from scripts.review_links.full_cleanup import (
    BUSY_SECONDS, FIRST_PAGES_SECONDS, FULL_GROWTH, LIMIT_GROWTH, NO_PAGE_SECONDS, QUIET_SECONDS, REPORT_SECONDS,
    SLOW_SECONDS, CleanupKind, CleanupResult, PageCleanup)

FULL_GENERATION = 2
FIRST_SIZE = 1000


@dataclass
class Readings:
    """The clock and the memory size that the cleanup reads."""
    now: float = 100.0
    blocks: int = FIRST_SIZE

    def clock(self) -> float:
        return self.now

    def memory_blocks(self) -> int:
        return self.blocks


def allocate_objects(count: int) -> list[list[int]]:
    return [[number] for number in range(count)]


def full_cleanups_during(work: Callable[[], object]) -> int:
    generations: list[int] = []

    def record(phase: str, info: dict[str, int]) -> None:
        if phase == "start":
            generations.append(info["generation"])

    gc.callbacks.append(record)
    try:
        _ = work()
    finally:
        gc.callbacks.remove(record)
    return generations.count(FULL_GENERATION)


class Loop:
    """An object that keeps itself, so only a cleanup removes it."""

    def __init__(self) -> None:
        self.itself: Loop = self


class PageCleanupTests(unittest.TestCase):
    readings: Readings = Readings()
    cleanup: PageCleanup = PageCleanup()

    @override
    def setUp(self) -> None:
        self.addCleanup(gc.set_threshold, *gc.get_threshold())
        self.addCleanup(gc.unfreeze)
        self.readings = Readings()
        self.cleanup = PageCleanup(self.readings.clock, self.readings.memory_blocks)

    def quiet_cleanup(self) -> CleanupKind | None:
        self.readings.now += QUIET_SECONDS
        result = self.cleanup.run_if_due()
        return None if result is None else result.kind

    def started(self) -> None:
        """Start, and read the size at the first cleanup after the first pages."""
        self.cleanup.start()
        self.readings.now += FIRST_PAGES_SECONDS
        self.assertIsNone(self.quiet_cleanup())
        with self.cleanup.request():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)

    def test_no_full_cleanup_starts_by_itself(self) -> None:
        gc.set_threshold(100, 2, 1)
        objects = 4 * len(gc.get_objects())
        self.assertGreater(full_cleanups_during(lambda: allocate_objects(objects)), 0)
        self.cleanup.start()
        self.assertEqual(gc.get_threshold()[:2], (100, 2))
        self.assertEqual(full_cleanups_during(lambda: allocate_objects(objects)), 0)

    def test_cleans_nothing_before_the_start(self) -> None:
        with self.cleanup.request():
            pass
        self.assertIsNone(self.quiet_cleanup())

    def test_cleans_once_at_a_quiet_moment_after_work(self) -> None:
        self.started()
        self.assertIsNone(self.quiet_cleanup())
        with self.cleanup.work():
            pass
        self.assertIsNone(self.cleanup.run_if_due())
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)
        self.assertIsNone(self.quiet_cleanup())

    def test_waits_for_each_work_and_then_for_the_quiet_time(self) -> None:
        self.started()
        with self.cleanup.work():
            with self.cleanup.work():
                pass
            self.assertIsNone(self.quiet_cleanup())
        self.assertIsNone(self.cleanup.run_if_due())
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)

    def test_failed_work_ends(self) -> None:
        self.started()
        with self.assertRaises(RuntimeError), self.cleanup.request():
            raise RuntimeError("The page build failed.")
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)

    def test_cleans_the_new_objects_at_a_fixed_time_with_no_quiet_moment(self) -> None:
        self.started()
        with self.cleanup.work():
            for _ in range(2):
                self.readings.now += BUSY_SECONDS / 2
                self.assertIsNone(self.cleanup.run_if_due())
                self.readings.now += BUSY_SECONDS / 2
                result = self.cleanup.run_if_due()
                assert result is not None
                self.assertIs(result.kind, CleanupKind.BUSY)

    def test_a_request_after_an_idle_time_waits_for_a_quiet_moment(self) -> None:
        self.started()
        for _ in range(int(3 * BUSY_SECONDS)):
            self.readings.now += 1
            self.assertIsNone(self.cleanup.run_if_due())
        with self.cleanup.request():
            self.readings.now += QUIET_SECONDS / 2
            self.assertIsNone(self.cleanup.run_if_due())
        self.assertIsNone(self.cleanup.run_if_due())
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)

    def test_reads_each_object_after_growth_with_no_page_open(self) -> None:
        self.started()
        self.readings.blocks = int(FIRST_SIZE * FULL_GROWTH) + 1
        self.readings.now += NO_PAGE_SECONDS - 3 * QUIET_SECONDS
        # A page build is no sign of an open page.
        with self.cleanup.work():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)
        self.assertIs(self.quiet_cleanup(), CleanupKind.NO_PAGE)
        self.assertIsNone(self.quiet_cleanup())
        # A request shows an open page.
        self.readings.blocks = int(self.readings.blocks * FULL_GROWTH) + 1
        with self.cleanup.request():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)

    def test_reads_each_object_at_the_memory_limit_with_a_page_open(self) -> None:
        self.started()
        with self.cleanup.request():
            self.readings.blocks = int(FIRST_SIZE * LIMIT_GROWTH) - 1
            self.assertIsNone(self.cleanup.run_if_due())
            self.readings.blocks = int(FIRST_SIZE * LIMIT_GROWTH)
            result = self.cleanup.run_if_due()
        assert result is not None
        self.assertIs(result.kind, CleanupKind.LIMIT)
        self.assertEqual(self.cleanup.journal_lines(result)[0], (
            f"full cleanup at the memory limit: 0.00 s, {result.removed} objects removed, "
            f"{int(FIRST_SIZE * LIMIT_GROWTH)} memory blocks at the start, {FIRST_SIZE} at last known size, "
            f"{int(FIRST_SIZE * LIMIT_GROWTH)} stay"))

    def test_the_memory_has_a_limit_with_no_quiet_moment_after_the_start(self) -> None:
        self.cleanup.start()
        with self.cleanup.request():
            self.readings.now += FIRST_PAGES_SECONDS
            self.assertIsNotNone(self.cleanup.run_if_due())
            self.readings.blocks = int(FIRST_SIZE * LIMIT_GROWTH)
            result = self.cleanup.run_if_due()
        assert result is not None
        self.assertIs(result.kind, CleanupKind.LIMIT)

    def test_a_small_request_after_the_start_is_not_the_first_pages(self) -> None:
        self.cleanup.start()
        with self.cleanup.request():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)
        self.readings.blocks = int(FIRST_SIZE * LIMIT_GROWTH)
        with self.cleanup.request():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)

    def test_a_quiet_moment_corrects_the_size_of_a_full_cleanup_at_a_peak(self) -> None:
        self.started()
        peak = int(FIRST_SIZE * LIMIT_GROWTH)
        with self.cleanup.work():
            self.readings.blocks = peak
            result = self.cleanup.run_if_due()
        assert result is not None
        self.assertIs(result.kind, CleanupKind.LIMIT)
        self.readings.blocks = FIRST_SIZE
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)
        self.readings.blocks = peak
        self.assertIs(self.quiet_cleanup(), CleanupKind.LIMIT)

    def test_only_a_full_cleanup_removes_a_loop_of_old_objects(self) -> None:
        self.started()
        old = Loop()
        with self.cleanup.request():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)
        lost = weakref.ref(old)
        del old
        new = weakref.ref(Loop())
        with self.cleanup.request():
            pass
        self.assertIs(self.quiet_cleanup(), CleanupKind.QUIET)
        self.assertIsNone(new())
        self.assertIsNotNone(lost())
        self.readings.blocks = int(FIRST_SIZE * LIMIT_GROWTH)
        self.assertIs(self.quiet_cleanup(), CleanupKind.LIMIT)
        self.assertIsNone(lost())

    def test_the_short_cleanups_share_one_journal_line(self) -> None:
        self.started()
        short = CleanupResult(CleanupKind.QUIET, SLOW_SECONDS / 2, 3, FIRST_SIZE, FIRST_SIZE, FIRST_SIZE)
        self.assertEqual(self.cleanup.journal_lines(short), [])
        slow = CleanupResult(CleanupKind.BUSY, SLOW_SECONDS, 0, FIRST_SIZE, FIRST_SIZE, FIRST_SIZE)
        self.assertEqual(self.cleanup.journal_lines(slow), [slow.text()])
        self.readings.now += REPORT_SECONDS - FIRST_PAGES_SECONDS - QUIET_SECONDS * 2
        self.assertEqual(self.cleanup.journal_lines(short), [
            "3 cleanups of the new objects in 60 minutes: 0.20 s together, longest 0.100 s, 6 objects removed"])
        self.assertEqual(self.cleanup.journal_lines(short), [])
        self.assertEqual(self.cleanup.short_lines(), [
            "1 cleanups of the new objects in 0 minutes: 0.05 s together, longest 0.050 s, 3 objects removed"])
        self.assertEqual(self.cleanup.short_lines(), [])


type TimedBuild = Callable[[object, str, Callable[[], object]], object]


def timed_build(methods: Mapping[str, TimedBuild]) -> TimedBuild:
    return methods["_timed_build"]


class PageServerWorkTests(unittest.TestCase):
    """The requests and page builds of the server hold the cleanup back."""
    readings: Readings = Readings()

    @override
    def setUp(self) -> None:
        readings = Readings(now=1e9)
        self.addCleanup(gc.unfreeze)
        self.readings = readings
        for name, value in (("clock", readings.clock), ("memory_blocks", readings.memory_blocks),
                            ("_size", FIRST_SIZE), ("_quiet_since", readings.now), ("_clean_since", readings.now),
                            ("_last_request", readings.now), ("_has_new_work", False)):
            _ = self.enterContext(self.patched(name, value))

    def patched(self, name: str, value: object) -> AbstractContextManager[object]:
        return patch.object(full_cleanup.PAGE_SERVER, name, value)

    def assert_holds_back(self, run: Callable[[Callable[[], None]], object]) -> None:
        during: list[object] = []
        _ = run(lambda: during.append(full_cleanup.PAGE_SERVER.run_if_due()))
        self.assertEqual(during, [None])
        self.readings.now += QUIET_SECONDS
        self.assertIsNotNone(full_cleanup.PAGE_SERVER.run_if_due())

    def assert_marks_request(self, run: Callable[[Callable[[], None]], object]) -> None:
        self.assert_holds_back(run)

        def long_request() -> None:
            self.readings.now += NO_PAGE_SECONDS

        self.readings.blocks = int(FIRST_SIZE * FULL_GROWTH) + 1
        _ = run(long_request)
        self.readings.now += QUIET_SECONDS
        result = full_cleanup.PAGE_SERVER.run_if_due()
        assert result is not None
        # The end of the request shows an open page, so no full cleanup starts.
        self.assertIs(result.kind, CleanupKind.QUIET)

    def test_get_request(self) -> None:
        def run(check: Callable[[], None]) -> None:
            with patch.object(SimpleHTTPRequestHandler, "do_GET", MagicMock(side_effect=check)):
                serve.ReviewLinksHandler.do_GET(serve.ReviewLinksHandler.__new__(serve.ReviewLinksHandler))
        self.assert_marks_request(run)

    def test_head_request(self) -> None:
        def run(check: Callable[[], None]) -> None:
            with patch.object(SimpleHTTPRequestHandler, "do_HEAD", MagicMock(side_effect=check)):
                serve.ReviewLinksHandler.do_HEAD(serve.ReviewLinksHandler.__new__(serve.ReviewLinksHandler))
        self.assert_marks_request(run)

    def test_post_request(self) -> None:
        def run(check: Callable[[], None]) -> None:
            def stop(_path: str) -> None:
                check()
                raise InterruptedError
            handler = serve.ReviewLinksHandler.__new__(serve.ReviewLinksHandler)
            handler.path = "/"
            with patch.object(serve, "urlsplit", stop), self.assertRaises(InterruptedError):
                handler.do_POST()
        self.assert_marks_request(run)

    def test_review_build(self) -> None:
        def run(check: Callable[[], None]) -> None:
            def build() -> review_page.ReviewSnapshot:
                check()
                raise Unusable("The build stops here.")
            with self.assertRaises(Unusable):
                _ = timed_build(vars(review_page.ReviewSnapshotCache))(MagicMock(), "test", build)
        self.assert_holds_back(run)

    def test_the_server_reports_the_cleanup(self) -> None:
        server = MagicMock(spec=serve.ReviewLinksServer)
        server.accounts_program = None
        server.mode = None
        self.readings.blocks = int(FIRST_SIZE * LIMIT_GROWTH)
        with patch.object(serve, "journal_line", side_effect=InterruptedError) as journal, \
             self.assertRaises(InterruptedError):
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn("full cleanup at the memory limit", str(journal.call_args))


class RestartTests(unittest.TestCase):
    def test_a_restart_first_writes_the_line_of_the_short_cleanups(self) -> None:
        with patch.object(full_cleanup.PAGE_SERVER, "short_lines", return_value=["the short cleanups"]), \
             patch.object(serve, "journal_line", side_effect=InterruptedError) as journal, \
             self.assertRaises(InterruptedError):
            serve.restart(MagicMock(spec=serve.ReviewLinksServer))
        journal.assert_called_once_with("the short cleanups")


class SourceDirectoriesTests(unittest.TestCase):
    def test_leaves_no_loop(self) -> None:
        source = Path(__file__).resolve()
        _ = studio_cache.source_directories({source: record_store.MISSING_STAMP}, ())
        self.addCleanup(gc.enable)
        gc.disable()
        _ = gc.collect()
        _ = studio_cache.source_directories({source: record_store.MISSING_STAMP}, ())
        self.assertEqual(gc.collect(), 0)


if __name__ == "__main__":
    _ = unittest.main()
