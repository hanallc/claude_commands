"""Check saved records after a stop interrupts the next step."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import unittest
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records, list_settings, plan_press, queue_order, the_list, update_registration
from scripts.production.test_plan_approval import line as plan_line
from scripts.review_links import (
    change_page, go_ledger, image_store, images, list_page, new_item_dialog, review_actions, review_items, review_page,
    review_submissions, save_receipts, send_hold, serve, studio_page, test_images, test_review_submissions,
)
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OWNER
from scripts.review_links.save_receipts import Done, NotDone, Partly
from scripts.review_links.test_list_page_plan_approval import form as approval_form


class Stop(BaseException):
    """Stop before the next step can write."""


def record_message(messages: Path, recipient: str, sender: str, message: str, *, key: str, recipient_key: str) -> None:
    """Keep one message for each key and recipient, as send.py does.

    The server saves "sent" after the send. A stop between them makes the next server send the same key again.
    """
    del recipient, sender, message
    line = f"{key} {recipient_key}"
    with messages.open("a+") as stream:
        _ = stream.seek(0)
        if line not in stream.read().splitlines():
            print(line, file=stream)


# The child uses the List fixture from the parent. Only the child receives SIGKILL.
INTERRUPT_SERVER = """
import os, signal, sys, threading, time
from pathlib import Path
from http.client import HTTPConnection
from scripts.production import plan_approval, the_list, queue_order
from scripts.review_links import change_page, go_ledger, list_page, serve, send_hold, studio_page, settings_page
from scripts.review_links.list_page_test_support import NOW
from scripts.review_links.test_save_receipts_after_stop import record_message

root, step, request, body, second = sys.argv[1:]
root = Path(root)
time.time = lambda: NOW.timestamp()
the_list.now = lambda: NOW
settings_page.undo_seconds = lambda *args: 60

def stop():
    os.kill(os.getpid(), signal.SIGKILL)

def interrupt_after(module, name):
    operation = getattr(module, name)
    def interrupted(*args, **kwargs):
        operation(*args, **kwargs)
        stop()
    setattr(module, name, interrupted)

def send(recipient, sender, message, **kwargs):
    if step == "message":
        stop()
    record_message(root / "messages", recipient, sender, message, **kwargs)
    if step == "sent":
        stop()

change_page.send_message = send
with serve.ReviewLinksServer(("127.0.0.1", 0), root) as server:
    server.verified_tailscale_address = server.bound_address
    port = server.server_port
    (root / "port").write_text(str(port))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    holds = server.send_holds
    if step == "stored":
        assert holds.stop_when_idle(10)
    def post(key, data, path=studio_page.PAGE_PATH):
        conn = HTTPConnection("127.0.0.1", port, timeout=15)
        headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/x-www-form-urlencoded",
                   send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: key}
        conn.request("POST", path, data, headers)
        response = conn.getresponse()
        assert response.status == 202, response.read()
        conn.close()
    if step == "go":
        list_page.save_go = lambda *args, **kwargs: stop()
    elif step == "go saved":
        interrupt_after(list_page, "save_go")
    post(request, body, go_ledger.GO_PATH if step.startswith("go") else studio_page.PAGE_PATH)
    if step == "stored":
        stop()
    if step == "applying":
        holds._replay = lambda *args: stop()
    elif step == "list":
        interrupt_after(the_list, "save_feedback")
    elif step == "start":
        interrupt_after(the_list, "start_item")
    elif step == "plan approved":
        interrupt_after(plan_approval, "approve")
    elif step == "move":
        post(second, sys.stdin.read())
        interrupt_after(queue_order, "write")
    elif step == "result":
        holds._record_replay = lambda *args: stop()
    assert holds.send_now(request)
    raise AssertionError(holds.result(request, wait=20))
