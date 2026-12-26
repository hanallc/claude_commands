from __future__ import annotations

import base64
import contextlib
import errno
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.lib import atomic_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
from scripts.review_links import (
    accounts_page, alerts_page, go_ledger, page_frame, pause_actions, review_page, save_fault, save_log, send_hold, serve, settings_page,
    studio_page,
)
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.review_links.save_fault import SaveFault
from scripts.review_links.send_hold import HeldResponse, Holds, HoldState, UndoResult

OK = HeldResponse(200, "application/json; charset=utf-8", b'{"saved":true}')


class Replays:
    """Record each replayed send and answer it with one fixed response."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, str], bytes]] = []
        self.done: threading.Event = threading.Event()

    def __call__(self, path: str, headers: Mapping[str, str], body: bytes) -> HeldResponse:
        self.sent.append((path, dict(headers), body))
        self.done.set()
        return OK


@dataclass(frozen=True)
class StoppedWrite:
    """The first disk sync waits for `finish`. The later syncs do not wait."""
    started: threading.Event = field(default_factory=threading.Event)
    finish: threading.Event = field(default_factory=threading.Event)


@contextlib.contextmanager
def stop_first_sync(*, fails: bool = False) -> Generator[StoppedWrite]:
    write, first, sync = StoppedWrite(), threading.Lock(), os.fsync

    def slow(descriptor: int) -> None:
        if first.acquire(blocking=False):
            write.started.set()
            if not write.finish.wait(TEST_HANG_GUARD_SECS) or fails:
                raise OSError("The disk failed.")
        sync(descriptor)

    with patch.object(os, "fsync", slow):
        try:
            yield write
        finally:
            write.finish.set()


class ObservedHolds(Holds):
    """Set `waits` when a thread starts to wait for the turn of a hold."""

    def __init__(self, folder: Path, replay: send_hold.Replay) -> None:
        super().__init__(folder, replay)
        self.waits: threading.Event = threading.Event()

    @override
    @contextlib.contextmanager
    def _turn(self, hold_id: str) -> Generator[None]:
        with self._lock:
            if hold_id in self._turns and self._turns[hold_id].thread != threading.get_ident():
                self.waits.set()
        with super()._turn(hold_id):
            yield


class HoldsTests(unittest.TestCase):
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / send_hold.HOLD_FOLDER
        _ = self.enterContext(patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0))
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.folder.parent / "state")}))

    def set_list_stop(self, state: admission.StopState) -> None:
        folder = self.folder.parent / "state"
        admission.prepare()
        admission.write(admission.StopRecord("test", state, folder / "backup"))

    def held_files(self) -> list[str]:
        return sorted(path.name for path in self.folder.glob("*.json"))

    def test_an_undo_before_the_time_ends_replaces_the_send_with_an_undone_mark(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        hold_id = holds.hold("/review", {"Origin": "http://host", "Cookie": "kept out"}, b"words", 60)["hold"]
        self.assertTrue(send_hold.valid_hold_id(hold_id))
        self.assertIs(holds.result(hold_id, wait=0), HoldState.PENDING)
        self.assertIs(holds.undo(hold_id), UndoResult.UNDONE)
        self.assertEqual(self.held_files(), [f"{hold_id}.json"])
        self.assertNotIn(base64.b64encode(b"words").decode(), (self.folder / f"{hold_id}.json").read_text())
        # A repeated undo, after a lost answer, still says undone.
        self.assertIs(holds.undo(hold_id), UndoResult.UNDONE)
        self.assertIs(holds.result(hold_id, wait=0), HoldState.UNDONE)
        with patch.object(send_hold, "result_keep_seconds", return_value=-1):
            holds.expire()
        self.assertEqual(self.held_files(), [])
        self.assertIs(holds.undo(hold_id), UndoResult.MISSING)
        self.assertEqual(replays.sent, [])

    def test_a_picture_result_and_its_alert_keep_each_other(self) -> None:
        def receipt(count: str, saved: send_hold.PendingFile, _response: HeldResponse) -> send_hold.PictureBatch:
            target = send_hold.UnknownDestination(kind="unknown", path=saved["path"])
            return send_hold.PictureBatch(count=int(count), target=target, results={})

        holds = Holds(self.folder, Replays(), picture_receipt=receipt)

        def apply(count: str) -> str:
            key = send_hold.new_hold_id()
            with holds.direct("/review", {send_hold.PICTURES_HEADER: count}, b"words", key) as save:
                assert isinstance(save, send_hold.DirectSave)
                save.result = OK
            return key

        # A count that the server cannot read is stored as zero.
        _ = apply("0")
        self.assertEqual(holds.picture_waits(), {})
        key = apply("2")
        applied = holds.picture_waits()
        self.assertEqual(list(applied), [key])
        holds.confirm(key)
        self.assertEqual(holds.picture_waits(), applied)
        holds.record_picture(key, "1", {"result": "stored"})
        alert: send_hold.StoredAlert = {"since": 5.0, "route": {"key": "alert", "recipient": "owner"}}
        self.assertTrue(holds.update_picture_alert(key, alert))
        self.assertEqual(holds.picture_waits(), {key: 5.0})
        holds.record_picture(key, "2", {"result": "stored"})
        self.assertEqual(holds.picture_waits(), {})
        self.assertFalse(holds.update_picture_alert(key, {**alert, "sent": "alert"}))
        self.assertIsNone(holds.waiting_pictures(key))
        saved = holds.pictures(key)
        self.assertEqual(saved["results"], {"1": {"result": "stored"}, "2": {"result": "stored"}})
        self.assertEqual(saved.get("alert"), {**alert, "sent": "alert"})

    def test_expiry_ignores_a_temporary_file_that_goes_away_during_the_check(self) -> None:
        holds = Holds(self.folder, Replays())
        self.folder.mkdir(parents=True, exist_ok=True)
        gone, old = self.folder / ".a.tmp", self.folder / ".b.tmp"
        is_file, status = Path.is_file, Path.stat

        def is_file_then_remove(file: Path) -> bool:
            found = is_file(file)
            if file == gone:
                file.unlink(missing_ok=True)
            return found

        def stat_then_remove(file: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            found = status(file, follow_symlinks=follow_symlinks)
            if file == gone:
                file.unlink(missing_ok=True)
            return found

        for path in (gone, old):
            _ = path.write_text("part")
        with (patch.object(send_hold, "result_keep_seconds", return_value=-1),
              patch.object(Path, "is_file", is_file_then_remove), patch.object(Path, "stat", stat_then_remove)):
            holds.expire()
        self.assertEqual(list(self.folder.glob(".*.tmp")), [])

    def test_a_failed_undo_write_keeps_the_send_and_its_timer(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        hold_id = holds.hold("/review", {}, b"words", 0.3)["hold"]
        with patch.object(send_hold, "write_text_atomic", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            _ = holds.undo(hold_id)
        self.assertIs(holds.result(hold_id, wait=0), HoldState.PENDING)
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/review", {}, b"words")])
        self.assertIs(holds.undo(hold_id), UndoResult.ALREADY_SENT)

    def test_replay_keeps_the_requested_delivery_receipt(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        headers = {"X-Review-Delivery-Result": "studio-answer"}
        hold_id = holds.hold("/review", {**headers, "Cookie": "private"}, b"answer", 60)["hold"]
        self.assertTrue(holds.send_now(hold_id))
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/review", headers, b"answer")])

    def test_a_pending_file_without_a_timer_waits_before_its_answer(self) -> None:
        holds = Holds(self.folder, Replays())
        hold_id = holds.hold("/review", {}, b"words", 60)["hold"]
        self.assertTrue(holds.stop_if_idle())
        after = Holds(self.folder, Replays())
        started = time.monotonic()
        self.assertIs(after.result(hold_id, wait=0.3), HoldState.PENDING)
        self.assertGreaterEqual(time.monotonic() - started, 0.25)

    def test_active_bodies_include_pending_sends_after_restart(self) -> None:
        holds = Holds(self.folder, Replays())
        review = holds.hold("/review", {}, b"review words", 60)["hold"]
        images = holds.hold("/images", {}, b"image words", 60)["hold"]
        self.assertTrue(holds.stop_if_idle())
        after = Holds(self.folder, Replays())
        after.recover()
        self.assertEqual(after.active_bodies("/images"), (b"image words",))
        self.assertIs(after.undo(images), UndoResult.UNDONE)
        self.assertEqual(after.active_bodies("/images"), ())
        self.assertEqual(after.active_bodies("/review"), (b"review words",))
        self.assertIs(after.undo(review), UndoResult.UNDONE)

    def test_a_stop_waits_for_a_hold_request_and_stores_one_after_it(self) -> None:
        holds = Holds(self.folder, Replays())
        with holds.answering():
            self.assertFalse(holds.stop_if_idle())
        self.assertTrue(holds.stop_if_idle())
        with holds.answering():
            late = holds.hold("/review", {}, b"late", 0)["hold"]
        after = Holds(self.folder, Replays())
        after.recover()
        self.assertEqual(after.result(late, wait=TEST_HANG_GUARD_SECS), OK)

    def test_failed_request_write_reports_console_down_and_accepts_a_retry(self) -> None:
        holds = Holds(self.folder, Replays())
        request = "1" * 24
        self.folder.touch()
        with self.assertRaises(send_hold.StoreError) as failure:
            _ = holds.hold("/review", {}, b"words", 0, request_id=request)
        self.assertEqual(failure.exception.code, "console_down")
        self.folder.unlink()
        _ = holds.hold("/review", {}, b"words", 0, request_id=request)
        self.assertEqual(holds.result(request, wait=TEST_HANG_GUARD_SECS), OK)

    def test_a_slow_first_write_stops_no_page_read_and_no_other_press(self) -> None:
        replays = Replays()
        holds = ObservedHolds(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        self.folder.mkdir(mode=0o700)
        key = send_hold.new_hold_id()
        with ThreadPoolExecutor(5) as threads, stop_first_sync() as write:
            first = threads.submit(holds.hold, "/review", {}, b"id=1", 600, request_id=key)
            self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
            # Fail here at once if the write holds the lock. The reads below would wait for the hang guard.
            self.assertTrue(holds._lock.acquire(blocking=False))  # pyright: ignore[reportPrivateUsage]
            holds._lock.release()  # pyright: ignore[reportPrivateUsage]
            repeat = threads.submit(holds.hold, "/review", {}, b"id=1", 600, request_id=key)
            self.assertTrue(holds.waits.wait(TEST_HANG_GUARD_SECS))
            reads = [threads.submit(holds.active_bodies, "/review") for _ in range(2)]
            other = threads.submit(holds.hold, "/list", {}, b"id=2", 600)
            self.assertEqual([read.result(TEST_HANG_GUARD_SECS) for read in reads], [(), ()])
            self.assertTrue(holds.has_hold(other.result(TEST_HANG_GUARD_SECS)["hold"]))
            self.assertIs(holds.result(key, wait=0), HoldState.PENDING)
            self.assertFalse(first.done() or repeat.done())
            write.finish.set()
            self.assertEqual([press.result(TEST_HANG_GUARD_SECS)["hold"] for press in (first, repeat)], [key, key])
        self.assertEqual(holds.active_bodies("/review"), (b"id=1",))
        log = [cast(dict[str, str], json.loads(line)) for line in (self.folder.parent / save_log.FILE).read_text().splitlines()]
        self.assertEqual([row["state"] for row in log if row["request_id"] == key], ["stored"])
        self.assertTrue(holds.send_now(key))
        self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/review", {}, b"id=1")])

    def test_a_failed_slow_write_leaves_no_saved_send(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        self.folder.mkdir(mode=0o700)
        key = send_hold.new_hold_id()
        with ThreadPoolExecutor(1) as threads, stop_first_sync(fails=True) as write:
            press = threads.submit(holds.hold, "/review", {}, b"id=1", 0, request_id=key)
            self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
            write.finish.set()
            self.assertIsInstance(press.exception(TEST_HANG_GUARD_SECS), send_hold.StoreError)
        after = Holds(self.folder, replays)
        after.recover()
        for server in (holds, after):
            self.assertEqual(server.active_bodies("/review"), ())
            self.assertIs(server.result(key, wait=0), HoldState.MISSING)
        self.assertEqual(replays.sent, [])

    def test_a_later_send_of_the_same_item_waits_for_the_slow_write_of_the_first(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        self.folder.mkdir(mode=0o700)
        with ThreadPoolExecutor(1) as threads, stop_first_sync() as write:
            first = threads.submit(holds.hold, "/review", {}, b"id=1&words=old", 0)
            self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
            later = holds.hold("/review", {}, b"id=1&words=new", 0)["hold"]
            other = holds.hold("/review", {}, b"id=2", 0)["hold"]
            # The send of the other item left after the later send of this item was due.
            self.assertEqual(holds.result(other, wait=TEST_HANG_GUARD_SECS), OK)
            self.assertIs(holds.result(later, wait=0), HoldState.PENDING)
            write.finish.set()
            _ = first.result(TEST_HANG_GUARD_SECS)
            self.assertEqual(holds.result(later, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual([body for _, _, body in replays.sent], [b"id=2", b"id=1&words=old", b"id=1&words=new"])

    def test_a_late_write_does_not_replace_a_newer_state(self) -> None:
        for slow in ("alert", "undo"):
            with self.subTest(slow=slow):
                replays = Replays()
                holds = ObservedHolds(self.folder / slow, replays)
                self.addCleanup(holds.stop_if_idle)
                key = holds.hold("/review", {}, b"words", 600)["hold"]
                alert = holds.open_saves()[key]
                alert["approval_since"] = time.time()
                with ThreadPoolExecutor(2) as threads, stop_first_sync() as write:
                    if slow == "alert":
                        early = threads.submit(holds.update_approval, key, alert)
                        self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
                        undo = threads.submit(holds.undo, key)
                    else:
                        undo = threads.submit(holds.undo, key)
                        self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
                        # The Undo time ends during the write of the Undo.
                        early = threads.submit(holds.send_now, key)
                    self.assertTrue(holds.waits.wait(TEST_HANG_GUARD_SECS))
                    write.finish.set()
                    self.assertIs(undo.result(TEST_HANG_GUARD_SECS), UndoResult.UNDONE)
                    self.assertEqual(early.result(TEST_HANG_GUARD_SECS), slow == "alert")
                after = Holds(self.folder / slow, replays)
                after.recover()
                for server in (holds, after):
                    self.assertIs(server.result(key, wait=0), HoldState.UNDONE)
                self.assertEqual(replays.sent, [])

    def test_an_alert_after_the_result_does_not_write_the_request_again(self) -> None:
        arrived, ended = threading.Event(), threading.Event()

        class LateAlert(Holds):
            @override
            @contextlib.contextmanager
            def _turn(self, hold_id: str) -> Generator[None]:
                if threading.current_thread().name.startswith("alert") and not arrived.is_set():
                    arrived.set()
                    if not ended.wait(TEST_HANG_GUARD_SECS):
                        raise OSError("The send did not end.")
                with super()._turn(hold_id):
                    yield

        replays = Replays()
        holds = LateAlert(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        key = holds.hold("/review", {}, b"words", 600)["hold"]
        alert = holds.open_saves()[key]
        self.assertTrue(holds.update_approval(key, {**alert, "failed_since": time.time()}))
        with ThreadPoolExecutor(1, thread_name_prefix="alert") as threads:
            late = threads.submit(holds.update_approval, key, alert)
            try:
                self.assertTrue(arrived.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(holds.send_now(key))
                self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
            finally:
                ended.set()
            self.assertFalse(late.result(TEST_HANG_GUARD_SECS))
        after = Holds(self.folder, replays)
        after.recover()
        for server in (holds, after):
            self.assertEqual(server.result(key, wait=0), OK)
        self.assertEqual(len(replays.sent), 1)

    def test_the_cleanup_skips_a_hold_whose_write_runs(self) -> None:
        holds = ObservedHolds(self.folder, Replays())
        self.addCleanup(holds.stop_if_idle)
        key = holds.hold("/review", {}, b"words", 0)["hold"]
        self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        path = self.folder / f"{key}.json"
        saved = cast(send_hold.HoldFile, json.loads(path.read_text()))
        # The result is old. The next cleanup would change it.
        _ = path.write_text(json.dumps({**saved, "released_at": 1.0}))
        with ThreadPoolExecutor(2) as threads, stop_first_sync() as write:
            confirming = threads.submit(holds.confirm, key)
            self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
            cleanup = threads.submit(holds.expire)
            cleanup.add_done_callback(lambda _: holds.waits.set())
            self.assertTrue(holds.waits.wait(TEST_HANG_GUARD_SECS))
            self.assertTrue(cleanup.done())
            write.finish.set()
            confirming.result(TEST_HANG_GUARD_SECS)
        self.assertEqual(self.held_files(), [f"{key}.json"])
        with patch.object(send_hold, "result_keep_seconds", return_value=-1):
            holds.expire()
        self.assertEqual(self.held_files(), [])

    def test_the_name_of_a_joined_request_waits_for_the_write_of_the_join(self) -> None:
        class Joins(Holds):
            asked: threading.Event = threading.Event()

            def join(self, request_id: str, hold_id: str) -> send_hold.HeldFields:
                return self._join(request_id, hold_id)

            def observed_name(self, request_id: str) -> str:
                wait_for = self._lock.wait_for

                def observed(predicate: Callable[[], bool], timeout: float | None = None) -> bool:
                    self.asked.set()
                    return wait_for(predicate, timeout)

                with patch.object(self._lock, "wait_for", observed):
                    return self.canonical_hold_id(request_id)

        holds = Joins(self.folder, Replays())
        self.addCleanup(holds.stop_if_idle)
        key, request = holds.hold("/review", {}, b"words", 600)["hold"], send_hold.new_hold_id()
        with ThreadPoolExecutor(2) as threads, stop_first_sync() as write:
            joining = threads.submit(holds.join, request, key)
            self.assertTrue(write.started.wait(TEST_HANG_GUARD_SECS))
            self.assertTrue(holds.knows_hold(request))
            named = threads.submit(holds.observed_name, request)
            named.add_done_callback(lambda _: holds.asked.set())
            self.assertTrue(holds.asked.wait(TEST_HANG_GUARD_SECS))
            write.finish.set()
            self.assertEqual(named.result(TEST_HANG_GUARD_SECS), key)
            self.assertEqual(joining.result(TEST_HANG_GUARD_SECS)["hold"], key)

    def test_the_first_timer_of_a_failed_direct_save_does_not_send_the_retry(self) -> None:
        class LateTimer(Holds):
            arrived: threading.Event = threading.Event()
            saved: threading.Event = threading.Event()
            ended: threading.Event = threading.Event()

            @override
            def _start_timer(self, hold_id: str, seconds: float) -> None:
                super()._start_timer(hold_id, 600 if seconds else 0)

            @override
            def _claim_direct(self, key: str) -> bool:
                return self.arrived.wait(TEST_HANG_GUARD_SECS) and super()._claim_direct(key)

            @override
            def _release_admitted(self, hold_id: str, *, after_stop: bool = False) -> None:
                self.arrived.set()
                try:
                    if self.saved.wait(TEST_HANG_GUARD_SECS):
                        super()._release_admitted(hold_id, after_stop=after_stop)
                finally:
                    self.ended.set()

        replays = Replays()
        holds = LateTimer(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        with holds.direct("/review", {}, b"words", send_hold.new_hold_id()) as action:
            # The handler gives no result, so the save waits for its retry time.
            self.assertIsInstance(action, send_hold.DirectSave)
        holds.saved.set()
        self.assertTrue(holds.ended.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(replays.sent, [])
        self.assertTrue(holds.stop_if_idle())

    def test_fixture_request_can_read_holds_during_a_write(self) -> None:
        for operation in ("replay", "approval"):
            fixture = threading.Lock()
            writing = threading.Event()
            timeout = threading.Event()

            class FixtureWrite(Holds):
                @override
                def _write(self, hold_id: str, saved: send_hold.HoldFile) -> None:
                    if saved["state"] == "applying" or "approval_since" in saved:
                        writing.set()
                        if not fixture.acquire(timeout=5):
                            timeout.set()
                            raise OSError("The direct request still owns the fixture lock.")
                        fixture.release()
                    super()._write(hold_id, saved)

            with self.subTest(operation=operation):
                holds = FixtureWrite(self.folder / operation, Replays())
                self.addCleanup(holds.stop_if_idle)
                key = holds.hold(page_frame.LIST_PAGE_PATH, {}, b"action=approve-plan", 600)["hold"]
                saved = holds.open_saves()[key]
                saved["approval_since"] = time.time()
                thread = threading.Thread(target=holds.update_approval, args=(key, saved), daemon=True)
                with fixture:
                    if operation == "approval":
                        thread.start()
                    else:
                        self.assertTrue(holds.send_now(key))
                    self.assertTrue(writing.wait(5))
                    self.assertIn(key, holds.open_saves())
                self.assertFalse(timeout.is_set())
                if operation == "approval":
                    thread.join(5)
                    self.assertEqual(holds.open_saves()[key].get("approval_since"), saved["approval_since"])
                else:
                    self.assertEqual(holds.result(key, wait=5), OK)

    def test_finished_direct_approval_leaves_the_open_saves_before_the_reply(self) -> None:
        holds = Holds(self.folder, Replays())
        key = send_hold.new_hold_id()
        with holds.direct(page_frame.LIST_PAGE_PATH, {}, b"action=approve-plan", key) as action:
            assert isinstance(action, send_hold.DirectSave)
            self.assertIn(key, holds.open_saves())
            _ = action.defer_reply(OK)
            self.assertNotIn(key, holds.open_saves())

    def test_a_failed_direct_claim_leaves_the_timer_active(self) -> None:
        class FailedClaim(Holds):
            failed: bool = False

            @override
            def _write(self, hold_id: str, saved: send_hold.HoldFile) -> None:
                if saved["state"] == "applying" and not self.failed:
                    self.failed = True
                    raise OSError("The claim failed.")
                super()._write(hold_id, saved)

        replays = Replays()
        holds = FailedClaim(self.folder, replays)
        key = send_hold.new_hold_id()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            with holds.direct("/review", {}, b"words", key) as result:
                self.assertEqual(result, {"hold": key, "seconds": 0})
        self.assertIn("The claim failed.", errors.getvalue())
        self.assertEqual(holds.result(key, wait=5), OK)
        self.assertEqual(replays.sent, [("/review", {}, b"words")])

    def test_a_failed_result_write_keeps_the_result_in_memory_and_the_request_on_disk(self) -> None:
        class FullDisk(Holds):
            @override
            def _write(self, hold_id: str, saved: send_hold.HoldFile) -> None:
                if saved["state"] == "released":
                    raise OSError("disk full")
                super()._write(hold_id, saved)

        replays = Replays()
        holds = FullDisk(self.folder, replays)
        with contextlib.redirect_stderr(io.StringIO()):
            hold_id = holds.hold("/review", {}, b"words", 0)["hold"]
            self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertTrue(holds.stop_if_idle())
        self.assertEqual(replays.sent, [("/review", {}, b"words")])
        self.assertEqual(self.held_files(), [f"{hold_id}.json"])
        self.assertIs(holds.undo(hold_id), UndoResult.ALREADY_SENT)
        saved = cast(send_hold.PendingFile, json.loads((self.folder / f"{hold_id}.json").read_text()))
        self.assertEqual((saved["state"], base64.b64decode(saved["body"])), ("applying", b"words"))

        holds.confirm(hold_id)
        self.assertIs(holds.result(hold_id, wait=0), HoldState.CONFIRMED)
        after = Holds(self.folder, replays)
        after.recover()
        self.assertIs(after.result(hold_id, wait=0), HoldState.CONFIRMED)
        self.assertEqual(len(replays.sent), 1)

    def test_the_send_leaves_when_the_time_ends_and_its_result_stays_until_the_sweep(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        headers = {"origin": "http://host", "X-Undo-Hold": "1", "Cookie": "c", "Content-Type": "text/plain"}
        hold_id = holds.hold("/review", headers, b"words", 0.05)["hold"]
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/review", {"origin": "http://host", "Content-Type": "text/plain"}, b"words")])
        # A browser that lost the answer reads it again.
        self.assertEqual(holds.result(hold_id, wait=0), OK)
        holds.expire()
        self.assertEqual(self.held_files(), [f"{hold_id}.json"])
        with patch.object(send_hold, "result_keep_seconds", return_value=-1):
            holds.expire()
            self.assertIs(holds.result(hold_id, wait=0), HoldState.CONFIRMED)
            self.assertEqual(holds.hold("/review", headers, b"words", 0, request_id=hold_id)["hold"], hold_id)
            self.assertIs(holds.result(hold_id, wait=0), HoldState.CONFIRMED)
            self.assertEqual(len(replays.sent), 1)
            holds.expire()
        self.assertEqual(self.held_files(), [])
        self.assertIs(holds.result(hold_id, wait=0), HoldState.MISSING)

    def test_an_undo_after_the_send_left_says_already_sent(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        hold_id = holds.hold("/list", {}, b"words", 0.0)["hold"]
        self.assertTrue(replays.done.wait(5))
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertIs(holds.undo(hold_id), UndoResult.ALREADY_SENT)
        self.assertEqual(replays.sent, [("/list", {}, b"words")])

    def test_send_now_releases_a_pending_send_once(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        hold_id = holds.hold("/review", {}, b"words", 60)["hold"]
        self.assertTrue(holds.send_now(hold_id))
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertFalse(holds.send_now(hold_id))
        self.assertIs(holds.undo(hold_id), UndoResult.ALREADY_SENT)
        self.assertEqual(len(replays.sent), 1)

        before = Holds(self.folder, replays)
        early = before.hold("/review", {}, b"early", 60)["hold"]
        self.assertTrue(before.stop_if_idle())
        self.assertTrue(before.send_now(early))
        after = Holds(self.folder, replays)
        after.recover()
        self.assertEqual(after.result(early, wait=TEST_HANG_GUARD_SECS), OK)

        class DeadlineFailure(Holds):
            @override
            def _write(self, hold_id: str, saved: send_hold.HoldFile) -> None:
                if saved["state"] == "pending" and saved["due"] <= time.time():
                    raise OSError("Deadline write failed.")
                super()._write(hold_id, saved)

        failed = DeadlineFailure(self.folder, replays)
        key = failed.hold("/review", {}, b"send anyway", 60)["hold"]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(failed.send_now(key))
        self.assertEqual(failed.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual([body for _, _, body in replays.sent], [b"words", b"early", b"send anyway"])

    def test_a_post_over_a_damaged_file_checks_the_receipt_first(self) -> None:
        key = "1" * 24
        held: send_hold.HeldFields = {"hold": key, "seconds": 0}
        receipts: tuple[tuple[send_hold.Receipt, int, int], ...] = (
            (send_hold.Done({"saved": True}, 201), 201, 0), (send_hold.NotDone(), 200, 1))
        for direct in (False, True):
            for receipt, status, sent in receipts:
                with self.subTest(direct=direct, receipt=receipt), contextlib.redirect_stderr(io.StringIO()):
                    # The save log is beside the folder, so each case has its own root.
                    folder = self.folder / f"{direct}-{status}" / send_hold.HOLD_FOLDER
                    folder.mkdir(parents=True)
                    _ = (folder / f"{key}.json").write_text("not json")
                    replays = Replays()

                    def check(_path: str, _headers: Mapping[str, str], _body: bytes, _request: str,
                              answer: send_hold.Receipt = receipt) -> send_hold.Receipt:
                        return answer

                    holds = Holds(folder, replays, check=check)
                    if direct:
                        with holds.direct("/review", {}, b"words", key) as action:
                            self.assertEqual(action, held)
                    else:
                        self.assertEqual(holds.hold("/review", {}, b"words", 60, request_id=key), held)
                    self.assertIs(holds.undo(key), UndoResult.ALREADY_SENT)
                    result = holds.result(key, wait=TEST_HANG_GUARD_SECS)
                    assert isinstance(result, HeldResponse)
                    self.assertEqual((result.status, len(replays.sent)), (status, sent))

    def test_the_save_log_tells_if_a_damaged_press_can_run(self) -> None:
        def pictures(count: str, saved: send_hold.PendingFile, _response: HeldResponse) -> send_hold.PictureBatch:
            target = send_hold.UnknownDestination(kind="unknown", path=saved["path"])
            return send_hold.PictureBatch(count=int(count), target=target, results={})

        cases: tuple[tuple[tuple[save_log.State, ...], HeldResponse | HoldState, int], ...] = (
            (("stored", "applied"), HoldState.CONFIRMED, 0),
            (("stored", "applied", "confirmed"), HoldState.CONFIRMED, 0),
            (("stored", "confirmed"), HoldState.CONFIRMED, 0),
            (("stored", "kept by rule 3"), HoldState.CONFIRMED, 0),
            (("stored", "undone"), HoldState.UNDONE, 0),
            (("stored",), OK, 1),
            (("stored", "refused", "confirmed"), OK, 1),
            (("stored", "refused", "stored", "applied"), HoldState.CONFIRMED, 0))
        for number, (states, expected, sent) in enumerate(cases):
            with self.subTest(states=states), contextlib.redirect_stderr(io.StringIO()):
                root, key = self.folder / str(number), send_hold.new_hold_id()
                folder = root / send_hold.HOLD_FOLDER
                folder.mkdir(parents=True)
                _ = (folder / f"{key}.json").write_text("not json")
                for state in states:
                    save_log.record(root, key, save_log.Target("one", "review"), state, time.time())
                replays = Replays()
                holds = Holds(folder, replays, check=lambda path, headers, body, key: send_hold.NotDone(),
                              picture_receipt=pictures)
                for _ in range(2):
                    self.assertEqual(holds.hold("/review", {send_hold.PICTURES_HEADER: "1"}, b"id=one", 60, request_id=key),
                                     {"hold": key, "seconds": 0})
                    self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), expected)
                self.assertEqual(len(replays.sent), sent)
                self.assertEqual(holds.damaged_files(), {})
                if expected is HoldState.CONFIRMED:
                    # These lines have no facts, as in an old log. The page must not say that the words are saved.
                    self.assertIsNone(holds.confirmed_facts(key))
                    # The page can still send the picture of the press.
                    self.assertEqual(holds.pictures(key)["count"], 1)

    def test_only_the_facts_of_a_reply_prove_a_confirmed_press(self) -> None:
        saved = b'{"answer": "Private words.", "state": "saved", "words_saved": true}'
        facts: dict[str, object] = {"state": "saved", "words_saved": True}
        note = b'{"state": "saved", "kept": true, "applied": false, "action": "Go", "reason": "Private item.", "words_saved": true}'
        kept: dict[str, object] = {"state": "saved", "words_saved": True, "applied": False, "kept": True, "action": "Go",
                                   "reason": "Private item."}
        pending: dict[str, object] = {"state": "sent", "words_receipt": True, "words_delivery": "pending", "delivery": "key",
                                      "delivery_pending": True}
        # Each case has the facts after a confirmation, and the facts after damage to the file.
        cases: tuple[tuple[str, HeldResponse, dict[str, object] | None, dict[str, object] | None], ...] = (
            ("saved", HeldResponse(200, "application/json", saved), facts, facts),
            ("no words", HeldResponse(200, "application/json", b"{}"), {}, {}),
            ("pending delivery", HeldResponse(200, "application/json", json.dumps(pending).encode()), pending, pending),
            ("pending save", HeldResponse(200, "application/json", b'{"state": "pending"}'), None, None),
            ("kept", HeldResponse(200, "application/json", note, kept=True), kept, None),
            ("failed send", HeldResponse(200, "application/json", b'{"state": "saved", "send_failure": "Offline."}'), None, None),
            ("lost words", HeldResponse(200, "application/json", b'{"words_receipt": true, "words_delivery": "lost"}'), None, None),
            ("no receipt", HeldResponse(200, "application/json", b'{"state": "sent", "words_receipt": false}'), None, None),
            ("not saved", HeldResponse(200, "application/json", b'{"outcome": "missing"}'), None, None),
            ("not applied", HeldResponse(200, "application/json", b'{"applied": false}'), None, None),
            ("not JSON", HeldResponse(200, "text/html", b"<p>Saved.</p>"), None, None))
        for number, (name, response, confirmed, damaged) in enumerate(cases):
            with self.subTest(name=name), contextlib.redirect_stderr(io.StringIO()):
                folder, key = self.folder / str(number) / send_hold.HOLD_FOLDER, send_hold.new_hold_id()
                replays: list[bytes] = []

                def replay(_path: str, _headers: Mapping[str, str], body: bytes, response: HeldResponse = response,
                           replays: list[bytes] = replays) -> HeldResponse:
                    replays.append(body)
                    return response

                holds = Holds(folder, replay, check=lambda path, headers, body, key: send_hold.NotDone())
                _ = holds.hold("/review", {}, b"id=one", 0, request_id=key)
                self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), HeldResponse(200, response.content_type, response.body))
                holds.confirm(key)
                self.assertIs(holds.result(key, wait=0), HoldState.CONFIRMED)
                self.assertEqual(holds.confirmed_facts(key), confirmed)
                # A second damage reads the line that the first one wrote.
                for _ in range(2):
                    _ = (folder / f"{key}.json").write_text("not json")
                    _ = holds.hold("/review", {}, b"id=one", 0, request_id=key)
                    self.assertIs(holds.result(key, wait=TEST_HANG_GUARD_SECS), HoldState.CONFIRMED)
                    self.assertEqual(holds.confirmed_facts(key), damaged)
                self.assertEqual(replays, [b"id=one"])
                self.assertNotIn("Private", (folder.parent / save_log.FILE).read_text())

    def test_an_accepted_reply_proves_no_save(self) -> None:
        self.assertIsNone(send_hold.reply_facts(HeldResponse(202, "application/json", b'{"state": "saved"}')))

    def test_an_applied_press_does_not_ask_for_a_new_press(self) -> None:
        results: tuple[save_log.State, ...] = ("applied", "kept by rule 3")
        for number, result in enumerate(results):
            with self.subTest(result=result), contextlib.redirect_stderr(io.StringIO()):
                root, key = self.folder / str(number), send_hold.new_hold_id()
                folder = root / send_hold.HOLD_FOLDER
                folder.mkdir(parents=True)
                _ = (folder / f"{key}.json").write_text("not json")
                save_log.record(root, key, save_log.Target("one", "review"), result, time.time())
                replays = Replays()
                holds = Holds(folder, replays,
                              check=lambda path, headers, body, key: send_hold.Done({"reason": "Try again."}, status=409))
                _ = holds.hold("/review", {}, b"id=one", 0, request_id=key)
                self.assertIs(holds.result(key, wait=TEST_HANG_GUARD_SECS), HoldState.CONFIRMED)
                self.assertEqual(replays.sent, [])
                self.assertEqual(save_log.last_records(root, (key,))[key].state, result)

    def test_a_different_press_over_a_damaged_file_ignores_the_save_log(self) -> None:
        results: tuple[save_log.State, ...] = ("applied", "undone")
        for number, result in enumerate(results):
            with self.subTest(result=result), contextlib.redirect_stderr(io.StringIO()):
                root, key = self.folder / str(number), send_hold.new_hold_id()
                folder = root / send_hold.HOLD_FOLDER
                folder.mkdir(parents=True)
                _ = (folder / f"{key}.json").write_text("not json")
                save_log.record(root, key, save_log.Target("two", "review"), result, time.time())
                replays = Replays()
                holds = Holds(folder, replays, check=lambda path, headers, body, key: send_hold.NotDone())
                _ = holds.hold("/review", {}, b"id=one", 0, request_id=key)
                self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
                self.assertEqual(len(replays.sent), 1)

    def test_a_damaged_press_waits_for_a_readable_save_log(self) -> None:
        key, replays = "1" * 24, Replays()
        self.folder.mkdir(parents=True)
        path = self.folder / f"{key}.json"
        _ = path.write_text("not json")
        holds = Holds(self.folder, replays, check=lambda path, headers, body, key: send_hold.NotDone())
        with (contextlib.redirect_stderr(io.StringIO()), self.assertRaises(send_hold.StoreError),
              patch.object(save_log, "last_records", side_effect=PermissionError("The log is closed."))):
            _ = holds.hold("/review", {}, b"words", 0, request_id=key)
        self.assertEqual((path.read_text(), replays.sent), ("not json", []))

    def test_a_press_over_a_damaged_file_runs_after_a_failed_folder_sync(self) -> None:
        key, replays = "1" * 24, Replays()
        self.folder.mkdir(parents=True)
        _ = (self.folder / f"{key}.json").write_text("not json")
        holds = Holds(self.folder, replays, check=lambda path, headers, body, key: send_hold.NotDone())
        with contextlib.redirect_stderr(io.StringIO()):
            with patch.object(atomic_file, "sync_folder", side_effect=OSError("No sync.")), self.assertRaises(send_hold.StoreError):
                _ = holds.hold("/review", {}, b"words", 0, request_id=key)
            _ = holds.hold("/review", {}, b"words", 0, request_id=key)
        self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(len(replays.sent), 1)

    def test_a_post_over_a_damaged_file_waits_for_the_running_save_of_its_item(self) -> None:
        started, finish, bodies = threading.Event(), threading.Event(), list[bytes]()

        def replay(_path: str, _headers: Mapping[str, str], body: bytes) -> HeldResponse:
            bodies.append(body)
            started.set()
            _ = finish.wait(TEST_HANG_GUARD_SECS)
            return OK

        self.addCleanup(finish.set)
        holds = Holds(self.folder, replay, check=lambda path, headers, body, key: send_hold.NotDone())
        _ = holds.hold("/review", {}, b"id=one&words=first", 0)
        self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
        key = "1" * 24
        _ = (self.folder / f"{key}.json").write_text("not json")
        with contextlib.redirect_stderr(io.StringIO()):
            _ = holds.hold("/review", {}, b"id=one&words=second", 0, request_id=key)
        self.assertIs(holds.result(key, wait=0.2), HoldState.PENDING)
        self.assertEqual(bodies, [b"id=one&words=first"])
        finish.set()
        self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(bodies, [b"id=one&words=first", b"id=one&words=second"])

    def test_an_early_release_marks_an_absent_file_and_keeps_a_damaged_file(self) -> None:
        holds = Holds(self.folder, Replays(), check=lambda path, headers, body, key: send_hold.NotDone())
        absent = "0" * 24
        self.assertTrue(holds.send_now(absent, expect_post=True))
        self.assertEqual(cast(dict[str, object], json.loads((self.folder / f"{absent}.json").read_text()))["state"], "closing")
        self.assertEqual(holds.damaged_files(), {})
        for key, content in (("1" * 24, b'{"state": "pending", "body": "d29y'), ("2" * 24, b'{"state": "other"}'),
                             ("3" * 24, b'{"state": "pending", "body": "d29yZHM="}'),
                             ("4" * 24, b'{"state": "applying", "body": "d29yZHM="}'), ("5" * 24, b'{"state": "released"}'),
                             ("6" * 24, b'{"state": "released", "status": 409, "content_type": "text/plain", "body": "d29y"}'),
                             ("7" * 24, b'{"state": "released", "status": 409, "released_at": 1, "body": "d29y"}'),
                             ("8" * 24, b'{"state": "released", "status": 409, "content_type": "text/plain", "released_at": 1, "body": "d29yZ"}')):
            with self.subTest(content=content), contextlib.redirect_stderr(io.StringIO()):
                path = self.folder / f"{key}.json"
                _ = path.write_bytes(content)
                self.assertFalse(holds.send_now(key, expect_post=True))
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(list(holds.damaged_files()), [path])
                # The POST has the complete press, so it replaces the damaged copy.
                _ = holds.hold("/review", {}, b"words", 0, request_id=key)
                self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
                self.assertEqual(holds.damaged_files(), {})

    def test_a_wrong_shape_in_the_alert_state_does_not_stop_the_server(self) -> None:
        self.folder.mkdir(parents=True)
        path = self.folder / f"{'1' * 24}.json"
        _ = path.write_text("not json")
        os.utime(path, (50, 50))
        state = self.folder.with_name(f"{self.folder.name}-damaged.json")
        name = f"{self.folder.name}/{path.name}"
        shapes: tuple[tuple[object, float], ...] = (
            (5, 50), ({}, 50), ([], 50), ({name: 5}, 50), ({name: {}}, 50), ({name: []}, 50), ({name: {"since": "1"}}, 50),
            ({"other.json": 5, name: {"since": 1}}, 1))
        for content, since in shapes:
            with self.subTest(content=content), contextlib.redirect_stderr(io.StringIO()):
                _ = state.write_text(json.dumps(content))
                holds = Holds(self.folder, Replays())
                holds.recover()
                self.assertEqual(holds.damaged_files(), {path: {"since": since}})

    def test_the_sweep_of_an_old_refusal_keeps_the_damaged_words(self) -> None:
        holds = Holds(self.folder, Replays())
        refusals = self.folder.with_name(f"{self.folder.name}-refusals")
        self.folder.mkdir(parents=True)
        refusals.mkdir()
        readable, damaged = "1" * 24, "2" * 24
        undone: send_hold.UndoneFile = {"state": "undone", "undone_at": time.time()}
        _ = (self.folder / f"{readable}.json").write_text(json.dumps(undone))
        _ = (self.folder / f"{damaged}.json").write_text("not json")
        for key in (readable, damaged):
            refused = send_hold.released_file(HeldResponse(400, "application/json", b"{}"))
            refused["released_at"] -= 3 * send_hold.result_keep_seconds()
            _ = (refusals / f"{key}.json").write_text(json.dumps(refused))
        with contextlib.redirect_stderr(io.StringIO()):
            holds.expire()
        self.assertEqual(self.held_files(), [f"{damaged}.json"])
        self.assertEqual((self.folder / f"{damaged}.json").read_text(), "not json")
        self.assertEqual([path.name for path in refusals.iterdir()], [f"{damaged}.json"])

    def test_a_stop_waits_for_a_running_replay_and_no_replay_starts_after_it(self) -> None:
        started, finish, calls = threading.Event(), threading.Event(), list[str]()

        def slow(path: str, _headers: Mapping[str, str], _body: bytes) -> HeldResponse:
            calls.append(path)
            started.set()
            _ = finish.wait(5)
            return OK

        holds = Holds(self.folder, slow)
        hold_id = holds.hold("/review", {}, b"words", 0.0)["hold"]
        self.assertTrue(started.wait(5))
        self.assertFalse(holds.stop_if_idle())
        saved = cast(send_hold.PendingFile, json.loads((self.folder / f"{hold_id}.json").read_text()))
        self.assertEqual((saved["state"], saved.get("request_id"), base64.b64decode(saved["body"])),
                         ("applying", hold_id, b"words"))
        self.assertIs(holds.result(hold_id, wait=0), HoldState.PENDING)
        finish.set()
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertTrue(holds.stop_if_idle())
        late = holds.hold("/list", {}, b"later", 0.0)["hold"]
        time.sleep(0.2)
        self.assertEqual(calls, ["/review"])
        replays = Replays()
        after = Holds(self.folder, replays)
        after.recover()
        self.assertEqual(after.result(late, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/list", {}, b"later")])

    def test_stop_when_idle_waits_for_a_running_replay_and_a_later_timer_sends_nothing(self) -> None:
        started, finish, calls = threading.Event(), threading.Event(), list[str]()

        def slow(path: str, _headers: Mapping[str, str], _body: bytes) -> HeldResponse:
            calls.append(path)
            started.set()
            _ = finish.wait(5)
            return OK

        holds = Holds(self.folder, slow)
        _ = holds.hold("/review", {}, b"words", 0.0)
        self.assertTrue(started.wait(5))
        # The later timer ends well after the stop, so a loaded machine cannot fire it first.
        later = holds.hold("/list", {}, b"later", 2.0)["hold"]
        stopped = list[bool]()
        stopper = threading.Thread(target=lambda: stopped.append(holds.stop_when_idle(5)))
        stopper.start()
        stopper.join(0.1)
        self.assertTrue(stopper.is_alive())
        finish.set()
        stopper.join(5)
        self.assertEqual(stopped, [True])
        time.sleep(2.3)
        self.assertEqual(calls, ["/review"])
        self.assertIs(holds.result(later, wait=0), HoldState.PENDING)

    def test_restart_after_sigkill_checks_receipts_before_later_requests(self) -> None:
        child = """
