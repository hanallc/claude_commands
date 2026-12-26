"""Check that a lost older save of an item goes before a newer press."""
from __future__ import annotations

import io
import threading
import time
import unittest
from datetime import timedelta
from typing import Literal, cast, final, override
from unittest.mock import patch
from urllib.parse import parse_qs

from scripts.lib import conf
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, list_settings, staff, the_list
from scripts.review_links import change_page, save_log, send_hold, serve
from scripts.review_links.list_page_test_support import MORTY, NOW, OWNER, ListPageFixture
from scripts.review_links.list_page_test_support import load_tests as load_tests

type Fault = Literal["503", "no answer", "refused", "damaged", "outage", "silent", "unanswered", "none"]
FIRST_TAB = "first tab"
PRESS = """(async()=>{
 for(;;await new Promise(done=>setTimeout(done,20))){
  const row=document.querySelector('ROW');
  if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
  const detail=recordDetails(row),button=detail?.querySelector('BUTTON');
  if(!button || button.disabled || !button.getClientRects().length) continue;
  button.click();
  if(button.matches('[data-later-toggle]')) detail.querySelector('[data-later-preset="soon"]').click();
  return;
 }
})()"""


class SaveOrderTests(ListPageFixture):
    def add_item(self) -> list_records.ListItem:
        _ = self.enterContext(fsync_skipped())
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = self.enterContext(patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()))
        return the_list.add(MORTY.id, "Fix the view", owner=OWNER.id, source="nate",
                            changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.NEW})

    def wait_for(self, condition: str) -> None:
        """Wait only for a hang to end the test: a busy disk can stop the server for many seconds."""
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while self.studio_evaluate(f"Boolean({condition})") is not True:
            self.assertLess(time.monotonic(), deadline, condition)
            time.sleep(0.02)

    def press(self, action: str, row: str = "[data-list-item]") -> None:
        button = "[data-later-toggle]" if action == "park" else f'[data-feedback-form] [value="{action}"]:not([hidden])'
        _ = self.studio_evaluate(PRESS.replace("ROW", row).replace("BUTTON", button))

    def press_in_dialog(self, steps: str) -> None:
        """Press in the item dialog. The form in the row then stays free."""
        _ = self.studio_evaluate("""(async()=>{
 const row=document.querySelector('[data-list-item]'),link=document.createElement('a');
 link.dataset.listLinkedCard='';link.href='#item='+encodeURIComponent(row.dataset.key);
 row.querySelector('.list-toggle').after(link);
 link.click();
 let form;
 while(!(form=document.querySelector('[data-list-linked-overlay] [data-feedback-form]'))) await new Promise(done=>setTimeout(done,20));
 STEPS
})()""".replace("STEPS", steps))

    def configure(self, undo: int, fault: Fault = "none") -> None:
        timeout = 3 if fault in ("no answer", "silent", "unanswered") else 15
        _ = write_config_fixture(conf.path("review_links"), f"undo_seconds={undo}\npage_request_timeout_seconds={timeout}\n")

    def save_twice(self, first: str, second: str, fault: Fault, *, undo: int = 0) -> tuple[list[str], list_records.ListItem]:
        """Press two actions. Return the first request of each action in order and the item after each page has its result.

        For "unanswered", return each older save that the newer save sent, and then each request that got an answer.
        """
        item = self.add_item()
        self.configure(undo, fault)
        if "unpark" in (first, second):
            _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=60), source="nate")
        received: list[str] = []
        configure = self.configure
        lost = threading.Semaphore(0)
        second_saved, second_pressed, outage_ended = threading.Event(), threading.Event(), threading.Event()

        @final
        class Handler(serve.ReviewLinksHandler):
            def fail(self, action: str) -> bool:
                """Lose each save of the outage, or each older save of the first tab until the newer save arrives."""
                if fault == "damaged" and action == first:
                    # The real server cannot read this file or the save log. It refuses the save.
                    folder = cast(serve.ReviewLinksServer, self.server).root / send_hold.HOLD_FOLDER
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _ = (folder / f"{self.headers[send_hold.REQUEST_HEADER]}.json").write_text('{"state": "pending"}')
                    lost.release()
                    return False
                if fault in ("silent", "unanswered") and not outage_ended.is_set():
                    if action == second:
                        if fault == "silent":
                            # The outage ends while the browser waits only for the newer save.
                            outage_ended.set()
                        return False
                    if self.headers["X-Test-Sent-By"] == "newer save":
                        received.append(action)
                    lost.release()
                    _ = outage_ended.wait(TEST_HANG_GUARD_SECS)
                    self.close_connection = True
                    return True
                if fault == "outage" and not outage_ended.is_set():
                    if second_pressed.is_set():
                        outage_ended.set()
                        received.clear()
                elif fault in ("none", "outage", "silent", "unanswered") or action != first:
                    return False
                elif self.headers["User-Agent"] != FIRST_TAB or second_saved.is_set():
                    if fault == "refused":
                        received.append("refused")
                        self.send_error(400)
                    return fault == "refused"
                lost.release()
                if fault == "no answer":
                    _ = second_saved.wait(TEST_HANG_GUARD_SECS)
                    self.close_connection = True
                else:
                    self.send_error(503)
                return True

            @override
            def do_GET(self) -> None:
                if self.path == "/console/health" and fault == "silent" and not outage_ended.is_set():
                    # A total outage also gives no health answer.
                    self.close_connection = True
                    return
                super().do_GET()

            @override
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                action = parse_qs(body.decode()).get("action", [""])[0]
                if self.path.startswith(send_hold.HOLD_PATH + "/"):
                    action = self.path.rpartition("/")[2]
                if action in (first, second) and self.fail(action):
                    return
                if action in (first, second, "send", "undo"):
                    received.append(action)
                if action == "send" and undo and fault == "503":
                    # Only the older save gets the long Undo time.
                    configure(1)
                connection, self.rfile = self.rfile, io.BytesIO(body)
                try:
                    super().do_POST()
                finally:
                    self.rfile = connection
                if action == second:
                    second_saved.set()

        with patch.object(serve, "ReviewLinksHandler", Handler), self.studio_review_server() as origin:
            browser, first_session = self.chrome(), self.chrome().session
            self.open_studio_review_fixture(origin, "#show=all")
            if fault != "outage":
                _ = browser.command("Emulation.setUserAgentOverride", {"userAgent": FIRST_TAB}, first_session)
                browser.open_fixture_tab()
                self.open_studio_review_fixture(origin, "#show=all")
                _ = browser.command("Page.bringToFront", {}, first_session)
            with patch.object(browser, "session", first_session):
                self.press(first)
                if fault == "none":
                    self.wait_for("document.querySelector('[data-send-undo] button')")
                    self.configure(1)
                else:
                    self.assertTrue(lost.acquire(timeout=TEST_HANG_GUARD_SECS))
                if fault == "outage":
                    self.reload_studio()
                    # The older save now waits longer for its next repeat than a new save does.
                    self.assertTrue(lost.acquire(timeout=TEST_HANG_GUARD_SECS) and lost.acquire(timeout=TEST_HANG_GUARD_SECS))
            # At the front, the second tab copies the older save and repeats it. Each tab then writes its own copy.
            # The newer save sends the older one first only if the browser has its failure or its Undo.
            # Wait until the second tab reads that record, so that each copy has it.
            self.wait_for(f"saveOutbox.waiting()[0]?.{'hold' if fault == 'none' else 'failedAt'}")
            if fault == "unanswered":
                # Only the older save has the short time limit. The newer save then waits for its answer.
                self.configure(undo)
            _ = browser.command("Page.bringToFront", {}, browser.session)
            _ = self.studio_evaluate("""window.failed=[];addEventListener('console-save-failed',({detail})=>{
 failed.push(new URLSearchParams(JSON.parse(localStorage.getItem('console-save:'+detail.id)).body).get('action'));
});""")
            if fault in ("silent", "unanswered"):
                # Do the next try at once.
                _ = self.studio_evaluate("addEventListener('console-save-failed',()=>setTimeout(()=>dispatchEvent(new Event('online'))));")
            if fault == "unanswered":
                # A save that repeats itself always names `keepalive`. The newer save sends an older save without it.
                _ = self.studio_evaluate("""(()=>{
 const send=window.fetch;
 window.fetch=(url,options)=>send(url,options?.method==='POST' && !('keepalive' in options)
  ? {...options,headers:[...new Headers(options.headers),['X-Test-Sent-By','newer save']]} : options);
})()""")
            second_pressed.set()
            self.press(second)
            if fault == "unanswered":
                newer_arrived = second_saved.wait(TEST_HANG_GUARD_SECS)
                outage_ended.set()
                self.assertTrue(newer_arrived, "The newer save did not leave.")
                # The older save now arrives.
                self.wait_for("!saveOutbox.waiting().length")
                return received, list_records.load(MORTY.id, item.id)
            if fault == "silent":
                self.wait_for(f"failed.filter(action=>action==='{second}').length>3 || !document.sendActive()")
                outage_ended.set()
            self.wait_for("!document.sendActive()")
            self.assertTrue(second_saved.wait(TEST_HANG_GUARD_SECS))
            if fault == "damaged":
                # Each failed event starts the outage check of the page.
                self.assertEqual(self.studio_evaluate(f"failed.filter(action=>action==='{second}').length"), 3)
                # The early release keeps the damaged file and says that it sent nothing.
                self.assertEqual(self.studio_evaluate("""(()=>{
 const {id}=saveOutbox.waiting()[0];
 return fetch('/send-hold/'+id+'/send',{method:'POST',headers:{'HEADER':id}}).then(reply=>reply.status);
})()""".replace("HEADER", send_hold.REQUEST_HEADER)), 409)
                return list(dict.fromkeys(received)), list_records.load(MORTY.id, item.id)
            _ = browser.command("Page.bringToFront", {}, first_session)
            with patch.object(browser, "session", first_session):
                if fault == "none":
                    _ = self.studio_evaluate("""(()=>{
 const toast=document.querySelector('[data-send-undo]');
 window.lateUndo=false;
 new MutationObserver(()=>{ if(toast.textContent==='Too late to undo. Saved.') lateUndo=true; })
  .observe(toast,{childList:true,characterData:true,subtree:true});
 toast.querySelector('button').click();
})()""")
                    self.wait_for("lateUndo")
                self.wait_for("!document.sendActive()")
        return list(dict.fromkeys(received)), list_records.load(MORTY.id, item.id)

    def test_park_then_start(self) -> None:
        received, item = self.save_twice("park", "work-on-now", "503")
        self.assertEqual(received, ["park", "work-on-now"])
        changes = [type(event.what) for event in item.log
                   if isinstance(event.what, (list_records.PageParkingChange, list_records.PageRequest))]
        self.assertEqual(changes, [list_records.PageParkingChange, list_records.PageRequest])

    def check_parked(self, fault: Fault, *, undo: int = 0) -> list[str]:
        received, item = self.save_twice("unpark", "park", fault, undo=undo)
        self.assertIsNot(item.parked_until, list_records.NoTimestamp.UNSET, received)
        # With no Undo, two repeats at the same time can also ask for the result of the first one.
        return received if undo else [action for action in received if action != "send"]

    def test_unpark_then_park(self) -> None:
        self.assertEqual(self.check_parked("503"), ["unpark", "park"])

    def test_unpark_without_an_answer_then_park(self) -> None:
        self.assertEqual(self.check_parked("no answer"), ["unpark", "park"])

    def test_unpark_then_park_after_an_outage_and_a_reload(self) -> None:
        self.assertEqual(self.check_parked("outage"), ["unpark", "park"])

    def test_newer_save_ends_the_undo_time_of_a_lost_save(self) -> None:
        self.assertEqual(self.check_parked("503", undo=60), ["unpark", "send", "park"])

    def test_newer_save_ends_a_shown_undo(self) -> None:
        self.assertEqual(self.check_parked("none", undo=60), ["unpark", "send", "park", "undo"])

    def test_unpark_then_park_after_a_long_silent_outage(self) -> None:
        self.assertEqual(self.check_parked("silent"), ["unpark", "park"])

    def check_unanswered(self, first: str, second: str) -> list_records.ListItem:
        """The newer save leaves after its first try of the older save and three more, and applies one time. The older save arrives last."""
        received, item = self.save_twice(first, second, "unanswered")
        applied = [event.what for event in item.log
                   if (isinstance(event.what, list_records.Unparked) if second == "unpark"
                       else isinstance(event.what, list_records.PageRequest) and event.what.action == second)]
        self.assertEqual(len(applied), 1, applied)
        newer = received.index(second)
        self.assertEqual(set(received[:newer]), {first}, received)
        # The page does not count a try without a health answer, so a slow answer can only add a try.
        self.assertGreaterEqual(newer, 4, received)
        self.assertIn(first, received[newer:], received)
        return item

    def test_unanswered_save_does_not_block_a_newer_save(self) -> None:
        item = self.check_unanswered("park", "work-on-now")
        self.assertIs(item.state, list_records.ItemState.WORKING)
        self.assertIsNot(item.parked_until, list_records.NoTimestamp.UNSET)

    def test_late_park_does_not_undo_a_newer_unpark(self) -> None:
        item = self.check_unanswered("park", "unpark")
        self.assertIs(item.parked_until, list_records.NoTimestamp.UNSET)

    def check_late_park_of_the_same_tab(self, clock_days: int = 0) -> None:
        """Press Park with a clock that is some days fast, then Unpark with the right clock. The first try of Park fails last."""
        item = self.add_item()
        self.configure(0)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=60), source="nate")
        lost, unparked, pressed_again, parked_again = (threading.Event() for _ in range(4))
        received: list[str] = []

        @final
        class Handler(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                action = parse_qs(body.decode()).get("action", [""])[0]
                if action == "park" and not unparked.is_set():
                    # Each try fails, and only after the newer save applied.
                    lost.set()
                    _ = unparked.wait(TEST_HANG_GUARD_SECS)
                    self.close_connection = True
                    return
                if action:
                    received.append(action)
                connection, self.rfile = self.rfile, io.BytesIO(body)
                try:
                    super().do_POST()
                finally:
                    self.rfile = connection
                if action == "unpark":
                    unparked.set()
                if action == "park" and pressed_again.is_set():
                    parked_again.set()

        with patch.object(serve, "ReviewLinksHandler", Handler), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            _ = self.studio_evaluate(f"window.rightNow=Date.now;Date.now=()=>rightNow()+{clock_days}*864e5")
            self.press_in_dialog("""form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-preset="soon"]').click();""")
            self.assertTrue(lost.wait(TEST_HANG_GUARD_SECS))
            _ = self.studio_evaluate("Date.now=rightNow;document.querySelector('.list-review-close').click()")
            self.press("unpark")
            self.assertTrue(unparked.wait(TEST_HANG_GUARD_SECS))
            self.wait_for("!saveOutbox.waiting().length")
            self.assertEqual(list(dict.fromkeys(received)), ["unpark", "park"])
            self.assertIs(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)
            pressed_again.set()
            self.press("park")
            self.assertTrue(parked_again.wait(TEST_HANG_GUARD_SECS))
            self.wait_for("!saveOutbox.waiting().length")
        self.assertIsNot(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_late_park_of_the_same_tab_does_not_undo_a_newer_unpark(self) -> None:
        self.check_late_park_of_the_same_tab()

    def test_late_park_of_a_fast_clock_does_not_undo_a_newer_unpark(self) -> None:
        self.check_late_park_of_the_same_tab(clock_days=365)

    def test_late_top_during_a_send_does_not_replace_a_newer_top(self) -> None:
        """Press Top while the form sends Unpark. Then press Top on a second item in a second tab. The first Top arrives last."""
        newer = self.add_item()
        older = self.add("Show the view")
        self.configure(0)
        _ = the_list.park(MORTY.id, older.id, NOW + timedelta(days=60), source="nate")
        older_row, newer_row = (f'[data-list-item][data-number="{item.number}"]' for item in (older, newer))
        arrivals = [(newer.id, "top"), (older.id, "unpark"), (older.id, "top")]
        unpark_failed, top_failed = threading.Event(), threading.Event()
        # A press can arrive again. The dict keeps its first place.
        arrived: dict[tuple[str, str], None] = {}

        @final
        class Handler(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                fields = parse_qs(body.decode())
                press = fields.get("id", [""])[0], fields.get("action", [""])[0]
                if press in arrivals[len(arrived) + 1:]:
                    # Each try fails until all presses before it in `arrivals` applied.
                    self.send_error(503)
                    (top_failed if press == (older.id, "top") else unpark_failed).set()
                    return
                connection, self.rfile = self.rfile, io.BytesIO(body)
                try:
                    super().do_POST()
                finally:
                    self.rfile = connection
                if press in arrivals:
                    arrived[press] = None

        with patch.object(serve, "ReviewLinksHandler", Handler), self.studio_review_server() as origin:
            browser, first_session = self.chrome(), self.chrome().session
            self.open_studio_review_fixture(origin, "#show=all")
            browser.open_fixture_tab()
            self.open_studio_review_fixture(origin, "#show=all")
            _ = browser.command("Page.bringToFront", {}, first_session)
            with patch.object(browser, "session", first_session):
                self.press("unpark", older_row)
                self.assertTrue(unpark_failed.wait(TEST_HANG_GUARD_SECS))
                self.press("top", older_row)
                self.assertTrue(top_failed.wait(TEST_HANG_GUARD_SECS))
            _ = browser.command("Page.bringToFront", {}, browser.session)
            self.press("top", newer_row)
            self.wait_for("!saveOutbox.waiting().length")
        self.assertEqual(list(arrived), arrivals)
        self.assertIs(list_records.load(MORTY.id, older.id).parked_until, list_records.NoTimestamp.UNSET)
        producer = staff.authority_snapshot().by_id(MORTY.id)
        assert producer is not None and isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, newer.number)

    def test_damaged_save_does_not_block_a_newer_save(self) -> None:
        # The server refuses a press over a damaged file only while it cannot read the save log.
        with patch.object(save_log, "last_records", side_effect=PermissionError("The log is closed.")):
            received, item = self.save_twice("park", "work-on-now", "damaged", undo=1)
        self.assertEqual(received, ["park", "work-on-now", "send"])
        self.assertIs(item.state, list_records.ItemState.WORKING)
        self.assertIs(item.parked_until, list_records.NoTimestamp.UNSET)

    def test_a_save_over_a_damaged_file_runs_when_the_log_is_readable(self) -> None:
        item = self.add_item()
        self.configure(0)
        damaged = threading.Event()

        @final
        class Handler(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if parse_qs(body.decode()).get("action") == ["park"] and not damaged.is_set():
                    # The file of this press is damaged before the server reads it.
                    folder = cast(serve.ReviewLinksServer, self.server).root / send_hold.HOLD_FOLDER
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _ = (folder / f"{self.headers[send_hold.REQUEST_HEADER]}.json").write_text('{"state": "pending"}')
                    damaged.set()
                connection, self.rfile = self.rfile, io.BytesIO(body)
                try:
                    super().do_POST()
                finally:
                    self.rfile = connection

        with patch.object(serve, "ReviewLinksHandler", Handler), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.press("park")
            self.assertTrue(damaged.wait(TEST_HANG_GUARD_SECS))
            self.wait_for("!document.sendActive() && !saveOutbox.waiting().length")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIsNot(saved.parked_until, list_records.NoTimestamp.UNSET)
        self.assertEqual(len([event for event in saved.log
                              if isinstance(event.what, list_records.PageParkingChange)]), 1)

    def test_newer_save_sends_an_older_save_with_a_damaged_file_first(self) -> None:
        """The server has the older press, but it cannot read its file. The first tab then loads again after the newer press."""
        item = self.add_item()
        self.configure(0)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=60), source="nate")
        held, parked = threading.Event(), threading.Event()

        @final
        class Handler(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                action = parse_qs(body.decode()).get("action", [""])[0]
                if action == "unpark" and not held.is_set():
                    # The server stored the press and started again. The file was damaged before the start.
                    folder = cast(serve.ReviewLinksServer, self.server).root / send_hold.HOLD_FOLDER
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    hold = self.headers[send_hold.REQUEST_HEADER]
                    _ = (folder / f"{hold}.json").write_text('{"state": "pending"}')
                    self.json_response(202, {"hold": hold, "seconds": 60}, hold=send_hold.HoldHeader.HELD)
                    held.set()
                    return
                connection, self.rfile = self.rfile, io.BytesIO(body)
                try:
                    super().do_POST()
                finally:
                    self.rfile = connection
                if action == "park":
                    parked.set()

            @override
            def do_GET(self) -> None:
                if self.path.startswith(send_hold.HOLD_PATH + "/"):
                    # The newer press leaves before a tab knows that the server lost the older press.
                    _ = parked.wait(TEST_HANG_GUARD_SECS)
                super().do_GET()

        with patch.object(serve, "ReviewLinksHandler", Handler), self.studio_review_server() as origin:
            browser, first_session = self.chrome(), self.chrome().session
            self.open_studio_review_fixture(origin, "#show=all")
            browser.open_fixture_tab()
            self.open_studio_review_fixture(origin, "#show=all")
            _ = browser.command("Page.bringToFront", {}, first_session)
            with patch.object(browser, "session", first_session):
                self.press("unpark")
                self.assertTrue(held.wait(TEST_HANG_GUARD_SECS))
            self.wait_for("saveOutbox.waiting()[0]?.hold")
            _ = browser.command("Page.bringToFront", {}, browser.session)
            self.press("park")
            self.assertTrue(parked.wait(TEST_HANG_GUARD_SECS))
            self.wait_for("saveOutbox.waiting().length<2")
            _ = browser.command("Page.bringToFront", {}, first_session)
            with patch.object(browser, "session", first_session):
                self.reload_studio()
            self.wait_for("!saveOutbox.waiting().length")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIsNot(saved.parked_until, list_records.NoTimestamp.UNSET)
        self.assertEqual([type(event.what) for event in saved.log
                          if isinstance(event.what, (list_records.Unparked, list_records.PageParkingChange))],
                         [list_records.Unparked, list_records.PageParkingChange])

    def check_undo_of_the_same_tab(self, first_answer: Literal["at once", "slow", "503"]) -> None:
        item = self.add_item()
        self.configure(60)
        told, pressed, parked = threading.Event(), threading.Event(), threading.Event()
        configure = self.configure
        released: list[str] = []
        received: list[str] = []

        @final
        class Handler(serve.ReviewLinksHandler):
            @override
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path.endswith("/send"):
                    released.append(self.path)
                action = parse_qs(body.decode()).get("action", [""])[0]
                if action == "tell" and first_answer == "503" and not pressed.is_set():
                    told.set()
                    self.send_error(503)
                    return
                if action:
                    received.append(action)
                connection, output = self.rfile, self.wfile
                self.rfile, answer = io.BytesIO(body), io.BytesIO()
                if action == "tell":
                    self.wfile = answer
                try:
                    super().do_POST()
                finally:
                    self.rfile, self.wfile = connection, output
                if action == "tell":
                    # Only the tell gets the long Undo time.
                    configure(1)
                    told.set()
                    if first_answer == "slow":
                        _ = parked.wait(TEST_HANG_GUARD_SECS)
                    _ = output.write(answer.getvalue())

        undo = "document.querySelector('[data-send-undo]:not([hidden]) button')"
        with patch.object(serve, "ReviewLinksHandler", Handler), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.press_in_dialog("""form.elements.words.value='Check the view.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="tell"]').click();""")
            if first_answer == "at once":
                self.wait_for(undo)
            else:
                self.assertTrue(told.wait(TEST_HANG_GUARD_SECS))
            if first_answer == "503":
                self.wait_for("saveOutbox.waiting()[0].failedAt")
            _ = self.studio_evaluate("document.querySelector('.list-review-close').click()")
            pressed.set()
            self.press("park")
            self.wait_for("Object.keys(localStorage).filter(key=>key.startsWith('console-save:')).length===1")
            self.assertIsNot(list_records.load(MORTY.id, item.id).parked_until, list_records.NoTimestamp.UNSET)
            parked.set()
            self.wait_for(undo)
            _ = self.studio_evaluate(undo + ".click()")
            self.wait_for("!document.sendActive()")
        self.assertEqual(released, [])
        self.assertEqual(list(dict.fromkeys(received)), ["tell", "park"])
        requests = the_list.feedback_requests(list_records.load(MORTY.id, item.id)).values()
        self.assertEqual([request.action for request in requests], ["park"])

    def test_newer_save_keeps_an_undo_of_the_same_tab(self) -> None:
        self.check_undo_of_the_same_tab("at once")

    def test_newer_save_keeps_an_undo_before_its_first_answer(self) -> None:
        self.check_undo_of_the_same_tab("slow")

    def test_newer_save_follows_a_failed_save_of_the_same_tab(self) -> None:
        self.check_undo_of_the_same_tab("503")

    def test_refused_save_does_not_block_a_newer_save(self) -> None:
        received, item = self.save_twice("park", "work-on-now", "refused")
        self.assertEqual(received, ["refused", "work-on-now"])
        self.assertIs(item.state, list_records.ItemState.WORKING)


if __name__ == "__main__":
    _ = unittest.main()
