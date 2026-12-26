"""Test the shared reads of the linked Review status."""
from __future__ import annotations

import math
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.production import record_store
from scripts.review_links import linked_review_reads, studio_cache

HANG_GUARD_SECS = 10


class HeldReads:
    """Number each read and hold it until the test releases it."""

    def __init__(self) -> None:
        self.started: threading.Semaphore = threading.Semaphore(0)
        self.release: threading.Semaphore = threading.Semaphore(0)
        self.count: int = 0
        self.saved_at: float = -math.inf
        self.errors: dict[int, Exception] = {}
        self.reads: linked_review_reads.LinkedReviewReads[linked_review_reads.LinkedReviewAnswer] = (
            linked_review_reads.LinkedReviewReads(self.build, saved_at=lambda: self.saved_at))

    def build(self, query: str) -> linked_review_reads.LinkedReviewAnswer:
        self.count += 1
        number = self.count
        self.started.release()
        if not self.release.acquire(timeout=HANG_GUARD_SECS):
            raise TimeoutError("The test did not release the read.")
        if number in self.errors:
            raise self.errors[number]
        return linked_review_reads.LinkedReviewAnswer(f"{query} {number}".encode())

    def pending(self, continuation: str = "new") -> str:
        now = time.monotonic()
        result = self.reads.read("links", now, now, continuation)
        assert isinstance(result, studio_cache.PendingRefresh)
        return result.header

    def body(self, continuation: str = "new") -> bytes:
        now = time.monotonic()
        result = self.reads.read("links", now, now + HANG_GUARD_SECS, continuation)
        assert isinstance(result, linked_review_reads.LinkedReviewAnswer)
        return result.body


class LinkedReviewReadsTests(unittest.TestCase):
    def fixture(self) -> HeldReads:
        case = HeldReads()
        self.addCleanup(case.reads.close, HANG_GUARD_SECS)
        self.addCleanup(case.release.release, 5)
        return case

    def test_a_slow_read_continues_and_a_later_request_reads_again(self) -> None:
        case = self.fixture()
        header = case.pending()
        self.assertTrue(case.started.acquire(timeout=HANG_GUARD_SECS))
        self.assertEqual(case.pending(header), header)
        case.release.release()
        self.assertEqual(case.body(header), b"links 1")
        self.assertEqual(case.body(header), b"links 1")
        self.assertEqual(case.count, 1)
        # A save can end between the two reads, so a new request gets a new read.
        case.release.release()
        self.assertEqual(case.body(), b"links 2")

    def test_requests_during_a_read_share_the_next_read(self) -> None:
        case = self.fixture()
        first = case.pending()
        self.assertTrue(case.started.acquire(timeout=HANG_GUARD_SECS))
        later = [case.pending(), case.pending()]
        case.release.release(2)
        self.assertEqual([case.body(header) for header in later], [b"links 2", b"links 2"])
        self.assertEqual(case.body(first), b"links 2")
        self.assertEqual(case.count, 2)

    def test_a_save_during_a_read_makes_the_same_request_read_again(self) -> None:
        case = self.fixture()
        header = case.pending()
        self.assertTrue(case.started.acquire(timeout=HANG_GUARD_SECS))
        case.saved_at = time.monotonic()
        case.release.release(2)
        self.assertEqual(case.body(header), b"links 2")

    def test_a_failure_reaches_the_waiting_request_and_the_next_request_reads_again(self) -> None:
        case = self.fixture()
        case.errors[1] = LookupError("The record is unreadable.")
        case.release.release()
        with self.assertRaisesRegex(LookupError, "unreadable"):
            _ = case.body()
        case.release.release()
        self.assertEqual(case.body(), b"links 2")

    def test_a_list_stop_discards_the_finished_read(self) -> None:
        case = self.fixture()
        case.release.release()
        header = case.pending()
        self.assertEqual(case.body(header), b"links 1")
        self.addCleanup(record_store.show_lists_from(lambda: record_store.ListView(backup=Path("/backup"))))
        case.release.release()
        self.assertEqual(case.body(header), b"links 2")

    def test_the_kept_answer_stays_after_a_change_and_the_oldest_one_goes_away(self) -> None:
        case = self.fixture()
        case.release.release(3)
        self.assertIsNone(case.reads.kept("links"))
        self.assertEqual(case.body(), b"links 1")
        case.saved_at = time.monotonic()
        kept = case.reads.kept("links")
        assert kept is not None
        self.assertEqual(kept.answer.body, b"links 1")
        self.assertLess(kept.started, case.saved_at)
        with patch.object(linked_review_reads, "KEPT_ANSWERS", 1):
            _ = case.reads.read("other", time.monotonic())
        self.assertIsNone(case.reads.kept("links"))
        self.assertIsNotNone(case.reads.kept("other"))

    def test_close_starts_no_more_reads(self) -> None:
        case = self.fixture()
        case.reads.close(HANG_GUARD_SECS)
        with self.assertRaises(studio_cache.StudioClosed):
            _ = case.body()
        self.assertEqual(case.count, 0)

    def test_a_thread_that_cannot_start_leaves_no_running_read(self) -> None:
        case = self.fixture()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")), self.assertRaises(RuntimeError):
            _ = case.body()
        case.release.release()
        self.assertEqual(case.body(), b"links 1")


if __name__ == "__main__":
    _ = unittest.main()