import os, signal, sys
from pathlib import Path
from scripts.review_links import send_hold

folder, step = Path(sys.argv[1]), sys.argv[2]
send_hold.RELEASE_GRACE_SECONDS = 0

def stop():
    os.kill(os.getpid(), signal.SIGKILL)

def replay(path, headers, body):
    if step != "result":
        stop()
    with (folder / "actions").open("ab") as stream:
        stream.write(body.split(b"=")[-1])
    return send_hold.HeldResponse(200, "application/json", b"{}")

def record(request, outcome):
    stop()

holds = send_hold.Holds(folder, replay, record_replay=record)
if step == "stored":
    holds.stop_if_idle()
holds.hold("/queue", {"Content-Type": "text/plain"}, b"row_id=one&move=first", 0, request_id="f"*24)
if step == "stored":
    stop()
holds.result("f"*24, wait=10)
"""
        for step in ("stored", "applying", "partial", "result", "missing", "retry", "stop"):
            with self.subTest(step=step):
                folder = self.folder / step
                process = subprocess.run([sys.executable, "-c", child, str(folder), step], timeout=20, check=False)
                self.assertEqual(process.returncode, -signal.SIGKILL)
                actions = folder / "actions"
                first, second = "f" * 24, "a" * 24
                if step == "retry":
                    self.check_recovery_retries(folder, first)
                    continue
                before = Holds(folder, Replays())
                self.assertTrue(before.stop_if_idle())
                row = b"one" if step == "stored" else b"two"
                _ = before.hold("/queue", {}, b"row_id=" + row + b"&move=second", 0, request_id=second)
                checked: list[str] = []

                def check(path: str, headers: Mapping[str, str], body: bytes, request: str) -> send_hold.Receipt:
                    checked.append(request)
                    self.assertEqual((path, headers["Content-Type"], body), ("/queue", "text/plain", b"row_id=one&move=first"))
                    if step == "missing":
                        raise KeyError("missing field")
                    if step == "partial":
                        return send_hold.Partly("feedback")
                    return send_hold.Done({"saved": True}, 201) if actions.exists() else send_hold.NotDone()

                def replay(path: str, headers: Mapping[str, str], body: bytes) -> HeldResponse:
                    if path == "/go":
                        return OK
                    self.assertEqual(path, "/queue")
                    self.assertEqual(headers[send_hold.REQUEST_HEADER], first if body.endswith(b"first") else second)
                    with actions.open("ab") as stream:
                        _ = stream.write(body.split(b"=")[-1])
                    return OK

                after = Holds(folder, replay, check=check, other_paths=frozenset({"/go"}))
                if step == "stop":
                    self.set_list_stop(admission.StopState.STOPPED)
                after.recover()
                if step == "stop":
                    try:
                        go = after.hold("/go", {}, b"row_id=one&action=go", 0)["hold"]
                        self.assertEqual(after.result(go, wait=3), OK)
                        self.assertIs(after.result(first, wait=0), HoldState.PENDING)
                        self.assertEqual(checked, [])
                    finally:
                        self.set_list_stop(admission.StopState.RELEASED)
                result = after.result(first, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, HeldResponse)
                self.assertEqual(result.status, 201 if step == "result" else 200)
                self.assertEqual(after.result(second, wait=TEST_HANG_GUARD_SECS), OK)
                self.assertEqual(checked, [] if step == "stored" else [first])
                self.assertEqual(actions.read_bytes(), b"firstsecond")

    def check_recovery_retries(self, folder: Path, first: str) -> None:
        delays: list[float] = []
        scheduled = threading.Event()
        sent: list[bytes] = []
        attempts: list[int] = []

        class RetryTimers(Holds):
            @override
            def _start_timer(self, hold_id: str, seconds: float) -> None:
                if hold_id == first and seconds > 0:
                    delays.append(seconds)
                    # The test releases each retry with send_now.
                    super()._start_timer(hold_id, 120)
                    scheduled.set()
                else:
                    super()._start_timer(hold_id, seconds)

        def replay(path: str, headers: Mapping[str, str], body: bytes) -> send_hold.HoldReplayOutcome:
            self.assertEqual(path, "/queue")
            if headers[send_hold.REQUEST_HEADER] == first:
                attempts.append(len(delays))
                if len(delays) < 2:
                    return send_hold.failed("Unavailable")
                if len(delays) < 8:
                    return send_hold.HoldReplayUnconfirmed()
            sent.append(body)
            return OK

        def check(path: str, headers: Mapping[str, str], body: bytes, request: str) -> send_hold.Receipt:
            self.assertEqual((path, headers["Content-Type"], body, request),
                             ("/queue", "text/plain", b"row_id=one&move=first", first))
            if len(delays) == 2:
                raise OSError("Receipt temporarily unavailable")
            return send_hold.NotDone()

        config = self.folder.parent / "config"
        _ = write_config_fixture(config / "review_links.conf", "save.retry_seconds=7\n")
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)}))
        holds = RetryTimers(folder, replay, check=check)
        self.addCleanup(holds.stop_if_idle)
        holds.recover()
        same = holds.hold("/queue", {}, b"row_id=one&move=last", 0)["hold"]
        other = holds.hold("/queue", {}, b"row_id=two&move=next", 0)["hold"]
        recovered = threading.Thread(target=holds.wait_for_recovery, daemon=True)
        recovered.start()
        recovered.join(3)
        self.assertFalse(recovered.is_alive())
        self.assertEqual(holds.result(other, wait=3), OK)
        for retry in range(8):
            with self.subTest(retry=retry):
                self.assertTrue(scheduled.wait(3))
                scheduled.clear()
                self.assertEqual(delays[-1], 7)
                self.assertIs(holds.result(same, wait=0), HoldState.PENDING)
                self.assertTrue(holds.send_now(first))
        self.assertEqual(holds.result(first, wait=3), OK)
        self.assertEqual(holds.result(same, wait=3), OK)
        self.assertEqual(attempts, [0, 1, 3, 4, 5, 6, 7, 8])
        self.assertEqual(sent, [b"row_id=two&move=next", b"row_id=one&move=first", b"row_id=one&move=last"])

    def test_a_save_fails_only_until_the_server_applies_it(self) -> None:
        scheduled = threading.Event()

        class RetryTimers(Holds):
            @override
            def _start_timer(self, hold_id: str, seconds: float) -> None:
                # The test releases each retry with send_now.
                super()._start_timer(hold_id, 120 if seconds else 0)
                if seconds:
                    scheduled.set()

        # The first reply proves no save. After the fourth reply only a delivery waits, so the save stays applied.
        outcomes = iter((HeldResponse(202, "application/json", b'{"outcome":"pending"}'), replace(send_hold.failed("Unavailable"), fault=SaveFault.DISK_FULL), OSError(errno.EROFS, "Read only"),
                         HeldResponse(202, "application/json", b'{"pending":true}'), OSError(errno.ENOSPC, "Disk full"), OK))

        def replay(_path: str, _headers: Mapping[str, str], _body: bytes) -> HeldResponse:
            outcome = next(outcomes)
            if isinstance(outcome, OSError):
                raise outcome
            return outcome

        holds = RetryTimers(self.folder, replay,
                            check=lambda path, headers, body, key: send_hold.NotDone())
        self.addCleanup(holds.stop_if_idle)
        key = holds.hold("/review", {}, b"words", 0)["hold"]
        for fault, applied in ((None, False), (SaveFault.DISK_FULL, False), (SaveFault.WRITE_FAILED, False), (None, True),
                               (SaveFault.DISK_FULL, True)):
            with self.subTest(fault=fault, applied=applied):
                self.assertTrue(scheduled.wait(TEST_HANG_GUARD_SECS))
                scheduled.clear()
                self.assertIs(holds.result(key, wait=0), HoldState.PENDING)
                self.assertIs(holds.fault(key), fault)
                self.assertIs(holds.save_applied(key), applied)
                self.assertTrue(holds.send_now(key))
        self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertIsNone(holds.fault(key))
        self.assertFalse(holds.save_applied(key))

    def test_a_direct_save_is_applied_from_its_reply_until_its_delivery_ends(self) -> None:
        holds = Holds(self.folder, Replays())
        self.addCleanup(holds.stop_if_idle)
        for reply, applied in ((OK, True), (HeldResponse(202, "application/json", b'{"pending":true}'), True),
                               (HeldResponse(202, "application/json", b'{"outcome":"pending"}'), False),
                               (send_hold.failed("Unavailable"), False), (HeldResponse(409, "application/json", b"{}"), False)):
            key = send_hold.new_hold_id()
            with self.subTest(reply=reply), holds.direct("/list", {}, key.encode(), key) as direct:
                assert isinstance(direct, send_hold.DirectSave)
                self.assertFalse(holds.save_applied(key))
                direct.result = reply
                # The handler sent its reply and still delivers the message.
                self.assertIs(holds.result(key, wait=0), HoldState.PENDING)
                self.assertIs(holds.save_applied(key), applied)

    def test_a_restart_retries_the_receipt_check_without_repeating_the_action(self) -> None:
        for error, applied in ((OSError(errno.EIO, "Read failed"), False), (send_hold.MessagePending(), True)):
            with self.subTest(error=type(error).__name__):
                folder = self.folder / type(error).__name__
                replay = Replays()
                holds = Holds(folder, replay)
                self.addCleanup(holds.stop_if_idle)
                check = Mock(side_effect=[error, send_hold.Done({"saved": True})])
                after = Holds(folder, replay, check=check)
                self.addCleanup(after.stop_if_idle)
                # Run each timer only when the test needs its result.
                timers: list[threading.Timer] = []

                def release_now() -> None:
                    timer = timers.pop()
                    timer.function(*timer.args, **timer.kwargs)

                with patch.object(threading.Timer, "start", autospec=True, side_effect=timers.append):
                    key = holds.hold("/review", {}, b"words", 0)["hold"]
                    self.assertTrue(holds.update_approval(key, {**holds.open_saves()[key], "state": "applying", "request_id": key}))
                    self.assertTrue(holds.stop_if_idle())
                    after.recover()
                    release_now()
                    self.assertIs(after.result(key, wait=0), HoldState.PENDING)
                    self.assertEqual(replay.sent, [])
                    self.assertIs(after.save_applied(key), applied)
                    if not applied:
                        self.assertEqual(after.fault(key), "check_failed")
                    self.assertIs(after.fault(key), None if applied else SaveFault.CHECK_FAILED)
                    release_now()
                    self.assertEqual(after.result(key, wait=0), replace(OK, body=b'{"saved": true}'))
                    self.assertIsNone(after.fault(key))
                    self.assertEqual(replay.sent, [])

    def test_a_failed_save_still_fails_after_a_restart(self) -> None:
        holds = Holds(self.folder, Replays())
        self.addCleanup(holds.stop_if_idle)
        key = holds.hold("/review", {}, b"words", 600)["hold"]
        self.assertTrue(holds.update_approval(key, {**holds.open_saves()[key], "failed_since": time.time()}))
        after = Holds(self.folder, Replays())
        self.addCleanup(after.stop_if_idle)
        after.recover()
        self.assertIs(after.fault(key), SaveFault.OTHER)

    def test_each_error_has_one_name(self) -> None:
        wrapped = send_hold.StoreError("The store is full.")
        wrapped.__cause__ = OSError(errno.ENOSPC, "Full")
        for error, name in ((OSError(errno.ENOSPC, "Full"), SaveFault.DISK_FULL), (OSError(errno.EDQUOT, "Quota"), SaveFault.DISK_FULL),
                            (wrapped, SaveFault.DISK_FULL), (OSError(errno.EACCES, "Denied"), SaveFault.WRITE_FAILED),
                            (OSError(errno.EROFS, "Read only"), SaveFault.WRITE_FAILED),
                            (OSError(errno.EIO, "Damaged"), SaveFault.WRITE_FAILED),
                            (send_hold.StoreError("No receipt."), SaveFault.OTHER), (ValueError("Bad"), SaveFault.OTHER),
                            (None, SaveFault.OTHER)):
            with self.subTest(error=error):
                self.assertIs(save_fault.of(error), name)
        for text, name in (("disk_full", SaveFault.DISK_FULL), ("a_later_name", SaveFault.OTHER), (None, SaveFault.OTHER)):
            with self.subTest(text=text):
                self.assertIs(save_fault.read(text), name)

    def test_changed_words_get_a_stable_id_and_confirmation_removes_only_one_result(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        first = "a" * 24
        form = b"id=L42&action=answer&token=private&words="
        _ = holds.hold("/list", {}, form + b"original", 0, request_id=first)
        second = holds.hold("/list", {}, form + b"changed", 0, request_id=first)["hold"]
        self.assertNotEqual(first, second)
        self.assertEqual(holds.result(second, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(holds.hold("/list", {}, form + b"changed", 0, request_id=first)["hold"], second)
        self.assertEqual([body for _, _, body in replays.sent], [form + b"original", form + b"changed"])
        holds.confirm(second)
        self.assertIs(holds.result(second, wait=0), HoldState.CONFIRMED)
        self.assertEqual(holds.result(first, wait=0), OK)
        log = (self.folder.parent / save_log.FILE).read_text()
        self.assertNotRegex(log, "private|original|changed")
        entries = [cast(dict[str, object], json.loads(line)) for line in log.splitlines()]
        self.assertEqual([(row["item"], row["action"], row["state"]) for row in entries if row["request_id"] == second],
                         [("L42", "answer", "stored"), ("L42", "answer", "applied")])

        third = holds.hold("/list", {}, form + b"third", 0, request_id=first)["hold"]
        self.assertEqual(holds.result(third, wait=TEST_HANG_GUARD_SECS), OK)
        holds.confirm(first)
        after = Holds(self.folder, replays)
        after.recover()
        self.assertEqual(after.hold("/list", {}, form + b"third", 0, request_id=first)["hold"], third)
        self.assertEqual(after.result(third, wait=0), OK)
        for body, expected in ((form + b"original", first), (form + b"changed", second)):
            self.assertEqual(after.request_key(first, "/list", body), expected)
            self.assertEqual(after.hold("/list", {}, body, 0, request_id=first)["hold"], expected)
            after.confirm(expected)
            self.assertIs(after.result(expected, wait=0), HoldState.CONFIRMED)
        self.assertEqual(len(replays.sent), 3)
        with patch.object(send_hold, "result_keep_seconds", return_value=-1):
            after.expire()
            self.assertIs(after.result(third, wait=0), HoldState.CONFIRMED)
            after.expire()
        self.assertEqual(self.held_files(), [])

    def test_a_confirmed_refusal_stays_for_another_tab_until_the_sweep(self) -> None:
        refusal = HeldResponse(409, "application/json", b'{"reason":"The item changed."}')
        holds = Holds(self.folder, lambda _path, _headers, _body: refusal)
        hold_id = holds.hold("/list", {}, b"words", 0)["hold"]
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), refusal)
        holds.confirm(hold_id)
        after = Holds(self.folder, Replays())
        after.recover()
        self.assertEqual(after.result(hold_id, wait=0), refusal)
        with patch.object(send_hold, "result_keep_seconds", return_value=-1):
            after.expire()
        self.assertEqual(self.held_files(), [])

    def test_browser_body_identifies_the_review_retry(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        browser = b"row=one&feedback=hello"
        for direct in (False, True):
            with self.subTest(direct=direct):
                key = send_hold.new_hold_id()
                body = browser + b"&failure_attempt=first"
                if direct:
                    with holds.direct("/review", {}, body, key, identity=browser) as action:
                        assert isinstance(action, send_hold.DirectSave)
                        action.result = OK
                else:
                    _ = holds.hold("/review", {}, body, 0, request_id=key, identity=browser)
                self.assertEqual(holds.result(key, wait=TEST_HANG_GUARD_SECS), OK)
                self.assertEqual(holds.request_key(key, "/review", browser), key)
                retry = holds.hold("/review", {}, browser + b"&failure_attempt=second", 0,
                                   request_id=key, identity=browser)
                self.assertEqual(retry["hold"], key)
        self.assertEqual([body for _, _, body in replays.sent], [browser + b"&failure_attempt=first"])

    def test_review_retries_an_incomplete_result(self) -> None:
        for outcome in ("pending", "unknown"):
            with self.subTest(outcome=outcome):
                holds = serve.StudioSendHolds(self.folder, Replays())
                self.addCleanup(holds.stop_if_idle)
                key = send_hold.new_hold_id()
                with holds.direct(review_page.SAVE_FAILURE_PATH, {}, b"row=owner/C1", key) as action:
                    assert isinstance(action, send_hold.DirectSave)
                    reply = json.dumps({"outcome": outcome, "words_saved": False}).encode()
                    action.result = HeldResponse(202, "application/json", reply)
                self.assertIs(holds.result(key, wait=0), HoldState.PENDING)
                self.assertEqual(holds.result(key, wait=15), OK)

    def test_each_setting_waits_only_for_its_own_target(self) -> None:
        holds = serve.StudioSendHolds(self.folder, Replays())
        self.addCleanup(holds.stop_if_idle)
        for path, first, same, other in (
                (settings_page.PAGE_PATH, b"theme=dark", b"theme=light", b"seconds=5"),
                (alerts_page.PAGE_PATH, b"alert=1&switch=on", b"alert=2&switch=off", b"alert=2&duty=builds&recipient=x"),
                (accounts_page.PAGE_PATH, b"key=x&value=1", b"key=x&value=2", b"key=y&value=1"),
                (pause_actions.PATH, b'{"verb":"pause","target":"s00000000001"}', b'{"verb":"resume","target":"s00000000002"}',
                 b"")):
            with self.subTest(path=path):
                with holds.direct(path, {}, first, send_hold.new_hold_id()) as action:
                    assert isinstance(action, send_hold.DirectSave)
                    later = holds.hold(path, {}, same, 0)["hold"]
                    if other:
                        independent = holds.hold(path, {}, other, 0)["hold"]
                        self.assertEqual(holds.result(independent, wait=3), OK)
                    self.assertIs(holds.result(later, wait=0), HoldState.PENDING)
                    action.result = OK
                self.assertEqual(holds.result(later, wait=3), OK)

    def test_linked_review_precedes_go_for_the_same_item(self) -> None:
        replays = Replays()
        holds = serve.StudioSendHolds(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        review = b"row=owner/C1&studio_item=keeper%2FL7"
        with holds.direct(review_page.PAGE_PATH, {}, review, send_hold.new_hold_id()) as action:
            assert isinstance(action, send_hold.DirectSave)
            go = holds.hold(go_ledger.GO_PATH, {}, b"keeper=keeper&id=L7", 0)["hold"]
            other = holds.hold(go_ledger.GO_PATH, {}, b"keeper=keeper&id=L8", 0)["hold"]
            self.assertEqual(holds.result(other, wait=3), OK)
            self.assertIs(holds.result(go, wait=0.1), HoldState.PENDING)
            action.result = OK
        self.assertEqual(holds.result(go, wait=3), OK)
        self.assertEqual([body for _, _, body in replays.sent], [b"keeper=keeper&id=L8", b"keeper=keeper&id=L7"])

    def test_an_approval_keeps_its_place_before_its_first_attempt(self) -> None:
        class ManualTimers(serve.StudioSendHolds):
            @override
            def _start_timer(self, hold_id: str, seconds: float) -> None:
                super()._start_timer(hold_id, 120)

        replays = Replays()
        holds = ManualTimers(self.folder, replays)
        self.addCleanup(holds.stop_if_idle)
        path = studio_page.PAGE_PATH
        approval = b"keeper=keeper&id=L7&action=approve-plan"
        tell = b"keeper=keeper&id=L7&action=tell"
        first = holds.hold(path, {}, approval, 0, immediate=True)["hold"]
        with holds.direct(path, {}, tell, send_hold.new_hold_id()) as later:
            assert isinstance(later, dict)
            second = later["hold"]
        self.assertTrue(holds.send_now(first))
        self.assertEqual(holds.result(first, wait=3), OK)
        self.assertTrue(holds.send_now(second))
        self.assertEqual(holds.result(second, wait=3), OK)
        self.assertEqual([body for _, _, body in replays.sent], [approval, tell])

    def test_image_actions_keep_order_and_log_a_refusal(self) -> None:
        replays = Replays()
        holds = Holds(self.folder, replays)
        first, second = send_hold.new_hold_id(), send_hold.new_hold_id()
        body = b"image=abc123def456&action="
        with holds.direct("/images", {}, body + b"feedback", first) as action:
            assert isinstance(action, send_hold.DirectSave)
            with holds.direct("/images", {}, body + b"delete", second) as later:
                self.assertNotIsInstance(later, send_hold.DirectSave)
            self.assertEqual(holds.active_bodies("/images"), (body + b"feedback", body + b"delete"))
            action.result = HeldResponse(409, "text/plain", b"Changed")
            self.assertEqual(holds.active_bodies("/images"), (body + b"delete",))
        self.assertEqual(holds.result(second, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/images", {}, body + b"delete")])
        log = (self.folder.parent / save_log.FILE).read_text()
        rows = [cast(dict[str, object], json.loads(line)) for line in log.splitlines()]
        self.assertEqual([(row["item"], row["state"]) for row in rows if row["request_id"] == first],
                         [("abc123def456", "stored"), ("abc123def456", "refused")])

    def test_a_refusal_that_completes_after_the_log_read_is_not_the_last_send(self) -> None:
        body = b"image=abc123def456&action="
        read_log = save_log.sends
        for status, kept in ((200, False), (409, False), (409, True)):
            with self.subTest(status=status, kept=kept):
                holds = Holds(self.folder / f"{status}-{kept}" / send_hold.HOLD_FOLDER, Replays())
                self.addCleanup(holds.stop_if_idle)
                with holds.direct("/images", {}, body + b"feedback", send_hold.new_hold_id()) as first:
                    assert isinstance(first, send_hold.DirectSave)
                    first.result = OK
                second = send_hold.new_hold_id()
                save = holds.direct("/images", {}, body + b"delete", second)
                entered = save.__enter__()
                assert isinstance(entered, send_hold.DirectSave)
                action: send_hold.DirectSave = entered

                def read_then_complete(folder: Path, items: frozenset[str]) -> list[str]:
                    requests = read_log(folder, items)
                    if action.result is HoldState.PENDING:
                        action.result = HeldResponse(status, "text/plain", b"", kept=kept)
                        _ = save.__exit__(None, None, None)
                    return requests

                with patch.object(save_log, "sends", read_then_complete):
                    last = holds.last_other_send("/images", body + b"feedback", frozenset())
                # A kept save is not applied, but its words are saved.
                self.assertEqual(last, second if status == 200 or kept else "")
                self.assertEqual(holds.last_other_send("/images", body + b"feedback", frozenset()), last)

    def test_the_last_send_uses_the_release_before_the_log_records_it(self) -> None:
        body = b"image=abc123def456&action="
        record = save_log.record
        for mode in ("timer", "direct", "undo"):
            cases = [(200, False), (409, False), (409, True)]
            if mode == "direct":
                cases.append((503, False))
            elif mode == "undo":
                cases = [(200, False)]
            for status, kept in cases:
                with self.subTest(mode=mode, status=status, kept=kept):
                    folder = self.folder / f"{mode}-{status}-{kept}" / send_hold.HOLD_FOLDER
                    outcome = HeldResponse(status, "text/plain", b"", kept=kept)
                    holds = Holds(folder, lambda path, headers, data: outcome)
                    self.addCleanup(holds.stop_if_idle)
                    request = send_hold.new_hold_id()
                    observed: list[str] = []

                    def before_record(parent: Path, key: str, target: save_log.Target, state: save_log.State,
                                      due: float, *, reply: Mapping[str, object] | None = None) -> None:
                        if state != "stored":
                            observed.append(holds.last_other_send("/images", body + b"feedback", frozenset()))
                        record(parent, key, target, state, due, reply=reply)

                    with patch.object(save_log, "record", before_record):
                        if mode == "direct":
                            with holds.direct("/images", {}, body + b"delete", request) as action:
                                assert isinstance(action, send_hold.DirectSave)
                                if status == 503:
                                    action.repeats_failure = False
                                action.result = outcome
                        else:
                            with patch.object(threading.Timer, "start"):
                                seconds = 60 if mode == "undo" else 0
                                _ = holds.hold("/images", {}, body + b"delete", seconds, request_id=request)
                            if mode == "undo":
                                self.assertIs(holds.undo(request), UndoResult.UNDONE)
                                self.assertEqual(observed, [""])
                                continue
                            holds._release_admitted(request)  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(observed, [request if status == 200 or kept else ""])
                    if kept:
                        # Older files have no kept flag. The log still records the saved words.
                        path = folder / f"{request}.json"
                        saved = cast(send_hold.ReleasedFile, json.loads(path.read_text()))
                        _ = saved.pop("kept", None)
                        _ = path.write_text(json.dumps(saved))
                        self.assertEqual(holds.last_other_send("/images", body + b"feedback", frozenset()), request)

    def test_a_read_error_keeps_the_original_request_for_retry(self) -> None:
        before = Holds(self.folder, Replays())
        self.assertTrue(before.stop_if_idle())
        key = before.hold("/review", {}, b"original", 0)["hold"]
        path = self.folder / f"{key}.json"
        original = path.read_bytes()
        replays = Replays()
        after = Holds(self.folder, replays)
        read = Path.read_text

        def interrupted(file: Path, **options: str) -> str:
            if file == path:
                raise OSError("Read interrupted.")
            return read(file, **options)

        with patch.object(Path, "read_text", interrupted), contextlib.redirect_stderr(io.StringIO()):
            after.recover()
            # A temporary read fault is not a damaged file.
            self.assertEqual(after.damaged_files(), {})
            with self.assertRaises(send_hold.StoreError):
                _ = after.request_key(key, "/review", b"changed")
            with self.assertRaises(send_hold.StoreError):
                _ = after.hold("/review", {}, b"changed", 0, request_id=key)
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(after.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/review", {}, b"original")])

    def test_incomplete_requests_do_not_stop_recovery(self) -> None:
        before = Holds(self.folder, Replays())
        self.assertTrue(before.stop_if_idle())
        key = before.hold("/review", {}, b"valid", 0, request_id="f" * 24)["hold"]
        incomplete: dict[Path, str] = {}
        for index, state in enumerate(("pending", "applying")):
            path = self.folder / f"{index:024x}.json"
            incomplete[path] = json.dumps({"state": state, "body": "d29yZHM="})
            _ = path.write_text(incomplete[path])
        errors = io.StringIO()
        after = Holds(self.folder, Replays())
        with contextlib.redirect_stderr(errors):
            after.recover()
        self.assertEqual(after.result(key, wait=TEST_HANG_GUARD_SECS), OK)
        for path, content in incomplete.items():
            self.assertIn(path.name, errors.getvalue())
            self.assertEqual(path.read_text(), content)

    def test_admission_error_retries_recovery_and_the_list_drain(self) -> None:
        class InterruptedServer(Holds):
            @override
            def _start_timer(self, hold_id: str, seconds: float) -> None:
                # Only the next server can retry this interrupted action.
                super()._start_timer(hold_id, max(60, seconds))

        config = self.folder.parent / "config"
        _ = write_config_fixture(config / "review_links.conf", "save.retry_seconds=1\n")
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)}))
        self.set_list_stop(admission.StopState.RELEASED)
        for drain in (False, True):
            with self.subTest(drain=drain):
                folder = self.folder / str(drain)
                first = send_hold.new_hold_id()
                before = InterruptedServer(folder, Replays())
                with before.direct("/review", {}, b"id=one", first):
                    pass
                self.assertTrue(before.stop_if_idle())
                replays = Replays()
                after = Holds(folder, replays, check=lambda path, headers, body, key: send_hold.NotDone())
                calls = iter([True, OSError("Stop record unavailable.")] if drain else [OSError("Stop record unavailable.")])

                def stopped() -> bool:
                    result = next(calls, False)
                    if isinstance(result, OSError):
                        raise result
                    return result

                with patch.object(admission, "is_stopped", stopped), contextlib.redirect_stderr(io.StringIO()):
                    after.recover()
                    other = after.hold("/review", {}, b"id=two", 0)["hold"]
                    self.assertEqual(after.result(other, wait=TEST_HANG_GUARD_SECS), OK)
                    self.assertEqual(after.result(first, wait=TEST_HANG_GUARD_SECS), OK)
                self.assertCountEqual([body for _, _, body in replays.sent], [b"id=one", b"id=two"])

    def test_a_legacy_guard_stays_readable_without_replay(self) -> None:
        holds = Holds(self.folder, Replays())
        hold_id = holds.hold("/review", {}, b"words", 60)["hold"]
        _ = holds.undo(hold_id)
        released = send_hold.released_file(send_hold.failed("The send may have left. Check before you send again."))
        _ = (self.folder / f"{hold_id}.json").write_text(json.dumps(released), encoding="utf-8")
        replays = Replays()
        after = Holds(self.folder, replays)
        after.recover()
        result = after.result(hold_id, wait=0)
        assert isinstance(result, HeldResponse)
        self.assertEqual(result.status, 503)
        self.assertEqual(replays.sent, [])

    def test_a_bad_hold_file_is_skipped_and_the_folder_is_private(self) -> None:
        holds = Holds(self.folder, Replays())
        hold_id = holds.hold("/review", {}, b"words", 60)["hold"]
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.folder / f"{hold_id}.json").stat().st_mode & 0o777, 0o600)
        _ = (self.folder / f"{'1' * 24}.json").write_text("not json", encoding="utf-8")
        _ = (self.folder / f"{'2' * 24}.json").write_text('{"state": "other"}', encoding="utf-8")
        stale = self.folder / f".{hold_id}.json.1.x.tmp"
        _ = stale.write_text("cut write", encoding="utf-8")
        os.utime(stale, (0, 0))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            Holds(self.folder, Replays()).recover()
            holds.expire()
        self.assertIn("unknown state", stderr.getvalue())
        # A bad hold can keep the only copy of the words. The sweep deletes only the old file that is not a hold.
        self.assertEqual(self.held_files(), sorted(f"{key}.json" for key in ("1" * 24, "2" * 24, hold_id)))
        self.assertFalse(stale.exists())
        self.assertIs(holds.result("1" * 24, wait=0), HoldState.MISSING)

    def test_a_failed_replay_gives_a_503_result(self) -> None:
        def refused(_path: str, _headers: Mapping[str, str], _body: bytes) -> HeldResponse:
            raise ConnectionRefusedError("refused")

        holds = Holds(self.folder, refused)
        result = holds.result(holds.hold("/review", {}, b"words", 0.0)["hold"], wait=TEST_HANG_GUARD_SECS)
        assert isinstance(result, HeldResponse)
        self.assertEqual(result.status, 503)
        self.assertIn(b"The held send failed", result.body)

    def test_a_disconnected_list_replay_stays_active_until_its_handler_exits(self) -> None:
        started, disconnected, finish = threading.Event(), threading.Event(), threading.Event()
        bodies: list[bytes] = []
        handlers: list[threading.Thread] = []

        class ListHolds(Holds):
            @override
            def _release(self, hold_id: str) -> None:
                try:
                    super()._release(hold_id)
                finally:
                    disconnected.set()

        def replay(path: str, headers: Mapping[str, str], body: bytes) -> send_hold.HoldReplayOutcome:
            def write() -> None:
                with holds.list_commit_handler(body.decode(), path, headers[send_hold.LIST_COMMIT_HEADER]) as accepted:
                    if accepted is not None:
                        bodies.append(accepted)
                    started.set()
                    _ = finish.wait(5)

            handler = threading.Thread(target=write)
            handlers.append(handler)
            handler.start()
            self.assertTrue(started.wait(5))
            raise ConnectionResetError("Replay connection closed.")

        holds = ListHolds(self.folder, replay)
        hold_id = holds.hold("/list", {}, b"sequence unlink", 60, accepted_list=True)["hold"]
        try:
            self.assertTrue(holds.send_now(hold_id))
            self.assertTrue(disconnected.wait(5))
            self.assertEqual(bodies, [b"sequence unlink"])
            self.assertEqual(holds.active_bodies("/list"), (b"sequence unlink",))
            self.assertIs(holds.result(hold_id, wait=0), HoldState.PENDING)
            self.assertFalse(holds.stop_if_idle())
        finally:
            finish.set()
            for handler in handlers:
                handler.join(5)
        self.assertEqual(holds.active_bodies("/list"), ())
        self.assertEqual(holds.result(hold_id, wait=0), send_hold.failed("The held send failed: Replay connection closed."))

    def test_a_tracked_replay_result_waits_until_its_handler_exits(self) -> None:
        # List 2628: a page read after the result found the card still hidden by the exiting handler.
        answered, finish = threading.Event(), threading.Event()
        handlers: list[threading.Thread] = []
        accepted: list[bool] = []

        def replay(path: str, headers: Mapping[str, str], _body: bytes) -> HeldResponse:
            def handle() -> None:
                with holds.replay_handler(headers[send_hold.REPLAY_PROOF_HEADER]) as claimed:
                    accepted.append(claimed)
                    answered.set()
                    # The handler has answered and exits only when the fixture lets it.
                    _ = finish.wait(5)

            handler = threading.Thread(target=handle)
            handlers.append(handler)
            handler.start()
            self.assertTrue(answered.wait(5), path)
            return OK

        holds = Holds(self.folder, replay, tracked_paths=frozenset(("/images",)))
        hold_id = holds.hold("/images", {}, b"approved", 60)["hold"]
        try:
            self.assertTrue(holds.send_now(hold_id))
            self.assertTrue(answered.wait(5))
            self.assertIs(holds.result(hold_id, wait=0.2), HoldState.PENDING)
            self.assertEqual(holds.active_bodies("/images"), (b"approved",))
        finally:
            finish.set()
        self.assertEqual(holds.result(hold_id, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(holds.active_bodies("/images"), ())
        self.assertEqual(accepted, [True])
        for handler in handlers:
            handler.join(5)

    def test_a_restart_sends_each_held_send_and_deletes_old_results(self) -> None:
        before = Holds(self.folder, Replays())
        waiting = before.hold("/review", {}, b"words", 60)["hold"]
        _ = before.undo(waiting)
        pending: send_hold.PendingFile = {"state": "pending", "path": "/review", "headers": {}, "body": "d29yZHM=",
                                          "due": time.time()}
        _ = (self.folder / f"{waiting}.json").write_text(json.dumps(pending), encoding="utf-8")
        old = "0" * 24
        released: send_hold.ReleasedFile = {
            "state": "released", "status": 200, "content_type": "text/plain", "body": "",
            "released_at": time.time() - send_hold.result_keep_seconds() - 1}
        _ = (self.folder / f"{old}.json").write_text(json.dumps(released), encoding="utf-8")
        _ = (self.folder / "not-a-hold.json").write_text("{}", encoding="utf-8")

        replays = Replays()
        after = Holds(self.folder, replays)
        after.recover()
        self.assertEqual(after.result(waiting, wait=TEST_HANG_GUARD_SECS), OK)
        self.assertEqual(replays.sent, [("/review", {}, b"words")])
        self.assertEqual(self.held_files(), [f"{old}.json", f"{waiting}.json", "not-a-hold.json"])
        self.assertIs(after.result(old, wait=0), HoldState.CONFIRMED)

    def test_a_list_stop_releases_sends_in_due_order_even_after_a_failure(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.set_list_stop(admission.StopState.STOPPED)
                folder = self.folder / str(restart)
                started, finish = threading.Event(), threading.Event()
                sent: list[bytes] = []

                def replay(_path: str, _headers: Mapping[str, str], body: bytes) -> HeldResponse:
                    sent.append(body)
                    if body == b"first":
                        started.set()
                        _ = finish.wait(5)
                        raise ConnectionError("The first send failed.")
                    return OK

                holds = Holds(folder, replay)
                first = holds.hold("/review", {}, b"first", 0, request_id="f" * 24)["hold"]
                second = holds.hold("/review", {}, b"second", 0, request_id="a" * 24)["hold"]
                self.assertIs(holds.result(second, wait=0.4), HoldState.PENDING)
                if restart:
                    self.assertTrue(holds.stop_if_idle())
                    holds = Holds(folder, replay)
                    holds.recover()
                    self.assertIs(holds.result(first, wait=0.4), HoldState.PENDING)
                self.set_list_stop(admission.StopState.RELEASED)
                try:
                    self.assertTrue(started.wait(5))
                    independent = holds.hold("/review", {}, b"new", 0)["hold"]
                    self.assertEqual(holds.result(independent, wait=2), OK)
                    self.assertIs(holds.result(second, wait=0.5), HoldState.PENDING)
                finally:
                    finish.set()
                self.assertEqual(holds.result(second, wait=TEST_HANG_GUARD_SECS), OK)
                self.assertEqual(sent, [b"first", b"new", b"second"])

    def test_a_list_stop_keeps_each_hold_until_the_release_and_a_restart_sends_it_one_time(self) -> None:
        self.set_list_stop(admission.StopState.STOPPED)
        before = Replays()
        holds = Holds(self.folder, before)
        sent = holds.hold("/review", {}, b"words", 0, token_checked=True)["hold"]
        undone = holds.hold("/review", {}, b"other words", 0)["hold"]
        self.assertIs(holds.result(sent, wait=0.5), HoldState.PENDING)
        self.assertIs(holds.undo(undone), UndoResult.UNDONE)
        self.assertTrue(holds.stop_when_idle(5))
        self.assertEqual(before.sent, [])

        after = Holds(self.folder, Replays())
        checked: list[bool] = []

        def replay(path: str, headers: Mapping[str, str], body: bytes) -> HeldResponse:
            proof = headers[send_hold.REPLAY_PROOF_HEADER]
            checked.extend((after.has_checked_token(proof), after.has_checked_token(f"{sent}.wrong")))
            self.assertEqual((path, body), ("/review", b"words"))
            return HeldResponse(303, "text/plain", b"", "/review?saved=1")

        with patch.object(after, "_replay", replay):
            after.recover()
            self.assertIs(after.result(sent, wait=0.5), HoldState.PENDING)
            self.set_list_stop(admission.StopState.RELEASED)
            self.assertEqual(after.result(sent, wait=TEST_HANG_GUARD_SECS), HeldResponse(303, "text/plain", b"", "/review?saved=1"))
        self.assertEqual(checked, [True, False])
        self.assertIs(after.result(undone, wait=0), HoldState.UNDONE)


HELD_SEND_PROBE = r"""<script>
(async () => {
 const failures = [], calls = [], hold = 'a'.repeat(24), late = 'b'.repeat(24), flaky = 'c'.repeat(24);
 const modal = 'd'.repeat(24), closing = 'e'.repeat(24), broken = 'f'.repeat(24);
 const lateFailure = '1'.repeat(24), deliveryFailure = '2'.repeat(24);
 let releaseResult, readingResult;
 const read = new Promise(resolve => { readingResult = resolve; });
 const result = new Promise(resolve => { releaseResult = resolve; });
 const host = window.top.document;
 const check = (ok, label) => { if (!ok) failures.push(label); };
 const wait = ms => new Promise(done => setTimeout(done, ms));
 const realFetch = window.fetch.bind(window);
 const retries = [];
 window.fetch = async (url, init = {}) => {
  url = String(url);
  calls.push([init.method || 'GET', url, new Headers(init.headers).get('X-Undo-Hold')]);
  if (url.endsWith('/confirm')) return Response.json({});
  if (url === '/send') return new Response(JSON.stringify({hold, seconds: 1.2}), {status: 202, headers: {'X-Send-Hold': 'held'}});
  if (url === '/late') return new Response(JSON.stringify({hold: late, seconds: 5}), {status: 202, headers: {'X-Send-Hold': 'held'}});
  if (url === '/flaky') return new Response(JSON.stringify({hold: flaky, seconds: .2}), {status: 202, headers: {'X-Send-Hold': 'held'}});
  for (const [path, id] of [['/modal', modal], ['/closing', closing], ['/broken', broken],
                           ['/late-failure', lateFailure], ['/delivery-failure', deliveryFailure]])
   if (url === path) return new Response(JSON.stringify({hold: id, seconds: 30}), {status: 202, headers: {'X-Send-Hold': 'held'}});
  if (url === '/send-hold/' + broken + '/undo') throw new TypeError('offline');
  if ([late, lateFailure].some(id => url === '/send-hold/' + id + '/undo'))
   return new Response('{"outcome":"already sent"}', {status: 409});
  if (url === '/send-hold/' + lateFailure) {
   readingResult();
   return result;
  }
  if (url === '/send-hold/' + deliveryFailure)
   return Response.json({saved:true,send_failure:'Delivery failed: The owner is offline.'},{headers:{'X-Send-Hold-Outcome':'result'}});
  if (url === '/send-hold/' + flaky && calls.filter(([, called]) => called === url).length < 2) throw new TypeError('restart');
  if (url === '/plain') return new Response('{"plain":true}', {status: 200});
  if (url === '/retry') {
   const id=new Headers(init.headers).get('X-Undo-Request');
   retries.push(id);
   if(retries.length<=2) throw new TypeError('The hold response was lost.');
   return Response.json({hold:id,seconds:2},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  if (url === '/no-time') return Response.json({hold:'3'.repeat(24),seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
  if (url.endsWith('/undo')) return new Response('{"outcome":"undone"}', {status: 200});
  if (url.startsWith('/send-hold/')) {
   const first = calls.filter(([, called]) => called === url).length < 2;
   return first ? new Response('{}', {status: 202, headers: {'X-Send-Hold': 'pending'}})
                : Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}});
  }
  return realFetch(url, init);
 };
 const card = document.createElement('article');
 card.textContent = 'Keep my words.';
 document.body.append(card);
 const held = holdCard(card);
 let release;
 const reply = new Promise(resolve => { release = resolve; });
 const sendFetch = window.fetch;
 window.fetch = (url, init) => String(url).endsWith('/undo') ? reply.then(() => sendFetch(url, init)) : sendFetch(url, init);
 const undone = held.post('/send', {method: 'POST', body: 'words'});
 await wait(100);
 const toast = host.querySelector('[data-send-undo]');
 check(toast?.querySelector('span')?.textContent === 'Sending.' && toast.querySelector('button')?.textContent === 'Undo',
       'An unknown receiver shows Sending and Undo in the top page.');
 check(calls[0]?.[2] === '1', 'The send carries the hold header.');
 check(card.hasAttribute('data-send-held'), 'The hold hides the card.');
 toast?.querySelector('button')?.click();
 check(toast.textContent==='Sending.', 'Undo keeps the original text until the reply.');
 check(!toast.querySelector('button') && !card.hasAttribute('data-send-held') && card.textContent === 'Keep my words.',
       'Undo returns the card and its words before the reply.');
 release();
 window.fetch = sendFetch;
 try {
  await undone;
  check(false, 'Undo rejects the send.');
 } catch (error) {
  check(error instanceof SendUndone && error.message === 'Undone. Edit and send again.', 'Undo gives SendUndone.');
 }
 check(calls.some(([method, url]) => method === 'POST' && url === '/send-hold/' + hold + '/undo'), 'Undo posts the undo.');
 check(!host.querySelector('[data-send-undo-stack]'), 'The toast goes after Undo.');
 const started = performance.now();
 const sent = heldFetch('/send', {method: 'POST', body: 'words'});
 await wait(300);
 const opacity = () => Number(getComputedStyle(host.querySelector('[data-send-undo]')).opacity);
 check(opacity() > .95, 'The toast stays clear for the first half of the time.');
 await wait(700);
 check(opacity() < .6, 'The toast fades in the second half of the time.');
 const response = await sent;
 check(response.status === 200 && (await response.json()).saved === true, 'The send gives the real response.');
 check(performance.now() - started >= 1100, 'The send waits for the Undo time.');
 check(!host.querySelector('[data-send-undo]'), 'The toast goes after the send.');
 const plain = await heldFetch('/plain', {method: 'POST', body: 'words'});
 check((await plain.json()).plain === true, 'A send that the server does not hold returns at once.');
 const lateSend = heldFetch('/late', {method: 'POST', body: 'words'}, 'the owner');
 await wait(100);
 host.querySelector('[data-send-undo] button')?.click();
 check((await lateSend).status === 200, 'A late Undo gives the real response.');
 check(host.querySelector('[data-send-undo]')?.textContent === 'Too late to undo. Sent to the owner.',
       'A late Undo still names the receiver.');
 const flakyStarted = performance.now();
 check((await heldFetch('/flaky', {method: 'POST', body: 'words'})).status === 200, 'A lost result read is read again.');
 check(performance.now() - flakyStarted >= 1000, 'The read waits before it tries again.');
 const newestToast = () => [...host.querySelectorAll('[data-send-undo]')].at(-1);
 const failedLate = heldFetch('/late-failure', {method: 'POST', body: 'words'}, 'the owner');
 await wait(100);
 newestToast().querySelector('button').click();
 await read;
 check(newestToast().textContent === 'Too late to undo. Checking the result…',
       'A late Undo waits for the send result.');
 releaseResult(Response.json({send_failure:'Delivery failed.'},{headers:{'X-Send-Hold-Outcome':'result'}}));
 check((await failedLate).ok && newestToast().textContent === 'Too late to undo. Delivery failed.',
       'A late Undo reports the delivery failure after a confirmed save.');
 const failedDelivery = heldFetch('/delivery-failure', {method: 'POST', body: 'words'}, 'the owner');
 await wait(100);
 const deliveryToast = newestToast();
 deliveryToast.getAnimations()[0].finish();
 const failedResponse = await failedDelivery;
 check(failedResponse.ok && (await failedResponse.json()).saved, 'A failed delivery keeps the save.');
 check(deliveryToast.textContent === 'Delivery failed: The owner is offline.' &&
       getComputedStyle(deliveryToast).opacity === '1', 'Normal release shows the delivery failure.');
 const stack = () => host.querySelector('[data-send-undo-stack]');
 const dialog = host.createElement('dialog');
 host.body.append(dialog);
 const inDialog = heldFetch('/modal', {method: 'POST', body: 'words'}, null);
 await wait(100);
 const dialogToast = newestToast();
 check(dialogToast.querySelector('span').textContent === 'Sending.', 'An action waits for confirmation.');
 check(stack()?.parentElement === host.body, 'The toast starts in the page body.');
 dialog.showModal();
 await wait(50);
 check(stack()?.parentElement === dialog && dialog.contains(dialogToast), 'The toast moves into a modal dialog that opens.');
 dialog.close();
 await wait(50);
 check(stack()?.parentElement === host.body, 'The toast moves back to the body when the dialog closes.');
 dialog.remove();
 dialogToast?.querySelector('button')?.click();
 await inDialog.then(() => check(false, 'Undo in the dialog rejects the send.'),
                     error => check(error instanceof SendUndone, 'Undo in the dialog gives SendUndone.'));
 const closingSend = heldFetch('/closing', {method: 'POST', body: 'words'});
 await wait(100);
 const closingToast = newestToast();
 window.top.dispatchEvent(new window.top.PageTransitionEvent('pagehide'));
 check(calls.some(([method, url]) => method === 'POST' && url === '/send-hold/' + closing + '/send'),
       'A pagehide on the top window posts the send.');
 check(closingToast && !closingToast.isConnected, 'A pagehide on the top window removes the toast.');
 check((await closingSend).status === 200, 'A send that left on pagehide reads its result.');
 let finishBroken;
 const brokenResult = new Promise(resolve => { finishBroken = resolve; });
 window.fetch = (url, init) => url === '/send-hold/' + broken ? brokenResult : sendFetch(url, init);
 const brokenSend = held.post('/broken', {method: 'POST', body: 'words'});
 await wait(100);
 const brokenToast = newestToast();
 brokenToast?.querySelector('button')?.click();
 const failedText = 'Undo failed. The send can still leave.';
 for (let step = 0; step < 100 && brokenToast?.textContent !== failedText; step++) await wait(50);
 check(calls.filter(([, url]) => url === '/send-hold/' + broken + '/undo').length === 2, 'Undo tries two times.');
 check(card.hasAttribute('data-send-held') && card.textContent === 'Keep my words.',
       'Failed Undo hides the card again and keeps its words.');
 finishBroken(Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}}));
 window.fetch = sendFetch;
 check(brokenToast?.textContent === failedText,
       'An Undo whose two posts fail says the send can still leave.');
 check((await brokenSend).status === 200, 'A failed Undo leaves the send to continue.');
 const retried=heldFetch('/retry',{method:'POST',body:'words'});
 const deadline=performance.now()+8000;
 while(retries.length<3 && performance.now()<deadline) await wait(50);
 await wait(100);
 const retryToast=newestToast();
 check(retryToast?.getAnimations()[0]?.effect.getTiming().duration===2000,'A retry uses the time from the server.');
 retryToast?.querySelector('button')?.click();
 await retried.then(()=>check(false,'Undo stops the retry.'),error=>check(error instanceof SendUndone,'The retry can be undone.'));
 check(retries.length===3 && /^[0-9a-f]{24}$/.test(retries[0]) && new Set(retries).size===1,
       'Each retry uses the same request ID.');
 const oldToasts=new Set(host.querySelectorAll('[data-send-undo]'));
 check((await heldFetch('/no-time',{method:'POST',body:'words'})).ok &&
       [...host.querySelectorAll('[data-send-undo]')].every(toast=>oldToasts.has(toast)),
       'A hold with no time gives the result without an Undo toast.');
 await realFetch('/results', {method: 'POST', body: JSON.stringify(failures)});
})().catch(error => fetch('/results', {method: 'POST', body: JSON.stringify([String(error)])}));
</script>"""


UNDO_CORNER_PROBE = r"""<script>
(async () => {
 const host = window.top.document;
 const view = host.defaultView;
 const failures = [];
 const realFetch = window.fetch.bind(window);
 window.fetch = async url => String(url).endsWith('/undo')
  ? Response.json({outcome:'undone'})
  : Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
 const stack = () => host.querySelector('[data-send-undo-stack]');
 const waitFor = ready => new Promise((resolve,reject) => {
  const deadline = setTimeout(() => {
   observer.disconnect();
   reject(new Error('The Undo stack did not change.'));
  }, 5000);
  const observer = new MutationObserver(() => {
   if (ready()) {
    observer.disconnect();
    clearTimeout(deadline);
    resolve();
   }
  });
  observer.observe(host.body, {subtree:true,childList:true});
 });
 const checkCorner = parent => {
  const label = parent === host.body ? 'page' : 'modal';
  const gutter = __GUTTER__;
  if (stack().parentElement !== parent) failures.push('The toast stack is outside the ' + label + '.');
  const toasts = [...stack().children];
  const short = toasts.find(toast => toast.querySelector('span')?.textContent === 'Sending.');
  const shortWidth = short?.offsetWidth || 0;
  if (!shortWidth || toasts.some(toast => toast !== short && toast.offsetWidth <= shortWidth))
   failures.push('The ' + label + ' stack must show a short and a long toast.');
  const bounds = stack().getBoundingClientRect();
  if (bounds.top < 23)
   failures.push('The ' + label + ' stack must leave a 24 px top inset.');
  if (Math.abs(view.innerWidth - bounds.right - gutter) > 1 || bounds.left < gutter - 1)
   failures.push('The ' + label + ' stack must fit inside the side gutters.');
  const contentRight = bounds.left + stack().clientWidth;
  for (const toast of toasts) {
   const box = toast.getBoundingClientRect();
   if (Math.abs(contentRight - box.right) > 1 || box.left < bounds.left - 1)
    failures.push('The ' + label + ' toast must align with the right edge of the stack content.');
  }
  if (Math.abs(view.innerHeight - bounds.bottom - 24) > 1)
   failures.push('The ' + label + ' stack must sit 24 px above the bottom.');
  if (__SHORT__) {
   stack().scrollTop = stack().scrollHeight;
   if (stack().scrollTop <= 0 || Math.abs(toasts.at(-1).getBoundingClientRect().bottom - bounds.bottom) > 1)
    failures.push('The ' + label + ' stack must scroll to the last toast.');
   stack().scrollTop = 0;
  }
 };
 try {
  const longReceivers = Array(__SHORT__ ? 5 : 1).fill('Name'.repeat(160));
  const send = receiver => heldFetch('/send', {method:'POST',holdRequestId:heldFetch.newId()}, receiver).catch(error => error);
  const longShown = waitFor(() => stack()?.children.length === longReceivers.length);
  const sends = longReceivers.map(send);
  await longShown;
  const allShown = waitFor(() => stack()?.children.length === sends.length);
  sends.push(send(null));
  await allShown;
  checkCorner(host.body);
  const dialog = host.createElement('dialog');
  host.body.append(dialog);
  const moved = waitFor(() => stack().parentElement === dialog);
  dialog.showModal();
  await moved;
  checkCorner(dialog);
  for (const button of host.querySelectorAll('[data-send-undo] button')) button.click();
  await Promise.all(sends);
 } catch (error) {
  failures.push(String(error));
 }
 await realFetch('/results', {method:'POST',body:JSON.stringify(failures)});
})();
</script>"""


class ResultWaitTests(unittest.TestCase):
    def test_a_result_read_answers_pending_before_the_page_limit_ends(self) -> None:
        self.assertEqual(send_hold.result_wait(15), 7.5)
        self.assertEqual(send_hold.result_wait(120), send_hold.RESULT_WAIT_SECONDS)


class HeldSendScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_the_undo_toast_uses_the_bottom_right_corner(self) -> None:
        script = f"<script>{page_frame.HELD_SEND_SCRIPT}</script>"
        for width, height, gutter in ((1400, 740, 24), (390, 740, 16), (360, 400, 16)):
            with self.subTest(width=width, height=height):
                probe = UNDO_CORNER_PROBE.replace("__GUTTER__", str(gutter)).replace("__SHORT__", json.dumps(height == 400))
                page = f"<!doctype html><html><head></head><body>{script}{probe}</body></html>"
                self.assertEqual(firefox_probe_results(page.encode(), window_size=(width, height)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_the_undo_toast_fades_and_undo_stops_the_send(self) -> None:
        # The card scripts and the New item dialog can both load the script on one page.
        script = f"<script>{page_frame.CARD_SUBMIT_SCRIPT}</script>"
        page = f"<!doctype html><html><head></head><body>{script}{script}{HELD_SEND_PROBE}</body></html>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_hold_retry_continues_after_the_old_deadline(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window),started=Date.now(),posts=[];
 let now=started,reads=0;
 Date.now=()=>now;
 window.fetch=async(url,options={})=>{
  if(url.endsWith('/confirm')) return Response.json({});
  if(options.method==='POST'){
   const id=new Headers(options.headers).get('X-Undo-Request');
   posts.push([url,id]);
   now+=720_000;
   if(posts.length===1) throw new TypeError('The response was lost.');
   return Response.json({hold:id,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  if(++reads===1) return Response.json({reason:'Offline'},{status:404});
  return Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}});
 };
 const result=await heldFetch('/no-answer',{method:'POST',body:'words'});
 if(!(await result.json()).saved || reads!==2) failures.push('Only a marked result ends the read.');
 if(posts.length!==2 || !posts[0][1] || posts[0][1]!==posts[1][1])
  failures.push('A retry after the old deadline must use the same request ID.');
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        page = f"<!doctype html><html><body><script>{page_frame.HELD_SEND_SCRIPT}</script>{probe}</body></html>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_the_held_post_keeps_alive_only_when_its_body_fits(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window),sent=[];
 window.fetch=async(url,options)=>{
  if(url.endsWith('/confirm')) return Response.json({});
  sent.push([url,new TextEncoder().encode(String(options.body)).length,options.keepalive]);
  return Response.json({saved:true});
 };
 for(const [url,body] of [
  ['/form',new URLSearchParams({words:'Use these words.'})],
  ['/limit','é'.repeat(32_768)],
  ['/image','é'.repeat(32_768)+'x']
 ]) await heldFetch(url,{method:'POST',body});
 if(JSON.stringify(sent)!==JSON.stringify([['/form',22,true],['/limit',65536,true],['/image',65537,false]]))
  failures.push('The actual body size determines keepalive: '+JSON.stringify(sent));
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        page = f"<!doctype html><html><body><script>{page_frame.HELD_SEND_SCRIPT}</script>{probe}</body></html>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_a_rejected_keepalive_post_retries_with_the_same_id(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window),attempts=[],received=[];
 window.fetch=async(url,options)=>{
  if(url.endsWith('/confirm')) return Response.json({});
  if(url==='/save'){
   const id=new Headers(options.headers).get('X-Undo-Request');
   attempts.push([options.keepalive,id]);
   if(options.keepalive) throw new TypeError('The keepalive limit is in use.');
   received.push([options.method,options.body]);
   return Response.json({hold:id,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  if(url==='/send-hold/'+attempts[0][1]) return Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}});
  throw new Error('Unexpected URL '+url);
 };
 const result=await heldFetch('/save',{method:'POST',body:'Keep these words.'});
 const id=attempts[0]?.[1];
 if(!/^[0-9a-f]{24}$/.test(id) || JSON.stringify(attempts)!==JSON.stringify([[true,id],[false,id]]))
  failures.push('Retry once with the same request ID and without keepalive.');
 if(JSON.stringify(received)!==JSON.stringify([['POST','Keep these words.']]) || !(await result.json()).saved)
  failures.push('The server receives one action and the page reads its result.');
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        page = f"<!doctype html><html><body><script>{page_frame.HELD_SEND_SCRIPT}</script>{probe}</body></html>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_page_close_releases_a_send_during_its_post_or_after_a_failed_undo(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / send_hold.HOLD_FOLDER
            replays = Replays()
            request_id = send_hold.new_hold_id()
            self.assertTrue(Holds(folder, replays).send_now(request_id, expect_post=True))
            holds = Holds(folder, replays)
            holds.recover()
            self.assertEqual(holds.hold("/review", {}, b"words", 60, request_id=request_id)["hold"], request_id)
            self.assertEqual(holds.result(request_id, wait=2), OK)
            self.assertFalse(holds.send_now(request_id, expect_post=True))
            self.assertEqual(replays.sent, [("/review", {}, b"words")])
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window),host=window.top;
 const check=(ok,label)=>{if(!ok) failures.push(label);};
 const releases=[];
 let firstResponse,receive,requestId,readResult,deliverResult;
 window.fetch=async(url,options={})=>{
  if(url.endsWith('/confirm')) return Response.json({});
  if(url==='/save'){
   requestId=new Headers(options.headers).get('X-Undo-Request');
   firstResponse=Response.json({hold:requestId,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
   return new Promise(resolve=>{
    receive=resolve;
    if(options.body==='fail Undo') receive(firstResponse);
   });
  }
  if(url.endsWith('/undo')) return Response.json({reason:'Cannot undo.'},{status:503});
  if(url.endsWith('/send')){
   releases.push([url,options.keepalive,new Headers(options.headers).get('X-Undo-Request')]);
   return Response.json({});
  }
  readResult();
  return new Promise(resolve=>{deliverResult=resolve;});
 };
 const close=()=>{
  host.dispatchEvent(new host.PageTransitionEvent('pagehide'));
  dispatchEvent(new PageTransitionEvent('pagehide'));
 };
 for(const body of ['pending POST','fail Undo']){
  const reading=new Promise(resolve=>{readResult=resolve;});
  const saving=heldFetch('/save',{method:'POST',body},null);
  if(body==='fail Undo'){
   await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
   host.document.querySelector('[data-send-undo] button').click();
   await reading;
  }
  const previous=releases.length;
  close();
  check(releases.length===previous+1 &&
   JSON.stringify(releases.at(-1))===JSON.stringify(['/send-hold/'+requestId+'/send',true,requestId]),
   body+' releases exactly once.');
  if(body==='pending POST') receive(firstResponse);
  await reading;
  check(!host.document.querySelector('[data-send-undo]'),'A closed page has no toast.');
  deliverResult(Response.json({saved:true},{headers:{'X-Send-Hold-Outcome':'result'}}));
  check((await saving).ok,'The page can still read the result.');
  close();
  check(releases.length===previous+1,'A confirmed result does not release again.');
 }
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        markup = f"<!doctype html><html><head></head><body><script>{page_frame.HELD_SEND_SCRIPT}</script>{probe}</body></html>"
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
    def test_failed_undo_reports_the_delivery_failure(self) -> None:
        probe = r"""<script>
