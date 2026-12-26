"""Test serve actions."""
from __future__ import annotations
from scripts.production.question_test_support import legacy_question_store
from scripts.production import (
    list_destination, list_records, list_exchange, change_review, change_routing, investigation, new_item_answer, next_item,
    proposal_issue, record_store, staff, the_list, unrouted_alert, update_registration,
)
from scripts.lint.memory_test_support import write_config_fixture
import errno
import fcntl
import base64
import html
import json
import gzip
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.client import HTTPConnection
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, call, patch
from typing import IO, cast
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo
from xml.etree import ElementTree
from scripts.aws_target import aws_page
from scripts.agents.remote import local_machine
from scripts.build_queue import kill_action, memory_feed
from scripts.for_you.action import ActionClearCheck, ActionListItem, ActionStore, NoActionListItem, UserAction
from scripts.review_links.test_for_you import comparison_cache_details
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.old_reply_test_support import save_old_proof
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_chrome, write_workflow_fixture
from scripts.production.production_doc import read_new_production
from scripts.production.staff_test_support import fixture_member, production_staff_record
from scripts.rebuild import need
from scripts.review_links import (
    accounts_page, go_ledger, list_question_delivery, for_you_page, new_item_dialog, page_frame, question_record, reply_proofs,
    item_details, linked_review_reads, record_table, review_submissions, studio_cache, answer_sources, change_browser, change_page, console,
    console_tune, for_you,
    image_store, images, list_page, refusal_answer_index, review_actions, review_events,
    review_later, review_page, review_items, review_save_bug, send_hold, serve, settings_page, studio_page, unapplied_saves,
    test_review_page,
)
from scripts.review_links.change_answer_test_support import answer_as_owner, calling_as_owner
from scripts.lib.user_zone import user_zone
from scripts.lib import atomic_file, conf, file_lock
from scripts.feature_log import feature_log
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.statusline import rebuild_row
from scripts.review_links.review_links_test_support import (
    ROLE_COLOR_CONFIG, HttpReply, setUpModule as setUpModule, capture_sender, set_at_end, ReviewLinksServerFixture,
)


