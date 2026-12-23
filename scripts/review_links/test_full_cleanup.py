"""The page server runs its full memory cleanup only at a quiet moment or at the growth limit."""
from __future__ import annotations

import gc
import unittest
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
from scripts.review_links.full_cleanup import BUSY_GROWTH, QUIET_GROWTH, QUIET_SECONDS, CleanupMoment, FullCleanup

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


class FullCleanupTests(unittest.TestCase):
    readings: Readings = Readings()
    cleanup: FullCleanup = FullCleanup()

    @override
    def setUp(self) -> None:
        self.addCleanup(gc.set_threshold, *gc.get_threshold())
        self.readings = Readings()
        self.cleanup = FullCleanup(self.readings.clock, self.readings.memory_blocks)

    def started(self) -> None:
        """Start, and read the first size."""
        self.cleanup.start()
        self.assertIsNone(self.cleanup.run_if_due())

    def test_no_full_cleanup_starts_by_itself(self) -> None:
        gc.set_threshold(100, 2, 1)
        objects = 4 * len(gc.get_objects())
        self.assertGreater(full_cleanups_during(lambda: allocate_objects(objects)), 0)
        self.cleanup.start()
        self.assertEqual(gc.get_threshold()[:2], (100, 2))
        self.assertEqual(full_cleanups_during(lambda: allocate_objects(objects)), 0)

    def test_cleans_nothing_before_the_start(self) -> None:
        self.assertIsNone(self.cleanup.run_if_due())
        self.readings.blocks = int(FIRST_SIZE * BUSY_GROWTH)
        self.assertIsNone(self.cleanup.run_if_due())

    def test_cleans_once_at_a_quiet_moment_after_growth(self) -> None:
        self.started()
        self.readings.now += QUIET_SECONDS
        self.assertIsNone(self.cleanup.run_if_due())
        self.readings.blocks = int(FIRST_SIZE * QUIET_GROWTH) + 1
        result = self.cleanup.run_if_due()
        assert result is not None
        self.assertIs(result.moment, CleanupMoment.QUIET)
        self.assertEqual(result.objects, self.readings.blocks)
        self.assertIsNone(self.cleanup.run_if_due())

    def test_waits_for_the_work_and_then_for_the_quiet_time(self) -> None:
        self.started()
        self.readings.blocks = int(FIRST_SIZE * QUIET_GROWTH) + 1
        with self.cleanup.work():
            with self.cleanup.work():
                self.readings.now += QUIET_SECONDS
            self.readings.now += QUIET_SECONDS
            self.assertIsNone(self.cleanup.run_if_due())
        self.assertIsNone(self.cleanup.run_if_due())
        self.readings.now += QUIET_SECONDS
        self.assertIsNotNone(self.cleanup.run_if_due())

    def test_failed_work_ends(self) -> None:
        self.started()
        self.readings.blocks = int(FIRST_SIZE * QUIET_GROWTH) + 1
        with self.assertRaises(RuntimeError), self.cleanup.work():
            raise RuntimeError("The page build failed.")
        self.readings.now += QUIET_SECONDS
        self.assertIsNotNone(self.cleanup.run_if_due())

    def test_cleans_at_the_growth_limit_with_no_quiet_moment(self) -> None:
        self.started()
        with self.cleanup.work():
            self.readings.blocks = int(FIRST_SIZE * BUSY_GROWTH) - 1
            self.assertIsNone(self.cleanup.run_if_due())
            self.readings.blocks = int(FIRST_SIZE * BUSY_GROWTH)
            result = self.cleanup.run_if_due()
        assert result is not None
        self.assertIs(result.moment, CleanupMoment.BUSY)


type TimedBuild = Callable[[object, str, Callable[[], object]], object]


def timed_build(methods: Mapping[str, TimedBuild]) -> TimedBuild:
    return methods["_timed_build"]


class PageServerWorkTests(unittest.TestCase):
    """The requests and page builds of the server hold the cleanup back."""
    readings: Readings = Readings()

    @override
    def setUp(self) -> None:
        readings = Readings(now=1e9, blocks=int(FIRST_SIZE * QUIET_GROWTH) + 1)
        self.readings = readings
        for name, value in (("clock", readings.clock), ("memory_blocks", readings.memory_blocks),
                            ("_size", FIRST_SIZE), ("_quiet_since", 0.0)):
            _ = self.enterContext(self.patched(name, value))

    def patched(self, name: str, value: object) -> AbstractContextManager[object]:
        return patch.object(full_cleanup.PAGE_SERVER, name, value)

    def assert_holds_back(self, run: Callable[[Callable[[], None]], object]) -> None:
        during: list[object] = []
        _ = run(lambda: during.append(full_cleanup.PAGE_SERVER.run_if_due()))
        self.assertEqual(during, [None])
        self.readings.now += QUIET_SECONDS
        self.assertIsNotNone(full_cleanup.PAGE_SERVER.run_if_due())

    def test_get_request(self) -> None:
        def run(check: Callable[[], None]) -> None:
            with patch.object(SimpleHTTPRequestHandler, "do_GET", MagicMock(side_effect=check)):
                serve.ReviewLinksHandler.do_GET(serve.ReviewLinksHandler.__new__(serve.ReviewLinksHandler))
        self.assert_holds_back(run)

    def test_head_request(self) -> None:
        def run(check: Callable[[], None]) -> None:
            with patch.object(SimpleHTTPRequestHandler, "do_HEAD", MagicMock(side_effect=check)):
                serve.ReviewLinksHandler.do_HEAD(serve.ReviewLinksHandler.__new__(serve.ReviewLinksHandler))
        self.assert_holds_back(run)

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
        with patch.object(serve, "journal_line", side_effect=InterruptedError) as journal, \
             self.assertRaises(InterruptedError):
            serve.ReviewLinksServer.service_actions(server)
        self.assertIn("full cleanup at a quiet moment", str(journal.call_args))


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