(async()=>{
 const failures=[],realFetch=window.fetch.bind(window),hold='a'.repeat(24);
 let readResult,release;
 const reading=new Promise(resolve=>{readResult=resolve;});
 const delivery=new Promise(resolve=>{release=resolve;});
 window.fetch=async url=>{
  if(url.endsWith('/confirm')) return Response.json({});
  if(url==='/save') return Response.json({hold,seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  if(url.endsWith('/undo')) return Response.json({reason:'Cannot undo.'},{status:503});
  readResult();
  return delivery;
 };
 const saving=heldFetch('/save',{method:'POST',body:'words'},null);
 await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const toast=window.top.document.querySelector('[data-send-undo]');
 toast.querySelector('button').click();
 await reading;
 if(toast.textContent!=='Undo failed. The send can still leave.') failures.push('The toast must report the failed Undo.');
 release(Response.json({saved:true,send_failure:'Delivery failed: The owner is offline.'},{headers:{'X-Send-Hold-Outcome':'result'}}));
 const result=await saving;
 if(!result.ok || !(await result.json()).saved) failures.push('The action must stay saved.');
 if(!toast.isConnected || toast.textContent!=='Delivery failed: The owner is offline.')
  failures.push('The toast must report the delivery failure.');
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})().catch(error=>fetch('/results',{method:'POST',body:JSON.stringify([String(error)])}));
</script>"""
        markup = f"<!doctype html><html><head></head><body><script>{page_frame.HELD_SEND_SCRIPT}</script>{probe}</body></html>"
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])


if __name__ == "__main__":
    _ = unittest.main()
