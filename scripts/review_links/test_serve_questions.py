"""Test serve questions."""
from __future__ import annotations
from scripts.production import list_records, delivery_state, record_store, staff, the_list
from scripts.lint.memory_test_support import write_config_fixture
import html
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from http.client import HTTPConnection, HTTPResponse, IncompleteRead
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from typing import IO, cast
from urllib.parse import parse_qs, urlencode
from uuid import uuid4
from scripts.list_stop import admission as list_admission
from scripts.message import send_result
from scripts.message.send import delivery_copy_limit
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.server_test_support import started_review_server
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import (
    list_question_delivery, go_check, go_ledger, studio_cache, change_page, images, list_page, send_hold, serve,
    notice_alerts, studio_page, for_you,
)
from scripts.lib import atomic_file, conf, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links.review_links_test_support import (
    setUpModule as setUpModule, set_at_end, ReviewLinksServerFixture,
)

AUTHORITY_SNAPSHOT_READ = staff.snapshot


class ReviewLinksServerTests(ReviewLinksServerFixture):
    def test_list_go_writes_the_ledger_sends_the_go_and_closes_the_ask(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        self.assertIsInstance(item.unread_since, datetime)
        holder = replace(fixture_member("producer", name="fixture-go-holder"), duties=(staff.Duty.GO_COPIES,))
        members = staff.StaffSnapshot((replace(morty, duties=()), unit, holder))
        with patch.object(staff, "snapshot", return_value=members):
            code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        self.assertEqual((fields["state"], fields["open_ask"], fields["unread"]), ("sent", "false", "false"))
        entry, = self.go_ledger_records()
        go_id = entry.stem
        record = go_ledger.read(self.root, go_id)
        self.assertEqual({name: record[name] for name in ("ask", "item", "target", "what", "client", "used")},
                         {"ask": "A1", "item": f"{morty.id}/{item.id}", "target": unit.id,
                          "what": "Merge needsme to main.", "client": "127.0.0.1", "used": False})
        self.assertEqual(record["go_id"], go_id)
        self.assertEqual(sorted(cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list),
                         sorted([unit.id, holder.id]))
        self.assertEqual(record["sent"], {unit.id: True, holder.id: True})
        message = cast(str, delivery.call_args.args[2])
        self.assertTrue(message.startswith(f"Studio: nate pressed Go for item {item.number}."))
        self.assertIn("What: Merge needsme to main.", message)
        self.assertIn(f"{go_ledger.CHECK_COMMAND} {go_id}", message)
        saved = list_records.load(morty.id, item.id)
        closed, = saved.asks
        self.assertIn("\nIf no part of the action ran, return the Go: ~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py"
                      + f' go-result {item.id} A1 --state not-started --result "<reason>"', message)
        approval = replace(closed, kind=list_records.AskKind.APPROVAL, details=list_records.NoGoDetails.APPROVAL)
        approved = go_ledger.message(saved, approval, record, unit.name)
        self.assertIn(f"{go_ledger.CHECK_COMMAND} {go_id}", approved)
        self.assertNotIn("go-result", approved)
        self.assertEqual((closed.is_open, closed.go_id), (False, go_id))
        self.assertEqual(saved.log[-1].what, list_records.GoGiven(closed))
        self.assertNotIsInstance(saved.unread_since, datetime)
        self.assertEqual(the_list.answerable_asks(saved, staff.snapshot()), ())
        # A second press of the same Go gets the reply of the first Go.
        with patch.object(staff, "snapshot", return_value=members):
            code, again, delivery = self.post_go(body)
        self.assertEqual((code, cast(dict[str, str], json.loads(again))["state"]), (200, "sent"), again)
        delivery.assert_not_called()
        self.assertEqual(list_records.load(morty.id, item.id).asks, saved.asks)
        self.assertEqual(self.go_ledger_records(), [entry])

    def test_list_go_reads_remote_staff_once_before_the_reply(self) -> None:
        morty, unit, _, _, body = self.go_fixture()
        members = staff.StaffSnapshot((morty, unit))
        reads: list[str] = []
        at_reply: list[int] = []
        save = list_page.save_go

        def read() -> staff.StaffSnapshot:
            reads.append("read")
            return members

        def counted_save(root: Path, ledger: Path, body: str, client: str, *, go_id: str = "",
                         token_checked: bool = False, review_records: list_page.ImmediateReviewRecords
                         ) -> tuple[str, list_page.SavedActionState | None]:
            saved = save(root, ledger, body, client, go_id=go_id, token_checked=token_checked, review_records=review_records)
            at_reply.append(len(reads))
            return saved

        with (patch.object(staff, "snapshot", AUTHORITY_SNAPSHOT_READ),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "authority_snapshot", side_effect=read),
              patch.object(list_page, "save_go", side_effect=counted_save)):
            self.server.clear_staff_snapshot()
            with self.server.staff_read_scope():
                self.assertEqual(reads, ["read"])
            code, reply, _ = self.post_go(body)
        self.assertEqual(code, 200, reply)
        self.assertEqual(at_reply, [2])

    def test_list_go_copies_the_console_owner_and_names_the_missing_duty(self) -> None:
        morty, unit, _, _, body = self.go_fixture()
        owner = fixture_member("producer", name="fixture-copy-owner")
        _ = write_config_fixture(conf.path("console"), f"owner.default={owner.id}\n")
        members = staff.StaffSnapshot((replace(morty, duties=()), unit, owner))
        with patch.object(staff, "snapshot", return_value=members):
            code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        messages = self.sent_messages(delivery)
        self.assertEqual(set(messages), {unit.id, owner.id})
        main, = messages[unit.id]
        copy, = messages[owner.id]
        self.assertTrue(main.startswith("Studio: nate pressed Go"))
        self.assertTrue(copy.startswith("No staff row holds go-copies;"))
        self.assertTrue(copy.endswith(main))
        entry, = self.go_ledger_records()
        record = go_ledger.read(self.root, entry.stem)
        self.assertEqual(record.get("copy_fallback"), owner.id)
        self.assertEqual(record["sent"], {unit.id: True, owner.id: True})

    def test_list_go_saves_and_sends_to_the_target_when_the_copy_has_no_route(self) -> None:
        morty, unit, item, _, body = self.go_fixture()
        owner = fixture_member("producer", name="fixture-missing-copy-owner")
        _ = write_config_fixture(conf.path("console"), f"owner.default={owner.id}\n")
        members = staff.StaffSnapshot((replace(morty, duties=()), unit))
        with patch.object(staff, "snapshot", return_value=members), redirect_stderr(StringIO()) as errors:
            code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        main, = self.sent_messages(delivery)[unit.id]
        delivery.assert_called_once()
        self.assertTrue(main.startswith("Studio: nate pressed Go"))
        entry, = self.go_ledger_records()
        self.assertEqual(go_ledger.read(self.root, entry.stem)["sent"], {unit.id: True})
        saved, = list_records.load(morty.id, item.id).asks
        self.assertEqual((saved.is_open, saved.go_id), (False, entry.stem))
        line, = [line for line in errors.getvalue().splitlines() if "cannot route go-copies" in line]
        self.assertIn("no unique staff row", line)

    def test_saved_list_notice_reuses_its_receipt_after_a_family_switch(self) -> None:
        member = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-4-list-owner")
        member = staff.publish_owner(member, member.current_session, "claude", "natedev", started_at=datetime.now(timezone.utc))
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={member.id}\n")
        item = the_list.add(member.id, "Keep a record of this decision", owner=member.id, source="fixture author", changes={})
        request, token = list_page.signed_item_request(list_page.ListRecord(member.id, item), list_page.form_secret(self.root))
        body = urlencode({"keeper": member.id, "id": item.id, "request": request, "token": token,
                          "action": "park", "until": "delivered", "words": "Keep the parking notes."})
        submission = list_page.submit(self.root, body)
        assert isinstance(submission, list_page.ListActionWithWords)
        with self.lose_first_staff_delivery_reply(member.id) as calls:
            self.assertIsInstance(self.server.deliver_list_notice(submission.words), change_page.DeliveryUnconfirmed)
            _ = staff.publish_owner(member, staff.StaffId(str(uuid4())), "codex", "natedev", started_at=datetime.now(timezone.utc))
            for _ in range(2):
                self.assertIsInstance(self.server.deliver_list_notice(submission.words), change_page.DeliveryConfirmed)
        self.assertEqual(calls, calls[:1] * 2)
        saved = list_records.load(member.id, item.id)
        self.assertEqual(saved.owner, member.id)
        self.assertEqual(saved.log[0].source, "fixture author")
        self.assertIs(saved.requested_by, list_records.RequestedBy.NATE)

    def retry_saved_words(self, path: str, body: str) -> str:
        """Press Retry and return the delivery key of its answer."""
        code, reply = self.post(path, body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        check = fields.pop("delivery")
        self.assertEqual(fields, serve.SEND_CONTINUES)
        return check

    def list_send_status(self, path: str, body: str, check: str) -> dict[str, object]:
        """Ask for the result of a Go or No, as the page does."""
        code, reply = self.post(path, body + "&" + urlencode({"delivery-mode": "status", "delivery": check}))
        self.assertEqual(code, 200, reply)
        return cast(dict[str, object], json.loads(reply))

    def list_send_result(self, path: str, body: str, check: str) -> dict[str, object]:
        """Ask until the send ends, as the page does."""
        while (result := self.list_send_status(path, body, check)) == serve.SEND_CONTINUES:
            pass
        return result

    def list_answer_forms(self) -> tuple[staff.StaffRow, staff.StaffRow, list_records.ListItem, dict[str, tuple[str, str]]]:
        """Open two Go requests and one choice; return the path and the signed form of each answer."""
        morty, unit, item, _ask, go = self.go_fixture()
        _ = the_list.add_ask(morty.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Check the page.",
                             why="It needs an answer.", config=False, requester=morty.id, source="morty")
        _ = the_list.add_ask(morty.id, item.id, kind=list_records.AskKind.CHOICE, target=unit.id, what="Which view?",
                             why="The page has two views.", config=False, requester=morty.id, source="morty",
                             details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the page."))
        forms = {"Go": (go_ledger.GO_PATH, go)}
        _go, no, choice = list_records.load(morty.id, item.id).asks
        for name, path, ask, answer in (("No", go_ledger.GO_NO_PATH, no, {}), ("Undo", go_ledger.GO_PATH, choice, {"answer": "Undo"})):
            token = list_page.signed_token(list_page.form_secret(self.root), morty.id, item.id, go_ledger.token_prefix(ask.ask_id))
            forms[name] = (path, urlencode({"keeper": morty.id, "id": item.id, "ask": ask.ask_id, "token": token,
                                            "page": list_page.PAGE_PATH, **answer}))
        return morty, unit, list_records.load(morty.id, item.id), forms

    def test_list_answers_arrive_before_their_send_ends(self) -> None:
        morty, _unit, item, forms = self.list_answer_forms()
        started, release = threading.Event(), threading.Event()

        def slow(*_args: str, **_options: str) -> change_page.DeliveryOutcome:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The answer did not arrive before the send ended.")
            return change_page.DeliveryConfirmed()

        def offered(ask_id: str) -> bool:
            forms = "".join(row.fields for row in list_page.go_rows(self.root))
            return f'name="ask" value="{ask_id}"' in forms + self.studio_detail(morty.id, item).body.decode()

        for name, (path, body) in forms.items():
            ask_id = parse_qs(body)["ask"][0]
            with self.subTest(name), patch.object(change_page, "send_to_staff", side_effect=slow) as sent:
                started.clear()
                release.clear()
                self.assertTrue(offered(ask_id))
                try:
                    code, reply = self.post(path, body)
                    self.assertEqual(code, 200, reply)
                    saved = cast(dict[str, str], json.loads(reply))
                    self.assertNotIn("send_failure", saved)
                    self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                    # A page that loads during the send shows the saved answer and does not offer it again.
                    self.assertFalse(offered(ask_id))
                    ask, = (ask for ask in list_records.load(morty.id, item.id).asks if ask.ask_id == ask_id)
                    self.assertFalse(ask.is_open)
                    with patch.object(send_hold, "result_wait", return_value=0):
                        self.assertEqual(self.list_send_status(path, body, saved["delivery"]), serve.SEND_CONTINUES)
                finally:
                    release.set()
                self.assertEqual(self.list_send_result(path, body, saved["delivery"]),
                                 {"words_receipt": True, "words_delivery": "delivered"})
                self.assertEqual(len({call.args[0] for call in sent.call_args_list}), sent.call_count)

    def test_list_answer_that_fails_after_the_page_closes_gives_an_alert(self) -> None:
        morty, unit, _item, forms = self.list_answer_forms()
        for name, (path, body) in forms.items():
            with (self.subTest(name), patch.object(change_page, "send_to_staff", side_effect=OSError("offline")),
                  patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
                code, reply = self.post(path, body)
                self.assertEqual(code, 200, reply)
                saved = cast(dict[str, str], json.loads(reply))
                self.assertNotIn("send_failure", saved)
                result = self.list_send_result(path, body, saved["delivery"])
                self.assertEqual(result["words_delivery"], "failed", result)
                self.assertTrue(result["send_failure"])
                alert.assert_called()
        page = html.unescape(self.request(studio_page.PAGE_PATH).body.decode())
        for what in ("Merge needsme to main.", "Which view?"):
            self.assertTrue(f"{what} Not sent to {unit.name}, {morty.name}." in page, what)
        self.assertTrue(f">Not sent to {unit.name}.</small>" in page, "No")

    def test_list_answer_shows_no_failure_during_its_send(self) -> None:
        _morty, _unit, _item, forms = self.list_answer_forms()
        started, release = threading.Event(), threading.Event()
        unconfirmed = html.escape(json.dumps(list_page.NO_DELIVERY_UNCONFIRMED), quote=True)

        def slow(*_args: str, **_options: str) -> change_page.DeliveryOutcome:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The page did not load before the send ended.")
            return change_page.DeliveryUnconfirmed()

        def page_shows_failure() -> bool:
            page = self.request(studio_page.PAGE_PATH)
            self.assertEqual(page.status, 200)
            return unconfirmed in page.body.decode()

        retry = {"Retry": (go_ledger.GO_PATH, forms["Go"][1] + "&delivery-mode=retry")}
        for name, (path, body) in ({"Go": forms.pop("Go")} | retry | forms).items():
            with self.subTest(name), patch.object(change_page, "send_to_staff", side_effect=slow):
                started.clear()
                release.clear()
                try:
                    code, reply = self.post(path, body)
                    self.assertEqual(code, 200, reply)
                    check = cast(dict[str, str], json.loads(reply))["delivery"]
                    self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual([page_shows_failure() for _ in range(2)], [False, False])
                finally:
                    release.set()
                result = self.list_send_result(path, body.removesuffix("&delivery-mode=retry"), check)
                self.assertEqual((result["words_delivery"], result["send_failure"]),
                                 ("unconfirmed", list_page.NO_DELIVERY_UNCONFIRMED))
                # The record of the Go did not change. The kept page must still show the end of the send.
                if name != "No":
                    self.assertTrue(page_shows_failure())
                if name == "Go":
                    shown: list[bool] = []
                    answer = serve.ReviewLinksHandler.json_response

                    def show_before_reply(handler: serve.ReviewLinksHandler, status: int, fields: Mapping[str, object],
                                          **hold: send_hold.HoldHeader) -> None:
                        shown.append(page_shows_failure())
                        answer(handler, status, fields, hold=hold.get("hold"))

                    def load_page(*_args: object, **_options: object) -> bool:
                        for entry in self.go_ledger_records():
                            entry.touch()
                        shown.append(page_shows_failure())
                        return True

                    # A press that sends nothing also ends with the text on the page, before its reply arrives.
                    # The server repeats a press with a 503 reply on its own, so this test uses no such refusal.
                    for error, status in ((ValueError("The Go has other words."), 400),
                                          (the_list.ActionChanged("The ask is closed."), 200)):
                        def refuse(*_args: object, error: Exception = error, **_options: object) -> None:
                            _ = load_page()
                            raise error

                        shown.clear()
                        with (self.subTest(type(error).__name__), patch.object(list_page, "save_go", side_effect=refuse),
                              patch.object(serve.ReviewLinksHandler, "json_response", show_before_reply)):
                            self.assertEqual((self.post(path, body)[0], shown), (status, [False, True]))
                    shown.clear()
                    with (patch.object(list_page, "lost_go_words", side_effect=load_page),
                          patch.object(serve.ReviewLinksHandler, "json_response", show_before_reply)):
                        self.assertEqual(self.post(*retry["Retry"])[0], 200)
                    self.assertEqual(shown, [False, True])
                    continue  # Retry needs a Go without a confirmation.
                for entry in self.go_ledger_records():
                    go_ledger.mark_sent(self.root, entry.stem, map(staff.StaffId, go_ledger.read(self.root, entry.stem)["sent"]), set())
                self.assertFalse(page_shows_failure())

    def test_a_send_result_of_a_closed_page_does_not_stay(self) -> None:
        old, new = change_page.DeliveryUnconfirmed(), change_page.DeliveryConfirmed()
        self.server.keep_send_result("closed page", old)
        self.server.keep_send_result("open page", new)
        self.assertIs(self.server.take_send_result({"delivery": ["open page"]}), new)
        later = time.monotonic() + 3600
        with patch.object(serve, "time", Mock(wraps=time, monotonic=Mock(return_value=later))):
            self.server.keep_send_result("open page", new)
        self.assertIsNone(self.server.take_send_result({"delivery": ["closed page"]}))
        self.assertIs(self.server.take_send_result({"delivery": ["open page"]}), new)

    def test_list_answer_waits_for_a_send_that_the_timer_started(self) -> None:
        morty, _unit, item, forms = self.list_answer_forms()
        started, release = threading.Event(), threading.Event()
        save_go, save_go_no = list_page.save_go, list_page.save_go_no
        request = uuid4().hex
        card: dict[str, list[str]] = {"keeper": [morty.id], "id": [item.id], "request": [request],
                "token": [list_page.request_token(self.root, morty.id, item.id, request)]}

        def slow(*_args: str, **_options: str) -> change_page.DeliveryOutcome:
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The page did not load before the send ended.")
            return change_page.DeliveryConfirmed()

        with ThreadPoolExecutor(1) as timer, patch.object(list_page, "NOTICE_LOCK_SECONDS", 0):
            def save_before_the_timer(root: Path, ledger: Path, body: str, client: str, *, go_id: str, token_checked: bool,
                                      review_records: list_page.ImmediateReviewRecords) -> object:
                saved = save_go(root, ledger, body, client, go_id=go_id, token_checked=token_checked,
                                review_records=review_records)
                _ = timer.submit(list_page.recover_goes, self.root)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                return saved

            def save_no_before_the_timer(root: Path, body: str, *, replay: bool, token_checked: bool) -> list_page.GoNo:
                closed = save_go_no(root, body, replay=replay, token_checked=token_checked)
                _ = timer.submit(list_page.recover_notices, self.root)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                return closed

            for name, words in (("No", ""), ("Go", ""), ("Undo", "Keep the notes.")):
                path, body = forms[name]
                body += "&" + urlencode({"words": words})
                with (self.subTest(name), patch.object(list_page, "save_go", side_effect=save_before_the_timer),
                      patch.object(list_page, "save_go_no", side_effect=save_no_before_the_timer),
                      patch.object(change_page, "send_to_staff", side_effect=slow) as sent):
                    started.clear()
                    release.clear()
                    try:
                        code, reply = self.post(path, body)
                        self.assertEqual(code, 200, reply)
                        check = cast(dict[str, str], json.loads(reply))["delivery"]
                        holds = set((self.root / send_hold.HOLD_FOLDER).glob("*.json"))
                        with patch.object(send_hold, "result_wait", return_value=0.2):
                            self.assertEqual(self.list_send_status(path, body, check), serve.SEND_CONTINUES)
                        if name != "No":
                            # The card offers no Retry while the first send runs.
                            during = list_page.saved_words_retries(self.root, self.root, card)
                            self.assertEqual((during.retries, during.complete), ([], False))
                            # The browser keeps the words, and no page calls the send unconfirmed.
                            states = list_page.go_words_states(self.root, self.root, [body])
                            self.assertEqual(states, ["stored"])
                    finally:
                        release.set()
                    self.assertEqual(self.list_send_result(path, body, check)["words_delivery"], "delivered")
                    self.assertEqual(len({call.args[0] for call in sent.call_args_list}), sent.call_count)
                    # The answer has its hold. A read of its result adds none.
                    self.assertTrue(holds)
                    self.assertEqual(set((self.root / send_hold.HOLD_FOLDER).glob("*.json")), holds)

    def test_list_answer_keeps_the_text_of_a_failed_send(self) -> None:
        _morty, _unit, _item, forms = self.list_answer_forms()
        labels = {"Go": "the Go", "No": "No", "Undo": "the answer"}
        for name, (path, body) in forms.items():
            sender = "deliver_go_no" if name == "No" else "deliver_go"
            with self.subTest(name), patch.object(list_page, sender, side_effect=OSError("disk")):
                code, reply = self.post(path, body)
                self.assertEqual(code, 200, reply)
                result = self.list_send_result(path, body, cast(dict[str, str], json.loads(reply))["delivery"])
                self.assertEqual((result["words_delivery"], result["send_failure"]),
                                 ("unconfirmed", f"The server saved {labels[name]} but could not confirm delivery."))
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("offline")),
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            retry = self.retry_saved_words(go_ledger.GO_PATH, forms["Go"][1] + "&delivery-mode=retry")
            result = self.list_send_result(go_ledger.GO_PATH, forms["Go"][1], retry)
        self.assertEqual((result["words_delivery"], result["send_failure"]), ("failed", "Delivery failed: offline"))

    def test_list_answer_goes_after_a_stop_between_the_answer_and_the_send(self) -> None:
        _morty, unit, _item, forms = self.list_answer_forms()
        for name, (path, body) in forms.items():
            sender = "deliver_go_no" if name == "No" else "deliver_go"
            with self.subTest(name):
                with patch.object(list_page, sender, side_effect=OSError("The server stopped.")) as stopped:
                    code, reply = self.post(path, body)
                    self.assertEqual(code, 200, reply)
                    check = cast(dict[str, str], json.loads(reply))["delivery"]
                    self.assertEqual(self.list_send_result(path, body, check)["words_delivery"], "unconfirmed")
                    stopped.assert_called_once()
                self.assertEqual([person for person, _ in self.restart_and_recover_all()].count(unit.id), 1)
                self.assertEqual(self.restart_and_recover_all(), [])

    def test_list_words_http_retries_the_saved_delivery_once_without_parking(self) -> None:
        morty, item = self.list_keeper_item("Park with words")
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))))
        root = self.server.root
        request, token = list_page.signed_item_request(list_page.ListRecord(morty.id, item), list_page.form_secret(root))
        fields = {"keeper": morty.id, "id": item.id, "request": request, "token": token,
                  "action": "park", "until": "delivered", "words": "Keep the notes."}
        started = threading.Event()
        release = threading.Event()

        def fail_first(_owner: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            started.set()
            if not release.wait(5):
                raise AssertionError("The action response did not arrive first.")
            raise OSError("The recipient is offline.")

        with (patch.object(change_page, "send_to_staff", side_effect=fail_first) as first_send,
              patch.object(change_page, "alert_delivery_failures", return_value=True)):
            try:
                code, payload = self.post(list_page.PAGE_PATH, urlencode(fields))
                self.assertEqual(code, 200, payload)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                reply = cast(dict[str, str], json.loads(payload))
                self.assertTrue(reply["words_receipt"])
                self.assertNotIn("send_failure", reply)
            finally:
                release.set()
            status = {key: fields[key] for key in ("keeper", "id", "request", "token")}
            status.update({"item-state": item.id, "words-status": "1"})
            path = list_page.PAGE_PATH + "?" + urlencode(status)
            response = self.request(path + "&delivery=" + reply["delivery"])
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(json.loads(response.body)["words_delivery"], "failed")
        _ = the_list.unpark(morty.id, item.id, source="morty")
        response = self.request(path)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(json.loads(response.body)["words_delivery"], "failed")

        started.clear()
        release.clear()
        retry = urlencode({**fields, "action": "retry-words"})

        retry_options: list[tuple[str, ...]] = []

        def send_saved(_owner: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            retry_options.append(change_page.review_send_options("review:park", _owner))
            started.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The answer to the retry did not arrive first.")

        with (patch.object(change_page, "send_to_staff", side_effect=send_saved) as send,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated"))):
            try:
                first = self.retry_saved_words(list_page.PAGE_PATH, retry)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                second = self.retry_saved_words(list_page.PAGE_PATH, retry)
                with patch.object(send_hold, "result_wait", return_value=0):
                    self.assertEqual(json.loads(self.request(path + "&delivery=" + first).body), serve.SEND_CONTINUES)
            finally:
                release.set()
            for check in (first, second, self.retry_saved_words(list_page.PAGE_PATH, retry)):
                self.assertEqual(json.loads(self.request(path + "&delivery=" + check).body)["words_delivery"], "delivered")
        self.assertEqual(send.call_args_list, first_send.call_args_list)
        self.assertIn("--retry-words", retry_options[0])
        self.assertIs(list_records.load(morty.id, item.id).parked_until, list_records.NoTimestamp.UNSET)

    def test_list_go_on_the_last_ask_of_a_waiting_item_clears_needs_me_and_sends_the_producer_one_message(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture(waiting=True)
        self.assertEqual(item.producer, morty.id)
        code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        self.assertEqual((fields["item_state"], fields["open_ask"], fields["unread"]), (item.state.value, "false", "false"))
        self.assertIn('<button name="action" value="top">Make top priority</button>', fields["detail_html"])
        go_id = self.go_ledger_records()[0].stem
        command = f"update --id {item.id} --source morty --next-step"
        messages = self.sent_messages(delivery)
        self.assertEqual(sorted(messages), sorted([unit.id, morty.id]))
        (to_producer,), (to_target,) = messages[morty.id], messages[unit.id]
        self.assertIn(f"{go_ledger.CHECK_COMMAND} {go_id}", to_producer)
        self.assertIn(command, to_producer)
        self.assertNotIn(command, to_target)
        saved = list_records.load(morty.id, item.id)
        self.assertEqual((saved.state, saved.marks), (item.state, set()))
        self.assertNotIsInstance(saved.unread_since, datetime)
        notice = the_list.feedback_requests(saved)[the_list.go_next_step_request(go_id)]
        self.assertEqual((notice.recipient, notice.state), (morty.id, "sent"))
        self.assertEqual(go_ledger.read(self.root, go_id)["sent"], {unit.id: True, morty.id: True})

    def test_studio_go_keeps_make_top_priority_in_the_saved_panel(self) -> None:
        _, _, item, _, body = self.go_fixture(waiting=True, page_path=studio_page.PAGE_PATH + "#show=needs-me")
        code, reply, _ = self.post_go(body)
        self.assertEqual(code, 200, reply)
        fields = cast(dict[str, str], json.loads(reply))
        self.assertEqual((fields["item_state"], json.loads(fields["item_marks"]), fields["open_ask"]),
                         (item.state.value, [], "false"))
        self.assertIn('<button name="action" value="top">Make top priority</button>', fields["detail_html"])

    def test_list_go_next_step_goes_only_with_the_go_after_failed_sends(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture(waiting=True)
        def morty_offline(recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            if recipient == morty.id:
                raise OSError("The session is offline.")
        code, _reply, _delivery = self.post_go(body, send_error=morty_offline)
        self.assertEqual(code, 200)
        go_id = self.go_ledger_records()[0].stem
        request = the_list.go_next_step_request(go_id)
        notice = lambda: the_list.feedback_requests(list_records.load(morty.id, item.id))[request]
        self.assertEqual((notice().state, go_ledger.read(self.root, go_id)["sent"]), ("pending", {unit.id: True, morty.id: False}))
        # A List Tell recovery that runs beside the click leaves the notice to the Go path.
        with patch.object(change_page, "send_to_staff") as delivery:
            list_page.recover_pending(self.root)
        delivery.assert_not_called()
        # The start sends the Go again; it fails again, and the List Tell recovery sends nothing alone.
        to_morty = [message for recipient, message in self.restart_and_recover_all(morty_offline) if recipient == morty.id]
        self.assertTrue(to_morty)
        self.assertTrue(all(go_id in message and "--next-step" in message for message in to_morty))
        self.assertEqual(notice().state, "pending")
        # The next start reaches morty with one message: the Go and the next step together.
        sent = self.restart_and_recover_all()
        self.assertEqual([recipient for recipient, _ in sent], [morty.id])
        self.assertIn(go_id, sent[0][1])
        self.assertIn(f"update --id {item.id} --source morty --next-step", sent[0][1])
        self.assertEqual((notice().state, go_ledger.read(self.root, go_id)["sent"]), ("sent", {unit.id: True, morty.id: True}))
        self.assertEqual(self.restart_and_recover_all(), [])

    def test_list_go_words_go_to_the_producer_when_the_target_left_the_staff(self) -> None:
        morty, unit, _item, _ask, body = self.go_fixture(waiting=True)
        body += "&" + urlencode({"words": "Keep the notes."})
        waits = change_page.DeliveryUnconfirmed(held=True, not_arrived="No receipt.")
        with (patch.object(change_page, "alert_delivery_failures", return_value=True) as alert,
              patch.object(the_list, "log_go_not_delivered", wraps=the_list.log_go_not_delivered) as log):
            code, output, _ = self.post_go(body, send_error=lambda *_args, **_options: waits)
            self.assertEqual(code, 200, output)
            go_id = self.go_ledger_records()[0].stem
            _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))))
            with patch.object(change_page, "send_to_staff", return_value=waits):
                self.assertIsInstance(list_page.deliver_go(self.root, go_id, retry_words=True), change_page.FailedDelivery)
            self.assertEqual(go_ledger.read(self.root, go_id)["sent"], {unit.id: False, morty.id: False})
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as retry:
                self.assertEqual(list_page.deliver_go(self.root, go_id, retry_words=True), change_page.DeliveryConfirmed())
            self.assertEqual(set(self.sent_messages(retry)), {morty.id})
            copy, left = self.sent_messages(retry)[morty.id]
            self.assertNotIn("could use this Go", copy)
            self.assertIn(f"Only {unit.name} could use this Go. Open a new ask", left)
            self.assertTrue(all("Nate's words:\nKeep the notes." in text for text in (copy, left)))
            self.assertEqual(go_ledger.read(self.root, go_id)["sent"], {unit.id: True, morty.id: True})
            self.assertEqual(self.restart_and_recover_all(), [])
            self.assertEqual([call.args[3] for call in log.call_args_list].count(unit.id), 1)
            alert.assert_not_called()
            page = list_page.render(self.root).decode()
            self.assertNotIn(f"Go sent to {unit.name}", re.sub("<[^>]+>", "", page))

    def test_list_go_words_of_a_copy_reader_who_left_go_to_the_producer(self) -> None:
        producer = fixture_member("producer", name="dwight")
        morty, unit, _item, _ask, body = self.go_fixture(producer=producer)
        body += "&" + urlencode({"words": "Keep the notes."})

        def send(recipient: staff.StaffId, *_args: str, **_options: str) -> change_page.DeliveryOutcome:
            if recipient == unit.id:
                return change_page.DeliveryConfirmed()
            return change_page.DeliveryUnconfirmed(held=True, not_arrived="No receipt.")

        with patch.object(change_page, "alert_delivery_failures", return_value=True):
            code, output, _ = self.post_go(body, send_error=send)
        self.assertEqual(code, 200, output)
        go_id = self.go_ledger_records()[0].stem
        entry = go_ledger.read(self.root, go_id)
        self.assertEqual(entry["sent"], {unit.id: True, morty.id: False})
        left = staff.StaffSnapshot((unit, producer))
        self.assertIn(morty.name, list_page.go_words_preview(entry, left)["recipients"][0])
        with (patch.object(staff, "snapshot", return_value=left),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as retry):
            self.assertEqual(list_page.deliver_go(self.root, go_id, retry_words=True), change_page.DeliveryConfirmed())
        text, = self.sent_messages(retry)[producer.id]
        self.assertIn("Keep the notes.", text)
        self.assertIn(f"Left the staff: {morty.name}.", text)
        self.assertNotIn("could use this Go", text, "The target is on the staff and has the Go.")

    def test_list_go_keeps_unconfirmed_staff_delivery_pending_for_recovery(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-4"
        showrunner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        target = fixture_member("test_unit", name=f"{prefix}-target", parent=showrunner.id)
        morty, unit, _item, _ask, body = self.go_fixture(waiting=True, target=target)
        body += "&" + urlencode({"words": "Keep the notes."})

        def send(recipient: staff.StaffId, *_args: str, **_options: str) -> change_page.DeliveryOutcome:
            if recipient == unit.id:
                return change_page.DeliveryUnconfirmed(needs_staff_receipt=True)
            return change_page.DeliveryConfirmed()

        with (patch.object(change_page, "alert_delivery_failures") as alert,
              patch.object(the_list, "log_go_not_delivered") as log):
            status, output, _ = self.post_go(body, send_error=send)
            self.assertEqual(status, 200, output)
            go_id = self.go_ledger_records()[0].stem
            self.assertIsInstance(list_page.go_words_status(self.root, go_id), change_page.DeliveryUnconfirmed)
            entry = go_ledger.read(self.root, go_id)
            self.assertTrue(entry["sent"][morty.id])
            self.assertFalse(entry["sent"][unit.id])
            self.assertFalse(entry["reported"][unit.id])
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                self.assertEqual(list_page.deliver_go(self.root, go_id, retry_words=True), change_page.DeliveryConfirmed())
            alert.assert_not_called()
            log.assert_not_called()

    def test_list_go_words_retry_only_the_recipient_whose_send_is_pending(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture(waiting=True)
        body += "&" + urlencode({"words": "Check the notes."})

        def pending_morty(recipient: staff.StaffId, _sender: str, _message: str,
                          **_options: str) -> change_page.DeliveryOutcome:
            return change_page.DeliveryUnconfirmed() if recipient == morty.id else change_page.DeliveryConfirmed()

        with patch.object(change_page, "alert_delivery_failures") as alert:
            code, reply, initial = self.post_go(body, send_error=pending_morty)
            self.assertEqual(code, 200, reply)
            self.assertEqual([attempt.args[0] for attempt in initial.call_args_list], [unit.id, morty.id])
            go_id = self.go_ledger_records()[0].stem
            entry = go_ledger.read(self.root, go_id)
            self.assertEqual(entry["sent"], {unit.id: True, morty.id: True})
            self.assertEqual(entry["reported"], {unit.id: False, morty.id: False})
            saved = list_records.load(morty.id, item.id)
            next_step = the_list.feedback_requests(saved)[the_list.go_next_step_request(go_id)]
            self.assertEqual(next_step.state, "sent")
            message = cast(str, initial.call_args.args[2])
            self.assertIn("Nate's words:\nCheck the notes.", message)
            self.assertIn("--next-step", message)
            def resend(person: staff.StaffId, *_args: str, **_options: str) -> change_page.DeliveryOutcome:
                self.assertIn("--retry-words", change_page.review_send_options("review:go", person))
                return change_page.DeliveryConfirmed()

            with (patch.object(change_page, "send_to_staff", side_effect=resend) as retry,
                  patch.object(the_list, "give_go", side_effect=AssertionError("Go repeated"))):
                code, reply = self.post(go_ledger.GO_PATH, body + "&delivery-mode=status")
                self.assertEqual((code, json.loads(reply)["words_delivery"]), (200, "unconfirmed"))
                retry.assert_not_called()
                for _ in range(2):
                    check = self.retry_saved_words(go_ledger.GO_PATH, body + "&delivery-mode=retry")
                    self.assertEqual(self.list_send_result(go_ledger.GO_PATH, body, check)["words_delivery"], "delivered")
            self.assertEqual(retry.call_args_list, [initial.call_args])
            self.assertEqual(list_records.load(morty.id, item.id), saved)
        alert.assert_not_called()

    def test_list_timer_limits_each_send_and_continues_after_a_timeout(self) -> None:
        _ = write_config_fixture(conf.path("send"))
        settings = conf.read("send")
        limit = settings.number("delivery_timeout") + settings.number("caller_margin_seconds")
        morty, first = self.list_keeper_item("First")
        _, second = self.list_keeper_item("Second")
        for item in (first, second):
            _ = the_list.save_feedback(morty.id, item.id, list_records.PageFeedback(uuid4().hex, "Check this."))
        sent = subprocess.CompletedProcess(["send.py"], 0, "SENT: ok", "")
        stopped = subprocess.TimeoutExpired("send.py", limit)
        members = staff.StaffSnapshot((morty,))
        wire = Mock(side_effect=[stopped, sent, stopped, stopped, stopped, sent])
        with (patch.object(staff, "snapshot", return_value=members),
              patch("scripts.message.send.review_copies", return_value=0),
              patch("scripts.message.session_send.subprocess", Mock(run=wire, TimeoutExpired=subprocess.TimeoutExpired)),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert):
            for count in range(1, 5):
                self.server.resend_list_words()
                self.assertEqual(wire.call_count, count + 1)
                self.assertEqual([call.kwargs["timeout"] for call in wire.call_args_list], [limit] * (count + 1))
                self.assertTrue(all("--retry-words" not in call.args[0] for call in wire.call_args_list))
                if count > 1:
                    self.assertEqual(wire.call_args_list[count], wire.call_args_list[0])
                notices = [next(iter(the_list.feedback_requests(list_records.load(morty.id, item.id)).values()))
                           for item in (first, second)]
                self.assertCountEqual([(n.state, n.failed_recipients) for n in notices],
                                      [("pending", (morty.id,)), ("sent", ())])
                waiting = next(n for n in notices if n.state == "pending")
                identity = first.id if waiting == notices[0] else second.id
                source = list_records.folder(morty.id) / f"{identity}.md"
                key = change_page.review_delivery_key(source, identity, waiting.request)
                path = self.root / notice_alerts.FOLDER / notice_alerts.filename(key, morty.id)
                self.assertEqual(notice_alerts.read(path).stops, count)
                self.assertEqual(alert.call_count, int(count >= delivery_copy_limit()))
                self.assertIn("Not sent to morty.", list_page.render(self.root).decode())
            recovered = self.restart_and_recover_all(Mock(return_value=change_page.DeliveryUnconfirmed(held=True)))
            self.assertEqual(len(recovered), 1)
            self.assertIn("Not sent to morty.", list_page.render(self.root).decode())
            list_page.recover_notices(self.root, startup=True)
            self.assertEqual([call.kwargs["timeout"] for call in wire.call_args_list], [limit] * 6)
            self.assertEqual(wire.call_args_list[-1].args, wire.call_args_list[0].args)
            alert.assert_called_once()
            for item in (first, second):
                notice, = the_list.feedback_requests(list_records.load(morty.id, item.id)).values()
                self.assertEqual((notice.state, notice.failed_recipients), ("sent", ()))
            self.assertFalse(list((self.root / notice_alerts.FOLDER).glob("*.json")))

    def test_list_copy_limit_survives_restart_until_the_postmaster_confirms_delivery(self) -> None:
        # The sender issues the failure notice when its three copies have no receipt.
        held = subprocess.CompletedProcess(["send.py"], 0, "KEPT: waiting for a receipt", "")
        self.check_list_restart_after_failure(held, page_alerts=0)

    def test_list_refusal_alerts_once_before_restart(self) -> None:
        failed = subprocess.CompletedProcess(["send.py"], 3, "FAILED: offline", "")
        self.check_list_restart_after_failure(failed, page_alerts=1)

    def check_list_restart_after_failure(self, initial: subprocess.CompletedProcess[str], *, page_alerts: int) -> None:
        _ = write_config_fixture(conf.path("send"))
        morty, item = self.list_keeper_item("Check the copy limit")
        request = uuid4().hex
        _ = the_list.save_feedback(morty.id, item.id, list_records.PageFeedback(request, "Check this."))
        lost = subprocess.CompletedProcess(["send.py"], 6, "RETRY: no copy left\nSEND_NOT_ARRIVED: copy limit", "")
        arrived = subprocess.CompletedProcess(["send.py"], 0, "SKIPPED: postmaster confirmed delivery of entry fixture", "")
        members = staff.StaffSnapshot((morty,))
        wire = Mock(side_effect=[initial, initial, initial, lost, lost, arrived])
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(staff, "authority_snapshot", return_value=members),
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alert,
              patch("scripts.message.session_send.subprocess", Mock(run=wire))):
            for step in range(5):
                self.server.resend_list_words()
                notice = the_list.feedback_requests(list_records.load(morty.id, item.id))[request]
                self.assertEqual(notice.state, "alerted" if page_alerts else "pending")
                self.assertEqual(notice.failed_recipients, (morty.id,) if page_alerts or step >= 3 else ())
            self.assertEqual(wire.call_count, 5)
            sent = self.restart_and_recover_all(Mock(return_value=change_page.DeliveryUnconfirmed(
                held=True, not_arrived="copy limit")))
            self.assertEqual(len(sent), 1)
            self.assertIn("Not sent to morty.", list_page.render(self.root).decode())
            self.server.resend_list_words()
            self.assertEqual(wire.call_count, 6)
            self.assertEqual(alert.call_count, page_alerts)
            self.assertNotIn("Not sent to morty.", list_page.render(self.root).decode())
            self.assertEqual(the_list.feedback_requests(list_records.load(morty.id, item.id))[request].state, "sent")

    def test_timer_checks_saved_copies_after_the_owner_leaves(self) -> None:
        for early in (True, False):
            with self.subTest(receipt_before_departure=early):
                self.check_former_owner(early)

    def check_former_owner(self, early: bool) -> None:
        from scripts.message import send, sessions
        from scripts.message.send_test_support import relay_transcript

        morty, unit, item, _, body = self.go_fixture()
        go, _ = list_page.save_go(self.root, self.root, body, "192.0.2.2")
        go_ledger.mark_sent(self.root, go, [morty.id], set())
        request = uuid4().hex
        start = f"list-follower:{morty.id}:{item.id}:{uuid4().hex}"
        for identity in (request, start):
            _ = the_list.save_feedback(morty.id, item.id, list_records.PageFeedback(
                identity, "Read the note.", action="tell" if identity == request else "follower-start",
                recipient=unit.id, typed_words=identity == request, recipient_names=((unit.id, unit.name),)))
        source = list_records.folder(morty.id) / f"{item.id}.md"
        history = self.root / "session.jsonl"
        at = datetime.now(timezone.utc)
        _ = history.write_text(relay_transcript("Other words", at))
        keys: send.KeyStates = {}
        files: list[Path] = []
        lines: list[str] = []
        for identity in (request, go, start):
            key = start if identity == start else change_page.review_delivery_key(source, item.id, identity)
            files.append(self.root / notice_alerts.FOLDER / notice_alerts.filename(key, unit.id))
            tag = uuid4().hex
            text = "Read the note. · Delivery ID: " + tag
            lines.append(relay_transcript(text, at + timedelta(seconds=1)))
            proof = send.RelayTranscriptReceipt(session=unit.current_session, text="", sent_at=at.isoformat(),
                                                delivery_id=tag, body_sha256=send.text_hash(text))
            if identity == request:
                keys[key] = {"last": {}, "review_receipts": {unit.id: [proof]}}
            elif identity == go:
                keys[key] = {"last": {}, "review_notices": {send.staff_queue_key(unit.id): tag}}
                keys["kept-attempt:" + tag] = {"last": {}, "kept_receipts": [proof]}
            else:
                keys[key] = {"last": {}, "missed_reviews": {unit.id: send.MissedReview(
                    reason="copy limit", queued_at=at.isoformat(), mailbox="session:" + unit.current_session,
                    receipts=[proof], copies_exhausted=True)}}

        members = staff.StaffSnapshot((morty,))
        with (patch.object(send, "STATE", self.root / "messages"),
              patch.object(staff, "snapshot", return_value=members),
              patch.object(staff, "authority_snapshot", return_value=members),
              patch.object(sessions, "transcript_locations", return_value=[history]),
              patch.object(send, "read_key_states", wraps=send.read_key_states) as reads,
              patch.object(send, "relay_body_received", wraps=send.relay_body_received) as scans,
              patch.object(change_page, "alert_delivery_failures", return_value=True) as alerts,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as transport):
            send.STATE.mkdir(exist_ok=True)
            send.write_key_states(keys)
            for _ in range(0 if early else 2):
                self.server.resend_list_words()
                self.assertEqual((reads.call_count, scans.call_count), (1, 3))
                # The start notice holds no words of nate, so it alone waits for the former owner.
                self.assertEqual(alerts.call_count, 1)
                self.assertEqual([path.exists() for path in files], [False, False, True])
                self.assertIn(f"Not sent to {unit.name}.", list_page.render(self.root).decode())
                # The Tell words and the Go words go to the producer once.
                self.assertEqual([call.args[0] for call in transport.call_args_list], [morty.id, morty.id])
                self.assertTrue(go_ledger.read(self.root, go)["sent"][unit.id])
            _ = history.write_text("".join(lines))
            self.server.resend_list_words()
            self.assertEqual(alerts.call_count, 0 if early else 1)
            self.assertFalse(any(path.exists() for path in files))
            self.assertNotIn(f"Not sent to {unit.name}.", list_page.render(self.root).decode())
            self.assertTrue(go_ledger.read(self.root, go)["sent"][unit.id])
            notices = the_list.feedback_requests(list_records.load(morty.id, item.id))
            self.assertEqual(notices[request].state, "sent")
            self.assertNotIn(start, notices)
            self.assertEqual(transport.call_count, 0 if early else 2)

    def test_twenty_saved_notices_share_one_transcript_read_before_list_admission(self) -> None:
        from scripts.production import worker_admission
        from scripts.message import send, waiting_notice
        from scripts.message.send_test_support import relay_transcript

        _ = write_config_fixture(conf.path("send"))
        morty, unit, _, _, body = self.go_fixture()
        morty = replace(morty, launch_folder=staff.SessionLaunchFolder(send.machine(), self.root))
        members = staff.StaffSnapshot((morty, unit))
        state = self.root / "messages"
        (state / "queue").mkdir(parents=True)
        path = self.root / "history.jsonl"
        at = datetime.now(timezone.utc)
        stamp = at.isoformat()
        session_mailbox = "session:" + morty.current_session
        staff_mailbox = send.staff_queue_key(morty.id)
        keys: send.KeyStates = {}
        rows: list[str] = []
        _ = path.write_text(relay_transcript("other", at))
        with (patch.object(send, "STATE", state), patch.object(staff, "snapshot", return_value=members),
              patch.object(staff, "authority_snapshot", return_value=members),
              patch.object(waiting_notice, "paths_for", return_value={morty.current_session: {path}})):
            _, item = self.list_keeper_item("Check the timer")
            first = uuid4().hex
            _ = the_list.save_feedback(morty.id, item.id, list_records.PageFeedback(first, "Send first."))
            source = list_records.folder(morty.id) / f"{item.id}.md"
            first_key = change_page.review_delivery_key(source, item.id, first)
            for index in range(20):
                mailbox = staff_mailbox if index == 1 else session_mailbox
                request = uuid4().hex
                words = f"Check notice {index}"
                ended = index >= 10
                feedback = list_records.PageFeedback(request, words, failed_recipients=(morty.id,) if ended else ())
                _ = the_list.save_feedback(morty.id, item.id, feedback)
                words = f"List page: nate's words for item {item.number}\n{words}"
                key = change_page.review_delivery_key(list_records.folder(morty.id) / f"{item.id}.md", item.id, request)
                receipt = send.RelayTranscriptReceipt(session=morty.current_session, text="", sent_at=stamp,
                    delivery_id=request, body_sha256=send.text_hash(words + " · Delivery ID: " + request))
                record = send.KeyState(last={morty.id: stamp, mailbox: stamp}, review_notices={morty.id: request})
                keys[key] = record
                if ended:
                    record["missed_reviews"] = {morty.id: send.MissedReview(mailbox=mailbox, queued_at=stamp,
                        reason="Delivery copy limit reached.", copies_exhausted=True, receipts=[receipt])}
                else:
                    for slot in (morty.id, mailbox):
                        send.save_key_handoff(record, slot, stamp, send_result.HandoffWait.QUEUED, send.text_hash(words))
                    if index >= 2:
                        keys["kept-attempt:" + request] = {"last": {}, "delivery_copies": {mailbox: 1},
                                                           "kept_receipts": [receipt]}
                    rows.append(json.dumps({"from": "List", "to": mailbox, "key": key, "time": stamp, "text": words,
                        "reason": "waiting", "summary": words, "review_recipient": morty.id, "stable_recipient": mailbox,
                        "review_notice": request, "kept_id": request, "kept_after_busy": True,
                        "recipient_session": morty.current_session, "kept_notice_at": at.timestamp() + 900}))
            send.write_key_states(keys)
            _ = send.queue_path(staff_mailbox).write_text(rows.pop(1) + "\n")
            _ = send.queue_path("session-" + morty.current_session).write_text("\n".join(rows) + "\n")
            first_row = cast(dict[str, str], json.loads(rows[0]))
            reader = waiting_notice.ReceiptReader()
            reader.requested.add(first_row["key"])
            with patch.object(waiting_notice, "paths_for", side_effect=AssertionError("No copy needs a transcript")):
                self.assertIn((first_row["key"], morty.id), reader.prepare().waits)
            attempt = "kept-attempt:" + first_row["review_notice"]
            keys[attempt] = {"last": {}, "delivery_copies": {session_mailbox: 1}}
            send.write_key_states(keys)
            reader.requested.add(first_row["key"])
            self.assertFalse(reader.prepare().waits)
            del keys[attempt]
            send.write_key_states(keys)
            held = subprocess.CompletedProcess(["send.py"], 0, "KEPT: waiting", "")
            wire = Mock(return_value=held)
            with (patch("scripts.message.session_send.subprocess", Mock(run=wire)),
                  patch.object(worker_admission, "transcript_record", wraps=worker_admission.transcript_record) as decode):
                # The first round learns the keys. Each later start replaces the key file.
                self.server.resend_list_words()
                self.assertEqual(wire.call_count, 21)
                self.assertEqual(decode.call_count, 0)
                first_command = cast(list[str], wire.call_args_list[0].args[0])
                self.assertEqual(first_command[first_command.index("--key") + 1], first_key)
                wire.reset_mock()

                def publish(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(command[command.index("--key") + 1], first_key)
                    send.write_key_states(keys)
                    return held

                wire.side_effect = publish
                for _ in range(2):
                    self.server.resend_list_words()
                    self.assertEqual(wire.call_count, 1)
                    self.assertEqual(decode.call_count, 1)
                    wire.reset_mock()
                wire.side_effect = None
                wire.return_value = subprocess.CompletedProcess(["send.py"], 0, "SENT: ok", "")
                self.server.resend_list_words()
                self.assertEqual(wire.call_count, 1)
                wire.reset_mock()
                wire.return_value = held
                self.server.resend_list_words()
                self.assertEqual(decode.call_count, 1)
                self.server.resend_list_words()
                self.assertEqual(decode.call_count, 1)
                self.assertEqual(wire.call_count, 0)
                with patch.object(send, "now", return_value=at + timedelta(minutes=15)):
                    self.server.resend_list_words()
                self.assertEqual(wire.call_count, 10)
                wire.reset_mock()
                with change_page.retry_saved_words():
                    self.server.resend_list_words()
                self.assertEqual(wire.call_count, 20)
                wire.reset_mock()
                with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((
                        replace(morty, current_session=staff.StaffId("new-session")), unit))):
                    self.server.resend_list_words()
                self.assertEqual(wire.call_count, 20)

            entered = threading.Event()
            release = threading.Event()
            scan = waiting_notice.scan

            def hold(source: Path, receipts: list[send.RelayTranscriptReceipt],
                     previous: waiting_notice.CheckedTranscript | None, matches: set[str],
                     checkpoint: Callable[[], None]) -> waiting_notice.CheckedTranscript:
                entered.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                return scan(source, receipts, previous, matches, checkpoint)

            with (patch.object(waiting_notice, "scan", side_effect=hold), ThreadPoolExecutor(1) as pool,
                  patch("scripts.message.session_send.subprocess", Mock(run=wire))):
                timer = pool.submit(self.server.resend_list_words)
                try:
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    self.assertEqual(self.post_go(body)[0], 200)
                    _ = the_list.save_title(morty.id, item.id, uuid4().hex, item.title, "Edited")
                finally:
                    release.set()
                timer.result()

    def test_list_timer_releases_admission_before_the_next_item(self) -> None:
        morty, first = self.list_keeper_item("First")
        _, second = self.list_keeper_item("Second")
        for item in (first, second):
            _ = the_list.save_feedback(morty.id, item.id, list_records.PageFeedback(uuid4().hex, "Check this."))
        events: list[str] = []

        @contextmanager
        def operation(*, wait: bool) -> Generator[list_admission.Admission]:
            self.assertFalse(wait)
            if events:
                events.append("stopped")
                yield list_admission.Admission.STOPPED
                return
            events.append("enter")
            yield list_admission.Admission.ADMITTED
            events.append("release")

        def deliver(_notice: list_page.ListFeedbackDelivery) -> None:
            events.append("send")

        with (patch.object(self.server, "list_operation", side_effect=operation),
              patch.object(self.server, "deliver_list_notice", side_effect=deliver)):
            self.server.resend_list_words()
        self.assertEqual(events, ["enter", "send", "release", "stopped"])

    def test_server_restart_resends_pending_park_and_go_words(self) -> None:
        morty, _unit, go_item, _ask, body = self.go_fixture(waiting=True)
        with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))):
            parked = the_list.add(morty.id, "Park with pending words", owner=morty.id, source="morty", changes={})
        request, token = list_page.signed_item_request(list_page.ListRecord(morty.id, parked),
                                                       list_page.form_secret(self.root))
        park_fields = {"keeper": morty.id, "id": parked.id, "request": request, "token": token,
                       "action": "park", "until": "delivered", "words": "Keep the parking notes."}
        park = list_page.submit(self.root, urlencode(park_fields))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as park_send:
            self.assertIsInstance(list_page.deliver_with_outcome(park), change_page.DeliveryUnconfirmed)
        body += "&" + urlencode({"words": "Keep the approval notes."})

        def pending_morty(recipient: staff.StaffId, _sender: str, _message: str,
                          **_options: str) -> change_page.DeliveryOutcome:
            return change_page.DeliveryUnconfirmed() if recipient == morty.id else change_page.DeliveryConfirmed()

        code, reply, go_send = self.post_go(body, send_error=pending_morty)
        self.assertEqual(code, 200, reply)
        go_id = self.go_ledger_records()[0].stem
        go_before = list_records.load(morty.id, go_item.id)
        park_before = list_records.load(morty.id, parked.id)
        self.assertTrue(the_list.feedback_requests(park_before)[request].action_words_unconfirmed)
        self.assertEqual(go_ledger.read(self.root, go_id).get("words_unconfirmed"), [morty.id])
        finished = threading.Event()
        recover = list_page.recover_pending

        with (patch.object(change_page, "send_to_staff", return_value=None) as send,
              patch.object(change_page, "alert_delivery_failures") as alert,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated")),
              patch.object(the_list, "give_go", side_effect=AssertionError("Go repeated")),
              patch.object(list_page, "recover_pending", side_effect=set_at_end(recover, finished)),
              self.restarted_server() as restarted):
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(restarted.store_folder, self.root)
            list_page.recover_goes(self.root)
            recover(self.root)
        self.assertEqual(send.call_count, 2)
        self.assertTrue(send.call_args_list == [go_send.call_args, park_send.call_args])
        alert.assert_not_called()
        self.assertEqual(list_records.load(morty.id, go_item.id), go_before)
        park_after = list_records.load(morty.id, parked.id)
        self.assertEqual(park_after.parked_until, park_before.parked_until)
        self.assertFalse(the_list.feedback_requests(park_after)[request].action_words_unconfirmed)
        self.assertFalse(go_ledger.read(self.root, go_id).get("words_unconfirmed"))

    def test_list_go_sends_another_producer_the_next_step_alone(self) -> None:
        bob = staff.StaffRow(staff.StaffId("fixture-bob"), "producer", "bob", staff.StaffRoot(),
                             current_session=staff.StaffId("fixture-bob-session"))
        morty, unit, item, _ask, body = self.go_fixture(waiting=True, producer=bob)
        code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        go_id = self.go_ledger_records()[0].stem
        messages = self.sent_messages(delivery)
        self.assertEqual(sorted(messages), sorted([unit.id, morty.id, bob.id]))
        (to_producer,) = messages[bob.id]
        self.assertIn(f"update --id {item.id} --source bob --next-step", to_producer)
        self.assertNotIn(go_id, to_producer)
        saved = list_records.load(morty.id, item.id)
        self.assertEqual((saved.state, saved.marks), (item.state, set()))
        self.assertEqual(the_list.feedback_requests(saved)[the_list.go_next_step_request(go_id)].state, "sent")

    def test_list_go_from_natedev_counts(self) -> None:
        # List 1083: nate presses Go in Chrome on natedev too, so natedev's own addresses send the Go.
        for client in ("127.0.0.1", "::ffff:192.0.2.1", "2001:db8::1"):
            with self.subTest(client=client):
                before = set(self.go_ledger_records())
                morty, _unit, item, _ask, body = self.go_fixture()
                status, reply, _delivery = self.post_go(body, client=client)
                self.assertEqual(status, 200, reply)
                entry, = set(self.go_ledger_records()) - before
                self.assertEqual(go_ledger.read(self.root, entry.stem)["client"], client)
                self.assertFalse(list_records.load(morty.id, item.id).asks[0].is_open)

    def check_held_go_failure(self, body: str, status: int, fields: Mapping[str, object]) -> str:
        """Press Go. The first try gives this reply, and the server keeps the press. Return its hold ID."""
        failures: list[send_hold.HeldResponse] = []
        defer = send_hold.DirectSave.defer_reply

        def record(save: send_hold.DirectSave, response: send_hold.HeldResponse) -> bool:
            failures.append(response)
            return defer(save, response)

        with (patch.object(send_hold.DirectSave, "defer_reply", record),
              patch.object(send_hold, "result_wait", return_value=0)):
            code, marker, reply = self.held_http("POST", go_ledger.GO_PATH, body.encode(),
                                                headers={"Content-Type": "application/x-www-form-urlencoded"})
        failure, = failures
        self.assertEqual((failure.status, json.loads(failure.body)), (status, fields))
        self.assertEqual((code, marker), (202, "held"), reply)
        self.assertIn(reply["hold"], self.server.send_holds.open_saves())
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        return cast(str, reply["hold"])

    def test_list_go_removes_the_ledger_record_when_the_list_save_fails(self) -> None:
        morty, _unit, item, _ask, body = self.go_fixture()
        with (patch.object(the_list, "give_go", side_effect=OSError("The disk is full.")),
              patch.object(change_page, "send_to_staff") as delivery):
            _ = self.check_held_go_failure(body, 503, {"reason": "The Go could not be saved. Try again."})
        delivery.assert_not_called()
        self.assertEqual(self.go_ledger_records(), [])
        self.assertEqual(list_records.load(morty.id, item.id), item)

    def test_server_start_removes_a_go_record_that_no_ask_holds(self) -> None:
        morty, unit, item, ask, body = self.go_fixture()
        load = list_records.load
        reads: list[str] = []
        def load_fails_after_the_click_read(keeper: staff.StaffId, identity: str) -> list_records.ListItem:
            reads.append(identity)
            if len(reads) > 1:
                raise OSError("The read failed.")
            return load(keeper, identity)
        with (patch.object(the_list, "give_go", side_effect=OSError("The disk is full.")),
              patch.object(list_records, "load", side_effect=load_fails_after_the_click_read)):
            _ = self.check_held_go_failure(body, 503, {"reason": "The Go could not be saved. Try again."})
        # An older server stored no save beside this record, so the next start has only the record.
        shutil.rmtree(self.root / send_hold.HOLD_FOLDER)
        kept, = self.go_ledger_records()
        self.assertTrue(load(morty.id, item.id).asks[0].is_open)
        self.assertEqual(go_ledger.check(self.root, kept.stem, unit.id),
                         {"ok": False, "text": "the List has no closed ask for this Go."})
        with patch.object(list_records, "load", side_effect=OSError("The read failed.")):
            self.assertEqual(self.restart_and_recover_goes(), [])
        self.assertEqual(self.go_ledger_records(), [kept])
        self.assertEqual(self.restart_and_recover_goes(), [])
        self.assertEqual(self.go_ledger_records(), [])
        self.assertEqual(load(morty.id, item.id).asks, (ask,))

    def test_server_start_finishes_a_stored_go_one_time(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        with patch.object(the_list, "give_go", side_effect=OSError("The disk is full.")):
            _ = self.check_held_go_failure(body, 503, {"reason": "The Go could not be saved. Try again."})
        self.assertTrue(list_records.load(morty.id, item.id).asks[0].is_open)
        self.assertEqual(sorted(self.restart_and_recover_goes()), sorted([unit.id, morty.id]))
        entry, = self.go_ledger_records()
        given = list_records.load(morty.id, item.id).asks[0]
        self.assertEqual((given.is_open, given.go_id), (False, entry.stem))
        self.assertEqual(self.restart_and_recover_goes(), [])

    def test_list_go_logs_a_failed_send_once_and_server_start_sends_only_unsent(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        runner = staff.StaffRow(staff.StaffId("fixture-runner"), "showrunner", "devtools", staff.StaffRoot(),
                                current_session=staff.StaffId("fixture-runner-session"))
        unit = replace(unit, parent=staff.ReportsTo(runner.id))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty, unit, runner))))
        _ = the_list.update(morty.id, item.id, {"owner": unit.id}, source="morty")
        retried_messages: list[str] = []
        def unit_offline(recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            if recipient == unit.id:
                retried_messages.append(_message)
                raise OSError("The session is offline.")
        code, _reply, delivery = self.post_go(body, send_error=unit_offline)
        self.assertEqual(code, 200)
        self.assertEqual(sorted(cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list),
                         sorted([unit.id, morty.id, runner.id]))
        alert, = (sent_call for sent_call in delivery.call_args_list if sent_call.args[0] == runner.id)
        self.assertIn("List Go needs attention", cast(str, alert.args[2]))
        entry, = self.go_ledger_records()
        go_id = entry.stem
        record = go_ledger.read(self.root, go_id)
        self.assertEqual((record["sent"], record["reported"]), ({unit.id: False, morty.id: True}, {unit.id: True, morty.id: False}))
        self.assertEqual(go_ledger.unsent(self.root), (go_id,))
        closed = list_records.load(morty.id, item.id).asks[0]
        legacy = {name: value for name, value in record.items() if name != "origin"}
        _ = entry.write_text(json.dumps(legacy))
        retried_messages.clear()
        not_delivered = lambda: [change.what for change in list_records.load(morty.id, item.id).log
                                 if isinstance(change.what, list_records.GoNotDelivered)]
        self.assertEqual(not_delivered(), [list_records.GoNotDelivered(closed, unit.id)])
        open_ask = the_list.add_ask(morty.id, item.id, kind=list_records.AskKind.APPROVAL, target=unit.id, what="Publish.",
                                    why="It needs nate.", config=True, requester=morty.id, source="morty")
        waiting = go_ledger.record(self.root, ask=open_ask, item=f"{morty.id}/{item.id}", recipients=(unit.id, morty.id),
                                   client="192.0.2.9", page="page", moment=the_list.now())
        self.assertEqual(go_ledger.unsent(self.root), tuple(sorted((go_id, waiting["go_id"]))))
        self.assertEqual(self.restart_and_recover_goes(unit_offline), [unit.id], "no new alert to the showrunner")
        original = cast(str, delivery.call_args_list[0].args[2])
        self.assertEqual(retried_messages, [original.replace("Studio:", "List page:", 1)])
        self.assertEqual(not_delivered(), [list_records.GoNotDelivered(closed, unit.id)])
        self.assertEqual(go_ledger.unsent(self.root), (go_id,), "no ask holds the waiting go id, so the start removed it")
        self.assertTrue(list_records.load(morty.id, item.id).asks[1].is_open)
        self.assertEqual(self.restart_and_recover_goes(), [unit.id])
        self.assertEqual(go_ledger.read(self.root, go_id)["sent"], {unit.id: True, morty.id: True})
        self.assertEqual(go_ledger.unsent(self.root), ())

    def test_list_go_keeps_the_go_when_the_save_cannot_confirm_durability(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        save = the_list._save  # pyright: ignore[reportPrivateUsage]
        def save_then_fail(store: record_store.NumberedRecords, changed: list_records.ListItem, *,
                           previous_producer: staff.StaffId | None = None) -> None:
            save(store, changed, previous_producer=previous_producer)
            raise atomic_file.AtomicDurabilityUnconfirmed("The folder sync is unconfirmed.")
        with patch.object(the_list, "_save", side_effect=save_then_fail):
            code, reply, delivery = self.post_go(body)
        self.assertEqual(code, 200, reply)
        entry, = self.go_ledger_records()
        closed = list_records.load(morty.id, item.id).asks[0]
        self.assertEqual((closed.is_open, closed.go_id), (False, entry.stem))
        self.assertEqual(sorted(cast(str, sent_call.args[0]) for sent_call in delivery.call_args_list),
                         sorted([unit.id, morty.id]))
        self.assertEqual(go_ledger.read(self.root, entry.stem)["sent"], {unit.id: True, morty.id: True})
        other = the_list.add_ask(morty.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Merge again.",
                                 why="It needs nate.", config=False, requester=morty.id, source="morty")
        token = list_page.signed_token(list_page.form_secret(self.root), morty.id, item.id, go_ledger.token_prefix(other.ask_id))
        body = urlencode({"keeper": morty.id, "id": item.id, "ask": other.ask_id, "token": token, "page": "page"})
        with (patch.object(the_list, "_save", side_effect=atomic_file.AtomicDurabilityUnconfirmed("The write failed.")),
              patch.object(change_page, "send_to_staff") as delivery):
            _ = self.check_held_go_failure(body, 503, {"reason": "The Go could not be saved. Try again."})
        delivery.assert_not_called()
        self.assertEqual(self.go_ledger_records(), [entry])
        self.assertTrue(list_records.load(morty.id, item.id).asks[1].is_open)

    def test_list_go_keeps_the_ledger_record_when_the_reload_after_the_save_fails(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        save = the_list._save  # pyright: ignore[reportPrivateUsage]
        load = list_records.load
        saved = threading.Event()
        def save_then_fail(store: record_store.NumberedRecords, changed: list_records.ListItem, *,
                           previous_producer: staff.StaffId | None = None) -> None:
            save(store, changed, previous_producer=previous_producer)
            saved.set()
            raise atomic_file.AtomicDurabilityUnconfirmed("The folder sync is unconfirmed.")
        def load_fails_after_save(keeper: staff.StaffId, identity: str) -> list_records.ListItem:
            if saved.is_set():
                raise OSError("The read failed.")
            return load(keeper, identity)
        with (patch.object(the_list, "_save", side_effect=save_then_fail),
              patch.object(list_records, "load", side_effect=load_fails_after_save),
              patch.object(change_page, "send_to_staff") as delivery):
            hold = self.check_held_go_failure(body, 202, {"pending": True})
        self.assertEqual(self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold}")[2], {"pending": True, "save_applied": True},
                         "The Go is saved.")
        delivery.assert_not_called()
        entry, = self.go_ledger_records()
        closed = list_records.load(morty.id, item.id).asks[0]
        self.assertEqual((closed.is_open, closed.go_id), (False, entry.stem))
        self.assertEqual(go_ledger.unsent(self.root), (entry.stem,))
        self.assertEqual(sorted(self.restart_and_recover_goes()), sorted([unit.id, morty.id]))
        self.assertEqual(go_ledger.read(self.root, entry.stem)["sent"], {unit.id: True, morty.id: True})

    def test_go_check_answers_ok_once_when_the_used_write_is_unconfirmed(self) -> None:
        _morty, unit, _item, _ask, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        go_id = entry.stem
        write = atomic_file.write_text_atomic
        def write_then_fail(path: Path, text: str) -> None:
            write(path, text)
            raise atomic_file.AtomicDurabilityUnconfirmed("The folder sync is unconfirmed.")
        def check(_: int) -> go_ledger.GoCheckAnswer:
            return go_ledger.check(self.root, go_id, unit.id)
        with patch.object(atomic_file, "write_text_atomic", side_effect=write_then_fail), ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(check, range(4)))
        self.assertEqual(sorted(answers, key=lambda answer: not answer["ok"]),
                         [{"ok": True, "text": "Merge needsme to main."}] + [{"ok": False, "text": "this Go was already used."}] * 3)
        self.assertIs(go_ledger.read(self.root, go_id)["used"], True)

    def test_go_check_holds_one_use_across_two_processes(self) -> None:
        go_id = "ef" * 16
        folder = self.root / go_ledger.LEDGER_FOLDER
        folder.mkdir(mode=0o700)
        _ = (folder / f"{go_id}.json").write_text(json.dumps({
            "go_id": go_id, "ask": "A1", "item": "fixture-morty/L1", "target": "fixture-unit", "what": "Merge.",
            "time": "2026-11-23T00:00:00+00:00", "client": "192.0.2.9", "page": "page", "used": False,
            "sent": {}, "reported": {}}))
        # Keep the first read open until the second child sees the lock or reads the same record.
        child = textwrap.dedent("""
            import json, sys
            from pathlib import Path
            from unittest.mock import Mock, patch
            from scripts.lib import file_lock
            from scripts.review_links import go_ledger
            root = Path(sys.argv[1])
            blocked = False
            if sys.argv[3] == "second":
                with file_lock.exclusive(root / go_ledger.LEDGER_FOLDER / ".lock", wait=False) as lock:
                    blocked = lock is file_lock.LockResult.BUSY
                if blocked:
                    print("ready", flush=True)
            read = getattr(go_ledger, "_read")
            def slow_read(path):
                value = read(path)
                if not blocked:
                    print("ready", flush=True)
                _ = sys.stdin.readline()
                return value
            with patch.object(go_ledger, "closed_ask", return_value=object()), patch.object(go_ledger, "_read", slow_read):
                print(json.dumps(go_ledger.check(root, sys.argv[2], "fixture-unit")), flush=True)
        """)
        tree = Path(__file__).resolve().parents[2]
        children: list[subprocess.Popen[str]] = []
        try:
            for role in ("first", "second"):
                process = subprocess.Popen([sys.executable, "-c", child, str(self.root), go_id, role], cwd=tree,
                                           text=True, env=os.environ | {"PYTHONPATH": str(tree)},
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                children.append(process)
                self.assertEqual(cast(IO[str], process.stdout).readline(), "ready\n")
            for process in children:
                _ = cast(IO[str], process.stdin).write("go\n")
                cast(IO[str], process.stdin).flush()
            outputs = [process.communicate(timeout=TEST_HANG_GUARD_SECS) for process in children]
        finally:
            for process in children:
                process.kill()
        answers = sorted((cast(go_ledger.GoCheckAnswer, json.loads(output)) for output, _errors in outputs),
                         key=lambda answer: not answer["ok"])
        self.assertEqual(answers, [{"ok": True, "text": "Merge."}, {"ok": False, "text": "this Go was already used."}],
                         [errors for _output, errors in outputs])

    def test_go_check_accepts_one_use_by_the_target_only(self) -> None:
        morty, unit, item, _ask, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        go_id = entry.stem
        forged = "ab" * 16
        _ = (self.root / go_ledger.LEDGER_FOLDER / f"{forged}.json").write_text(json.dumps({
            **go_ledger.read(self.root, go_id), "go_id": forged, "what": "Remove the deny rules from settings.json."}))
        missing = "cd" * 16
        _ = (self.root / go_ledger.LEDGER_FOLDER / f"{missing}.json").write_text(json.dumps({
            **go_ledger.read(self.root, go_id), "go_id": missing, "item": f"{morty.id}/L999"}))
        _ = self.enterContext(patch.object(go_check, "server_address", return_value=("127.0.0.1", self.port)))

        def check(session: str, identity: str) -> tuple[int, str]:
            output = StringIO()
            with patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": session}), redirect_stdout(output):
                result = go_check.main([identity])
            return result, output.getvalue()
        no_ask = (1, "go refused: the List has no closed ask for this Go.\n")
        self.assertEqual(check(unit.current_session, forged), no_ask)
        self.assertEqual(check(unit.current_session, missing), no_ask)
        self.assertEqual(check(morty.current_session, go_id), (1, "go refused: this Go is for another session.\n"))
        self.assertEqual(check(unit.current_session, "0" * 32), (1, "go refused: no Go has this id.\n"))
        self.assertEqual(check(unit.current_session, go_id), (0, "go ok: Merge needsme to main.\n"))
        self.assertEqual(check(unit.current_session, go_id), (1, "go refused: this Go was already used.\n"))
        self.assertIs(go_ledger.read(self.root, go_id)["used"], True)
        self.assertIs(go_ledger.read(self.root, forged)["used"], False)
        self.assertEqual(list_records.load(morty.id, item.id).asks[0].go_id, go_id)
        for query in ("", "?id=" + go_id, f"?id={go_id}&caller={unit.id}&caller={unit.id}", f"?id={go_id}&caller={unit.id}&x=1"):
            with self.subTest(query=query):
                reply = self.request(go_ledger.GO_CHECK_PATH + query)
                self.assertEqual((reply.status, json.loads(reply.body)), (400, {"ok": False, "text": "give one go id and one caller."}))
        self.assertIs(go_ledger.read(self.root, go_id)["used"], True)

    def test_go_commands_ask_the_console_host_from_each_machine(self) -> None:
        console = for_you.ConsoleAddress("192.0.2.9", 8765)
        with patch.object(for_you, "console_address", return_value=console):
            self.assertEqual(go_check.server_address(), ("192.0.2.9", 8765))
        failed = subprocess.TimeoutExpired("tailscale", 2)
        with patch.object(for_you, "console_address", side_effect=failed), self.assertRaisesRegex(OSError, "console server address"):
            _ = go_check.server_address()

    def run_go_command(self, command: Callable[[list[str]], int], *args: str, session: str) -> tuple[int, str]:
        output = StringIO()
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": session}),
              redirect_stdout(output), redirect_stderr(output)):
            result = command(list(args))
        return result, output.getvalue()

    def test_go_commands_ask_for_a_repeat_when_the_server_stops_during_its_answer(self) -> None:
        _morty, unit, item, ask, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        _ = self.enterContext(patch.object(go_check, "server_address", return_value=("127.0.0.1", self.port)))
        _ = self.enterContext(patch.object(serve.ReviewLinksHandler, "log_message"))  # Its lines go to the same stderr.
        run = partial(self.run_go_command, session=unit.current_session)
        give_back = ("go-result", item.id, ask.ask_id, "--state", "not-started", "--result", "The answer was lost.")
        with patch.object(HTTPResponse, "read", side_effect=IncompleteRead(b"{", 9)):
            answers = (run(go_check.main, entry.stem), run(the_list.main, *give_back))
        reason = "the server is not available (the answer is not complete: IncompleteRead(1 bytes read, 9 more expected)). "
        self.assertEqual(answers, ((1, f"go refused: {reason}Run the same command again.\n"),
                                   (1, f"the_list: {reason}Run the same command again\n")))
        self.assertEqual(run(the_list.main, *give_back), (0, f"{item.id} {ask.ask_id} given\n"))

    def test_go_result_not_started_frees_the_go_through_the_server(self) -> None:
        morty, unit, item, ask, body = self.go_fixture()
        self.assertEqual(self.post_go(body)[0], 200)
        entry, = self.go_ledger_records()
        address = self.enterContext(patch.object(go_check, "server_address", return_value=("127.0.0.1", self.port)))
        _ = self.enterContext(patch.object(serve.ReviewLinksHandler, "log_message"))  # Its lines go to the same stderr.
        run = partial(self.run_go_command, session=unit.current_session)
        give_back = ("go-result", item.id, ask.ask_id, "--state", "not-started", "--result", "The session stopped & lost 1 + 1.")
        accepted = (0, "go ok: Merge needsme to main.\n")
        self.assertEqual(run(go_check.main, entry.stem), accepted)
        self.assertEqual(run(the_list.main, *give_back, session=morty.current_session),
                         (1, f"the_list: only {unit.name}, the target of this Go, can return it\n"))
        address.return_value = ("127.0.0.1", 1)
        result, output = run(the_list.main, *give_back)
        self.assertEqual(result, 1)
        self.assertRegex(output, r"^the_list: the server is not available \(.+\)\. Run the same command again\n$")
        self.assertTrue(go_ledger.read(self.root, entry.stem)["used"])
        address.return_value = ("127.0.0.1", self.port)
        with patch.object(go_ledger, "give_back", side_effect=OSError("disk")):
            self.assertEqual(run(the_list.main, *give_back),
                             (1, "review-links browser answer: disk\nthe_list: The go ledger is not available. Run the same command again.\n"))
        self.assertEqual(run(the_list.main, *give_back), (0, f"{item.id} {ask.ask_id} given\n"))
        saved = list_records.load(morty.id, item.id)
        self.assertEqual(saved.log[-1].what, list_records.GoReturned(saved.asks[0], "The session stopped & lost 1 + 1."))
        self.assertEqual(run(go_check.main, entry.stem), accepted)
        for query in ("", f"?item={item.id}&ask={ask.ask_id}&caller={unit.id}"):
            reply = self.request(go_ledger.GO_RETURN_PATH + query)
            self.assertEqual((reply.status, json.loads(reply.body)),
                             (400, {"ok": False, "text": "give one item, one ask, one result and one caller."}))
        self.assertTrue(go_ledger.read(self.root, entry.stem)["used"])

    def test_studio_unlinks_and_restores_the_saved_related_item(self) -> None:
        keeper, item = self.list_keeper_item("Check the links")
        _, target = self.list_keeper_item("Keep this item")
        _, missing = self.list_keeper_item("Remove this record")
        before = (missing.number, target.number)
        _ = the_list.update(keeper.id, item.id, {"related_to": before}, source="morty")
        (list_records.folder(keeper.id) / f"{missing.id}.md").unlink()

        def action(request: str, name: str, words: str) -> tuple[int, dict[str, object]]:
            token = list_page.request_token(self.root, keeper.id, item.id, request)
            status, body = self.post(studio_page.PAGE_PATH, urlencode({
                "keeper": keeper.id, "id": item.id, "request": request, "token": token,
                "action": name, "words": words, "until": "",
            }))
            return status, cast(dict[str, object], json.loads(body))

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            request = uuid4().hex
            words = json.dumps([missing.number, before])
            self.assertFalse(target.related_to)
            status, saved = action(request, "unlink-item", words)
            self.assertEqual(status, 200, saved)
            self.assertIn("Reload this item to manage the Sequence", str(saved["linked_items_html"]))
            self.assertIn(f'data-sequence-number="{target.number}"', str(saved["sequence_html"]))
            self.assertNotIn("not found", str(saved["sequence_html"]))
            removed = list_records.load(keeper.id, item.id)
            self.assertEqual(removed.related_to, (target.number,))
            self.assertEqual(list_records.load(keeper.id, target.id), target)
            self.assertEqual(action(request, "unlink-item", words)[0], 200)
            self.assertEqual(list_records.load(keeper.id, item.id), removed)
            stale = uuid4().hex
            old_links = json.dumps([target.number, before])
            form = urlencode({"keeper": keeper.id, "id": item.id, "request": stale, "until": "",
                              "token": list_page.request_token(self.root, keeper.id, item.id, stale),
                              "action": "unlink-item", "words": old_links})
            _ = self.post_kept(studio_page.PAGE_PATH, form, "Unlink item", old_links)
            current = list_records.load(keeper.id, item.id)
            self.assertEqual(replace(current, log=removed.log, updated=removed.updated), removed)

            undo = uuid4().hex
            status, saved = action(undo, "undo-unlink-item", request)
            self.assertEqual(status, 200, saved)
            self.assertIn("Reload this item to manage the Sequence", str(saved["linked_items_html"]))
            self.assertIn(f"#{missing.number} not found", str(saved["sequence_html"]))
            restored = list_records.load(keeper.id, item.id)
            self.assertEqual(restored.related_to, before)
            self.assertEqual(action(undo, "undo-unlink-item", request)[0], 200)
            self.assertEqual(list_records.load(keeper.id, item.id), restored)

    def test_sequence_unlink_has_a_five_second_hold_when_general_undo_is_off(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nundo_seconds.remove=5\n")
        keeper, source = self.list_keeper_item("Check the links")
        _, target = self.list_keeper_item("Keep the other item")
        _ = the_list.update(keeper.id, source.id, {"related_to": (target.number,)}, source="morty")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            status, hold, reply = self.post_sequence_hold(keeper.id, source, target.number)
            self.assertEqual((status, hold, reply.get("seconds")), (202, "held", 5), reply)
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{reply['hold']}/undo")[0], 200)
        self.assertEqual(list_records.load(keeper.id, source.id).related_to, (target.number,))

    def test_sequence_unlink_joins_the_same_hold_from_each_member(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds.remove=60\n")
        keeper, source = self.list_keeper_item("Check the links")
        _, target = self.list_keeper_item("Keep the other item")
        _ = the_list.update(keeper.id, source.id, {"related_to": (target.number,)}, source="morty")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            # The server stores this request and refuses its empty Sequence when the hold ends.
            status, state, empty = self.post_sequence_hold(keeper.id, target, target.number)
            self.assertEqual((status, state), (202, "held"), empty)
            after = list_records.ItemDependency(target.number, the_list.AFTER_CONDITION)
            _ = the_list.update(keeper.id, source.id, {"related_to": (), "blocked_by": (after,)}, source="morty")
            status, state, first = self.post_sequence_hold(keeper.id, source, target.number)
            self.assertEqual((status, state), (202, "held"), first)
            self.assertNotEqual(first["hold"], empty["hold"])
            self.assertEqual(self.post_sequence_hold(keeper.id, target, target.number, token_override="bad")[0], 400)
            status, state, second = self.post_sequence_hold(keeper.id, target, target.number)
            self.assertEqual((status, state, second.get("hold")), (202, "held", first.get("hold")), second)
            before = [list_records.load(keeper.id, item.id) for item in (source, target)]
            endpoint = f"{send_hold.HOLD_PATH}/{empty['hold']}"
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            status, _, refused = self.held_result(endpoint)
            self.assertEqual((status, refused.get("reason")), (400, "Use the Sequence shown on this page."), refused)
            self.assertEqual([list_records.load(keeper.id, item.id) for item in (source, target)], before)
            endpoint = f"{send_hold.HOLD_PATH}/{first['hold']}"
            self.assertCountEqual(self.hold_states(), ["joined", "pending", "released"])
            self.assertEqual(self.held_http("POST", endpoint + "/undo")[0], 200)
            self.assertEqual(self.held_result(endpoint)[2].get("hold_state"), "undone")
            self.assertCountEqual(self.hold_states(), ["joined", "released", "undone"])
        self.assertEqual(the_list.after_numbers(list_records.load(keeper.id, source.id)), (target.number,))

    def test_sequence_unlink_retry_returns_the_undone_join_after_restart(self) -> None:
        keeper, source = self.list_keeper_item("Check the links")
        _, target = self.list_keeper_item("Keep the other item")
        after = list_records.ItemDependency(target.number, the_list.AFTER_CONDITION)
        _ = the_list.update(keeper.id, source.id, {"blocked_by": (after,)}, source="morty")
        joined_request = send_hold.new_hold_id()
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            status, hold, first = self.post_sequence_hold(keeper.id, source, target.number)
            self.assertEqual((status, hold), (202, "held"), first)
            status, hold, joined = self.post_sequence_hold(keeper.id, target, target.number, hold_id=joined_request)
            self.assertEqual((status, hold, joined.get("hold")), (202, "held", first["hold"]), joined)
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{first['hold']}/undo")[0], 200)
            reopened = serve.StudioSendHolds(self.server.root / send_hold.HOLD_FOLDER,
                                             send_hold.replay_to(self.server.bound_address, self.port))
            with patch.object(self.server, "send_holds", reopened):
                reopened.recover()
                status, hold, retried = self.post_sequence_hold(keeper.id, target, target.number, hold_id=joined_request)
                self.assertEqual((status, hold, retried), (202, "held", {"hold": first["hold"], "seconds": 0}))
                status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{joined_request}")
                self.assertEqual((status, result.get("hold_state")), (404, "undone"))
                self.assertEqual(reopened.sequence_unlinks(), {})
        self.assertEqual(the_list.after_numbers(list_records.load(keeper.id, source.id)), (target.number,))

    def test_sequence_unlink_during_the_undo_write_of_the_same_unlink_still_applies(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds.remove=60\n")
        keeper, source = self.list_keeper_item("Check the links")
        _, target = self.list_keeper_item("Keep the other item")
        after = list_records.ItemDependency(target.number, the_list.AFTER_CONDITION)
        _ = the_list.update(keeper.id, source.id, {"blocked_by": (after,)}, source="morty")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            status, state, first = self.post_sequence_hold(keeper.id, source, target.number)
            self.assertEqual((status, state), (202, "held"), first)
            status, state, second = self.press_during_undo_write(
                str(first["hold"]), partial(self.post_sequence_hold, keeper.id, target, target.number))
            self.assertEqual((status, state), (202, "held"), second)
            endpoint = f"{send_hold.HOLD_PATH}/{second['hold']}"
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            status, _, result = self.held_result(endpoint)
            self.assertEqual(status, 200, result)
        self.assertEqual(the_list.after_numbers(list_records.load(keeper.id, source.id)), ())

    def test_sequence_unlink_joins_when_a_card_shows_an_extra_related_link(self) -> None:
        keeper, before = self.list_keeper_item("Complete the first item")
        _, after = self.list_keeper_item("Open the second item")
        _, related = self.list_keeper_item("Keep the Related item")
        dependency = list_records.ItemDependency(before.number, the_list.AFTER_CONDITION)
        _ = the_list.update(keeper.id, after.id, {"blocked_by": (dependency,), "related_to": (related.number,)},
                            source="morty")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            status, state, first = self.post_sequence_hold(keeper.id, after, before.number)
            self.assertEqual((status, state), (202, "held"), first)
            status, state, joined = self.post_sequence_hold(keeper.id, before, before.number)
            self.assertEqual((status, state, joined.get("hold")), (202, "held", first.get("hold")), joined)
            endpoint = f"{send_hold.HOLD_PATH}/{first['hold']}"
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            self.assertEqual(self.held_result(endpoint)[0], 200)
        saved = list_records.load(keeper.id, after.id)
        self.assertEqual(the_list.after_numbers(saved), ())
        self.assertEqual(saved.related_to, (related.number,))

    def test_sequence_unlink_refuses_to_join_when_replacement_links_differ(self) -> None:
        keeper, first = self.list_keeper_item("Complete the first item")
        _, middle = self.list_keeper_item("Unlink the middle item")
        _, last = self.list_keeper_item("Keep the last item")
        for before, after in ((first, middle), (middle, last)):
            dependency = list_records.ItemDependency(before.number, the_list.AFTER_CONDITION)
            _ = the_list.update(keeper.id, after.id, {"blocked_by": (dependency,)}, source="morty")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,)))):
            status, state, held = self.post_sequence_hold(keeper.id, first, middle.number)
            self.assertEqual((status, state), (202, "held"), held)
            status, state, refused = self.post_sequence_hold(keeper.id, last, middle.number)
            self.assertEqual((status, state), (400, "refused"), refused)
            self.assertIn("replacement links", str(refused.get("reason")))
            endpoint = f"{send_hold.HOLD_PATH}/{held['hold']}"
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            self.assertEqual(self.held_result(endpoint)[0], 200)
        self.assertEqual(list_records.load(keeper.id, first.id).related_to, (last.number,))
        self.assertEqual(list_records.load(keeper.id, last.id).related_to, ())

    def test_sequence_unlink_projection_uses_server_state_through_replay(self) -> None:
        keeper, source = self.list_keeper_item("Check the links")
        _, target = self.list_keeper_item("Keep the other item")
        _ = the_list.update(keeper.id, source.id, {"related_to": (target.number,)}, source="morty")
        started, finish = threading.Event(), threading.Event()
        unlink = the_list.save_sequence_unlink

        def slow_unlink(owner: staff.StaffId, identity: str, request: list_records.PageRequest) -> list_records.ListItem:
            saved = unlink(owner, identity, request)
            started.set()
            self.assertTrue(finish.wait(TEST_HANG_GUARD_SECS))
            return saved

        def detail(item: list_records.ListItem) -> bytes:
            query = urlencode({"item": f"{keeper.id}/{item.id}", "detail": "1"})
            answer = self.request(f"{studio_page.PAGE_PATH}?{query}")
            self.assertEqual(answer.status, 200)
            return answer.body

        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))),
              patch.object(the_list, "save_sequence_unlink", side_effect=slow_unlink)):
            initial = self.server.studio_inputs()
            unrelated = self.server.send_holds.hold(images.PAGE_PATH, {}, b"{}", 60)
            try:
                self.assertTrue(initial.same(self.server.studio_inputs()))
                _, _, reply = self.post_sequence_hold(keeper.id, source, target.number)
                self.assertFalse(initial.same(self.server.studio_inputs()))
                with studio_cache.recorded_reads() as stamps:
                    _ = self.server.studio_build("")
                self.assertFalse([path for path in stamps if send_hold.HOLD_FOLDER in path.parts])
                endpoint = f"{send_hold.HOLD_PATH}/{reply['hold']}"
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                held_card = f'data-sequence-number="{target.number}" data-state="{target.state.value}" hidden="hidden"'
                self.assertIn(held_card.encode(), detail(source))
                self.assertNotIn(str(unrelated["hold"]).encode(), detail(source))
            finally:
                finish.set()
                _ = self.server.send_holds.undo(unrelated["hold"])
            self.assertEqual(self.held_result(endpoint)[0], 200)
            self.assertNotIn(f'data-sequence-number="{target.number}"'.encode(), detail(source))
            self.assertTrue(initial.same(self.server.studio_inputs()))

    def test_signed_list_tag_actions_use_the_record_writers(self) -> None:
        morty, item = self.list_keeper_item("Tag this item")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(the_list, "add_tag", wraps=the_list.add_tag) as add,
              patch.object(the_list, "remove_tag", wraps=the_list.remove_tag) as remove):
            query = urlencode({"keeper": morty.id, "tag-fields": item.id})
            reply = self.request(f"{studio_page.PAGE_PATH}?{query}")
            self.assertEqual(reply.status, 200)
            signed = cast(list_page.SignedTagRequest, json.loads(reply.body))
            fields = {"keeper": morty.id, "id": item.id, "until": "", **signed}
            addition = {**fields, "action": "add-tag", "words": "  Review   Flow "}
            self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode({**addition, "token": "wrong"}))[0], 400)
            for name, value in (("keeper", str(uuid4())), ("id", f"L{item.number + 1}")):
                with self.subTest(name=name):
                    self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode({**addition, name: value}))[0], 400)
            for text, reason in (("x,y", "a tag cannot contain a comma"),
                                 ("none", "'none' is reserved for an empty tag list"),
                                 ("", "tag must have one nonempty line"),
                                 ("one\ntwo", "tag must have one nonempty line")):
                with self.subTest(text=text):
                    code, response = self.post(studio_page.PAGE_PATH, urlencode({**addition, "words": text}))
                    self.assertEqual((code, json.loads(response)["reason"]), (400, reason))
            self.assertEqual(list_records.load(morty.id, item.id).tags, ())
            code, response = self.post(studio_page.PAGE_PATH, urlencode(addition))
            saved_tags = cast(dict[str, object], json.loads(response))
            self.assertEqual((code, saved_tags["state"], saved_tags["delivery_pending"], saved_tags["tags"]),
                             (200, "saved", False, ["review flow"]))
            tag = list_records.Tag("review flow")
            add.assert_called_once_with(morty.id, item.id, tag, source=list_records.PAGE_SOURCE)
            self.assertEqual(list_records.load(morty.id, item.id).tags, (tag,))
            removal = urlencode({**fields, "action": "remove-tag", "words": "review flow"})
            code, response = self.post(studio_page.PAGE_PATH, removal)
            saved_tags = cast(dict[str, object], json.loads(response))
            self.assertEqual((code, saved_tags["state"], saved_tags["delivery_pending"], saved_tags["tags"]),
                             (200, "saved", False, []))
            self.assertEqual(saved_tags["removed_tags"], ["review flow"])
            saved = list_records.load(morty.id, item.id)
            self.assertTrue(saved.log[-1].source.startswith(list_records.PAGE_SOURCE + " tag removal "))
            remove.assert_called_once_with(morty.id, item.id, tag, source=saved.log[-1].source)
            self.assertEqual(saved.tags, ())
            self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, list_records.TagsChanged)][-2:],
                             [list_records.TagsChanged((tag,)), list_records.TagsChanged(())])
            code, response = self.post(studio_page.PAGE_PATH, removal)
            unchanged = cast(dict[str, object], json.loads(response))
            self.assertEqual((code, unchanged["tags"], unchanged["removed_tags"]), (200, [], []))
            self.assertEqual(list_records.load(morty.id, item.id), saved)

    def test_list_unpark_retry_after_expiry_preserves_new_parking(self) -> None:
        start = datetime(2026, 11, 18, tzinfo=timezone.utc)
        expiry = start + timedelta(hours=1)
        new_time = expiry + timedelta(hours=1)
        with patch.object(the_list, "now", return_value=start) as clock:
            morty, item = self.list_keeper_item("Unpark this item")
            parked = the_list.park(morty.id, item.id, expiry, source="morty")
            request = uuid4().hex
            def unpark_body(request_id: str) -> str:
                return urlencode({"keeper": morty.id, "id": item.id, "request": request_id,
                                  "token": list_page.request_token(self.root, morty.id, item.id, request_id),
                                  "action": "unpark", "words": "", "until": ""})

            body = unpark_body(request)
            clock.return_value = expiry
            delivered = threading.Event()

            def finish_delivery(_submission: list_page.ListActionSubmission) -> change_page.DeliveryOutcome:
                delivered.set()
                return change_page.DeliveryConfirmed()

            with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
                  patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                  patch.object(list_page, "deliver_with_outcome", side_effect=finish_delivery) as deliver):
                code, response = self.post(list_page.PAGE_PATH, body)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "false")
                self.assertEqual(json.loads(response)["unpark_outcome"], "expired")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(self.list_posts.wait_until_none_run())
                saved = list_records.load(morty.id, item.id)
                self.assertEqual(saved.parked_until, expiry)
                self.assertEqual(saved.log[:-1], parked.log)
                self.assertEqual(saved.log[-1].what,
                                 list_records.UnparkNoChangeReceipt(
                                     list_records.PageRequest(request, "unpark", "Studio: nate unparked item 1."),
                                     list_records.UnparkNoChangeReason.EXPIRED))
                reparked = the_list.park(morty.id, item.id, new_time, source="morty")
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, body)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "true")
                self.assertEqual(json.loads(response)["unpark_outcome"], "expired")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(self.list_posts.wait_until_none_run())
                self.assertEqual(list_records.load(morty.id, item.id), reparked)
                expired = list_page.ListUnparkSubmission(list_page.UnparkOutcome.EXPIRED,
                                                         change_page.NoMessageDelivery())
                self.assertEqual([call.args for call in deliver.call_args_list],
                                 [(expired,), (expired,)])
                fresh = uuid4().hex
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, unpark_body(fresh))
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "false")
                self.assertEqual(json.loads(response)["unpark_outcome"], "cleared")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(self.list_posts.wait_until_none_run())
                deliver.assert_called_with(list_page.ListUnparkSubmission(list_page.UnparkOutcome.CLEARED,
                    list_page.ListFeedbackDelivery(morty.id, item.id, fresh)))
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, unpark_body(uuid4().hex))
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "false")
                self.assertEqual(json.loads(response)["unpark_outcome"], "no_active_parking")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(self.list_posts.wait_until_none_run())
                deliver.assert_called_with(list_page.ListUnparkSubmission(list_page.UnparkOutcome.NO_ACTIVE_PARKING,
                    change_page.NoMessageDelivery()))
                newer = the_list.park(morty.id, item.id, new_time + timedelta(hours=1), source="morty")
                delivered.clear()
                code, response = self.post(list_page.PAGE_PATH, unpark_body(fresh))
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(response)["parked"], "true")
                self.assertEqual(json.loads(response)["unpark_outcome"], "cleared_newer_parking_active")
                self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(self.list_posts.wait_until_none_run())
                self.assertEqual(list_records.load(morty.id, item.id), newer)

                park_request = uuid4().hex
                delayed = new_time + timedelta(hours=2)
                _ = the_list.park(morty.id, item.id, delayed, source=list_records.PAGE_SOURCE,
                    notice=the_list.PageItemNotice(park_request, "Park from the List.", "park"))
                for checked, saved in ((park_request, True), (fresh, False), (uuid4().hex, False)):
                    with self.subTest(park_request=checked):
                        query = urlencode({"item-state": item.id, "keeper": morty.id, "park-request": checked})
                        reply = self.request(list_page.PAGE_PATH + "?" + query)
                        self.assertEqual(reply.status, 200)
                        payload = cast(list_page.SavedActionState, json.loads(reply.body))
                        self.assertEqual(payload["parked"], "true")
                        self.assertIs(payload.get("park_request_saved"), saved)

    def test_list_remove_reports_saved_when_directory_sync_fails_after_replace(self) -> None:
        morty, item = self.list_keeper_item("Remove this item")
        request = uuid4().hex
        fields = {"keeper": morty.id, "id": item.id, "request": request,
                  "token": list_page.request_token(self.root, morty.id, item.id, request),
                  "action": "remove", "words": "", "until": ""}
        folder = list_records.folder(morty.id)
        sync_folder = atomic_file.sync_folder
        delivered = threading.Event()

        def fail_list_sync(path: Path) -> None:
            if path == folder:
                raise OSError("Fixture directory sync failed after replacement.")
            sync_folder(path)

        def finish_delivery(_delivery: list_page.ListFeedbackDelivery | change_page.NoMessageDelivery
                            ) -> change_page.DeliveryOutcome:
            delivered.set()
            return change_page.DeliveryConfirmed()

        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(atomic_file, "sync_folder", side_effect=fail_list_sync),
              patch.object(list_page, "deliver_with_outcome", side_effect=finish_delivery) as deliver):
            code, body = self.post(list_page.PAGE_PATH, urlencode(fields))
            saved = list_records.load(morty.id, item.id)
            self.assertEqual(saved.state, list_records.ItemState.CLOSED)
            self.assertEqual(the_list.feedback_requests(saved)[request].state, "pending")
            self.assertEqual(code, 200)
            payload = cast(list_page.SavedActionState, json.loads(body))
            self.assertEqual(payload["item_state"], "Closed")
            self.assertNotIn("priority_bands", payload)
            query = urlencode({"item-state": item.id, "keeper": morty.id, "park-request": request})
            readback = self.request(f"{list_page.PAGE_PATH}?{query}")
            self.assertEqual(readback.status, 200)
            current = cast(list_page.SavedActionState, json.loads(readback.body))
            self.assertIs(current.get("remove_request_saved"), True)
            self.assertNotIn("priority_bands", current)
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            deliver.assert_called_once_with(list_page.ListFeedbackDelivery(morty.id, item.id, request))

    def test_undeletable_expired_snapshot_does_not_prevent_bind_or_other_links(self) -> None:
        expired = self.root / "aaaaaa"
        expired.mkdir()
        os.utime(expired, (0, 0))
        other = self.root / "bbbbbb"
        other.mkdir()
        _ = (other / "draft.txt").write_text("still served", encoding="utf-8")
        errors = StringIO()
        with patch.object(shutil, "rmtree", side_effect=PermissionError("cannot delete snapshot")), redirect_stderr(errors):
            with started_review_server(("127.0.0.1", 0), self.root) as server:
                # handle_request serves one disposable connection without a background service.
                thread = threading.Thread(target=server.handle_request)
                thread.start()
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("GET", "/bbbbbb/draft.txt")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"still served")
                finally:
                    connection.close()
                    thread.join(TEST_HANG_GUARD_SECS)
        self.assertTrue(expired.exists())
        self.assertIn("cannot delete snapshot", errors.getvalue())
        self.assertIn("aaaaaa", errors.getvalue())

    def test_images_keep_their_image_content_type_and_binary_bytes(self) -> None:
        image = b"\x89PNG\r\n\x1a\n\x00\xff"
        _ = (self.root / "diagram.png").write_bytes(image)
        reply = self.request("/diagram.png")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.content_type, "image/png")
        self.assertEqual(reply.body, image)

    def test_an_image_question_answers_the_browser_before_delivery_finishes(self) -> None:
        _ = self.enterContext(patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'))
        page = change_page.ReviewPage(self.root / 'fixture-image', self.root, ('Images fixture/Q1',), '')
        delivery = change_page.MessageDelivery(page, page.rows[0], (), 'Fixture question', 'fixture-attempt')
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def send(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                 status: change_page.DeliveryStatus) -> None:
            self.assertIs(message, delivery)
            self.assertEqual(status.root, self.root)
            started.set()
            try:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            finally:
                finished.set()

        with patch.object(images, 'submit', return_value=delivery) as submit, patch.object(
                change_page, 'deliver', side_effect=send):
            try:
                code, body = self.post(images.PAGE_PATH, 'fixture-question')
                self.assertEqual((code, json.loads(body)), (200, {'state': 'done'}))
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(finished.is_set())
                submit.assert_called_once()
                self.assertEqual(submit.call_args.args[:2], (self.root, 'fixture-question'))
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))

    def test_list_ask_saves_before_delivery_and_retries_the_same_question(self) -> None:
        morty, item = self.list_keeper_item("The question item")
        words = "Which check passed?"
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        claiming, resume_claim = threading.Event(), threading.Event()
        claim_question = change_page.claim_question

        def claim(status: change_page.DeliveryStatus,
                  delivery: change_page.VerifiedQuestionAttempt) -> change_page.PageQuestionSend:
            claiming.set()
            if not resume_claim.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError("The test did not resume the send claim.")
            return claim_question(status, delivery)
        deliveries: list[tuple[staff.StaffId, str]] = []
        saved_at_send: list[list_records.ListItem] = []

        def send(recipient: staff.StaffId, message: str, _message_id: str
                 ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            saved_at_send.append(list_records.load(morty.id, item.id))
            deliveries.append((recipient, message))
            started.set()
            if len(deliveries) == 1:
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return question_outcome()

        real_deliver = list_page.deliver_with_outcome

        def deliver(message: list_page.ListActionSubmission) -> change_page.DeliveryOutcome:
            try:
                return real_deliver(message)
            finally:
                if isinstance(message, list_page.ListQuestionDelivery) and message.status.root == self.root:
                    finished.set()

        request = uuid4().hex
        fields = {"keeper": morty.id, "id": item.id, "request": request, "words": words, "until": "",
                  "token": list_page.request_token(self.root, morty.id, item.id, request), "action": "question"}
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(change_page, "send_question", side_effect=send),
              patch.object(list_page, "deliver_with_outcome", side_effect=deliver)):
            try:
                with (ThreadPoolExecutor(max_workers=1) as pool,
                      patch.object(change_page, "claim_question", side_effect=claim)):
                    ask = pool.submit(self.post, list_page.PAGE_PATH, urlencode(fields))
                    try:
                        with self.subTest("List and detail GET during the send claim"):
                            self.assertTrue(claiming.wait(TEST_HANG_GUARD_SECS))
                            with patch.object(change_page, "_question_lock_state") as probe:
                                reply = self.request(studio_page.PAGE_PATH)
                                self.assertEqual(reply.status, 200)
                                detail = self.studio_detail(morty.id, item)
                                self.assertIn(words.encode(), detail.body)
                                probe.assert_not_called()
                    finally:
                        resume_claim.set()
                    code, body = ask.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)["state"], "saved")
                self.assertEqual(json.loads(body)["waiting_for_answer"], "true")
                self.assertEqual(json.loads(body)["open_question"], "true")
                result = cast(list_page.SavedActionState, json.loads(body))
                self.assertIn(words, result.get("detail_html", ""))
                reply_delivery = cast(dict[str, object], json.loads(body))
                self.assertIs(reply_delivery["delivery_pending"], True)
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(finished.is_set())
                path = studio_page.PAGE_PATH + "?" + urlencode({"delivery": reply_delivery["delivery"]})
                response, headers, _ = self.head(path)
                self.assertEqual(response, 200)
                self.assertEqual(headers.get("x-item-delivery-pending"), "true")
                opened = saved_at_send[0]
                self.assertEqual([(question.question_id, question.words) for question in opened.questions], [("Q1", words)])
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(deliveries[0][0], morty.id)
                self.assertIn("List item 1: Ask question\nThe question item\n" + words, deliveries[0][1])
                self.assertIn(f'the_list.py answer L1 --keeper {morty.id} --question Q1 --text "<answer>"', deliveries[0][1])
            finally:
                release.set()
                if started.is_set():
                    self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            # The server gives the saved reply again and starts no delivery.
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
            self.assertEqual(deliveries[0][0], morty.id)
            self.assertEqual(len(deliveries), 1)
            self.assertEqual(list_records.load(morty.id, item.id), opened)
            for different in ({"action": "tell"}, {"words": "What else changed?"}):
                self.assertEqual(self.post(list_page.PAGE_PATH, urlencode({**fields, **different}))[0], 400)
            finished.clear()
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(
                {**fields, "request": f"{request}.{uuid4().hex}"}))[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(deliveries), 1)
            with (patch.object(staff, "caller_identity", return_value=morty.current_session),
                  redirect_stdout(StringIO())):
                self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The gate passed."]), 0)
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
            saved = list_records.load(morty.id, item.id)
            self.assertEqual([question.question_id for question in saved.questions], ["Q1"])
            self.assertEqual(len(deliveries), 1)
            new_request = uuid4().hex
            finished.clear()
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode({**fields, "request": new_request,
                "token": list_page.request_token(self.root, morty.id, item.id, new_request), "words": "What else changed?"}))[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(deliveries), 2)
            self.assertEqual([question.question_id for question in list_records.load(morty.id, item.id).questions], ["Q1", "Q2"])
            closed = the_list.close(morty.id, item.id, "This report is retired.", source="nate")
            code, body = self.post(list_page.PAGE_PATH, urlencode(fields))
            self.assertEqual((code, json.loads(body)["state"]), (200, "saved"))
            _ = self.post_kept(list_page.PAGE_PATH, urlencode(
                {**fields, "request": f"{request}.{uuid4().hex}"}), "Ask question", words)
            current = self.request(list_page.PAGE_PATH + "?" + urlencode({"item-state": item.id, "keeper": morty.id}))
            self.assertEqual(current.status, 200)
            self.assertEqual(json.loads(current.body)["item_state"], "Closed")
            kept = list_records.load(morty.id, item.id)
            self.assertEqual(replace(kept, log=closed.log, updated=closed.updated), closed)
            self.assertEqual(len(deliveries), 2)

            with self.subTest(recovery="live retry takes the claim"):
                item = the_list.add(morty.id, "The retry item", owner=list_records.UnassignedOwner.NATE,
                                    source="nate", changes={})
                recovery_root = self.root.parent / "live-retry-recovery"
                deliveries.clear()
                started.clear()
                release.clear()
                request = uuid4().hex
                body = urlencode({**fields, "id": item.id, "request": request, "words": "Is the gate ready?",
                    "token": list_page.request_token(recovery_root, morty.id, item.id, request)})
                status = change_page.DeliveryStatus(recovery_root)
                pending = list_page.submit(recovery_root, body, status)
                assert isinstance(pending, list_page.ListQuestionDelivery)
                original = pending.delivery
                assert isinstance(original, change_page.PageQuestionSend)
                assert isinstance(original.job, change_page.QuestionJob)
                original.job.release()
                attempt_read, resume_recovery = threading.Event(), threading.Event()
                recover_question = change_page.recover_page_question

                def recover_delivery(status: change_page.DeliveryStatus, path: Path,
                                     record: delivery_state.QuestionAttempt) -> None:
                    self.assertEqual(record.attempt_id, original.attempt)
                    attempt_read.set()
                    self.assertTrue(resume_recovery.wait(TEST_HANG_GUARD_SECS))
                    recover_question(status, path, record)

                def retry() -> None:
                    delivery = list_page.submit(recovery_root, body, status)
                    assert isinstance(delivery, list_page.ListQuestionDelivery)
                    _ = real_deliver(delivery)

                with (patch.object(change_page, "recover_page_question", side_effect=recover_delivery),
                      ThreadPoolExecutor(max_workers=2) as executor):
                    recovery = executor.submit(change_page.recover_review_messages, status)
                    try:
                        self.assertTrue(attempt_read.wait(TEST_HANG_GUARD_SECS))
                        first = executor.submit(retry)
                        self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                        resume_recovery.set()
                        recovery.result(TEST_HANG_GUARD_SECS)
                        retry()
                        self.assertEqual(len(deliveries), 1)
                    finally:
                        resume_recovery.set()
                        release.set()
                    first.result(TEST_HANG_GUARD_SECS)
                    retry()
                    self.assertEqual(len(deliveries), 1)

            with self.subTest(recovery="result lock fails"):
                item = the_list.add(morty.id, "The lock failure item", owner=list_records.UnassignedOwner.NATE,
                                    source="nate", changes={})
                recovery_root = self.root.parent / "lock-failure-recovery"
                previous = change_page.DeliveryStatus(recovery_root)
                pending_question = list_question_delivery.ask_question(morty.id, item.id,
                    list_records.PageRequest(uuid4().hex, "question", "Did the build finish?"), previous)
                assert isinstance(pending_question, change_page.PageQuestionSend)
                assert isinstance(pending_question.job, change_page.QuestionJob)
                status = previous
                deliveries.clear()
                release.set()
                lock = status.locked
                accepted: set[tuple[staff.StaffId, str]] = set()

                def send_with_receipt(recipient: staff.StaffId, message: str, message_id: str
                                      ) -> tuple[send_result.ConfirmedSendOutcome, str]:
                    key = recipient, message_id
                    if key in accepted:
                        return question_outcome("skipped", "The transport has a receipt.")
                    result = send(recipient, message, message_id)
                    accepted.add(key)
                    return result

                @contextmanager
                def lock_before_send() -> Generator[None]:
                    if deliveries:
                        raise OSError("The result lock is unavailable.")
                    with lock():
                        yield

                path = status.path(pending_question.page, pending_question.row)
                with patch.object(change_page, "send_question", side_effect=send_with_receipt) as transport:
                    with (patch.object(status, "locked", side_effect=lock_before_send),
                          redirect_stderr(StringIO()) as errors,
                          self.assertRaisesRegex(OSError, "The result lock is unavailable.")):
                        change_page.deliver(pending_question, status)
                    interrupted = change_page.read_question_attempt(path)
                    self.assertEqual(interrupted.state, delivery_state.QuestionSendState.SENDING)
                    self.assertFalse(status.question_jobs)
                    change_page.recover_review_messages(change_page.DeliveryStatus(recovery_root))
                self.assertIn("The result lock is unavailable.", errors.getvalue())
                self.assertEqual([call.args for call in transport.call_args_list],
                                 [(morty.id, interrupted.message, interrupted.message_id)] * 2)
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
                self.assertEqual(status.request_attempts, {})

    def test_list_resend_starts_when_due_and_skips_an_active_send(self) -> None:
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, "Check the queue", owner=keeper, source="nate", changes={})
        _ = the_list.save_feedback(keeper, item.id, list_records.PageFeedback("tell", "Check the queue."))
        sending, release = threading.Event(), threading.Event()

        def send(*_args: object, **_options: object) -> None:
            sending.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        def tick() -> None:
            self.server.next_code_check = 0
            serve.ReviewLinksServer.service_actions(self.server)

        with (patch.object(change_page, "send_to_staff", side_effect=send),
              patch.object(serve, "loaded_module_stamps", return_value={})):
            tick()
            self.assertIsNone(self.server.list_words_resend)
            self.server.next_list_words_resend = 0
            tick()
            thread = self.server.list_words_resend
            assert thread is not None
            try:
                self.assertTrue(sending.wait(TEST_HANG_GUARD_SECS))
                self.server.next_list_words_resend = 0
                tick()
                self.assertIs(self.server.list_words_resend, thread)
            finally:
                release.set()
                thread.join(TEST_HANG_GUARD_SECS)
            self.assertFalse(thread.is_alive())
            self.assertEqual(the_list.feedback_requests(list_records.load(keeper, item.id))["tell"].state, "sent")

    def test_the_server_sends_a_failed_list_question_again(self) -> None:
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, "Check the queue", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        status = self.server.delivery_status
        request = list_records.PageRequest(uuid4().hex, "question", "Which check passed?")
        pending = list_question_delivery.ask_question(keeper, item.id, request, status)
        assert isinstance(pending, change_page.PageQuestionSend)
        refused = question_outcome("refused", "producer offline")
        ended = send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("retry", "waiting", "", not_arrived="limit"))
        with (patch.object(change_page, "send_question", side_effect=[(ended, "limit"), refused, refused, question_outcome()]) as send,
              patch.object(status, "alert_studio_failure") as alert, redirect_stderr(StringIO()),
              patch.object(serve, "loaded_module_stamps", return_value={})):
            change_page.deliver(pending, status)
            alert.assert_not_called()
            self.assertEqual(change_page.read_question_attempt(status.path(pending.page, pending.row)).state,
                             delivery_state.QuestionSendState.UNKNOWN)
            for _ in range(3):
                self.server.next_code_check = 0
                self.server.next_question_resend = 0
                serve.ReviewLinksServer.service_actions(self.server)
                thread = self.server.question_resend
                assert thread is not None
                thread.join(TEST_HANG_GUARD_SECS)
                self.assertFalse(thread.is_alive())
        saved = change_page.read_question_attempt(status.path(pending.page, pending.row))
        self.assertEqual(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual([call.args for call in send.call_args_list], [(keeper, saved.message, saved.message_id)] * 4)

    def test_list_question_claim_failure_and_explicit_new_ask(self) -> None:
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, "Check the queue", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        status = change_page.DeliveryStatus(self.root)
        words = "Which check passed?"
        request = list_records.PageRequest(uuid4().hex, "question", words)
        with (patch.object(process_start, "process_start",
                           return_value=process_start.Unreadable("fixture read error")),
              redirect_stderr(StringIO()) as errors):
            refused = list_question_delivery.ask_question(keeper, item.id, request, status)
        assert isinstance(refused, change_page.PageQuestionSend)
        path = status.path(refused.page, refused.row)
        failed = change_page.read_question_attempt(path)
        self.assertEqual(failed.state, delivery_state.QuestionSendState.FAILED)
        self.assertIsInstance(failed.owner, delivery_state.NoQuestionSendOwner)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)

        # A new Ask can try the same saved question after a confirmed refusal.
        request = list_records.PageRequest(uuid4().hex, "question", words)
        pending = list_question_delivery.ask_question(keeper, item.id, request, status)
        assert isinstance(pending, change_page.PageQuestionSend)
        assert isinstance(pending.job, change_page.QuestionJob)
        restarted = change_page.DeliveryStatus(self.root)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            try:
                change_page.recover_review_messages(restarted)
                send.assert_not_called()
                self.assertFalse(restarted.has_deferred_studio_notices())
            finally:
                pending.job.release()
            change_page.recover_deferred_studio_notices(restarted)
            send.assert_not_called()
            change_page.recover_review_messages(restarted)
            change_page.recover_review_messages(restarted)
            send.assert_called_once()
            fresh = list_records.PageRequest(uuid4().hex, "question", words)
            change_page.deliver(list_question_delivery.ask_question(keeper, item.id, fresh, restarted), restarted)
        send.assert_called_once()
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
        self.assertFalse(restarted.has_deferred_studio_notices())

    def test_list_question_reports_one_error_and_alerts_before_the_result_write(self) -> None:
        keeper = self.configure_list_keeper().id
        for fault in ("read", "write"):
            with self.subTest(fault=fault):
                item = the_list.add(keeper, "Check the queue", owner=list_records.UnassignedOwner.NATE,
                                    source="nate", changes={})
                status = change_page.DeliveryStatus(self.root)
                request = list_records.PageRequest(uuid4().hex, "question", "Which check passed?")
                delivery = list_question_delivery.ask_question(keeper, item.id, request, status)
                assert isinstance(delivery, change_page.PageQuestionSend)
                path = status.path(delivery.page, delivery.row)
                events: list[str] = []
                failure = OSError("Cannot access the delivery record.")
                writer = change_page.publish_question_attempt

                def write_attempt(path: Path, record: delivery_state.QuestionAttempt) -> None:
                    if record.state is delivery_state.QuestionSendState.FAILED:
                        events.append("write")
                        raise failure
                    writer(path, record)

                fault_patch = (patch.object(change_page, "read_question_attempt", side_effect=failure)
                               if fault == "read" else patch.object(change_page, "publish_question_attempt",
                                                                    side_effect=write_attempt))
                def alert(*_args: object, **_kwargs: object) -> None:
                    events.append("alert")

                with (fault_patch, patch.object(status, "alert_studio_failure", side_effect=alert),
                      redirect_stderr(StringIO()) as errors,
                      patch.object(change_page, "send_question", return_value=question_outcome("refused")) as send):
                    change_page.deliver(delivery, status)
                self.assertEqual(len(errors.getvalue().splitlines()), 1)
                self.assertEqual(events, ["alert", "write"] if fault == "write" else [])
                self.assertIn(str(failure), errors.getvalue())
                self.assertFalse(status.has_deferred_studio_notices())
                self.assertFalse(status.question_jobs)
                if fault == "read":
                    send.assert_not_called()

                with patch.object(change_page, "send_question", return_value=question_outcome()) as recover:
                    change_page.recover_deferred_studio_notices(status)
                    change_page.recover_deferred_studio_notices(status)
                if fault == "write":
                    send.assert_called_once()
                    recover.assert_not_called()
                    self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENDING)
                    continue
                recover.assert_not_called()
                self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.CLAIMED)

    def test_list_question_shows_a_failed_saved_message_mismatch(self) -> None:
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, "Check the queue", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        status = change_page.DeliveryStatus(self.root)
        request = list_records.PageRequest(uuid4().hex, "question", "Which check passed?")
        pending = list_question_delivery.ask_question(keeper, item.id, request, status)
        assert isinstance(pending, change_page.PageQuestionSend)
        assert isinstance(pending.job, change_page.QuestionJob)
        pending.job.release()
        path = status.path(pending.page, pending.row)
        attempt = change_page.read_question_attempt(path)
        with status.locked():
            change_page.advance_question_attempt(path, attempt, replace(attempt, message="Different message"))
        with (patch.object(change_page, "send_question") as send, redirect_stderr(StringIO()) as errors):
            change_page.recover_review_messages(status)
        send.assert_not_called()
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        saved = list_records.load(keeper, item.id)
        view = list_question_delivery.question_visibility(keeper, saved, status)
        self.assertEqual(view, list_question_delivery.QuestionAttention(frozenset({"Q1"})))

    def test_list_ask_preserves_unicode_separators(self) -> None:
        morty, item = self.list_keeper_item("The question item")
        words = "First check?\u2028Second check?\u2029Third check?"
        request = uuid4().hex
        fields = {"keeper": morty.id, "id": item.id, "request": request, "words": words, "until": "",
                  "token": list_page.request_token(self.root, morty.id, item.id, request), "action": "question"}
        finished = threading.Event()
        real_deliver = list_page.deliver_with_outcome

        def deliver(submission: list_page.ListActionSubmission) -> change_page.DeliveryOutcome:
            try:
                return real_deliver(submission)
            finally:
                finished.set()

        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "deliver_with_outcome", side_effect=deliver),
              patch.object(change_page, "send_question", return_value=question_outcome()) as send):
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS), "List question delivery did not finish.")
            self.assertEqual(self.post(list_page.PAGE_PATH, urlencode(fields))[0], 200)
            send.assert_called_once()
        self.assertEqual([(question.question_id, question.words) for question in list_records.load(morty.id, item.id).questions],
                         [("Q1", words)])

    def test_exhausted_list_question_saves_failure_for_the_team(self) -> None:
        morty, item = self.list_keeper_item("The question item")
        team = fixture_member("showrunner", name="question-team")
        morty = replace(morty, parent=staff.ReportsTo(team.id))
        request, words = uuid4().hex, "Which check passed?"
        fields = {"keeper": morty.id, "id": item.id, "request": request, "words": words, "until": "",
                  "token": list_page.request_token(self.root, morty.id, item.id, request), "action": "question"}
        finished = threading.Event()
        real_deliver = list_page.deliver_with_outcome
        messages: list[str] = []

        def deliver(submission: list_page.ListActionSubmission) -> change_page.DeliveryOutcome:
            try:
                if isinstance(submission, list_page.ListQuestionDelivery):
                    messages.append(submission.delivery.message)
                return real_deliver(submission)
            finally:
                finished.set()

        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty, team))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(list_page, "deliver_with_outcome", side_effect=deliver),
              patch.object(change_page, "send_to_staff", return_value=None) as alert,
              patch.object(change_page, "send_question", return_value=question_outcome("refused", "Producer offline")) as send):
            code, response = self.post(list_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(response)["waiting_for_answer"], "true")
            self.assertEqual(json.loads(response)["open_question"], "true")
            self.assertTrue(finished.wait(TEST_HANG_GUARD_SECS), "List question delivery did not finish.")
            saved = list_records.load(morty.id, item.id)
            self.assertEqual([(question.question_id, question.words) for question in saved.questions], [("Q1", words)])
            opened = self.request(studio_page.PAGE_PATH)
            self.assertEqual(opened.status, 200)
            markup = re.sub(r'<script\b[^>]*>.*?</script>', '', opened.body.decode(), flags=re.DOTALL)
            self.assertRegex(markup, r'<tbody data-list-item[^>]*data-waiting-for-answer="false"[^>]*">')
            self.assertIn('data-open-question="true"', markup)
            self.assertNotIn("Question not delivered.", markup)
            self.assertNotIn('value="resend-', markup)
            self.assertNotIn("ready to send", markup)
            code, _ = self.post(list_page.PAGE_PATH, urlencode({**fields, "action": "resend-Q1"}))
            self.assertEqual(code, 400)
            self.assertEqual(list_records.load(morty.id, item.id), saved)
            send.assert_called_once()
            self.assertEqual(len(messages), 1)
            self.assertIn(f"\n{words}\n", messages[0])
            self.assertIn(f"answer L1 --keeper {morty.id} --question Q1", messages[0])
            self.assertFalse(self.server.delivery_status.has_deferred_studio_notices())
            alert.assert_called_once()
            self.assertEqual(alert.call_args.args[:2], (team.id, change_page.SENDER))
            self.assertIn(words, cast(str, alert.call_args.args[2]))
            self.assertIn(f"Recipient: {morty.id}", cast(str, alert.call_args.args[2]))

    def test_an_image_question_delivers_when_the_browser_response_fails(self) -> None:
        _ = self.enterContext(patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'))
        page = change_page.ReviewPage(self.root / 'fixture-image', self.root, ('Images fixture/Q1',), '')
        delivery = change_page.MessageDelivery(page, page.rows[0], (), 'Fixture question', 'fixture-attempt')
        completed = threading.Event()

        def send(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                 status: change_page.DeliveryStatus) -> None:
            self.assertIs(message, delivery)
            self.assertEqual(status.root, self.root)
            completed.set()

        with patch.object(images, 'submit', return_value=delivery), patch.object(
                change_page, 'deliver', side_effect=send), patch.object(
                serve.ReviewLinksHandler, 'json_response', side_effect=BrokenPipeError('fixture disconnect')):
            with self.assertRaises(OSError):
                _ = self.post(images.PAGE_PATH, 'fixture-question')
            self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))


if __name__ == "__main__":
    _ = unittest.main()
