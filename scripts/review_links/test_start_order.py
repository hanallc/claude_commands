"""Test that the item reads of the user run before the start jobs of a restarted server."""
from __future__ import annotations

import json
import math
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import override
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records, record_store, staff, the_list
from scripts.review_links import change_page, image_store, item_details, list_page, review_page, review_submissions, send_hold, serve, start_order, studio_cache, studio_page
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


class NewsWaits(threading.Condition):
    """Count the waits. Only an event ends a wait."""

    def __init__(self) -> None:
        super().__init__()
        self.count: int = 0
        self.started: threading.Event = threading.Event()

    @override
    def wait_for[T](self, predicate: Callable[[], T], timeout: float | None = None) -> T:
        self.count += 1
        self.started.set()
        return super().wait_for(predicate, TEST_HANG_GUARD_SECS)


class NewsReviewCache(review_page.ReviewSnapshotCache):
    @override
    def __post_init__(self) -> None:
        self._condition: threading.Condition = NewsWaits()
        super().__post_init__()

    @property
    def news_waits(self) -> NewsWaits:
        assert isinstance(self._condition, NewsWaits)
        return self._condition

    @override
    def _build_from_stores(self) -> review_page.ReviewSnapshot:
        raise OSError("The fixture build fails.")


class StartOrderTests(unittest.TestCase):
    def test_picture_links_before_list_folders(self) -> None:
        server = MagicMock(spec=serve.ReviewLinksServer)
        root = Path("fixture")
        server.root = root
        stop = threading.Event()
        server._stopping = stop
        folders = studio_cache.ListFolders(root, frozenset({("morty", 1, 1)}))
        with (patch.object(record_store, "list_root", return_value=root),
              patch.object(studio_cache.ListFolders, "read", return_value=folders),
              patch.object(list_page.ListLinks, "loaded") as load,
              patch.object(serve, "journal_line") as journal,
              patch.object(image_store, "linked_pictures", side_effect=OSError("bad\nrecord")) as pictures):
            serve.ReviewLinksServer.prepare_list_links(server)
            pictures.assert_called_once_with(root / "images", stopping=stop.is_set)
            journal.assert_called_once_with("Picture links: bad record")
            load.assert_called_once_with(staff.StaffId("morty"))

        def stop_after_one(_folder: Path) -> None:
            stop.set()
            raise OSError

        with (patch.object(image_store, "_picture_folders", return_value=[Path("a"), Path("b")]),
              patch.object(image_store, "_kept_reference", side_effect=stop_after_one) as read,
              patch.object(studio_cache.ListFolders, "read") as scan):
            serve.ReviewLinksServer.prepare_list_links(server)
            read.assert_called_once_with(Path("a"))
            scan.assert_not_called()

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

    def test_recovery_waits_for_quiet_without_a_job_turn(self) -> None:
        def recover(order: StartOrder, started: threading.Event) -> bool:
            started.set()
            return order.wait_quiet()

        with limits(0.05, NEVER), ThreadPoolExecutor(max_workers=1) as worker:
            for release in ("no hold", "quiet", "Review", "Studio", "stop"):
                with self.subTest(release=release):
                    order = StartOrder()
                    started = threading.Event()

                    if release != "no hold":
                        order.hold()
                    try:
                        with order.item_read():
                            result = worker.submit(recover, order, started)
                            self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                            if release == "quiet":
                                with self.assertRaises(TimeoutError):
                                    _ = result.result(start_order.QUIET_SECONDS * 2)
                            elif release != "no hold":
                                self.assertFalse(result.done())
                            if release == "Review":
                                order.need(StartJob.REVIEW)
                            elif release == "Studio":
                                order.need(StartJob.STUDIO)
                            elif release == "stop":
                                order.stop()
                            if release != "quiet":
                                self.assertEqual(result.result(TEST_HANG_GUARD_SECS), release != "stop")
                            ended = time.monotonic()
                        if release == "quiet":
                            self.assertTrue(result.result(TEST_HANG_GUARD_SECS))
                            self.assertGreaterEqual(time.monotonic(), ended + start_order.QUIET_SECONDS)
                    finally:
                        order.stop()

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

    def test_no_job_waits_after_the_hard_end(self) -> None:
        with limits(NEVER, 0.0):
            order = StartOrder()
            order.hold()
            with order.item_read():
                self.assertTrue(order.wait_turn(StartJob.SWEEP))

    def test_only_one_news_request_waits_for_the_first_review_build(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = NewsReviewCache(root, start_worker=False)
        with limits(NEVER, NEVER), ThreadPoolExecutor(max_workers=1) as worker:
            cache.readers.start_order.hold()
            cache.start()
            first = worker.submit(cache.read_news)
            try:
                self.assertTrue(cache.news_waits.started.wait(TEST_HANG_GUARD_SECS))
                cache.read_news()
                self.assertEqual(cache.news_waits.count, 1)
                # The build fails, so a request after the next quiet period waits again.
                cache.readers.start_order.need(StartJob.REVIEW)
                first.result(timeout=TEST_HANG_GUARD_SECS)
                cache.readers.review.last_read = -math.inf
                cache.read_news()
                self.assertEqual(cache.news_waits.count, 2)
            finally:
                cache.readers.start_order.stop()
                cache.close()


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
        # The start of a live server saves this fact. With it, the next server checks the reply proofs in a start job.
        _ = review_submissions.move_reply_proofs(review_submissions.LocalProofMove(self.root), dry_run=False)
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

    def test_start_prepares_folder_links_before_the_first_detail(self) -> None:
        ready = threading.Event()
        prepare = serve.ReviewLinksServer.prepare_list_links
        links: dict[Path, object] = {}

        def load(server: serve.ReviewLinksServer) -> None:
            # A restart discards the links of the previous process.
            links.clear()
            prepare(server)
            ready.set()

        with (patch.object(list_page, "_published_links", links),
              patch.object(serve.ReviewLinksServer, "prepare_list_links", load), self.restarted() as server):
            self.assertTrue(ready.wait(TEST_HANG_GUARD_SECS))
            with patch.object(the_list, "_folder_rows", side_effect=AssertionError("detail rescanned the folder")):
                detail = server.item_detail_build(self.item_key)
                self.assertIsInstance(detail, item_details.ItemDetail)

            keeper = staff.StaffId(self.item_key.partition("/")[0])
            folder = list_records.list_folder_identity(keeper)
            load_lock = threading.Lock()
            with ThreadPoolExecutor(max_workers=1) as worker, patch.object(list_page, "_folder_loads", {folder: load_lock}):
                with load_lock:
                    current = worker.submit(list_page.ListLinks.loaded, keeper)
                    self.assertEqual(current.result(TEST_HANG_GUARD_SECS).keeper, keeper)

    def observe_recovery(self) -> threading.Event:
        recovered = threading.Event()
        recover = change_page.recover_pending

        def resume(status: change_page.DeliveryStatus, *, stopping: Callable[[], bool]) -> None:
            recover(status, stopping=stopping)
            recovered.set()

        _ = self.enterContext(patch.object(change_page, "recover_pending", resume))
        return recovered

    def test_an_item_read_runs_before_each_job(self) -> None:
        reading, release = threading.Event(), threading.Event()
        load = list_records.load

        def held(keeper: staff.StaffId, identity: str) -> list_records.ListItem:
            if threading.current_thread().name != "review-snapshot" and not reading.is_set():
                reading.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return load(keeper, identity)

        path = studio_page.PAGE_PATH + "?" + urlencode({"item": self.item_key, "detail": "1"})
        recovered = self.observe_recovery()
        with self.restarted() as server:
            self.wait_for_all_jobs()
            statuses: list[int] = []
            with patch.object(list_records, "load", held):
                reader = threading.Thread(target=lambda: statuses.append(self.request(path).status), daemon=True)
                reader.start()
                try:
                    self.assertTrue(reading.wait(TEST_HANG_GUARD_SECS))
                    self.assertTrue(server.delivery_status.startup_recovery_pending.is_set())
                    self.assertFalse(recovered.is_set())
                    self.assertTrue(self.turns.ended.empty())
                finally:
                    # The end of the read is the event that starts the jobs.
                    start_order.QUIET_SECONDS = 0.0
                    release.set()
                    reader.join(TEST_HANG_GUARD_SECS)
            self.assertEqual(statuses, [200])
            self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual([self.turns.next() for _ in StartJob], [(job, True) for job in StartJob])

    def test_a_review_visit_starts_the_review_build_at_once(self) -> None:
        with self.restarted():
            self.wait_for_all_jobs()
            # The server holds a browser visit until the first build ends.
            visit = self.request(review_page.PAGE_PATH + "?index=1", headers={"Accept": "text/html"})
            self.assertEqual(visit.status, 200)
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

    def test_a_pending_save_result_starts_delivery_recovery(self) -> None:
        hold = send_hold.new_hold_id()
        folder = self.root / send_hold.HOLD_FOLDER
        folder.mkdir(exist_ok=True)
        reply = send_hold.HeldResponse(200, "application/json", b'{"review_save_record": true}')
        _ = (folder / f"{hold}.json").write_text(json.dumps(send_hold.released_file(reply)))
        owner = staff.StaffId(self.item_key.partition("/")[0])
        source = self.root / "feedback.md"
        page = change_page.ReviewMessagePage(source, self.root, (source.stem,), "", {
            "saved": True, "source": str(source), "owner": owner, "message": "Check the layout."})
        delivery = self.server.delivery_status.begin(page, source.stem, "verdict", recipients=(owner,))
        self.server.review_attempts.prepare_delivery(hold, serve.SavedReviewAttempt(
            True, hold, delivery, serve.SavedReviewDelivery(source, source.stem), serve.ReviewDeliveryInProgress(hold)))
        recovered = self.observe_recovery()
        path = f"{send_hold.HOLD_PATH}/{hold}"
        with patch.object(change_page, "send_to_staff", return_value="sent") as send, self.restarted() as server:
            self.wait_for_all_jobs()
            self.assertTrue(server.delivery_status.startup_recovery_pending.is_set())
            self.assertEqual(self.request(path).status, 202)
            self.assertEqual({self.turns.next(), self.turns.next()}, {(StartJob.REVIEW, True), (StartJob.STUDIO, True)})
            self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
            send.assert_called_once()
            result = self.request(path)
            self.assertEqual((result.status, json.loads(result.body)), (200, {"words_saved": True, "hold": hold}))

    def test_the_snapshot_sweep_waits_for_its_turn(self) -> None:
        # The last server can still sweep, and only the sweep of the next server counts.
        assert self.server.snapshot_sweep is not None
        self.server.snapshot_sweep.join(TEST_HANG_GUARD_SECS)
        with patch.object(serve, "sweep_snapshots", return_value=0) as sweep, self.restarted() as server:
            self.wait_for_all_jobs()
            waiting = server.snapshot_sweep
            assert waiting is not None
            # An hourly sweep that is due during the wait does not start a second one.
            server.start_snapshot_sweep()
            self.assertIs(server.snapshot_sweep, waiting)
            sweep.assert_not_called()
            server.studio_cache.readers.start_order.need(StartJob.SWEEP)
            self.assertEqual(self.turns.next(), (StartJob.SWEEP, True))
            waiting.join(TEST_HANG_GUARD_SECS)
            sweep.assert_called_once()

    def test_a_server_stop_during_the_wait_runs_no_sweep(self) -> None:
        assert self.server.snapshot_sweep is not None
        self.server.snapshot_sweep.join(TEST_HANG_GUARD_SECS)
        with patch.object(serve, "sweep_snapshots", return_value=0) as sweep:
            with self.restarted() as server:
                self.wait_for_all_jobs()
            assert server.snapshot_sweep is not None
            self.assertFalse(server.snapshot_sweep.is_alive())
            sweep.assert_not_called()

    def test_only_the_first_page_does_not_wait_without_a_passed_page(self) -> None:
        release, build = threading.Event(), review_page.ReviewSnapshotCache._build_from_stores  # pyright: ignore[reportPrivateUsage]

        def held(cache: review_page.ReviewSnapshotCache) -> review_page.ReviewSnapshot:
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return build(cache)

        with (patch.object(review_page.ReviewSnapshotCache, "_build_from_stores", held),
              self.restarted(passed_page=False) as server):
            try:
                self.assertEqual({self.turns.next(), self.turns.next()}, {(StartJob.REVIEW, True), (StartJob.STUDIO, True)})
                for waiting in self.turns.waiting.values():
                    self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
                order = server.studio_cache.readers.start_order
                start_order.QUIET_SECONDS = 0.0
                with order.item_read():
                    pass
                # No job after the Review build can start before its end, also with no item read.
                self.assertGreater(order._end, -math.inf)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(order._start(StartJob.INDEX), order._end)  # pyright: ignore[reportPrivateUsage]
                self.assertTrue(self.turns.ended.empty())
            finally:
                release.set()
            self.assertEqual(self.request(studio_page.PAGE_PATH).status, 200)
            self.assertEqual([self.turns.next() for _ in range(3)],
                             [(StartJob.INDEX, True), (StartJob.SWEEP, True), (StartJob.REPLY_PROOFS, True)])

    def test_a_server_stop_ends_each_wait(self) -> None:
        with patch.object(change_page, "recover_pending", wraps=change_page.recover_pending) as recover:
            with self.restarted() as server:
                self.wait_for_all_jobs()
                self.assertTrue(server.delivery_status.startup_recovery_pending.is_set())
            recover.assert_not_called()
            self.assertFalse(server.delivery_status.startup_recovery_pending.is_set())
        self.assertEqual({self.turns.next() for _ in StartJob}, {(job, False) for job in StartJob})


if __name__ == "__main__":
    _ = unittest.main()
