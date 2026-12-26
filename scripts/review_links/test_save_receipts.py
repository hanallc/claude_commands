"""Send each save twice and read its receipt after delivery."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from functools import cached_property
from http.client import HTTPConnection
from io import StringIO
from itertools import product
from pathlib import Path
from typing import cast
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

from scripts.build_queue import admission_client, admission_protocol as wire, kill_action
from scripts.build_queue.admission_test_support import AdmissionFixture, GIB
from scripts.build_queue.test_queue_order import ids, move_line
from scripts.for_you.action import ActionStore
from scripts.lib import atomic_file, conf, live_settings
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_move, change_review, list_exchange, list_records, list_settings, queue_order, repeat_rule, staff, the_list, unrouted_alert, update_registration
from scripts.production.staff_test_support import StaffTestCase, fixture_member, private_publication_peer
from scripts.rebuild import need
from scripts.review_links import (
    accounts_page, alerts_page, change_page, console_tune, for_you, for_you_page, go_ledger, image_store, images, list_page,
    moved_saves, new_item, new_item_dialog, pause_actions, review_actions, review_link, review_page, review_submissions,
    save_log, save_receipts, send_hold, serve, settings_page, studio_page, unapplied_saves,
)
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OTHER, OWNER, DWIGHT
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture
from scripts.review_links.save_receipts import Done, NotDone, Partly
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_console_tune import publish_fixture_limit
from scripts.review_links.test_images import ImagesFixture
from scripts.review_links.test_page_question import question_outcome
from scripts.message import send_result


BEFORE_SAVE = NotDone()


def repeat(test: TestCase, server: serve.ReviewLinksServer, path: str, body: str,
           record: Callable[[], object], *, messages: int = 0, refusal: int = 200,
           prepare: Callable[[], None] = lambda: None, finish: Callable[[], None] = lambda: None,
           pending: bool = False, prior: save_receipts.Receipt = BEFORE_SAVE, kept_button: str = "") -> Done:
    """Run the handler synchronously so each delivery ends before the next send."""
    attempt = uuid4().hex
    headers = {"Origin": f"http://127.0.0.1:{server.server_port}", "Connection": "close",
               "Content-Type": "application/json" if body.startswith("{") else "application/x-www-form-urlencoded"}
    if path in serve.CARD_SAVE_PATHS:
        headers[review_page.SAVE_ATTEMPT_HEADER] = attempt

    def receipt() -> save_receipts.Receipt:
        return save_receipts.check(path, headers, body.encode(), attempt)

    deliveries: list[save_receipts.Receipt] = []
    recipients: list[str] = []

    def send(recipient: str, *_args: object, **options: str) -> None:
        recipients.append(recipient)
        if pending:
            deliveries.append(receipt())
        if path == go_ledger.GO_NO_PATH and options.get("recipient_key") == OWNER.id:
            # The transport records the team's acceptance in the private staff file.
            owner = replace(OWNER, kind="test_showrunner", delivery_receipts={options["key"]: datetime.now(UTC)})
            with open(os.environ["STAFF_FILE"], "w") as stream:
                json.dump({"schema": 1, "rows": [row.to_json() for row in (MORTY, DWIGHT, owner, OTHER)]}, stream)

    def ask(_recipient: staff.StaffId, _message: str, _identity: str) -> tuple[send_result.ConfirmedSendOutcome, str]:
        if pending:
            deliveries.append(receipt())
        return question_outcome()

    def post(expected: int) -> dict[str, object]:
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(TEST_HANG_GUARD_SECS)
            peer.settimeout(TEST_HANG_GUARD_SECS)
            connection = HTTPConnection("127.0.0.1", server.server_port)
            connection.sock = client
            connection.request("POST", path, body.encode(), headers)
            server.finish_request(peer, ("127.0.0.1", 12345))
            with connection.getresponse() as response:
                data = response.read()
                test.assertEqual(response.status, expected, data[:500])
            finish()
            return cast(dict[str, object], json.loads(data)) if expected == 200 else {}

    with (patch.object(server, "verified_tailscale_address", server.bound_address),
          patch.object(change_page, "send_message", side_effect=send),
          patch.object(change_page, "send_question", side_effect=ask) as questions):
        test.assertEqual(receipt(), prior)
        prepare()
        if path == go_ledger.GO_NO_PATH and isinstance(prior, Partly):
            headers[send_hold.REPLAY_HEADER] = "1"
            headers[send_hold.REQUEST_HEADER] = send_hold.new_hold_id()
        live = post(200)
        _ = headers.pop(send_hold.REPLAY_HEADER, None)
        _ = headers.pop(send_hold.REQUEST_HEADER, None)
        completed = receipt()
        first = record()
        before = len(recipients) + questions.call_count
        test.assertEqual(before, messages)
        test.assertEqual(len(set(recipients)), len(recipients), recipients)
        if kept_button or path == go_ledger.GO_PATH:
            headers[send_hold.REQUEST_HEADER] = send_hold.new_hold_id()
        again = post(refusal)
        if kept_button:
            test.assertIs(again.get("applied"), False, again)
            test.assertEqual(again["action"], kept_button)
            test.assertEqual(len(recipients), messages + 1)
            note = unapplied_saves.find(server.store_folder, headers[send_hold.REQUEST_HEADER])
            assert isinstance(note, unapplied_saves.Note)
            current = list_records.load(note.keeper, note.identity)
            notice = the_list.feedback_requests(current)[note.request]
            test.assertEqual((notice.action, notice.state), ("not-applied", "sent"))
            test.assertIn(kept_button, notice.words)
            test.assertEqual(notice.recipient, current.producer)
            producer = staff.snapshot().by_id(current.producer)
            assert producer is not None
            test.assertEqual(recipients[-1], f"staff:{producer.id}")
        else:
            test.assertEqual(len(recipients) + questions.call_count, messages)
        test.assertEqual(record(), first)
        if pending:
            test.assertIn(Partly("owner-message"), deliveries)
        result = receipt()
        test.assertEqual(completed, result)
        test.assertIsInstance(result, Done)
        assert isinstance(result, Done)
        test.assertEqual(result.status, 200)
        if path in serve.CARD_SAVE_PATHS:
            test.assertEqual(result.response, again)
        else:
            fields = cast(dict[str, object], json.loads(json.dumps(result.response)))
            for key, value in fields.items():
                if key == "delivery_pending":
                    test.assertFalse(value)
                elif key == "detail_unavailable":
                    test.assertTrue(value)
                elif key == "words_delivery" and "delivery" in live:
                    test.assertEqual(value, "delivered")
                elif key == "answered_at":
                    test.assertIsInstance(value, float)
                else:
                    test.assertEqual(live[key], value, key)
        test.assertEqual(receipt(), result)
        return result


class ReceiptTests(ListPageFixture):
    @cached_property
    def server(self) -> serve.ReviewLinksServer:
        return self.enterContext(
            started_review_server(("127.0.0.1", 0), self.root / "reviews"))

    def save(self, fields: dict[str, str], messages: int = 0, *, refusal: int = 200,
             prepare: Callable[[], None] = lambda: None, pending: bool = False) -> Done:
        def records() -> object:
            return tuple(the_list.records(MORTY.id, include_closed=True)), staff.snapshot().by_id(MORTY.id)

        result = repeat(self, self.server, studio_page.PAGE_PATH, urlencode(fields), records, messages=messages,
                        refusal=refusal, prepare=prepare, pending=pending)
        self.assertEqual(save_receipts.check(list_page.PAGE_PATH, {}, urlencode(fields).encode(), ""), result)
        return result

    def test_moved_browser_receipt_uses_the_request(self) -> None:
        item, page, status = self.linked_change_records()
        page = replace(page, rows=("C1",))
        words = "Which layout?"
        key = "sdlc/C1"
        request = send_hold.new_hold_id()
        with patch.object(change_review, "_commit"):
            change_review.record_review_log(page.review_list, "C1", "question: " + words, page.production,
                                            feedback_request_id=request)
        original = page.review_list.read_bytes()
        history = change_move.read(key, page.review_list, item, staff.snapshot())
        change_move.save(MORTY.id, item.id, history, NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        path = f"/{change_page.CONSOLE_FOLDER}/changes.html"
        fields = {"row": key, "outcome": "question", "feedback": words}

        def receipt(identity: str) -> save_receipts.Receipt:
            return save_receipts.decide(status.root, path, fields, key, identity, "", 1.0).receipt

        with status.locked():
            _ = status.ask_locked(page, "C1", status.slots(page, "C1"), words, (OWNER.id,), "question",
                                  question_id=request)
        self.assertEqual(receipt(request), Partly("owner-message"))
        self.assertIsInstance(receipt(send_hold.new_hold_id()), NotDone)
        self.assertTrue(status.answer_question(page, "C1", request, "Desktop."))
        self.assertEqual(receipt(request), Done({"answer": ""}))
        saved = list_records.load(MORTY.id, item.id)
        pair, = saved.filed_exchanges
        self.assertEqual(pair.question, words)
        self.assertEqual(page.review_list.read_bytes(), original)

    def test_recovery_requires_the_saved_typed_words_flag_after_an_alert(self) -> None:
        root = self.root / "reviews"
        server = self.server
        old = list_records.PageFeedback("a" * 32, "Old words", state="alerted", alerted_to=OWNER.name,
                                        recipient=MORTY.id, origin=list_records.PageNoticeOrigin.STUDIO)
        repair = replace(old, request="b" * 32, action=list_records.ReportVerdict.NOT_FIXED)
        typed = replace(old, request="c" * 32, words="New words", typed_words=True, failed_recipients=(MORTY.id,))
        item = self.add("Check the report")
        entries = tuple(list_records.ItemChange(NOW, notice, list_records.PAGE_SOURCE) for notice in (old, repair, typed))
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(item, log=(*item.log, *entries)))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            list_page.recover_pending(root, send_notice=server.deliver_list_notice)
            server.resend_list_words()
            sent.assert_called_once()
            self.assertIn(typed.words, cast(str, sent.call_args.args[2]))
            saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))
            self.assertEqual((saved[old.request], saved[repair.request], saved[typed.request].state), (old, repair, "sent"))
            _ = server.deliver_list_notice(list_page.ListFeedbackDelivery(MORTY.id, item.id, old.request))
            sent.assert_called_once()
            outcome = server.deliver_repair(list_page.RepairFeedbackDelivery(MORTY.id, item.id, repair.request))
            self.assertIsInstance(outcome, change_page.DeliveryConfirmed)
            self.assertEqual(sent.call_count, 2)
            self.assertIn(repair.words, cast(str, sent.call_args.args[2]))

    def post_studio_action(self, fields: dict[str, str], replay: bool) -> None:
        server = self.server
        headers = {"Origin": f"http://127.0.0.1:{server.server_port}", "Connection": "close",
                   "Content-Type": "application/x-www-form-urlencoded"}
        if replay:
            headers[send_hold.REPLAY_HEADER] = "1"
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(TEST_HANG_GUARD_SECS)
            peer.settimeout(TEST_HANG_GUARD_SECS)
            connection = HTTPConnection("127.0.0.1", server.server_port)
            connection.sock = client
            connection.request("POST", studio_page.PAGE_PATH, urlencode(fields), headers)
            server.finish_request(peer, ("127.0.0.1", 12345))
            with connection.getresponse() as response:
                self.assertEqual(response.status, 200, response.read()[:500])

    def test_mark_read_clears_the_fault_only_after_separate_words_arrive(self) -> None:
        server = self.server
        cases: tuple[tuple[str, change_page.DeliveryOutcome | OSError], ...] = (
            ("confirmed", change_page.DeliveryConfirmed()),
            ("refused", change_page.FailedDelivery("attempt", self.root, "row", "Offline")),
            ("unconfirmed", change_page.DeliveryUnconfirmed()),
            ("error", OSError("Offline")),
            ("absent", change_page.DeliveryConfirmed()),
        )
        for replay in (False, True):
            for result, outcome in cases:
                with self.subTest(replay=replay, result=result):
                    item = self.add("Check totals")
                    fields = self.fields(item, "read", words="" if result == "absent" else "Check totals.")
                    with (patch.object(server, "verified_tailscale_address", server.bound_address),
                          patch.object(server, "deliver_list_notice", side_effect=[outcome]) as send,
                          patch.object(serve.ReviewLinksHandler, "clear_review_save_fault") as clear):
                        self.post_studio_action(fields, replay)
                    self.assertEqual(send.call_count, int(result != "absent"))
                    self.assertEqual(clear.call_count, int(result in ("confirmed", "absent")))

    def test_studio_words_retry_only_the_missing_recipient(self) -> None:
        server = self.server
        for action, replay, result in (("read", False, "failed"), ("read", True, "sent"),
                                       ("unpause", True, "pending"),
                                       ("park", False, "sent"), ("park", True, "failed")):
            with self.subTest(action=action, replay=replay):
                mark = list_records.ItemMark.PAUSED if action == "unpause" else list_records.ItemMark.NEEDS_ME
                item = self.add("Check totals", marks=frozenset({mark}))
                choice = action != "read" or replay
                if choice:
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id,
                        what="Which date?", why="We need a date.", config=False, requester=MORTY.id, source=MORTY.name,
                        details=list_records.ChoiceDetails(("Today", "Tomorrow"), "We set the date."))
                    item = list_records.load(MORTY.id, item.id)
                fields = self.fields(item, action, words="Check the totals.", until="delivered" if action == "park" else "")
                attempts: list[str] = []

                def send(person: staff.StaffId, _sender: str, words: str, *, key: str) -> change_page.DeliveryOutcome:
                    self.assertIn("Check the totals.", words)
                    if person == MORTY.id:
                        attempts.append(key)
                        if len(attempts) == 1 or len(attempts) == 2 and result == "failed":
                            raise OSError("Offline")
                        if len(attempts) == 2 and result == "pending":
                            return change_page.DeliveryUnconfirmed()
                    return change_page.DeliveryConfirmed()

                with (patch.object(server, "verified_tailscale_address", server.bound_address),
                      patch.object(change_page, "send_to_staff", side_effect=send) as messages,
                      patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
                    self.post_studio_action(fields, replay)
                    self.assertEqual(len(attempts), 1)
                    server.resend_list_words()
                    self.assertEqual(attempts, [attempts[0]] * 2)
                    saved = list_records.load(MORTY.id, item.id)
                    notice = the_list.action_words_notice(saved, fields["request"])
                    assert isinstance(notice, list_records.PageFeedback)
                    self.assertEqual(notice.failed_recipients, () if result == "sent" else (MORTY.id,))
                    self.assertEqual(bool(list(list_page.unconfirmed_list_words(saved))), result != "sent")
                    server.resend_list_words()
                    self.assertEqual(len(attempts), 2 if result == "sent" else 3)
                    self.assertEqual(sum(call.args[0] == OWNER.id for call in messages.call_args_list), int(choice))
                    alert.assert_called_once()
                    self.assertFalse(list(list_page.unconfirmed_list_words(list_records.load(MORTY.id, item.id))))

    def test_list_saves_and_owner_messages(self) -> None:
        for action, words, count in (("tell", "Please check.", 1), ("edit-title", '["First","Second"]', 0),
                                     ("edit-description", "A description", 0), ("add-tag", "work", 0),
                                     ("remove-tag", "work", 0), ("remove", "Finished", 1), ("park", "Later", 1)):
            with self.subTest(action=action):
                item = self.add("First")
                if action == "edit-description":
                    words = json.dumps([the_list.item_description(item), words])
                if action == "remove-tag":
                    item = the_list.add_tag(MORTY.id, item.id, list_records.Tag(words), source=list_records.PAGE_SOURCE)
                fields = self.fields(item, action, words=words, until="2035-01-01" if action == "park" else "")
                _ = self.save(fields, count, pending=bool(count))
                saved = list_records.load(MORTY.id, item.id)
                if action == "tell":
                    self.assertEqual(list(the_list.feedback_requests(saved)), [fields["request"]])
                if action == "park":
                    retry = {**fields, "action": "retry-words"}
                    _ = repeat(self, self.server, studio_page.PAGE_PATH, urlencode(retry),
                               lambda: list_records.load(MORTY.id, item.id),
                               prior=Done({"words_receipt": True, "words_delivery": "delivered"}))

    def test_queue_receipts_and_start_steps(self) -> None:
        item = self.add("A queued item", list_records.ItemState.NEW)
        other = self.add("Another item", list_records.ItemState.NEW)
        _ = the_list.queue_item(MORTY.id, other.id, top=False, source=list_records.PAGE_SOURCE)
        for action in ("queue-top", "queue-bottom", "queue-move", "queue-start"):
            with self.subTest(action=action):
                fields = self.fields(list_records.load(MORTY.id, item.id), action,
                                     words=other.id if action == "queue-move" else "")

                def interrupt() -> None:
                    _ = the_list.start_item(MORTY.id, item.id, {}, source=list_records.PAGE_SOURCE)
                    self.assertEqual(save_receipts.check(studio_page.PAGE_PATH, {}, urlencode(fields).encode(), ""),
                                     Partly("feedback"))

                start = action == "queue-start"
                result = self.save(fields, int(start), prepare=interrupt if start else lambda: None, pending=start)
                self.assertEqual(result, Done({"state": "saved", "delivery_pending": False}))

    def test_new_model_actions(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.add("A bug", list_records.ItemState.NEW, item_type=list_records.ItemType.BUG)
        for action, words, count in (("choose-mockup", "none", 0), ("add-to-queue", "", 0), ("work-on-now", "", 1)):
            with self.subTest(action=action):
                fields = self.fields(list_records.load(MORTY.id, item.id), action, words=words)
                _ = self.save(fields, count)
                current = list_records.load(MORTY.id, item.id)
                if action != "choose-mockup":
                    # A stop left the queue without this action.
                    with queue_order.locked(OWNER.id):
                        queue_order.write(OWNER.id, () if action == "add-to-queue" else (item.id,))
                    self.assertEqual(save_receipts.check(studio_page.PAGE_PATH, {}, urlencode(fields).encode(), ""),
                                     NotDone())
                    with queue_order.locked(OWNER.id):
                        queue_order.write(OWNER.id, (item.id,) if action == "add-to-queue" else ())
                self.assertEqual(list_records.load(MORTY.id, item.id), current)
        question = the_list.ask_question(MORTY.id, item.id, OWNER, "Which view?", waits=False, request="view")
        fields = self.fields(list_records.load(MORTY.id, item.id), "answer-question",
                             question_id=question.question_id, answer="words", words="The wide view.")
        _ = self.save(fields, 1)
        asked = self.answered_list_question()
        fields = self.fields(asked, "turn-into", target="Task", assignee_id=DWIGHT.id)
        _ = self.save(fields, 2)

    def test_choice_answer(self) -> None:
        item = self.add("Choose the view")
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.CHOICE, target=OWNER.id,
                               what="Which view?", details=list_records.ChoiceDetails(("Wide", "Narrow"), "Build it."),
                               why="Two views fit.", config=False, requester=MORTY.id, source="morty").ask
        token = list_page.signed_token(list_page.form_secret(self.server.root), MORTY.id, item.id,
                                       go_ledger.token_prefix(ask.ask_id))
        fields = dict(id=item.id, keeper=str(MORTY.id), ask=ask.ask_id, token=token,
                      page=list_page.PAGE_PATH, words="", answer="Wide")
        result = repeat(self, self.server, go_ledger.GO_PATH, urlencode(fields),
                        lambda: list_records.load(MORTY.id, item.id).asks, messages=2)
        answered, = list_records.load(MORTY.id, item.id).asks
        self.assertEqual(go_ledger.read(self.server.root, answered.go_id)["sent"], {OWNER.id: True, MORTY.id: True})
        self.assertEqual(result.response["saved_answer"], "Wide")
        other = urlencode({**fields, "answer": "Narrow"}).encode()
        self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, other, ""), NotDone())

    def test_go_and_no(self) -> None:
        _ = write_config_fixture(conf.path("staff"), "delivery_receipt_days=7\n")
        for path, words, interrupted in ((go_ledger.GO_PATH, "", False), (go_ledger.GO_PATH, "Check it.", False),
                                         (go_ledger.GO_NO_PATH, "", False), (go_ledger.GO_NO_PATH, "", True)):
            with self.subTest(path=path, words=words, interrupted=interrupted):
                item = self.add("Check the change")
                ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                       what="Merge", why="The change needs Go.", config=False,
                                       requester=MORTY.id, source="morty")
                token = list_page.signed_token(list_page.form_secret(self.server.root), MORTY.id, item.id,
                                               go_ledger.token_prefix(ask.ask_id))
                fields = dict(id=item.id, keeper=str(MORTY.id), ask=ask.ask_id, token=token,
                              page=list_page.PAGE_PATH, words=words)
                body = urlencode(fields)

                def saved() -> object:
                    current = list_records.load(MORTY.id, item.id)
                    closed, = current.asks
                    return current.asks, current.state, go_ledger.read(self.server.root, closed.go_id) if closed.go_id else None

                go = path == go_ledger.GO_PATH
                if interrupted:
                    _ = list_page.save_go_no(self.server.root, body)
                _ = repeat(self, self.server, path, body, saved, messages=2 if go else 1,
                           kept_button="" if go else "No", pending=True,
                           prior=Partly("owner-message") if interrupted else BEFORE_SAVE)
                other = go_ledger.GO_NO_PATH if go else go_ledger.GO_PATH
                self.assertEqual(save_receipts.check(other, {}, body.encode(), ""), NotDone())
                if words:
                    key = send_hold.new_hold_id()
                    self.assertIsInstance(save_receipts.check(path, {}, body.encode(), key), Done)
                    with self.assertRaises(ValueError):
                        _ = list_page.save_go(self.server.root, self.server.root, body + "More", "localhost",
                                              go_id=send_hold.action_id(key))
                for mode in ("status", "retry") if go else ("status",):
                    _ = repeat(self, self.server, path, body + "&delivery-mode=" + mode, saved,
                               prior=Done({"words_receipt": True, "words_delivery": "delivered"}))

    def test_kept_receipt_checks_the_message(self) -> None:
        for mismatch in ("action", "words", "recipient"):
            with self.subTest(mismatch=mismatch):
                item = self.add("Keep the comment")
                request = send_hold.new_hold_id()
                form = self.fields(item, "tell", words="Include the reason.")
                body = urlencode(form)
                note = unapplied_saves.keep(self.server.root, parse_qs(body), request, "Tell", "Closed.", NOW)
                message = note.feedback()
                if mismatch == "action":
                    message = replace(message, action="tell")
                elif mismatch == "words":
                    message = replace(message, words="Another message")
                else:
                    message = replace(message, recipient=OTHER.id)
                _ = the_list.save_feedback(note.keeper, note.identity, message)
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                    list_page.deliver(review_actions.ListFeedbackDelivery(note.keeper, note.identity, note.request))
                saved = the_list.feedback_requests(list_records.load(note.keeper, note.identity))[note.request]
                self.assertEqual(saved.state, "sent")
                self.assertEqual(save_receipts.check(studio_page.PAGE_PATH, {}, body.encode(), request), Partly("not-applied"))

    def test_held_go_recovers_only_its_own_messages(self) -> None:
        item = self.add("Give Go once")
        ask = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                               what="Merge", why="The change needs Go.", config=False,
                               requester=MORTY.id, source="morty")
        root = self.server.root
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
        body = urlencode(dict(id=item.id, keeper=str(MORTY.id), ask=ask.ask_id, token=token, page=list_page.PAGE_PATH))
        key = send_hold.new_hold_id()
        go_id, _ = list_page.save_go(root, root, body, "localhost", go_id=send_hold.action_id(key))
        self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, body.encode(), key), Partly("owner-message"))
        self.assertEqual(save_receipts.check(go_ledger.GO_PATH, {}, body.encode(), send_hold.new_hold_id()), NotDone())
        self.assertEqual(list_page.save_go(root, root, body, "localhost", go_id=uuid4().hex)[0], go_id)
        with self.assertRaisesRegex(the_list.ActionChanged, "Retry with the words saved"):
            _ = list_page.save_go(root, root, body + "&words=Wait+for+the+tests", "localhost", go_id=uuid4().hex)
        with self.assertRaisesRegex(the_list.ActionChanged, "no longer open"):
            _ = list_page.save_go_no(root, body)
        old = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id, what="Push",
                               why="The push needs Go.", config=False, requester=MORTY.id, source="morty")
        the_list.withdraw_ask(MORTY.id, item.id, old.ask_id, "Done elsewhere.", caller=MORTY)
        token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(old.ask_id))
        with self.assertRaisesRegex(the_list.ActionChanged, "no longer open"):
            _ = list_page.save_go(root, root, urlencode(dict(id=item.id, keeper=str(MORTY.id), ask=old.ask_id, token=token,
                                                             page=list_page.PAGE_PATH)), "localhost", go_id=uuid4().hex)
        with (patch.object(change_page, "send_message") as send,
              patch.object(the_list, "give_go", wraps=the_list.give_go) as answer):
            again, _ = list_page.save_go(root, root, body, "localhost", go_id=go_id)
            self.assertEqual(again, go_id)
            _ = list_page.deliver_go(root, again)
            answer.assert_not_called()
            self.assertEqual(send.call_count, 2)
        self.assertIsInstance(save_receipts.check(go_ledger.GO_PATH, {}, body.encode(), key), Done)

    def test_work_item_conversions(self) -> None:
        for kind in the_list.WorkItemKind:
            with self.subTest(kind=kind):
                key = "submission/question/" + kind.lower()
                exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                    list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, OTHER.id,
                    list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD))
                with the_list.lock_exchange_source(key) as source:
                    row = the_list.file_exchanges(source, (exchange,), exchange.question,
                        linked=the_list.NextNumber.AVAILABLE, owner=OTHER.id, members=staff.snapshot())
                item = list_records.load(row.keeper, f"L{row.number}")
                task = kind is the_list.WorkItemKind.TASK
                fields = self.fields(item, "work-item-" + kind.lower())
                if task:
                    fields["assignee_id"] = DWIGHT.id
                _ = self.save(fields, int(task), refusal=400)
                work = list_records.load(row.keeper, item.id)
                self.assertEqual(work.state, list_records.ItemState.WORKING)
                self.assertEqual(work.filed_exchanges, item.filed_exchanges)

    def test_list_log_after_restart(self) -> None:
        item = self.add("Read the saved actions")
        other = self.add("Earlier")
        unlink = ""
        for action, data in (("link-item", [other.number, "related"]), ("link-order", [other.number, "after"]),
                             ("start-delay", [0, 2]), ("unlink-item", [other.number, list[int](), "after"]),
                             ("undo-unlink-item", list[int]())):
            with self.subTest(action=action):
                fields = self.fields(list_records.load(MORTY.id, item.id), action, words=unlink or json.dumps(data))
                _ = self.save(fields)
                if action == "unlink-item":
                    unlink = fields["request"]
                self.assertEqual(save_receipts.check(studio_page.PAGE_PATH, {},
                    urlencode({**fields, "request": uuid4().hex}).encode(), ""), NotDone())
        first, second = self.add("First"), self.add("Second")
        _ = self.save(self.fields(first, "sequence-add", words=json.dumps([second.number, "after", [first.number]])))
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([first.number, [link.fields() for link in links.group(second.number)]])
        _ = self.save(self.fields(list_records.load(MORTY.id, second.id), "sequence-unlink", words=words))

    def test_schedules_and_reports(self) -> None:
        write_session_retries_fixture(self.root / "config")
        for action in ("unschedule", "start-now"):
            with self.subTest(action=action):
                item = self.add("Schedule")
                _ = self.save(self.fields(item, "schedule", until="2035-01-01T14:00:00+00:00",
                                         schedule_words="Check the page."))
                _ = self.save(self.fields(list_records.load(MORTY.id, item.id), action))
        for action in ("works", "not works"):
            with self.subTest(action=action):
                item = self.file_repaired_report("Check the menu")
                failed = action == "not works"
                fields = self.fields(item, action, words="The check failed." if failed else "")
                result = self.save(fields, 2 if failed else 0, pending=failed)
                if failed:
                    self.assertEqual(result.response["not_fixed_receipt"],
                                     {"request": fields["request"], "state": "delivered"})

    def test_question_and_priority(self) -> None:
        item = self.add("A question")
        words = "Is it ready?" + "a" * 10001
        _ = self.save(self.fields(item, "question", words=words), 1, pending=True)
        question, = list_records.load(MORTY.id, item.id).questions
        self.assertEqual(question.words, words)
        for words in ("", "Start here."):
            with self.subTest(words=words):
                priority = self.add("Priority")
                _ = self.save(self.fields(priority, "top", words=words), int(bool(words)))
                producer = staff.snapshot().by_id(priority.producer)
                assert producer is not None and isinstance(producer.top_item, staff.TopItem)
                request, token = list_page.signed_item_request(list_page.ListRecord(MORTY.id, priority),
                    list_page.form_secret(self.server.root), priority=producer.top_item.revision)
                _ = self.save(self.fields(priority, "clear-top", request=request, token=token))

    def test_read_and_resume(self) -> None:
        item = self.add("Pause")
        paused = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
        _ = self.save(self.fields(paused, "unpause"), 1)
        _ = self.save(self.fields(self.answered_list_question(), "read"))
        parked = self.add("Park")
        _ = self.save(self.fields(parked, "park", until="2035-01-01"), 1)
        _ = self.save(self.fields(list_records.load(MORTY.id, parked.id), "unpark"), 1)
        delivered = self.file_repaired_report("Check the delivery")
        key = list_page.ListRecord(MORTY.id, delivered).delivery_key
        path = studio_page.PAGE_PATH + "?" + list_page.DELIVERED_SEEN_QUERY
        body = json.dumps({"keys": [key], "token": self.server.new_item_token})
        _ = repeat(self, self.server, path, body, lambda: list_page.delivered_seen(self.server.root))
        self.assertEqual(list_page.delivered_seen(self.server.root), frozenset({key}))


class PauseReceiptTests(StaffTestCase):
    def test_pause_receipt_requires_the_worker_stop(self) -> None:
        from scripts.agents import restart, shutdown
        from scripts.herdr import herdr
        from scripts.herdr.test_worker_panes import PaneWorld

        _ = self.enterContext(private_publication_peer(self.root))

        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id,
                                  worktree=staff.PresentWorktree("natedev", self.root))
        child = fixture_member("worker", name="impl", parent=director.id)
        world = PaneWorld()
        world.setup(self)
        world.add(director, "w1:p0")
        world.add(child, "w1:p1")
        with (patch.object(shutdown, "local_machine", return_value="natedev"),
              patch.object(shutdown, "other_machine", return_value="mac"),
              patch.object(herdr, "reboot_lock", side_effect=ExitStack),
              patch.object(restart, "stop_row", side_effect=world.stop),
              patch.object(pause_actions, "local_machine", return_value="natedev"),
              patch.dict(os.environ, REVIEW_LINKS_ROOT=str(self.root)),
              patch.object(shutdown, "_message", return_value={"kind": "sent"}),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            body = json.dumps({"target": director.id, "verb": "pause"}).encode()
            key = send_hold.new_hold_id()
            _ = staff.pause(director.id, "maintenance")
            self.assertEqual(save_receipts.check(pause_actions.PATH, {}, body, key), send_hold.NotDone())
            self.assertEqual(shutdown.main(["pause", director.name, "--why", "maintenance"]), 0, errors.getvalue())
            self.assertEqual(save_receipts.check(pause_actions.PATH, {}, body, key),
                             send_hold.Done({"state": "done", "members": {director.id: False}}))
        self.assertEqual(world.stops, [child.current_session])


class ServerReceiptTests(ReviewLinksServerFixture):
    def test_recovery_reads_build_and_change_receipts(self) -> None:
        root = self.server.root
        run = kill_action.OutsideKillCandidate(17, "123", "test.py")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                               "test, worker", "test", "worker")
        actions = kill_action.KillActions(root, lambda _: {run.reference: target})
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_merge_targets", return_value={}),
              patch.object(kill_action, "live_ci_targets", return_value={}),
              patch.object(kill_action, "live_gate_targets", return_value={}),
              patch.object(kill_action, "stop_outside_tree", return_value=kill_action.OutsideProcessSurvived(17))):
            offers, _ = actions.options(15)
            offer = offers[run.reference]
            result = actions.stop(run.reference, offer["handle"], "", offer["kill_number"])
        self.assertNotIsInstance(result, kill_action.NoStopRoute)
        form = urlencode({"reference": run.reference, "kill_number": offer["kill_number"]}).encode()
        self.assertEqual(save_receipts.check(kill_action.PATH, {}, form, ""), Done({"result": result}))
        self.assertIsInstance(save_receipts.check(kill_action.PATH, {}, form + b"1", ""), NotDone)
        case = self.review_fixture(changes=1)
        path = f"/{change_page.CONSOLE_FOLDER}/changes.html"
        body = case.body("page-owner/C1", "question", "Which layout?").encode()
        with patch.dict(os.environ, REVIEW_LINKS_ROOT=str(case.root)):
            self.assertIsInstance(save_receipts.check(path, {}, body, ""), NotDone)
            page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "")
            first = case.status.ask(page, "C1", "Which layout?")
            assert isinstance(first, change_page.QuestionDelivery)
            self.assertTrue(case.status.answer_question(page, "C1", first.question_id, "Desktop."))
            self.assertEqual(save_receipts.check(path, {}, body, ""), Done({"answer": ""}))
            self.assertIsInstance(save_receipts.check(path, {}, body + b"More", ""), NotDone)
            key = send_hold.new_hold_id()
            holds = send_hold.Holds(case.root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", 0))
            with holds.direct(path, {}, body, key) as direct:
                assert isinstance(direct, send_hold.DirectSave)
                self.assertIsInstance(save_receipts.check(path, {}, body, key), NotDone)
                _ = case.status.ask(page, "C1", "Which layout?")
                self.assertEqual(save_receipts.check(path, {}, body, key), Done({"answer": ""}))
                direct.result = send_hold.HeldResponse(200, "application/json", b'{"answer":""}')

    def test_a_change_press_runs_one_time_after_damage_to_its_file(self) -> None:
        for outcome in ("validate", "question", "feedback"):
            # The server can stop after the action and before the line of its result.
            for logged in (False, True):
                with self.subTest(outcome=outcome, logged=logged):
                    self.check_a_damaged_change_press(outcome, logged=logged)

    def check_a_damaged_change_press(self, outcome: str, *, logged: bool) -> None:
        case = self.review_fixture(changes=1)
        path = f"/{change_page.CONSOLE_FOLDER}/changes.html"
        body = case.body("page-owner/C1", outcome, "Check the layout.").encode()
        runs: list[bytes] = []

        def apply(_path: str, _headers: object, form: bytes) -> send_hold.HeldResponse:
            runs.append(form)
            if len(runs) == 1:
                _ = review_page.submit(case.root, form.decode(), case.status)
            return send_hold.HeldResponse(200, "application/json", b'{"answer": ""}')

        with patch.dict(os.environ, REVIEW_LINKS_ROOT=str(case.root)), redirect_stderr(StringIO()):
            holds = serve.StudioSendHolds(case.root / send_hold.HOLD_FOLDER, apply)
            self.addCleanup(holds.stop_if_idle)
            key = send_hold.new_hold_id()
            for _ in range(2):
                _ = holds.hold(path, {}, body, 0, request_id=key, immediate=True)
                result = holds.result(key, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse)
                self.assertEqual((result.status, cast(object, json.loads(result.body))), (200, {"answer": ""}))
                self.assertEqual(runs, [body])
                _ = (case.root / send_hold.HOLD_FOLDER / f"{key}.json").write_text("not json")
                if not logged:
                    log = case.root / save_log.FILE
                    _ = log.write_text(log.read_text().splitlines(keepends=True)[0])

    def test_zero_undo_stores_the_request_before_the_action(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Save immediately", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        key = send_hold.new_hold_id()
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        fields = dict(keeper=keeper.id, id=item.id, request=request, token=token, action="add-tag", words="work", until="")
        body = urlencode(fields).encode()
        headers = {send_hold.REQUEST_HEADER: key, send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        self.server.verified_tailscale_address = self.server.bound_address
        with patch.object(self.server.send_holds, "_write", side_effect=OSError("Full disk")):
            status, _, reply = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
            self.assertEqual((status, reply["code"]), (503, "console_down"))
        self.assertEqual(list_records.load(keeper.id, item.id), item)
        status, _, reply = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
        self.assertEqual(status, 200, reply)
        self.assertIn(list_records.Tag("work"), list_records.load(keeper.id, item.id).tags)
        self.assertEqual(self.held_result(f"{send_hold.HOLD_PATH}/{key}")[::2], (status, reply))

    def press_fixture(self) -> list_records.ListItem:
        """Add an item that a press can save at once. Its messages go to no agent."""
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        _ = self.enterContext(patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed(True)))
        _ = self.enterContext(patch.object(review_link, "review_root", return_value=self.root))
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        return self.pressed_item()

    def pressed_item(self) -> list_records.ListItem:
        return the_list.add(self.configure_list_keeper().id, "Fix the view", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})

    def owned_item(self, changes: the_list.ItemChanges) -> list_records.ListItem:
        keeper = self.configure_list_keeper()
        return the_list.add(keeper.id, "Fix the view", owner=keeper.id, source="nate", changes=changes)

    def work_item(self) -> list_records.ListItem:
        """Add a New item that Top, Work on now and the queue buttons can start."""
        list_settings.write_model(list_records.folder(self.configure_list_keeper().id), list_settings.Model.NEW)
        return self.owned_item({"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.NEW})

    def press(self, item: list_records.ListItem, action: str, words: str = "", until: str = "", **schedule: str) -> bytes:
        """Return the form of one press."""
        producer = staff.authority_snapshot().by_id(item.producer)
        assert producer is not None
        shown = producer.top_item.revision if isinstance(producer.top_item, staff.TopItem) else list_page.NoSignedPriority.ABSENT
        request, token = list_page.signed_item_request(list_page.ListRecord(item.producer, item),
                                                       list_page.form_secret(self.root), priority=shown)
        return urlencode(dict(keeper=item.producer, id=item.id, request=request, action=action, words=words,
                              until=until or ("2099-12-02" if action == "park" else ""), token=token, **schedule)).encode()

    def send_press(self, key: str, body: bytes, *older: str, undo: bool = False) -> tuple[int, dict[str, object]]:
        headers = {send_hold.REQUEST_HEADER: key, "X-Save-Older": " ".join(older),
                   "Content-Type": "application/x-www-form-urlencoded", **({send_hold.HOLD_HEADER: "1"} if undo else {})}
        status, _, reply = self.held_http("POST", studio_page.PAGE_PATH, body, headers=headers)
        return status, reply

    def shown_state(self, item: list_records.ListItem) -> tuple[object, ...]:
        saved = list_records.load(item.producer, item.id)
        producer = staff.authority_snapshot().by_id(item.producer)
        assert producer is not None
        return saved.state, saved.parked_until, saved.schedule, saved.tags, producer.top_item

    def apply_press(self, body: bytes, *older: str) -> str:
        key = send_hold.new_hold_id()
        status, reply = self.send_press(key, body, *older)
        self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
        return key

    def check_replaced(self, item: list_records.ListItem, older: bytes, newer: bytes, note: str | None) -> None:
        """Send the older press after the newer press applied. `note` has the words of its note. None means no note."""
        late = send_hold.new_hold_id()
        _ = self.apply_press(newer, late)
        state = self.shown_state(item)
        notices = list(the_list.feedback_requests(list_records.load(item.producer, item.id)))
        status, reply = self.send_press(late, older)
        self.assertEqual((status, reply.get("kept"), reply.get("applied")), (200, True, False), reply)
        self.assertEqual(self.send_press(late, older), (status, reply))
        self.assertEqual(self.shown_state(item), state)
        saved = unapplied_saves.find(self.root, late)
        if note is None:
            self.assertIs(saved, unapplied_saves.NoNote.ABSENT)
            self.assertNotIn("reason", reply)
            self.assertEqual(list(the_list.feedback_requests(list_records.load(item.producer, item.id))), notices)
        else:
            assert isinstance(saved, unapplied_saves.Note)
            self.assertEqual(saved.words, note)

    def restart_holds(self) -> None:
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        recovered = serve.StudioSendHolds(self.root / send_hold.HOLD_FOLDER,
                                          send_hold.replay_to(self.server.bound_address, self.port))
        self.server.send_holds = recovered
        self.addCleanup(recovered.stop_if_idle)
        recovered.recover()

    def test_late_older_press_does_not_replace_a_newer_press(self) -> None:
        _ = self.press_fixture()
        presses = (("park", "park", "unpark", ""), ("park", "unpark", "park", ""), ("", "park", "remove", ""),
                   ("", "add-tag", "remove-tag", "work"), ("top", "top", "clear-top", ""), ("top", "clear-top", "top", ""))
        for (first, older, newer, tag), words in product(presses, ("", "Keep these words.")):
            with self.subTest(older=older, newer=newer, words=words):
                item = self.pressed_item()
                if first:
                    _ = self.apply_press(self.press(item, first))
                self.check_replaced(item, self.press(item, older, tag or words), self.press(item, newer, tag),
                                    words if words and not tag else None)

    def test_late_work_and_close_presses(self) -> None:
        _ = self.press_fixture()
        for first, older, newer, note in (
                ("", "work-on-now", "add-to-queue", None), ("", "add-to-queue", "work-on-now", None),
                ("add-to-queue", "queue-start", "queue-top", None), ("add-to-queue", "queue-top", "work-on-now", None),
                ("add-to-queue", "queue-move", "queue-top", None), ("", "work-on-now", "top", None),
                ("", "park", "remove", None), ("park", "unpark", "remove", None), ("", "work-on-now", "remove", None),
                ("", "add-to-queue", "remove", None), ("add-to-queue", "queue-start", "remove", None),
                ("add-to-queue", "queue-top", "remove", None), ("", "remove", "remove", None),
                ("", "remove", "park", ""), ("park", "remove", "unpark", ""), ("", "remove", "work-on-now", ""),
                ("", "remove", "add-to-queue", ""), ("add-to-queue", "remove", "queue-start", ""),
                ("add-to-queue", "remove", "queue-top", ""), ("", "remove", "top", ""), ("", "top", "add-to-queue", ""),
                ("work-on-now", "remove", "top", ""), ("work-on-now", "top", "remove", "")):
            with self.subTest(older=older, newer=newer):
                item = self.work_item()
                if first:
                    _ = self.apply_press(self.press(item, first))
                # The words of queue-move name the next item of the queue. The user did not type them.
                self.check_replaced(item, self.press(item, older, "L1" if older == "queue-move" else ""),
                                    self.press(item, newer), note)

    def test_late_schedule_presses(self) -> None:
        _ = self.press_fixture()

        def press(item: list_records.ListItem, action: str, words: str) -> bytes:
            if action != "schedule":
                return self.press(item, action)
            return self.press(item, action, until="2099-12-02T09:00:00+00:00", schedule_words=words)

        for first, older, newer, note in (
                ("", "schedule", "park", "Older."), ("schedule", "schedule", "unschedule", "Older."),
                ("schedule", "unschedule", "schedule", None), ("schedule", "unschedule", "park", None),
                ("", "park", "schedule", None), ("schedule", "park", "start-now", None),
                ("schedule", "unschedule", "remove", None)):
            with self.subTest(older=older, newer=newer):
                item = self.owned_item({"state": list_records.ItemState.WORKING})
                if first:
                    _ = self.apply_press(press(item, first, "First."))
                self.check_replaced(item, press(item, older, "Older."), press(item, newer, "Newer."), note)
        for first, older, newer, note, state in (
                ("", "schedule", "work-on-now", "Older.", list_records.ItemState.WORKING),
                ("", "schedule", "add-to-queue", "Older.", list_records.ItemState.QUEUED),
                ("", "work-on-now", "schedule", None, list_records.ItemState.SCHEDULED),
                ("", "add-to-queue", "schedule", None, list_records.ItemState.SCHEDULED),
                ("schedule", "queue-top", "unschedule", "", list_records.ItemState.WORKING)):
            with self.subTest(older=older, newer=newer):
                item = self.work_item()
                if first:
                    _ = self.apply_press(press(item, first, "First."))
                self.check_replaced(item, press(item, older, "Older."), press(item, newer, "Newer."), note)
                self.assertIs(list_records.load(item.producer, item.id).state, state)

    def test_late_presses_of_a_repeated_item_compare_the_runs(self) -> None:
        _ = self.press_fixture()
        for (older, newer, note), action in product((("all", "this", ""), ("this", "all", None)), ("unschedule", "remove")):
            with self.subTest(action=action, older=older, newer=newer):
                item = self.owned_item({"state": list_records.ItemState.SCHEDULED, "schedule": list_records.ScheduledSeries(
                    list_records.ScheduledRun(datetime(2099, 12, 2, 9, tzinfo=UTC), "Check the page."),
                    repeat_rule.parse("FREQ=DAILY;COUNT=5"), list_records.series_run_limit())})
                revision = list_records.schedule_revision(list_records.load(item.producer, item.id).schedule)
                presses = [self.press(item, action, scope=scope, run="1", schedule_revision=revision)
                           for scope in (older, newer)]
                self.check_replaced(item, presses[0], presses[1], note)

    def test_late_top_priority_of_another_item_gets_no_note(self) -> None:
        first, second = self.press_fixture(), self.pressed_item()
        self.check_replaced(first, self.press(first, "top"), self.press(second, "top"), None)
        _ = self.apply_press(self.press(first, "top"))
        self.check_replaced(first, self.press(first, "clear-top"), self.press(second, "top"), None)

    def test_replaced_top_priority_that_starts_work_gets_a_note(self) -> None:
        _ = self.press_fixture()
        for newer in ("top", "clear-top"):
            with self.subTest(newer=newer):
                item = self.work_item()
                # This call sets the top priority and starts no work.
                _ = the_list.make_top_priority(item.producer, item.id)
                other = self.work_item() if newer == "top" else item
                self.check_replaced(item, self.press(item, "top"), self.press(other, newer), "")
                self.assertIs(list_records.load(item.producer, item.id).state, list_records.ItemState.NEW)

    def test_late_top_priority_applies_after_a_clear_of_another_item(self) -> None:
        first, second, late = self.press_fixture(), self.pressed_item(), send_hold.new_hold_id()
        _ = self.apply_press(self.press(second, "top"))
        body = self.press(first, "top")
        _ = self.apply_press(self.press(second, "clear-top"), late)
        status, reply = self.send_press(late, body)
        self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
        producer = staff.authority_snapshot().by_id(first.producer)
        assert producer is not None and isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, first.number)

    def test_late_work_on_now_applies_after_an_unpark(self) -> None:
        _ = self.press_fixture()
        item, late = self.work_item(), send_hold.new_hold_id()
        _ = self.apply_press(self.press(item, "park"))
        body = self.press(item, "work-on-now")
        _ = self.apply_press(self.press(item, "unpark"), late)
        status, reply = self.send_press(late, body)
        self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
        saved = list_records.load(item.producer, item.id)
        self.assertEqual((saved.state, saved.parked_until), (list_records.ItemState.WORKING, list_records.NoTimestamp.UNSET))

        def message() -> list_records.PageFeedback:
            requests = the_list.feedback_requests(list_records.load(item.producer, item.id)).values()
            notice, = (request for request in requests if request.action == "action-words")
            return notice

        self.assertEqual(message().recipient, item.owner)
        # The server sends the message after its reply.
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while message().state == "pending":
            self.assertLess(time.monotonic(), deadline, "The server did not send the message.")
            time.sleep(0.02)
        self.assertEqual(message().state, "sent")

    def test_press_time_does_not_block_a_later_press(self) -> None:
        item, older = self.press_fixture(), list[str]()
        for action, pressed in (("park", "4102444800000"), ("unpark", "1000"), ("park", "2000")):
            with self.subTest(action=action, pressed=pressed):
                key = self.apply_press(self.press(item, action), *older)
                older.append(key)
                _ = self.held_result(f"{send_hold.HOLD_PATH}/{key}")
                self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{key}/confirm", headers={
                    send_hold.REQUEST_HEADER: key, "X-Save-Pressed-Ms": pressed, "X-Save-Delay-Ms": "0"})[0], 200)
                parked = list_records.load(item.producer, item.id).parked_until
                self.assertEqual(parked is not list_records.NoTimestamp.UNSET, action == "park")

    def test_late_older_press_of_a_different_value_applies(self) -> None:
        _ = self.press_fixture()
        for older, newer, tag, other in (("park", "add-tag", "", "work"), ("add-tag", "add-tag", "view", "work"),
                                         ("top", "park", "", ""), ("park", "top", "", ""), ("tell", "park", "Check it.", ""),
                                         ("park", "tell", "", "Check it."), ("remove", "add-tag", "", "work"),
                                         ("remove", "clear-top", "", "")):
            with self.subTest(older=older, newer=newer):
                item, late = self.pressed_item(), send_hold.new_hold_id()
                if newer == "clear-top":
                    _ = self.apply_press(self.press(item, "top"))
                body = self.press(item, older, tag)
                status, reply = self.send_press(send_hold.new_hold_id(), self.press(item, newer, other), late)
                self.assertEqual(status, 200, reply)
                state = self.shown_state(item)
                status, reply = self.send_press(late, body)
                self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
                if older == "tell":
                    requests = the_list.feedback_requests(list_records.load(item.producer, item.id)).values()
                    self.assertIn("Check it.", [request.words for request in requests])
                else:
                    self.assertNotEqual(self.shown_state(item), state)

    def test_late_older_press_applies_after_a_refused_or_undone_press(self) -> None:
        _ = self.press_fixture()
        for undone in (False, True):
            with self.subTest(undone=undone):
                item, late, key = self.pressed_item(), send_hold.new_hold_id(), send_hold.new_hold_id()
                body = self.press(item, "park")
                if undone:
                    _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
                    self.assertEqual(self.send_press(key, self.press(item, "park"), late, undo=True)[0], 202)
                    self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{key}/undo")[0], 200)
                else:
                    self.assertEqual(self.send_press(key, self.press(item, "park", until="wrong"), late)[0], 400)
                self.assertIs(list_records.load(item.producer, item.id).parked_until, list_records.NoTimestamp.UNSET)
                status, reply = self.send_press(late, body)
                self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
                self.assertIsNot(list_records.load(item.producer, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_repeat_of_a_refused_older_press_changes_nothing(self) -> None:
        item, late = self.press_fixture(), send_hold.new_hold_id()
        _ = self.apply_press(self.press(item, "remove"))
        body = self.press(item, "top", "Start here.")
        refused = self.send_press(late, body)
        self.assertEqual(refused[0], 409, refused)
        _ = self.apply_press(self.press(self.pressed_item(), "top"), late)
        state = self.shown_state(item)
        with patch.object(list_page, "save_action", side_effect=AssertionError("The press repeated.")):
            self.assertEqual(self.send_press(late, body), refused)
        self.assertEqual(self.shown_state(item), state)

    def test_repeat_of_an_applied_older_press_does_not_apply_again(self) -> None:
        item, late, key = self.press_fixture(), send_hold.new_hold_id(), send_hold.new_hold_id()
        body, newer = self.press(item, "park"), self.press(item, "unpark")
        applied = self.send_press(late, body)
        self.assertEqual(applied[0], 200)
        # The reply arrives before the server writes the hold file.
        _ = self.held_result(f"{send_hold.HOLD_PATH}/{late}")
        with patch.object(list_page, "save_action", wraps=list_page.save_action) as save:
            for _ in range(2):
                with patch.object(self.server.send_holds, "_write", side_effect=OSError("Full disk")):
                    self.assertEqual(self.send_press(key, newer, late)[0], 503)
                self.assertEqual(self.send_press(late, body), applied)
            save.assert_not_called()
            self.assertEqual(self.send_press(key, newer, late)[0], 200)
            save.assert_called_once()
            self.assertEqual(self.send_press(late, body), applied)
            save.assert_called_once()
        self.assertIs(list_records.load(item.producer, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_restart_keeps_the_replaced_presses(self) -> None:
        _ = self.press_fixture()
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                item, late, key = self.pressed_item(), send_hold.new_hold_id(), send_hold.new_hold_id()
                body = self.press(item, "park")
                self.assertEqual(self.send_press(key, self.press(item, "unpark"), late)[0], 200)
                if confirmed:
                    _ = self.held_result(f"{send_hold.HOLD_PATH}/{key}")
                    self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{key}/confirm",
                                                    headers={send_hold.REQUEST_HEADER: key})[0], 200)
                self.restart_holds()
                status, reply = self.send_press(late, body)
                self.assertEqual((status, reply.get("applied")), (200, False), reply)
                self.assertIs(list_records.load(item.producer, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_damaged_list_of_older_presses_does_not_stop_saves(self) -> None:
        _ = self.press_fixture()
        press = {"action": "unpark", "item": "", "scope": "", "producer": "", "tag": "", "starts_work": False}
        cases: tuple[object, ...] = ("text", {"requests": []}, {"press": {"action": "unpark"}, "requests": []},
                                     {"press": press, "requests": 5})
        for damaged in cases:
            with self.subTest(damaged=damaged):
                item, late = self.pressed_item(), send_hold.new_hold_id()
                body = self.press(item, "park")
                key = self.apply_press(self.press(item, "unpark"), late)
                # The reply arrives before the server writes the hold file.
                _ = self.held_result(f"{send_hold.HOLD_PATH}/{key}")
                path = self.root / send_hold.HOLD_FOLDER / f"{key}.json"
                saved = cast(dict[str, object], json.loads(path.read_text()))
                self.assertIn("replaces", saved)
                _ = path.write_text(json.dumps({**saved, "replaces": damaged}))
                with redirect_stderr(StringIO()) as errors:
                    self.restart_holds()
                self.assertIn(f"older presses of send hold {key}", errors.getvalue())
                status, reply = self.send_press(late, body)
                self.assertEqual((status, reply.get("applied", True)), (200, True), reply)
                self.assertIsNot(list_records.load(item.producer, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_setting_confirmation_records_one_browser_delay_and_ends_for_missing_holds(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        key = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: key, "Content-Type": "application/x-www-form-urlencoded"}
        body = urlencode({"theme": "dark", "token": self.server.new_item_token}).encode()
        with patch.dict(os.environ, REVIEW_LINKS_ROOT=str(self.root)):
            self.assertEqual(save_receipts.check(settings_page.PAGE_PATH, {}, body, key), NotDone())
            with patch.object(self.server.send_holds, "_write", side_effect=OSError("Full disk")):
                status, _, failed = self.held_http("POST", settings_page.PAGE_PATH, body, headers=headers)
            self.assertEqual((status, failed["code"]), (503, "console_down"))
            self.assertIsInstance(settings_page.theme(self.root), settings_page.SystemTheme)
            with self.list_stop():
                status, _, reply = self.held_http("POST", settings_page.PAGE_PATH, body, headers=headers)
            self.assertEqual((status, reply), (200, {"theme": "dark"}))
            self.assertEqual(save_receipts.check(settings_page.PAGE_PATH, {}, body, key), Done(reply))
        path = f"{send_hold.HOLD_PATH}/{key}"
        self.assertEqual(self.held_http("GET", path)[::2], (200, reply))
        reported = {send_hold.REQUEST_HEADER: key, "X-Save-Pressed-Ms": "1780000000000", "X-Save-Delay-Ms": "1540"}
        log_path = self.root / save_log.FILE
        backup = log_path.with_suffix(".backup")
        _ = log_path.rename(backup)
        log_path.mkdir()
        self.assertEqual(self.held_http("POST", path + "/confirm", headers=reported)[0], 503)
        log_path.rmdir()
        _ = backup.rename(log_path)
        with patch.object(self.server.send_holds, "_write", side_effect=OSError("Interrupted after append")):
            self.assertEqual(self.held_http("POST", path + "/confirm", headers=reported)[0], 503)
        for identity, delay in ((key, "1540"), (key, "9000"), (send_hold.new_hold_id(), "11")):
            reported = {send_hold.REQUEST_HEADER: identity, "X-Save-Pressed-Ms": "1780000000000", "X-Save-Delay-Ms": delay}
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{identity}/confirm", headers=reported)[0], 200)
        _ = settings_page.save_theme(self.root, "light")
        for method, url, payload, expected in (("GET", path, b"", 404), ("POST", settings_page.PAGE_PATH, body, 200)):
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)) as client:
                client.request(method, url, payload, {**headers, "Origin": f"http://127.0.0.1:{self.port}"})
                with client.getresponse() as response:
                    self.assertEqual((response.status, response.getheader("X-Send-Hold-Outcome")), (expected, "confirmed"))
                    self.assertEqual(json.loads(response.read()), {"hold_state": "confirmed", "reply": {
                        "answer": "", "delivery_pending": False, "detail_unavailable": True}})
        self.assertEqual(settings_page.theme(self.root), settings_page.Theme.LIGHT)
        refused = send_hold.new_hold_id()
        request = {**headers, send_hold.REQUEST_HEADER: refused}
        code, _, _ = self.held_http("POST", settings_page.PAGE_PATH, b"theme=dark", headers=request)
        self.assertEqual(code, 403)
        self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{refused}/confirm", headers=request)[0], 200)
        log = (self.root / save_log.FILE).read_text()
        self.assertNotIn(self.server.new_item_token, log)
        rows = [cast(dict[str, object], json.loads(line)) for line in log.splitlines()]
        self.assertEqual([(row["request_id"], row["pressed_ms"], row["delay_seconds"]) for row in rows
                          if row["state"] == "confirmed"], [(key, 1780000000000, 1.54)])

    def test_a_confirmed_review_reply_reads_the_record_of_its_save(self) -> None:
        self.server.verified_tailscale_address = self.server.bound_address
        folder = self.server.store_folder / send_hold.HOLD_FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        saved = {"answer": "", "delivery_pending": False, "state": "Done", "words_saved": True}
        failure = serve.ReviewDeliveryFailure("The owner is offline.", "a" * 32)
        cases: tuple[tuple[str, serve.SavedReviewAttempt | serve.ReviewSaveAttemptState, dict[str, object] | None], ...] = (
            ("saved", serve.SavedReviewAttempt(True), {**saved}),
            ("failed send", serve.SavedReviewAttempt(True, delivery_outcome=failure), {**saved, "send_failure": failure.message}),
            ("no save", serve.ReviewSaveAttemptState.MISSING, None))
        for name, outcome, reply in cases:
            with self.subTest(name=name):
                key = send_hold.new_hold_id()
                confirmed: send_hold.ConfirmedFile = {"state": "confirmed", "digest": "", "confirmed_at": time.time(),
                                                      "reply": {"review_save_record": True, "state": "Done"}}
                _ = (folder / f"{key}.json").write_text(json.dumps(confirmed))
                self.server.review_attempts.finish(key, outcome)
                self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[::2],
                                 (404, {"hold_state": "confirmed", **({} if reply is None else {"reply": reply})}))

    def test_response_repeats_only_the_missing_message(self) -> None:
        _ = self.enterContext(patch.object(review_link, "review_root", return_value=self.server.review_attempts.folder.parent))
        failed = self.failed_delivery_on_one_hold()
        with patch.object(change_page, "send_to_staff", return_value="sent") as send:
            self.finish_response(failed.hold_id)
            for _ in range(2):
                self.assertFalse(self.server.send_holds.send_now(failed.hold_id))
                self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{failed.hold_id}")[0], 200)
                result = save_receipts.check(review_page.PAGE_PATH, {review_page.SAVE_ATTEMPT_HEADER: failed.attempts[0]},
                                             failed.form.encode(), failed.hold_id)
                self.assertIsInstance(result, Done)
            send.assert_called_once()
            assert send.call_args is not None
            self.assertEqual((send.call_args.args[0], send.call_args.kwargs["key"]), (failed.owner.id, failed.original_key))
        alert, recovery = self.save_alerts
        self.assertIn("save failed", alert)
        self.assertIn("work again", recovery)

    def test_response_repeats_after_inbox_acceptance_without_a_second_copy(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-review-owner")
        member = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now(UTC))
        key, _, snapshot = self.answered_review_submission(case, cache, recipient=member)
        form = case.card_body(snapshot, key, "read", "Keep these words once.")
        request = send_hold.new_hold_id()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        headers = {send_hold.REQUEST_HEADER: request, review_page.SAVE_ATTEMPT_HEADER: uuid4().hex,
                   send_hold.HOLD_HEADER: "1", "Origin": f"http://127.0.0.1:{self.port}"}
        with self.lose_first_staff_delivery_reply(member.id) as calls:
            status, reply = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 202, reply)
            self.release_pending_response(request)
            self.restart_response(request)
            for _ in range(2):
                self.assertFalse(self.server.send_holds.send_now(request))
                self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{request}")[0], 200)
                self.assertNotIn(form.encode(), self.server.send_holds.active_bodies(review_page.PAGE_PATH))
        self.assertEqual(calls, [calls[0], calls[0]])
        alert, recovery = self.save_alerts
        self.assertIn("save failed", alert)
        self.assertIn("work again", recovery)

    def test_review_recovery_stores_the_final_reply(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        self.server.verified_tailscale_address = self.server.bound_address
        path, card = review_page.SAVE_FAILURE_PATH, "page-owner/C1"
        extra = {"feedback": "Yes.", "reason": "Lost"}
        form = review_page.review_fields(case.card_body(cache.get(), card, "works", "Yes."))
        attempt = uuid4().hex
        fields = {name: form[name][0] for name in ("row", "token")}
        fields["failure_attempt"] = attempt
        target = serve.ResponseFeedbackDeliveryTarget(fields["row"], case.root / "response.md", "Yes.")
        self.server.review_attempts.finish(attempt, serve.SavedReviewAttempt(
            True, delivery_id=uuid4().hex, response_delivery=target))
        unknown = uuid4().hex
        self.server.review_attempts.finish(unknown, serve.ReviewSaveAttemptState.UNKNOWN)
        key = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: key, "Content-Type": "application/x-www-form-urlencoded"}
        status, _, reply = self.held_http("POST", path, urlencode({**fields, **extra}).encode(), headers=headers)
        self.assertEqual((status, reply), (200, {"outcome": "saved", "words_saved": True}))
        # The direct POST can answer before its handler stores the final reply.
        stored = self.server.send_holds.result(key, wait=TEST_HANG_GUARD_SECS)
        self.assertIsInstance(stored, send_hold.HeldResponse)
        self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{key}")[::2], (200, reply))
        pending = send_hold.new_hold_id()
        headers[send_hold.REQUEST_HEADER] = pending
        report = urlencode({**fields, **extra, "failure_attempt": unknown}).encode()
        self.assertEqual(self.held_http("POST", path, report, headers=headers)[::2], (202, {"outcome": "unknown"}))
        self.assertIs(self.server.send_holds.result(pending, wait=0), send_hold.HoldState.PENDING)

    def test_recovery_reads_the_setting_and_pause_state(self) -> None:
        key = send_hold.new_hold_id()
        with patch.dict(os.environ, REVIEW_LINKS_ROOT=str(self.root)):
            _ = settings_page.save_studio_closed(self.root, "on")
            _ = write_config_fixture(conf.path("statusline"), "account.claude1=#998877\n")
            _ = write_config_fixture(conf.path("gate"), "nightly_result_push=off\n")
            for path, body, reply in (
                    (settings_page.PAGE_PATH, b"studio-closed=on", Done({"show_closed": True})),
                    (settings_page.PAGE_PATH, b"studio-closed=off", NotDone()),
                    (accounts_page.PAGE_PATH, b"key=account.claude1&value=%23998877", Done({"state": "saved"})),
                    (accounts_page.PAGE_PATH, b"key=account.claude1&value=%23000000", NotDone()),
                    (alerts_page.PAGE_PATH, b"alert=18&switch=off", Done({"switch": "off"})),
                    (alerts_page.PAGE_PATH, b"alert=18&switch=on", NotDone())):
                with self.subTest(path=path, body=body):
                    self.assertEqual(save_receipts.check(path, {}, body, key), reply)
            config = conf.read("review_links")
            seconds = settings_page.undo_range(config).longest
            _ = settings_page.save(self.root, config, str(seconds))
            setting = f"seconds={seconds}".encode()
            with patch.object(atomic_file, "sync_folder", side_effect=OSError("Sync failed")):
                with self.assertRaises(OSError):
                    _ = save_receipts.check(settings_page.PAGE_PATH, {}, setting, key)
            self.assertIsInstance(save_receipts.check(settings_page.PAGE_PATH, {}, setting, key), Done)
            _ = write_config_fixture(conf.path("user_zone"), "zone=America/New_York\n")
            zone = b"zone=America/New_York"
            self.assertEqual(save_receipts.check(settings_page.PAGE_PATH, {}, zone, key), NotDone())
            change = settings_page.UndoReceipt.start("America/New_York", "Asia/Bangkok", 30)
            settings_page.ZONE_UNDO.write(self.root, change)
            recovered = save_receipts.check(settings_page.PAGE_PATH, {}, zone, key)
            assert isinstance(recovered, Done)
            self.assertEqual((recovered.response["previous"], recovered.response["hold"]), ("Asia/Bangkok", change.undo_id))
            member = OWNER
            with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))):
                for verb in ("pause", "resume"):
                    request = json.dumps({"verb": verb, "target": member.id}).encode()
                    expected = Done({"state": "done", "members": {member.id: True}}) if verb == "resume" else NotDone()
                    self.assertEqual(save_receipts.check(pause_actions.PATH, {}, request, key), expected)

    def interrupted_review(self, root: Path, body: str, attempt: str) -> str:
        holds = self.server.send_holds
        self.assertTrue(holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        host = f"127.0.0.1:{self.port}"
        headers = {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/x-www-form-urlencoded",
                   review_page.SAVE_ATTEMPT_HEADER: attempt}
        hold = send_hold.new_hold_id()
        _ = holds.hold(review_page.PAGE_PATH, headers, body.encode(), 0, request_id=hold, immediate=True)
        path = root / send_hold.HOLD_FOLDER / f"{hold}.json"
        pending = cast(send_hold.PendingFile, json.loads(path.read_text()))
        pending["state"] = "applying"
        _ = path.write_text(json.dumps(pending))
        return hold

    def test_restart_resumes_reserved_response(self) -> None:
        _, case, cache = self.review_save_fault_fixture()
        key, owner, snapshot = self.answered_review_submission(case, cache)
        words = "Keep the wide layout."
        body = case.card_body(snapshot, key, "read", words)
        root = self.server.store_folder
        folder = root / send_hold.HOLD_FOLDER
        attempt = uuid4().hex
        hold = self.interrupted_review(root, body, attempt)
        path = folder / f"{hold}.json"
        applying = path.read_bytes()
        attempts = self.server.review_attempts
        attempts.link_direct(attempt, hold, first=True)
        replay = send_hold.replay_to(self.server.bound_address, self.port)
        self.server.verified_tailscale_address = self.server.bound_address

        def reserve(source: Path, delivery_id: str) -> None:
            target = serve.ResponseFeedbackDeliveryTarget(key, source, words)
            attempts.reserve_response(attempt, serve.ReservedResponseSave(hold, delivery_id, target, attempt))
            raise SystemExit

        with (patch.object(review_link, "review_root", return_value=root),
              patch.object(change_page, "send_to_staff", return_value="sent") as send):
            with attempts.processing(attempt, from_hold=True):
                with self.assertRaises(SystemExit):
                    _ = cache.save(body, case.status, request=attempt, reserve_response_delivery=reserve)
                reserved = attempts.reservation(attempt)
                assert isinstance(reserved, serve.ReservedResponseSave)
                active = serve.StudioSendHolds(folder, replay, attempts=attempts)
                self.addCleanup(active.stop_if_idle)
                self.server.send_holds = active
                active.recover()
                active.wait_for_recovery()
                self.assertTrue(active.stop_when_idle(TEST_HANG_GUARD_SECS))
                self.assertEqual(path.read_bytes(), applying)
                send.assert_not_called()
            for completed in (False, True):
                if completed:
                    _ = path.write_bytes(applying)
                reopened = serve.ReviewSaveAttempts(attempts.folder)
                self.server.review_attempts = reopened
                recovered = serve.StudioSendHolds(folder, replay, attempts=reopened)
                self.server.send_holds = recovered
                self.addCleanup(recovered.stop_if_idle)
                recovered.recover()
                result = recovered.result(hold, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse)
                self.assertEqual(result.status, 200, result.body)
                self.assertTrue(recovered.stop_when_idle(TEST_HANG_GUARD_SECS))
                source = reserved.response_delivery.source
                self.assertTrue(reserved.feedback_saved(update_registration.read_review_question(source)))
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], owner.id)
                self.assertEqual(send.call_args.kwargs["key"],
                                 change_page.review_delivery_key(source, source.stem, reserved.delivery_id))

    def test_restart_finds_both_submission_question_keys(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        request = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id)
        sent = review_submissions.submit(request)
        self.assertTrue(review_submissions.answer(sent.key, "Use the wide layout.", sent.reply_token))
        record = review_submissions.submit(request).record
        assert isinstance(record, update_registration.QuestionRecord)
        attempt = uuid4().hex
        words = "Which width?"
        root = self.server.store_folder
        status = change_page.DeliveryStatus(root)
        action = review_actions.list_question_action(record, "question", words, status, owner.id,
                                                    request=attempt, verify_revision=lambda: None)
        assert action is not None and isinstance(action[0], change_page.MessageDelivery)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.deliver(action[0], status)
            send.assert_called_once()
        holds = [self.interrupted_review(root, case.body(key, "question", words), attempt)
                 for key in (sent.key, f"submission/question/{sent.request_id}")]

        def replay(path: str, headers: object, body: bytes) -> send_hold.HeldResponse:
            return send_hold.HeldResponse(400, "text/plain", f"Unexpected replay of {path} with {headers!r}: ".encode() + body)

        with patch.object(review_link, "review_root", return_value=root):
            recovered = serve.StudioSendHolds(root / send_hold.HOLD_FOLDER, replay)
            self.addCleanup(recovered.stop_if_idle)
            recovered.recover()
            for hold in holds:
                result = recovered.result(hold, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse)
                self.assertEqual(result.status, 200, result.body)
                self.assertIs(cast(dict[str, object], json.loads(result.body))["words_saved"], True)

    def test_restart_finishes_the_kept_review_attempt(self) -> None:
        case, key, row = self.filed_studio_team_question()
        root = self.server.store_folder
        attempts = self.server.review_attempts
        folder = root / send_hold.HOLD_FOLDER
        holds = self.server.send_holds
        self.assertTrue(holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        expected: dict[str, str] = {}
        with (patch.object(review_link, "review_root", return_value=root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send):
            for delivered in (False, True):
                attempt = uuid4().hex
                hold = send_hold.new_hold_id()
                expected[attempt] = hold
                words = "Review the desktop." if delivered else "Review the phone."
                body = case.body(key, "answer", words) + "&revision=old&failure_attempt=" + attempt

                def store(identity: str) -> send_hold.HeldFields:
                    return holds.hold(review_page.PAGE_PATH, {}, body.encode(), 0, request_id=identity)

                _ = attempts.hold(attempt, hold, store)
                self.assertEqual(attempts.start_save(attempt), hold)
                file = folder / f"{hold}.json"
                pending = cast(send_hold.PendingFile, json.loads(file.read_text()))
                pending["state"] = "applying"
                _ = file.write_text(json.dumps(pending))
                note = unapplied_saves.keep(root, parse_qs(body), hold, "Answer", "Changed.", datetime.now(UTC))
                _ = the_list.save_feedback(note.keeper, note.identity, note.feedback())
                if delivered:
                    _ = unapplied_saves.finish(note, list_page.deliver)

            def replay(path: str, headers: object, body: bytes) -> send_hold.HeldResponse:
                self.fail(f"Unexpected replay of {path} with {len(body)} bytes and {headers!r}")

            reopened = serve.ReviewSaveAttempts(attempts.folder)
            recovered = serve.StudioSendHolds(folder, replay, attempts=reopened)
            self.addCleanup(recovered.stop_if_idle)
            recovered.recover()
            for attempt, hold in expected.items():
                result = recovered.result(hold, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(result, send_hold.HeldResponse)
                self.assertIs(cast(dict[str, object], json.loads(result.body))["applied"], False)
                self.assertEqual(reopened.outcome(attempt, case.status), serve.SavedReviewAttempt(True, hold))
            self.assertEqual(send.call_count, 2)
            self.assertEqual(list_records.load(row.keeper, row.item.id).conversation, row.item.conversation)

    def test_review_attempts(self) -> None:
        case = self.review_fixture(changes=1)
        proposal, efficiency = case.decisions()
        question = case.question()
        later = case.question("Which page?")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "review_attempts", serve.ReviewSaveAttempts(case.root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)),
              patch.object(self.server, "delivery_status", case.status)):
            read, _, _ = self.answered_review_submission(case, cache)
            rows = (("answer", question, 1), ("question", "page-owner/C1", 1),
                    ("approve", proposal, 1), ("decline", efficiency, 1),
                    ("read", read, 1), ("later", later, 1))
            paths = sorted(serve.CARD_SAVE_PATHS)
            for index, (outcome, key, count) in enumerate(rows):
                with self.subTest(outcome=outcome):
                    body = case.card_body(cache.get(), key, outcome, "Check the layout.")
                    if outcome == "later":
                        body += "&later=2099-12-02T18%3A30"
                    result = repeat(self, self.server, paths[index % len(paths)], body,
                                    lambda: cache.get().records.get(key), messages=count,
                                    pending=outcome in ("read", "approve", "decline", "question"))
                    self.assertEqual(result.response["outcome"], "saved")

            hold = send_hold.new_hold_id()
            attempt = send_hold.action_id(hold)
            target = serve.ResponseFeedbackDeliveryTarget("page-owner/C1", case.root / "response.md", "Yes.")
            self.server.review_attempts.finish(attempt, serve.SavedReviewAttempt(
                True, delivery_id=uuid4().hex, response_delivery=target))
            recovered = save_receipts.check(review_page.PAGE_PATH, {}, b"outcome=question&row=page-owner/C1", hold)
            report = urlencode({"failure_attempt": attempt, "row": "page-owner/C1"}).encode()
            result = save_receipts.check(review_page.SAVE_FAILURE_PATH, {}, report, send_hold.new_hold_id())
            assert isinstance(result, Done)
            self.assertEqual((result.response["outcome"], result.response["words_saved"]), ("saved", True))
            assert isinstance(recovered, Done)
            self.assertIsInstance(recovered.response["answer"], str)
            self.assertIs(recovered.response["words_saved"], True)
            self.assertIs(recovered.response["delivery_pending"], False)
            self.assertIs(recovered.response["detail_unavailable"], True)

    def test_move_after_answer_before_delivery(self) -> None:
        case, key, row = self.filed_studio_team_question()
        action = review_page.PAGE_PATH
        attempt, request = uuid4().hex, send_hold.new_hold_id()
        headers = {"Content-Type": "application/x-www-form-urlencoded", review_page.SAVE_ATTEMPT_HEADER: attempt,
                   "Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        form = case.refusal_answer(self.server.review_cache.get(), key, "Keep the draft.")
        folder = case.root / send_hold.HOLD_FOLDER
        replay = send_hold.replay_to(self.server.bound_address, self.port)
        attempts = serve.ReviewSaveAttempts(case.root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)
        _ = self.enterContext(patch.object(self.server, "review_attempts", attempts))
        first = serve.StudioSendHolds(folder, replay, attempts=attempts)
        path = folder / f"{request}.json"
        with first.direct(action, headers, form.encode(), request) as pending:
            assert isinstance(pending, send_hold.DirectSave)
            interrupted = path.read_bytes()
            attempts.link_direct(attempt, request, first=True)
            _ = self.server.review_cache.save(form, case.status, request=attempt)
            attempts.finish(attempt, serve.SavedReviewAttempt(True))
            pending.result = send_hold.HeldResponse(200, "application/json", b"{}")
        self.assertTrue(first.stop_if_idle())
        list_settings.write_routes(list_records.folder(row.keeper), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        _ = path.write_bytes(interrupted)
        self.assertEqual(save_receipts.check(action, headers, form.encode(), request), Partly("owner-message"))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            restarted = serve.StudioSendHolds(folder, replay, attempts=attempts)
            restarted.recover()
            result = restarted.result(request)
            assert isinstance(result, send_hold.HeldResponse)
            self.assertEqual(result.status, 200, result.body)
            self.assertTrue(restarted.stop_when_idle(TEST_HANG_GUARD_SECS))
            sent.assert_called_once()
        self.assertIsInstance(save_receipts.check(action, headers, form.encode(), request), Done)
        item = list_records.load(row.keeper, row.item.id)
        notice, = the_list.feedback_requests(item).values()
        self.assertNotEqual(notice.action, "moved-form")
        self.assertEqual(notice.state, "sent")

    def test_moved_request_after_restart(self) -> None:
        case, key, row = self.filed_studio_team_question()
        request = send_hold.new_hold_id()
        action = review_page.PAGE_PATH
        headers = {"Content-Type": "application/x-www-form-urlencoded", review_page.SAVE_ATTEMPT_HEADER: uuid4().hex}
        headers.update({"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"})
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        body = case.body(key, "answer", "Keep the window open.").encode()
        folder = self.root / "interrupted"
        replay = send_hold.replay_to(self.server.bound_address, self.port)
        first = serve.StudioSendHolds(folder, replay)
        with first.direct(action, headers, body, request) as pending:
            assert isinstance(pending, send_hold.DirectSave)
            list_settings.write_routes(list_records.folder(row.keeper), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
            self.assertIsInstance(save_receipts.check(action, headers, body, request), NotDone)
            with patch.object(list_page, "deliver"):
                url = moved_saves.save(self.server.review_cache, case.status, key, request, "Answer", "Keep the window open.")
            self.assertEqual(save_receipts.check(action, headers, body, request), Partly("owner-message"))
            interrupted = (folder / f"{request}.json").read_bytes()
            pending.result = send_hold.HeldResponse(200, "application/json", b"{}")
        self.assertTrue(first.stop_if_idle())
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            attempt = headers[review_page.SAVE_ATTEMPT_HEADER]
            self.server.review_attempts.finish(attempt, serve.SavedReviewAttempt(True, studio_url=url))
            attempts = serve.ReviewSaveAttempts(self.root / "recovered-attempts")
            attempts.link_direct(attempt, request, first=True)
            for _ in range(2):
                # Restore the request as it was before the server recorded the HTTP result.
                _ = (folder / f"{request}.json").write_bytes(interrupted)
                restarted = serve.StudioSendHolds(folder, replay, attempts=attempts)
                restarted.recover()
                result = restarted.result(request)
                assert isinstance(result, send_hold.HeldResponse)
                self.assertEqual(result.status, 200, result.body)
                self.assertEqual(cast(dict[str, str], json.loads(result.body))["studio_url"], url)
                self.assertTrue(restarted.stop_when_idle(TEST_HANG_GUARD_SECS))
                self.assertIsInstance(save_receipts.check(action, headers, body, request), Done)
            outcome = attempts.outcome(attempt, case.status)
            assert isinstance(outcome, serve.SavedReviewAttempt)
            self.assertEqual(outcome.studio_url, url)
            sent.assert_called_once()
        item = list_records.load(row.keeper, row.item.id)
        notice, = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertEqual((notice.request, notice.state), (request, "sent"))

    def test_expiry_ignores_a_temporary_receipt_that_goes_away_during_the_check(self) -> None:
        attempts = serve.ReviewSaveAttempts(self.root / "expiry-attempts")
        old = attempts.folder / "ab" / "old.tmp"
        gone = attempts.folder / "ab" / "gone.tmp"
        gone.parent.mkdir(parents=True)
        for path in (old, gone):
            _ = path.write_text("part")
        status = Path.stat

        def remove_then_stat(file: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if file == gone:
                file.unlink(missing_ok=True)
            return status(file, follow_symlinks=follow_symlinks)

        with patch.object(Path, "stat", remove_then_stat):
            attempts.expire(time.time() + 60, self.root / "expiry-holds")
        self.assertEqual(list(attempts.folder.glob("??/*")), [])

    def test_review_validate(self) -> None:
        for outcome in ("validate", "feedback", "works", "not works"):
            with self.subTest(outcome=outcome):
                case = self.review_fixture(changes=1)
                keeper = fixture_member("producer", name="morty")
                cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                self.addCleanup(cache.close)
                attempts = serve.ReviewSaveAttempts(case.root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)
                with (patch.object(self.server, "review_cache", cache),
                      patch.object(self.server, "review_attempts", attempts),
                      patch.object(self.server, "delivery_status", case.status)):
                    body = case.card_body(cache.get(), "page-owner/C1", outcome, "Check the layout.")
                    _ = repeat(self, self.server, review_page.PAGE_PATH, body,
                               lambda: (case.fixture.review_list.read_bytes(), the_list.records(keeper.id)),
                               messages=2 if outcome in ("works", "not works") else 1, pending=True)
                    if outcome == "validate":
                        self.assertEqual(len(the_list.records(keeper.id)), 1)

    def test_new_item_message(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        producer = fixture_member("producer", name="dwight")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\npage.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kinds: tuple[new_item_dialog.SubmissionKind | new_item_dialog.ListKind, ...] = (
            new_item_dialog.SubmissionKind.QUESTION, new_item_dialog.SubmissionKind.INVESTIGATION,
            new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.PROPOSAL, "task", "enhancement", "feature")
        paths = sorted(serve.NEW_ITEM_PATHS)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "review_attempts", serve.ReviewSaveAttempts(case.root / serve.REVIEW_SAVE_ATTEMPTS_FOLDER)),
              patch.object(self.server, "delivery_status", case.status)):
            for index, kind in enumerate(kinds):
                with self.subTest(kind=kind):
                    request = new_item_dialog.NewItemRequest(
                        "r6-" + uuid4().hex, kind, producer.id, f"Check the {kind} layout.", new_item_dialog.NoEvidence(),
                        page="list", page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                        assignment=new_item_dialog.ProducerAssigns())
                    body = self.new_item_body(request)
                    result = repeat(self, self.server, paths[index % len(paths)], body.decode(),
                                    lambda: the_list.records(keeper.id), messages=1, pending=True,
                                    finish=self.finish_new_item_posts)
                    self.assertEqual(len(the_list.records(keeper.id)), index + 1)
                    for path in paths:
                        self.assertEqual(save_receipts.check(path, {}, body, ""), result)

    def test_scheduled_item(self) -> None:
        body, _, _, receipt = self.scheduled_notice_fixture()
        with patch.object(unrouted_alert, "message_outcome", return_value=question_outcome()) as notices:
            _ = repeat(self, self.server, review_page.NEW_ITEM_PATH, body.decode(), receipt.read_bytes,
                       messages=1, finish=self.finish_new_item_posts)
            self.assertEqual(notices.call_count, 2)

    def test_scheduled_item_recovers_the_missing_messages(self) -> None:
        body, _, _, receipt = self.scheduled_notice_fixture()
        request = new_item_dialog.read_scheduled_request(cast(dict[str, object], json.loads(body)))
        filed = new_item.submit_scheduled(request)
        path = review_page.NEW_ITEM_PATH
        with patch.object(unrouted_alert, "message_outcome", return_value=question_outcome()) as notices:
            result = repeat(self, self.server, path, body.decode(), receipt.read_bytes, messages=1,
                            prior=Partly("owner-message"), finish=self.finish_new_item_posts)
            self.assertEqual(result.response["id"], filed.id)
            self.assertEqual(notices.call_count, 2)
        self.assertEqual([item.id for item in the_list.records(filed.claim.keeper)], [filed.id])

    def test_builds_move_and_undo(self) -> None:
        with (AdmissionFixture() as fixture, patch.dict(os.environ, BUILDLOG_DIR=str(fixture.state_dir.parent)),
              patch.object(serve.ReviewLinksHandler, "queue_move_allowed", return_value=True)):
            fixture.free(0)
            fixture.hold_starts()
            for index in (1, 2):
                request = fixture.request(need=4 * GIB, since=fixture.clock.now() + index)
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.Wait)
            line = move_line(fixture)
            first, second = ids(line)
            move = uuid4().hex

            def handle(request: wire.QueueMoveRequest | wire.QueueUndoRequest, _timeout: float) -> wire.Reply:
                return fixture.server.handle_request(request)[0]

            with patch.object(admission_client, "move_queue", handle):
                for undo in (False, True):
                    action = (wire.QueueUndoRequest(uuid4().hex, second, move_line(fixture).revision, move) if undo
                              else wire.QueueMoveRequest(move, second, line.revision, wire.QueueDrop(first, "before")))
                    fields = cast(dict[str, object], json.loads(wire.encode_record(action)))
                    del fields["code_version"]
                    fields["token"] = self.server.new_item_token
                    result = repeat(self, self.server, serve.QUEUE_MOVE_PATH, json.dumps(fields),
                                    lambda: move_line(fixture))
                    self.assertEqual(result.response["new_place"], 2 if undo else 1)
                    self.assertEqual(ids(move_line(fixture)), [first, second] if undo else [second, first])

    def test_clear_seen_and_tune(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        store = ActionStore()
        action = store.add(title="Restore access", command="login", machine="natedev", cwd="/fixture",
                           requested_by="fixture", reason="The login needs your browser.",
                           waits="The release check", concerns="console", dedupe_key="access")
        token = self.server.new_item_token
        _ = repeat(self, self.server, for_you_page.CLEAR_PATH, urlencode({"token": token, "card": action.key}),
                   lambda: store.get(action.key))
        self.assertEqual(store.get(action.key).status, "done")
        _ = write_config_fixture(conf.path("statusline"), f"rebuild.cache={self.root / 'cache'}\n")
        need.add_need("natedev", "b" * 40, "Apply the change.", "console", "release")
        card, = for_you.read_for_console().open_rows
        receipt = for_you.rebuild_clear_path(card.clear_id)
        assert receipt is not None
        _ = repeat(self, self.server, for_you_page.CLEAR_PATH, urlencode({"token": token, "card": card.clear_id}),
                   receipt.read_bytes)
        self.assertEqual(for_you.read_for_console().open_rows, ())

    def test_tune(self) -> None:
        directory = self.root / "settings"
        directory.mkdir()
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env, check=True, timeout=TEST_HANG_GUARD_SECS)
        accounts = directory / "accounts.conf"
        targets = directory / "build_targets.conf"
        _ = accounts.write_text("github_unlock_days=2\n")
        _ = targets.write_text("# whole: 0..\nlanes.mac-linux.hana=1\n")

        def publish(document: str, key: str, value: str, **_options: str) -> console_tune.Saved:
            _ = conf.path(document).write_text(f"{key}={value}\n")
            return console_tune.Saved()

        with (patch.dict(os.environ, {**env, "CONF_DIR": str(directory)}),
              patch.object(live_settings, "start_readers"), patch.object(live_settings, "write_mac"),
              patch.object(console_tune, "publish_build_limit", publish_fixture_limit),
              patch.object(console_tune, "publish_setting", publish)):
            for page, key, value, source in (("settings", "github_unlock_days", "7", accounts),
                                             ("machines", "lanes.mac-linux.hana", "2", targets)):
                with self.subTest(page=page):
                    fields = dict(page=page, key=key, value=value, token=self.server.new_item_token)
                    if page == "machines":
                        fields["shown_value"] = "1"
                    result = repeat(self, self.server, console_tune.PAGE_PATH, urlencode(fields), source.read_bytes,
                                    refusal=409 if page == "machines" else 200)
                    self.assertEqual(result, Done({"state": "saved", "live_value": value}))

    def test_delete_picture_from_item(self) -> None:
        folder, first, _ = self.joined_picture_delete_forms()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nundo_seconds.remove=0\n")
        _ = repeat(self, self.server, studio_page.PAGE_PATH, urlencode(first), lambda: image_store.is_removed(folder),
                   kept_button="Delete picture")
        self.assertTrue(image_store.is_removed(folder))


class PictureReceiptTests(ImagesFixture):
    def test_picture_answers_and_deletion(self) -> None:
        directory = images.images_root(self.root)
        with started_review_server(("127.0.0.1", 0), self.root) as server:
            for action in ("approved", "feedback", "question", "delete"):
                with self.subTest(action=action):
                    record = self.register()
                    identity = record["id"]
                    folder = directory / identity
                    body = self.feedback_body(record, "Check the page.", action)
                    if action == "question":
                        body += "&question_request=" + uuid4().hex

                    def saved() -> object:
                        if action == "delete":
                            return image_store.is_removed(folder)
                        if action == "question":
                            return image_store.read_record(folder)
                        return image_store.read_answers(directory, identity)

                    result = repeat(self, server, images.PAGE_PATH, body, saved, messages=int(action != "delete"),
                                    pending=action in ("approved", "feedback"), refusal=400 if action == "delete" else 200)
                    self.assertEqual(result, Done({"state": "done"}))
                    if action in ("approved", "feedback"):
                        key, = image_store.read_answers(directory, identity)["attempts"]
                        token = images.request_token(images.console_token(self.root), identity)
                        for retry in ("check", "retry"):
                            fields = dict(image=identity, token=token, action=retry, retry_key=key)
                            _ = repeat(self, server, images.PAGE_PATH, urlencode(fields), saved, prior=result)