class ReviewLinksServerTests(ReviewLinksServerFixture):
    def test_choice_during_list_stop_sends_once_after_release(self) -> None:
        keeper, unit, item, _, _ = self.go_fixture()
        choice = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.CHOICE, target=unit.id,
            what="Which view?", why="The page has two views.", config=False, requester=keeper.id, source=keeper.name,
            details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the page.")).ask
        token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id,
                                       go_ledger.token_prefix(choice.ask_id))
        body = urlencode(dict(keeper=keeper.id, id=item.id, ask=choice.ask_id, token=token,
                              page=list_page.PAGE_PATH, answer="Undo")).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            with self.list_stop():
                status, marker, fields = self.held_http("POST", go_ledger.GO_PATH, body, headers=headers)
                self.assertEqual((status, marker, fields["reason"]), (202, "held", serve.LIST_STOP_WAIT))
                sent.assert_not_called()
            _ = self.server.send_holds.result(cast(str, fields["hold"]), wait=TEST_HANG_GUARD_SECS)
            status, _, replay = self.held_http("POST", go_ledger.GO_PATH, body, headers=headers)
            self.assertEqual((status, replay.get("saved_answer")), (200, "Undo"), replay)
            self.assertTrue(self.go_posts.wait_until_none_run())
            self.assertCountEqual([(call.args[0], call.args[2]) for call in sent.call_args_list],
                [(person, f"nate answered Undo on item {item.number}.\nQuestion: Which view?") for person in (unit.id, item.producer)])

    def test_each_action_with_words_accepts_200_000_characters(self) -> None:
        # List 6182: only the total save size limits the words.
        keeper, unit, item, _, body = self.go_fixture()
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        words = "Keep every word of this text. ".ljust(200_000, "x")
        request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        tell = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                          "action": "tell", "words": words, "until": ""})
        kill = {"token": self.server.new_item_token, "reference": "a" * 64, "handle": "b" * 64, "words": words, "kill_number": "0"}
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(serve, "builds_operator", return_value=True),
              patch.object(self.server.kill_actions, "stop", return_value={"reference": "a" * 64}) as stop):
            status, _, reply = self.held_http("POST", studio_page.PAGE_PATH, tell.encode(), headers=form)
            self.assertEqual(status, 200, reply)
            saved = list_records.load(keeper.id, item.id)
            self.assertEqual(the_list.feedback_requests(saved)[request].words, words)
            status, _, reply = self.held_http("POST", kill_action.PATH, urlencode(kill).encode(), headers=form)
            self.assertEqual(status, 200, reply)
            self.assertEqual(stop.call_args.args[2], words)
            status, _, reply = self.held_http("POST", go_ledger.GO_PATH, (body + "&" + urlencode({"words": words})).encode(), headers=form)
            self.assertEqual(status, 200, reply)
            record, = self.go_ledger_records()
            self.assertEqual(json.loads(record.read_text())["feedback"], words)
            refused = the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Merge it again.",
                                       why="The merge needs nate's go.", config=False, requester=keeper.id, source="morty")
            token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id, go_ledger.token_prefix(refused.ask_id))
            decline = urlencode({"keeper": keeper.id, "id": item.id, "ask": refused.ask_id, "token": token,
                                 "page": studio_page.PAGE_PATH + "?" + "x" * 200_000})
            status, _, reply = self.held_http("POST", go_ledger.GO_NO_PATH, decline.encode(), headers=form)
            self.assertEqual(status, 200, reply)
        asks = {saved.ask_id: saved for saved in list_records.load(keeper.id, item.id).asks}
        self.assertIsInstance(asks[refused.ask_id].status, list_records.GoClosedNo)

    def test_go_words_state_names_what_the_server_has(self) -> None:
        keeper, unit, item, _, body = self.go_fixture()

        def form(words: str, base: str = body) -> str:
            return base + "&" + urlencode({"words": words})

        def current(*forms: str) -> list[str]:
            code, reply = self.post(go_ledger.GO_WORDS_PATH, urlencode([("go-words", entry) for entry in forms]))
            self.assertEqual(code, 200, reply)
            answer = cast(dict[str, list[object]], json.loads(reply))
            self.assertEqual(answer["closed"], [False] * len(forms))
            self.assertEqual(answer["words_field"], [True] * len(forms))
            return cast(list[str], answer["go_words"])

        def states(*forms: str) -> list[str]:
            # The server sends after the answer. The sender confirms a delivery later.
            self.assertTrue(self.go_posts.wait_until_none_run())
            end = time.monotonic() + TEST_HANG_GUARD_SECS
            while "waiting" in (found := current(*forms)) and time.monotonic() < end:
                time.sleep(0.05)
            return found

        def signed(identity: str) -> str:
            token = list_page.signed_token(list_page.form_secret(self.root), keeper.id, item.id, go_ledger.token_prefix(identity))
            return urlencode(dict(keeper=keeper.id, id=item.id, ask=identity, token=token, page=list_page.PAGE_PATH))

        headers = {"Content-Type": "application/x-www-form-urlencoded", "X-Review-Delivery-Result": "go"}
        kept, other = form("Keep the notes."), form("Remove the notes.")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            self.assertEqual(states(kept, "keeper=x"), ["unsaved", "unknown"])
            with self.list_stop():
                status, _, fields = self.held_http("POST", go_ledger.GO_PATH, kept.encode(), headers=headers)
                self.assertEqual(status, 202)
                self.assertEqual(states(kept, other), ["stored", "other"])
            _ = self.server.send_holds.result(cast(str, fields["hold"]), wait=TEST_HANG_GUARD_SECS)
            self.assertEqual(states(kept, other), ["delivered", "other"])
            code, reply = self.post(go_ledger.GO_PATH, other)
            self.assertIs(cast(dict[str, object], json.loads(reply))["words_saved"], True, code)
            self.assertEqual(states(kept, other), ["delivered", "delivered"], "The producer has the other words.")
            later = signed(the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Start again.",
                why="The first start ended.", config=False, requester=keeper.id, source=keeper.name).ask_id)
            self.assertEqual(states(form("Remove the notes.", later)), ["unsaved"], "The message of another ask does not count.")
            self.assertEqual(self.post(go_ledger.GO_PATH, later)[0], 200)
            self.assertEqual(unapplied_saves.note_html(keeper.id, item.id), "")
            self.assertEqual(states(other), ["delivered"], "The message to the producer stays after the note.")
            silent = signed(the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.APPROVAL, target=unit.id,
                what="Approve the page.", why="Check the page.", config=False, requester=keeper.id, source=keeper.name).ask_id)
            self.assertEqual(self.post(go_ledger.GO_PATH, silent)[0], 200)
            self.assertEqual(states(form("Keep the notes.", silent)), ["other"], "The saved Go has no words.")
            choice = signed(the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.CHOICE, target=unit.id,
                what="Which view?", why="The page has two views.", config=False, requester=keeper.id, source=keeper.name,
                details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the page.")).ask.ask_id)
            self.assertEqual(self.post(go_ledger.GO_PATH, form("Use it.", choice + "&answer=Undo"))[0], 200)
            self.assertEqual(states(form("Use it.", choice + "&answer=Undo"), form("Use it.", choice + "&answer=Keep")),
                             ["delivered", "other"])
            late = signed(the_list.add_ask(keeper.id, item.id, kind=list_records.AskKind.GO, target=unit.id, what="Start late.",
                why="The team waits.", config=False, requester=keeper.id, source=keeper.name).ask_id)
            code, reply, _ = self.post_go(form("Keep it open.", late),
                send_error=lambda *_args, **_options: change_page.DeliveryUnconfirmed(held=True, kept=True))
            self.assertEqual(code, 200, reply)
            self.assertEqual(current(form("Keep it open.", late)), ["waiting"], "An open delivery is not delivered.")
            list_page.recover_goes(self.root)
            self.assertEqual(current(form("Keep it open.", late)), ["delivered"])

    @patch.object(review_actions, "list_question_action", new=Mock(return_value=None))
    def test_studio_recovery_sends_the_answer_and_the_question_again_once(self) -> None:
        case, key, row = self.filed_studio_team_question()
        words = ("Does the wide layout fit on a laptop?", "Use the wide layout.")
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as pending,
              patch.object(change_page, "studio_alert_targets", return_value=())):
            for action, text in zip(("question", "answer"), words, strict=True):
                data = self.server.review_cache.get().body(
                    key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
                shown = re.search(rb'name="revision" value="([^"]+)"', data)
                assert shown is not None
                body = case.body(key, action, text) + "&" + urlencode({"revision": shown[1].decode()})
                status, reply = self.post(review_page.PAGE_PATH, body, headers={review_page.DELIVERY_RESULT_HEADER: "1"})
                self.assertEqual(status, 200, reply)
            self.assertEqual(pending.call_count, 2)
        restarted = change_page.DeliveryStatus(case.status.root)
        with patch.object(change_page, "send_to_staff", return_value=None) as delivered:
            change_page.recover_question_answers(restarted)
            change_page.recover_question_answers(restarted)
        question, answer = pending.call_args_list
        # Recovery reads the saved records in no fixed order.
        first, second = sorted(delivered.call_args_list, key=lambda sent: sent != answer)
        self.assertEqual(first, answer)
        self.assertEqual((second.args[0], second.kwargs), (question.args[0], question.kwargs))
        self.assert_closed_studio_question(second.args, row, words[0])
        for entry, text in zip(pending.call_args_list, words, strict=True):
            self.assertEqual(entry.args[0], row.item.owner)
            self.assertIn(text, cast(str, entry.args[2]))

    def test_studio_accepts_a_late_reply_to_the_original_ask(self) -> None:
        self.check_studio_ask_recovery("open")

    def test_studio_alert_omits_the_command_when_the_question_closes_during_send(self) -> None:
        self.check_studio_ask_recovery("new-alert")

    def test_studio_alert_omits_the_command_after_the_question_closes(self) -> None:
        self.check_studio_ask_recovery("pending-alert")

    def test_pending_studio_alert_with_a_missing_question_does_not_block_the_next_alert(self) -> None:
        case, key, row = self.filed_studio_team_question()
        delivery = self.save_studio_question_for_recovery(case, key, row, "question", "Does the wide layout fit?")
        with (patch.object(change_page, "send_to_staff", side_effect=change_page.FinalSendFailure("The owner is offline.")),
              patch.object(change_page, "studio_alert_targets", return_value=())):
            self.assertIsInstance(change_page.deliver_with_outcome(delivery, case.status), change_page.FailedDelivery)
        fields = case.status.closeout_fields(delivery.page, delivery.row)
        first, = fields.get("pending_alerts", [])
        self.assertIn("answer-question", first["message"])
        team = fixture_member("showrunner", name="alert-team")
        second = change_page.PendingDeliveryAlert(recipient=team.id, message="Another delivery failed.")
        fields["pending_alerts"] = [first, second]
        path = case.status.closeout_path(delivery.page, delivery.row)
        case.status.write_closeout(path, fields)
        source = delivery.page.review_list
        moved = source.with_suffix(".moved")
        _ = source.rename(moved)
        try:
            with (patch.object(change_page, "studio_alert_targets", return_value=(team.id,)),
                  patch.object(change_page, "send_to_staff", return_value=None) as sent,
                  redirect_stderr(StringIO()) as errors):
                case.status.send_pending_alerts(path)
            sent.assert_called_once_with(team.id, change_page.SENDER, second["message"], key="", purpose="alert")
            lines = errors.getvalue().splitlines()
            self.assertEqual(len(lines), 1, lines)
            self.assertIn(source.name, lines[0])
            self.assertEqual(case.status.closeout_fields(delivery.page, delivery.row).get("pending_alerts"), [first])
        finally:
            _ = moved.rename(source)

    def test_studio_reply_recovers_after_a_stop_before_the_next_ask_is_saved(self) -> None:
        case, key, row = self.filed_studio_team_question()
        words = "Does the wide layout fit on a laptop?"
        first = self.save_studio_question_for_recovery(case, key, row, "question", words)
        assert isinstance(first.page, change_page.UserQuestionPage)
        first_id = first.page.saved.get("question_id", "")
        self.assertTrue(first_id)
        with patch.object(change_page, "send_to_staff", return_value=None):
            change_page.deliver(first, case.status)
        staged: dict[Path, bytes] = {}

        def stop_before_write(_record: update_registration.QuestionRecord, *, assign_id: bool,
                              before_write: Callable[[], None]) -> None:
            self.assertTrue(assign_id)
            before_write()
            staged.update({path: path.read_bytes() for path in case.status.read_view().paths})
            raise KeyboardInterrupt

        with (patch.object(update_registration, "write_question_record", side_effect=stop_before_write),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.save_studio_question_for_recovery(case, key, row, "question", "Does it fit on a phone?")
        # Restore the files as they were before the exception handler could run.
        self.assertTrue(staged)
        for path, data in staged.items():
            _ = path.write_bytes(data)
        restarted = change_page.DeliveryStatus(case.status.root)
        source = replace(first.page, rows=(first.page.review_list.stem,))
        slot = restarted.slots(source, source.rows[0]).question
        assert isinstance(slot, change_page.OpenQuestion)
        self.assertNotEqual(slot.question_id, first_id)
        pending = update_registration.read_question_record(first.page.review_list).item.get("followup")
        assert pending is not None
        self.assertEqual(pending["text"], words)

        answer = "Yes, it fits."
        self.assertTrue(answer_as_owner(key, answer, first_id, restarted))
        self.assertFalse(answer_as_owner(key, answer, first_id, restarted))
        record = update_registration.read_question_record(first.page.review_list)
        self.assertNotIn("followup", record.item)
        self.assertEqual(restarted.slots(source, source.rows[0]).question,
                         change_page.AnsweredQuestion(first_id, words, answer))
        with patch.object(change_page, "send_to_staff") as sent:
            change_page.recover_question_answers(restarted)
        sent.assert_not_called()

    def test_studio_ask_input_error_releases_the_delivery_attempt(self) -> None:
        case, key, row = self.filed_studio_team_question()
        delivery = self.save_studio_question_for_recovery(case, key, row, "question", "Does the wide layout fit?")
        with (patch.object(update_registration, "read_question_record",
                           side_effect=update_registration.InputError("The Question could not be parsed.")),
              patch.object(change_page, "studio_alert_targets", return_value=()),
              patch.object(change_page, "send_to_staff") as sent):
            outcome = change_page.deliver_with_outcome(delivery, case.status)
        sent.assert_not_called()
        self.assertIsInstance(outcome, change_page.DeliveryUnconfirmed)
        self.assertNotIn(delivery.attempt, case.status.request_attempts)
        failure = case.status.failed_delivery(delivery.page, delivery.row)
        assert isinstance(failure, change_page.FailedDelivery)
        self.assertEqual(failure.last_error, "The Question could not be parsed.")
        self.assertFalse(case.status.has_deferred_studio_notices())

    def test_studio_ask_recovers_its_reference_from_the_save_receipt(self) -> None:
        case, key, row = self.filed_studio_team_question()
        write = case.status.write_slots

        def fail_saved_mark(page: change_page.ReviewPage, row_id: str, slots: change_page.DeliverySlots) -> None:
            if isinstance(page, change_page.UserQuestionPage) and page.saved["saved"]:
                raise OSError("The saved delivery mark did not reach disk.")
            write(page, row_id, slots)

        with patch.object(case.status, "write_slots", side_effect=fail_saved_mark):
            delivery = self.save_studio_question_for_recovery(case, key, row, "question", "Does the wide layout fit?")
        assert isinstance(delivery.page, change_page.UserQuestionPage)
        reference = delivery.page.saved.get("review_ask", "")
        self.assertTrue(reference)
        saved = case.status.metadata_page(delivery.page)
        assert isinstance(saved, change_page.UserQuestionPage)
        self.assertNotIn("review_ask", saved.saved)
        self.assertFalse(saved.saved["saved"])
        restarted = change_page.DeliveryStatus(case.status.root)
        with (patch.object(change_page, "send_to_staff", return_value=None) as sent,
              patch.object(restarted, "record_result_locked", wraps=restarted.record_result_locked) as record):
            change_page.recover_question_answers(restarted)
            change_page.recover_question_answers(restarted)
        sent.assert_called_once()
        self.assertNotIn("purpose", sent.call_args.kwargs)
        self.assertIn("Does the wide layout fit?", cast(str, sent.call_args.args[2]))
        record.assert_called_once()
        recovered = cast(change_page.MessageDelivery, record.call_args.args[0])
        assert isinstance(recovered.page, change_page.UserQuestionPage)
        self.assertEqual(recovered.page.saved.get("review_ask"), reference)

    def test_studio_undo_replay_confirms_the_save_while_delivery_is_blocked(self) -> None:
        case, key, row = self.filed_studio_team_question()
        data = self.server.review_cache.get().body(key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=row.key)
        shown = re.search(rb'name="revision" value="([^"]+)"', data)
        assert shown is not None
        words = "Use the wide layout."
        body = case.body(key, "answer", words) + "&" + urlencode({"revision": shown[1].decode()})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        entered, release = threading.Event(), threading.Event()

        def slow_send(_recipient: staff.StaffId, _sender: str, _words: str, *, key: str, **_options: str) -> None:
            self.assertTrue(key.startswith("review:"))
            entered.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(self.server, "verified_tailscale_address", self.server.bound_address),
              patch.object(change_page, "send_to_staff", side_effect=slow_send) as send):
            status, hold, fields = self.held_http("POST", review_page.PAGE_PATH, body.encode(), headers=marked)
            self.assertEqual((status, hold), (202, "held"), fields)
            send.assert_not_called()
            endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
            try:
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                with ThreadPoolExecutor(max_workers=1) as executor:
                    result = executor.submit(self.held_http, "GET", endpoint)
                    try:
                        status, _, saved = result.result(timeout=5)
                        self.assertEqual((status, saved.get("answer")), (200, words), saved)
                        self.assertNotIn("send_failure", saved)
                    finally:
                        release.set()
            finally:
                release.set()
            self.assertTrue(self.review_posts.wait_until_none_run())
        self.assertEqual(send.call_count, 1)

    def test_legacy_change_reply_retry_files_the_saved_answer(self) -> None:
        case = self.review_fixture(changes=1)
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "")
        question = case.status.ask(page, "C1", "Which layout?")
        assert isinstance(question, change_page.QuestionDelivery)
        arguments = ["answer-question", "--production", "page-owner", "--list", str(page.review_list),
                     "--row", "C1", "--question", question.question_id, "--text", "Use the wide layout."]
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        with calling_as_owner("page-owner/C1", case.root):
            with patch.object(the_list, "_save", side_effect=OSError("The List write failed.")):
                self.assertEqual(change_page.main(arguments), 0)
            self.assertEqual(the_list.records(keeper.id), [])
            self.assertEqual(change_page.main(arguments), 0)
        item, = the_list.records(keeper.id)
        exchange, = item.filed_exchanges
        self.assertEqual(exchange.exchange_id, "question:" + question.question_id)
        self.assertEqual(exchange.question, "Which layout?")
        self.assertEqual(exchange.answerer, item.owner)

    def test_change_reply_retry_files_from_an_explicit_review_root(self) -> None:
        case = self.review_fixture(changes=1)
        status = change_page.DeliveryStatus(case.root / "explicit")
        page = change_page.ReviewPage(case.fixture.review_list, case.fixture.production, ("C1",), "")
        question = status.ask(page, "C1", "Which layout?")
        assert isinstance(question, change_page.QuestionDelivery)
        members = staff.snapshot()
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        words = "Use the wide layout."
        saved = status.save_question_answer(page, "C1", question.question_id, words, author=keeper.id)
        self.assertIsInstance(saved, datetime)
        self.assertEqual(the_list.records(keeper.id), [])
        self.assertFalse(answer_as_owner("page-owner/C1", words, question.question_id, status))
        item, = the_list.records(keeper.id)
        exchange, = item.filed_exchanges
        self.assertEqual((exchange.exchange_id, exchange.question), ("question:" + question.question_id, "Which layout?"))

    def test_filed_review_answer_redirects_to_the_saved_studio_item(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="item-producer")
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
            sent = cast(dict[str, str], json.loads(created.body))
            key = sent["key"]
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
            self.assertTrue(review_submissions.answer(reply, "Use the wide layout.", owner.id))
            updated, _ = cache.publish_record(cache.get(), key)
            self.assertNotIn(key, {entry["key"] for entry in updated.entries})
            target = updated.filed_item_url(case.root, key)
            self.assertTrue(target.startswith(studio_page.PAGE_PATH + "#item="), target)
            shown_id = updated.records[key].id
            self.assertNotEqual(shown_id, key)
            for value, marker, expected in ((key, {}, target), (shown_id, {}, ''),
                                            (shown_id, {'item-kind': 'id'}, target)):
                with self.subTest(value=value, marker=marker):
                    lookup = self.request(review_page.PAGE_PATH + '?' + urlencode({'filed': value, **marker}))
                    self.assertEqual((lookup.status, json.loads(lookup.body)), (200, {'url': expected}))
                    linked = self.request(review_page.PAGE_PATH + '?' + urlencode({'item': value, **marker}))
                    self.assertEqual((linked.status, linked.headers.get('location', '')),
                                     (303 if expected else 200, expected))
            result = self.request(review_page.card_url(key))
            self.assertEqual((result.status, result.headers.get("location")), (303, target))
            card = self.request(review_page.card_url(key, studio_question=True))
            self.assertEqual(card.status, 200, card.body)
            self.assertIn(b"<div data-review-card ", card.body)
            self.assertIn(b"Use the wide layout.", card.body)
            self.assertNotIn(b"<dialog data-list-review-dialog ", card.body)

    def test_studio_mark_read_restart_alerts_when_the_hold_has_no_list_receipt(self) -> None:
        self.check_studio_mark_read_restart(list_saved=False)

    def test_studio_mark_read_restart_recovers_an_existing_list_receipt(self) -> None:
        self.check_studio_mark_read_restart(list_saved=True)

    def test_studio_question_returns_as_answered_and_mark_read_sends_words_once(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = replace(case.submission_request(kind, owner.id), page="studio",
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff") as send):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
            sent = cast(dict[str, str], json.loads(created.body))
            key = sent["key"]
            working, = the_list.records(keeper.id)
            self.assertIs(working.state, list_records.ItemState.WORKING)
            self.assertEqual(working.log[-1].what, list_records.FieldChange("Updated", {"state": working.state}))
            self.assertNotIn(key, {entry["key"] for entry in review_page.build_snapshot(case.root).entries})
            origin = review_items.submission_origin(cache.get().records[key])
            assert isinstance(origin, new_item_dialog.ReviewSubmission)
            reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
            self.assertTrue(review_submissions.answer(reply, "Use the wide layout.", owner.id))
            answered, = the_list.records(keeper.id)
            self.assertEqual(answered.id, working.id)
            self.assertIs(answered.state, list_records.ItemState.ANSWERED)
            self.assertIsInstance(answered.unread_since, datetime)
            self.assertEqual(answered.log[-1].what, list_records.FieldChange("Updated", {"state": answered.state}))
            assert answered.conversation is not None
            self.assertEqual(len(answered.conversation.replies()), 1)
            self.assertEqual(answered.conversation.messages[-1].words, "Use the wide layout.")
            with patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True):
                address = self.studio_mark_read_fields(keeper.id, answered)
            words = "I will use that layout."
            body = urlencode({**address, "action": "read", "words": words, "until": ""})
            send.reset_mock()
            old_request, old_token = list_page.signed_item_request(list_page.ListRecord(keeper.id, working),
                                                                  list_page.form_secret(self.server.root))
            stale_body = urlencode({"keeper": keeper.id, "id": working.id, "request": old_request,
                                    "token": old_token, "action": "read", "words": words, "until": ""})
            note = self.post_kept(studio_page.PAGE_PATH, stale_body, "Mark read", words)
            self.assertEqual(note.reason, "A new answer arrived. Read it, then press Mark read again.")
            send.assert_not_called()
            answered = list_records.load(keeper.id, answered.id)
            self.assertIs(answered.state, list_records.ItemState.ANSWERED)
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
            _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
            attempt = uuid4().hex
            headers = {"Content-Type": "application/x-www-form-urlencoded", send_hold.HOLD_HEADER: "1",
                       review_page.SAVE_ATTEMPT_HEADER: attempt}
            status, mark, held = self.held_http("POST", studio_page.PAGE_PATH, body.encode(), headers=headers)
            self.assertEqual((status, mark), (202, "held"), held)
            endpoint = f"{send_hold.HOLD_PATH}/{held['hold']}"
            self.assertEqual(list_records.load(keeper.id, answered.id), answered)
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            status, _, result = self.held_result(endpoint)
            self.assertEqual(status, 200, result)
            self.assertIs(result["words_saved"], True)
            self.assertEqual(result["item_state"], "Closed")
            report = urlencode({"row": f"{keeper.id}/{answered.id}", "keeper": keeper.id, "id": answered.id,
                                "request": address["request"], "token": address["token"],
                                "feedback": words, "failure_attempt": attempt,
                                "reason": "The reply was lost."})
            report_headers = {"Content-Type": "application/x-www-form-urlencoded"}
            status, _, receipt = self.held_http("POST", review_page.SAVE_FAILURE_PATH, report.encode(),
                                                headers=report_headers)
            self.assertEqual((status, receipt.get("outcome"), receipt.get("words_saved")), (200, "saved", True))
            self.assertNotIn("bug", receipt)
            lost_store = serve.ReviewSaveAttempts(self.root / "lost-attempt-receipts")
            with patch.object(self.server, "review_attempts", lost_store):
                status, _, receipt = self.held_http("POST", review_page.SAVE_FAILURE_PATH, report.encode(),
                                                    headers=report_headers)
            self.assertEqual((status, receipt), (200, {"outcome": "saved", "words_saved": True}))
            status, response = self.post(studio_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
            self.assertEqual(status, 200, response)
            result = cast(dict[str, object], json.loads(response))
            self.assertIs(result["words_saved"], True)
            send.assert_called_once_with(owner.id, change_page.SENDER, words)
            closed = list_records.load(keeper.id, answered.id)
            self.assertIs(closed.state, list_records.ItemState.CLOSED)
            self.assertEqual(closed.closing_words, "Read by nate")
            self.assertEqual(list_records.unread_answer_ids(closed), frozenset())
            self.assertEqual(sum(isinstance(entry.what, list_records.FieldChange) and entry.what.action == "Closed"
                                 for entry in closed.log), 1)

    def test_studio_mark_read_saves_at_once_when_undo_turns_off(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        key = "submission/question/layout"
        now = the_list.now()
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", now, list_exchange.Nate.USER, owner.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", now, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            destination = the_list.file_exchanges(source, (exchange,), exchange.question,
                                                  linked=the_list.NextNumber.AVAILABLE,
                                                  owner=owner.id, members=staff.snapshot())
        answered = list_records.load(keeper.id, f"L{destination.number}")
        self.assertTrue(list_records.unread_answer_ids(answered))
        address = self.studio_mark_read_fields(keeper.id, answered)
        body = urlencode({**address, "action": "read", "words": "", "until": ""}).encode()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              capture_sender("send_to_staff")):
            status, hold, reply = self.held_http("POST", studio_page.PAGE_PATH, body, headers={
                "Content-Type": "application/x-www-form-urlencoded", send_hold.HOLD_HEADER: "1",
                send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: uuid4().hex})
        self.assertEqual((status, hold, reply.get("state")), (200, "", "read"), reply)
        self.assertIs(reply.get("words_saved"), True)
        self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        self.assertEqual(self.hold_states(), ["released"])
        self.assertFalse(list_records.unread_answer_ids(list_records.load(keeper.id, answered.id)))

    def test_first_load_after_a_quiet_period_keeps_answers_from_either_page(self) -> None:
        now = time.monotonic()
        navigation = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
        for route in (review_page.PAGE_PATH, list_page.STUDIO_CARD_PATH):
            with self.subTest(route=route), patch.object(time, "monotonic", side_effect=lambda: now):
                case = self.review_fixture()
                question = case.file_refusal(case.fixture.unit)
                key = review_items.question_record_key(question)
                target = the_list.exchange_reservation(key)
                assert isinstance(target, the_list.ExchangeDestination)
                keeper = target.destination.keeper
                item = the_list.add(keeper, "Follow the question", owner=case.fixture.unit.id, source="test", changes={})
                _ = the_list.link(keeper, item.id, (key,), source="test")
                fragment = list_page.STUDIO_CARD_PATH + "?" + urlencode({
                    "body": key, "item": f"{keeper}/L{target.destination.number}"})
                cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
                self.addCleanup(cache.close)
                studio = studio_cache.StudioPageCache(self.server.studio_build, self.server.studio_inputs)
                self.addCleanup(studio.close)
                cache.readers.studio = studio.readers.studio
                studio.readers = cache.readers
                with (patch.object(self.server, "root", case.root), patch.object(self.server, "studio_cache", studio),
                      patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
                      patch.object(serve, "tailscale_ip", return_value="127.0.0.1"), capture_sender("send_to_staff")):
                    old = cache.get()
                    first = self.request(studio_page.PAGE_PATH, headers=navigation)
                    self.assertEqual(first.status, 200)
                    self.assertIn(b"1 review for you", first.body)
                    if route == list_page.STUDIO_CARD_PATH:
                        card = self.request(fragment)
                        revision = re.search(rb'name="revision" value="([^"]+)"', card.body)
                        assert revision is not None
                        body = case.body(key, "answer", "Use the wide layout.") + "&" + urlencode({"revision": revision[1].decode()})
                    else:
                        body = case.refusal_answer(old, key, "Keep the draft.")
                    now += 1
                    # Keep the previous publication until the worker can read the saved answer.
                    with patch.object(cache, "publish_item", side_effect=OSError("Publication failed.")):
                        status, reply = self.post(route, body)
                    self.assertEqual(status, 200, reply)
                    self.assertEqual(update_registration.read_question_record(question.path, question.owner).status, "closed")
                    now += 600
                    other = case.question(f"Another question for {route}?")
                    page = self.request(studio_page.PAGE_PATH, headers=navigation)
                    self.assertEqual(page.status, 200)
                    self.assertNotIn(b"data-page-facts data-studio-old", page.body)
                    self.assertNotIn(b"1 review for you", page.body)
                    links = self.request(studio_page.PAGE_PATH + "?" + list_page.LINKS_QUERY)
                    self.assertIn(b"Reviews done", links.body)
                    cache.start()
                    current = cache.current()
                    self.assertNotIn(key, current.records)
                    self.assertIn(other, current.records)
                    cache.close()

    def test_studio_load_gets_an_old_page_at_once_but_never_without_a_save(self) -> None:
        navigation = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
        keeper, item = self.list_keeper_item("First title")
        first = self.request(studio_page.PAGE_PATH, headers=navigation)
        item_link = studio_page.PAGE_PATH + "?" + urlencode({"item": f"{keeper.id}/{item.id}"})
        with patch.object(self.server.studio_cache, "build", side_effect=OSError("A load must not render.")):
            _ = the_list.update(keeper.id, item.id, {"title": "Second title"}, source="morty")
            for path in (studio_page.PAGE_PATH, item_link):
                old = self.request(path, headers=navigation)
                self.assertEqual((old.status, old.headers["etag"]), (200, first.headers["etag"]))
                self.assertIn(b"data-page-facts data-studio-old data-studio-etag=", old.body)
        refreshed = self.request(studio_page.PAGE_PATH, headers={"If-None-Match": first.headers["etag"]})
        self.assertIn(b"Second title", refreshed.body)
        self.assertNotIn(b"data-page-facts data-studio-old", refreshed.body)
        self.assertNotIn(b"data-page-facts data-studio-old", self.request(studio_page.PAGE_PATH, headers=navigation).body)

        def save(_handler: serve.ReviewLinksHandler, _route: object) -> None:
            _ = the_list.update(keeper.id, item.id, {"title": "Title from the page"}, source="nate")
            _handler.redirect(studio_page.PAGE_PATH)

        with patch.object(serve.ReviewLinksHandler, "_post_route", save):
            self.assertEqual(self.post(studio_page.PAGE_PATH, "")[0], 303)
        saved = self.request(studio_page.PAGE_PATH, headers=navigation)
        self.assertIn(b"Title from the page", saved.body)
        self.assertNotIn(b"data-page-facts data-studio-old", saved.body)

    def test_an_agent_post_is_not_a_save_and_a_link_to_its_item_waits(self) -> None:
        navigation = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
        keeper, _ = self.list_keeper_item("First title")
        cache = self.server.studio_cache
        first = self.request(studio_page.PAGE_PATH, headers=navigation)
        cache.readers.studio.last_read -= 600
        cache.readers.review.last_read -= 600
        saves = cache.readers.saves

        def filed(handler: serve.ReviewLinksHandler, _route: object) -> None:
            handler.json_response(201, {})

        with patch.object(serve.ReviewLinksHandler, "_post_route", filed):
            _, added = self.list_keeper_item("Item from an agent")
            self.assertEqual(self.post(review_page.NEW_ITEM_PATH, "", headers={send_hold.AGENT_HEADER: "1"})[0], 201)
            self.assertEqual(cache.readers.saves, saves)
            self.assertFalse(cache.readers.studio.active() or cache.readers.review.active())
            with patch.object(cache, "build", side_effect=OSError("A load must not render.")):
                old = self.request(studio_page.PAGE_PATH, headers=navigation)
            self.assertEqual((old.status, old.headers["etag"]), (200, first.headers["etag"]))
            self.assertIn(b"data-page-facts data-studio-old", old.body)
            link = self.request(studio_page.PAGE_PATH + "?" + urlencode({"item": f"{keeper.id}/{added.id}"}),
                                headers=navigation)
            self.assertIn(b"Item from an agent", link.body)
            # A sender that does not name itself can be nate.
            self.assertEqual(self.post(review_page.NEW_ITEM_PATH, "")[0], 201)
        self.assertGreater(cache.readers.saves, saves)

    def test_studio_followup_on_a_unit_item_goes_to_the_owner(self) -> None:
        keeper = self.configure_list_keeper()
        showrunner = fixture_member("showrunner", name="layout")
        owner = fixture_member("unit", name="layout-check", parent=showrunner.id)
        producer = fixture_member("producer", name="layout-producer")
        item = self.working_studio_question(keeper.id, owner.id)
        _ = the_list.update(keeper.id, item.id, {"producer": producer.id}, source="fixture")
        status = self.server.delivery_status
        with (patch.object(the_list.ListQuestionRouting, "_available", return_value=True),
              patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True) as available,
              patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              redirect_stdout(StringIO())):
            for index, (online, recipient) in enumerate(((True, producer), (True, owner), (False, keeper)), 1):
                available.return_value = online
                request = list_records.PageRequest(uuid4().hex, "question", f"Which layout fits for case {index}?")
                change_page.deliver(list_question_delivery.ask_question(keeper.id, item.id, request, status), status)
                saved = list_records.load(keeper.id, item.id)
                self.assertEqual(saved.owner, owner.id)
                self.assertEqual(saved.questions[-1].recipient_id(keeper.id), recipient.id)
                if not online:
                    self.assertEqual(saved.questions[-1].recipient,
                                     question_record.KeeperForUnavailableProducer(keeper.id, owner.id))
                self.assertEqual(send.call_args.args[0], recipient.id)
                self.assertEqual(the_list.has_open_followup(saved), index > 1)
                with patch.object(staff, "caller_identity", return_value=recipient.current_session):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", f"Q{index}",
                                                    "--text", "Use the wide layout."]), 0)

    def test_studio_followup_reads_two_replies_and_shows_only_under_answering(self) -> None:
        # nate, List 2424/2425: a follow-up on an answer reads it, so the item leaves Answered.
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        item = self.working_studio_question(keeper.id, owner.id)
        status = self.server.delivery_status
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              redirect_stdout(StringIO())):
            for words in ("Which width fits?", "Which margin fits?"):
                request = list_records.PageRequest(uuid4().hex, "question", words)
                change_page.deliver(list_question_delivery.ask_question(keeper.id, item.id, request, status), status)
            with patch.object(staff, "caller_identity", return_value=keeper.current_session):
                for question, words in (("Q1", "Use 800 pixels."), ("Q2", "Use 16 pixels.")):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", question, "--text", words]), 0)
            answered = list_records.load(keeper.id, item.id)
            self.assertEqual(list_records.unread_answer_ids(answered), {"Q1", "Q2"})
            followup = list_records.PageRequest(uuid4().hex, "question", "What fits on a phone?")
            change_page.deliver(list_question_delivery.ask_question(keeper.id, item.id, followup, status), status)
        pending = list_records.load(keeper.id, item.id)
        self.assertEqual(list_records.unread_answer_ids(pending), frozenset())
        self.assertNotIn(list_records.ItemMark.NEW_ANSWER, pending.marks)
        self.assertIs(pending.unread_since, list_records.NoTimestamp.UNSET)
        self.assertTrue(the_list.has_open_followup(pending))
        self.assertEqual(self.list_filter_markup("?show=needs-me")[0], [])
        self.assertEqual(self.list_filter_markup("?show=answered")[0], [])
        visible, chips = self.list_filter_markup("?show=answering")
        self.assertEqual(visible, [str(item.number)])
        self.assertEqual(chips["show", "answering"], ("true", "1"))
        detail = self.studio_detail(keeper.id, pending)
        self.assertIn(b"Use 800 pixels.", detail.body)
        self.assertIn(b"Use 16 pixels.", detail.body)
        self.assertNotIn(b'value="read">Mark read</button>', detail.body)

    def test_studio_asks_two_followups_on_the_same_answered_item(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        item = self.working_studio_question(keeper.id, owner.id)
        server_status = self.server.delivery_status
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        marked = {send_hold.HOLD_HEADER: "1", "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True),
              patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              redirect_stdout(StringIO())):
            initial_words = "Which layout fits?"
            initial = list_records.PageRequest(uuid4().hex, "question", initial_words)
            change_page.deliver(list_question_delivery.ask_question(keeper.id, item.id, initial, server_status), server_status)
            answers = ("Use a wide layout.", "Use 800 pixels.", "Use 600 pixels on a phone.")
            questions = (initial_words, "Which width fits?", "What fits on a phone?")
            for index, answer in enumerate(answers):
                answerer = keeper if index == 0 else owner
                with patch.object(staff, "caller_identity", return_value=answerer.current_session):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", f"Q{index + 1}", "--text", answer]), 0)
                answered = list_records.load(keeper.id, item.id)
                self.assertIs(answered.state, list_records.ItemState.ANSWERED)
                self.assertEqual(self.list_filter_markup("?show=answered")[0], [str(item.number)])
                if index + 1 == len(questions):
                    break
                route = the_list.ListQuestionRouting(staff.snapshot()).item_followup_receiver(keeper.id, answered)
                request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, answered),
                    list_page.form_secret(self.root), ask_signature=route.signature)
                body = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                                  "action": "question", "words": questions[index + 1], "until": ""}).encode()
                status, hold, fields = self.held_http("POST", studio_page.PAGE_PATH, body, headers=marked)
                self.assertEqual((status, hold), (202, "held"), fields)
                endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
                self.assertEqual(list_records.load(keeper.id, item.id), answered)
                if index == 0:
                    self.assertEqual(self.held_http("POST", endpoint + "/undo")[0], 200)
                    self.assertEqual(list_records.load(keeper.id, item.id), answered)
                    status, _, fields = self.held_http("POST", studio_page.PAGE_PATH, body, headers=marked)
                    self.assertEqual(status, 202, fields)
                    endpoint = f"{send_hold.HOLD_PATH}/{fields['hold']}"
                self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
                status, _, saved = self.held_result(endpoint)
                self.assertEqual((status, saved.get("open_followup")), (200, "true"), saved)
                self.assertEqual(self.list_filter_markup("?show=needs-me")[0], [])
                self.assertEqual(self.list_filter_markup("?show=needs-me")[0], [])
                self.assertEqual(self.list_filter_markup("?show=answering")[0], [str(item.number)])
                self.assertEqual(send.call_args.args[0], owner.id)
            self.assertEqual(send.call_count, 3)
        saved_item, = the_list.records(keeper.id)
        self.assertEqual(saved_item.id, item.id)
        detail = list_page.action_state(keeper.id, saved_item, status=server_status, include_detail=True).get("detail_html", "")
        positions = [detail.index(words, detail.index('data-question="Q1"'))
                     for exchange in zip(questions[:2], answers[:2], strict=True) for words in exchange]
        self.assertLess(detail.index(answers[2]), detail.index('data-question="Q1"'))
        self.assertEqual(positions, sorted(positions))
        for words in (*questions, *answers):
            self.assertEqual(detail.count(words), 1)

    def test_studio_question_moves_to_answered_after_unlink(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = replace(case.submission_request(kind, owner.id), page="studio",
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
        self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        working, = the_list.records(keeper.id)
        self.assertIs(working.state, list_records.ItemState.WORKING)
        question = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE,
                                               f"submission/question/{request.request_id}")
        self.assertEqual(working.native_question, question)
        _ = the_list.unlink(keeper.id, working.id, (key,), source="nate")
        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
        self.assertTrue(review_submissions.answer(reply, "Use the wide layout.", owner.id))
        answered, = the_list.records(keeper.id)
        self.assertEqual((answered.id, answered.reviews, answered.native_question), (working.id, (), question))
        self.assertIs(answered.state, list_records.ItemState.ANSWERED)
        self.assertTrue(list_records.unread_answer_ids(answered))

    def test_studio_marks_a_second_linked_question_read_without_closing_the_item(self) -> None:
        _ = self.enterContext(legacy_question_store())
        case = self.review_fixture()
        keeper = self.configure_list_keeper()
        item = self.working_studio_question(keeper.id, keeper.id)
        question = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, keeper.id))
        key = review_items.submission_review_key(question)
        _ = the_list.link(keeper.id, item.id, (key,), source="nate")
        words = "Use the links on the right."
        self.assertTrue(review_submissions.answer(question.key, words, question.owner))
        snapshot = review_page.build_snapshot(case.root)
        self.assertNotIn(key, {entry["key"] for entry in snapshot.entries})
        current = list_records.load(keeper.id, item.id)
        self.assertIs(current.state, list_records.ItemState.WORKING)
        self.assertEqual(current.native_question, item.native_question)
        answer, = list_records.unread_answer_ids(current)
        self.assertEqual(answer, list_records.ReturnedAnswerId(f"submission/question/{question.request_id}", "followup:1"))
        page = self.request(f"{studio_page.PAGE_PATH}?show=answered")
        self.assertEqual(page.status, 200, page.body)
        summary = re.search(rb'<tbody data-list-item[^>]*data-state="Working"[^>]*>', page.body)
        assert summary is not None
        self.assertNotIn(b" hidden", summary[0])
        self.assertIn(b'<small data-new-answer>New answer</small>', page.body)
        address = self.studio_mark_read_fields(keeper.id, current)
        body = urlencode({**address, "action": "read", "words": "", "until": ""})
        status, response = self.post(studio_page.PAGE_PATH, body)
        self.assertEqual(status, 200, response)
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual((saved.state, saved.native_question), (item.state, item.native_question))
        self.assertFalse(list_records.unread_answer_ids(saved))
        self.assertFalse(review_submissions.answer(question.key, words, question.owner))
        self.assertEqual(list_records.load(keeper.id, item.id), saved)

    def test_question_state_rejects_ordinary_close_remove_and_update(self) -> None:
        keeper = self.configure_list_keeper()
        item = self.working_studio_question(keeper.id, keeper.id)
        with self.assertRaisesRegex(list_records.ListError, r"A question from nate cannot be closed this way\."):
            _ = the_list.close(keeper.id, item.id, "Cancel the work.", source="fixture")
        with self.assertRaisesRegex(list_records.ListError, "You cannot set a question's state directly"):
            _ = the_list.update(keeper.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="fixture")
        prefix, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
        body = urlencode({"keeper": keeper.id, "id": item.id, "request": prefix, "token": token,
                          "action": "remove", "words": "", "until": ""})
        detail = list_page.render_item_detail(self.root, list_page.ListRecord(keeper.id, item),
                                             status=change_page.DeliveryStatus(self.root), review_records={})
        self.assertNotIn(b'<button name="action" value="remove">Close item</button>', detail)
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            code, response = self.post(studio_page.PAGE_PATH, body, headers={send_hold.REPLAY_HEADER: "1"})
        self.assertEqual(code, 400, response)
        self.assertIn(b"You cannot close a question from the Studio.", response)
        self.assertEqual(list_records.load(keeper.id, item.id), item)

    def test_question_ask_and_tell_use_their_own_signed_recipients_on_retry(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("producer", name="layout-owner")
        producer = fixture_member("producer", name="layout-producer")
        item = self.working_studio_question(keeper.id, owner.id)
        item = the_list.update(keeper.id, item.id, {"producer": producer.id}, source="fixture")
        status = change_page.DeliveryStatus(self.root)
        with patch.object(the_list.ListQuestionRouting, "_available", return_value=True):
            entry = list_page.ListRecord(keeper.id, item)
            detail = list_page.render_item_detail(self.root, entry, status=status, review_records={})
            secret = list_page.form_secret(self.root)
            route = the_list.ListQuestionRouting(staff.snapshot()).receiver(keeper.id, producer.id)
            ask, ask_token = list_page.signed_item_request(entry, secret, ask_signature=route.signature)
            tell, tell_token = list_page.signed_item_request(entry, secret)
        self.assertIn(b'value="question" disabled>Ask layout-producer</button>', detail)
        self.assertIn(b'value="tell" disabled>Tell layout-owner</button>', detail)
        self.assertIn(b'aria-label="Your words"', detail)
        common = {"keeper": keeper.id, "id": item.id, "until": ""}
        ask_body = urlencode({**common, "request": ask, "token": ask_token,
                              "action": "question", "words": "Which size fits?"})
        tell_body = urlencode({**common, "request": tell, "token": tell_token,
                               "action": "tell", "words": "The 800 pixel layout fits."})
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as ask_send,
              patch.object(the_list.ListQuestionRouting, "_available", return_value=True)):
            list_page.deliver(list_page.submit(self.root, ask_body, status))
            _ = the_list.update(keeper.id, item.id, {"producer": keeper.id}, source="fixture")
            list_page.deliver(list_page.submit(self.root, ask_body, status))
        ask_send.assert_called_once()
        self.assertEqual(ask_send.call_args.args[0], producer.id)
        with capture_sender("send_to_staff") as tell_send:
            for _ in range(2):
                list_page.deliver(list_page.submit(self.root, tell_body, status))
        tell_send.assert_called_once()
        self.assertEqual(tell_send.call_args.args[0], owner.id)
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(saved.questions[0].recipient_id(keeper.id), producer.id)
        self.assertEqual(the_list.feedback_requests(saved)[tell].recipient, owner.id)

    def test_review_card_shows_only_the_unfiled_answer(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        item = the_list.add(keeper.id, "Select a layout", owner=owner.id, source="nate", changes={})
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = case.submission_request(kind, owner.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            with legacy_question_store():
                created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        _ = the_list.link(keeper.id, item.id, (key,), source="nate")
        question = cache.get().records[key].source
        assert isinstance(question, review_items.QuestionSource)
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        older = "The old layout reply stays in Review."
        older_reply = review_events.ReviewLog(datetime.now(timezone.utc) - timedelta(days=1), owner.id, "Answer: " + older)
        record = question.record
        log = review_events.decode(record.item.get("review_log", ""))
        record = replace(record, item={**record.item, "review_log": review_events.encode((older_reply, *log))})
        update_registration.write_question_record(record)

        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], request.request_id)
        words = "Use the compact layout on narrow screens."
        self.assertTrue(review_submissions.answer(reply, words, owner.id))
        snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertIn(b'<button type="button" hidden id="filter-type-question"', snapshot.page)
        self.assertIn(b'<button type="button" hidden id="filter-type-response"', snapshot.page)
        handoff = snapshot.records[key].exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.exchange_ids, {"followup:1"})
        self.assertEqual(len(handoff.answer_events), 1)
        detail = list_page.render_item_detail(case.root, list_page.ListRecord(keeper.id, list_records.load(keeper.id, item.id)),
                                             status=case.status, review_records={})
        log_html = detail.partition(b'class="list-log-scroll"')[2].partition(b'</ol>')[0]
        self.assertEqual(log_html.count(words.encode()), 1)
        card = snapshot.body(key, view=review_page.ReviewBodyView.CARD)
        self.assertIn(older.encode(), card)
        self.assertFalse(words.encode() in card, "The Review card repeats the filed reply.")

        followup = "Which layout works on wide screens?"
        with capture_sender("send_to_staff"):
            delivery, _ = review_page.submit(case.root, case.body(key, "question", followup), case.status)
            assert isinstance(delivery, change_page.MessageDelivery)
            change_page.deliver(delivery, case.status)
        waiting = review_page.build_snapshot(case.root)
        self.assertIs(waiting.records[key].state, review_items.ReviewState.WAITING)
        card = waiting.body(key, view=review_page.ReviewBodyView.CARD)
        self.assertIn(older.encode(), card)
        self.assertIn(followup.encode(), card)
        self.assertFalse(words.encode() in card, "The Waiting card repeats the filed reply.")

    def test_filed_native_pair_hides_its_log_copy_and_keeps_the_unmatched_reply(self) -> None:
        from scripts.review_links import answer_sources

        case = self.review_fixture()
        key = case.question()
        source = review_page.build_snapshot(case.root).records[key].source
        assert isinstance(source, review_items.QuestionSource)
        members = staff.snapshot()
        keeper = record_store.list_keeper(conf.read("console"), members)
        assert keeper is not None
        item = the_list.add(keeper.id, "Select a layout", owner=source.record.owner, source="nate", changes={})
        _ = the_list.link(keeper.id, item.id, (key,), source="nate")
        answered_at = datetime.now(timezone.utc)
        unmatched = review_events.ReviewLog(answered_at - timedelta(minutes=1), source.record.owner,
                                            "Answer: Keep the existing menu.")
        words = "Use the compact layout."
        record = replace(source.record, item={**source.record.item,
            "followups": [{"followup": "Which layout works?", "reply": words, "replied_at": answered_at.isoformat()}],
            "answered_at": answered_at.isoformat(), "review_log": review_events.encode((unmatched,))})
        update_registration.write_question_record(record)
        before = review_page.build_snapshot(case.root)
        self.assertIn(words.encode(), before.body(key))

        answer_sources.file_saved_question(record, members)
        after = review_page.build_snapshot(case.root)
        current = after.records[key]
        handoff = current.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.answer_events)
        self.assertTrue(current.unread_answer)
        card = after.body(key)
        self.assertIn(unmatched.words.encode(), card)
        self.assertNotIn(words.encode(), card)
        saved = list_records.load(keeper.id, item.id)
        returned, = (entry.what for entry in saved.log if isinstance(entry.what, list_records.ReturnedAnswer))
        self.assertEqual(returned.words, words)

    @patch.object(answer_sources, "save_source_reply", new=Mock(return_value=None))
    def test_review_answer_returns_to_the_linked_list_log_once(self) -> None:
        case = self.review_fixture()
        owner = fixture_member("producer", name="layout-owner")
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        kind = new_item_dialog.SubmissionKind.QUESTION
        request = replace(case.submission_request(kind, owner.id), page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            with legacy_question_store():
                created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        item, = the_list.records(keeper.id)
        self.assertEqual((item.number, item.reviews), (sent["list_number"], (key,)))
        _ = the_list.park(keeper.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        origin = review_items.submission_origin(cache.get().records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], origin.request_id)
        words = "Use the compact layout on narrow screens."

        def fail_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", side_effect=fail_receipt), \
                self.assertRaisesRegex(new_item_answer.AnswerNotOnList, "Could not save the List receipt."):
            _ = review_submissions.answer(reply, words, owner.id)
        first, = the_list.records(keeper.id)
        self.assertEqual(first.id, item.id)
        self.assertIs(first.state, list_records.ItemState.ANSWERED)
        self.assertIs(first.parked_until, list_records.ParkUntilDelivered.DELIVERED)
        exchange, = first.filed_exchanges
        answer_id = list_records.ReturnedAnswerId(exchange.source_key, exchange.exchange_id)
        saved_answer, = (entry for entry in first.log if isinstance(entry.what, list_records.ReturnedAnswer))
        self.assertEqual((saved_answer.what, saved_answer.source), (list_records.ReturnedAnswer(answer_id, words), owner.id))

        destination = list_destination.ListDestination(keeper.id, item.number)
        self.assertFalse(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)))
        snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertTrue(snapshot.records[key].unread_answer)
        self.assertIn(words.encode(), snapshot.body(key))
        self.assertEqual(snapshot.filed_item_url(case.root, key), "")
        page = list_page.render(case.root, include_counts=False, query="show=needs-me")
        self.assertRegex(page, rb'<tbody data-list-item[^>]*data-unread-answer="true"[^>]*><tr')
        self.assertIn(b'<small data-new-answer>New answer</small>', page)
        detail = list_page.render_item_detail(case.root, list_page.ListRecord(keeper.id, first),
                                             status=case.status, review_records={})
        log = detail.partition(b'class="list-log-scroll"')[2].partition(b'</ol>')[0]
        self.assertNotIn(words.encode(), log)
        self.assertRegex(detail, rb'<h3>Answer from <span[^>]*>layout-owner</span>')
        questions = detail.partition(b'<h3>Answer from ')[2].partition(b'</section>')[0]
        self.assertEqual(questions.count(words.encode()), 1)
        self.assertEqual(detail.count(words.encode()), 1)

        self.assertFalse(review_submissions.answer(reply, words, owner.id))
        self.assertEqual(list_records.load(keeper.id, item.id), first)
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        snapshot, _ = cache.publish_record(cache.get(), key)
        self.assertNotIn(key, {row["key"] for row in snapshot.entries})
        self.assertEqual(snapshot.filed_item_url(case.root, key), review_page.report_url(destination) + "&reveal=1")

        read = the_list.mark_read(keeper.id, item.id, source=list_records.PAGE_SOURCE)
        self.assertFalse(review_submissions.answer(reply, words, owner.id))
        self.assertEqual(list_records.load(keeper.id, item.id), read)
        self.assertEqual(list_records.unread_answer_ids(read), frozenset())
        self.assertIs(read.state, list_records.ItemState.CLOSED)
        self.assertIs(read.parked_until, list_records.NoTimestamp.UNSET)
        self.assertEqual(read.closing_words, "Read by nate")
        query = urlencode({"item-state": item.id, "keeper": keeper.id})
        response = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(response.status, 200, response.body)
        body = cast(list_page.SavedActionState, json.loads(response.body))
        self.assertIs(body.get("detail_closed"), True)
        self.assertEqual(body.get("unread_answer"), "false")
        detail = body.get("detail_html", "")
        self.assertNotIn('<small data-new-answer>New answer</small>', detail)
        self.assertEqual(detail.count(words), 1)

    def test_proposal_reply_retry_saves_the_missing_list_receipt(self) -> None:
        case = self.review_fixture()
        document = case.fixture.production.parent / "producer.md"
        _ = document.write_text(f"# Producer\n- **Proposals:** {document.parent / 'producer-proposals'}\n")
        owner = fixture_member("producer", name="layout-owner", doc=staff.LiveDoc(local_machine(), document))
        keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
        assert keeper is not None
        kind = new_item_dialog.SubmissionKind.PROPOSAL
        request = replace(case.submission_request(kind, owner.id), page="list", request_id="r6-" + uuid4().hex,
                          page_recipient=new_item_dialog.PageRecipient.SELECTED)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status), capture_sender("send_to_staff")):
            created = self.new_item_http(self.new_item_body(request), finished=True)
            self.assertEqual(created.status, 200, created.body)
        sent = cast(dict[str, str], json.loads(created.body))
        key = sent["key"]
        item, = the_list.records(keeper.id)
        self.assertEqual((item.number, item.reviews), (sent["list_number"], (key,)))
        # Recreate a Review reply command issued before List questions used the shared writer.
        with capture_sender("send_to_staff"), patch.object(review_actions, "work_question", return_value=None):
            delivery, _ = review_page.submit(case.root, case.body(key, "question", "Which checks stay?"), case.status)
            assert isinstance(delivery, change_page.MessageDelivery)
            change_page.deliver(delivery, case.status)
        waiting = review_page.build_snapshot(case.root)
        origin = review_items.submission_origin(waiting.records[key])
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        reply = new_item_dialog.submission_key(kind, owner.id, sent["id"], origin.request_id)
        words = "Keep the layout checks."

        def fail_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", side_effect=fail_receipt), \
                self.assertRaisesRegex(new_item_answer.AnswerNotOnList, "Could not save the List receipt."):
            _ = review_submissions.answer(reply, words, owner.id)
        destination = list_destination.ListDestination(keeper.id, item.number)
        first = list_records.load(keeper.id, item.id)
        exchange, = first.filed_exchanges
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), frozenset())
        answer, = (entry.what for entry in first.log if isinstance(entry.what, list_records.ReturnedAnswer))
        self.assertEqual(answer.words, words)
        snapshot = review_page.build_snapshot(case.root)
        self.assertNotIn(key, {row["key"] for row in snapshot.entries})
        self.assertTrue(snapshot.records[key].unread_answer)
        self.assertIn(words.encode(), test_review_page.retained_body(snapshot, key))

        self.assertFalse(review_submissions.answer(reply, words, owner.id))
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        self.assertEqual(list_records.load(keeper.id, item.id), first)
        snapshot = review_page.build_snapshot(case.root)
        self.assertNotIn(key, {row["key"] for row in snapshot.entries})
        self.assertFalse(snapshot.records[key].unread_answer)
        self.assertNotIn(words.encode(), test_review_page.retained_body(snapshot, key))

    @contextmanager
    def busy_review_repository(self, listing: Path) -> Generator[None]:
        root = listing.parent
        # A second process must hold the lock because the owner can enter it again.
        writer = [sys.executable, '-m', 'scripts.lib.main_push_lock', '--checkout', str(root), '--',
                  sys.executable, '-c', 'import sys; print("locked", flush=True); sys.stdin.read()']
        with subprocess.Popen(writer, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
            assert process.stdout is not None
            self.assertEqual(process.stdout.readline(), 'locked\n')
            yield

    def verdict_tick(self) -> None:
        with patch.object(serve, "loaded_module_stamps", return_value={}):
            self.server.next_code_check = 0
            serve.ReviewLinksServer.service_actions(self.server)
        thread = self.server.verdict_recovery
        assert thread is not None
        thread.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(thread.is_alive())

    def check_verdict_retry(self, scenario: str) -> None:
        case = self.review_fixture(changes=1, feature_project=True, use_git=True)
        listing = case.fixture.review_list
        intent = change_review.PendingVerdictCleanup.for_row(case.root, listing, "C1").intent
        key = "page-owner/C1"
        self.propose_feature(key)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        git = ["git", "-C", str(listing.parent)]
        with (patch.object(self.server, "service_actions"),
              patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(change_page, "send_to_staff") as send,
              patch.object(change_page, "close_feature_log", wraps=change_page.close_feature_log) as closeout,
              patch.object(change_page, "apply_saved_linked_verdict", wraps=change_page.apply_saved_linked_verdict) as linked):
            with self.busy_review_repository(listing):
                status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, "works"))
                self.finish_background_writes()
                self.assertEqual(status, 200, body)
                self.assertEqual(case.fixture.proposal(key)["status"], "landed")
                send.assert_called_once()
                self.assertTrue(intent.is_file())
                if scenario == "still busy":
                    self.verdict_tick()
                    self.assertTrue(intent.is_file())
                    self.assertNotEqual(subprocess.run([*git, "rev-parse", "--verify", "HEAD"], capture_output=True).returncode, 0)
                if scenario == "restart":
                    _ = self.enterContext(patch.object(change_review, "_verdict_commits", set[Path]()))
                    self.server.delivery_status = change_page.DeliveryStatus(case.root)
                    change_page.recover_pending(self.server.delivery_status)
                    self.assertEqual(change_review.deferred_verdict_commits(case.root), (intent,))
            if scenario == "other write":
                change_review.record_review_log(listing, "C1", "Checked.", case.fixture.production)
            self.verdict_tick()
            self.assertFalse(intent.exists())
            self.assertFalse(change_review.deferred_verdict_commits(case.root))
            self.assertEqual(subprocess.check_output([*git, "show", f"HEAD:{listing.name}"]), listing.read_bytes())
            self.assertEqual(subprocess.check_output([*git, "rev-list", "--count", "HEAD"]), b"1\n")
            send.assert_called_once()
            linked.assert_called_once()
            self.assertEqual(closeout.call_args_list, [call(key, "works", check_only=True), call(key, "works")])

    def test_list_close_queues_works_for_the_same_timed_retry(self) -> None:
        case = self.review_fixture(changes=1, use_git=True)
        listing = case.fixture.review_list
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Check the move", owner=case.fixture.unit.id, source="test", changes={})
        change_review.save_item_link(listing, "C1", item.id, case.fixture.production)
        with patch.object(self.server, "service_actions"), patch.object(self.server, "delivery_status", case.status):
            with (self.busy_review_repository(listing),
                  patch.object(change_review, "end_row_scratch", return_value=["try folder not checked: busy"])):
                change_review.record_close_verdicts(keeper, item.id, ("page-owner/C1",), "bob")
                self.assertEqual(change_review.review_snapshot(listing).reviewed[0]["Verdict"], "works")
            self.verdict_tick()
            saved = subprocess.check_output(["git", "-C", str(listing.parent), "show", f"HEAD:{listing.name}"])
            self.assertEqual(saved, listing.read_bytes())
            intent = change_review.PendingVerdictCleanup.for_row(case.root, listing, "C1").intent
            self.assertEqual(change_review.PendingVerdictCleanup.load(intent).work, change_review.VerdictWork.SCRATCH)
            with patch.object(change_page, "apply_saved_linked_verdict") as linked:
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
                linked.assert_not_called()
            self.assertFalse(intent.exists())

    def test_timed_retry_commits_works_without_another_write(self) -> None:
        self.check_verdict_retry("idle")

    def test_timed_retry_keeps_works_when_the_lock_is_still_busy(self) -> None:
        self.check_verdict_retry("still busy")

    def test_restart_restores_the_timed_verdict_retry(self) -> None:
        self.check_verdict_retry("restart")

    def test_timed_retry_accepts_another_writers_commit(self) -> None:
        self.check_verdict_retry("other write")

    def test_review_saves_works_when_git_is_busy(self) -> None:
        case = self.review_fixture(changes=2, use_git=True)
        listing = case.fixture.review_list
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'send_to_staff') as send):
            with self.busy_review_repository(listing), redirect_stderr(StringIO()) as errors:
                status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), 'page-owner/C1', 'works'))
                self.assertEqual(status, 200, body)
                self.assertIn('written but not committed', errors.getvalue())
                self.assertEqual(change_review.review_snapshot(listing).reviewed[0]['Verdict'], 'works')
                send.assert_called_once()
                request = case.card_body(cache.get(), 'page-owner/C2', 'not works')
                status, body = self.post(review_page.PAGE_PATH, request)
                self.finish_background_writes()
                self.assertEqual(status, 200, body)
                verdicts = {row['#']: row['Verdict'] for row in change_review.review_snapshot(listing).reviewed}
                self.assertEqual(verdicts, {'C1': 'works', 'C2': 'not works'})
            change_review.record_review_log(listing, 'C1', 'Check complete.', case.fixture.production)
            saved = subprocess.check_output(['git', '-C', str(listing.parent), 'show', f'HEAD:{listing.name}'])
            self.assertEqual(saved, listing.read_bytes())

    def test_studio_saves_linked_verdicts_when_git_is_busy(self) -> None:
        case = self.review_fixture(changes=2, use_git=True)
        listing = case.fixture.review_list
        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Check the moves', owner=case.fixture.unit.id, source='test', changes={})
        keys = ('page-owner/C1', 'page-owner/C2')
        _ = the_list.link(keeper, item.id, keys, source='test')
        for row in ('C1', 'C2'):
            change_review.save_item_link(listing, row, item.id, case.fixture.production)
        browser = list_page.change_card_browser(case.root)
        assert browser is not None
        with self.busy_review_repository(listing):
            for key, outcome in zip(keys, ('works', 'not works')):
                change = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key]
                target = review_actions.read_linked_change_target(f'{keeper}/{item.id}', change)
                card = review_page.linked_change_fields(change, target, browser)
                fields = {name: [value] for name, value in {**card, 'outcome': outcome, 'feedback': ''}.items()}
                with redirect_stderr(StringIO()) as errors:
                    delivery = review_page.submit_linked_change(case.root, browser, fields, case.status).delivery
                self.assertIn('written but not committed', errors.getvalue())
                assert isinstance(delivery, change_page.MessageDelivery)
                cleanup = delivery.scratch_cleanup
                assert isinstance(cleanup, change_review.PendingVerdictCleanup)
                self.assertEqual(cleanup.verdict, outcome)
                if outcome == 'not works':
                    with (patch.object(the_list, 'apply_linked_change_fault', side_effect=OSError('List write failed')),
                          self.assertRaises(change_review.VerdictDurabilityUnconfirmed)):
                        change_page.apply_saved_linked_verdict(cleanup, case.status)
        self.assertIs(list_records.load(keeper, item.id).state, list_records.ItemState.WORKING)

    def test_feature_closeout_requires_directory_sync_but_accepts_a_commit_warning(self) -> None:
        case = self.review_fixture(changes=1, feature_project=True, use_git=True)
        key = 'page-owner/C1'
        self.propose_feature(key)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = case.fixture.review_list
        intent = change_review.PendingVerdictCleanup.for_row(case.root, listing, 'C1')
        with (patch.object(change_review, 'sync_folder', side_effect=OSError('The fixture directory sync failed.')) as sync,
              patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'recover_pending', wraps=change_page.recover_pending) as recover,
              patch.object(change_page, 'send_to_staff') as send):
            status, body = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, 'works'))
            self.assertEqual(status, 503, body)
            self.assertEqual(case.fixture.proposal(key)['status'], 'open')
            self.assertTrue(intent.intent.exists())
            send.assert_not_called()
            recover.assert_called_once_with(case.status, only=replace(intent, verdict='works', feature_review=key))
            self.assertEqual(sync.call_args_list, [call(listing.parent)] * 3)
        fields = cast(dict[str, object], json.loads(intent.intent.read_text()))
        self.assertNotIn('require_git_commit', fields)
        fields['require_git_commit'] = True
        _ = intent.intent.write_text(json.dumps(fields))
        with (patch.object(change_page, 'send_to_staff') as send,
              self.busy_review_repository(listing), redirect_stderr(StringIO()) as errors):
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            self.assertIn('written but not committed', errors.getvalue())
            send.assert_called_once()
            self.assertEqual(case.fixture.proposal(key)['status'], 'landed')
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            send.assert_called_once()
        self.assertTrue(intent.intent.exists())
        change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertFalse(intent.intent.exists())

    def test_review_alerts_once_when_a_durable_feature_closeout_is_permanently_blocked(self) -> None:
        case = self.review_fixture(changes=3, feature_project=True)
        def feature(command: str, title: str, *arguments: str) -> None:
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                result = feature_log.main([command, '--project', 'claude', '--kind', 'feature',
                    '--title', title, '--summary', title, '--behavior', 'Each group starts at 1',
                    '--see', 'Numbers start at 1', '--link', ({'Old moves': '2', 'First revision': '3', 'Second revision': '4'}[title])*40,
                    '--evidence', 'The page test passes', '--completed', '2026-11-01', *arguments])
            self.assertEqual((result, errors.getvalue()), (0, ''))
        feature('add', 'Old moves')
        feature('propose', 'First revision', '--review', 'page-owner/C1', '--old', 'Old moves')
        feature('propose', 'Second revision', '--review', 'page-owner/C2', '--old', 'Old moves')
        self.propose_feature('page-owner/C3')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        saved = [cache.save(case.card_body(cache.get(), key, 'works'), case.status)
                 for key in ('page-owner/C1', 'page-owner/C2', 'page-owner/C3')]
        first = saved[0].delivery
        assert isinstance(first, (change_page.MessageDelivery, change_page.NoMessageDelivery))
        _ = change_page.finish_verdict_cleanup(first, case.status)
        _ = feature_log.drop_review('page-owner/C3', 'The proposal was dropped.')
        alerts: list[tuple[staff.StaffId, str]] = []
        refused: list[tuple[staff.StaffId, str, str]] = []
        intent = change_review.PendingVerdictCleanup.for_row(case.root, case.fixture.review_list, 'C3')
        save_cleanup = change_review.PendingVerdictCleanup.save

        def send(owner: staff.StaffId, _sender: str, message: str, *, key: str = '', **_options: str) -> None:
            if 'feature log failed' in message:
                if 'already dropped' in message:
                    self.assertTrue(key)
                    if not refused:
                        refused.append((owner, message, key))
                        raise RuntimeError('The fixture refused the closeout alert.')
                    self.assertEqual((owner, message, key), refused[0])
                alerts.append((owner, message))

        def fail_cleanup_after_confirmation(cleanup: change_review.PendingVerdictCleanup) -> None:
            if cleanup.row == 'C3' and not cleanup.feature_review:
                raise OSError('The fixture could not clear the feature review.')
            save_cleanup(cleanup)

        with patch.object(change_page, 'send_to_staff', side_effect=send), redirect_stderr(StringIO()) as errors:
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            self.assertEqual(intent.load(intent.intent).feature_review, 'page-owner/C3')
            with patch.object(change_review.PendingVerdictCleanup, 'save', new=fail_cleanup_after_confirmation):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
            self.assertEqual(intent.load(intent.intent).feature_review, 'page-owner/C3')
            for _ in range(2):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertEqual(case.fixture.proposal('page-owner/C1')['status'], 'landed')
        self.assertEqual(case.fixture.proposal('page-owner/C2')['status'], 'open')
        self.assertEqual(case.fixture.proposal('page-owner/C3')['status'], 'dropped')
        self.assertEqual(len(refused), 1)
        self.assertEqual(errors.getvalue().count('The fixture refused the closeout alert.'), 1)
        self.assertEqual(errors.getvalue().count('The fixture could not clear the feature review.'), 1)
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])
        self.assertEqual(len(alerts), 2)
        assert isinstance(case.fixture.unit.parent, staff.ReportsTo)
        for reason in ('old note old moves is not live', 'already dropped'):
            matching = [(owner, message) for owner, message in alerts if reason in message]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0][0], case.fixture.unit.parent.id)
            self.assertIn(reason, matching[0][1])

    def test_review_recovery_logs_the_saved_wait_supersession(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        asked = cache.save(case.card_body(cache.get(), key, 'question', 'What changed?'), case.status).delivery
        assert isinstance(asked, change_page.MessageDelivery)
        question = case.status.slots(asked.page, 'C1').question
        assert isinstance(question, change_page.OpenQuestion)
        original = case.fixture.production
        event = 'Change review: works superseded the question before the answer arrived.'
        parent = case.fixture.unit.parent
        assert isinstance(parent, staff.ReportsTo)
        owner = staff.snapshot().by_id(parent.id)
        assert owner is not None
        listing = case.fixture.review_list
        # Recreate a saved verdict and its legacy cleanup record.
        saved_production = read_new_production(original, owner.name)
        cleanup = replace(change_review.PendingVerdictCleanup.for_row(case.root, listing, 'C1'),
                          verdict='works', superseded_wait=event,
                          wait_log=change_review.WaitSupersessionDestination(owner.id, saved_production))
        cleanup.save()
        saved = change_review.save_verdict(listing, 'C1', 'works', original, cleanup=cleanup, superseded=event)
        self.assertIsInstance(saved, change_review.VerdictSaved)
        moved_doc = case.fixture.temporary / 'destination.md'
        _ = moved_doc.write_text(original.read_text())
        destination = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), moved_doc),
                                     showrunner_log=staff.ShowrunnerLog(Path('destination.log')))
        with patch.object(change_page, 'log_wait_supersession', side_effect=OSError('The log is unavailable.')):
            _ = change_page.finish_saved_verdict(cleanup, case.status)
        self.assertTrue(cleanup.intent.exists())
        _ = staff.move(case.fixture.unit.id, staff.ReportsTo(destination.id))
        _ = staff.rename(owner.id, owner.name, showrunner_log=staff.ShowrunnerLog(Path('renamed.log')))
        with patch.object(change_page, 'send_to_staff'):
            for _ in range(2):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
        log_path = saved_production.log
        log = log_path.read_text() if log_path.exists() else ''
        self.assertEqual(log.count(event), 1)
        self.assertFalse((case.fixture.repo / 'destination.log').exists())
        self.assertFalse((case.fixture.repo / 'renamed.log').exists())

    def test_selected_change_returns_the_shared_handoff_refusal(self) -> None:
        case = self.review_fixture(changes=2)
        listing = case.fixture.review_list
        production = case.fixture.production
        token = 'stale-selection'
        folder = self.root / 'z12345'
        folder.mkdir()
        manifest: change_page.PageManifest = {"review_list": str(listing), "production": str(production),
                                              "rows": ["C1", "C2"], "token": token}
        _ = (folder / change_page.MANIFEST).write_text(json.dumps(manifest), encoding='utf-8')
        _ = change_review.record_verdict(listing, 'C1', 'works', date(2026, 11, 21), production)
        page = change_page.page_at(self.root, '/z12345/changes.html')
        _ = case.status.begin(page, 'C2', 'validation', 'Check the proof.')
        claim = case.status.path(page, 'C2')
        before = (listing.read_bytes(), claim.read_bytes(), case.fixture.messages[:])

        with patch.object(self.server, 'delivery_status', case.status):
            for row, reason in (('C1', 'this row already has a saved answer'), ('C2', change_page.WITH_SHOWRUNNER)):
                with self.subTest(row=row):
                    status, body = self.post('/z12345/changes.html', urlencode({
                        'row': row, 'token': token, 'outcome': 'validate', 'feedback': ''}))
                    self.assertEqual(status, 400, body)
                    self.assertIn(page_frame.action_failure('change-save-failure', reason).encode(), body)
        self.assertEqual((listing.read_bytes(), claim.read_bytes(), case.fixture.messages), before)

    def test_selected_change_replays_the_test_owner_delivery_result_after_a_lost_redirect(self) -> None:
        for reason in ("Delivery is pending.", "owner transfer is fenced", "owner is stopped", "incomplete owner proof"):
            with self.subTest(reason=reason):
                case = self.review_fixture(changes=1)
                member = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-4-owner",
                                        doc=staff.LiveDoc(local_machine(), case.fixture.production_copy("delivery")))
                unit = fixture_member("test_unit", name=f"{member.name}-unit", parent=member.id)
                listing = case.fixture.review_list
                _ = listing.write_text(listing.read_text().replace(case.fixture.unit.id, unit.id))
                folder = self.root / uuid4().hex[:6]
                folder.mkdir()
                manifest: change_page.PageManifest = {
                    "review_list": str(case.fixture.review_list), "production": str(case.fixture.production),
                    "rows": ["C1"], "token": "fixture",
                }
                _ = (folder / change_page.MANIFEST).write_text(json.dumps(manifest))
                path = f"/{folder.name}/changes.html"
                selected: list[staff.StaffId] = []

                def send(recipient: staff.StaffId, *_args: str, **_options: str) -> change_page.DeliveryOutcome:
                    selected.append(recipient)
                    if reason == "Delivery is pending.":
                        return change_page.DeliveryUnconfirmed(needs_staff_receipt=True)
                    raise change_page.FinalSendFailure(reason)

                def post_verdict() -> str:
                    with closing(HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)) as connection:
                        body = urlencode({"row": "C1", "token": "fixture", "outcome": "works", "feedback": ""})
                        connection.request("POST", path, body, {"Content-Type": "application/x-www-form-urlencoded"})
                        response = connection.getresponse()
                        self.assertEqual(response.status, 303, response.read())
                        location = response.getheader("Location")
                    assert location is not None
                    return location

                with (patch.object(self.server, "delivery_status", case.status),
                      patch.object(change_page, "send_to_staff", side_effect=send),
                      patch.object(change_page.DeliveryStatus, "send_pending_alerts")):
                    first_location = post_verdict()
                    first_recipients = selected.copy()
                    with patch.object(self.server, "delivery_status", change_page.DeliveryStatus(case.status.root)):
                        location = post_verdict()
                        self.assertEqual(location, first_location)
                        rendered = self.request(location)
                self.assertIn(member.id, selected)
                self.assertEqual(selected, first_recipients)
                self.assertEqual(rendered.status, 200, rendered.body)
                self.assertIn(reason.encode(), rendered.body)
                self.assertNotIn(b"generation", rendered.body)

    def test_review_refuses_a_verdict_while_a_change_is_validating(self) -> None:
        case = self.review_fixture(changes=1)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the change.'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        listing = case.fixture.review_list
        claim = change_routing.delivery_path(case.root, listing, 'C1')
        before = (listing.read_bytes(), claim.read_bytes(), dict(case.status.request_attempts))
        snapshot = cache.get()
        revision = review_page.record_revision(snapshot.records[key], snapshot.assets)
        request = case.body(key, 'works') + '&' + urlencode({'revision': revision})
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_review, 'prepared_replacement') as prepare):
            status, body = self.post(review_page.PAGE_PATH, request)
        prepare.assert_not_called()
        self.assertEqual(status, 400, body)
        self.assertIn(change_page.WITH_SHOWRUNNER.encode(), body)
        self.assertEqual((listing.read_bytes(), claim.read_bytes(), case.status.request_attempts), before)
        self.assertEqual(cache.get().records[key].state, review_items.ReviewState.VALIDATING)
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])

    def test_validating_ask_returns_the_saved_body_and_delivery_state(self) -> None:
        case = self.review_fixture(changes=1)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the change.'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        started, release = threading.Event(), threading.Event()

        def send(_delivery: change_page.MessageDelivery, _status: change_page.DeliveryStatus) -> None:
            started.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        request = case.card_body(cache.get(), key, 'question', 'Which check passed?')
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'deliver', side_effect=send)):
            try:
                code, body = self.post(review_page.PAGE_PATH, request, wait_for_delivery=False)
                self.assertEqual(code, 200, body)
                result = cast(dict[str, object], json.loads(body))
                self.assertIn('Which check passed?', cast(str, result['detail_html']))
                self.assertIs(result['words_saved'], True)
                self.assertIs(result['delivery_pending'], True)
                version_path = review_page.PAGE_PATH + '?' + urlencode({'version': '1', 'delivery': result['delivery']})
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                pending = cast(dict[str, object], json.loads(self.request(version_path).body))
                self.assertIs(pending['delivery_pending'], True)
            finally:
                release.set()
                self.assertTrue(self.review_posts.wait_until_none_run())
            settled = cast(dict[str, object], json.loads(self.request(version_path).body))
            self.assertIs(settled['delivery_pending'], False)

    def test_review_body_serves_the_validating_question_in_both_card_views(self) -> None:
        case = self.review_fixture(changes=1)
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the change.'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache):
            table = self.request(review_page.PAGE_PATH + '?' + urlencode({'body': key}))
            card = self.request(review_page.card_url(key))
            missing = self.request(review_page.card_url('missing/key'))
        self.assertEqual(table.status, 200)
        self.assertEqual(card.status, 200)
        self.assertIn(b'<template data-card-body><div class="list-panel review-panel change">', card.body)
        for body in (table.body, card.body):
            self.assertIn(b'<h3>How to check</h3>', body)
            heading_match = re.search(rb'<div class="review-action-group">(<span>.*?</span>)<div>', body)
            assert heading_match is not None
            heading = ElementTree.fromstring(heading_match[1])
            self.assertEqual(''.join(heading.itertext()), 'Sends to page-owner')
            name = heading.find('span')
            assert name is not None
            self.assertEqual((name.get('data-color-text'), name.get('style')), ('role.showrunner', 'color:#a379fd'))
            self.assertIn(b'value="question">Ask a question</button>', body)
            self.assertNotIn(b'value="works"', body)
            self.assertNotRegex(body, rb'<button\b[^>]*\sdata-later-toggle(?=[\s=>])')
        self.assertEqual(missing.status, 404)
        self.assertIn(b'role="alert"', missing.body)

    def test_review_recovery_isolates_unreadable_lists_and_releases_locks_before_cleanup(self) -> None:
        case = self.review_fixture(changes=3)
        listing = case.fixture.review_list
        unreadable = listing.with_name('change-review - unreadable.md')
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        recovered = change_page.DeliveryStatus(case.root)
        locks = (case.root/'.review-link-delivery.lock', listing.parent)
        events: list[str] = []
        read_text = Path.read_text

        def read(path: Path, *args: str, **kwargs: str) -> str:
            if path == unreadable:
                raise PermissionError('The unrelated Change list is unreadable.')
            return read_text(path, *args, **kwargs)

        def cleanup(path: Path, row: str) -> list[str]:
            self.assertEqual((path, row), (listing, 'C1'))
            for lock in locks:
                with self.subTest(lock=lock.name):
                    descriptor = os.open(lock, os.O_RDONLY)
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(descriptor)
            events.append('cleanup')
            return []

        def send(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            events.append('deliver')

        for row, condition in (('C1', 'locks'), ('C2', 'unreadable'), ('C3', 'intent alone')):
            with self.subTest(condition=condition):
                _ = cache.save(case.card_body(cache.get(), 'page-owner/'+row, 'works', 'The fixture passes.'), case.status)
                notice = StringIO()
                with patch.object(change_page, 'send_to_staff', side_effect=send), redirect_stderr(notice):
                    if condition == 'locks':
                        with patch.object(change_review, 'end_row_scratch', side_effect=cleanup):
                            change_page.recover_pending(recovered)
                        self.assertEqual(events, ['cleanup', 'deliver', 'deliver'])
                    else:
                        _ = unreadable.write_text('A fixture list.')
                        if condition == 'intent alone':
                            delivery = change_routing.delivery_path(case.root, listing, row)
                            delivery.unlink()
                            unreadable_reads = 0

                            def count_read(path: Path, *args: str, **kwargs: str) -> str:
                                nonlocal unreadable_reads
                                unreadable_reads += int(path == unreadable)
                                return read(path, *args, **kwargs)

                            with patch.object(Path, 'read_text', count_read), patch.object(
                                    change_review, 'end_row_scratch', return_value=[]) as clean:
                                change_page.recover_pending(recovered)
                            clean.assert_called_once_with(listing, row)
                            self.assertEqual(unreadable_reads, 0)
                        else:
                            with patch.object(Path, 'read_text', read), patch.object(
                                    change_review, 'end_row_scratch', return_value=[]) as clean:
                                change_page.recover_pending(recovered)
                            clean.assert_any_call(listing, row)
                            self.assertEqual(notice.getvalue().count('The unrelated Change list is unreadable.'), 1)
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])

    def test_review_restart_finishes_saved_verdict_cleanup_before_delivery(self) -> None:
        case = self.review_fixture(changes=1)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        key = 'page-owner/C1'
        events: list[str] = []

        def cleanup(path: Path, row: str) -> list[str]:
            self.assertEqual((path, row), (case.fixture.review_list, 'C1'))
            events.append('cleanup')
            return []

        def send(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            events.append('deliver')

        with patch.object(change_review, 'end_row_scratch', side_effect=cleanup):
            _ = cache.save(case.card_body(cache.get(), key, 'works', 'The fixture passes.'), case.status)
            self.assertEqual(events, [])
            self.assertNotIn(key, cache.get().records)
            self.assertEqual(len(list(case.root.glob('.review-link-scratch-*'))), 1)
            with patch.object(change_page, 'send_to_staff', side_effect=send):
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
                change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertEqual(events, ['cleanup', 'deliver', 'deliver'])
        self.assertEqual(list(case.root.glob('.review-link-scratch-*')), [])

    def test_review_skips_one_change_when_its_delivery_record_is_unreadable(self) -> None:
        case = self.review_fixture(changes=2)
        _ = write_config_fixture(conf.path('accounts'))
        key = 'page-owner/C1'
        _ = review_page.submit(case.root, case.body(key, 'question', 'What did you see?'), case.status)
        before = review_page.build_snapshot(case.root)
        self.assertEqual(before.records[key].state, review_items.ReviewState.WAITING)
        path = change_routing.delivery_path(case.root, case.fixture.review_list, 'C1')
        read_text = Path.read_text

        def read(source: Path, *args: str, **kwargs: str) -> str:
            if source == path:
                raise PermissionError('The fixture delivery record is unreadable.')
            return read_text(source, *args, **kwargs)

        with (patch.object(Path, 'read_text', read),
              patch.object(review_save_bug, '_send', return_value="sent to morty") as alert,
              self.assertLogs(review_items.__name__, level='WARNING') as log):
            snapshot = review_page.build_snapshot(case.root)
            repeated = review_page.build_snapshot(case.root)
            legacy_page = change_browser.render(change_page.ReviewBrowser('fixture'), case.status)
        # The Changes page names the unreadable record beside Retry.
        self.assertIn(html.escape(str(path)).encode() + b' (C1).', legacy_page)
        self.assertIn(b'data-retry-review-read>Retry', legacy_page)
        morty = the_list.producer_id(staff.snapshot(), 'morty')
        alert.assert_called_once()
        self.assertIn(review_save_bug.LOAD_TITLE, cast(str, alert.call_args.args[0]))
        self.assertNotIn('The fixture delivery record is unreadable.', cast(str, alert.call_args.args[0]))
        self.assertEqual(investigation.records(morty), [])
        self.assertEqual(the_list.records(morty), [])
        self.assertEqual(log.output, [
            f'WARNING:{review_items.__name__}:Review source: Could not load {path} (C1): '
            + 'The fixture delivery record is unreadable.',
        ])
        self.assertEqual(snapshot.records.keys(), before.records.keys() - {key})
        self.assertEqual(repeated.records.keys(), snapshot.records.keys())
        self.assertTrue(any('C1' in notice for notice in snapshot.notices), snapshot.notices)

    def test_review_snapshot_keeps_a_reply_to_a_question_without_an_id(self) -> None:
        case = self.review_fixture()
        key = case.question()
        path = case.question_path(key)
        lines = path.read_text().splitlines(keepends=True)
        index = next(index for index, line in enumerate(lines) if line.startswith('registration: '))
        fields = cast(update_registration.OutstandingItem, json.loads(lines[index].removeprefix('registration: ')))
        self.assertNotIn('review_id', fields)
        fields['followup'] = update_registration.PendingFollowup(text='Which layout works?', sent='2026-11-12T12:01')
        lines[index] = 'registration: '+json.dumps(fields)+'\n'
        _ = path.write_text(''.join(lines))
        self.assertFalse(case.question_sequence_path().exists())
        record, = update_registration.selected_question_records([path], (), None)
        identities = update_registration.QuestionStaff.for_record(staff.snapshot())
        native_write = update_registration.write_question_record
        project = review_items.question_item
        replied = False

        def reply() -> None:
            nonlocal replied
            if not replied:
                replied = True
                update_registration.reply_record(record, 'The compact layout works.', 'builder-unit', identities=identities)

        def write(before: update_registration.QuestionRecord) -> None:
            if before.path == path:
                reply()
            native_write(before)

        def project_question(before: update_registration.QuestionRecord, members: staff.StaffSnapshot,
                             *, unowned: bool = False, zone: ZoneInfo | None = None) -> review_items.ReviewItem:
            if before.path == path:
                reply()
            return project(before, members, unowned=unowned, zone=zone)

        with patch.object(update_registration, 'write_question_record', write), patch.object(
                review_items, 'question_item', project_question):
            snapshot = review_page.build_snapshot(case.root)
        self.assertIn(key, snapshot.records)
        self.assertTrue(replied)
        current, = update_registration.selected_question_records([path], (), None)
        self.assertNotIn('followup', current.item)
        self.assertEqual(current.item.get('followups'), [{'followup':'Which layout works?',
                                                        'reply':'The compact layout works.'}])
        self.assertEqual(current.item.get('review_id'), 'Q1')

    def test_review_stale_waiting_question_keeps_the_words_after_owner_reply(self) -> None:
        case = self.review_fixture()
        key = case.question()
        path = case.question_path(key)
        _ = review_page.submit(case.root, case.body(key, 'question', 'Which case passed?'), case.status)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        stale = case.card_body(cache.get(), key, 'answer', 'Use that case.')
        record, = update_registration.selected_question_records([path], (), None)
        update_registration.answer_followup(record.item, 'The second case.')
        update_registration.write_question_record(record)
        item = review_items.read_reply_target(case.root, key, staff.snapshot())
        source = self.source_without_log(item)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'):
            note = self.post_kept(review_page.PAGE_PATH, stale, 'Answer', 'Use that case.')
        self.assert_only_the_words_are_new(item, note, source, investigation.NoListDestination.ABSENT)

    def test_review_rejects_an_unavailable_assignee_before_saving(self) -> None:
        case = self.review_fixture()
        proposal, efficiency = case.decisions()
        worker = fixture_member('worker', name='worker', parent=case.fixture.unit.id)
        wrapped = fixture_member('showrunner', name='wrapped',
                                 doc=staff.WrappedDoc(local_machine(), case.fixture.temporary / 'wrapped.md'))
        orphan = fixture_member('unit', name='without-showrunner', parent=wrapped.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_page, 'send_to_staff') as send):
            for key in (proposal, efficiency):
                item = snapshot.records[key]
                path = review_items.source_path(item)
                before = path.read_bytes()
                request = case.card_body(snapshot, key, 'approve')
                for assignee in ('unknown', worker.id, wrapped.id):
                    with self.subTest(key=key, assignee=assignee):
                        status, reply = self.post(review_page.PAGE_PATH, request+'&'+urlencode({'assignee': assignee}))
                        self.assertEqual(status, 400, reply)
                        self.assertIn(b'Choose a current showrunner or unit director.', reply)
                if key == proposal:
                    status, reply = self.post(review_page.PAGE_PATH, request+'&'+urlencode({'assignee': orphan.id}))
                    self.assertEqual(status, 400, reply)
                    self.assertIn(b'The selected unit director has no current parent showrunner.', reply)
                self.assertEqual(path.read_bytes(), before)
                current = review_items.read_current(case.root, item, staff.snapshot())
                self.assertEqual(current.state, item.state)
                self.assertEqual(current.log, item.log)
            send.assert_not_called()

    def test_review_shows_a_refused_unit_approval_without_saving(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        path = Path(proposal.removeprefix('proposal/'))
        before = path.read_bytes()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        request = case.card_body(cache.get(), proposal, 'approve')+'&'+urlencode({'assignee': case.fixture.unit.id})
        row = path.stem
        page = change_page.ReviewPage(path, path.parent, (row,), '')
        reason = 'The issue changed before approval.'
        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(proposal_issue, 'write_issue', side_effect=proposal_issue.Refusal(reason)) as write,
              patch.object(change_page, 'send_to_staff') as send):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 400, reply)
            fields = cast(dict[str, str], json.loads(reply))
            self.assertEqual(fields.keys(), {'reason', 'failure_attempt'})
            self.assertEqual(fields['reason'], reason)
            self.assertTrue(re.fullmatch(r'[0-9a-f]{32}', fields['failure_attempt']))
            write.assert_called_once()
            send.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(case.status.path(page, row).exists())
        self.assertFalse(case.status.request_attempts)

    def test_review_unit_approval_uses_the_parent_after_a_transfer(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        path = Path(proposal.removeprefix('proposal/'))
        previous_parent = fixture_member('showrunner', name='former-parent')
        current_parent = fixture_member('showrunner', name='current-parent')
        unit = fixture_member('unit', name='implementation', parent=previous_parent.id)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        request = case.card_body(snapshot, proposal, 'approve')+'&'+urlencode({'assignee': unit.id})
        issue_lock = proposal_issue.issue_lock

        @contextmanager
        def transfer_under_lock(target: Path) -> Generator[None]:
            with issue_lock(target):
                if target == path:
                    previous = staff.snapshot()
                    _ = staff.move(unit.id, staff.ReportsTo(current_parent.id))
                    with staff.supplied_snapshot(previous):
                        yield
                else:
                    yield

        with (patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(proposal_issue, 'issue_lock', transfer_under_lock),
              patch.object(change_page, 'deliver')):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 200, reply)
        saved = review_items.read_current(case.root, snapshot.records[proposal], staff.snapshot())
        assert isinstance(saved.source, review_items.ProposalSource)
        self.assertEqual(saved.source.record.value('unit'), unit.id)
        self.assertEqual(saved.source.record.value('approved_in'), current_parent.id)

    def test_review_rejects_the_old_form_after_a_new_revision_is_published(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        previous = cache.get()
        request = case.card_body(previous, proposal, 'approve')
        _ = review_page.submit(case.root, case.body(proposal, 'question', 'What changed?'), case.status)
        fresh, _ = cache.publish_record(previous, proposal)
        self.assertEqual(fresh.records[proposal].state, review_items.ReviewState.WAITING)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                review_actions, 'decision_action', return_value=(change_page.NoMessageDelivery(), 'approved')) as action:
            note = self.post_kept(review_page.PAGE_PATH, request, 'Approve', '')
            action.assert_not_called()
            self.assertIn('changed', note.reason)

    def test_review_rejects_a_form_for_changed_text_in_the_same_state(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        previous = cache.get()
        request = case.card_body(previous, proposal, 'approve')
        path = Path(proposal.removeprefix('proposal/'))
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                review_actions, 'decision_action', return_value=(change_page.NoMessageDelivery(), 'approved')) as action:
            studio = studio_page.PAGE_PATH + '?' + urlencode({'report': proposal, 'view': 'linked-card'})
            first = self.request(studio)
            self.assertEqual(first.status, 200)
            _ = path.write_text(path.read_text().replace('Run fewer checks.', 'Run a different check.'))
            _ = self.post_kept(review_page.PAGE_PATH, request, 'Approve', '')
            action.assert_not_called()
            fresh = cache.get()
            self.assertEqual(fresh.records[proposal].state, previous.records[proposal].state)
            revision = review_page.record_revision(fresh.records[proposal], fresh.assets)
            self.assertNotIn(revision.encode(), first.body)
            card = self.request(studio)
            self.assertEqual(card.status, 200)
            self.assertIn(b'Run a different check.', card.body)
            self.assertIn(f'name="revision" value="{revision}"'.encode(), card.body)
            table_body = self.request(review_page.PAGE_PATH + '?' + urlencode({'body': proposal, 'version': fresh.version}))
            self.assertEqual(table_body.status, 303)
            self.assertEqual(table_body.headers.get('location'), studio_page.PAGE_PATH + '?' + urlencode({'report': proposal}))
            status, reply = self.post(review_page.PAGE_PATH, case.card_body(fresh, proposal, 'approve'))
            self.assertEqual(status, 200, reply)
            action.assert_called_once()

    def test_review_returns_success_and_delivers_if_the_saved_record_cannot_be_read(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        request = case.card_body(snapshot, proposal, 'approve')
        complete = threading.Event()
        read = review_items.read_current
        record = read(case.root, snapshot.records[proposal], snapshot.members)
        deliver = change_page.deliver
        messages: list[str] = []

        def send(_recipient: staff.StaffId, _sender: str, message: str, **_options: str) -> None:
            messages.append(message)

        def deliver_then_signal(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                                status: change_page.DeliveryStatus) -> None:
            deliver(message, status)
            complete.set()

        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(
                cache, 'invalidate', wraps=cache.invalidate) as invalidate, patch.object(
                change_page, 'send_to_staff', side_effect=send), patch.object(
                change_page, 'deliver', side_effect=deliver_then_signal), patch.object(
                review_items, 'read_current', side_effect=[record, record,
                    OSError('The saved record cannot be read.')]):
            status, reply = self.post(review_page.PAGE_PATH, request)
            self.assertEqual(status, 200, reply)
            self.assertTrue(complete.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(len(messages), 1)
            self.assertIn('Approve accepts the proposed ranking', messages[0])
            self.assertFalse(case.status.request_attempts)
            invalidate.assert_called()
            self.assertIs(cache.get(), snapshot)
        cache.start()
        cache.synchronize()
        self.assertNotEqual(cache.get().version, snapshot.version)
        self.assertNotIn(proposal, cache.get().records)

    def test_review_keeps_a_verdict_after_cleanup_or_message_failure(self) -> None:
        case = self.review_fixture(changes=2)
        shot = case.fixture.temporary/'review.png'
        _ = shot.write_bytes(b'fixture image')
        image = image_store.register_change(shot)
        _ = change_review.edit_row(case.fixture.review_list, 'C1', change_review.KeepRowText(),
                                  datetime(2026, 11, 1).date(), case.fixture.production, image=image)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                change_page, 'send_to_staff') as sent, patch.object(cache, 'invalidate', wraps=cache.invalidate) as invalidate:
            for finding, row, module, method in (
                    ('F033', 'C1', image_store, 'remove_change'),
                    ('F039', 'C2', change_page, 'review_message')):
                with self.subTest(finding=finding):
                    sent.reset_mock()
                    invalidate.reset_mock()
                    case.fixture.delivery_done.clear()
                    request = case.card_body(cache.get(), 'page-owner/'+row, 'works')
                    with patch.object(module, method, side_effect=PermissionError('The fixture step failed.')) as failed:
                        status, reply = self.post(review_page.PAGE_PATH, request)
                        self.assertEqual(status, 200, reply)
                        self.assertTrue(case.fixture.delivery_done.wait(TEST_HANG_GUARD_SECS))
                        failed.assert_called()
                    self.assertEqual(change_review.review_snapshot(case.fixture.review_list).reviewed[0]['#'], row)
                    sent.assert_called()
                    invalidate.assert_called()

    def test_review_retries_delivery_when_the_claim_fails_after_save(self) -> None:
        case = self.review_fixture()
        proposal, _ = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        deliver = change_page.deliver
        retried = threading.Event()
        first_claim = True

        def fail_first_claim(delivery: change_page.MessageDelivery | change_page.NoMessageDelivery,
                             status: change_page.DeliveryStatus) -> None:
            nonlocal first_claim
            if first_claim:
                first_claim = False
                with patch.object(status, 'locked', side_effect=PermissionError('The claim failed.')):
                    deliver(delivery, status)
            else:
                deliver(delivery, status)
                retried.set()

        with patch.object(self.server, 'review_cache', cache), patch.object(
                self.server, 'delivery_status', case.status), patch.object(
                change_page, 'deliver', side_effect=fail_first_claim), patch.object(
                change_page, 'send_to_staff') as sent:
            status, reply = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), proposal, 'approve'))
            self.assertEqual(status, 200, reply)
            self.assertTrue(retried.wait(TEST_HANG_GUARD_SECS))
            sent.assert_called_once()
            self.assertFalse(case.status.request_attempts)
            self.assertNotIn(proposal, cache.get().records)

    def test_review_keeps_the_words_when_proposal_rank_or_state_changes_or_the_asset_disappears(self) -> None:
        case = self.review_fixture()
        key, _ = case.decisions()
        path = Path(key.removeprefix('proposal/'))
        original = path.read_text()
        lock = proposal_issue.issue_lock
        read = proposal_issue.read_issue
        entered = threading.Event()

        @contextmanager
        def activate_before_lock(target: Path) -> Generator[None]:
            if target == path and not entered.is_set():
                entered.set()
                _ = target.write_text(original.replace('stage: backlog', 'stage: active')+'\n')
            with lock(target):
                yield

        def delete_before_asset_read(target: Path) -> str:
            if target == path:
                target.unlink(missing_ok=True)
            return read(target)

        with patch.object(self.server, 'delivery_status', case.status):
            for finding in ('F037', 'F040', 'F038'):
                with self.subTest(finding=finding):
                    _ = path.write_text(original)
                    cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
                    self.addCleanup(cache.close)
                    snapshot = cache.get()
                    owner = snapshot.records[key].owner
                    words = 'Keep the old rank.'
                    request = case.card_body(snapshot, key, 'decline', words)
                    if finding == 'F037':
                        _ = path.write_text(original.replace('stage: backlog', 'stage: backlog\nbacklog_risk: ★★★'))
                    with patch.object(self.server, 'review_cache', cache), patch.object(proposal_issue, 'issue_lock',
                        side_effect=activate_before_lock if finding == 'F040' else lock), patch.object(
                            proposal_issue, 'read_issue', side_effect=delete_before_asset_read if finding == 'F038' else read):
                        note = self.post_kept(review_page.PAGE_PATH, request, 'Decline', words)
                    # A deleted record names no owner, so the List producer gets the words.
                    self.assertEqual(note.producer, staff.list_keeper_id() if finding == 'F038' else owner)
                    if finding == 'F038':
                        self.assertFalse(path.exists())
                    else:
                        self.assertNotIn('style_answer:', path.read_text())
                    if finding == 'F040':
                        self.assertTrue(entered.is_set())
                        self.assertIn('stage: active', path.read_text())

    def test_review_rechecks_each_record_after_the_first_read(self) -> None:
        case = self.review_fixture(changes=1)
        question = case.question()
        report = case.legacy_investigation()
        change = 'page-owner/C1'
        investigation_key = f'investigation/{report.owner}/{report.id}'
        self.assert_stale_review_actions(case, (
            (change, 'works'), (change, 'question'), (change, 'validate'),
            (question, 'answer'), (investigation_key, 'read'), (question, 'later')))

        _, efficiency = case.decisions()
        config = Path(__file__).resolve().parents[2]/'config/nightly_review.conf'
        _ = shutil.copyfile(config, case.fixture.temporary/'config/nightly_review.conf')
        self.assert_stale_review_actions(case, ((efficiency, 'approve'), (efficiency, 'decline')))

    def test_review_accepts_later_on_an_open_question(self) -> None:
        case = self.review_fixture()
        key = case.question()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        self.assertEqual(snapshot.records[key].state, review_items.ReviewState.OPEN)
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'):
            status, reply = self.post(review_page.PAGE_PATH,
                case.card_body(snapshot, key, 'later')+'&later=2030-12-02T18%3A30')
            self.assertEqual(status, 200, reply)
            item = cache.get().records[key]
            self.assertEqual(item.state, review_items.ReviewState.OPEN)
            self.assertIsInstance(item.times.later, datetime)

            with self.subTest('Question log rollback'):
                path = review_items.source_path(item)
                prior_log = path.read_bytes()
                prior_deadline = review_later.path().read_bytes()
                note = 'Keep the previous deadline if this note rolls back.'
                sync = atomic_file.sync_folder
                failed = False

                def fail_question_sync(folder: Path) -> None:
                    nonlocal failed
                    if folder == path.parent and not failed:
                        self.assertIn(note, path.read_text(encoding='utf-8'))
                        failed = True
                        raise OSError('The Question directory sync failed.')
                    sync(folder)

                with patch.object(atomic_file, 'sync_folder', side_effect=fail_question_sync):
                    status, reply = self.post(review_page.PAGE_PATH,
                        case.card_body(cache.get(), key, 'later', note)+'&later=2030-12-03T18%3A30')
                self.assertTrue(failed)
                self.assertEqual(status, 503, reply)
                self.assertEqual(path.read_bytes(), prior_log)
                self.assertEqual(review_later.path().read_bytes(), prior_deadline)

    def test_review_shows_only_current_question_failures(self) -> None:
        case = self.review_fixture(changes=1)
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            report = case.investigation()
        investigation_key = f'investigation/{report.owner}/{report.id}'
        proposal, efficiency = case.decisions()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        for key in ('page-owner/C1', investigation_key, proposal, efficiency):
            with self.subTest(key=key):
                saved = cache.save(case.card_body(cache.get(), key, 'question', 'Which checks passed?'), case.status)
                assert isinstance(saved.delivery, change_page.MessageDelivery)
                with patch.object(change_page, 'send_to_staff', side_effect=ValueError('The fixture owner is offline.')):
                    change_page.deliver(saved.delivery, case.status)
                self.assertNotIn('question-delivery:'+key, cache.get().assets)
                cache.publish_delivery_result(key)
                current = cache.get()
                self.assertIn('Question not delivered.', current.assets['question-delivery:'+key])
                self.assertIn(b'data-question-delivery-failed', test_review_page.retained_body(current, key))
                if key == investigation_key:
                    question = case.status.slots(saved.delivery.page, saved.delivery.row).question
                    assert isinstance(question, change_page.OpenQuestion)
                    self.assertNotIn(investigation_key, {entry["key"] for entry in current.entries})
                    _ = investigation.answer(report.owner, report.id, 'The smoke checks passed.',
                                             question_id=question.question_id)
                    cache.publish_delivery_result(investigation_key)
                    final = cache.get()
                    self.assertNotIn('question-delivery:'+investigation_key, final.assets)
                    self.assertNotIn(investigation_key, {entry["key"] for entry in final.entries})
                    keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
                    assert keeper is not None
                    row, = the_list.records(keeper.id)
                    pairs = [(exchange.question, exchange.answer.text) for exchange in row.filed_exchanges
                             if isinstance(exchange.answer, list_exchange.ExchangeAnswer)]
                    self.assertCountEqual(pairs, [(report.question, report.answer),
                                                  ("Which checks passed?", "The smoke checks passed.")])
                elif key in (proposal, efficiency):
                    self.assertNotIn('question-delivery:'+investigation_key, current.assets)

    def test_review_keeps_an_action_on_a_deleted_investigation(self) -> None:
        case = self.review_fixture()
        report = case.investigation()
        key = f'investigation/{report.owner}/{report.id}'
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        words = 'Which check failed?'
        requests = (('Mark read', '', case.card_body(cache.get(), key, 'read')),
                    ('Ask question', words, case.card_body(cache.get(), key, 'question', words)))
        producer = record_store.list_keeper_row(conf.read('console'), staff.snapshot()).id
        (investigation.folder(report.owner)/(report.id+'.md')).unlink()
        with patch.object(self.server, 'review_cache', cache), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'):
            for label, words, request in requests:
                with self.subTest(label=label):
                    note = self.post_kept(review_page.PAGE_PATH, request, label, words)
                    self.assertEqual((note.reason, note.producer), ('This item is no longer on the list.', producer))
        self.assertNotIn(key, cache.get().records)

    def test_review_verdict_and_question_answer_read_only_the_selected_source(self) -> None:
        case = self.review_fixture(changes=2)
        question = case.question()
        other = case.question('A different question?')
        request, _ = review_page.submit(case.root, case.body('page-owner/C2', 'question', 'What did you see?'), case.status)
        assert isinstance(request, change_page.MessageDelivery)
        pending = case.status.slots(request.page, request.row).question
        assert isinstance(pending, change_page.OpenQuestion)
        _ = answer_as_owner('page-owner/C2', 'The check passed.', pending.question_id, case.status)
        path = case.question_path(other)
        _ = path.write_text(path.read_text().replace('registration: {', 'registration: {bad'))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        with patch.object(self.server, 'review_cache', cache), patch.object(self.server, 'delivery_status', case.status), patch.object(
                serve, 'tailscale_ip', return_value='127.0.0.1'), patch.object(change_page, 'deliver'), patch.object(
                change_browser, 'prepare', side_effect=AssertionError('A save scanned the Review stores.')), patch.object(
                review_items, 'read', side_effect=AssertionError('A save scanned the Review stores.')), patch.object(
                next_item, 'read_queue', side_effect=AssertionError('A save scanned another queue.')):
            for key, outcome in (('page-owner/C1', 'works'), (question, 'answer'), ('page-owner/C2', 'validate')):
                with self.subTest(key=key):
                    status, reply = self.post(review_page.PAGE_PATH, case.card_body(cache.get(), key, outcome, 'Use this result.'))
                    self.assertEqual(status, 200, reply)

    def test_other_text_files_are_readable_as_utf8(self) -> None:
        text = "a report with no standard text extension — café\n"
        _ = (self.root / "report.log").write_text(text, encoding="utf-8")
        reply = self.request("/report.log")
        self.assertEqual(reply.status, 200)
        self.assertTrue(reply.content_type.startswith("text/"), reply.content_type)
        self.assertIn("charset=utf-8", reply.content_type)
        self.assertEqual(reply.body.decode("utf-8"), text)

    def test_console_route_renders_current_navigation_at_one_fixed_address(self) -> None:
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "STAFF_FILE": str(self.root.parent / "staff.json")})))
        _ = self.enterContext(patch.object(memory_feed, "page_url", return_value="/builds/memory_live.html", create=True))
        _ = self.enterContext(patch.object(aws_page, "page_url", return_value="/aws/aws_prices.html"))
        status, headers, body = self.head("/console/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn("frame-src 'self'", headers["content-security-policy"])
        self.assertNotEqual(headers.get("x-frame-options"), "DENY")
        self.assertIn(b"<h1>Hana console</h1>", body)
        self.assertNotIn(b'data-page="review"', body)
        self.assertIn(b'href="?page=rebuilds" data-page="rebuilds"\ndata-url="/console/rebuilds.html"', body)
        self.assertTrue((self.root / change_page.CONSOLE_FOLDER / change_page.BROWSER_MANIFEST).is_file())
        for path in ("/console", "/console?page=questions"):
            with self.subTest(path=path):
                status, headers, _ = self.head(path)
                self.assertEqual((status, headers["location"]), (303, "/console/" + path[len("/console"):]))
        for path in ("/../console/", "/%2e%2e/console/", "/.review-link-console.html"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 404)

    def test_studio_picture_delete_uses_the_item_token_and_keeps_the_file(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        keeper = self.configure_list_keeper()
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root)
        picture = image_store.register_file(shot, directory, 'Layout')
        other = image_store.register_file(shot, directory, 'Unlinked picture')
        link = f'{images.PAGE_PATH}#image={picture["id"]}'
        item = the_list.add(keeper.id, 'Check the layout', owner=list_records.UnassignedOwner.NATE,
                            source='nate', changes={'evidence': link})
        request = uuid4().hex
        token = list_page.request_token(self.root, keeper.id, item.id, request)
        fields = {'keeper': keeper.id, 'id': item.id, 'request': request, 'token': token,
                  'action': 'delete-picture', 'words': picture['id'], 'until': ''}
        with patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'):
            status, body = self.post(studio_page.PAGE_PATH, urlencode({**fields, 'token': 'bad'}))
            self.assertEqual(status, 400, body)
            self.assertIn(b'the List token does not match this page', body)
            _ = self.post_kept(studio_page.PAGE_PATH, urlencode({**fields, 'words': other['id']}), 'Delete picture', '')
            item = list_records.load(keeper.id, item.id)
            self.assertEqual(item.evidence, link)
            self.assertFalse(image_store.is_removed(directory / other['id']))
            self.assertFalse(image_store.is_removed(directory / picture['id']))
            status, body = self.post(studio_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(status, 200, body)
            self.assertIn(b'"state": "saved"', body)
            self.assertTrue(image_store.is_removed(directory / picture['id']))
            self.assertNotIn(f'data-image="{picture["id"]}"'.encode(), self.request(images.PAGE_PATH).body)
            self.assertEqual(self.request(images.image_path(picture)).body, shot.read_bytes())
            saved = self.request(images.PAGE_PATH + '?' + urlencode({'image': picture['id']}))
            self.assertIn(f'id="image-{picture["id"]}"'.encode(), saved.body)
            self.assertIn(b'data-linked-picture>', saved.body)
        self.assertEqual(list_records.load(keeper.id, item.id), item)

    def test_studio_refresh_changes_the_detail_version_after_picture_removal(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        keeper = self.configure_list_keeper()
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        picture = image_store.register_file(shot, images.images_root(self.root), "Layout")
        link = f'{images.PAGE_PATH}#image={picture["id"]}'
        item = the_list.add(keeper.id, "Check the layout", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={"evidence": link})
        route = studio_page.PAGE_PATH
        detail_route = route + '?' + urlencode({"item": f"{keeper.id}/{item.id}", "detail": 1})
        def version(body: bytes) -> bytes:
            row = re.search(rb'<tbody data-list-item data-key="' + re.escape(f"{keeper.id}/{item.id}".encode())
                            + rb'"[^>]* data-detail-revision="([^"]+)"', body)
            assert row is not None, body[:500]
            return row[1]

        with patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'):
            before = self.request(route)
            self.assertEqual(before.status, 200)
            picture_row = f'data-list-picture="{picture["id"]}"'.encode()
            self.assertIn(picture_row, self.request(detail_route).body)
            images.delete(self.root, picture["id"])
            after = self.request(route, headers={"If-None-Match": before.headers["etag"]})
            self.assertEqual(after.status, 200)
            self.assertNotEqual(version(before.body), version(after.body))
            self.assertNotIn(picture_row, self.request(detail_route).body)
        self.assertEqual(list_records.load(keeper.id, item.id), item)

    def test_studio_picture_delete_holds_join_and_share_undo(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        keeper = self.configure_list_keeper()
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root)
        picture = image_store.register_file(shot, directory, "Layout")
        link = f'{images.PAGE_PATH}#image={picture["id"]}'
        item = the_list.add(keeper.id, "Check the layout", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={"evidence": link})
        route = studio_page.PAGE_PATH
        first_id, second_id = send_hold.new_hold_id(), send_hold.new_hold_id()

        def hold(hold_id: str) -> tuple[int, str, dict[str, object]]:
            request = uuid4().hex
            token = list_page.request_token(self.root, keeper.id, item.id, request)
            body = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                              "action": "delete-picture", "words": picture['id'], "until": ""}).encode()
            return self.held_http("POST", route, body, headers={send_hold.HOLD_HEADER: list_page.PICTURE_DELETE_HOLD,
                send_hold.REQUEST_HEADER: hold_id, "Content-Type": "application/x-www-form-urlencoded"})

        with patch.object(self.server, "verified_tailscale_address", self.server.bound_address):
            self.assertEqual(hold(first_id), (202, "held", {"hold": first_id, "seconds": 5}))
            status, marker, duplicate = hold(second_id)
            self.assertEqual((status, marker, duplicate["hold"]), (202, "held", first_id))
            self.assertEqual(self.hold_states(), ["pending"])
            page = self.request(route)
            self.assertEqual(page.status, 200)
            state = re.search(rb'<div data-list data-picture-deletes="([^"]+)"', page.body)
            assert state is not None
            deletes = cast(dict[str, send_hold.HeldFields], json.loads(html.unescape(state[1].decode())))
            self.assertEqual(deletes[picture["id"]]["hold"], first_id)
            self.assertGreater(deletes[picture["id"]]["seconds"], 0)
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{duplicate['hold']}/undo")[::2],
                             (200, {"outcome": "undone"}))
            self.assertNotIn(b'<div data-list data-picture-deletes=', self.request(route).body)
            self.assertEqual(self.hold_states(), ["undone"])
        self.assertFalse(image_store.is_removed(directory / picture['id']))

    def test_studio_picture_delete_uses_the_remove_undo_setting(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        keeper = self.configure_list_keeper()
        shot = self.root / "layout.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root)
        picture = image_store.register_file(shot, directory, "Layout")
        link = f'{images.PAGE_PATH}#image={picture["id"]}'
        item = the_list.add(keeper.id, "Check the layout", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={"evidence": link})
        request = uuid4().hex
        token = list_page.request_token(self.root, keeper.id, item.id, request)
        body = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                          "action": "delete-picture", "words": picture['id'], "until": ""}).encode()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nundo_seconds.remove=7\n")
        with patch.object(self.server, "verified_tailscale_address", self.server.bound_address):
            status, marker, held = self.held_http("POST", studio_page.PAGE_PATH, body, headers={
                send_hold.HOLD_HEADER: list_page.PICTURE_DELETE_HOLD,
                "Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual((status, marker, held.get("seconds")), (202, "held", 7), held)
            self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{held['hold']}/undo")[::2],
                             (200, {"outcome": "undone"}))
        self.assertFalse(image_store.is_removed(directory / picture['id']))

    def test_studio_held_picture_delete_uses_a_joined_items_link(self) -> None:
        picture, first, second = self.joined_picture_delete_forms()
        status, _, original = self.post_picture_delete_hold(first)
        self.assertEqual(status, 202, original)
        status, _, joined = self.post_picture_delete_hold(second)
        self.assertEqual((status, joined.get("hold")), (202, original["hold"]))
        self.assertEqual(self.hold_states(), ["pending"])
        _ = the_list.refresh_evidence(staff.StaffId(first["keeper"]), first["id"], "No picture.")
        route = studio_page.PAGE_PATH
        _ = self.post_kept(route, urlencode(first), "Delete picture", "")
        supplied_source = {**first, list_page.PICTURE_DELETE_SOURCE: f'{second["keeper"]}/{second["id"]}'}
        status, _ = self.post(route, urlencode(supplied_source))
        self.assertEqual(status, 400)
        self.assertFalse(image_store.is_removed(picture))
        held = f"{send_hold.HOLD_PATH}/{original['hold']}"
        self.assertEqual(self.held_http("POST", held + "/send")[0], 200)
        status, _, result = self.held_result(held)
        self.assertEqual(status, 200, result)
        self.assertEqual(result.get("state"), "saved")
        self.assertTrue(image_store.is_removed(picture))

    def test_studio_picture_delete_during_the_undo_write_of_the_same_delete_still_applies(self) -> None:
        picture, first, second = self.joined_picture_delete_forms()
        status, _, original = self.post_picture_delete_hold(first)
        self.assertEqual(status, 202, original)
        status, _, later = self.press_during_undo_write(
            str(original["hold"]), lambda: self.post_picture_delete_hold(second))
        self.assertEqual(status, 202, later)
        held = f"{send_hold.HOLD_PATH}/{later['hold']}"
        self.assertEqual(self.held_http("POST", held + "/send")[0], 200)
        status, _, result = self.held_result(held)
        self.assertEqual(status, 200, result)
        self.assertTrue(image_store.is_removed(picture))

    def test_studio_held_picture_delete_skips_an_unreadable_source(self) -> None:
        picture, first, second = self.joined_picture_delete_forms()
        status, _, original = self.post_picture_delete_hold(first)
        self.assertEqual(status, 202, original)
        status, _, joined = self.post_picture_delete_hold(second)
        self.assertEqual((status, joined.get("hold")), (202, original["hold"]))

        load = list_records.load

        def load_source(keeper: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> list_records.ListItem:
            if (keeper, identity) == (first["keeper"], first["id"]):
                raise PermissionError("The first item cannot be read.")
            return load(keeper, identity, sources=sources)

        held = f"{send_hold.HOLD_PATH}/{original['hold']}"
        with patch.object(list_records, "load", side_effect=load_source):
            self.assertEqual(self.held_http("POST", held + "/send")[0], 200)
            status, _, result = self.held_result(held)
        self.assertEqual(status, 200, result)
        self.assertEqual(result.get("state"), "saved")
        self.assertTrue(image_store.is_removed(picture))

    def test_studio_picture_delete_confirms_a_join_when_folder_sync_fails(self) -> None:
        picture, first, second = self.joined_picture_delete_forms()
        status, _, original = self.post_picture_delete_hold(first)
        self.assertEqual(status, 202, original)
        with patch.object(atomic_file, "sync_folder", side_effect=OSError("The hold folder sync failed.")) as sync:
            status, marker, joined = self.post_picture_delete_hold(second)
        sync.assert_called_once_with(self.root / send_hold.HOLD_FOLDER)
        self.assertEqual((status, marker, joined.get("hold")), (202, "held", original["hold"]), joined)

        _ = the_list.refresh_evidence(staff.StaffId(first["keeper"]), first["id"], "No picture.")
        held = f"{send_hold.HOLD_PATH}/{original['hold']}"
        self.assertEqual(self.held_http("POST", held + "/send")[0], 200)
        status, _, result = self.held_result(held)
        self.assertEqual(status, 200, result)
        self.assertEqual(result.get("state"), "saved")
        self.assertTrue(image_store.is_removed(picture))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Needs me browser test.")
    def test_needs_me_rows_and_count_follow_the_snapshot(self) -> None:
        snapshot = for_you.ForYouSnapshot((self.for_you_fixture_row(),), ())
        with (patch.object(for_you, "read_for_console", return_value=snapshot) as read,
              patch.object(console, "for_you_payload", return_value={"available": True, "count": 1}) as payload):
            evaluate = self.open_for_you_browser()
            evaluate(r"""
(async()=>{
 await until(()=>stops().querySelector('[data-copy-code]'));
 check(!stops().hidden,'The Studio shows the open row.');
 await until(()=>badgeCount()==='1');
})();
""")
            read.return_value = for_you.ForYouSnapshot((), ())
            payload.return_value = {"available": True, "count": 0}
            evaluate(r"""
(async()=>{
 actionFrame.contentWindow.dispatchEvent(new Event('focus'));
 await until(()=>!stops().querySelector('[data-copy-code]'));
 check(stops().hidden,'An empty snapshot hides the group.');
 await until(()=>badge.hidden);
})();
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Needs me browser test.")
    def test_needs_me_retry_recovers_the_first_failed_read(self) -> None:
        with patch.object(for_you, "read_for_console", side_effect=OSError("Fixture read failed.")) as read:
            evaluate = self.open_for_you_browser()
            evaluate(r"""
(async()=>{
 await until(()=>!stops().querySelector('[data-for-you-unavailable]').hidden);
 check(stops().querySelector('[data-for-you-retry]')?.textContent==='Retry','The failed read offers Retry.');
 check(!stops().querySelector('[data-copy-code]'),'The failed read shows no row.');
})();
""")
            read.side_effect = None
            read.return_value = for_you.ForYouSnapshot((self.for_you_fixture_row(),), ())
            evaluate(r"""
(async()=>{
 stops().querySelector('[data-for-you-retry]').click();
 await until(()=>stops().querySelector('[data-copy-code]'));
 check(stops().querySelector('[data-for-you-unavailable]').hidden,'Retry recovers the rows.');
})();
""")
            read.side_effect = OSError("Fixture read failed again.")
            evaluate(r"""
(async()=>{
 actionFrame.contentWindow.dispatchEvent(new Event('focus'));
 await until(()=>!stops().querySelector('[data-for-you-unavailable]').hidden);
 stops().querySelector('[data-for-you-retry]').click();
 check(stops().querySelector('[data-for-you-unavailable]').hidden,'Retry hides the failure at the press.');
 await until(()=>!stops().querySelector('[data-for-you-unavailable]').hidden);
 check(stops().querySelector('[data-copy-code]'),'A failed read keeps the last rows.');
})();
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Needs me browser test.")
    def test_needs_me_refresh_keeps_only_rows_from_the_unreadable_store(self) -> None:
        keeper, _, item, _, body = self.go_fixture()
        members = staff.snapshot()
        with (patch.object(staff, "snapshot", side_effect=[staff.StaffUnreadable("Single staff failure."), members]),
              redirect_stderr(StringIO()) as log):
            failed = self.request(for_you_page.PAGE_PATH)
        self.assertEqual(failed.status, 200)
        self.assertIn(b'data-keep-rows="list-go"', failed.body)
        # The page names the source with one plain reason. The server log keeps the full reason.
        self.assertIn(b"staff: At least one record could not be read.", failed.body)
        self.assertNotIn(b"Single staff failure.", failed.body)
        self.assertIn("For you staff: Single staff failure.", log.getvalue())
        revision = "b" * 40
        need.add_need("mac", revision, "Apply settings.", "release")
        store = ActionStore()
        action = store.add(title="Restore access", command="github-warmup", machine="mac", cwd="/fixture",
                           requested_by="release", reason="Access expired.", waits="Release", concerns="console",
                           dedupe_key="access")
        evaluate = self.open_for_you_browser()

        def refresh(source: str, *titles: str, initial: bool = False) -> None:
            evaluate(r"""
(async()=>{
 const [source,titles,initial]=EXPECTED;
 if(!initial) actionFrame.contentWindow.dispatchEvent(new Event('focus'));
 const notice=()=>stops().querySelector('[data-for-you-sources]').textContent;
 const shown=()=>[...stops().querySelectorAll('article:not([hidden]) h2')].map(node=>node.textContent).sort();
 await until(()=>(source ? notice().includes(source) : !notice()) &&
  JSON.stringify(shown())===JSON.stringify(titles.sort()),14000).catch(()=>{
   throw Error(JSON.stringify({source,titles,shown:shown(),notice:notice()}));
  });
 check(stops().querySelector('[data-stops-count]').textContent===String(titles.length),'The group counts the visible rows.');
 check(page().querySelector('#filter-show-needs-me').dataset.filterCount===String(titles.length),
  'The filter counts the visible rows.');
})();
""".replace("EXPECTED", json.dumps([source, titles, initial])))

        go = "Merge needsme to main."
        refresh("", go, "Rebuild mac", action.title, initial=True)
        with patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Fixture staff failure.")):
            _ = store.mark_done(action.key, evidence="Access works.")
            refresh("staff", go, "Rebuild mac")
        _ = list_page.save_go_no(self.root, body)
        record = list_records.folder(keeper.id) / f"{item.id}.md"
        saved = record.read_bytes()
        _ = record.write_bytes(b"unreadable record")
        refresh("List: At least one record could not be read.", go, "Rebuild mac")
        # The restored record has no current index row. The page reads the full record, so the closed Go leaves.
        _ = record.write_bytes(saved)
        refresh("", "Rebuild mac")
        with patch.object(need, "read_needs", side_effect=OSError("Fixture requests failure.")):
            refresh("rebuild needs", "Rebuild mac")
        pending = store.add(title="Check permissions", command="yes", machine="mac", cwd="/fixture",
                            requested_by="release", reason="Check access.", waits="Release", concerns="console",
                            dedupe_key="permissions")
        refresh("", "Rebuild mac", pending.title)
        (need.needs_folder() / f"mac-{revision}.json").unlink()
        need.add_need("natedev", revision, "Apply settings.", "release")
        is_file = Path.is_file

        def read_file(path: Path) -> bool:
            if path.parent == store.folder / "cleared-rebuilds":
                raise PermissionError("Cannot read the receipt.")
            return is_file(path)

        with (patch.object(ActionStore, "list", side_effect=OSError("Fixture action failure.")),
              patch.object(Path, "is_file", read_file)):
            _ = store.mark_done(pending.key, evidence="Permissions work.")
            refresh("rebuild clear receipt: At least one record could not be read.", "Rebuild natedev", pending.title)
        refresh("", "Rebuild natedev")
        (need.needs_folder() / f"natedev-{revision}.json").unlink()
        refresh("")

    def test_for_you_page_shows_readable_cards_when_one_record_is_bad(self) -> None:
        store = ActionStore()
        action = store.add(title="Restore GitHub access", command="github-warmup", machine="natedev",
                           cwd="/fixture", requested_by="fixture", reason="The login needs your browser.",
                           waits="The release check", concerns="admin-console", dedupe_key="github-access")
        need.add_need("natedev", "a" * 40, "Apply the settings.", "devtools", "release")
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for folder, source in ((store.folder, b"action bad.json"), (need.needs_folder(), b"rebuild needs")):
                with self.subTest(folder=folder.name):
                    damaged = folder / "bad.json"
                    _ = damaged.write_text("{", encoding="utf-8")
                    try:
                        reply = self.request(for_you_page.PAGE_PATH)
                    finally:
                        damaged.unlink()
                    self.assertEqual(reply.status, 200)
                    self.assertTrue(f'data-action="{action.key}"'.encode() in reply.body,
                                    "The page hides a readable action.")
                    self.assertIn(b'data-action="rebuild/natedev"', reply.body)
                    self.assertIn(b'data-count="2"', reply.body)
                    self.assertIn(b'<p data-for-you-partial>At least one record could not be read.', reply.body)
                    self.assertIn(b"Unavailable sources", reply.body)
                    self.assertIn(source, reply.body)
            for name in ("first.json", "second.json"):
                _ = (need.needs_folder() / name).write_text("{", encoding="utf-8")
            with redirect_stderr(StringIO()) as log:
                notice = self.request(for_you_page.PAGE_PATH).body
            # The page names the source once. The server log names each damaged request.
            self.assertEqual(notice.count(b"\nrebuild needs: At least one record could not be read."), 1)
            for name in ("first.json", "second.json"):
                self.assertEqual(log.getvalue().count(f"\nFor you rebuild needs: Rebuild request {name}:"), 1)
                (need.needs_folder() / name).unlink()
            _ = (store.folder / "bad.json").write_text("{", encoding="utf-8")
            with patch.object(need, "read_needs", side_effect=OSError("Fixture store read failed.")):
                failed_store = self.request(for_you_page.PAGE_PATH)
            self.assertNotIn(b'data-count=', failed_store.body)
            self.assertNotIn(b'data-action="rebuild/natedev"', failed_store.body)
            self.assertIn(b"rebuild needs", failed_store.body)

    def test_for_you_hides_a_saved_rebuild_when_the_request_store_fails(self) -> None:
        revision = "a" * 40
        need.add_need("natedev", revision, "Apply the settings.", "devtools", "release")
        source = need.needs_folder() / f"natedev-{revision}.json"
        completed = need.needs_folder() / "done"
        completed.mkdir()
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            first = self.request("/console/for-you.html")
            self.assertIn(b'data-action="rebuild/natedev"', first.body)
            _ = source.rename(completed / source.name)
            with patch.object(need, "read_needs", side_effect=OSError("Fixture store read failed.")):
                failed = self.request("/console/for-you.html")
            self.assertNotIn(b"data-count=", failed.body)
            self.assertNotIn(b'data-action="rebuild/natedev"', failed.body)
            recovered = self.request("/console/for-you.html")
            self.assertIn(b'data-count="0"', recovered.body)
            self.assertNotIn(b'data-action="rebuild/natedev"', recovered.body)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_needs_me_refresh_keeps_selection_and_copy_feedback_on_an_unchanged_row(self) -> None:
        first = self.for_you_fixture_row()
        second = self.for_you_fixture_row("action/second")
        with patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((first, second), ())) as read:
            evaluate = self.open_for_you_browser()
            evaluate(r"""
(async()=>{
 const doc=page();
 await until(()=>stops().querySelector('article'));
 window.original=stops().querySelector('article');
 window.copy=original.querySelector('[data-copy-code]');
 Object.defineProperty(doc.defaultView.navigator,'clipboard',{value:{writeText:async()=>{}}});
 copy.click();
 await until(()=>!copy.querySelector('[data-copied-icon]').hidden);
 doc.getSelection().selectAllChildren(original.querySelector('code'));
})();
""")
            read.return_value = for_you.ForYouSnapshot((first, replace(second, reason="Updated reason.")), ())
            evaluate(r"""
(async()=>{
 actionFrame.contentWindow.dispatchEvent(new Event('focus'));
 await until(()=>page().querySelector('[data-action="action/second"]').textContent.includes('Updated reason.'));
 check(stops().querySelector('article')===original,'Refresh keeps the unchanged row.');
 check(!copy.querySelector('[data-copied-icon]').hidden,'The Copy confirmation survives the refresh.');
 check(page().getSelection().toString()==='github-warmup','The command selection survives the refresh.');
})();
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Needs me browser test.")
    def test_needs_me_rows_and_count_follow_the_open_actions(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "page_refresh_seconds=5\n")
        _ = write_config_fixture(conf.path("statusline"), "rebuild.cwd.natedev=/etc/nixos\n")
        store = ActionStore()

        def add_action(title: str) -> str:
            return store.add(title=title, command="github-warmup", machine="mac", cwd="/Users/natepiano",
                             requested_by="release", reason="GitHub access expired on the Mac. The release is waiting.",
                             waits="The release", concerns="devtools", dedupe_key=title).key

        _ = store.mark_done(add_action("Completed action"), evidence="The fixture completed it.")
        _ = store.withdraw(add_action("Withdrawn action"), requested_by="release", reason="The fixture withdrew it.")
        revision = "a" * 40
        paths = {"natedev": "/nix/store/fixture-natedev", "mac": "/nix/store/fixture-mac"}
        expected = rebuild_row.ExpectedSystems(revision, (), paths["natedev"], paths["mac"])
        comparison = rebuild_row.RebuildAnswer(
            (), False, expected, probes=rebuild_row.RunningSystemProbes(True, True), running_paths=paths,
            evaluated_system_paths={machine: rebuild_row.EvaluatedSystemPath(path, 1.0, revision)
                                    for machine, path in paths.items()})
        with patch.object(rebuild_row, "read_comparison_cache", return_value=comparison):
            evaluate = self.open_for_you_browser()
            evaluate(r"""
(async()=>{
 await until(()=>stops().querySelector('[data-for-you-cards]').dataset.count==='0');
 check(stops().hidden && badge.hidden,'Zero actions give no group and no count.');
 check(!document.querySelector('[data-page=review]'),'The navigation has no Review entry.');
})();
""")
            action = add_action("Restore GitHub access")
            need.add_need("natedev", revision, "The new backup settings are ready to apply.", "devtools", "release")
            evaluate(r"""
(async()=>{
 await until(()=>stops().querySelectorAll('article:not([hidden])').length===2, 14000);
 await until(()=>badgeCount()==='2', 14000);
 const cards=stops().querySelector('[data-for-you-cards]');
 check(!cards.textContent.includes('Completed action') && !cards.textContent.includes('Withdrawn action'),
       'Completed and withdrawn actions are absent.');
 const [access,rebuild]=cards.querySelectorAll('article');
 check(access.querySelector('h2').textContent==='Restore GitHub access' &&
       access.textContent.includes('The release is waiting.') && access.textContent.includes('Run on the Mac'),
       'The action shows the cause and the machine.');
 check(rebuild.querySelector('h2').textContent==='Rebuild natedev' &&
       rebuild.textContent.includes('Run on natedev in /etc/nixos.'),'The rebuild shows the working directory.');
 check(rebuild.textContent.includes('The new backup settings are ready to apply.'),'The rebuild shows its reason.');
 const clipboard={writeText:text=>{window.copied=text;return Promise.resolve();}};
 Object.defineProperty(actionFrame.contentWindow.navigator,'clipboard',{value:clipboard});
 access.querySelector('[data-copy-code]').click();
 check(copied==='github-warmup' && badgeCount()==='2','Copy keeps the open action.');
 const details=rebuild.querySelector('.stop-main a');
 check(details?.textContent==='Rebuild details' && details.getAttribute('href')==='/console/?page=rebuilds' &&
       details.target==='_top' && !access.querySelector('a[href="/console/?page=rebuilds"]'),
       'Only the rebuild links to Rebuild details.');
 rebuild.querySelector('[data-copy-code]').focus();
})();
""")
            browser = shared_chrome(self)
            for event in ("rawKeyDown", "keyUp"):
                _ = browser.command("Input.dispatchKeyEvent", {"type": event, "key": "Tab", "code": "Tab", "modifiers": 8,
                                                               "windowsVirtualKeyCode": 9}, browser.session)
            evaluate(r"""
(async()=>{
 const original=page(), rebuild=stops().querySelector('[data-action="rebuild/natedev"]');
 const details=rebuild.querySelector('.stop-main a');
 check(original.activeElement===details,'Shift and Tab move from Copy to Rebuild details.');
 details.click();
 const frame=document.querySelector('iframe[data-console-page=rebuilds]');
 await until(()=>frame?.contentDocument?.location.pathname==='/console/rebuilds.html' &&
                 frame.contentDocument.readyState==='complete');
 check(new URL(location.href).searchParams.get('page')==='rebuilds' && !frame.hidden &&
       actionFrame.hidden && !frame.contentDocument.querySelector('#console-shell'),
       'The console selects Rebuilds without a nested console.');
 entry.click();
 check(!actionFrame.hidden && page()===original && rebuild.isConnected && !rebuild.hidden,
       'The Studio keeps the original rebuild row.');
})();
""")
            (need.needs_folder() / f"natedev-{revision}.json").unlink()
            evaluate(r"""
(async()=>{
 await until(()=>stops().querySelectorAll('article').length===1 && badgeCount()==='1', 14000);
 check(stops().textContent.includes('Restore GitHub access'),'The finished rebuild leaves the group.');
})();
""")
            _ = store.mark_done(action, evidence="GitHub access works.")
            evaluate(r"""
(async()=>{
 await until(()=>stops().hidden && badge.hidden, 14000);
 check(!stops().querySelector('article'),'The last completion clears the group.');
})();
""")

    def test_for_you_uses_the_review_target_for_an_aliased_list(self) -> None:
        _ = change_page.console_folder(self.root)
        keeper = self.configure_list_keeper()
        _ = the_list.add(keeper.id, "Check the action link", owner=list_records.UnassignedOwner.NATE, source="nate",
                         number=2403, changes={})
        main = fixture_member("producer", name="main-list")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={main.id}\n")
        alias = staff.StaffId("000-list-alias")
        alias_folder = list_records.folder(alias)
        alias_folder.parent.mkdir(parents=True)
        alias_folder.symlink_to(list_records.folder(keeper.id), target_is_directory=True)
        _ = ActionStore().add(title="Confirm the requester layout", machine="natedev", command="yes",
                              cwd="/fixture/admin-console", requested_by=keeper.id, reason="Check the link.",
                              waits="For you card update", concerns="Review", dedupe_key="requester-layout",
                              item=ActionListItem(2403))
        target = review_page.build_snapshot(self.root).item_targets.items[2403]
        self.assertEqual(target.keeper, alias)
        fragment = page_frame.list_item_fragment(target.keeper, target.number, only_item=True)
        self.assertIn(fragment.replace("&", "&amp;").encode(), for_you_page.render())

    def test_main_list_alias_wins_over_the_same_number_in_a_legacy_folder(self) -> None:
        _ = change_page.console_folder(self.root)
        main = self.configure_list_keeper()
        item = the_list.add(main.id, "Main List item", owner=list_records.UnassignedOwner.NATE, source="nate",
                            number=2403, changes={})
        alias = staff.StaffId("000-list-alias")
        alias_folder = list_records.folder(alias)
        alias_folder.parent.mkdir(parents=True)
        alias_folder.symlink_to(list_records.folder(main.id), target_is_directory=True)
        legacy_folder = list_records.folder(staff.StaffId("legacy-list"))
        legacy_folder.mkdir(parents=True)
        filename = f"{item.id}.md"
        saved = (alias_folder / filename).read_text()
        _ = (legacy_folder / filename).write_text(saved.replace(item.title, "Legacy List item"))
        scanned = the_list.display_list_records(include_closed=True)
        self.assertEqual([row.keeper for row in scanned], [alias, "legacy-list"])
        _ = ActionStore().add(title="Confirm the requester layout", machine="natedev", command="yes",
                              cwd="/fixture/admin-console", requested_by=main.id, reason="Check the link.",
                              waits="For you card update", concerns="Review", dedupe_key="requester-layout",
                              item=ActionListItem(2403))
        target = review_page.build_snapshot(self.root).item_targets.target(item.number)
        assert target is not None, "The main List item must have a link."
        self.assertEqual((target.keeper, target.title), (alias, item.title))
        fragment = page_frame.list_item_fragment(alias, item.number, only_item=True)
        self.assertIn(fragment.replace("&", "&amp;").encode(), for_you_page.render())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for dialog behavior")
    def test_needs_me_rows_show_requester_roles_and_open_the_item(self) -> None:
        _ = change_page.console_folder(self.root)
        producer = self.configure_list_keeper()
        showrunner = fixture_member("showrunner", name="sdlc")
        unit = fixture_member("unit", name="admin-console", parent=showrunner.id)
        _ = write_config_fixture(conf.path("producer_map"), f"{showrunner.id}={producer.id}\n")
        _ = write_config_fixture(conf.path("statusline"),
                                 "role.unit-director=#ffaf02\nrole.showrunner=#a379fd\nrole.producer=#7ed341\n")
        _ = the_list.add(producer.id, "For you card names the requester", owner=unit.id, source="nate",
                         number=2403, changes={})
        _ = the_list.add(producer.id, "Another List item", owner=unit.id, source="nate", changes={})
        store = ActionStore()
        roles = (
            ("Unit", unit.name, "rgb(255, 175, 2)"),
            ("Showrunner", showrunner.name, "rgb(163, 121, 253)"),
            ("Producer", producer.name, "rgb(126, 211, 65)"),
        )
        expected: list[tuple[str, tuple[tuple[str, str, str], ...], bool]] = []
        for index, requester in enumerate((unit, showrunner, producer)):
            for linked in (True, False):
                action = store.add(title="Confirm the requester layout", machine="natedev",
                                   command="yes", tab="admin-console", cwd="/fixture/admin-console",
                                   requested_by=requester.id, reason="Check the requester line before implementation.",
                                   waits="For you card update", concerns="Review", dedupe_key=f"requester-{linked}",
                                   item=ActionListItem(2403) if linked else NoActionListItem.ABSENT)
                expected.append((action.key, roles[index:], linked))

        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        browser = MarionetteFirefox(self.root.parent)
        self.addCleanup(browser.close)
        url = f"http://127.0.0.1:{self.port}{page_frame.STUDIO_PAGE_PATH}#show=needs-me"
        with browser.single_origin_page(url, 1440, 900, dark=True, reduced_motion=True):
            browser.wait_for_load(url)
            answer = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {
                "args": [expected], "script": """
const [expected,done]=arguments;
const check=(ok,message)=>{if(!ok) throw new Error(message);};
const until=async(test,message)=>{
 const end=performance.now()+10000;
 while(!test()){
  check(performance.now()<end,message);
  await new Promise(resolve=>requestAnimationFrame(resolve));
 }
};
(async()=>{
 const findRow=key=>document.querySelector('[data-stops-now] [data-action="'+CSS.escape(key)+'"]');
 await until(()=>expected.every(([key])=>findRow(key)),'The Studio lacks an action row.');
 for(const [key,roles,linked] of expected){
  const row=findRow(key),chain=row.querySelector('.stop-chain');
  const words=roles.map(([label,name])=>label+' '+name);
  if(!linked) check(row.querySelector('.stop-number').innerText==='No List item','Missing Item text: '+key);
  check(chain.textContent===words.join(' · '),'The row has an incorrect sender chain: '+chain.textContent);
  const names=[...chain.querySelectorAll('.staff-name')];
  check(names.length===roles.length && roles.every(([,name,color],i)=>
   names[i].textContent===name && getComputedStyle(names[i]).color===color),
   'The row has incorrect staff names or colors: '+key);
  const owner=row.querySelector('.stop-owner .staff-name');
  check(owner.textContent===roles[0][1] && getComputedStyle(owner).color===roles[0][2] &&
   names.at(-1).textContent===roles.at(-1)[1] && chain.getBoundingClientRect().height>1 &&
   chain.innerText===words.join(' · ') && getComputedStyle(chain).clipPath==='none',
   'The row has an incorrect owner or producer: '+key);
  const main=row.querySelector('.stop-main'),facts=row.querySelector('.stop-facts');
  check(main.getBoundingClientRect().right<=facts.getBoundingClientRect().left && row.scrollWidth<=row.clientWidth,
   'The facts must fit beside the controls: '+key);
  const link=row.querySelector('.stop-number a');
  check(linked ? link?.textContent==='#2403' && link.ariaHasPopup==='dialog' : !link,
   'The row has an incorrect item link: '+key);
 }
 const dialog=document.querySelector('[data-list-review-dialog]'),overlay=dialog.querySelector('[data-list-linked-overlay]');
 const link=findRow(expected[0][0]).querySelector('.stop-number a'),place=location.href;
 link.focus();
 link.click();
 await until(()=>dialog.open && overlay.querySelector('[data-list-item][data-number="2403"]'),'The List item did not open.');
 check(overlay.querySelectorAll('[data-list-item]').length===1 && location.href===place,
  'The dialog must show only item 2403 and keep the address.');
 dialog.querySelector('[data-close]').click();
 await until(()=>!dialog.open && document.activeElement===link,'Close did not restore focus.');
})().then(()=>done('The Studio opened item 2403 and restored focus.'),error=>done(String(error)));
"""}))
            self.assertEqual(answer["value"], "The Studio opened item 2403 and restored focus.")

    def test_for_you_badge_keeps_open_actions_when_one_record_is_bad(self) -> None:
        store = ActionStore()
        action = store.add(title='Restore GitHub access', command='github-warmup', machine='natedev',
                           cwd='/fixture', requested_by='fixture', reason='The login needs your browser.',
                           waits='The release check', concerns='admin-console', dedupe_key='github-access')
        _ = (store.folder / 'bad.json').write_text('{', encoding='utf-8')
        _ = write_config_fixture(conf.path('statusline'))
        expected = rebuild_row.ExpectedSystems('a' * 40, (), '/nix/store/linux', '/nix/store/mac')
        current = rebuild_row.RebuildAnswer((), False, expected, needs=(),
                                            probes=rebuild_row.RunningSystemProbes(natedev=True, mac=True))
        with patch.object(rebuild_row, 'read', return_value=current):
            response = self.request('/console/for-you.json')
            entry, = for_you.read_for_console().open_rows
        self.assertEqual(response.status, 200)
        payload = cast(console.ForYouPayload, json.loads(response.body))
        self.assertIs(payload['available'], True)
        assert payload['available'] is True
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload.get('unavailable'), ['action bad.json'])
        self.assertEqual((entry.key, entry.title), (action.key, action.title))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Needs me browser test.")
    def test_needs_me_keeps_the_badge_stale_until_a_complete_read(self) -> None:
        store = ActionStore()
        _ = store.add(title="Restore GitHub access", command="github-warmup", machine="natedev",
                      cwd="/fixture", requested_by="fixture", reason="The login needs your browser.",
                      waits="The release check", concerns="admin-console", dedupe_key="github-access")
        damaged = store.folder / "bad.json"
        _ = damaged.write_text("{", encoding="utf-8")
        second = store.folder / ("<bad>&" + "x" * 200 + ".json")
        _ = second.write_text("[]", encoding="utf-8")
        _ = write_config_fixture(conf.path("statusline"))
        expected = rebuild_row.ExpectedSystems("a" * 40, (), "/nix/store/linux", "/nix/store/mac")
        paths = {machine: expected.path_for(machine) for machine in rebuild_row.MACHINES}
        current = rebuild_row.RebuildAnswer(
            (), False, expected, needs=(), probes=rebuild_row.RunningSystemProbes(natedev=True, mac=True),
            running_paths=paths, evaluated_system_paths={
                machine: rebuild_row.EvaluatedSystemPath(path, 1.0, expected.commit) for machine, path in paths.items()
            },
        )
        with patch.object(rebuild_row, "read", return_value=current):
            evaluate = self.open_for_you_browser(from_navigation=True)
            evaluate(r"""
(async()=>{
 check(previousBadgeStale && badgeCount()==='1','The shell marks the partial count stale.');
 await until(()=>!stops().querySelector('[data-for-you-partial]').hidden);
 check(entry.hasAttribute('data-stale'),'The open Studio keeps the partial count stale.');
 check(stops().querySelector('[data-for-you-sources]').textContent.includes('action bad.json'),
       'The warning names the damaged action record.');
 const warning=stops().querySelector('[data-for-you-sources]');
 const lines=warning.textContent.split('\n');
 check(lines.length===3 && lines[0]==='Unavailable sources' &&
       lines.includes('action bad.json: At least one record could not be read.') &&
       lines.includes('action <bad>&'+'x'.repeat(200)+'.json: At least one record could not be read.'),
       'Each damaged file has one line with its name and the plain reason.');
 check(!warning.children.length,'The browser treats the filename as text.');
 for(const width of [1200,390]){
  actionFrame.style.width=width+'px';
  check(warning.scrollWidth<=warning.clientWidth && warning.scrollHeight<=warning.clientHeight,
        'The full warning fits at width '+width);
 }
 actionFrame.style.removeProperty('width');
 check(stops().querySelector('[data-for-you-retry]').getBoundingClientRect().width>0,'A partial read offers Retry.');
})();
""")
            damaged.unlink()
            second.unlink()
            evaluate(r"""
(async()=>{
 actionFrame.contentWindow.postMessage('for-you-completed',location.origin);
 await until(()=>stops().querySelector('[data-for-you-partial]').hidden);
 dispatchEvent(new Event('focus'));
 await until(()=>!entry.hasAttribute('data-stale'));
 check(badgeCount()==='1','A complete read clears the stale marker.');
 check(stops().querySelector('[data-for-you-sources]').hidden,'Recovery hides the source notice.');
 check(!stops().querySelector('[data-for-you-sources]').textContent &&
       !stops().querySelector('[data-for-you-retry]').getBoundingClientRect().width,
       'A complete read removes the source warning and Retry.');
})();
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_for_you_clear_undo_and_refresh_use_the_card_id(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nundo_seconds_slider_min=1\n")
        _ = settings_page.save(self.server.store_folder, conf.read("review_links"), "2")
        store = ActionStore()

        def add_action() -> str:
            return store.add(title="Release waits for your Go", command="Go", machine="natedev",
                             cwd="/fixture", requested_by="fixture", reason="Only you can give the Go.",
                             waits="Release", concerns="console", dedupe_key="release-go").key

        first = add_action()
        evaluate = self.open_for_you_browser()
        evaluate(r"""
(async()=>{
 await until(()=>stops().querySelector('[data-clear-id]'));
 window.visibleCard=()=>stops().querySelector('[data-clear-id]:not([hidden])');
 window.clearCard=()=>visibleCard().querySelector('[data-for-you-clear]').click();
 window.undoClear=()=>document.querySelector('[data-send-undo] button');
 check(visibleCard() && badgeCount()==='1','The page and badge show the open card.');
 clearCard();
 check(!visibleCard() && badge.hidden,'Clear hides the row and its count at once.');
 await until(undoClear);
 document.querySelector('[data-page=settings]').click();
 check(actionFrame.isConnected && actionFrame.hidden,'A held Clear keeps the Studio when Settings opens.');
 check(undoClear(),'Undo stays available on Settings.');
})();
""")
        self.assertEqual(store.get(first).status, "open")
        evaluate(r"""
(async()=>{
 entry.click();
 check(!actionFrame.hidden && undoClear(),'The Studio shows its held Clear again.');
 undoClear().click();
 await until(visibleCard);
 await until(()=>badgeCount()==='1');
 clearCard();
 await until(()=>stops().querySelector('[data-for-you-cards][data-count="0"]'));
 check(!visibleCard() && badge.hidden,'The clear remains after a fresh read.');
})();
""")
        self.assertEqual(store.get(first).evidence, "Cleared in For you.")
        second = add_action()
        self.assertNotEqual(first, second)
        evaluate(r"""
(async()=>{
 actionFrame.contentWindow.postMessage('for-you-completed',location.origin);
 await until(visibleCard);
 check(stops().querySelectorAll('[data-clear-id]').length===1,'Only the new occurrence shows.');
 const settings=document.querySelector('[data-page=settings]');
 clearCard();
 settings.click();
 check(actionFrame.isConnected && actionFrame.hidden,'Navigation keeps the frame before the hold response.');
 await until(undoClear);
 undoClear().click();
 await until(()=>badgeCount()==='1');
 check(settings.getAttribute('aria-current')==='page','Undo restores the count while Settings stays open.');
})();
""")
        self.assertEqual(store.get(second).status, "open")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_for_you_clear_keeps_the_card_hidden_until_the_save_works(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\nsave.retry_seconds=1\n")
        store = ActionStore()
        action = store.add(title="Release waits for your Go", command="Go", machine="natedev",
                           cwd="/fixture", requested_by="fixture", reason="Only you can give the Go.",
                           waits="Release", concerns="console", dedupe_key="release-go")
        mark_done = ActionStore.mark_done
        failed = threading.Event()

        def fail_once(target: ActionStore, key: str, *, evidence: str,
                      clear_revision: str | ActionClearCheck = ActionClearCheck.CURRENT_ACTION) -> UserAction:
            if not failed.is_set():
                failed.set()
                raise OSError("Fixture clear write failed.")
            return mark_done(target, key, evidence=evidence, clear_revision=clear_revision)

        with patch.object(ActionStore, "mark_done", new=fail_once):
            evaluate = self.open_for_you_browser()
            evaluate(r"""
(async()=>{
 await until(()=>stops().querySelector('[data-clear-id]') && badgeCount()==='1');
 const card=stops().querySelector('[data-clear-id]');
 const notice=stops().querySelector('[data-for-you-notice]');
 card.querySelector('[data-for-you-clear]').click();
 check(card.hidden && badge.hidden,'Clear hides the row and its count during the hold.');
 let shown=false;
 new MutationObserver(()=>{shown ||= !card.hidden;}).observe(card,{attributes:true,attributeFilter:['hidden']});
 await until(()=>!card.isConnected);
 check(!shown && badge.hidden,'The card and its count stay hidden while the server repeats the save.');
 check(notice.hidden,'A repeated save shows no failure.');
})();
""")
        self.assertTrue(failed.is_set())
        self.assertEqual(store.get(action.key).evidence, "Cleared in For you.")

    def test_for_you_clear_requires_the_console_token_and_origin(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        store = ActionStore()
        action = store.add(title="Release waits for your Go", command="Go", machine="natedev",
                           cwd="/fixture", requested_by="fixture", reason="Only you can give the Go.",
                           waits="Release", concerns="console", dedupe_key="release-go")
        origin = f"http://127.0.0.1:{self.port}"
        form = urlencode({"token": self.server.new_item_token, "card": action.key})
        with patch.object(self.server, "request_tailscale_address", return_value="127.0.0.2"):
            for headers in ({}, {send_hold.HOLD_HEADER: "1"}):
                with self.subTest(headers=headers):
                    status, body = self.post(for_you_page.CLEAR_PATH, form, origin=origin, headers=headers)
                    self.assertEqual(status, 403)
                    self.assertEqual(json.loads(body), {"reason": "Open this page through this machine's Tailscale address."})
                    self.assertEqual(store.get(action.key).status, "open")
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            self.assertEqual(self.post(for_you_page.CLEAR_PATH, form)[0], 403)
            wrong_token = urlencode({"token": "invalid", "card": action.key})
            self.assertEqual(self.post(for_you_page.CLEAR_PATH, wrong_token, origin=origin)[0], 403)
            self.assertEqual(self.post(for_you_page.CLEAR_PATH, form, origin=origin,
                                       headers={send_hold.REPLAY_HEADER: "1"})[0], 409)
            self.assertEqual(store.get(action.key).status, "open")
            self.assertEqual(self.post(for_you_page.CLEAR_PATH, form, origin=origin)[0], 200)
        self.assertEqual(store.get(action.key).status, "done")

    def test_a_waiting_form_with_a_wrong_token_changes_nothing(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        origin = f"http://127.0.0.1:{self.port}"
        action = ActionStore().add(title="Release waits for your Go", command="Go", machine="natedev",
                                   cwd="/fixture", requested_by="fixture", reason="Only you can give the Go.",
                                   waits="Release", concerns="console", dedupe_key="release-go")
        forms = ((for_you_page.CLEAR_PATH, {"card": action.key}, for_you, "clear_card"),
                 (console_tune.PAGE_PATH, {"page": "aws", "key": "daily_limit", "value": "20"}, console_tune, "save"))
        for path, fields, module, save in forms:
            with self.subTest(path=path):
                entered, finish = threading.Event(), threading.Event()

                def wait_in_save(*_arguments: object, started: threading.Event = entered,
                                 release: threading.Event = finish) -> None:
                    started.set()
                    _ = release.wait(TEST_HANG_GUARD_SECS)
                    raise ValueError("The first save ended.")

                with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                      patch.object(module, save, side_effect=wait_in_save) as saved,
                      ThreadPoolExecutor(max_workers=2) as pool):
                    try:
                        first = pool.submit(self.post, path, urlencode({**fields, "token": self.server.new_item_token}),
                                            origin=origin)
                        self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                        wrong = pool.submit(self.post, path, urlencode({**fields, "token": "invalid"}), origin=origin)
                        self.assertEqual(wrong.result(timeout=TEST_HANG_GUARD_SECS)[0], 403)
                    finally:
                        finish.set()
                    self.assertEqual(first.result(timeout=TEST_HANG_GUARD_SECS)[0], 400)
                    saved.assert_called_once()

    def test_two_wrong_forms_in_quick_succession_change_nothing(self) -> None:
        """A refused form stays open until its handler ends. The next form must not wait behind it."""
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        origin = f"http://127.0.0.1:{self.port}"
        forms = ((for_you_page.CLEAR_PATH, {"card": "action/release"}, "for_you_clear_form", for_you, "clear_card"),
                 (console_tune.PAGE_PATH, {"page": "aws", "key": "daily_limit", "value": "20"}, "tune_form", console_tune, "save"))
        for path, fields, check, module, save in forms:
            with self.subTest(path=path):
                entered, finish = threading.Event(), threading.Event()

                def refuse(*_arguments: object, started: threading.Event = entered, release: threading.Event = finish,
                           **_options: object) -> None:
                    if not started.is_set():
                        started.set()
                        _ = release.wait(TEST_HANG_GUARD_SECS)
                    raise PermissionError("The console token expired.")

                body = urlencode({**fields, "token": "invalid"})
                with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                      patch.object(serve.ReviewLinksHandler, check, side_effect=refuse),
                      patch.object(module, save) as saved, ThreadPoolExecutor(max_workers=2) as pool):
                    try:
                        first = pool.submit(self.post, path, body, origin=origin)
                        self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                        second = pool.submit(self.post, path, body, origin=origin)
                        self.assertEqual(second.result(timeout=TEST_HANG_GUARD_SECS)[0], 403)
                    finally:
                        finish.set()
                    self.assertEqual(first.result(timeout=TEST_HANG_GUARD_SECS)[0], 403)
                    saved.assert_not_called()

    def test_a_stored_form_repeats_only_with_a_checked_or_valid_token(self) -> None:
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Host": f"127.0.0.1:{self.port}",
                   "Origin": f"http://127.0.0.1:{self.port}"}
        for path, fields, module, save in (
                (for_you_page.CLEAR_PATH, {"card": "release-go"}, for_you, "clear_card"),
                (console_tune.PAGE_PATH, {"page": "aws", "key": "daily_limit", "value": "20"}, console_tune, "save")):
            for token, checked in (("wrong", False), ("wrong", True), (self.server.new_item_token, False)):
                with (self.subTest(path=path, token=token, checked=checked),
                      patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                      patch.object(for_you, "validate_clear_id"),
                      patch.object(module, save, side_effect=ValueError("The save ended.")) as saved):
                    held = self.server.send_holds.hold(path, headers, urlencode({**fields, "token": token}).encode(), 0,
                                                       token_checked=checked)["hold"]
                    result = self.server.send_holds.result(held, wait=TEST_HANG_GUARD_SECS)
                    assert isinstance(result, send_hold.HeldResponse), result
                    refused = token == "wrong" and not checked
                    self.assertEqual((result.status, saved.call_count), (403, 0) if refused else (400, 1), result.body)

    def test_for_you_review_index_updates_after_a_list_handoff(self) -> None:
        case = self.review_fixture(changes=1)
        keeper = case.prepare_list_handoff('C1')
        action = ActionStore().add(title='Restore GitHub access', command='github-warmup', machine='natedev',
                                   cwd='/fixture', requested_by=case.fixture.unit.id, reason='The login needs your browser.',
                                   waits='The release check', concerns='admin-console', dedupe_key='github-access')
        reported = threading.Event()
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False, interval=0.02,
                                                report=lambda _line: reported.set())
        self.addCleanup(cache.close)
        key = 'page-owner/C1'

        def shown() -> set[str]:
            page = self.request(review_page.PAGE_PATH)
            self.assertEqual(page.status, 200)
            embedded = page.body.decode().split('data-review-index>', 1)[1].split('</script>', 1)[0]
            cards = test_review_page.unpack_index(embedded)
            self.assertNotIn(action.key, {card['key'] for card in cards})
            reply = self.request(review_page.PAGE_PATH + '?index=1')
            self.assertEqual(reply.status, 200)
            payload = test_review_page.unpack_index(json.dumps(json.loads(reply.body)['index']))
            keys = {entry['key'] for entry in payload}
            self.assertEqual({card['key'] for card in cards}, keys, 'Review must use the current index.')
            return keys

        with patch.object(self.server, 'review_cache', cache):
            before = shown()
            self.assertNotIn(action.key, before)
            self.assertNotIn(key, before)
            _ = case.file_list_handoff(keeper)
            cache.start()
            self.assertTrue(reported.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
            self.assertEqual(shown(), before)

    def test_for_you_json_reads_global_actions_without_caching_the_response(self) -> None:
        payload: console.ForYouPayload = {"available": True, "count": 0}
        with patch.object(console, "for_you_payload", return_value=payload) as read:
            status, headers, body = self.head("/console/for-you.json")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["content-type"], "application/json; charset=utf-8")
        self.assertEqual(json.loads(body), payload)
        self.assertEqual(read.call_count, 1)
        with patch.object(console, "for_you_payload", side_effect=OSError("Fixture read failed.")):
            reply = self.request("/console/for-you.json")
        self.assertEqual(reply.status, 503)
        self.assertEqual(json.loads(reply.body), {"available": False})

    def test_for_you_routes_read_refusal_status_without_opening_deliveries(self) -> None:
        self.check_for_you_refusal_answer_reads(legacy=False)

    def test_for_you_retries_a_failed_index_migration_after_server_start(self) -> None:
        self.check_for_you_refusal_answer_reads(legacy=True)

    def test_review_answer_finishes_interrupted_found_work(self) -> None:
        from scripts.production import list_settings
        from scripts.production.test_list_questions import WORK

        case = self.review_fixture()
        keeper = staff.list_keeper_id()
        folder = list_records.folder(keeper)
        list_settings.write_model(folder, list_settings.Model.NEW)
        record = case.file_refusal(case.fixture.unit)
        other = case.file_refusal(case.fixture.unit, "other", command="mv draft saved")
        choice = list_records.FoundWorkAnswer.START
        write = record_store.NumberedRecords.write

        def interrupt_answer(parent: str) -> Path:
            question = the_list.found_work(keeper, parent, case.fixture.unit, WORK, request="found")

            def interrupt(store: record_store.NumberedRecords, key: str, fields: Mapping[str, str], body: str) -> None:
                if store.folder() == folder and key != parent:
                    raise OSError("Interrupted write")
                write(store, key, fields, body)

            with (patch.object(record_store.NumberedRecords, "write", interrupt),
                  self.assertRaisesRegex(OSError, "Interrupted write")):
                _ = the_list.answer_question(keeper, parent, question.question_id, choice, "Use Studio.", "start")
            return folder / f".found-work-{parent}-{question.question_id}"

        fields = update_registration.OutstandingItem(since="2026-11-12T12:00", text="Choose the layout",
                                                     question="Which layout?", asked_by=case.fixture.unit.id, review_id="Q1")
        moved = update_registration.QuestionRecord(folder / "L9.md", record.owner, case.fixture.unit.id, fields,
                                                   "open", source_name="Q1.md")
        unrelated = interrupt_answer(other.path.stem)
        saved = unrelated.read_bytes()
        incomplete = case.file_refusal(case.fixture.unit, "incomplete", command="mv draft final")
        for target in (record, moved, incomplete):
            if target is moved:
                answer_sources.create_question(moved, staff.snapshot())
            identity = target.path.stem
            key = review_items.question_record_key(target)
            claim = interrupt_answer(identity)
            before = set(folder.glob("L*.md"))
            pending = cast(dict[str, object], json.loads(claim.read_bytes()))
            cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
            self.addCleanup(cache.close)
            with (patch.object(self.server, "review_cache", cache), patch.object(self.server, "delivery_status", case.status),
                  patch.object(serve, "tailscale_ip", return_value="127.0.0.1"), capture_sender("send_to_staff")):
                if target is not moved:
                    path = review_page.PAGE_PATH
                    body = case.refusal_answer(cache.get(), key, "Keep the draft.")
                else:
                    path = "/console/changes.html"
                    browser = change_browser.page_at(self.root, path)
                    route = change_browser.question_route(target, staff.snapshot())
                    body = urlencode({"row": key, "token": change_browser.row_token(browser, key),
                                      "question_revision": route.signature, "outcome": "answer", "feedback": "Keep it."})
                if target is incomplete:
                    link = update_registration.question_link(target)
                    staged = link.rename(link.with_suffix(".pending"))
                    lookup = update_registration.read_filed_staff_question

                    def publish(owner: staff.StaffId, filename: str, members: staff.StaffSnapshot, *,
                                use_default_on_folder_error: bool = False
                                ) -> update_registration.QuestionRecord | update_registration.MissingStaffQuestion:
                        result = lookup(owner, filename, members, use_default_on_folder_error=use_default_on_folder_error)
                        if staged.exists():
                            _ = staged.rename(link)
                        return result

                    with patch.object(update_registration, "read_filed_staff_question", publish):
                        status, reply = self.post(path, body)
                else:
                    status, reply = self.post(path, body)
                self.assertEqual(status, 200, reply)
            self.assertEqual(unrelated.read_bytes(), saved)
            if target is incomplete:
                self.assertIn("Keep the draft.", target.path.read_text())
            parent = list_records.load(keeper, identity)
            self.assertIs(parent.state, list_records.ItemState.CLOSED)
            child, = set(folder.glob("L*.md")) - before
            answer = parent.agent_questions[0].status
            assert isinstance(answer, list_records.AgentQuestionAnswer)
            self.assertEqual((answer.answer, answer.words, answer.number), (choice, "Use Studio.", pending["number"]))
            self.assertEqual(child.stem, f"L{answer.number}")
            self.assertFalse(claim.exists())

    def test_refusal_answer_saves_when_the_index_folder_is_unwritable(self) -> None:
        case = self.review_fixture()
        question = case.file_refusal(case.fixture.unit)
        snapshot = review_page.build_snapshot(case.root)
        key = review_items.question_record_key(question)
        index = refusal_answer_index.RefusalAnswerIndexMaintenance(case.root)
        index.upgrade()
        folder = case.root / refusal_answer_index.FOLDER
        _ = folder.write_text("The index folder cannot be created.")

        with redirect_stderr(StringIO()) as log:
            receipt = review_page.submit(case.root, case.refusal_answer(snapshot, key, "Keep the draft."),
                                         case.status, snapshot=snapshot)
        self.assertIn("refusal answer index", log.getvalue())
        self.assertEqual(update_registration.read_question_record(question.path, question.owner).status, "closed")
        self.assertIsInstance(receipt.delivery, change_page.MessageDelivery)
        assert isinstance(receipt.delivery, change_page.MessageDelivery)
        self.assertTrue(case.status.path(receipt.delivery.page, receipt.delivery.row).is_file())

        rebuild = rebuild_row.RebuildAnswer((), False, needs=())
        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(case.root)}),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(rebuild_row, "read", return_value=rebuild),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            partial = cast(dict[str, object], json.loads(self.request("/console/for-you.json").body))
            self.assertIs(partial.get("partial"), True)
            folder.unlink()
            self.assertTrue(index.maintain())
            self.assertIn(b"Sending answer.", self.request(for_you_page.PAGE_PATH).body)
            self.assertEqual(json.loads(self.request("/console/for-you.json").body)["count"], 1)

    def test_for_you_routes_keep_action_count_when_the_observed_needs_lock_path_is_invalid(self) -> None:
        _ = write_config_fixture(conf.path("statusline"), "rebuild.cache=/\n")
        for machine in rebuild_row.MACHINES:
            with self.subTest(machine=machine):
                with patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.root.parent / f"actions-{machine}")}):
                    action = ActionStore().add(
                        title="Restore access", command="github-warmup", machine=machine, cwd="/fixture",
                        requested_by="staff-fixture", reason="Access is required.", waits="Release",
                        concerns="console", dedupe_key="restore-access")
                    with redirect_stderr(StringIO()) as log:
                        reply = self.request("/console/for-you.json")
                        rows = for_you.read_for_console().open_rows
                self.assertEqual(reply.status, 200)
                payload = cast(console.ForYouPayload, json.loads(reply.body))
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([row.key for row in rows], [action.key])
                self.assertIn("rebuild observed needs:", log.getvalue())

    def test_for_you_routes_keep_the_other_machines_count_when_a_lock_close_fails(self) -> None:
        config = conf.path("statusline")
        cache = self.root.parent / "rebuild-cache"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/expected-natedev", "/nix/store/expected-mac")
        open_path = Path.open
        for machine, other in (("mac", "natedev"), ("natedev", "mac")):
            with self.subTest(machine=machine):
                observed = {machine: expected.path_for(machine), other: f"/nix/store/older-{other}"}
                details = comparison_cache_details(expected, observed, rebuild_row.RunningSystemProbes(True, True))
                _ = cache.write_text(f"rebuild {other}\n9999999999\n{config}\n{details}\n", encoding="utf-8")
                lock_path = rebuild_row.observed_need_path(cache, machine).with_suffix(".lock")
                closed = 0

                def open_with_close_error(path: Path, mode: str = "r", buffering: int = -1,
                                          encoding: str | None = None, errors: str | None = None,
                                          newline: str | None = None) -> IO[str]:
                    stream = open_path(path, mode, buffering, encoding, errors, newline)
                    if path == lock_path:
                        close = stream.close

                        def fail_close() -> None:
                            nonlocal closed
                            close()
                            closed += 1
                            raise OSError(errno.EIO, "Fixture lock close failed.")

                        setattr(stream, "close", fail_close)
                    return stream

                with (patch.object(Path, "open", autospec=True, side_effect=open_with_close_error),
                      redirect_stderr(StringIO()) as log):
                    reply = self.request("/console/for-you.json")
                rows = for_you.read_for_console().open_rows
                self.assertEqual(closed, 1)
                self.assertEqual(reply.status, 200)
                payload = cast(console.ForYouPayload, json.loads(reply.body))
                self.assertIs(payload["available"], True)
                assert payload["available"] is True
                self.assertEqual((payload["count"], payload.get("partial")), (1, True))
                self.assertEqual([row.key for row in rows], [f"rebuild/{other}"])
                self.assertEqual(log.getvalue().count(f"{cache}: {machine}: [Errno 5] Fixture lock close failed."), 1)
                self.assertNotIn(f"{cache}: {other}:", log.getvalue())

    def test_for_you_route_reports_the_last_observed_mac_system(self) -> None:
        config = conf.path("statusline")
        cache = self.root.parent / "rebuild-cache"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/expected-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev},
                                           rebuild_row.RunningSystemProbes(True, False))
        saved = f"\n9999999999\n{config}\n{details}\n"
        _ = cache.write_text(saved, encoding="utf-8")
        mac = rebuild_row.ComparedChanges("/nix/store/older-mac", "b" * 40, "a" * 40, ())
        _ = rebuild_row.changes_path(cache).write_text(json.dumps({"mac": asdict(mac)}), encoding="utf-8")
        with (patch.object(subprocess, "run", side_effect=AssertionError("The count route ran a command.")),
              redirect_stderr(StringIO()) as log):
            reply = self.request("/console/for-you.json")
            self.assertEqual(self.request("/console/for-you.json").body, reply.body)
        self.assertNotIn("rebuild comparison", log.getvalue())
        self.assertEqual(cache.read_text(encoding="utf-8"), saved)
        self.assertEqual(reply.status, 200)
        payload = cast(dict[str, object], json.loads(reply.body))
        self.assertEqual((payload.get("available"), payload.get("count"), payload.get("stale")), (True, 1, True))

    def test_stale_count_keeps_the_rebuild_row(self) -> None:
        case = self.review_fixture()
        config = conf.path("statusline")
        cache = case.root.parent / "rebuild-comparison"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/expected-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev},
                                           rebuild_row.RunningSystemProbes(True, False))
        _ = cache.write_text(f"\n9999999999\n{config}\n{details}\n", encoding="utf-8")
        mac = rebuild_row.ComparedChanges("/nix/store/older-mac", "b" * 40, "a" * 40, ())
        _ = rebuild_row.changes_path(cache).write_text(json.dumps({"mac": asdict(mac)}), encoding="utf-8")
        with patch.object(subprocess, "run", side_effect=AssertionError("The reader ran a command.")):
            reply = self.request("/console/for-you.json")
            rows = for_you.read_for_console().open_rows
        self.assertEqual(reply.status, 200)
        payload = cast(dict[str, object], json.loads(reply.body))
        self.assertEqual(([row.key for row in rows], payload["stale"]), (["rebuild/mac"], True))
        self.assertIn("Rebuild mac", for_you_page.card(rows[0]))

    def test_needs_me_and_notifier_keep_the_same_actions_when_staff_is_unreadable(self) -> None:
        case = self.review_fixture()
        config = conf.path("statusline")
        cache = case.root.parent / "rebuild-comparison"
        _ = write_config_fixture(config, f"rebuild.cache={cache}\n")
        expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                               "/nix/store/current-natedev", "/nix/store/expected-mac")
        details = comparison_cache_details(expected, {"natedev": expected.natedev, "mac": "/nix/store/older-mac"},
                                           rebuild_row.RunningSystemProbes(True, True))
        _ = cache.write_text(f"rebuild mac\n9999999999\n{config}\n{details}\n", encoding="utf-8")
        action = ActionStore().add(title="Restore access", command="github-warmup", machine="mac",
                                   cwd="/fixture", requested_by="staff-fixture", reason="Access is required.",
                                   waits="Release", concerns="console", dedupe_key="restore-access")
        write_workflow_fixture(config.parent)
        with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Fixture staff failure.")),
              patch.object(subprocess, "run", side_effect=AssertionError("The reader ran a command."))):
            reply = self.request("/console/for-you.json")
            snapshot = for_you.read_for_console()
            page = self.request(for_you_page.PAGE_PATH)
        self.assertEqual(page.status, 200)
        self.assertIn(b"Rebuild mac", page.body)
        self.assertIn(b"Restore access", page.body)
        self.assertEqual(reply.status, 200)
        payload = cast(dict[str, object], json.loads(reply.body))
        keys = {row.key for row in snapshot.open_rows}
        self.assertEqual((payload["count"], keys), (2, {action.key, "rebuild/mac"}))
        self.assertIn("staff", cast(list[str], payload["unavailable"]))
        self.assertIn("Fixture staff failure.", [failure.reason for failure in snapshot.unavailable])

    def accounts_news_cache(self, root: Path) -> review_page.ReviewSnapshotCache:
        cache = serve.ConsoleReviewSnapshotCache(root, interval=0.02, start_worker=False)
        self.addCleanup(cache.close)
        cache.readers.review.last_read = time.monotonic() - 600
        pages = (
            console.ConsolePage("accounts", "Accounts", "users", "Accounts", console.AvailablePage(accounts_page.PAGE_PATH)),
            console.ConsolePage("review", "Review", "inbox", "Review", console.AvailablePage(review_page.PAGE_PATH),
                                review_page.waiting_items),
        )
        _ = self.enterContext(patch.object(self.server, "console_pages", return_value=pages))
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        _ = self.enterContext(patch.object(self.server, "news_items", console.NewsItemCache(root)))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(console, "menu_version", return_value="menu"))
        return cache

    def accounts_news(self) -> list[str]:
        status, body = self.post("/console/news", "open=accounts")
        self.assertEqual(status, 200, body)
        return cast(list[str], json.loads(body)["new"])

    def test_accounts_news_keeps_review_active_and_counts_a_new_list_item(self) -> None:
        case = self.review_fixture()
        keeper = case.prepare_list_handoff()
        cache = self.accounts_news_cache(case.root)
        published = threading.Event()
        cache.on_review_publication = published.set
        now = 100.0
        with (patch.object(console, "monotonic", side_effect=lambda: now),
              patch.object(self.server.accounts_cache, "get", return_value=b"<html>Accounts</html>"),
              patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer((), False, needs=()))):
            cache.start()
            self.assertEqual(self.request(accounts_page.PAGE_PATH).status, 200)
            self.assertEqual(self.accounts_news(), [])
            self.assertEqual(json.loads(self.request("/console/for-you.json").body)["count"], 0)
            published.clear()
            key = case.question()
            self.assertTrue(published.wait(1))
            self.assertIn(key, cache.retained().records)
            _ = the_list.add(keeper, "Choose a layout", owner=case.fixture.unit.id, source="test",
                             changes={"marks": frozenset({list_records.ItemMark.NEEDS_ME})})
            now += conf.read("review_links").number("page_refresh_seconds")
            self.assertEqual(self.accounts_news(), ["review"])
            self.assertEqual(json.loads(self.request("/console/for-you.json").body)["count"], 1)
            self.assertTrue(cache.readers.review.active())
            self.assertFalse(cache.readers.studio.active())

    def test_news_says_that_review_is_not_read_until_its_first_build(self) -> None:
        case = self.review_fixture()
        # With this file, the cache builds its first snapshot before the test can ask.
        (case.root / change_page.CONSOLE_FOLDER / change_page.BROWSER_MANIFEST).unlink()
        cache = self.accounts_news_cache(case.root)
        _ = case.question()
        console.update_seen_items(case.root, "review", lambda _: frozenset({"old question"}))
        seen = case.root / change_page.CONSOLE_FOLDER / console.SEEN_NAME
        before = seen.read_bytes()
        # The clock stands still, so only an incomplete collection makes the server collect again.
        with patch.object(console, "monotonic", return_value=100.0):
            for opened in ("accounts", "review"):
                with self.subTest(opened=opened):
                    self.assertEqual(self.post("/console/news", "open=" + opened),
                                     (200, b'{"new": [], "menu": "menu", "not_read": ["review"]}'))
                    self.assertEqual(seen.read_bytes(), before)
            published = threading.Event()
            cache.on_review_publication = published.set
            cache.start()
            cache.invalidate()
            self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
            self.assertEqual(self.post("/console/news", "open=accounts"), (200, b'{"new": ["review"], "menu": "menu"}'))
            self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": [], "menu": "menu"}'))
            self.assertEqual(self.accounts_news(), [])

    @contextmanager
    def hold_review_check(self) -> Generator[threading.Event]:
        held, release = threading.Event(), threading.Event()
        moved = review_page.ReviewSourceWatch.moved

        def hold(watch: review_page.ReviewSourceWatch) -> dict[Path, record_store.FileStamp]:
            held.set()
            self.assertTrue(release.wait(1))
            return moved(watch)

        with patch.object(review_page.ReviewSourceWatch, "moved", hold):
            try:
                yield held
            finally:
                release.set()

    def test_first_accounts_news_after_a_pause_waits_for_success_or_failure(self) -> None:
        case = self.review_fixture()
        cache = self.accounts_news_cache(case.root)
        now = 100.0
        with patch.object(console, "monotonic", side_effect=lambda: now):
            self.assertEqual(self.accounts_news(), [])
            cache.readers.review.last_read -= 600
            key = case.question()
            now += 600
            cache.start()
            self.assertEqual(self.accounts_news(), ["review"])
            self.assertIn(key, cache.retained().records)

            self.assertEqual(self.post("/console/news", "open=review")[0], 200)
            cache.readers.review.last_read -= 600
            now += 600
            _ = case.question("Which font?")
            second = threading.Event()
            with ThreadPoolExecutor(max_workers=2) as workers:
                with self.hold_review_check() as held:
                    first = workers.submit(self.accounts_news)
                    self.assertTrue(held.wait(1))
                    reader = cache.readers.review
                    read = reader.read

                    def mark_second() -> None:
                        read()
                        second.set()

                    with patch.object(reader, "read", mark_second):
                        other = workers.submit(self.accounts_news)
                        self.assertTrue(second.wait(1))
                        with self.assertRaises(TimeoutError):
                            _ = other.result(timeout=0.1)
                self.assertEqual(first.result(timeout=1), ["review"])
                self.assertEqual(other.result(timeout=1), ["review"])

            cache.readers.review.last_read -= 600
            now += 600
            _ = case.question("Which color?")
            with (patch.object(cache, "_build_from_stores", side_effect=OSError("No access")) as build,
                  ThreadPoolExecutor(max_workers=1) as worker):
                self.assertEqual(worker.submit(self.accounts_news).result(timeout=1), ["review"])
                build.assert_called()
                cache.close()

    def test_cards_use_the_kept_snapshot_while_the_review_list_waits_after_a_save(self) -> None:
        case = self.review_fixture()
        stored = case.question("Old question")
        question = update_registration.read_question_record(case.question_path(stored))
        update_registration.write_question_record(replace(question, status="closed"))
        key = case.question()
        saved = case.question("Defer this question?")
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        cache.readers = self.server.studio_cache.readers
        waiting = threading.Event()
        review = review_page.PAGE_PATH
        studio = list_page.STUDIO_CARD_PATH
        with (patch.object(self.server, "review_cache", cache),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              ThreadPoolExecutor(max_workers=3) as workers):
            form = case.card_body(cache.get(), saved, "later") + "&later=2030-12-02T18%3A30"
            status, body = self.post(review, form)
            self.assertEqual(status, 200, body)
            with self.hold_review_check() as held:
                cache.start()
                self.assertTrue(held.wait(1))
                for route, field, item in ((studio, "body", key), (studio, "stored-question", stored),
                                           (review, "body", key), (review, "filed", stored)):
                    with self.subTest(route=route, field=field):
                        reply = workers.submit(self.request, route + "?" + urlencode({field: item})).result(timeout=1)
                        self.assertEqual(reply.status, 200, reply.body[-500:])
                requests: list[Future[HttpReply]] = []
                with patch.object(cache, "wake_for_check", side_effect=waiting.set):
                    for query in ("", "?version=1", "?index=1"):
                        waiting.clear()
                        request = workers.submit(self.request, review + query)
                        self.assertTrue(waiting.wait(1), query)
                        self.assertFalse(request.done())
                        requests.append(request)
            for request in requests:
                self.assertEqual(request.result(timeout=1).status, 200)

    def test_console_news_records_the_open_page_and_names_pages_with_new_items(self) -> None:
        configuration = conf.path("console")
        source = re.sub(r"^page\.list\.(label|icon|title|url|items)=.*\n", "", configuration.read_text(), flags=re.M)
        # The test needs a second page with an items function.
        _ = configuration.write_text(source
            + "\npage.review.label=Review\npage.review.icon=inbox\npage.review.title=Review\n"
            + "page.review.url=python:scripts.review_links.review_page:page_url\n"
            + "page.review.items=python:scripts.review_links.review_page:waiting_items\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1",
            "STAFF_FILE": str(self.root.parent / "staff.json")})))
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        _ = self.enterContext(patch.object(change_browser, "waiting_changes", return_value=frozenset({"a/C1"})))
        questions = self.enterContext(patch.object(review_page, "waiting_items", return_value=frozenset({"q1"})))
        studio = self.enterContext(patch.object(list_page, "waiting_updates", return_value=frozenset({"L1"})))
        now = 100.0
        _ = self.enterContext(patch.object(console, "monotonic", side_effect=lambda: now))
        _ = self.enterContext(patch.object(console, "menu_version", return_value="menu-1"))
        seconds = conf.read("review_links").number("page_refresh_seconds")

        self.assertEqual(self.post("/console/news", "open=images"), (200, b'{"new": [], "menu": "menu-1"}'))
        seen = self.root / change_page.CONSOLE_FOLDER / console.SEEN_NAME
        initial = seen.read_bytes()
        written_at = seen.stat().st_mtime_ns
        questions.return_value = frozenset({"q1", "q2"})
        now += seconds - 1
        self.assertEqual(self.post("/console/news", "open=images"), (200, b'{"new": [], "menu": "menu-1"}'))
        self.assertEqual((questions.call_count, studio.call_count), (1, 1))
        self.assertEqual(seen.read_bytes(), initial)
        self.assertEqual(seen.stat().st_mtime_ns, written_at)

        now += 1
        self.assertEqual(self.post("/console/news", "open=images"), (200, b'{"new": ["review"], "menu": "menu-1"}'))
        self.assertEqual(seen.read_bytes(), initial)
        self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": [], "menu": "menu-1"}'))
        self.assertEqual(self.post("/console/news", "open=images"), (200, b'{"new": [], "menu": "menu-1"}'))
        self.assertEqual((questions.call_count, studio.call_count), (2, 2))
        readers = self.server.review_cache.readers
        self.assertTrue(readers.review.active())
        self.assertFalse(readers.studio.active())
        decoded = cast(dict[str, list[str]], json.loads(seen.read_bytes()))
        self.assertEqual(decoded["review"], ["q1", "q2"])

        # The Rebuilds page names no open page; the marks still follow new items.
        questions.return_value = frozenset({"q1", "q2", "q3"})
        now += seconds
        self.assertEqual(self.post("/console/news", "open="), (200, b'{"new": ["review"], "menu": "menu-1"}'))
        self.assertEqual(self.post("/console/news", "open=settings"), (200, b'{"new": ["review"], "menu": "menu-1"}'))
        studio_items, review_questions = {"L1"}, {"q1", "q2", "q3"}
        for body, item, question in (("open=studio", "L2", "q4"), ("open=list", "L3", "q5")):
            with self.subTest(body=body):
                self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": [], "menu": "menu-1"}'))
                studio_items.add(item)
                studio.return_value = frozenset(studio_items)
                now += seconds
                self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": ["studio"], "menu": "menu-1"}'))
                review_questions.add(question)
                questions.return_value = frozenset(review_questions)
                now += seconds
                self.assertEqual(self.post("/console/news", body), (200, b'{"new": ["review"], "menu": "menu-1"}'))
        for body in ("open=nowhere", "", "open=images&open=review"):
            with self.subTest(body=body):
                self.assertEqual(self.post("/console/news", body)[0], 400)
        self.assertEqual(self.request("/console/" + console.SEEN_NAME).status, 404)
        self.assertEqual(self.post("/console/news", "open=review"), (200, b'{"new": [], "menu": "menu-1"}'))

    def test_concurrent_console_news_shares_one_read_and_leaves_the_seen_lock_free(self) -> None:
        tabs = threading.Barrier(4)
        reading, release = threading.Event(), threading.Event()
        seen_lock = change_page.console_folder(self.root) / console.SEEN_LOCK
        report = self.server.news_items.report

        def report_together(pages: tuple[console.ConsolePage, ...], opened: str, *,
                            read_items: Callable[[tuple[console.ConsolePage, ...]], console.NewsItemSets]
                            ) -> console.NewsAnswer:
            _ = tabs.wait(timeout=TEST_HANG_GUARD_SECS)
            return report(pages, opened, read_items=read_items)

        def hold_items(_request: console.NewsRequest) -> frozenset[str]:
            reading.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise AssertionError("The test did not release the news item read.")
            return frozenset({"L1"})

        with (
            patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}),
            patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
            patch.object(console, "monotonic", return_value=100.0),
            patch.object(console, "menu_version", return_value="menu-1"),
            patch.object(self.server.news_items, "report", report_together),
            patch.object(list_page, "waiting_updates", side_effect=hold_items) as read,
            ThreadPoolExecutor(max_workers=4) as workers,
        ):
            # The server does not share a collection from before the first Review build.
            published = threading.Event()
            with patch.object(self.server.review_cache, "on_review_publication", published.set):
                self.server.review_cache.invalidate()
                self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
            requests = [workers.submit(self.post, "/console/news", f"open={page}")
                        for page in ("studio", "review", "settings", "images")]
            try:
                self.assertTrue(reading.wait(TEST_HANG_GUARD_SECS))
                with file_lock.exclusive(seen_lock, wait=False) as lock:
                    self.assertIs(lock, file_lock.LockResult.ACQUIRED)
                self.assertEqual(self.request(studio_page.PAGE_PATH).status, 200)
                self.assertTrue(all(not request.done() for request in requests))
            finally:
                release.set()
            for request in requests:
                self.assertEqual(request.result(timeout=TEST_HANG_GUARD_SECS), (200, b'{"new": [], "menu": "menu-1"}'))
            read.assert_called_once()

    def test_old_investigations_page_redirects_and_studio_reads_list_changes(self) -> None:
        _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
        morty = self.configure_list_keeper()
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))))
        owner = staff.StaffId("fixture-owner")
        record = investigation.write_record(owner, "Find the cause", "Why?", waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(owner, record.id, "Found it.")
        # List 595: Investigations is a redirect to Review; no page posts Mark read to it.
        self.assertEqual(self.request("/console/investigations.html").status, 303)
        self.assertNotEqual(self.post("/console/investigations.html", urlencode({"owner": owner, "id": record.id}))[0], 200)
        self.assertEqual(investigation.load(owner, record.id).state, investigation.InvestigationState.ANSWER_READY)
        item = the_list.add(morty.id, "Read the List page", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        response = self.request(studio_page.PAGE_PATH)
        self.assertEqual(response.status, 200)
        self.assertIn(b"Read the List page", response.body)
        _ = the_list.update(morty.id, item.id, {"title": "Read the new List page"}, source="morty")
        self.assertIn(b"Read the new List page", self.request(studio_page.PAGE_PATH).body)
        self.assertNotEqual(self.post(list_page.PAGE_PATH, "id=L1")[0], 200)
        # The inputs are the same as for the kept page, so the test makes the kept page not current.
        with (patch.object(list_page, "render", side_effect=OSError("fixture read failed")),
              patch.object(studio_cache.StudioPageCache, "current", return_value=False)):
            failed = self.request(studio_page.PAGE_PATH)
            self.assertEqual(failed.status, 503)
            self.assertIn(b"The Studio page is not available.", failed.body)

    def test_retired_list_redirect_preserves_bookmark_query(self) -> None:
        _, item = self.list_keeper_item("Open a retired bookmark")
        query = "?show=working&q=caf%C3%A9&key=a%2Fb&key=c%2Fd"
        response = self.request(list_page.PAGE_PATH + query)
        self.assertEqual(response.status, 303)
        self.assertEqual(response.headers["location"], studio_page.PAGE_PATH + query)
        self.assertEqual(response.body, b"")
        no_query = self.request(list_page.PAGE_PATH)
        self.assertEqual(no_query.headers["location"], studio_page.PAGE_PATH)
        self.assertIn(item.title.encode(), self.request(no_query.headers["location"]).body)

    def test_studio_rejects_empty_and_oversized_row_batches(self) -> None:
        page = self.server.studio_cache.read("")
        count = record_table.MAX_WINDOW_ROWS + 1
        screen = studio_cache.StudioScreen(0, 0, (), ((0, 1),) * count, b"")
        with patch.object(self.server.studio_cache, "kept_version", return_value=replace(page, screen=screen)):
            for positions in ("", ",".join(map(str, range(count)))):
                with self.subTest(positions=positions):
                    reply = self.request(studio_page.PAGE_PATH, headers={"X-Studio-Rows": positions, "If-Match": page.etag})
                    self.assertEqual(reply.status, 400)

    def test_studio_serves_the_list_rows_under_picture_tabs(self) -> None:
        keeper, item = self.list_keeper_item("Read the Studio page")
        _, stable = self.list_keeper_item("Keep the second Studio row")
        _ = the_list.update(keeper.id, item.id, {"item_type": list_records.ItemType.BUG}, source="morty")
        encoding = {"Accept-Encoding": "gzip"}
        response = self.request(studio_page.PAGE_PATH, headers=encoding)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(response.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        page = gzip.decompress(response.body)
        self.assertIn(b"<title>The Studio</title>", page)
        self.assertIn(b'<div data-page-top-controls><div class="studio-tabs">', page)
        self.assertIn(item.title.encode(), page)
        self.assertEqual(page.count(b'aria-label="Producer" data-filter-row="producer">'), 1)
        self.assertIn(f'data-list-path="{studio_page.PAGE_PATH}"'.encode(), page)
        etag = response.headers["etag"]
        filtered_path = f"{studio_page.PAGE_PATH}?type=bug"
        filtered_etag = self.request(filtered_path, headers=encoding).headers["etag"]
        self.assertIn(f'data-studio-etag="{html.escape(etag, quote=True)}"'.encode(), page)
        refresh_headers = {**encoding, "If-None-Match": etag}
        unchanged = self.request(studio_page.PAGE_PATH, headers=refresh_headers)
        self.assertEqual((unchanged.status, unchanged.body, unchanged.headers["etag"]), (304, b"", etag))
        with self.server.item_delivery(True) as check:
            path = f"{studio_page.PAGE_PATH}?delivery={check}"
            delivery_etag = self.request(path, headers=encoding).headers["etag"]
            delivery = self.request(path, headers={**encoding, "If-None-Match": delivery_etag})
            _ = settings_page.save_theme(self.server.store_folder, "dark")
            changed_delivery = self.request(path, headers={
                **encoding, "If-None-Match": delivery_etag, studio_page.DELTA_HEADER: "1"})
        self.assertEqual((delivery.status, delivery.headers["x-item-delivery-pending"]), (200, "true"))
        self.assertEqual(delivery.headers["etag"], delivery_etag)
        self.assertIn(item.title.encode(), gzip.decompress(delivery.body))
        self.assertEqual((changed_delivery.status, changed_delivery.content_type), (200, response.content_type))
        self.assertNotEqual(changed_delivery.headers["etag"], delivery_etag)
        self.assertIn(item.title.encode(), gzip.decompress(changed_delivery.body))
        themed = self.request(studio_page.PAGE_PATH, headers=refresh_headers)
        self.assertEqual(themed.status, 200)
        self.assertNotEqual(themed.headers["etag"], etag)
        self.assertIn(b'<html data-theme="dark" lang="en">', gzip.decompress(themed.body))
        refresh_headers = {**encoding, "If-None-Match": themed.headers["etag"]}
        _ = the_list.update(keeper.id, item.id, {"title": "Read the updated Studio page"}, source="morty")
        changed = self.request(studio_page.PAGE_PATH, headers=refresh_headers)
        self.assertEqual(changed.status, 200)
        self.assertNotEqual(changed.headers["etag"], etag)
        self.assertNotEqual(changed.headers["etag"], themed.headers["etag"])
        self.assertIn(b"Read the updated Studio page", gzip.decompress(changed.body))
        delta_headers = {**refresh_headers, studio_page.DELTA_HEADER: "1"}
        delta = self.request(studio_page.PAGE_PATH, headers=delta_headers)
        self.assertEqual((delta.status, delta.content_type, delta.headers["etag"]),
                         (200, studio_page.DELTA_MEDIA, changed.headers["etag"]))
        difference = cast(studio_cache.StudioDeltaPayload, json.loads(gzip.decompress(delta.body)))
        self.assertEqual(difference["base"], themed.headers["etag"])
        self.assertEqual(difference["removed"], [])
        self.assertNotIn("order", difference)
        self.assertEqual(difference["rows"].count('<tbody data-list-item'), 1)
        self.assertIn("Read the updated Studio page", difference["rows"])
        self.assertNotIn(stable.title, difference["rows"])
        self.assertIn(f'data-studio-etag="{html.escape(changed.headers["etag"], quote=True)}"', difference["shell"])
        full = self.request(studio_page.PAGE_PATH, headers={**delta_headers, "If-None-Match": 'W/"unknown"'})
        self.assertEqual((full.status, full.content_type, full.body), (200, changed.content_type, changed.body))
        older = self.request(studio_page.PAGE_PATH, headers={**delta_headers, "If-None-Match": etag})
        self.assertEqual((older.status, older.content_type, older.headers["etag"]),
                         (200, studio_page.DELTA_MEDIA, changed.headers["etag"]))
        older_delta = cast(studio_cache.StudioDeltaPayload, json.loads(gzip.decompress(older.body)))
        self.assertEqual(older_delta["base"], etag)
        self.assertEqual(older_delta["rows"], difference["rows"])
        current = self.request(studio_page.PAGE_PATH, headers={**delta_headers, "If-None-Match": changed.headers["etag"]})
        self.assertEqual((current.status, current.body, current.headers["etag"]), (304, b"", changed.headers["etag"]))
        with self.subTest(query="type=bug"):
            filtered_headers = {**delta_headers, "If-None-Match": filtered_etag}
            delta = self.request(filtered_path, headers=filtered_headers)
            self.assertEqual((delta.status, delta.content_type), (200, studio_page.DELTA_MEDIA))
            difference = cast(studio_cache.StudioDeltaPayload, json.loads(gzip.decompress(delta.body)))
            self.assertEqual(difference["base"], filtered_etag)
            self.assertIn('id="filter-type-bug" data-filter-value="bug" aria-pressed="true"', difference["shell"])
            self.assertEqual(difference["rows"].count('<tbody data-list-item'), 1)
            self.assertIn("Read the updated Studio page", difference["rows"])
            self.assertNotIn(stable.title, difference["rows"])
            current = self.request(filtered_path, headers={**filtered_headers, "If-None-Match": delta.headers["etag"]})
            self.assertEqual((current.status, current.body, current.headers["etag"]), (304, b"", delta.headers["etag"]))
            other_query = self.request(studio_page.PAGE_PATH, headers=filtered_headers)
            self.assertEqual((other_query.status, other_query.content_type), (200, changed.content_type))
        review = self.request(review_page.PAGE_PATH)
        self.assertEqual(review.status, 200)
        self.assertNotIn(b'<div data-page-top-controls>', review.body)
        with (patch.object(list_page, "render", side_effect=OSError("fixture read failed")),
              redirect_stderr(StringIO()) as log):
            # A Review publication can refresh the start query before this request.
            failed = self.request(studio_page.PAGE_PATH + "?q=uncached", headers=encoding)
        self.assertEqual(failed.status, 503)
        self.assertEqual(failed.headers.get("vary"), "Accept-Encoding")
        self.assertEqual(failed.headers.get("content-encoding"), "gzip")
        self.assertIn(b"The Studio page is not available.", gzip.decompress(failed.body))
        self.assertIn("review-links studio: fixture read failed", log.getvalue())

    def test_studio_reads_only_the_requested_closed_log(self) -> None:
        keeper, leaf = self.list_keeper_item("Check the last result")
        _, middle = self.list_keeper_item("Check the middle result")
        _, source = self.list_keeper_item("Check the first result")
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            _ = the_list.update(keeper.id, middle.id, {"related_to": (leaf.number,)}, source="morty")
            _ = the_list.update(keeper.id, source.id, {"related_to": (middle.number,)}, source="morty")
            _ = the_list.close(keeper.id, leaf.id, "The leaf log is complete.", source="morty")
            _ = the_list.close(keeper.id, middle.id, "The middle log is complete.", source="morty")
            with patch.object(list_page, "item_log", wraps=list_page.item_log) as render_log:
                page = self.request(studio_page.PAGE_PATH)
                self.assertEqual(page.status, 200)
                render_log.assert_not_called()
                self.assertNotIn(b'<div class="list-panel', page.body)
                self.assertIn(leaf.title.encode(), page.body)
                self.assertNotIn(b"The middle log is complete.", page.body)
                self.assertNotIn(b"The leaf log is complete.", page.body)
                query = urlencode({"item": f"{keeper.id}/{source.id}", "detail": "1"})
                source_detail = self.request(f"{studio_page.PAGE_PATH}?{query}")
                self.assertEqual(source_detail.status, 200, source_detail.body)
                rendered = [cast(list_page.ListRecord, call.args[0]).item.id for call in render_log.call_args_list]
                self.assertEqual(rendered, [source.id])
                self.assertIn(b'data-list-card-detail', source_detail.body)
                self.assertIn(middle.title.encode(), source_detail.body)
                self.assertNotIn(b"The middle log is complete.", source_detail.body)
                self.assertNotIn(b"The leaf log is complete.", source_detail.body)
                render_log.reset_mock()
                query = urlencode({"item-state": middle.id, "keeper": keeper.id})
                response = self.request(f"{studio_page.PAGE_PATH}?{query}")
                self.assertEqual(response.status, 200)
                rendered = [cast(list_page.ListRecord, call.args[0]).item.id for call in render_log.call_args_list]
                self.assertEqual(rendered, [middle.id])
                body = cast(list_page.SavedActionState, json.loads(response.body))
                self.assertIs(body.get("detail_closed"), True)
                detail = body.get("detail_html", "")
                self.assertIn("The middle log is complete.", detail)
                self.assertNotIn("The leaf log is complete.", detail)
                self.assertNotIn("<form", detail)

    def test_studio_closed_detail_shows_an_unread_answer_without_marking_it_read(self) -> None:
        keeper = self.configure_list_keeper()
        item = the_list.add(keeper.id, "Check the result", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        closed = the_list.close(keeper.id, item.id, "The report is retired.", source="nate")
        assert isinstance(item.updated, datetime)
        assert isinstance(closed.updated, datetime)
        question = question_record.Question("Q1", item.updated.isoformat(), "Which check passed?")
        path = list_records.folder(keeper.id) / f"{item.id}.md"
        fields = json.dumps(json.dumps([question_record.stored(question)]))
        _ = path.write_text(path.read_text().replace("\n---\n", f"\nquestions: {fields}\n---\n", 1))
        answer = "The page check passed."
        answered_at = closed.updated + timedelta(minutes=1)
        with (patch.object(staff, "caller_identity", return_value=keeper.current_session),
              patch.object(the_list, "now", return_value=answered_at),
              redirect_stdout(StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", question.question_id, "--text", answer]), 0)
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(list_records.unread_answer_ids(saved), frozenset({question.question_id}))
        stored = path.read_bytes()

        query = urlencode({"item-state": item.id, "keeper": keeper.id})
        response = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(response.status, 200)
        body = cast(list_page.SavedActionState, json.loads(response.body))
        self.assertIs(body.get("detail_closed"), True)
        self.assertEqual(body.get("unread_answer"), "true")
        detail = body.get("detail_html", "")
        self.assertIn(question.words, detail)
        self.assertIn(answer, detail)
        self.assertEqual(path.read_bytes(), stored)

    def test_studio_keeps_a_list_row_and_its_review_link_when_one_record_is_bad(self) -> None:
        case = self.review_fixture(changes=1)
        keeper = the_list.producer_id(staff.snapshot(), 'morty')
        open_item = the_list.add(keeper, 'Check the readable List item', owner=list_records.UnassignedOwner.NATE,
                                 source='nate', changes={})
        _ = the_list.link(keeper, open_item.id, ('page-owner/C1',), source='nate')
        damaged = the_list.add(keeper, 'Check the unreadable List item', owner=list_records.UnassignedOwner.NATE,
                               source='nate', changes={})
        path = list_records.folder(keeper) / f'{damaged.id}.md'
        original = path.read_bytes()
        _ = path.write_bytes(b'---\n\xff\n')
        with patch.object(self.server, 'root', case.root):
            self.assertFalse(self.server.publish_list_projections())
            response = self.request(studio_page.PAGE_PATH)
            updates = self.request(f'{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}')
            _ = path.write_bytes(original)
            self.assertTrue(self.server.publish_list_projections())
            repaired = self.request(studio_page.PAGE_PATH)
        self.assertEqual(response.status, 200)
        self.assertIn(open_item.title.encode(), response.body)
        self.assertNotIn(damaged.title.encode(), response.body)
        self.assertIn(f'Unavailable sources · List record {path.name}'.encode(), response.body)
        self.assertIn(b'data-retry-list-read>Retry</button>', response.body)
        self.assertEqual(updates.status, 200)
        self.assertIn(b'>page-owner/C1</a>', updates.body)
        self.assertIn(f'Unavailable sources · List record {path.name}'.encode(), updates.body)
        self.assertEqual(repaired.status, 200)
        self.assertIn(damaged.title.encode(), repaired.body)
        self.assertNotIn(b'<p data-list-source-failure', repaired.body)

    def test_index_repairs_run_again_only_after_a_change_of_their_files(self) -> None:
        keeper = self.configure_list_keeper()
        server = self.server
        directory = images.images_root(server.root)
        directory.mkdir(exist_ok=True)

        def tick() -> None:
            server.next_list_projection_check = server.next_code_check = 0
            serve.ReviewLinksServer.service_actions(server)
            for worker in (server.list_projection_repair, server.refusal_index_recovery, server.image_answer_recovery):
                if worker is not None:
                    worker.join(TEST_HANG_GUARD_SECS)
                    self.assertFalse(worker.is_alive())

        with (patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(the_list, "refresh_list_projections", wraps=the_list.refresh_list_projections) as list_index,
              patch.object(server.refusal_index, "maintain", wraps=server.refusal_index.maintain) as refusal_index,
              patch.object(images, "recover_answers", wraps=images.recover_answers) as image_answers):
            def runs() -> tuple[int, int, int]:
                before = list_index.call_count, refusal_index.call_count, image_answers.call_count
                tick()
                return (list_index.call_count - before[0], refusal_index.call_count - before[1],
                        image_answers.call_count - before[2])

            # The first repairs write their own index files, so the second repairs check these writes.
            tick()
            tick()
            self.assertEqual(runs(), (0, 0, 0))
            item = the_list.add(keeper.id, "A List item", owner=list_records.UnassignedOwner.NATE,
                                source="nate", changes={})
            self.assertEqual(runs()[0], 1)
            self.assertIn(f"{keeper.id}/{item.id}", server.delivered_draft_keys.keys)
            tick()
            self.assertEqual(runs(), (0, 0, 0))
            _ = (server.root / f"{change_routing.DELIVERY_PREFIX}{'0' * 64}").write_text("{}")
            self.assertEqual(runs(), (0, 1, 0))
            (directory / "new-answer").touch()
            self.assertEqual(runs(), (0, 0, 1))
            self.assertEqual(runs(), (0, 0, 0))

    def test_studio_top_priority_post_names_the_item_and_refuses_other_requests(self) -> None:
        morty, item = self.list_keeper_item("Make this the top item")
        _, closed = self.list_keeper_item("A closed item")
        record = [staff.StaffSnapshot((morty,))]

        def name_top_item(identity: staff.StaffId, top_item: staff.TopItem) -> staff.StaffRow:
            named = replace(morty, top_item=top_item)
            self.assertEqual(identity, morty.id)
            record[0] = staff.StaffSnapshot((named,))
            return named

        def current_record(*_arguments: object, **_options: object) -> staff.StaffSnapshot:
            return record[0]

        def fields(entry: list_records.ListItem) -> dict[str, str]:
            request = uuid4().hex
            return {"keeper": morty.id, "id": entry.id, "request": request,
                    "token": list_page.request_token(self.root, morty.id, entry.id, request),
                    "action": "top", "words": "", "until": ""}

        with (patch.object(staff, "snapshot", side_effect=current_record),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(staff, "set_producer_top_item", side_effect=name_top_item) as write):
            _ = the_list.close(morty.id, closed.id, "Done", source="nate")
            _ = self.post_kept(studio_page.PAGE_PATH, urlencode(fields(closed)), "Make top priority", "")
            self.assertEqual(list_records.load(morty.id, closed.id).state, list_records.ItemState.CLOSED)
            refusals = ((list_page.PAGE_PATH, {**fields(item), "token": "bad"}, "", 400),

                        (studio_page.PAGE_PATH, {**fields(item), "token": "bad"}, "", 400),
                        (studio_page.PAGE_PATH, fields(item), "https://elsewhere.invalid", 403))
            for path, body, origin, status in refusals:
                with self.subTest(path=path, id=body["id"], origin=origin):
                    self.assertEqual(self.post(path, urlencode(body), origin=origin)[0], status)
            with (patch.object(self.server, "verified_tailscale_address", ""),
                  patch.object(serve, "tailscale_ip", return_value="100.64.0.9")):
                self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode(fields(item)))[0], 403)
            write.assert_not_called()
            top = '<button name="action" value="top">Make top priority</button>'
            for path, redirected in ((studio_page.PAGE_PATH, False), (list_page.PAGE_PATH, True)):
                with self.subTest(path=path):
                    record[0] = staff.StaffSnapshot((morty,))
                    write.reset_mock()
                    refreshed = self.request(path)
                    if redirected:
                        self.assertEqual(refreshed.status, 303)
                        refreshed = self.request(refreshed.headers["location"])
                    self.assertEqual(refreshed.status, 200)
                    detail_query = urlencode({"item": f"{morty.id}/{item.id}", "detail": "1"})
                    detail = self.request(f"{path}?{detail_query}")
                    if redirected:
                        self.assertEqual(detail.status, 303)
                        detail = self.request(detail.headers["location"])
                    self.assertEqual(detail.status, 200, detail.body)
                    panel = re.search(r'<form method="post" data-feedback-form\b[^>]*>(.*?)</form>',
                                      detail.body.decode(), re.S)
                    assert panel is not None
                    self.assertIn(top, panel[1])
                    form = dict(re.findall(
                        r'<input type="hidden" name="(keeper|id|request|token)" value="([^"]+)">', panel[1]))
                    query = urlencode({"item-state": item.id, "keeper": morty.id})
                    state = self.request(f"{path}?{query}")
                    self.assertEqual(state.status, 200)
                    self.assertIn(top, cast(dict[str, str], json.loads(state.body))["detail_html"])
                    with patch.object(list_page, "records", side_effect=AssertionError("Make must not read the List")) as scan:
                        code, body = self.post(path, urlencode(form | {"action": "top", "words": "", "until": ""}))
                    scan.assert_not_called()
                    self.assertEqual(code, 200, body)
                    write.assert_called_once_with(morty.id, staff.TopItem(item.number))
                    response = cast(dict[str, str], json.loads(body))
                    self.assertEqual(response["state"], "saved")
                    self.assertNotIn("Make top priority", response["detail_html"])
                    link = html.escape(list_page.item_link(morty.id, item.number))
                    top_link = (f'<a class="list-top-link" data-record-jump href="{link}">'
                                + f'#{item.number} {item.title}</a>')
                    self.assertIn(top_link, response["top_band_html"])
                    state = self.request(f"{path}?{query}")
                    self.assertEqual(state.status, 200)
                    self.assertNotIn(top, cast(dict[str, str], json.loads(state.body))["detail_html"])
                    page = self.request(studio_page.PAGE_PATH).body.decode()
                    self.assertIn('<span class="list-top-mark" role="img" aria-label="Top priority"', page)
                    self.assertIn(top_link, page)

    def test_studio_remove_updates_both_producer_bands_after_reassignment(self) -> None:
        morty = self.configure_list_keeper()
        dwight = fixture_member("producer", name="dwight")
        item = the_list.add(morty.id, "Remove the reassigned item", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "deliver", return_value=None)):
            fields = self.studio_clear_form(morty.id, item) | {"action": "remove"}
            _ = the_list.update(morty.id, item.id, {"producer": dwight.id}, source="nate")
            _ = staff.set_producer_top_item(dwight.id, staff.TopItem(item.number))
            code, body = self.post(studio_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(code, 200, body)
            payload = cast(list_page.SavedActionState, json.loads(body))
            self.assertEqual(payload["item_state"], "Closed")
            self.assertNotIn("priority_bands", payload)
            snapshot = self.request(studio_page.PAGE_PATH)
            self.assertEqual(snapshot.status, 200, snapshot.body)
            self.assertNotIn(b'class="list-top-link"', snapshot.body)
            self.assertNotIn(b'class="list-top-mark"', snapshot.body)
            self.assertIn(b"No top priority item", snapshot.body)
            query = urlencode({"item-state": item.id, "keeper": morty.id, "park-request": fields["request"]})
            recovered = self.request(f"{studio_page.PAGE_PATH}?{query}")
            self.assertEqual(recovered.status, 200, recovered.body)
            readback = cast(list_page.SavedActionState, json.loads(recovered.body))
            self.assertIs(readback.get("remove_request_saved"), True)
            self.assertNotIn("priority_bands", readback)

    def test_studio_remove_confirms_the_close_with_an_unreadable_top_item(self) -> None:
        morty = self.configure_list_keeper()
        dwight = fixture_member("producer", name="dwight")
        top = the_list.add(morty.id, "Damaged top item", owner=list_records.UnassignedOwner.NATE,
                           source="nate", changes={})
        item = the_list.add(morty.id, "Remove another item", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = (list_records.folder(morty.id) / f"{top.id}.md").write_text("Invalid item\n", encoding="utf-8")
        _ = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
        fields = self.studio_clear_form(morty.id, item) | {"action": "remove"}
        _ = the_list.update(morty.id, item.id, {"producer": dwight.id}, source="nate")
        _ = staff.set_producer_top_item(morty.id, staff.TopItem(top.number))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "deliver", return_value=None)):
            code, body = self.post(studio_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(code, 200, body)
            saved = cast(list_page.SavedActionState, json.loads(body))
            self.assertEqual(saved.get("item_state"), "Closed")
            self.assertNotIn("priority_bands", saved)
            query = urlencode({"item-state": item.id, "keeper": morty.id, "park-request": fields["request"]})
            recovered = self.request(f"{studio_page.PAGE_PATH}?{query}")
            self.assertEqual(recovered.status, 200, recovered.body)
            readback = cast(list_page.SavedActionState, json.loads(recovered.body))
            self.assertIs(readback.get("remove_request_saved"), True)
            self.assertNotIn("priority_bands", readback)

    def test_studio_clear_replay_keeps_the_new_priority_on_the_same_item(self) -> None:
        morty = self.configure_list_keeper()
        item = the_list.add(morty.id, "Clear this priority", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            fields = self.studio_clear_form(morty.id, item)
            self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode(fields))[0], 200)
            newer = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
            self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode(fields))[0], 400)
        self.assertEqual(staff.by_id(morty.id), newer)

    def test_studio_remove_readback_reports_closed_without_a_receipt(self) -> None:
        morty = self.configure_list_keeper()
        dwight = fixture_member("producer", name="dwight")
        item = the_list.add(morty.id, "Close the reassigned item", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
        fields = self.studio_clear_form(morty.id, item)
        _ = the_list.update(morty.id, item.id, {"producer": dwight.id}, source="nate")
        _ = the_list.close(morty.id, item.id, "Done", source="nate")
        query = urlencode({"item-state": item.id, "keeper": morty.id, "park-request": fields["request"]})
        response = self.request(f"{studio_page.PAGE_PATH}?{query}")
        self.assertEqual(response.status, 200, response.body)
        saved = cast(dict[str, object], json.loads(response.body))
        self.assertEqual(saved["item_state"], "Closed")
        self.assertIs(saved["remove_request_saved"], False)
        self.assertNotIn("priority_bands", saved)
        self.assertNotIn(b'class="list-top-link"', self.request(studio_page.PAGE_PATH).body)

    def test_studio_clear_refuses_an_item_reassigned_after_render(self) -> None:
        morty = self.configure_list_keeper()
        dwight = fixture_member("producer", name="dwight")
        item = the_list.add(morty.id, "Reassign this item", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            fields = self.studio_clear_form(morty.id, item)
            _ = the_list.update(morty.id, item.id, {"producer": dwight.id}, source="nate")
            newer = staff.set_producer_top_item(dwight.id, staff.TopItem(item.number))
            kept = self.post_kept(studio_page.PAGE_PATH, urlencode(fields), "Clear top priority", fields["words"])
            self.assertIn("The producer changed", kept.reason)
            self.assertEqual(kept.producer, dwight.id)
        self.assertEqual(staff.by_id(dwight.id), newer)

    def test_studio_clear_priority_checks_the_signed_item_and_saves_without_delivery(self) -> None:
        morty = self.configure_list_keeper()
        item = the_list.add(morty.id, "Clear this priority", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        newer = the_list.add(morty.id, "New priority", owner=list_records.UnassignedOwner.NATE,
                             source="nate", changes={})
        item = the_list.mark_read(morty.id, item.id, source="nate")
        named = staff.set_producer_top_item(morty.id, staff.TopItem(item.number))
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            fields = self.studio_clear_form(morty.id, item) | {"words": "Leave these words in the form."}
            self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode(fields | {"token": "bad"}))[0], 400)
            old_request = uuid4().hex
            old_token = list_page.request_token(self.root, morty.id, item.id, old_request)
            self.assertEqual(self.post(studio_page.PAGE_PATH,
                                       urlencode(fields | {"request": old_request, "token": old_token}))[0], 400)
            self.assertEqual(staff.by_id(morty.id), named)
            code, body = self.post(studio_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(code, 200, body)
            response = cast(dict[str, object], json.loads(body))
            self.assertEqual(response["state"], "saved")
            self.assertIs(response["delivery_pending"], False)
            self.assertNotIn("delivery", response)
            self.assertIn('value="top">Make top priority', cast(str, response["detail_html"]))
            self.assertNotIn("priority_bands", response)
            self.assertIn(b"No top priority item", self.request(studio_page.PAGE_PATH).body)
            self.assertEqual(staff.by_id(morty.id), morty)
            self.assertEqual(list_records.load(morty.id, item.id), item)
            latest = staff.set_producer_top_item(morty.id, staff.TopItem(newer.number))
            self.assertEqual(self.post(studio_page.PAGE_PATH, urlencode(fields))[0], 400)
            self.assertEqual(staff.by_id(morty.id), latest)

    def test_studio_pictures_are_guarded_named_files_under_the_avatar_root(self) -> None:
        avatars = self.root.parent.resolve() / "studio-avatars"
        pictures = avatars / "all"
        pictures.mkdir(parents=True)
        picture = b"RIFF\x10\x00\x00\x00WEBPVP8 fixture"
        _ = (pictures / "01-64.webp").write_bytes(picture)
        _ = (pictures / "02-64.webp").write_bytes(b"x" * (studio_page.MAX_AVATAR_BYTES + 1))
        (pictures / "03-64.webp").symlink_to(self.outside)
        (avatars / "a898cb38-dbac-4751-b72b-d0b14ab9c38d").symlink_to(pictures, target_is_directory=True)
        _ = self.enterContext(patch.object(studio_page, "avatar_root", return_value=avatars))
        _ = self.enterContext(patch.object(self.server, "verified_tailscale_address", self.server.bound_address))
        served = self.request(f"{studio_page.AVATAR_PATH}/all/01-64.webp")
        self.assertEqual((served.status, served.content_type, served.body), (200, "image/webp", picture))
        self.assertEqual(served.headers["cache-control"], "max-age=86400")
        self.assertEqual(served.headers["x-content-type-options"], "nosniff")
        for name in ("all/01-32.webp", "all/1-64.webp", "all/04-64.webp", "all/02-64.webp", "all/03-64.webp",
                     "a898cb38-dbac-4751-b72b-d0b14ab9c38d/01-64.webp", "outside/01-64.webp",
                     "all/../all/01-64.webp", "all/01-64.webp/x", "all/01-64.png"):
            with self.subTest(name=name):
                self.assertEqual(self.request(f"{studio_page.AVATAR_PATH}/{name}").status, 404)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=TEST_HANG_GUARD_SECS)
        self.addCleanup(connection.close)
        connection.request("GET", f"{studio_page.AVATAR_PATH}/all/01-64.webp", headers={"Host": "elsewhere.invalid"})
        response = connection.getresponse()
        _ = response.read()
        self.assertEqual(response.status, 403)
        with (patch.object(self.server, "verified_tailscale_address", ""),
              patch.object(serve, "tailscale_ip", return_value="100.64.0.9")):
            self.assertEqual(self.request(f"{studio_page.AVATAR_PATH}/all/01-64.webp").status, 403)

    def test_studio_serves_published_review_links_and_counts_without_a_second_request(self) -> None:
        case = self.review_fixture(changes=1)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        snapshot = cache.get()
        change = next(item for item in snapshot.records.values() if item.type == review_items.ReviewType.CHANGE)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the published review", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, (change.key,), source="nate")
        footer = '<aside class="list-counts">2 questions</aside>'
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(list_page, "counts_strip", return_value=footer) as counts,
              patch.object(list_page, "read_linked_reviews", side_effect=AssertionError("The List read all reviews."))):
            encoding = {"Accept-Encoding": "gzip, br"}
            page = self.request(studio_page.PAGE_PATH, headers=encoding)
            self.assertEqual(page.status, 200)
            self.assertEqual(page.headers.get("content-encoding"), "gzip")
            markup = gzip.decompress(page.body)
            self.assertIn(b"Read the published review", markup)
            self.assertIn(b"1 change for you", markup)
            self.assertNotIn(b'data-list-counts-url=', markup)
            self.assertIn(footer.encode(), markup)
            etag = page.headers["etag"]
            refresh = self.request(studio_page.PAGE_PATH, headers={"If-None-Match": etag, studio_page.DELTA_HEADER: "1"})
            self.assertEqual((refresh.status, refresh.body, refresh.headers["etag"]), (304, b"", etag))
            counts.assert_called_once()
            counts.reset_mock()
            with patch.object(list_page, "records", side_effect=AssertionError("The counts request read the List.")):
                response = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_QUERY}",
                                        headers=encoding)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("content-encoding"), "gzip")
            self.assertEqual(gzip.decompress(response.body), page_frame.complete_detail(footer.encode()))
            counts.assert_called_once()

    def test_a_slow_linked_review_read_continues_after_202(self) -> None:
        reads = self.server.linked_review_reads
        path = f"{studio_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}"
        entered, release = threading.Event(), threading.Event()
        queries: list[str] = []

        def build(query: str) -> linked_review_reads.LinkedReviewAnswer:
            queries.append(query)
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise ValueError("The test did not release the read.")
            return linked_review_reads.LinkedReviewAnswer(b"read %d" % len(queries))

        limit = conf.read("review_links").whole("page_request_timeout_seconds")
        self.assertAlmostEqual(serve.ReviewLinksHandler.refresh_deadline(20), 20 + limit / 2)
        with patch.object(reads, "build", build):
            try:
                with patch.object(serve.ReviewLinksHandler, "refresh_deadline", return_value=0):
                    pending = self.request(path, headers={"X-Studio-Refresh": "new"})
                self.assertEqual((pending.status, pending.body), (202, b""))
                self.assertEqual(pending.headers["cache-control"], "no-store")
            finally:
                release.set()
            ready = self.request(path, headers={"X-Studio-Refresh": pending.headers["x-studio-refresh"]})
            self.assertEqual((ready.status, ready.body), (200, page_frame.complete_detail(b"read 1")))
            # A client without the header cannot continue a 202, so it waits for its own read.
            with patch.object(serve.ReviewLinksHandler, "refresh_deadline", return_value=0):
                plain = self.request(path)
            self.assertEqual((plain.status, plain.body), (200, page_frame.complete_detail(b"read 2")))
            # An answer of the user during the read can be missing from it, so the same request reads again.
            entered.clear()
            release.clear()
            try:
                with patch.object(serve.ReviewLinksHandler, "refresh_deadline", return_value=0):
                    pending = self.request(path, headers={"X-Studio-Refresh": "new"})
                self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                with self.server.studio_cache.saving():
                    pass
            finally:
                release.set()
            ready = self.request(path, headers={"X-Studio-Refresh": pending.headers["x-studio-refresh"]})
            self.assertEqual((ready.status, ready.body), (200, page_frame.complete_detail(b"read 4")))
        self.assertEqual(queries, [list_page.COUNTS_AND_LINKS_QUERY] * 4)

    def request_detail(self, item: str, *, copy: bool = False, headers: dict[str, str] | None = None) -> HttpReply:
        query = {"item": item, "detail": "1", **({"copy": "1"} if copy else {})}
        return self.request(f"{studio_page.PAGE_PATH}?{urlencode(query)}", headers=headers or {})

    def test_a_detail_copy_needs_no_wait_and_shows_each_save_of_the_user(self) -> None:
        keeper, item = self.list_keeper_item("Read the kept detail")
        key = f"{keeper.id}/{item.id}"
        forms = re.compile(rb'name="request" value="([0-9a-f]{32})')
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            first = self.request_detail(key, copy=True)
            self.assertEqual(first.status, 200)
            self.assertNotIn("x-detail-copy", first.headers)
            entered, release = threading.Event(), threading.Event()
            build = self.server.item_details.build

            def held(query: str) -> item_details.ItemDetail | item_details.MissingItem:
                entered.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise ValueError("The test did not release the read.")
                return build(query)

            with patch.object(self.server.item_details, "build", held):
                try:
                    with patch.object(serve.ReviewLinksHandler, "refresh_deadline", return_value=0):
                        pending = self.request_detail(key, headers={"X-Studio-Refresh": "new"})
                    self.assertEqual(pending.status, 202)
                    self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
                    copies = [self.request_detail(key, copy=True) for _ in range(2)]
                finally:
                    release.set()
                ready = self.request_detail(key, headers={"X-Studio-Refresh": pending.headers["x-studio-refresh"]})
            for reply in copies:
                self.assertEqual((reply.status, reply.headers["x-detail-copy"]), (200, "1"))
            replies = [first, *copies, ready]
            self.assertEqual(len({reply.headers["x-detail-revision"] for reply in replies}), 1)
            # Two devices never send the same form.
            values = [set(forms.findall(reply.body)) for reply in replies]
            self.assertTrue(all(values))
            self.assertEqual(len(set[bytes]().union(*values)), sum(map(len, values)))
            # A save on another item does not change this detail.
            with self.server.studio_cache.saving():
                pass
            self.assertIn("x-detail-copy", self.request_detail(key, copy=True).headers)
            # An old detail can miss the change of an agent, but not a save of the user.
            _ = self.request_detail(key)
            _ = the_list.update(keeper.id, item.id, {"next_step": "The agent step."}, source="morty")
            old = self.request_detail(key, copy=True)
            self.assertIn("x-detail-copy", old.headers)
            self.assertNotIn(b"The agent step.", old.body)
            with self.server.studio_cache.saving():
                _ = the_list.update(keeper.id, item.id, {"next_step": "The user step."}, source="nate")
            saved = self.request_detail(key, copy=True)
            self.assertNotIn("x-detail-copy", saved.headers)
            self.assertIn(b"The user step.", saved.body)
            self.assertEqual(self.request_detail(f"{keeper.id}/L999").status, 404)

    def test_a_slow_detail_writes_its_source_in_the_log(self) -> None:
        keeper, item = self.list_keeper_item("Log the slow detail")
        key = f"{keeper.id}/{item.id}"
        errors = StringIO()
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))), redirect_stderr(errors),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(item_details, "SLOW_DETAIL_SECONDS", -1)):
            _ = self.request_detail(key)
            _ = self.request_detail(key, copy=True)
        lines = [line for line in errors.getvalue().splitlines() if "Studio detail" in line]
        self.assertEqual(len(lines), 2, lines)
        read, copied = lines
        self.assertRegex(copied, r": \d+\.\d s, kept copy, load \d+$")
        head, before, steps, others, after = re.split(r": before the read |, (?=access)|; ", read)
        self.assertRegex(head, r": \d+\.\d s, disk, load \d+$")
        self.assertRegex(before, r"^\d+\.\d\d$")
        self.assertEqual(re.sub(r" \d+\.\d\d \(CPU \d+\.\d\d\)", "", steps),
                         "access, item file, kept records, names, changes, reviews, question, settings, links, plan,"
                         + " progress, sequence, change rows, text, page, release")
        self.assertRegex(others, r"^CPU of the other threads \d+\.\d\d$")
        self.assertRegex(after, r"^after the read \d+\.\d\d$")

    def test_a_go_from_an_old_detail_copy_on_a_withdrawn_ask_is_refused(self) -> None:
        morty, unit, item, _, _ = self.go_fixture()
        # Needs me shows a Go request, and the item detail shows an approval. Both use the same form and route.
        ask = the_list.add_ask(morty.id, item.id, kind=list_records.AskKind.APPROVAL, target=unit.id, what="Publish.",
                               why="It needs nate.", config=False, requester=morty.id, source="morty")
        key = f"{morty.id}/{item.id}"
        signature = list_page.signed_token(list_page.form_secret(self.root), morty.id, item.id,
                                           go_ledger.token_prefix(ask.ask_id))
        token = signature.encode()
        body = urlencode({"keeper": morty.id, "id": item.id, "ask": ask.ask_id, "token": signature,
                          "page": f"http://127.0.0.1:{self.port}{list_page.PAGE_PATH}"})
        self.assertTrue(token in self.request_detail(key).body, "The detail has the form of the ask.")
        _ = the_list.withdraw_ask(morty.id, item.id, ask.ask_id, "The merge is done.", caller=morty)
        old = self.request_detail(key, copy=True)
        self.assertIn("x-detail-copy", old.headers)
        self.assertTrue(token in old.body, "The old copy keeps the form.")
        # The server applies nothing and keeps a note of the press.
        note = self.post_kept(go_ledger.GO_PATH, body, "Approved", "")
        self.assertEqual((note.keeper, note.identity), (morty.id, item.id))
        self.assertEqual(self.go_ledger_records(), [])

    def test_list_applies_address_filters_before_javascript_runs(self) -> None:
        _ = self.add_list_filter_items()
        query = "?show=parked&producer=pa&q=parked"
        for path in (list_page.PAGE_PATH, studio_page.PAGE_PATH):
            with self.subTest(path=path):
                if path == list_page.PAGE_PATH:
                    redirect = self.request(path + query)
                    self.assertEqual(redirect.status, 303)
                    self.assertEqual(redirect.headers["location"], studio_page.PAGE_PATH + query)
                visible, chips = self.list_filter_markup(query)
                self.assertEqual(visible, ["1", "3"])
                self.assertEqual(chips["show", "all"], ("false", "2"))
                self.assertEqual(chips["show", "parked"], ("true", "2"))
                self.assertEqual(chips["show", "working"], ("false", "0"))
                self.assertEqual(chips["producer", "all"], ("false", "3"))
                self.assertEqual(chips["producer", "staff:pa"], ("true", "2"))
                self.assertEqual(chips["producer", "staff:pb"], ("false", "1"))
                self.assertEqual(chips["owner", "all"], ("true", "2"))

    def test_list_search_shows_a_parked_item_with_an_unread_answer_before_javascript_runs(self) -> None:
        morty = self.configure_list_keeper()
        item = the_list.add(morty.id, "Check the result", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={}, number=1)
        _ = the_list.park(morty.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        _ = the_list.add(morty.id, "Read the next result", owner=list_records.UnassignedOwner.NATE,
                         source="nate", changes={}, number=2)
        status = self.server.delivery_status
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=morty.current_session),
              redirect_stdout(StringIO())):
            question = list_records.PageRequest(uuid4().hex, "question", "Which check passed?")
            change_page.deliver(list_question_delivery.ask_question(morty.id, item.id, question, status), status)
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The gate passed."]), 0)

        visible, chips = self.list_filter_markup("?q=parked")
        self.assertEqual(visible, ["1"])
        self.assertEqual(chips["show", "answered"], ("false", "1"))
        self.assertEqual(chips["show", "parked"], ("false", "0"))

    def test_list_drops_a_missing_linked_item_before_counting(self) -> None:
        keeper = self.add_list_filter_items()
        missing = f"{keeper}/L99"
        for keys, expected, all_count in (
                ([missing], ["4", "5"], "5"), ([missing, f"{keeper}/L4"], ["4"], "1")):
            with self.subTest(keys=keys):
                query = urlencode({"show": "new", "key": keys, "item": missing}, doseq=True)
                visible, chips = self.list_filter_markup("?" + query)
                self.assertCountEqual(visible, expected)
                self.assertEqual(chips["show", "all"], ("false", all_count))
                self.assertEqual(chips["show", "new"], ("true", str(len(expected))))

    def test_list_without_a_query_keeps_the_plain_rows_and_counts(self) -> None:
        _ = self.add_list_filter_items()
        visible, chips = self.list_filter_markup()
        self.assertCountEqual(visible, ["1", "2", "3", "4", "5"])
        for group in ("owner", "producer", "show"):
            self.assertEqual(chips[group, "all"], ("true", "5"))
        self.assertEqual(chips["show", "parked"], ("false", "3"))
        self.assertEqual(chips["show", "new"], ("false", "2"))

    def test_change_page_logs_unrouted_rows_without_sending_an_alert(self) -> None:
        change_routing.set_unrouted_alert_policy(change_routing.UnroutedAlertPolicy.LOG_ONLY)
        case = self.unrouted_change_fixture()
        listing = case.fixture.review_list
        folder = case.root / 'z12345'
        folder.mkdir()
        manifest: change_page.PageManifest = {"review_list": str(listing), "production": str(case.fixture.production),
                                              "rows": ["C1"], "token": "test-token"}
        _ = (folder / change_page.MANIFEST).write_text(json.dumps(manifest), encoding='utf-8')
        with (production_staff_record(), patch.object(self.server, 'root', case.root),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(change_routing, 'configured_lists_directory', return_value=listing.parent),
              patch.object(unrouted_alert, 'notify') as notify, redirect_stderr(StringIO()) as errors):
            response = self.request('/z12345/changes.html')
            self.assertEqual(response.status, 200, response.body)
            self.assertNotIn(b'<dt>change:</dt>', response.body)
            self.assertIn('no staff record for unrouted-fixture-owner (change page-owner/C1)', errors.getvalue())
            notify.assert_not_called()

    def test_review_build_logs_unrouted_rows_without_sending_an_alert(self) -> None:
        change_routing.set_unrouted_alert_policy(change_routing.UnroutedAlertPolicy.LOG_ONLY)
        case = self.unrouted_change_fixture()
        listing = case.fixture.review_list
        with (production_staff_record(),
              patch.object(change_routing, 'configured_lists_directory', return_value=listing.parent),
              patch.object(unrouted_alert, 'notify') as notify, redirect_stderr(StringIO()) as errors):
            snapshot = review_page.build_snapshot(case.root)
            self.assertIn('page-owner/C1', snapshot.records)
            self.assertIn('no staff record for unrouted-fixture-owner (change page-owner/C1)', errors.getvalue())
            notify.assert_not_called()

    def test_studio_detail_logs_unrouted_rows_without_sending_an_alert(self) -> None:
        change_routing.set_unrouted_alert_policy(change_routing.UnroutedAlertPolicy.LOG_ONLY)
        case = self.unrouted_change_fixture()
        listing = case.fixture.review_list
        keeper = self.configure_list_keeper().id
        item = the_list.add(keeper, 'Read the unrouted change', owner=list_records.UnassignedOwner.NATE,
                            source='nate', changes={})
        item = the_list.link(keeper, item.id, ('page-owner/C1',), source='nate')
        with (production_staff_record(), patch.object(self.server, 'root', case.root),
              patch.object(self.server, 'delivery_status', case.status),
              patch.object(self.server, 'list_review_records', return_value={}),
              patch.object(change_routing, 'configured_lists_directory', return_value=listing.parent),
              patch.object(unrouted_alert, 'notify') as notify, redirect_stderr(StringIO()) as errors):
            detail = self.studio_detail(keeper, item)
            self.assertIn(b'>unrouted/C1</a>', detail.body)
            self.assertIn('no staff record for unrouted-fixture-owner (change page-owner/C1)', errors.getvalue())
            notify.assert_not_called()

    def test_cli_default_sends_one_unrouted_row_alert(self) -> None:
        case = self.unrouted_change_fixture()
        listing = case.fixture.review_list
        with (production_staff_record(),
              patch.object(change_routing, 'configured_lists_directory', return_value=listing.parent),
              patch.object(unrouted_alert, 'notify') as notify):
            queue = change_review.change_queue(listing, change_review.WholeReviewList.ALL_ROWS)
            self.assertEqual([entry.item['#'] for entry in queue.entries], ['unrouted/C1'])
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[1], 'page-owner')
            self.assertEqual(notify.call_args.args[2]['#'], 'C1')

    def test_list_reads_a_change_missing_from_a_partial_review_snapshot(self) -> None:
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the omitted review", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, (change.key,), source="nate")
        with patch.dict(os.environ, {"NEXT_STATE_DIR": str(self.root / "fixture-next")}):
            # A bad delivery record omits only its change from the snapshot.
            delivery = change_routing.delivery_path(case.root, case.fixture.review_list, "C1")
            self.assertFalse(delivery.exists())
            _ = delivery.write_text("invalid JSON", encoding="utf-8")
            cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
            self.assertNotIn(change.key, cache.get().records)
            # The List reads the change from disk, where its record is readable again.
            delivery.unlink()
            with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
                  patch.object(self.server, "delivery_status", case.status), patch.object(list_page, "deliver"),
                  patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
                page = self.request(studio_page.PAGE_PATH)
                self.assertEqual(page.status, 200)
                self.assertIn(b"Checking linked reviews", page.body)
                self.assertNotIn(b"Reviews done", page.body)
                read.assert_not_called()
                self.assertNotIn(b'?counts=1', page.body)
                self.assertIn(f'?{list_page.LINKS_QUERY}'.encode(), page.body)
                with patch.object(list_page, "counts_strip", side_effect=AssertionError("Links read the counts.")):
                    updates = self.request(f"{studio_page.PAGE_PATH}?{list_page.LINKS_QUERY}")
                read.assert_called_once()
                request = uuid4().hex
                fields = {"keeper": owner, "id": item.id, "request": request, "words": "Which check passed?",
                          "until": "", "token": list_page.request_token(case.root, owner, item.id, request),
                          "action": "question"}
                read.reset_mock()
                status, body = self.post(list_page.PAGE_PATH, urlencode(fields))
                self.assertEqual(status, 200)
                read.assert_called_once()
                recovery = urlencode({"item-state": item.id, "keeper": owner})
                read.reset_mock()
                recovered = self.request(f"{list_page.PAGE_PATH}?{recovery}")
                self.assertEqual(recovered.status, 200)
                read.assert_called_once()
                for source, response in (("action", body), ("recovery", recovered.body)):
                    with self.subTest(source=source):
                        saved = cast(list_page.SavedActionState, json.loads(response))
                        self.assertEqual(saved["waiting_for_answer"], "true")
                        panel = saved.get("waiting_details_html", "")
                        self.assertIn("1 change for you", saved.get("review_summary_html", ""))
                        self.assertIn("1 change for you", panel)
                        self.assertIn(f">{change.id}</a>", panel)
                        self.assertNotIn(list_page.REVIEW_UNAVAILABLE, panel)
            self.assertEqual(updates.status, 200)
            self.assertIn(b"1 change for you", updates.body)

    def test_closed_rows_read_the_status_of_their_reviews_from_their_own_address(self) -> None:
        _ = self.review_fixture(changes=1)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Closed work", owner=list_records.UnassignedOwner.NATE, source="nate", changes={})
        _ = the_list.link(owner, item.id, (f"proposal/{self.root / 'removed proposal.md'}",), source="nate")
        _ = the_list.close(owner, item.id, "The work is complete.", source="nate")
        with patch.object(list_page, "counts_strip", side_effect=AssertionError("The Closed rows read the counts.")):
            updates = self.request(f"{studio_page.PAGE_PATH}?{list_page.CLOSED_REVIEWS_QUERY}")
        self.assertEqual(updates.status, 200)
        self.assertIn(f'data-list-review-key="{owner}/{item.id}"'.encode(), updates.body)
        self.assertIn(b"<span data-list-review-summary>Reviews done</span>", updates.body)

    def test_studio_reuses_linked_review_projection_until_a_source_changes(self) -> None:
        case = self.review_fixture(changes=1)
        members = staff.snapshot()
        change, = list_page.read_linked_reviews(case.root, members=members)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the linked review", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, (change.key,), source="nate")
        path = f"{studio_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}"
        disk = list_page.LinkedReviewRead.FROM_DISK
        with (patch.object(self.server, "root", case.root),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(self.server, "list_review_records", return_value=disk),
              patch.object(review_items, "change_items", wraps=review_items.change_items) as changes,
              patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
            cold = self.request(path)
            self.assertEqual(cold.status, 200)
            self.assertIn(b"1 change for you", cold.body)
            changes.assert_called_once()
            self.assertEqual(self.request(path).body, cold.body)
            read.assert_called_once()
            delivery = change_routing.delivery_path(case.root, case.fixture.review_list, "C1")
            _ = delivery.write_text(json.dumps({"validation": {"attempt": "recorded", "state": "pending",
                                                               "feedback": "Check it"}}), encoding="utf-8")
            fresh = self.request(path)
            self.assertEqual(fresh.status, 200)
            self.assertEqual(read.call_count, 2)
            self.assertNotEqual(fresh.body, cold.body)
        expected = list_page.render_review_updates(case.root, staff.snapshot(), disk).encode()
        self.assertEqual(fresh.body, page_frame.complete_detail(expected))

    def test_studio_checks_published_review_sources_before_reusing_links(self) -> None:
        case = self.review_fixture(changes=1)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        change = next(item for item in cache.get().records.values() if item.type == review_items.ReviewType.CHANGE)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the linked review", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, (change.key,), source="nate")
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        path = f"{studio_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}"
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
            first = self.request(path)
            self.assertEqual(first.status, 200)
            self.assertIn(b"1 change for you", first.body)
            read.assert_not_called()
            delivery = change_routing.delivery_path(case.root, case.fixture.review_list, "C1")
            _ = delivery.write_text(json.dumps({"validation": {"attempt": "recorded", "state": "pending",
                                                               "feedback": "Check it"}}), encoding="utf-8")
            second = self.request(path)
            self.assertEqual(second.status, 200)
            self.assertNotEqual(second.body, first.body)
            read.assert_called_once()

    def test_studio_review_version_stays_after_a_rebuild_with_no_change(self) -> None:
        case = self.review_fixture(changes=1)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        version = cache.get().version
        self.assertEqual(review_page.build_snapshot(case.root).version, version)

    def test_studio_review_dialog_uses_the_linked_question_copy(self) -> None:
        case = self.review_fixture()
        keeper, identity, key, current, _ = case.linked_question_copies()
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), current.path)
        entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
        detail = list_page.render_item_detail(case.root, entry, status=case.status, review_records=snapshot.records)
        self.assertIn(b'1 review for you', detail)
        link = re.search(rb'<a href="([^"]+)" data-list-review-card', detail)
        assert link is not None
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            dialog = self.request(html.unescape(link[1].decode()))
            normal = self.request(review_page.card_url(key, studio_question=True))
        self.assertEqual(dialog.status, 200)
        self.assertIn(b'Current question copy', dialog.body)
        self.assertNotIn(b'Archived question copy', dialog.body)
        self.assertIn(b'<form method="post" data-review-form', dialog.body)
        self.assertEqual(normal.status, 200)
        self.assertIn(b'Current question copy', normal.body)
        self.assertIn(b'<form method="post" data-review-form', normal.body)

    def test_pasted_review_key_keeps_the_archive_shown_in_list_detail(self) -> None:
        case = self.review_fixture()
        keeper, identity, key, current, archive = case.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), archive)
        archive.unlink()
        address = f'{keeper}/{identity}'
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            detail = self.request(studio_page.PAGE_PATH + '?' + urlencode(
                {'item': address, 'version-card': '1', 'detail': '1'}))
            dialog = self.request(review_page.card_url(key, studio_question=True) + '&' + urlencode({'list-item': address}))
        self.assertEqual(detail.status, 200)
        self.assertIn(b'Reviews done', detail.body)
        self.assertEqual(dialog.status, 200)
        self.assertIn(b'Archived question copy', dialog.body)
        self.assertNotIn(b'Current question copy', dialog.body)

    def test_studio_and_full_review_card_use_the_same_closed_copy(self) -> None:
        case = self.review_fixture()
        keeper, identity, key, current, archive = case.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        self.assertNotIn(key, snapshot.records)
        self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), archive)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            detail = self.request(studio_page.PAGE_PATH + '?' + urlencode({'item': f'{keeper}/{identity}', 'detail': '1'}))
            self.assertEqual(detail.status, 200)
            link = re.search(rb'<a href="([^"]+)" data-list-review-card', detail.body)
            assert link is not None
            studio = self.request(html.unescape(link[1].decode()))
            review = self.request(review_page.card_url(key))

        for reply in (studio, review):
            self.assertEqual(reply.status, 200)
            self.assertIn(b'Archived question copy', reply.body)
            self.assertNotIn(b'Current question copy', reply.body)

    def test_studio_question_dialog_keeps_actions_when_a_completed_copy_has_a_list_move(self) -> None:
        case = self.review_fixture()
        _, identity, key, current, archive = case.linked_question_copies()
        completed = update_registration.read_question_record(archive)
        move = review_events.ReviewLog(completed.parsed_snapshot().since, 'nate',
                                      f'moved to List item {identity.removeprefix("L")}')
        update_registration.write_question_record(
            replace(completed, item={**completed.item, 'review_log': review_events.encode((move,))}))

        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        selected = snapshot.list_detail_records[key]
        self.assertEqual(review_items.source_path(selected), current.path)
        self.assertEqual(review_items.source_path(snapshot.records[key]), current.path)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            dialog = self.request(list_page.review_card_url(selected))
        self.assertEqual(dialog.status, 200)
        self.assertIn(b'Current question copy', dialog.body)
        self.assertNotIn(b'Archived question copy', dialog.body)
        self.assertIn(b'<form method="post" data-review-form', dialog.body)

    def test_studio_investigation_dialog_keeps_actions_when_a_completed_copy_has_a_list_destination(self) -> None:
        case = self.review_fixture()
        owner = case.fixture.unit.id
        keeper = fixture_member('producer', name='morty').id
        report = investigation.write_record(owner, 'Open investigation copy', 'Why did it stop?',
                                            waiting_why='The owner must complete the investigation.')
        with patch.object(answer_sources, 'file_saved_investigation'):
            _ = investigation.answer(owner, report.id, 'The cause is known.')
        key = review_items.investigation_record_key(report)
        item = the_list.add(keeper, 'Review the investigation', owner=owner, source='test', changes={})
        _ = the_list.link(keeper, item.id, (key,), source='test')
        path = investigation.review_record_path(owner, report.id)
        opened = path.read_bytes()
        _ = investigation.mark_read(owner, report.id)
        _ = investigation.file_on_list(path, lambda _: list_destination.ListDestination(keeper, item.number))
        archive = path.parent / 'archive' / 'completed.md'
        archive.parent.mkdir()
        _ = archive.write_bytes(path.read_bytes().replace(report.title.encode(), b'Completed investigation copy', 1))
        _ = path.write_bytes(opened)

        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        selected = snapshot.list_detail_records[key]
        self.assertEqual(review_items.source_path(selected), path)
        self.assertEqual(review_items.source_path(snapshot.records[key]), path)
        self.assertFalse(review_items.on_list(snapshot.records[key]))
        url = list_page.review_card_url(selected)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            dialog = self.request(url)
        self.assertEqual(dialog.status, 200)
        self.assertIn(b'Open investigation copy', dialog.body)
        self.assertNotIn(b'Completed investigation copy', dialog.body)
        self.assertTrue(b'<form method="post" data-review-form' in dialog.body, 'The open copy needs a form.')

    def test_list_report_renders_answer_and_attachment_from_its_resolved_copy(self) -> None:
        from scripts.review_links.test_review_submissions import PNG, request

        case = self.review_fixture()
        keeper = fixture_member('producer', name='morty').id
        owner = keeper
        viewport = new_item_dialog.PageViewport(1440, 900, True)
        state = new_item_dialog.BugPageState('/console/review.html', viewport, None, (), (), '', True, 'Review')
        png = base64.b64decode(PNG)
        saved = review_submissions.submit(replace(request(recipient=owner), page_state=state),
                                          screenshot=new_item_dialog.PageScreenshot(png, viewport))
        native = saved.record
        assert isinstance(native, investigation.Investigation)
        open_bytes = saved.path.read_bytes()
        scope = new_item_dialog.read_submission_key(saved.key)
        self.assertTrue(investigation.answer_submission(
            saved.path, scope, 'The selected report has this answer.', saved.owner, owner=owner))
        _ = investigation.mark_read(owner, native.id)
        archive = saved.path.parent / 'archive' / saved.path.name
        archive.parent.mkdir()
        _ = archive.write_bytes(re.sub(rb'(?m)^review_submission: [^\r\n]*\r?\n', b'', open_bytes)
                                .replace(native.filed.encode(), b'2025-01-01T12:00:00+00:00', 1))
        key = review_items.investigation_record_key(native)
        report = list_records.ListReport(list_records.ReportKind.BUG, key, 'Read the report evidence.', native.submission_scope)
        destination = the_list.file_report(keeper, report, native.title, owner=owner, producer=keeper,
                                           unit='', source='test')
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        self.assertEqual(review_items.source_path(snapshot.records[key]), archive)
        selected = snapshot.list_detail_records[review_page.ListReportReview(key, native.submission_scope)]
        self.assertEqual(review_items.source_path(selected), saved.path)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache),
              patch.object(serve, 'tailscale_ip', return_value='127.0.0.1')):
            detail = self.request(studio_page.PAGE_PATH + '?' + urlencode(
                {'item': f'{keeper}/L{destination.number}', 'version-card': '1', 'detail': '1'}))
            self.assertEqual(detail.status, 200)
            self.assertIn(b'The selected report has this answer.', detail.body)
            match = re.search(r'<img src="(/console/review/attachment\?[^"]+)"', detail.body.decode())
            self.assertIsNotNone(match)
            assert match is not None
            url = html.unescape(match[1])
            self.assertEqual(self.request(url), HttpReply(200, 'image/png', png))
            self.assertEqual(parse_qs(urlsplit(url).query)['list-copy'], [review_page.list_review_copy(selected)])

    def test_scoped_report_and_ordinary_link_keep_their_own_review_copies(self) -> None:
        from scripts.review_links.test_review_submissions import request

        case = self.review_fixture()
        keeper = fixture_member('producer', name='morty').id
        saved = review_submissions.submit(request(recipient=keeper))
        native = saved.record
        assert isinstance(native, investigation.Investigation)
        key = review_items.investigation_record_key(native)
        archive = saved.path.parent / 'archive' / saved.path.name
        archive.parent.mkdir()
        _ = archive.write_bytes(re.sub(rb'(?m)^review_submission: [^\r\n]*\r?\n', b'', saved.path.read_bytes())
                                .replace(native.filed.encode(), b'2027-01-01T12:00:00+00:00', 1))
        report = list_records.ListReport(list_records.ReportKind.BUG, key, 'Read the report evidence.', native.submission_scope)
        destination = the_list.file_report(keeper, report, native.title, owner=keeper, producer=keeper,
                                           unit='', source='test')
        reported = list_records.load(keeper, f'L{destination.number}')
        ordinary = the_list.add(keeper, 'Read the ordinary link', owner=keeper, source='test', changes={})
        ordinary = the_list.link(keeper, ordinary.id, (key,), source='test')
        snapshot = review_page.build_snapshot(case.root)
        for records in (list_page.LinkedReviewRead.FROM_DISK, snapshot.records):
            with self.subTest(records='disk' if records is list_page.LinkedReviewRead.FROM_DISK else 'published'):
                batch = list_page.linked_review_rows(case.root, snapshot.members, records, (reported, ordinary))
                for row, item, path in zip(batch, (reported, ordinary), (saved.path, archive), strict=True):
                    single = list_page.linked_reviews(case.root, snapshot.members, records, item)
                    self.assertEqual(review_items.source_path(row[key]), path)
                    self.assertEqual(row, single)
                    link = review_page.ListReviewLink(key, review_page.list_review_copy(row[key]))
                    self.assertEqual(review_items.source_path(snapshot.resolve_list_link(case.root, link)), path)

    def test_studio_actions_check_the_open_investigation_selected_for_a_report(self) -> None:
        from scripts.review_links.test_review_submissions import request

        case = self.review_fixture()
        keeper = fixture_member('producer', name='morty').id
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=keeper))
        native = saved.record
        assert isinstance(native, investigation.Investigation)
        key = review_items.investigation_record_key(native)
        archive = saved.path.parent / 'archive' / saved.path.name
        archive.parent.mkdir()
        _ = archive.write_bytes(re.sub(rb'(?m)^review_submission: [^\r\n]*\r?\n', b'', saved.path.read_bytes())
                                .replace(native.filed.encode(), b'2027-01-01T12:00:00+00:00', 1)
                                .replace(native.title.encode(), b'Other open copy', 1))
        report = list_records.ListReport(list_records.ReportKind.BUG, key, 'Read the report evidence.', native.submission_scope)
        destination = the_list.file_report(keeper, report, native.title, owner=keeper, producer=keeper,
                                           unit='', source='test')
        item = the_list.add(keeper, 'Read the ordinary link', owner=keeper, source='test', changes={})
        item = the_list.link(keeper, item.id, (key,), source='test')
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        self.assertEqual(review_items.source_path(snapshot.records[key]), archive)
        selected = snapshot.list_detail_records[review_page.ListReportReview(key, native.submission_scope)]
        address = f'{keeper}/L{destination.number}'
        url = list_page.review_card_url(selected) + '&' + urlencode({'list-item': address})
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status)):
            dialog = self.request(url)
            self.assertEqual(dialog.status, 200)
            self.assertNotIn(b'Other open copy', dialog.body)
            match = re.search(rb'<form method="post" data-review-form.*?</form>', dialog.body, re.DOTALL)
            self.assertIsNotNone(match)
            assert match is not None
            inputs = re.finditer(rb'<input type="hidden" name="([^"]+)" value="([^"]*)"', match[0])
            fields = {entry[1].decode(): html.unescape(entry[2].decode()) for entry in inputs}
            self.assertEqual(fields['list_item'], address)
            fields.update(outcome='read', feedback='')
            before = archive.read_bytes()
            note = self.post_kept(review_page.PAGE_PATH, urlencode(fields | {'list_item': f'{keeper}/{item.id}'}), 'Mark read', '')
            self.assertEqual((note.keeper, note.identity), (keeper, item.id))
            self.assertEqual(investigation.read_review_record(saved.path).state, investigation.InvestigationState.OPEN)
            status, body = self.post(review_page.PAGE_PATH, urlencode(fields))
            self.assertEqual(status, 200, body)
            marked = investigation.read_review_record(saved.path)
            self.assertEqual(marked.state, investigation.InvestigationState.READ)
            self.assertIn(review_actions.superseded_words('read'), [event.words for event in marked.log])
            self.assertEqual(archive.read_bytes(), before)
            fresh = cache.get()
            self.assertEqual(fresh.list_detail_records[review_page.ListReportReview(key, native.submission_scope)].state,
                             review_items.ReviewState.DONE)
            self.assertEqual(review_items.source_path(fresh.list_detail_records[key]), archive)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Studio save test.")
    def test_studio_review_refusal_keeps_words_when_the_selected_copy_changes(self) -> None:
        case = self.review_fixture()
        keeper, identity, key, current, archive = case.linked_question_copies()
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        address = f'{keeper}/{identity}'
        copy = snapshot.list_detail_records[key]
        self.assertEqual(review_items.source_path(copy), current.path)
        url = list_page.review_card_url(copy) + '&' + urlencode({'list-item': address})
        self.server.verified_tailscale_address = self.server.bound_address
        browser = shared_chrome(self)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache),
              patch.object(self.server, 'delivery_status', case.status), capture_sender('send_to_staff') as sent):
            browser.navigate(f'http://127.0.0.1:{self.port}{url}')
            words = 'Keep these words after the copy changes.'
            _ = browser.command('Runtime.evaluate', {'expression': r"""
 const heldReply=Promise.withResolvers();
 const selectedForm=document.querySelector('[data-review-form]');
 const draft=selectedForm.elements.feedback;
 draft.value=WORDS;
 draft.dispatchEvent(new InputEvent('input',{bubbles:true}));
""".replace('WORDS', json.dumps(words))}, browser.session)
            opened = update_registration.read_question_record(archive)
            update_registration.write_question_record(replace(opened, status='open'))
            update_registration.write_question_record(replace(current, status='closed'))
            fresh, _ = cache.publish_record(snapshot, key)
            self.assertEqual(review_items.source_path(fresh.list_detail_records[key]), archive)
            before = (current.path.read_bytes(), archive.read_bytes())
            result = browser.command('Runtime.evaluate', {'awaitPromise': True, 'returnByValue': True,
                'expression': r"""
(async()=>{
 const fetchBefore=window.fetch;
 const result=new Promise(resolve=>{
  window.fetch=async(...args)=>{
   const response=await fetchBefore(...args);
   if(response.headers.get('Content-Type')?.includes('application/json')){
    const reply=await response.clone().json();
    if(reply.kept || !response.ok){
     resolve([response.status,reply.applied,reply.words_saved]);
     await heldReply.promise;
    }
   }
   return response;
  };
 });
 selectedForm.querySelector('button[value="answer"]').click();
 return await result;
})()
"""}, browser.session)
            self.assertNotIn('exceptionDetails', result, result)
            value = cast(dict[str, object], result['result']).get('value')
            self.assertEqual(value, [200, False, True])
            # The page reloads when it gets the saved reply, so the test releases the reply and waits for that load.
            browser.loaded.clear()
            _ = browser.command('Runtime.evaluate', {'expression': 'heldReply.resolve()'}, browser.session)
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while not browser.loaded:
                _ = browser.read(deadline)
            self.assertEqual((current.path.read_bytes(), archive.read_bytes()), before)
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], list_records.load(keeper, identity).producer)
            self.assertIn(words, cast(str, sent.call_args.args[2]))
            saved = list_records.load(keeper, identity)
            feedback, = (row for row in the_list.feedback_requests(saved).values() if row.action == "not-applied")
            self.assertEqual((feedback.form_words, feedback.recipient), (words, saved.producer))

    def test_studio_and_full_review_card_load_attachments_from_the_same_copy(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        _, _, key, current, archive = case.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        image = new_item_dialog.ImageReference('a123456789ab', 'image.png')
        screenshot = review_submissions.PAGE_SCREENSHOT
        origin = new_item_dialog.ReviewSubmission('archived-question', 'archived', new_item_dialog.NoEvidence(),
            (image, screenshot),
            page_state=new_item_dialog.BugPageState('/console/review.html', None, None, (), (), '', True, 'Review'))
        archived = update_registration.read_question_record(archive)
        update_registration.write_question_record(
            replace(archived, item={**archived.item, 'review_submission': new_item_dialog.stored_submission(origin)}),
            assign_id=True)
        png = base64.b64decode(PNG)
        for reference in origin.images:
            path = review_submissions.image_folder(origin) / reference.id / reference.file
            path.parent.mkdir(parents=True)
            _ = path.write_bytes(png)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        linked = cache.get().list_detail_records[key]
        self.assertEqual(review_items.source_path(linked), archive)
        copy = review_page.list_review_copy(linked)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache),
              patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'),
              patch.object(review_items, 'read', wraps=review_items.read) as read):
            dialog = self.request(review_actions.studio_card_url(key) + '&' + urlencode({'list-copy': copy}))
            self.assertEqual(dialog.status, 200)
            matches = re.finditer(r'<img [^>]*src="(/console/review/attachment\?[^"]+)"', dialog.body.decode())
            links = [match[1] for match in matches]
            self.assertEqual(len(links), 2)
            for link in links:
                url = html.unescape(link)
                self.assertEqual(self.request(url), HttpReply(200, 'image/png', png))
                self.assertEqual(parse_qs(urlsplit(url).query)['list-copy'], [copy])
            review = self.request(review_page.card_url(key))
            self.assertEqual(review.status, 200)
            for reference in origin.images:
                url = review_page.attachment_url(key, reference)
                self.assertIn(f'src="{url}"'.encode(), review.body)
                self.assertEqual(self.request(html.unescape(url)), HttpReply(200, 'image/png', png))
            wrong_copy = html.unescape(review_page.attachment_url(key, image)) + '&list-copy=' + '0' * 20
            self.assertEqual(self.request(wrong_copy).status, 404)
            read.assert_not_called()

    def test_studio_review_dialog_keeps_actions_after_an_edit_to_the_linked_file(self) -> None:
        case = self.review_fixture()
        _, _, key, current, archived = case.linked_question_copies()
        archived.unlink()
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        initial = cache.get()
        copy = review_page.list_review_copy(initial.list_detail_records[key])
        current = replace(current, item={**current.item, 'text': 'First edit to the current copy'})
        update_registration.write_question_record(current)
        partial, _ = cache.publish_record(initial, key)
        self.assertEqual(review_page.list_review_copy(partial.list_detail_records[key]), copy)
        self.assertEqual(review_page.list_review_copy(partial.records[key]), copy)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            url = review_actions.studio_card_url(key) + '&' + urlencode({'list-copy': copy})
            dialog = self.request(url)
            self.assertEqual(dialog.status, 200)
            self.assertIn(b'<form method="post" data-review-form', dialog.body)
            self.assertIn(b'First edit to the current copy', dialog.body)
            update_registration.write_question_record(
                replace(current, item={**current.item, 'text': 'Second edit to the current copy'}))
            refreshed = self.request(url)
            self.assertEqual(refreshed.status, 200)
            self.assertIn(b'<form method="post" data-review-form', refreshed.body)
            self.assertIn(b'Second edit to the current copy', refreshed.body)

    def test_studio_review_dialog_loads_a_screenshot_before_publication(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        case = self.review_fixture()
        _, _, key, current, archive = case.linked_question_copies()
        archive.unlink()
        origin = new_item_dialog.ReviewSubmission('current-question', 'current', new_item_dialog.NoEvidence(), (),
            page_state=new_item_dialog.BugPageState('/console/review.html', None, None, (), (), '', True, 'Review'))
        update_registration.write_question_record(
            replace(current, item={**current.item, 'review_submission': new_item_dialog.stored_submission(origin)}),
            assign_id=True)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        copy = review_page.list_review_copy(snapshot.list_detail_records[key])
        screenshot = review_submissions.PAGE_SCREENSHOT
        path = review_submissions.image_folder(origin) / screenshot.id / screenshot.file
        path.parent.mkdir(parents=True)
        png = base64.b64decode(PNG)
        _ = path.write_bytes(png)
        _ = update_registration.write_review_submission(update_registration.read_question_record(current.path),
            new_item_dialog.stored_submission(replace(origin, images=(screenshot,))))
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache),
              patch.object(serve, 'tailscale_ip', return_value='127.0.0.1')):
            dialog = self.request(review_actions.studio_card_url(key) + '&' + urlencode({'list-copy': copy}))
            self.assertEqual(dialog.status, 200)
            match = re.search(rb'<img src="(/console/review/attachment\?[^"]+)"', dialog.body)
            self.assertIsNotNone(match)
            assert match is not None
            url = html.unescape(match[1].decode())
            self.assertEqual(self.request(url), HttpReply(200, 'image/png', png))
        self.assertIs(cache.get(), snapshot)

    def test_studio_etag_changes_when_the_retained_question_winner_changes(self) -> None:
        case = self.review_fixture()
        _, _, key, current, archived = case.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        initial = cache.get()
        self.assertEqual(review_items.source_path(initial.list_detail_records[key]), archived)
        with (patch.object(self.server, 'root', case.root), patch.object(self.server, 'review_cache', cache)):
            first = self.request(studio_page.PAGE_PATH)
            self.assertEqual(first.status, 200)
            self.assertIn(b'Reviews done', first.body)
            headers = {'If-None-Match': first.headers['etag']}
            self.assertEqual(self.request(studio_page.PAGE_PATH, headers=headers).status, 304)
            archived.unlink()
            rebuilt = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
            self.addCleanup(rebuilt.close)
            fresh = rebuilt.get()
            self.assertEqual(review_items.source_path(fresh.list_detail_records[key]), current.path)
            self.assertEqual(initial.version, fresh.version)
            with patch.object(self.server, 'review_cache', rebuilt):
                second = self.request(studio_page.PAGE_PATH, headers=headers)
            self.assertEqual(second.status, 200)
            self.assertNotEqual(second.headers['etag'], first.headers['etag'])
            self.assertIn(b'Reviews done', second.body)
            self.assertIn(f'list-copy={review_page.list_review_copy(fresh.list_detail_records[key])}'.encode(), second.body)

    def test_studio_checks_the_full_snapshot_after_one_card_is_published(self) -> None:
        case = self.review_fixture(changes=2)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        current = cache.get()
        members = staff.snapshot()
        self.assertIs(cache.linked_records(fresh_for=members), current.records)
        first, second = 'page-owner/C1', 'page-owner/C2'
        listing = case.fixture.review_list
        saved = change_review.save_verdict(listing, 'C2', 'works', case.fixture.production)
        self.assertIsInstance(saved, change_review.VerdictSaved)
        fresh, _ = cache.publish_record(current, first, members=members)
        self.assertIs(fresh.records[second], current.records[second])
        self.assertIs(cache.linked_records(fresh_for=members), list_page.LinkedReviewRead.FROM_DISK)

    def test_studio_does_not_cache_a_projection_after_a_list_row_read_fails(self) -> None:
        case = self.review_fixture(changes=1)
        members = staff.snapshot()
        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Read the linked review', owner=list_records.UnassignedOwner.NATE,
                            source='nate', changes={})
        # The read loads only the List rows that the handoff index names for a Review key (List 391).
        index: the_list.HandoffIndex = {'version': 1, 'rows': {item.id: {
            'keeper': keeper, 'id': item.id, 'exchange_keys': ['page-owner/C1'], 'report_keys': []}}}
        cache = list_page.LinkedReviewCache()
        with (patch.object(the_list, '_current_handoff_index', return_value=index),
              patch.object(the_list, 'read_review_handoff',
                           side_effect=OSError('The List row is temporarily unavailable.')) as read):
            self.assertIn('page-owner/C1', {item.key for item in cache.read(case.root, members)})
            read.assert_called()
        self.assertIs(cache.projection, list_page.LinkedReviewRead.FROM_DISK)
        self.assertIn('page-owner/C1', {item.key for item in cache.read(case.root, members)})
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)

    def test_studio_refreshes_links_after_the_question_folder_symlink_changes(self) -> None:
        case = self.review_fixture()
        key = case.question()
        members = staff.snapshot()
        owner = case.fixture.showrunner_id
        directory = case.fixture.temporary / 'question-stores'
        directory.mkdir()
        first = record_store.default_question_folder(owner).rename(directory / 'first')
        second = directory / 'second'
        second.mkdir()
        link = directory / 'configured'
        link.symlink_to(first, target_is_directory=True)
        document = case.fixture.production
        _ = document.write_text(document.read_text() + f'- **Proposals:** `{link}`\n')
        cache = list_page.LinkedReviewCache()
        self.assertIn(key, {item.key for item in cache.read(case.root, members)})
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
        link.unlink()
        link.symlink_to(second, target_is_directory=True)
        self.assertNotIn(key, {item.key for item in cache.read(case.root, members)})

    def test_exact_investigation_read_tracks_only_its_reply_proof(self) -> None:
        from scripts.review_links.test_review_submissions import request

        case = self.review_fixture()
        owner = fixture_member('producer', name='proof-owner').id
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner))
        other = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, 'other', recipient=owner))
        for sent in (saved, other):
            _ = save_old_proof(sent)
        proof = reply_proofs.path_for(saved.details.proof_identity(saved.id))
        other_proof = reply_proofs.path_for(other.details.proof_identity(other.id))
        self.assertTrue(other_proof.is_file())
        members = staff.snapshot()
        native = investigation.read_review_record(saved.path)
        item = review_items.investigation_item(native, members, saved.path)
        sources = review_items.ReviewSourceStamps()
        with patch.object(Path, 'iterdir', autospec=True, side_effect=Path.iterdir) as entries:
            _ = review_items.read_current(case.root, item, members, include_filed=True, sources=sources)
            self.assertNotIn(call(reply_proofs.folder()), entries.call_args_list)
        self.assertEqual(sources.before_read[proof], record_store.file_stamp(proof))
        self.assertNotIn(other_proof, sources.before_read)

    def test_studio_discovers_an_investigation_for_an_existing_store_owner(self) -> None:
        from scripts.review_links.test_review_submissions import request

        case = self.review_fixture()
        owner = fixture_member('producer', name='investigation-owner').id
        _ = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, recipient=owner))
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner))
        members = staff.snapshot()
        key = review_items.investigation_item(investigation.read_review_record(saved.path), members, saved.path).key
        folder = saved.path.parent
        registry = record_store.state_root() / 'review-folders' / owner / 'investigation.json'
        holding = case.fixture.temporary / 'held-investigation'
        holding.mkdir()
        held_folder = folder.rename(holding / folder.name)
        held_registry = registry.rename(holding / registry.name)

        cache = list_page.LinkedReviewCache()
        self.assertNotIn(key, {item.key for item in cache.read(case.root, members)})
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
        _ = held_folder.rename(folder)
        _ = held_registry.rename(registry)
        self.assertIn(key, {item.key for item in cache.read(case.root, members)})

    def test_studio_refreshes_links_after_the_default_question_folder_symlink_changes(self) -> None:
        _ = self.enterContext(legacy_question_store())
        from scripts.review_links.test_review_submissions import request

        case = self.review_fixture()
        owner = fixture_member('producer', name='question-owner').id
        saved = review_submissions.submit(request(new_item_dialog.SubmissionKind.QUESTION, recipient=owner))
        assert isinstance(saved.record, update_registration.QuestionRecord)
        key = review_items.question_record_key(saved.record)
        members = staff.snapshot()
        link = record_store.default_question_folder(owner)
        first = link.rename(case.fixture.temporary / 'first-questions')
        second = case.fixture.temporary / 'second-questions'
        second.mkdir()
        link.symlink_to(first, target_is_directory=True)

        cache = list_page.LinkedReviewCache()
        self.assertIn(key, {item.key for item in cache.read(case.root, members)})
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
        link.unlink()
        link.symlink_to(second, target_is_directory=True)
        self.assertNotIn(key, {item.key for item in cache.read(case.root, members)})

    def test_studio_refreshes_links_after_a_question_or_proposal_proof_changes(self) -> None:
        from scripts.review_links.test_review_submissions import request

        case = self.review_fixture()
        owner = fixture_member('producer', name='proof-owner').id
        members = staff.snapshot()
        for kind in (new_item_dialog.SubmissionKind.QUESTION, new_item_dialog.SubmissionKind.PROPOSAL):
            with self.subTest(kind=kind):
                saved = review_submissions.submit(request(kind, recipient=owner))
                _ = save_old_proof(saved)
                proof = reply_proofs.path_for(saved.details.proof_identity(saved.id))
                original = proof.read_bytes()
                cache = list_page.LinkedReviewCache()
                expected = cache.read(case.root, members)
                self.assertTrue(any(review_items.source_path(item) == saved.path for item in expected))
                self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
                self.assertIs(cache.read(case.root, members), expected)
                try:
                    _ = proof.write_text('{"sha256":"invalid"}', encoding='utf-8')
                    if kind == new_item_dialog.SubmissionKind.QUESTION:
                        with self.assertRaises(OSError):
                            _ = cache.read(case.root, members)
                    else:
                        fresh = cache.read(case.root, members)
                        self.assertFalse(any(review_items.source_path(item) == saved.path for item in fresh))
                    self.assertIs(cache.projection, list_page.LinkedReviewRead.FROM_DISK)
                finally:
                    _ = proof.write_bytes(original)

    def test_studio_keeps_the_full_snapshot_after_an_unchanged_card_publish(self) -> None:
        case = self.review_fixture(changes=1)
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        current = cache.get()
        members = staff.snapshot()
        key = 'page-owner/C1'
        self.assertIs(cache.linked_records(fresh_for=members), current.records)
        self.assertIs(cache.publish_item(current, key, current.records[key], members, stamps={}), current)
        self.assertIs(cache.linked_records(fresh_for=members), current.records)

    def test_studio_discovers_proposals_after_a_producer_document_returns(self) -> None:
        case = self.review_fixture()
        workspace = case.fixture.temporary / 'producer-workspace'
        workspace.mkdir()
        document = workspace / 'producer.md'
        owner = fixture_member('producer', name='proposal-owner', doc=staff.LiveDoc(local_machine(), document)).id
        folder = workspace / 'proposals'
        folder.mkdir()
        proposal = folder / 'proposal.md'
        _ = proposal.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                                + f'proposed_by: {owner}\ndate_created: 2026-11-01\n---\nUse the restored store.\n')
        members = staff.snapshot()
        cache = list_page.LinkedReviewCache()
        key = review_items.proposal_record_key(proposal)
        self.assertNotIn(key, {item.key for item in cache.read(case.root, members)})
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
        _ = document.write_text(f'- **Proposals:** `{folder}`\n')
        self.assertIn(key, {item.key for item in cache.read(case.root, members)})

    def test_studio_stamps_the_routing_config_before_reading_it(self) -> None:
        path = conf.path('review_links')
        key = 'unrouted_alert_recipient'
        _ = write_config_fixture(path, f'{key}=unrouted-alerts\n')
        replacement = path.with_name('replacement.conf')
        _ = replacement.write_text(path.read_text().replace('unrouted-alerts', 'unit-anomalies'))
        sources = review_items.LinkedReviewSourceStamps()
        read = conf.read

        def replace_after_read(file: str | Path, **_kwargs: object) -> conf.ConfigRead:
            settings = read(file)
            _ = replacement.replace(path)
            return settings

        with patch.object(conf, 'read', side_effect=replace_after_read):
            self.assertEqual(change_routing.routing_setting('review_links', key, sources=sources), 'unrouted-alerts')
        self.assertFalse(list_page.review_sources_current(sources.before_read))
        self.assertEqual(change_routing.routing_setting('review_links', key), 'unit-anomalies')

    def test_studio_leaves_legacy_question_ownership_to_all_refs(self) -> None:
        case = self.review_fixture()
        key = case.question()
        question = record_store.default_question_folder(case.fixture.showrunner_id) / key.rsplit('/', 1)[-1]
        text = question.read_text()
        legacy = re.sub(r'^production_id: .*\n', '', text, flags=re.MULTILINE)
        self.assertNotEqual(legacy, text)
        _ = question.write_text(legacy)
        members = staff.snapshot()
        self.assertIn(key, {item.key for item in list_page.read_linked_reviews(case.root, members=members)})

        root = case.fixture.temporary / 'other-owner'
        root.mkdir()
        document = root / 'other.md'
        _ = fixture_member('showrunner', name='other-history-owner', doc=staff.LiveDoc(local_machine(), document))
        git = partial(self.studio_history_git, root)
        _ = git('init', '-b', 'main')
        _ = document.write_text('# Other owner\n')
        _ = git('add', '--', document.name)
        _ = git('commit', '-m', 'Add the other owner')
        _ = git('switch', '-c', 'former')
        _ = document.write_text(f'- **Proposals:** `{question.parent}`\n')
        _ = git('commit', '-am', 'Share the former Question store')
        _ = git('switch', 'main')

        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Read the linked Question', owner=list_records.UnassignedOwner.NATE,
                            source='nate', changes={})
        item = the_list.link(keeper, item.id, (key,), source='nate')
        members = staff.snapshot()
        self.assertNotIn(key, {entry.key for entry in list_page.read_linked_reviews(case.root, members=members)})
        cache = list_page.LinkedReviewCache()
        self.assertNotIn(key, list_page.linked_reviews(case.root, members, list_page.LinkedReviewRead.FROM_DISK,
                                                       item, disk_cache=cache))

    def test_studio_refreshes_history_after_git_attributes_change(self) -> None:
        case, key, _ = self.studio_former_proposal()
        document = case.fixture.production
        root = document.parent
        paths = (root / '.git/info/attributes', root / '.gitattributes')
        for path in paths:
            _ = path.write_text('')
        cache = list_page.LinkedReviewCache()
        members = staff.snapshot()
        for path in paths:
            with self.subTest(path=path):
                self.assertIn(key, {item.key for item in cache.read(case.root, members)})
                self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
                try:
                    _ = path.write_text(f'{document.name} -diff\n')
                    self.assertNotIn(key, {item.key for item in cache.read(case.root, members)})
                finally:
                    _ = path.write_text('')

    def test_studio_refreshes_history_after_a_git_directory_link_moves(self) -> None:
        case, key, first = self.studio_former_proposal()
        root = case.fixture.production.parent
        marker = root / '.git'
        original = marker.rename(root / 'first-metadata')
        alternate = shutil.copytree(original, root / 'second-metadata')
        _ = (alternate / 'HEAD').write_text(first + '\n')
        link = root / 'metadata'
        link.symlink_to(original, target_is_directory=True)
        _ = marker.write_text('gitdir: metadata\n')
        cache = list_page.LinkedReviewCache()
        members = staff.snapshot()
        self.assertIn(key, {item.key for item in cache.read(case.root, members)})
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)
        link.unlink()
        link.symlink_to(alternate, target_is_directory=True)
        self.assertEqual(self.studio_history_git(root, 'rev-parse', 'HEAD'), first)
        self.assertNotIn(key, {item.key for item in cache.read(case.root, members)})

    def test_studio_reads_a_linked_proposal_at_its_path_without_history(self) -> None:
        case, key, first = self.studio_former_proposal()
        _ = self.studio_history_git(case.fixture.production.parent, 'update-ref', 'refs/heads/main', first)
        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Read the linked Proposal', owner=list_records.UnassignedOwner.NATE,
                            source='nate', changes={})
        item = the_list.link(keeper, item.id, (key,), source='nate')
        cache = list_page.LinkedReviewCache()
        members = staff.snapshot()
        self.assertNotIn(key, {record.key for record in cache.read(case.root, members)}, 'No document names its folder.')
        read = partial(list_page.linked_reviews, case.root, members, list_page.LinkedReviewRead.FROM_DISK,
                       item, disk_cache=cache)
        with (patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as scans,
              patch.object(record_store, 'known_folders', side_effect=AssertionError('The read searched the folders.'))):
            self.assertIn(key, read())
            self.assertIn(key, read())
            self.assertEqual(scans.call_count, 1)
            Path(key.removeprefix('proposal/')).unlink()
            for _ in range(2):
                self.assertNotIn(key, read())
            self.assertEqual(scans.call_count, 2)
            self.assertTrue(list_page.removed_proposal(key))

    def test_studio_git_history_ignores_unrelated_refs_and_checks_head(self) -> None:
        case = self.review_fixture()
        document = case.fixture.production
        root = document.parent

        def git(*words: str) -> None:
            _ = subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                                '-c', 'commit.gpgsign=false', *words], check=True, capture_output=True, text=True)

        git('init', '-b', 'main')
        git('add', '--', document.name)
        git('commit', '-m', 'Add the production document')
        git('pack-refs', '--all')
        alternate = root / 'alternate'
        alternate.mkdir()
        worktree = alternate / 'checkout'
        folder = alternate / 'proposals'
        folder.mkdir()
        owner = case.fixture.showrunner_id
        proposal = folder / 'former.md'
        _ = proposal.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                                + f'proposed_by: {owner}\ndate_created: 2026-11-01\n---\nKeep the former proposal.\n')
        key = review_items.proposal_record_key(proposal)
        keeper = fixture_member('producer', name='morty').id
        item = the_list.add(keeper, 'Read the former proposal', owner=list_records.UnassignedOwner.NATE,
                            source='nate', changes={})
        item = the_list.link(keeper, item.id, (key,), source='nate')
        members = staff.snapshot()
        cache = list_page.LinkedReviewCache()
        _ = cache.read(case.root, members)
        first_projection = cache.projection
        self.assertIsInstance(first_projection, list_page.LinkedReviewProjection)
        git('update-ref', 'refs/remotes/origin/unrelated', 'HEAD')
        _ = cache.read(case.root, members)
        self.assertIs(cache.projection, first_projection)
        git('worktree', 'add', '-b', 'former', str(worktree))
        other_document = worktree / document.name
        _ = other_document.write_text(f'- **Proposals:** `{folder}`\n')
        git('-C', str(worktree), 'add', '--', document.name)
        git('-C', str(worktree), 'commit', '-m', 'Declare the former store')
        checkout = cache.read(case.root, members)
        self.assertIs(cache.projection, first_projection)
        self.assertNotIn(key, {record.key for record in checkout})
        self.assertIn(key, list_page.linked_reviews(case.root, members, list_page.LinkedReviewRead.FROM_DISK,
                                                    item, disk_cache=cache))
        git('commit', '--allow-empty', '-m', 'Move the production branch')
        _ = cache.read(case.root, members)
        self.assertIsNot(cache.projection, first_projection)
        self.assertIsInstance(cache.projection, list_page.LinkedReviewProjection)

    def test_list_fills_a_linked_change_beside_a_missing_key_from_one_read(self) -> None:
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        owner = fixture_member("producer", name="morty").id
        linked = the_list.add(owner, "Show the linked change", owner=list_records.UnassignedOwner.NATE,
                              source="nate", changes={})
        _ = the_list.link(owner, linked.id, (change.key,), source="nate")
        lost = the_list.add(owner, "Keep a key that has no row", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, lost.id, ("retired/C9",), source="nate")
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        _ = cache.get()
        limit = conf.read("review_links").whole("page_request_timeout_seconds")
        with (patch.object(self.server, "root", case.root), patch.object(self.server, "review_cache", cache),
              patch.object(self.server, "delivery_status", case.status),
              patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    started = time.monotonic()
                    updates = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
                    self.assertLess(time.monotonic() - started, limit)
                    self.assertEqual(updates.status, 200)
                    self.assertIn(f">{change.id}</a>".encode(), updates.body)
                    self.assertIn(b"retired/C9", updates.body)
        # The missing key does not force a second full read while the snapshot stays the same.
        read.assert_called_once()

    def test_list_returns_counts_when_the_linked_change_list_is_malformed(self) -> None:
        case = self.review_fixture(changes=1)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "Read the malformed review list", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={})
        _ = the_list.link(owner, item.id, ("page-owner/C1",), source="nate")
        _ = case.fixture.review_list.write_text("# Missing review table\n", encoding="utf-8")
        counts = '<aside class="list-counts">2 questions</aside>'
        with (patch.object(self.server, "root", case.root), patch.object(list_page, "counts_strip", return_value=counts),
              patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read):
            response = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
            read.assert_called_once()
        self.assertEqual(response.status, 200)
        self.assertIn(counts.encode(), response.body)
        self.assertIn(b"data-list-review-read-error", response.body)
        self.assertNotIn(b"data-list-review-key=", response.body)

    def test_studio_keeps_good_links_beside_an_unreadable_native_record(self) -> None:
        case = self.review_fixture(changes=2)
        owner = fixture_member("producer", name="report-owner")
        keeper = self.configure_list_keeper()
        request = case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id)
        legacy, bad, current = (
            review_submissions.submit(replace(request, request_id="r2-" + uuid4().hex, words=words))
            for words in ("Read a report from a former page.", "Read a damaged report.", "Read a current report.")
        )
        _ = save_old_proof(bad)

        def with_field(text: str, name: str, value: str) -> str:
            return re.sub(rf"^{name}: .*", lambda _: f"{name}: {value}", text, count=1, flags=re.MULTILINE)

        def origin_fields(saved: review_submissions.SavedSubmission, **changes: object) -> str:
            return json.dumps(json.dumps(new_item_dialog.stored_submission(saved.details) | changes))

        keys: list[str] = []
        for saved in (legacy, bad, current):
            assert isinstance(saved.record, investigation.Investigation)
            keys.append(review_items.investigation_record_key(saved.record))
        row = the_list.add(keeper.id, "Read the linked reports", owner=list_records.UnassignedOwner.NATE,
                           source="nate", changes={})
        _ = the_list.link(keeper.id, row.id, (*keys, "page-owner/C1", "page-owner/C2"), source="nate")
        path = f"{studio_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}"
        native = bad.path.read_text()
        table = case.fixture.review_list
        note = table.read_text()
        proof = reply_proofs.path_for(bad.details.proof_identity(bad.id))
        probes = (
            (bad.path, native, with_field(native, "review_submission", origin_fields(bad, request_digest=None)),
             "Request digest must be text"),
            (bad.path, native, with_field(native, "review_log", json.dumps("null")), "not iterable"),
            (table, note, re.sub(r"^(\| C1 \|[^\n]+)$", r"\1 Extra |", note, count=1, flags=re.MULTILINE),
             "wrong number of cells"),
            (proof, proof.read_text(), "{", "Cannot read a record in the Review reply proof store"),
        )
        legacy_text = legacy.path.read_text()
        with (patch.object(self.server, "root", case.root),
              patch.object(self.server, "list_review_records", return_value=list_page.LinkedReviewRead.FROM_DISK),
              patch.object(review_save_bug, "file_source_failure", wraps=review_save_bug.file_source_failure) as file_bug,
              self.assertLogs(review_items.__name__, level="WARNING") as log):
            for old_page in ("delivered", {"old value": True}):
                _ = legacy.path.write_text(with_field(legacy_text, "review_submission", origin_fields(legacy, page=old_page)))
                for source, original, broken, reason in probes:
                    with self.subTest(page=old_page, reason=reason):
                        self.assertNotEqual(original, broken)
                        _ = source.write_text(broken)
                        try:
                            with patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read:
                                response = self.request(path)
                                read.assert_called_once()
                            self.assertEqual(response.status, 200)
                            for saved in (legacy, current):
                                self.assertIn(f">{owner.name}/{saved.id}</a>".encode(), response.body)
                            self.assertIn(b">page-owner/C2</a>", response.body)
                            if source == table:
                                self.assertNotIn(b">page-owner/C1</a>", response.body)
                            else:
                                self.assertNotIn(f">{owner.name}/{bad.id}</a>".encode(), response.body)
                        finally:
                            _ = source.write_text(original)
            file_bug.assert_not_called()
        self.assertEqual(len(log.output), len(probes))
        for source, _, _, reason in probes:
            logged_path = bad.path if source == proof else source
            message, = (message for message in log.output if reason in message)
            self.assertIn(str(logged_path), message)

    def test_list_serves_linked_items_with_a_producer_directory_document(self) -> None:
        case = self.review_fixture(changes=2)
        _ = conf.path("statusline").write_text(ROLE_COLOR_CONFIG, encoding="utf-8")
        directory = self.root.parent / "brain"
        directory.mkdir()
        producer = fixture_member("producer", name="brain", doc=staff.LiveDoc(local_machine(), directory))
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Read the linked changes", owner=list_records.UnassignedOwner.NATE,
                            source="nate", changes={"producer": producer.id})
        _ = the_list.link(keeper, item.id, ("page-owner/C1", "page-owner/C2"), source="nate")
        with patch.object(self.server, "root", case.root):
            self.assertEqual(self.request(studio_page.PAGE_PATH).status, 200)
            delivery = change_routing.delivery_path(case.root, case.fixture.review_list, "C1")
            delivery.mkdir()
            with patch.object(list_page, "read_linked_reviews", wraps=list_page.read_linked_reviews) as read:
                response = self.request(studio_page.PAGE_PATH)
                read.assert_not_called()
                self.assertEqual(response.status, 200)
                self.assertIn(b"Read the linked changes", response.body)
                self.assertIn(b"Checking linked reviews", response.body)
                review = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
                read.assert_called_once()
                self.assertIs(self.server.list_review_cache.projection, list_page.LinkedReviewRead.FROM_DISK)
                delivery.rmdir()
                repaired = self.request(f"{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}")
                self.assertEqual(read.call_count, 2)
        self.assertEqual(review.status, 200)
        self.assertIn(b">page-owner/C2</a>", review.body)
        self.assertEqual(repaired.status, 200)
        self.assertIn(b">page-owner/C1</a>", repaired.body)

    def test_older_console_browser_and_rebuild_links_forward_to_the_fixed_address(self) -> None:
        for path, location in (
            ("/abc123/console.html?page=questions", "/console/?page=questions"),
            ("/abc123/console.html", "/console/"),
            ("/abc123/changes.html?type=questions", "/console/changes.html?type=questions"),
            ("/abc123/rebuilds.html", "/console/rebuilds.html"),
        ):
            with self.subTest(path=path):
                status, headers, _ = self.head(path)
                self.assertEqual((status, headers["location"]), (303, location))
        row = self.root / "def456"
        row.mkdir()
        _ = (row / change_page.MANIFEST).write_text("{}", encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            _ = serve.old_console_link(self.root, "/def456/changes.html")
        for path in ("/abc123/notes.html", "/ABC123/console.html", "/abc123/sub/console.html"):
            with self.subTest(path=path):
                with self.assertRaises(FileNotFoundError):
                    _ = serve.old_console_link(self.root, path)

    def test_snapshot_update_keeps_a_delivery_park_with_a_ready_change(self) -> None:
        self.server.review_cache.close()
        case = self.review_fixture(changes=1)
        keeper = fixture_member("producer", name="morty").id
        cache = serve.ConsoleReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.get()
        change = next(item for item in before.records.values() if item.type == review_items.ReviewType.CHANGE)
        item = the_list.add(keeper, "Finish the remaining work", owner=change.owner, source="morty",
                            changes={"state": list_records.ItemState.WORKING})
        _ = the_list.link(keeper, item.id, (change.key,), source="morty")
        parked = the_list.park(keeper, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")

        cache.invalidate()
        cache.start()
        cache.synchronize()

        after = cache.get()
        self.assertIsNot(after, before)
        self.assertNotIn(change.key, after.unavailable_cards)
        self.assertTrue(after.records[change.key].for_you(the_list.now()))
        saved = list_records.load(keeper, item.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertIs(saved.parked_until, list_records.ParkUntilDelivered.DELIVERED)
        self.assertEqual(saved, parked)

    def test_delivery_park_retries_after_list_ask_and_busy_review_locks(self) -> None:
        self.server.review_cache.close()
        case = self.review_fixture(changes=1)
        change = next(item for item in review_items.read(case.root) if item.type == review_items.ReviewType.CHANGE)
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Keep the park after Ask", owner=change.owner, source="morty",
                            changes={"state": list_records.ItemState.WORKING})
        _ = the_list.link(keeper, item.id, (change.key,), source="morty")
        parked = the_list.park(keeper, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        list_locked, finish_ask = threading.Event(), threading.Event()
        save = the_list.save_message

        def pause_save(*args: object, **kwargs: object) -> the_list.SavedMessage | None:
            list_locked.set()
            if not finish_ask.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError("The test did not finish Ask.")
            return cast(Callable[..., the_list.SavedMessage | None], save)(*args, **kwargs)

        with (patch.object(the_list, "save_message", side_effect=pause_save),
              patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              ExitStack() as running):
            pool = running.enter_context(ThreadPoolExecutor(max_workers=1))
            status = change_page.DeliveryStatus(case.root)
            question = list_records.PageRequest("ask", "question", "Which check passed?")
            asked = pool.submit(list_question_delivery.ask_question, keeper, item.id, question, status)
            try:
                self.assertTrue(list_locked.wait(TEST_HANG_GUARD_SECS))
                server = running.enter_context(
                    serve.ReviewLinksServer(("127.0.0.1", 0), case.root, initialize_review=True))
                snapshot = server.review_cache.get()
                self.assertIn(change.key, snapshot.records)
                self.assertEqual(list_records.load(keeper, item.id), parked)
                with change_review.review_delivery_lock(case.root, wait=False) as lock:
                    self.assertIs(lock, file_lock.LockResult.BUSY)
                self.assertFalse(asked.done(), "Ask must still be paused.")
            finally:
                finish_ask.set()
            delivery = asked.result(timeout=TEST_HANG_GUARD_SECS)
            with change_review.review_delivery_lock(case.root, wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            change_page.deliver(delivery, status)
            pending = list_records.load(keeper, item.id)
            self.assertEqual([saved.words for saved in pending.questions], [question.words])
            self.assertIs(pending.parked_until, list_records.ParkUntilDelivered.DELIVERED)

            with change_review.review_delivery_lock(case.root):
                server.review_cache.invalidate()
                server.review_cache.synchronize()
                self.assertEqual(list_records.load(keeper, item.id), pending)

            directory = os.open(case.fixture.review_list.parent, os.O_RDONLY)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX)
                server.review_cache.invalidate()
                server.review_cache.synchronize()
                self.assertEqual(list_records.load(keeper, item.id), pending)
            finally:
                os.close(directory)

            server.review_cache.invalidate()
            server.review_cache.synchronize()
            self.assertEqual(list_records.load(keeper, item.id), pending)
            delivered = the_list.update(keeper, item.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
            self.assertIs(delivered.parked_until, list_records.NoTimestamp.UNSET)
            self.assertEqual(delivered.log[-1].what, list_records.UnparkedForDelivery(list_records.ItemDelivered.RECORDED))
            self.assertEqual(delivered.questions, pending.questions)
            server.review_cache.invalidate()
            server.review_cache.synchronize()
            self.assertEqual(list_records.load(keeper, item.id), delivered)

    def test_list_feedback_saves_before_delivery_and_recovers_at_server_start(self) -> None:
        morty, item = self.list_keeper_item("The feedback item")
        sent = threading.Event()
        completed = threading.Event()
        real_deliver = list_page.deliver_with_outcome
        def complete_delivery(message: list_page.ListFeedbackDelivery | change_page.NoMessageDelivery
                              ) -> change_page.DeliveryOutcome:
            outcome = real_deliver(message)
            completed.set()
            return outcome
        def send(_recipient: staff.StaffId, _sender: str, _message: str, **_options: str) -> None:
            sent.set()
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((morty,))),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(list_page, "deliver_with_outcome", side_effect=complete_delivery),
              patch.object(change_page, "send_to_staff", side_effect=send) as delivery):
            request = list_page.ListFormRequestPrefix(uuid4().hex, the_list.unread_update(item)).format()
            # The park deadline must stay in the future of the real clock.
            until = (date.today() + timedelta(days=2)).isoformat()
            fields = {"keeper": morty.id, "id": item.id, "request": request,
                    "token": list_page.request_token(self.root, morty.id, item.id, request),
                    "action": "read", "words": "Explain this simply.", "until": until}
            with patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((morty,))):
                bug = the_list.add(morty.id, "Check the repair", owner=morty.id, source="nate",
                                   changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.WORKING})
            signed, token = list_page.signed_item_request(list_page.ListRecord(morty.id, bug), list_page.form_secret(self.root))
            verdict = {**fields, "id": bug.id, "request": signed, "token": token,
                       "action": "not works", "words": "x" * 10001, "until": ""}
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                code, body = self.post(list_page.PAGE_PATH, urlencode(verdict))
            self.assertEqual(code, 200, body)
            self.assertEqual(json.loads(body)["not_fixed_receipt"], {"request": signed, "state": "delivered"})
            saved = list_records.load(morty.id, bug.id)
            self.assertEqual(the_list.feedback_requests(saved)[signed].words, verdict["words"])
            for action in ("tell", "question"):
                for words in ("", " \t\n "):
                    with self.subTest(action=action, words=words):
                        self.assertEqual(
                            self.post(list_page.PAGE_PATH, urlencode({**fields, "action": action, "words": words}))[0],
                            400)
            self.assertEqual(list_records.load(morty.id, item.id), item)
            delivery.assert_not_called()
            for action in ("read", "park", "tell", "remove"):
                fields["action"] = action
                fields["words"] = "" if action in ("read", "park") else "Explain this simply."
                with self.subTest(action=action):
                    before = list_records.load(morty.id, item.id)
                    self.assertEqual(self.post(list_page.PAGE_PATH, urlencode({**fields, "token": "bad"}))[0], 400)
                    self.assertEqual(list_records.load(morty.id, item.id), before)
                    # A refused save can end after its reply. The next save of the item then goes through a hold.
                    self.assertTrue(self.list_posts.wait_until_none_run())
                    sent.clear()
                    completed.clear()
                    code, body = self.post(list_page.PAGE_PATH, urlencode(fields))
                    self.assertEqual(code, 200)
                    self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))
                    self.assertTrue(self.list_posts.wait_until_none_run())
                    self.assertEqual(json.loads(body)["state"], "read" if action == "read" else "sent")
                    response = cast(dict[str, str], json.loads(body))
                    self.assertNotIn("request", response)
                    self.assertNotIn("token", response)
                    fields["request"] = f"{request}.{uuid4().hex}"
                    if action == "remove":
                        self.assertIs(cast(dict[str, object], json.loads(body)).get("detail_closed"), True)
                    else:
                        self.assertIn("detail_revision", response)
                        self.assertIn("detail_html", response)
                    if action == "read":
                        delivery.assert_not_called()
                        self.assertEqual(response["unread"], "false")
                    else:
                        self.assertTrue(sent.wait(TEST_HANG_GUARD_SECS))
                        expected = ("nate's words for item 1" if action == "tell" else
                                "nate closed item 1." if action == "remove" else
                                f"nate parked item 1 until {until}.")
                        self.assertIn(expected, cast(str, delivery.call_args.args[2]))
            self.assertEqual(list_records.load(morty.id, item.id).state, list_records.ItemState.CLOSED)
            fields["action"] = "tell"
            fields["request"] = uuid4().hex
            fields["token"] = list_page.request_token(self.root, morty.id, item.id, fields["request"])
            _ = list_page.submit(self.root, urlencode(fields))
            sent.clear()
            recovered = threading.Event()
            with (patch.object(list_page, "recover_pending", side_effect=set_at_end(list_page.recover_pending, recovered)),
                  self.restarted_server()):
                self.assertTrue(recovered.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(sent.is_set())

    def test_not_fixed_replay_defers_code_restart_until_delivery_finishes(self) -> None:
        _ = self.enterContext(patch.object(self.server, "service_actions"))
        endpoint, fields, hold = self.held_repair()
        started, release = threading.Event(), threading.Event()
        module = self.root / "changed.py"

        def send(*_args: object, **_kwargs: object) -> None:
            started.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        with patch.object(change_page, "send_to_staff", side_effect=send):
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            try:
                self.assertTrue(started.wait(5), "The held replay did not start the sender.")
                headers = {send_hold.REQUEST_HEADER: hold}
                status, marker, preview = self.held_http("GET", endpoint, headers=headers)
                with (patch.object(serve, "loaded_module_stamps", return_value={module: (serve.STARTED_NS, 1)}),
                      patch.object(self.server, "next_code_check", 0.0)):
                    serve.ReviewLinksServer.service_actions(self.server)
                self.assertEqual((status, marker, preview.get("item_state")), (202, "pending", "Working"))
            finally:
                release.set()
            status, _, reply = self.held_result(endpoint)
            self.assertEqual(status, 200)
            self.assertEqual(reply["not_fixed_receipt"], {"request": fields["request"],
                                                        "state": "delivered"})
            with (patch.object(serve, "loaded_module_stamps", return_value={module: (serve.STARTED_NS, 1)}),
                  patch.object(self.server, "next_code_check", 0.0), self.assertRaises(serve.CodeChanged)):
                serve.ReviewLinksServer.service_actions(self.server)

    def test_not_fixed_hold_keeps_the_refusal_after_restart(self) -> None:
        endpoint, _, hold = self.held_repair()
        reason = "The owner cannot receive messages."
        with (patch.object(change_page, "send_to_staff", side_effect=RuntimeError(reason)),
              patch.object(change_page, "alert_delivery_failures", return_value=False)):
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            self.assertEqual(self.held_result(endpoint)[0], 200)
        restarted = send_hold.Holds(self.root / send_hold.HOLD_FOLDER, Mock())
        restarted.recover()
        reply = restarted.result(hold, wait=0)
        self.assertIsInstance(reply, send_hold.HeldResponse)
        assert isinstance(reply, send_hold.HeldResponse)
        self.assertEqual(json.loads(reply.body)["send_failure"], f"Delivery failed: {reason}")

    def test_not_fixed_refusals_need_no_memory_sweep(self) -> None:
        endpoint, fields, hold = self.held_repair()
        reason = "The owner cannot receive messages."
        with (patch.object(change_page, "send_to_staff", side_effect=RuntimeError(reason)),
              patch.object(change_page, "alert_delivery_failures", return_value=False)):
            self.assertEqual(self.held_http("POST", endpoint + "/send")[0], 200)
            status, _, reply = self.held_result(endpoint)
            self.assertEqual(status, 200)
            check = reply.get("delivery", hold)
            query = urlencode({"item-state": fields["id"], "keeper": fields["keeper"],
                               "not-fixed-request": fields["request"], "delivery": check})
            with (patch.object(self.server, "next_sweep", 0.0),
                  patch.object(self.server.send_holds, "expire", side_effect=OSError("Sweep failed."))):
                self.server.service_actions()
                current = self.request(f"{studio_page.PAGE_PATH}?{query}")
                self.assertNotIn("send_failure", cast(dict[str, object], json.loads(current.body)))
                self.assertEqual(self.held_result(endpoint)[2]["send_failure"], f"Delivery failed: {reason}")

    def test_list_works_closes_bugs_and_sends_words_to_the_owner(self) -> None:
        keeper = self.configure_list_keeper()
        producer = fixture_member("producer", name="dwight")
        owner = fixture_member("showrunner", name="sdlc")
        members = staff.StaffSnapshot((keeper, producer, owner))
        words = "The menu shows the choice again."
        states = list_records.ItemState
        for state, assigned_owner, recipient in (
            (states.WORKING, owner.id, owner.id),
            (states.DELIVERED, owner.id, owner.id),
            (states.WORKING, list_records.UnassignedOwner.NOT_RECORDED, producer.id),
        ):
            with (self.subTest(state=state, owner=assigned_owner),
                  patch.object(staff, "snapshot", return_value=members),
                  patch.object(staff, "authority_snapshot", return_value=members),
                  patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                  capture_sender("send_to_staff") as send):
                item = the_list.add(keeper.id, f"Fix the {state} menu", owner=assigned_owner, source="nate",
                                    changes={"item_type": list_records.ItemType.BUG, "state": state,
                                             "producer": producer.id})
                request, token = list_page.signed_item_request(
                    list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
                fields = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                                    "action": "works", "words": words, "until": ""})
                code, reply = self.post(list_page.PAGE_PATH, fields, headers={send_hold.REPLAY_HEADER: "1"})
                self.assertTrue(self.list_posts.wait_until_none_run(), "The List delivery did not finish.")
                self.assertEqual(code, 200, reply)
                self.assertIs(list_records.load(keeper.id, item.id).state, list_records.ItemState.CLOSED)
                self.assertTrue(any(call.args[0] == recipient and words in call.args[2]
                                    for call in send.call_args_list), send.call_args_list)
                if isinstance(assigned_owner, list_records.UnassignedOwner):
                    send.assert_called_once()

    def test_closed_bug_keeps_the_words_and_no_verdict(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("showrunner", name="sdlc")
        item = the_list.add(keeper.id, "Fix the closed menu", owner=owner.id, source="nate",
                            changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.DELIVERED})
        closed = the_list.close(keeper.id, item.id, "The menu works.", source="nate")
        with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):
            for signed in (item, closed):
                for action, label in (("works", "Works"), ("not works", "Not fixed")):
                    with self.subTest(action=action, signed_state=signed.state):
                        request, token = list_page.signed_item_request(
                            list_page.ListRecord(keeper.id, signed), list_page.form_secret(self.root))
                        fields = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                                            "action": action, "words": "Check this choice.", "until": ""})
                        _ = self.post_kept(list_page.PAGE_PATH, fields, label, "Check this choice.")
                        kept = list_records.load(keeper.id, item.id)
                        self.assertEqual(replace(kept, log=closed.log, updated=closed.updated), closed)

    def test_list_not_fixed_sends_words_or_the_notice(self) -> None:
        keeper = self.configure_list_keeper()
        producer = fixture_member("producer", name="dwight")
        owner = fixture_member("showrunner", name="sdlc")
        states = list_records.ItemState
        members = staff.StaffSnapshot((keeper, producer, owner))
        words_about_menu = "The choice is still missing."
        for state, assigned_owner, words, expected_words in (
            (states.DELIVERED, owner.id, "", ""),
            (states.DELIVERED, owner.id, "\x85\x1c\t\u2028\u3000", ""),
            (states.WORKING, owner.id, words_about_menu, words_about_menu),
            (states.WORKING, list_records.UnassignedOwner.NOT_RECORDED,
             words_about_menu, words_about_menu),
            (states.QUEUED, owner.id, words_about_menu, words_about_menu),
        ):
            with (self.subTest(state=state, owner=assigned_owner, words=words),
                  patch.object(staff, "snapshot", return_value=members),
                  patch.object(staff, "authority_snapshot", return_value=members),
                  patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
                expected_queue: list[tuple[str, int]] = []
                if state is states.DELIVERED:
                    native = investigation.write_record(owner.id, "Fix the menu", "The menu omits a choice.",
                                                waiting_why="sdlc checks the menu.")
                    report = list_records.ListReport(list_records.ReportKind.BUG, review_items.investigation_record_key(native),
                                                 native.question)
                    destination = the_list.file_report(
                        keeper.id, report, native.title, owner=owner.id, producer=producer.id,
                        unit="", source="nate", state=states.WORKING)
                    item = the_list.update(keeper.id, f"L{destination.number}", {
                        "state": states.DELIVERED, "next_step": "Open the menu."
                    }, source="dwight")
                else:
                    item = the_list.add(keeper.id, "Fix the menu", owner=assigned_owner, source="nate",
                                        changes={"item_type": list_records.ItemType.BUG, "state": states.WORKING,
                                                 "producer": producer.id})
                    if state is states.QUEUED:
                        first = the_list.add(keeper.id, "Check the toolbar", owner=owner.id,
                                             source="nate", changes={})
                        item = the_list.queue_item(keeper.id, item.id, top=False, source="nate")
                        _ = the_list.queue_item(keeper.id, first.id, top=True, source="nate")
                        expected_queue = [(first.id, 1), (item.id, 2)]
                if isinstance(assigned_owner, list_records.UnassignedOwner):
                    detail = self.studio_detail(keeper.id, item)
                    self.assertRegex(detail.body, rb'<button[^>]*data-send-receiver="dwight"[^>]*>Not fixed</button>')
                request, token = list_page.signed_item_request(
                    list_page.ListRecord(keeper.id, item), list_page.form_secret(self.root))
                fields = urlencode({"keeper": keeper.id, "id": item.id, "request": request, "token": token,
                                    "action": "not works", "words": words, "until": ""})
                with patch.object(change_page, "send_to_staff", return_value=None) as send:
                    code, body = self.post(studio_page.PAGE_PATH, fields)
                    self.assertEqual(code, 200, body)
                    result = cast(dict[str, object], json.loads(body))
                    receipt = {"request": request, "state": "delivered"}
                    self.assertEqual(result.get("not_fixed_receipt"), receipt)
                    self.assertFalse(result["delivery_pending"])
                    self.assertIn(f"<p>{expected_words or 'Not fixed'}</p>", cast(str, result.get("detail_html", "")))
                    code, repeated = self.post(studio_page.PAGE_PATH, fields)
                    self.assertEqual(code, 200)
                    self.assertEqual(json.loads(repeated)["not_fixed_receipt"], receipt)
                    recipients = [producer.id]
                    if not isinstance(assigned_owner, list_records.UnassignedOwner):
                        recipients.append(assigned_owner)
                    self.assertCountEqual([sent.args[0] for sent in send.call_args_list], recipients)
                    for sent in send.call_args_list:
                        message = cast(str, sent.args[2])
                        if expected_words:
                            self.assertIn(expected_words, message)
                        else:
                            self.assertEqual(message, f"Studio: Not fixed for item {item.number}")

                saved = list_records.load(keeper.id, item.id)
                self.assertIs(saved.state, states.WORKING if state is states.DELIVERED else state)
                if expected_queue:
                    rows = the_list.owner_queue(owner.id, the_list.records(keeper.id), members)
                    self.assertEqual([(row.item.id, row.place) for row in rows if row.part is states.QUEUED],
                                     expected_queue)
                if state is states.DELIVERED:
                    self.assertEqual(saved.next_step, "")
                feedback = the_list.feedback_requests(saved)[request]
                self.assertEqual((feedback.words, feedback.state), (expected_words, "sent"))

    def test_list_not_fixed_accepts_blank_words(self) -> None:
        keeper = self.configure_list_keeper()
        owner = fixture_member("showrunner", name="repair-owner")
        members = staff.StaffSnapshot((keeper, owner))
        native = investigation.write_record(owner.id, "Check the menu", "The menu hides a choice.",
                                    waiting_why="The owner checks the menu.")
        report = list_records.ListReport(list_records.ReportKind.BUG, review_items.investigation_record_key(native), native.question)
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(staff, "authority_snapshot", return_value=members),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(change_page, "send_to_staff", return_value=None) as send):
            destination = the_list.file_report(keeper.id, report, native.title, owner=owner.id, producer=keeper.id,
                                               unit="", source="nate")
            identity = f"L{destination.number}"
            _ = the_list.update(keeper.id, identity, {"state": list_records.ItemState.WORKING}, source=keeper.name)
            for words in ("", "\x85", "\x1c\t\u2028\u3000"):
                with self.subTest(words=words):
                    repaired = the_list.update(keeper.id, identity, {"state": list_records.ItemState.DELIVERED,
                                               "next_step": "Check the menu."}, source=keeper.name)
                    request, token = list_page.signed_item_request(list_page.ListRecord(keeper.id, repaired),
                                                                  list_page.form_secret(self.root))
                    body = urlencode({"keeper": keeper.id, "id": identity, "request": request, "token": token,
                                      "action": "not works", "words": words, "until": ""})
                    code, reply = self.post(list_page.PAGE_PATH, body)
                    self.assertEqual(code, 200, reply)
                    result = cast(dict[str, object], json.loads(reply))
                    self.assertEqual(result["not_fixed_receipt"], {"request": request, "state": "delivered"})
                    self.assertFalse(result["delivery_pending"])
                    saved = list_records.load(keeper.id, identity)
                    self.assertEqual((saved.state, saved.next_step), (list_records.ItemState.WORKING, ""))
                    self.assertEqual(the_list.feedback_requests(saved)[request].words, "")
                    notice = f"Studio: Not fixed for item {destination.number}"
                    self.assertEqual([(call.args[0], call.args[2]) for call in send.call_args_list],
                                     [(keeper.id, notice), (owner.id, notice)])
                    send.reset_mock()


if __name__ == "__main__":
    _ = unittest.main()
