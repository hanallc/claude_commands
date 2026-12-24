"""Test that the item reads of the user run before the start jobs of a restarted server."""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from typing import override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records, staff
from scripts.review_links import review_page, serve, start_order, studio_page
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture
from scripts.review_links.server_test_support import ReviewLinksTestServer
from scripts.review_links.start_order import StartJob, StartOrder

# No test reaches this time, so only an event can start a job.
NEVER = 10 * TEST_HANG_GUARD_SECS


@contextmanager
def limits(quiet: float, hard_end: float) -> Generator[None]:
    with (patch.object(start_order, "QUIET_SECONDS", quiet),
          patch.object(start_order, "HARD_END_SECONDS", hard_end)):
        yield


class Turns:
    """Record the end of each wait of a start job."""

    def __init__(self) -> None:
        self.ended: queue.Queue[tuple[StartJob, bool]] = queue.Queue()
        self.waiting: dict[StartJob, threading.Event] = {job: threading.Event() for job in StartJob}

    def next(self) -> tuple[StartJob, bool]:
        return self.ended.get(timeout=TEST_HANG_GUARD_SECS)

    @contextmanager
    def recorded(self, last: StartOrder) -> Generator[None]:
        """Record each server except the last one, which can still repair its List index."""
        wait_turn = StartOrder.wait_turn

        def record(order: StartOrder, job: StartJob) -> bool:
            if order is last:
                return wait_turn(order, job)
            self.waiting[job].set()
            result = wait_turn(order, job)
            self.ended.put((job, result))
            return result

        with patch.object(StartOrder, "wait_turn", record):
            yield


class StartOrderTests(unittest.TestCase):
    def start_jobs(self, order: StartOrder) -> Turns:
        turns = Turns()

        def run(job: StartJob) -> None:
            turns.waiting[job].set()
            result = order.wait_turn(job)
            turns.ended.put((job, result))
            order.finish(job)

        for job in StartJob:
            worker = threading.Thread(target=run, args=(job,), daemon=True)
            worker.start()
            self.addCleanup(worker.join, TEST_HANG_GUARD_SECS)
            self.addCleanup(order.stop)
        for waiting in turns.waiting.values():
            self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
        return turns

    def test_the_jobs_run_in_order_after_a_quiet_time(self) -> None:
        with limits(0.05, NEVER):
            order = StartOrder()
            order.hold()
            with order.item_read():
                turns = self.start_jobs(order)
                with self.assertRaises(queue.Empty):
                    _ = turns.ended.get(timeout=0.2)
            read_ended = time.monotonic()
            self.assertEqual([turns.next() for _ in StartJob], [(job, True) for job in StartJob])
            self.assertGreaterEqual(time.monotonic(), read_ended + 0.05)

    def test_the_jobs_run_at_the_hard_end_during_an_item_read(self) -> None:
        with limits(NEVER, 0.1):
            order = StartOrder()
            opened = time.monotonic()
            order.hold()
            with order.item_read():
                turns = self.start_jobs(order)
                self.assertEqual({turns.next() for _ in StartJob}, {(job, True) for job in StartJob})
            self.assertGreaterEqual(time.monotonic(), opened + 0.1)


@unittest.skipUnless(sys.platform == "linux", "The memory file needs Linux.")
class RestartedServerTests(ReviewLinksServerFixture):
    item_key: str = ""
    turns: Turns = Turns()

    @override
    def setUp(self) -> None:
        super().setUp()
        owner, item = self.list_keeper_item("Read this item")
        self.item_key = f"{owner.id}/{item.id}"
        members = staff.StaffSnapshot((owner,))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        _ = self.enterContext(patch.object(staff, "authority_snapshot", return_value=members))
        self.turns = Turns()
        self.enterContext(self.turns.recorded(self.server.studio_cache.readers.start_order))

    @contextmanager
    def restarted(self, *, passed_page: bool = True) -> Generator[ReviewLinksTestServer]:
        """Start the next server. Only an event starts a job when the last server passed its page."""
        _ = self.server.studio_cache.read("")
        with limits(NEVER, NEVER), self.server.studio_cache.page_for_restart() as page:
            assert page is not None
            passed = {serve.STUDIO_PAGE_FD: str(os.dup(page))} if passed_page else {}
            environment = {"REVIEW_LINKS_ROOT": str(self.root)} | passed
            with (patch.dict(os.environ, environment), patch.object(serve, "loaded_module_stamps", return_value={}),
                  ReviewLinksTestServer(("127.0.0.1", 0), self.root, initialize_review=True) as server):
                server.verified_tailscale_address = "127.0.0.1"
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    with patch.object(self, "port", server.server_port):
                        yield server
                finally:
                    server.shutdown()
                    thread.join(TEST_HANG_GUARD_SECS)

    def wait_for_all_jobs(self) -> None:
        for waiting in self.turns.waiting.values():
            self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
        self.assertTrue(self.turns.ended.empty())

    def test_an_item_read_runs_before_each_job(self) -> None:
        reading, release = threading.Event(), threading.Event()
        load = list_records.load

        def held(keeper: staff.StaffId, identity: str) -> list_records.ListItem:
            if threading.current_thread().name != "review-snapshot" and not reading.is_set():
                reading.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return load(keeper, identity)

        path = studio_page.PAGE_PATH + "?" + urlencode({"item": self.item_key, "detail": "1"})
        with self.restarted():
            self.wait_for_all_jobs()
            statuses: list[int] = []
            with patch.object(list_records, "load", held):
                reader = threading.Thread(target=lambda: statuses.append(self.request(path).status), daemon=True)
                reader.start()
                try:
                    self.assertTrue(reading.wait(TEST_HANG_GUARD_SECS))
                    self.assertTrue(self.turns.ended.empty())
                finally:
                    # The end of the read is the event that starts the jobs.
                    start_order.QUIET_SECONDS = 0.0
                    release.set()
                    reader.join(TEST_HANG_GUARD_SECS)
            self.assertEqual(statuses, [200])
            self.assertEqual([self.turns.next() for _ in StartJob], [(job, True) for job in StartJob])

    def test_a_review_visit_starts_the_review_build_at_once(self) -> None:
        with self.restarted():
            self.wait_for_all_jobs()
            self.assertEqual(self.request(review_page.PAGE_PATH + "?index=1").status, 200)
            self.assertEqual(self.turns.next(), (StartJob.REVIEW, True))
            self.assertTrue(self.turns.ended.empty())

    def test_a_save_starts_the_studio_render_at_once(self) -> None:
        with self.restarted() as server:
            self.wait_for_all_jobs()
            with server.studio_cache.saving():
                pass
            self.assertEqual({self.turns.next(), self.turns.next()}, {(StartJob.REVIEW, True), (StartJob.STUDIO, True)})
            self.assertEqual(self.request(studio_page.PAGE_PATH).status, 200)
            self.assertTrue(self.turns.ended.empty())

    def test_no_job_waits_without_a_passed_page(self) -> None:
        with self.restarted(passed_page=False):
            self.assertEqual({self.turns.next() for _ in StartJob}, {(job, True) for job in StartJob})

    def test_a_server_stop_ends_each_wait(self) -> None:
        with self.restarted():
            self.wait_for_all_jobs()
        self.assertEqual({self.turns.next() for _ in StartJob}, {(job, False) for job in StartJob})


if __name__ == "__main__":
    _ = unittest.main()