"""


class ListStopTests(ListPageFixture):
    def interrupt_server(self, step: str, fields: dict[str, str], second: str = "", later: str = "") -> str:
        root = self.root / "reviews"
        request = send_hold.new_hold_id()
        messages = root / "messages"
        messages.unlink(missing_ok=True)
        run = subprocess.run([sys.executable, "-c", INTERRUPT_SERVER, str(root), step, request,
                              urlencode(fields), second], input=later, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(run.returncode, -signal.SIGKILL)
        return request

    def restart_server(self, request: str, second: str = "", *, stored: bool = False) -> Path:
        root = self.root / "reviews"
        messages = root / "messages"
        port = int((root / "port").read_text())

        with (patch.object(change_page, "send_message", partial(record_message, messages)),
              serve.ReviewLinksServer(("127.0.0.1", port), root) as server):
            server.verified_tailscale_address = server.bound_address
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                holds = server.send_holds
                if stored:
                    self.assertTrue(holds.send_now(request))
                if second:
                    self.assertTrue(holds.send_now(second))
                for key in (request, second) if second else (request,):
                    result = holds.result(key, wait=TEST_HANG_GUARD_SECS)
                    assert isinstance(result, send_hold.HeldResponse), result
                    self.assertEqual(result.status, 200, result.body[:500])
                    holds.confirm(key)
            finally:
                server.shutdown()
                worker.join()
        return messages

    def test_server_recovers_after_sigkill(self) -> None:
        root = self.root / "reviews"
        for step in ("stored", "applying", "go", "go saved", "list", "message", "sent", "result", "start", "move"):
            with self.subTest(step=step):
                item = self.add(step, list_records.ItemState.NEW if step in ("start", "move")
                                else list_records.ItemState.WORKING)
                second = ""
                words = "Check the " + step + " layout."
                other = item
                later = ""
                if step == "move":
                    second = send_hold.new_hold_id()
                    other = self.add("Other", list_records.ItemState.NEW)
                    _ = the_list.queue_item(MORTY.id, other.id, top=False, source=list_records.PAGE_SOURCE)
                    fields = self.fields(item, "queue-top")
                    later = urlencode(self.fields(other, "queue-top"))
                elif step == "start":
                    fields = self.fields(item, "queue-start")
                elif step.startswith("go"):
                    ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Push it.",
                                           why="The push needs a Go.", config=False, requester=MORTY.id, source="morty")
                    token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
                    fields = {"keeper": MORTY.id, "id": item.id, "ask": ask.ask_id, "token": token, "page": list_page.PAGE_PATH}
                else:
                    fields = self.fields(item, "tell", words=words)
                request = self.interrupt_server(step, fields, second, later)
                messages = self.restart_server(request, second, stored=step == "stored")
                saved = list_records.load(MORTY.id, item.id)
                if later:
                    self.assertEqual(queue_order.read(OWNER.id)[:2], (other.id, item.id))
                elif step.startswith("go"):
                    ask, = saved.asks
                    entry = go_ledger.read(root, ask.go_id)
                    self.assertFalse(ask.is_open)
                    self.assertTrue(all(entry["sent"].values()))
                    self.assertEqual(len(messages.read_text().splitlines()), len(entry["sent"]))
                else:
                    notice, = the_list.feedback_requests(saved).values()
                    self.assertEqual((notice.request, notice.state), (fields["request"], "sent"))
                    if step == "start":
                        self.assertEqual(saved.state, list_records.ItemState.WORKING)
                    else:
                        self.assertEqual(notice.words, words)
                    self.assertEqual(len(messages.read_text().splitlines()), 1)

    def test_plan_approval_recovers_after_sigkill(self) -> None:
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        plan = self.add("Release", list_records.ItemState.NEW, item_type=list_records.ItemType.PLAN)
        draft, = the_list.reserve_numbers(MORTY.id, 1)
        text = plan_line(draft.number, "Draft", owner=OWNER.name) + "### Item — Publish\n**After:** none\n"
        fields = approval_form(plan, text, root=self.root / "reviews")
        request = self.interrupt_server("plan approved", fields)
        press = plan_press.read(MORTY.id, plan.id)
        assert isinstance(press, plan_press.CompletePress), press
        self.assertEqual(press.request, fields["request"])
        self.assertFalse(the_list.feedback_requests(list_records.load(MORTY.id, plan.id)))

        messages = self.restart_server(request)
        saved = list_records.load(MORTY.id, plan.id)
        notices = the_list.feedback_requests(saved)
        self.assertEqual(list(notices), [fields["request"] + "-words"])
        correction, = notices.values()
        self.assertEqual(correction.state, "sent")
        self.assertIn("Publish: No item number.", correction.words)
        item = list_records.load(MORTY.id, f"L{draft.number}")
        self.assertEqual(item.state, list_records.ItemState.WORKING)
        start, = the_list.feedback_requests(item).values()
        self.assertEqual(start.state, "sent")
        producer_key = list_page.feedback_key(folder / f"{saved.id}.md", saved, correction)
        start_key = list_page.feedback_key(folder / f"{item.id}.md", item, start)
        self.assertCountEqual(messages.read_text().splitlines(),
                              [f"{producer_key} {plan.producer}", f"{start_key} {OWNER.id}"])

    def test_sequence_receipt_owners(self) -> None:
        first = self.add("First")
        second = self.add("Second")
        third = self.add("Third")
        for action, member, column in (
            ("sequence-add", second, first),
            ("sequence-add", third, second),
            ("sequence-unlink", second, first),
        ):
            with self.subTest(action=action, item=member.id):
                links, _ = the_list.folder_sequence_links(MORTY.id)
                words = (json.dumps([member.number, "after", [column.number]]) if action == "sequence-add"
                         else json.dumps([member.number, [link.fields() for link in links.group(first.number)]]))
                fields = self.fields(list_records.load(MORTY.id, first.id), action, words=words)
                body = urlencode(fields)
                with patch.object(list_page, "_mark_read_after_action", side_effect=Stop), self.assertRaises(Stop):
                    _ = list_page.submit(self.root / "reviews", body)
                self.assertIsInstance(save_receipts.check(studio_page.PAGE_PATH, {}, body.encode(), ""), Done)

    def test_later_before_owner_message(self) -> None:
        item = self.add("Later")
        root = self.root / "reviews"
        attempt = "a" * 32
        request = "b" * 32
        target = review_actions.StudioQuestionTarget(MORTY.id, item.number, OWNER.id)
        delivery, _ = review_actions.studio_later(target, "2035-01-01T10:00:00+00:00", "Check later.", request,
                                                 change_page.DeliveryStatus(root), verify_revision=lambda: item)
        attempts = serve.ReviewSaveAttempts(root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)
        attempts.finish(attempt, serve.SavedReviewAttempt(True))
        with patch.object(the_list, "deliver_feedback", side_effect=Stop), self.assertRaises(Stop):
            list_page.deliver(delivery)
        fields = {"outcome": "later", "studio_item": f"{MORTY.id}/{item.id}", "request": request,
                  "feedback": "Check later."}
        self.assertEqual(save_receipts.check(review_page.PAGE_PATH, {}, urlencode(fields).encode(), attempt),
                         Partly("owner-message"))

    def test_go_before_next_step(self) -> None:
        root = self.root / "reviews"
        item, _ = self.waiting_dwight_item()
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                               what="Merge", why="The change needs Go.", config=False,
                               requester=MORTY.id, source="morty")
        entry = go_ledger.record(root, ask=ask, item=f"{MORTY.id}/{item.id}", recipients=(OWNER.id,),
                                 client="localhost", page="Studio", moment=NOW, feedback="Merge now.")
        go_id = entry["go_id"]
        _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, go_id, source="nate")
        with (patch.object(change_page, "send_once", return_value=[]),
              patch.object(list_page, "deliver", side_effect=Stop), self.assertRaises(Stop)):
            _ = list_page.deliver_go(root, go_id)
        for words, expected in (("Merge now.", Partly("owner-message")), ("Other words", NotDone())):
            fields = {"id": item.id, "keeper": str(MORTY.id), "ask": ask.ask_id, "words": words}
            self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, urlencode(fields).encode(), ""), expected)

    def test_local_notice_confirmation(self) -> None:
        root = self.root / "reviews"
        draft = new_item_dialog.ScheduledDraftId("s1-" + "a" * 32)
        notice = review_submissions.ListAssignmentNotice(OWNER.id, "producer", "Check the build.")
        claim = review_submissions.ListDraftClaim("b" * 64, MORTY.id, "Builds", ("Title", "Schedule"), (notice,))

        def save(claim_number: Callable[[int], None]) -> str:
            claim_number(42)
            return self.add("Scheduled build", number=42).id

        _ = review_submissions.file_list_draft(
            draft, claim.payload_hash, prepare=lambda: nullcontext((claim, save)),
            load_list_draft=lambda keeper, identity: list_records.load(keeper, identity).new_item_draft_id)
        write = review_submissions._write_location  # pyright: ignore[reportPrivateUsage]

        def confirm(path: Path, saved: review_submissions.ListItemDestination) -> None:
            write(path, saved)
            raise Stop

        with patch.object(review_submissions, "_write_location", confirm), self.assertRaises(Stop):
            review_submissions.deliver_list_notices(root, draft, lambda notice, identity, key: True)
        body = json.dumps({"request_id": draft.value}).encode()
        self.assertIsInstance(save_receipts.check(next(iter(serve.NEW_ITEM_PATHS)), {}, body, ""), Done)


class NativeStopTests(unittest.TestCase):
    def fixture(self) -> test_review_submissions.ReviewSubmissionTests:
        case = test_review_submissions.ReviewSubmissionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_native_record_before_receipt(self) -> None:
        _ = self.fixture()
        request = replace(test_review_submissions.request(), request_id="r6-" + "b" * 32)
        with patch.object(review_submissions, "_complete_receipt", side_effect=Stop), self.assertRaises(Stop):
            _ = review_submissions.submit(request)
        body = json.dumps({"request_id": request.request_id}).encode()
        self.assertEqual(save_receipts.check(next(iter(serve.NEW_ITEM_PATHS)), {}, body, ""), Partly("filing-receipt"))

    def test_response_reservation_and_confirmation(self) -> None:
        case = self.fixture()
        root = case.root / "review"
        attempts = serve.ReviewSaveAttempts(root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)
        words = "Thanks for the answer."
        for index, expected in enumerate((NotDone(), Partly("owner-message"), Done({"outcome": "saved", "words_saved": True}))):
            with self.subTest(step=index):
                request = test_review_submissions.request(review_submissions.SubmissionKind.QUESTION, str(index))
                saved = review_submissions.submit(request)
                _ = review_submissions.answer(saved.key, "Use the desktop layout.", saved.reply_token)
                item = review_items.submission_item(review_submissions.submit(request), case.members)
                status = change_page.DeliveryStatus(root)
                attempt = f"{index:032x}"
                hold = attempts.start_save(attempt)

                def reserve(source: Path, delivery_id: str) -> None:
                    target = serve.ResponseFeedbackDeliveryTarget(item.key, source, words)
                    attempts.reserve_response(attempt, serve.ReservedResponseSave(hold, delivery_id, target, attempt))

                boundary = ((update_registration, "review_sent_question"), (status, "mark_review_saved"),
                            (attempts, "record_delivery"))[index]
                with (patch.object(*boundary, side_effect=Stop), patch.object(change_page, "send_to_staff", return_value="sent"),
                      self.assertRaises(Stop)):
                    result = review_page.submit_response(item, "read", words, status, lambda: item, reserve)
                    assert isinstance(result.delivery, change_page.MessageDelivery)
                    change_page.deliver(result.delivery, status)
                    attempts.record_delivery(attempt, serve.SavedReviewAttempt(True))
                body = urlencode({"outcome": "read", "row": item.key, "feedback": words}).encode()
                self.assertEqual(save_receipts.check(review_page.PAGE_PATH, {}, body, attempt), expected)


class PictureStopTests(test_images.ImagesFixture):
    def test_linked_answer_before_recipients(self) -> None:
        _, _, item = self.list_item()
        record = images.register(self.shot, "Check the rows", self.owner_id(), "Phase test", list_item=item.id)
        body = self.feedback_body(record, "Check the second row.")
        with patch.object(the_list, "save_image_answer", side_effect=Stop), self.assertRaises(Stop):
            self.submit(body)
        self.assertEqual(save_receipts.check(images.PAGE_PATH, {}, body.encode(), ""), Partly("owner-message"))

    def test_new_question_after_answer(self) -> None:
        record = self.register()
        body = self.feedback_body(record, "Which check passed?", "question")
        self.submit(body)
        images.answer_question(self.root, record["id"], "Q1", "The first check.")
        with patch.object(image_store.ImageQuestionStore, "add", side_effect=Stop), self.assertRaises(Stop):
            self.submit(body)
        self.assertEqual(save_receipts.check(images.PAGE_PATH, {}, body.encode(), ""), NotDone())
