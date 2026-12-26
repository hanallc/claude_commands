"""Test old forms and late attachments across the change of route."""
from __future__ import annotations

import base64
import html
import io
import json
import os
import re
import shutil
import subprocess
import threading
import unittest
import zlib
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlencode

from scripts.feature_log import feature_log
from scripts.lib import conf, file_lock
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_send
from scripts.production import change_move, change_review, item_changes, proposal_issue, record_store
from scripts.agents import remote
from scripts.production.change_review_test_support import pictured_changes
from scripts.production import producer_map
from scripts.production import family_move, investigation, list_exchange, list_records, list_settings, new_item_answer, staff, the_list, update_registration
from scripts.production.list_destination import ListDestination
from scripts.production.list_exchange import ConversationAction, Message, Nate
from scripts.production.question_test_support import legacy_question_store
from scripts.production.production_doc import read_production
from scripts.production.list_settings import Family, Route
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import answer_sources, change_browser, change_page, for_you, for_you_page, list_page, list_question_delivery, moved_saves
from scripts.review_links import new_item_dialog, old_addresses, page_frame, prove_list_conversation, question_record
from scripts.review_links import reply_proofs, review_actions, review_events, review_items, review_later, review_link, review_page, review_save_bug
from scripts.review_links import review_submissions, save_log, save_receipts, send_hold, serve
from scripts.review_links.old_reply_test_support import put_old_proof_in_note, save_old_proof
from scripts.lib.user_zone import user_zone
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, ReviewPageFixture
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.test_review_submissions import PNG


@dataclass(frozen=True)
class SentForm:
    """One kind of New item and the store that holds it."""
    kind: new_item_dialog.SubmissionKind
    family: Family
    route: Route

    @property
    def to_producer(self) -> bool:
        return self.route is Route.MOVED and self.kind is not new_item_dialog.SubmissionKind.QUESTION


QUESTION_FORM = SentForm(new_item_dialog.SubmissionKind.QUESTION, Family.QUESTIONS, Route.MOVED)
# A route stays moved, so each family uses its source store first.
ANSWER_GUIDE = ("\nAnswer with the result or a decision. Send no receipt: nate sees the item number, the owner and the producer. "
                + "The first answer ends the wait. To take the item, set it to Working or Queued.")
SENT_FORMS = (QUESTION_FORM, *(SentForm(kind, family, route) for route in (Route.SOURCE, Route.MOVED) for kind, family in (
    (new_item_dialog.SubmissionKind.BUG, Family.INVESTIGATIONS),
    (new_item_dialog.SubmissionKind.INVESTIGATION, Family.INVESTIGATIONS),
    (new_item_dialog.SubmissionKind.PROPOSAL, Family.PROPOSALS))))


class QuestionAgents:
    """Create each producer once per temporary staff record."""

    @cached_property
    def asked(self) -> staff.StaffRow:
        return fixture_member("producer", name="asked-producer")

    @cached_property
    def producer(self) -> staff.StaffRow:
        return fixture_member("producer", name="page-producer")

    @cached_property
    def last(self) -> staff.StaffRow:
        last = fixture_member("producer", name="last-producer")
        _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, last.id)
        return last


@dataclass
class RunnerFixture:
    family: Family
    route: Route
    case: ReviewPageFixture
    keeper: staff.StaffId
    runner: staff.StaffRow
    agents: QuestionAgents


class MovedSaveTests(ReviewLinksServerFixture):
    # A test can file its team question one time for each store. A moved family keeps its own List, so no other family moves with it.
    # A test keeps separate Lists when its later cases can send orders for earlier items.
    share_runner_fixture: bool = False
    runner_fixture: RunnerFixture | None = None

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fsync_skipped())
        super().setUp()

    def shorten_save_retries(self) -> None:
        """Keep the server timer and the full undo period. Shorten only the one-second retry."""
        holds = self.server.send_holds
        start = cast(Callable[[str, float], None], getattr(holds, "_start_timer"))

        def schedule(hold_id: str, seconds: float) -> None:
            start(hold_id, 0.05 if seconds == 1 else seconds)

        _ = self.enterContext(patch.object(holds, "_start_timer", schedule))

    def move_change(self, case: ReviewPageFixture, row: list_page.ListRecord,
                    keys: tuple[str, ...] = ("page-owner/C1",), *, stored: tuple[str, ...] = ()) -> None:
        path = case.fixture.review_list
        members = staff.snapshot()
        history = change_move.ChangeHistory(())
        for key in keys:
            history = change_move.join(history, change_move.read(key, path, row.item, members))
        planned = tuple(family_move.PlannedRecord(key=key, path=str(path), digest="", open=True, group="history",
                                                  item=row.item.id if key in keys else family_move.STORED)
                        for key in (*keys, *stored))
        family_move.write_plan(family_move.Plan(Family.CHANGES, row.keeper, planned))
        change_move.save(row.keeper, row.item.id, history, datetime.now(UTC))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.CHANGES: Route.MOVED})
        self.build_snapshot(case)

    def build_snapshot(self, case: ReviewPageFixture) -> None:
        """Do the build of the snapshot worker, which these tests do not start."""
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))

    def filed_changes(self, count: int) -> tuple[ReviewPageFixture, list_page.ListRecord, tuple[str, ...]]:
        case, _, row = self.filed_studio_team_question(changes=1)
        rows = [change_review.Visible(f"Layout {number}", "Open the page", "The page shows the layout.")
                for number in range(2, count + 1)]
        path, production = case.fixture.review_list, case.fixture.production
        _ = change_review.append_rows(path, pictured_changes(rows), date(2026, 11, 1), "", production,
                                      producers=[case.fixture.unit.id] * len(rows), record=staff.snapshot())
        for number in range(2, count + 1):
            _ = change_review.set_row_kind(path, f"C{number}", "See in action", production)
        self.build_snapshot(case)
        return case, row, tuple(f"page-owner/C{number}" for number in range(1, count + 1))

    def test_change_links_open_the_item_after_the_move(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=1)
        path = case.fixture.review_list
        original = path.read_bytes()
        self.move_change(case, row)
        saved = list_records.load(row.keeper, row.item.id)
        native = f"change/{case.fixture.unit.id}/{saved.id}/12345678"
        for key in ("hana/A1", "hana/D1", native):
            details = item_changes.mapping().details(path, {"Change": "Keep the title."}, {})
            _ = item_changes.save(path, saved.id, "Keep the title.", details, False, key=key)
        target = moved_saves.studio_url(list_records.ScannedListRow(row.keeper, saved))
        for key in ("page-owner/C1", "hana/A1", "hana/D1", native):
            with self.subTest(key=key):
                reply = self.request(review_page.PAGE_PATH + "?" + urlencode({"filed": key}))
                self.assertEqual(json.loads(reply.body), {"url": target})
                link = review_page.PAGE_PATH + "?" + urlencode({"item": key})
                navigation = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
                self.assertTrue(self.request(link, headers=navigation).body.startswith(old_addresses.FRAGMENT_PAGE))
                # The browser opens the link again with its fragment.
                result = self.request(f"{link}&{old_addresses.FRAGMENT}=1", headers=navigation)
                self.assertEqual((result.status, result.headers.get("location")), (303, target))
        self.assertEqual(path.read_bytes(), original)

    def test_change_forms_on_each_side_of_the_move(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=1)
        key = "page-owner/C1"
        path = case.fixture.review_list
        change_review.save_item_link(path, "C1", row.item.id, case.fixture.production)
        _ = the_list.link(row.keeper, row.item.id, (key,), source="test")
        original = path.read_bytes()
        old = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key]
        previous = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", old)
        old_card = review_page.linked_change_fields(old, previous, self.server.review_cache.get().browser)
        actions = ("works", "not works", "validate", "feedback", "question")
        self.assertCountEqual(review_page.linked_change_actions(old), actions)
        before = urlencode({**old_card, "outcome": "feedback", "feedback": "Keep the title."})
        self.move_change(case, row)
        change = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", change)
        card = review_page.linked_change_fields(change, target, self.server.review_cache.get().browser)
        for outcome in ("works", "not works", "validate", "feedback", "question", "read", "later"):
            with self.subTest(outcome=outcome):
                for fields in (old_card, card):
                    decision = save_receipts.decide(case.root, review_page.PAGE_PATH, {**fields, "outcome": outcome},
                                                    key, send_hold.new_hold_id(), "", 0)
                    self.assertIs(decision.action, moved_saves.Action.ORDINARY)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            status, body = self.post(review_page.PAGE_PATH, before, headers={review_page.SAVE_ATTEMPT_HEADER: "1" * 32})
            self.assertEqual(status, 200, body)
        saved = list_records.load(row.keeper, row.item.id)
        self.assertEqual(the_list.feedback_requests(saved), {})
        self.assertEqual([pair.question for pair in saved.filed_exchanges if pair.source_key == key], ["Keep the title."])
        self.assertCountEqual(review_page.linked_change_actions(change), actions)
        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send,
              patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            for index, outcome in enumerate(("feedback", "validate", "question", "not works", "works"), 3):
                change = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key]
                self.assertIn(outcome, review_page.linked_change_actions(change))
                target = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", change)
                card = review_page.linked_change_fields(change, target, self.server.review_cache.get().browser)
                words = "" if outcome == "works" else "Keep the colors."
                fields = {**card, "outcome": outcome, "feedback": words}
                form = urlencode(fields)
                request = send_hold.new_hold_id()
                headers = {review_page.SAVE_ATTEMPT_HEADER: str(index) * 32, send_hold.REQUEST_HEADER: request}
                status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
                self.assertEqual(status, 200, body)
                saved = list_records.load(row.keeper, row.item.id)
                receipt = save_receipts.change_receipt(case.root, list_records.ScannedListRow(row.keeper, saved), path, key, request, fields)
                self.assertIsInstance(receipt, send_hold.Done, (outcome, body, saved.log[-2:]))
                if outcome == "feedback":
                    self.assertEqual([pair.question for pair in saved.filed_exchanges if pair.source_key == key],
                                     ["Keep the title.", words])
                elif outcome == "question":
                    question, = list_question_delivery.work_questions(saved, key)
                    self.assertEqual((question.words, question.answer), (words, None))
                elif outcome == "validate":
                    page = change_page.ReviewPage(path, case.fixture.production, ("C1",), "")
                    self.assertTrue(case.status.slots(page, "C1").validation_requested)
                else:
                    self.assertEqual(change_review.current_verdict(item_changes.cells(saved, key)).words,
                                     outcome + (": " + words if words else ""))
                count = send.call_count
                self.assertEqual(self.post(review_page.PAGE_PATH, form, headers=headers)[0], 200)
                self.assertEqual(send.call_count, count)
                self.assertEqual(list_records.load(row.keeper, row.item.id), saved)
        self.assertEqual(path.read_bytes(), original)

    def test_verdicts_on_each_change_name_reach_the_feature_log(self) -> None:
        """Works reaches the feature log with each form of a change name. Not works saves without it."""
        case, row, keys = self.filed_changes(2)
        path, unit = case.fixture.review_list, case.fixture.unit.id
        self.move_change(case, self.link_changes(case, row, keys), keys)
        made: dict[str, str] = dict.fromkeys(keys, row.item.id)
        for number in range(2):
            details = item_changes.mapping().details(path, {"Change": "Keep the title."}, {})
            details["merge"] = f"{number}2345678"
            for identity in (row.item.id, ""):
                cells = item_changes.save(path, identity, "Keep the title.", details.copy(), False, owner=unit)
                made[cells["#"]] = cells["#"].split("/")[2]
        details = item_changes.mapping().details(path, {"Change": "Keep the title."}, {})
        details["merge"] = "02345678"
        for key, listing in (("", path), ("hana/D1", change_review.list_file("hana"))):
            details["listing"] = listing.name
            cells = item_changes.save(listing, row.item.id, "Keep the title.", details.copy(), False, key=key)
            made[key or cells["#"]] = row.item.id
        self.assertEqual((len(made), len(set(made.values()))), (8, 3))
        proposed = f"change/{unit}/{row.item.id}/02345678"
        self.assertLessEqual({proposed, f"{proposed}-2"}, made.keys())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(feature_log.main([
                "propose", "--review", proposed, "--project", "claude", "--title", "Keep the title", "--kind", "feature",
                "--summary", "The page keeps the title.", "--behavior", "The title stays.", "--see", "Open the page.",
                "--link", "a" * 40, "--evidence", "The page test passes.", "--completed", "2026-12-01"]), 0)
        with (patch.object(feature_log, "project_of", return_value="claude"),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
            for index, (key, identity) in enumerate(made.items(), 1):
                outcome = "not works" if index in (2, 5, 6) else "works"
                with self.subTest(key=key, outcome=outcome):
                    self.build_snapshot(case)
                    change = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key]
                    target = review_actions.read_linked_change_target(f"{row.keeper}/{identity}", change)
                    card = review_page.linked_change_fields(change, target, self.server.review_cache.get().browser)
                    words = "" if outcome == "works" else "The title is wrong."
                    status, body = self.post(review_page.PAGE_PATH, urlencode({**card, "outcome": outcome, "feedback": words}),
                                             headers={review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}",
                                                      send_hold.REQUEST_HEADER: send_hold.new_hold_id()})
                    self.assertIn(status, (200, 202), body)
                    if status == 202:
                        hold = cast(dict[str, str], json.loads(body))["hold"]
                        _ = self.server.send_holds.send_now(hold)
                        status, _, result = self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold}")
                        self.assertEqual(status, 200, result)
                    saved = list_records.load(row.keeper, identity)
                    self.assertEqual(change_review.current_verdict(item_changes.cells(saved, key)).words,
                                     outcome + (": " + words if words else ""))
        proposal = cast(dict[str, object], json.loads(
            (feature_log.state_dir() / "proposals" / f"{proposed}.json").read_text(encoding="utf-8")))
        self.assertEqual((proposal["status"], proposal["note"]), ("landed", "keep the title"))
        self.assertTrue((feature_log.vault_dir() / "feature-log/claude/keep the title.md").is_file())

    def test_recovery_of_a_moved_change_sends_the_item_words_until_an_answer(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=1)
        key, path = "page-owner/C1", case.fixture.review_list
        before = change_review.review_rows(path)[0]["Change"]
        delivery, _ = review_page.submit(case.root, case.body(key, "question", "Which colors stay?"), case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        case.status.release_owned_claims((delivery.attempt,))
        original = path.read_bytes()
        self.move_change(case, row)
        item_changes.edit_change(path, "C1", lambda item, held: replace(item_changes.changed_cells(
            item, held, {**item_changes.cells(item, held), "Change": "The page keeps two colors."}),
            state=list_records.ItemState.CLOSED, closing_words="The item is complete.",
            closed=datetime.now(UTC)))
        self.assertIs(list_records.load(row.keeper, row.item.id).state, list_records.ItemState.CLOSED)
        question = case.status.slots(delivery.page, "C1").question
        assert isinstance(question, change_page.OpenQuestion)
        with patch.object(change_page, "send_to_staff", side_effect=OSError("The console is not available.")):
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            self.assertTrue(sent.called, "A Closed item keeps its open question.")
            for call in sent.call_args_list:
                message = cast(str, call.args[2])
                self.assertIn("Change: The page keeps two colors.", message)
                self.assertNotIn(before, message)
            sent.reset_mock()
            status = change_page.DeliveryStatus(case.root)
            self.assertTrue(status.answer_question(delivery.page, "C1", question.question_id, "Blue and green."))
            with patch.object(item_changes, "Index", wraps=item_changes.Index) as reads:
                change_page.recover_pending(status)
            self.assertEqual(reads.call_count, 1, "Finished changes share one read of the List.")
            sent.assert_not_called()
        self.assertIs(list_records.load(row.keeper, row.item.id).state, list_records.ItemState.CLOSED)
        self.assertEqual(path.read_bytes(), original)

    def check_stopped_verdict(self, *, moved: bool) -> None:
        """Recovery drops a verdict that stopped before its write. The same request then saves its words once."""
        case, _, row = self.filed_studio_team_question(changes=1)
        key, path, words = "page-owner/C1", case.fixture.review_list, "The page opens the wrong item."
        change_review.save_item_link(path, "C1", row.item.id, case.fixture.production)
        _ = the_list.link(row.keeper, row.item.id, (key,), source="test")
        identity = f"{row.keeper}/{row.item.id}"

        def card() -> str:
            change = review_page.read_linked_changes(case.root, {key}, staff.snapshot(), zone=user_zone())[key]
            target = review_actions.read_linked_change_target(identity, change)
            fields = review_page.linked_change_fields(change, target, self.server.review_cache.get().browser)
            return urlencode({**fields, "outcome": "not works", "feedback": words})

        form = card()
        cleanup = change_review.PendingVerdictCleanup.for_row(case.status.root, path, "C1")
        headers = {review_page.SAVE_ATTEMPT_HEADER: "1" * 32, send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
        with patch.object(change_review, "prepared_replacement", side_effect=RuntimeError("The write stopped.")):
            status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertNotEqual(status, 200, body)
        self.assertTrue(cleanup.intent.exists(), body)
        if moved:
            self.move_change(case, row)

        def verdict() -> str:
            return change_review.current_verdict(change_review.review_rows(path)[0]).words

        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            change_page.recover_pending(change_page.DeliveryStatus(case.root))
            self.assertFalse(cleanup.intent.exists())
            self.assertEqual(verdict(), "")
            sent.assert_not_called()
            for _ in range(2):
                with patch.object(send_hold, "RESULT_WAIT_SECONDS", 0.25):
                    status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
                self.assertIn(status, (200, 202), body)
                if status == 202:
                    hold = cast(dict[str, str], json.loads(body))["hold"]
                    _ = self.server.send_holds.send_now(hold)
                    status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{hold}")
                    self.assertEqual(status, 200, result)
        self.assertEqual(verdict(), "not works: " + words)
        self.assertEqual(the_list.feedback_requests(list_records.load(row.keeper, row.item.id)), {})

    def test_stopped_verdict_before_the_move(self) -> None:
        self.check_stopped_verdict(moved=False)

    def test_stopped_verdict_after_the_move(self) -> None:
        self.check_stopped_verdict(moved=True)

    def old_form(self, case: ReviewPageFixture, row: list_page.ListRecord, kind: str, key: str,
                 outcome: str, words: str) -> tuple[str, str]:
        """Return the address and the form of one change on a page that opened before the move."""
        members = staff.snapshot()
        change = review_page.read_linked_changes(case.root, {key}, members, zone=user_zone())[key]

        def receiver(receivers: Mapping[str, page_frame.SendReceiver]) -> str:
            """Return the field that the script of each page adds to its form."""
            name = change_browser.receiver_field(change_browser.action_receiver(receivers, outcome, words))
            self.assertEqual(bool(name), outcome not in ("later", "read"), outcome)
            return "&" + urlencode({"receiver": name})

        if kind == "changes":
            assert isinstance(change.source, review_items.ChangeSource)
            receivers = change_browser.change_receivers(change.source.assignment.owner, members)
            return "/console/changes.html", case.body(key, outcome, words) + receiver(receivers)
        if kind == "review":
            form = case.card_body(self.server.review_cache.get(), key, outcome, words)
            return review_page.PAGE_PATH, form + receiver(review_page.review_receivers(change, members))
        target = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", change)
        fields = review_page.linked_change_fields(change, target, self.server.review_cache.get().browser)
        return (list_page.STUDIO_CARD_PATH, urlencode({**fields, "outcome": outcome, "feedback": words})
                + receiver(review_page.linked_change_receivers(change, members, target)))

    def link_changes(self, case: ReviewPageFixture, row: list_page.ListRecord, keys: tuple[str, ...]) -> list_page.ListRecord:
        for key in keys:
            change_review.save_item_link(case.fixture.review_list, key.partition("/")[2], row.item.id, case.fixture.production)
            _ = the_list.link(row.keeper, row.item.id, (key,), source="test")
        self.build_snapshot(case)
        return list_page.ListRecord(row.keeper, list_records.load(row.keeper, row.item.id))

    def test_a_page_build_and_a_press_read_the_full_list_once(self) -> None:
        kinds = ("review", "studio", "changes")
        case, row, keys = self.filed_changes(len(kinds))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        row = self.link_changes(case, row, keys[1:2])
        forms = {kind: self.old_form(case, row, kind, key, "works", "") for kind, key in zip(kinds, keys, strict=True)}
        self.move_change(case, row, keys)
        with (patch.object(self.server, "root", case.root),
              patch.object(the_list, "change_item_records", wraps=the_list.change_item_records) as scans,
              patch.object(list_records, "read_item", wraps=list_records.read_item) as reads,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(change_page, "feature_review_id", return_value="")):
            self.build_snapshot(case)
            _ = self.server.review_cache.get()
            self.assertEqual((scans.call_count, reads.call_count), (1, 0))
            for number, (kind, form) in enumerate(forms.items()):
                with self.subTest(form=kind):
                    scans.reset_mock()
                    status, body = self.post(*form, origin=f"http://127.0.0.1:{self.port}",
                                             headers={send_hold.REQUEST_HEADER: send_hold.new_hold_id(),
                                                      review_page.SAVE_ATTEMPT_HEADER: f"{number:032x}"})
                    self.assertEqual(status, 200, body)
                    self.assertEqual(scans.call_count, 1)

    def test_a_change_from_another_process_starts_a_full_page_build(self) -> None:
        """The short page update reads the List links and not the change cards."""
        case, row, keys = self.filed_changes(2)
        self.move_change(case, row, keys)
        path, production = case.fixture.review_list, case.fixture.production
        root, index = record_store.list_root(), the_list.handoff_index_path()

        def short_update(snapshot: review_page.ReviewSnapshot) -> bool:
            moved = {source: stamp for source, stamp in snapshot.source_watch.moved().items()
                     if review_page.list_handoff_path(source, root, index)}
            self.assertTrue(moved)
            return review_page.only_list_handoffs(snapshot, moved)

        def edit() -> None:
            _ = change_review.edit_row(path, "C1", change_review.Visible("New words", "Open the page", "The page opens."),
                                       date(2026, 11, 2), production)

        def verdict() -> None:
            _ = change_review.record_verdict(path, "C2", "works", date(2026, 11, 2), production)

        snapshot = review_page.build_snapshot(case.root)
        list_records.item_store(row.keeper).path(row.item.id).touch()
        self.assertTrue(short_update(snapshot))
        for write in (edit, verdict):
            with self.subTest(write.__name__):
                snapshot = review_page.build_snapshot(case.root)
                write()
                self.assertFalse(short_update(snapshot))

    def test_verdict_from_an_old_page_needs_no_second_press(self) -> None:
        """The Studio form serves the desktop and the phone."""
        cases = [(kind, way, outcome) for kind in ("review", "studio", "changes") for way in ("direct", "stop", "undo")
                 for outcome in ("works", "not works")]
        case, row, keys = self.filed_changes(len(cases))
        path = case.fixture.review_list
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        row = self.link_changes(case, row, tuple(key for key, (kind, _, _) in zip(keys, cases, strict=True) if kind == "studio"))
        original = path.read_bytes()
        origin = f"http://127.0.0.1:{self.port}"
        presses = [(key, way, outcome, "The page is empty." if outcome == "not works" else "", send_hold.new_hold_id())
                   for key, (_, way, outcome) in zip(keys, cases, strict=True)]
        forms = {key: self.old_form(case, row, kind, key, outcome, words)
                 for (kind, _, _), (key, _, outcome, words, _) in zip(cases, presses, strict=True)}

        def press(index: int, *, hold: bool) -> tuple[int, bytes]:
            key, _, _, _, request = presses[index]
            headers = {send_hold.REQUEST_HEADER: request, review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
            return self.post(*forms[key], origin=origin, headers=headers | ({send_hold.HOLD_HEADER: "1"} if hold else {}))

        def saved(key: str) -> tuple[str, list[str], list[str]]:
            """Return the verdict, its log events and the messages of one change."""
            item = list_records.load(row.keeper, row.item.id)
            events = [str(entry.what) for entry in item.log if dict(entry.extra_keys).get("change") == key
                      and str(dict(entry.extra_keys).get("request")).startswith(change_review.LIST_VERDICT_MARK)]
            messages = [notice.words for notice in the_list.feedback_requests(item).values()
                        if review_page.card_url(key) in notice.words]
            return change_review.current_verdict(item_changes.cells(item, key)).words, events, messages

        def told(key: str) -> set[int]:
            """Return how many times each recipient got the verdict of one change."""
            title = item_changes.cells(list_records.load(row.keeper, row.item.id), key)["Change"]
            return set(Counter(cast(str, call.args[0]) for call in sent.call_args_list
                               if f"\nChange: {title}\n" in cast(str, call.args[2])).values())

        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            for index, (_, way, _, _, _) in enumerate(presses):
                if way == "undo":
                    self.assertEqual(press(index, hold=True)[0], 202)
            with self.list_stop():
                for index, (_, way, _, _, _) in enumerate(presses):
                    if way == "stop":
                        self.assertEqual(press(index, hold=True)[0], 202)
            self.move_change(case, row, keys)
            for index, (key, way, outcome, words, request) in enumerate(presses):
                with self.subTest(form=cases[index][0], way=way, outcome=outcome):
                    if way == "direct":
                        status, result = press(index, hold=False)
                        self.assertEqual(status, 200, result)
                    else:
                        self.assertTrue(self.server.send_holds.send_now(request))
                        status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{request}")
                        self.assertEqual(status, 200, result)
                    verdict = outcome + (": " + words if words else "")
                    self.assertEqual(saved(key), (verdict, [verdict], []), result)
                    status, body = press(index, hold=False)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(saved(key), (verdict, [verdict], []))
                    self.assertEqual(told(key), {1})
        self.assertEqual(the_list.feedback_requests(list_records.load(row.keeper, row.item.id)), {})
        self.assertEqual(path.read_bytes(), original)

    def test_held_press_waits_for_the_page_build_after_the_release(self) -> None:
        """The first build after a List stop can take longer than one send of the hold."""
        kinds = ("review", "studio")
        case, row, keys = self.filed_changes(len(kinds))
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\nsave.retry_seconds=1\n")
        self.shorten_save_retries()
        row = self.link_changes(case, row, keys[1:])
        words = "The page is empty."
        forms = {key: self.old_form(case, row, kind, key, "not works", words) for key, kind in zip(keys, kinds, strict=True)}
        holds = {key: send_hold.new_hold_id() for key in keys}
        # A press can publish its result after its reply. The page from before the stop has its own cache, which this cannot change.
        old = self.server.review_cache
        retained = old.retained
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            with self.list_stop():
                for index, key in enumerate(keys):
                    headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: holds[key],
                               review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    status, body = self.post(*forms[key], origin=f"http://127.0.0.1:{self.port}", headers=headers)
                    self.assertEqual(status, 202, body)
            self.move_change(case, row, keys)
            for key, kind in zip(keys, kinds, strict=True):
                with self.subTest(form=kind):
                    refused = threading.Semaphore(0)

                    def read() -> review_page.ReviewSnapshot:
                        try:
                            return retained()
                        except review_page.SnapshotNotReady:
                            refused.release()
                            raise

                    with patch.object(self.server, "review_cache", old), patch.object(old, "retained", read):
                        self.assertTrue(self.server.send_holds.send_now(holds[key]))
                        for _ in range(2):
                            self.assertTrue(refused.acquire(timeout=TEST_HANG_GUARD_SECS), "The hold did not send again.")
                        sent.assert_not_called()
                    status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{holds[key]}")
                    self.assertEqual(status, 200, result)
                    item = list_records.load(row.keeper, row.item.id)
                    self.assertEqual(change_review.current_verdict(item_changes.cells(item, key)).words, "not works: " + words)
                    told = Counter(cast(str, call.args[0]) for call in sent.call_args_list)
                    self.assertEqual(set(told.values()), {1})
                    sent.reset_mock()
        self.assertEqual(the_list.feedback_requests(list_records.load(row.keeper, row.item.id)), {})

    def test_old_verdict_on_a_changed_row_is_not_applied(self) -> None:
        case, row, (*keys, other) = self.filed_changes(5)
        path = case.fixture.review_list

        def agent_event(key: str) -> None:
            with patch.object(change_review, "_commit"):
                change_review.record_review_log(path, key.partition("/")[2], "The page has a new title.",
                                                case.fixture.production, who=case.fixture.unit.id)

        # The first event adds the log column to each row.
        agent_event(other)
        row = self.link_changes(case, row, tuple(keys[2:]))
        words = "The page is empty."
        forms = {key: self.old_form(case, row, kind, key, "not works", words)
                 for key, kind in zip(keys, ("review", "review", "studio", "studio"), strict=True)}

        for key in (keys[0], keys[2]):
            agent_event(key)
        self.move_change(case, row, tuple(keys))
        for key in (keys[1], keys[3]):
            agent_event(key)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for index, key in enumerate(keys):
                with self.subTest(key=key):
                    headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    for _ in range(2):
                        status, body = self.post(*forms[key], headers=headers)
                        self.assertEqual(status, 200, body)
                    sent.assert_called_once()
                    self.assertIn("The action was not applied.", cast(str, sent.call_args.args[2]))
                    self.assertIn(words, cast(str, sent.call_args.args[2]))
                    sent.reset_mock()
                    item = list_records.load(row.keeper, row.item.id)
                    self.assertEqual(change_review.current_verdict(item_changes.cells(item, key)).words, "")
                    self.assertIn(words, the_list.feedback_requests(item)[headers[send_hold.REQUEST_HEADER]].words)

    def test_old_verdict_without_a_change_becomes_a_message(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=2)
        key = "page-owner/C2"
        address, form = self.old_form(case, row, "review", key, "works", "")
        self.move_change(case, row, stored=(key,))
        before = {record.id for record in the_list.records(row.keeper)}
        headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: "a" * 32}
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            for _ in range(2):
                status, body = self.post(address, form, headers=headers)
                self.assertEqual(status, 200, body)
        message, = [record for record in the_list.records(row.keeper) if record.id not in before]
        self.assertIn(review_page.card_url(key), str(message))

    def test_a_write_during_the_check_of_an_old_form_does_not_refuse_the_press(self) -> None:
        case, row, keys = self.filed_changes(2)
        row = self.link_changes(case, row, keys[1:])
        forms = {key: self.old_form(case, row, kind, key, "not works", "The page is empty.")
                 for key, kind in zip(keys, ("review", "studio"), strict=True)}
        self.move_change(case, row, keys)
        read = change_move.read
        stopped: list[str] = []

        def changed_once(key: str, path: Path, item: list_records.ListItem,
                         members: staff.StaffSnapshot) -> change_move.ChangeHistory:
            if key not in stopped:
                stopped.append(key)
                raise list_records.ListError(f"{path} changed during the read.")
            return read(key, path, item, members)

        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[]),
              patch.object(change_move, "read", changed_once)):
            for index, key in enumerate(keys):
                with self.subTest(key=key):
                    headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    status, body = self.post(*forms[key], headers=headers)
                    self.assertEqual(status, 200, body)
                    item = list_records.load(row.keeper, row.item.id)
                    self.assertEqual(change_review.current_verdict(item_changes.cells(item, key)).words,
                                     "not works: The page is empty.")
        self.assertEqual(stopped, list(keys))

    def test_refused_press_from_an_old_changes_page_is_not_applied(self) -> None:
        """The page shows "Not saved" for this status and puts the form back with its words."""
        case, row, keys = self.filed_changes(4)
        receiver, verdict, feedback, question = keys
        path = case.fixture.review_list
        words = "The page is empty."
        forms = {key: self.old_form(case, row, "changes", key, "not works", words) for key in keys}
        asked, _ = review_page.submit(case.root, case.body(question, "question", "Which colors stay?"), case.status)
        assert isinstance(asked, change_page.MessageDelivery)
        case.status.release_owned_claims((asked.attempt,))
        original = path.read_bytes()
        self.move_change(case, row, keys)
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as earlier,
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            for index, (key, outcome, text) in enumerate(((verdict, "works", ""), (feedback, "feedback", "Keep the title.")), 10):
                headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                status, body = self.post("/console/changes.html", case.body(key, outcome, text), headers=headers)
                self.assertEqual(status, 200, body)
            self.assertEqual(sum("Keep the title." in cast(str, call.args[2]) for call in earlier.call_args_list), 1)
        keeper = staff.snapshot().by_id(row.keeper)
        assert keeper is not None
        item_changes.edit_change(path, "C1", lambda item, key: item_changes.route_change(item, key, keeper.id))
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            for index, (key, saved) in enumerate(((receiver, ""), (verdict, "works"), (feedback, ""), (question, ""))):
                with self.subTest(key=key):
                    request = send_hold.new_hold_id()
                    headers = {send_hold.REQUEST_HEADER: request, review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    for _ in range(2):
                        status, body = self.post(*forms[key], headers=headers)
                        self.assertEqual(status, 409, body)
                        reply = cast(dict[str, object], json.loads(body))
                        self.assertEqual((reply["applied"], reply["kept"]), (False, True))
                        self.assertTrue(reply["reason"])
                    sent.assert_called_once()
                    self.assertIn("The action was not applied.", cast(str, sent.call_args.args[2]))
                    self.assertIn(words, cast(str, sent.call_args.args[2]))
                    sent.reset_mock()
                    item = list_records.load(row.keeper, row.item.id)
                    self.assertEqual(change_review.current_verdict(item_changes.cells(item, key)).words, saved)
                    self.assertIn(words, the_list.feedback_requests(item)[request].words)
        self.assertEqual(path.read_bytes(), original)

    def test_old_review_press_on_a_change_that_leaves_its_item_is_not_applied(self) -> None:
        """The item loses the change after the server selects the ordinary handler. A Studio press keeps its first read."""
        case, row, keys = self.filed_changes(1)
        path = case.fixture.review_list
        original = path.read_bytes()
        words = "The page is empty."
        forms = {key: self.old_form(case, row, "review", key, "not works", words) for key in keys}
        self.move_change(case, row, keys)
        opened = review_page.opened_change
        lost: list[str] = []

        @contextmanager
        def without_holder(root: Path, item: review_items.ReviewItem, revision: str,
                           members: staff.StaffSnapshot) -> Generator[review_items.ReviewItem]:
            # A Review save has no session, so each read of the index is a new one.
            index = item_changes.index()
            _ = index.holders.pop(item.key)
            lost.append(item.key)
            with patch.object(item_changes, "index", return_value=index), opened(root, item, revision, members) as shown:
                yield shown

        with (patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(review_page, "opened_change", without_holder)):
            for index, key in enumerate(keys):
                with self.subTest(key=key):
                    request = send_hold.new_hold_id()
                    headers = {send_hold.REQUEST_HEADER: request, review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    for _ in range(2):
                        status, body = self.post(*forms[key], headers=headers)
                        self.assertEqual(status, 200, body)
                    self.assertEqual(lost, [key])
                    sent.assert_called_once()
                    self.assertIn("The action was not applied.", cast(str, sent.call_args.args[2]))
                    self.assertIn(words, cast(str, sent.call_args.args[2]))
                    item = list_records.load(row.keeper, row.item.id)
                    self.assertEqual(change_review.current_verdict(item_changes.cells(item, key)).words, "")
                    self.assertIn(words, the_list.feedback_requests(item)[request].words)
                    sent.reset_mock()
                    lost.clear()
        self.assertEqual(path.read_bytes(), original)

    def test_each_other_action_from_an_old_page_is_saved_once(self) -> None:
        """Later and Mark read are only on the Review page. The verdict test covers Works and Not works."""
        cases = [(kind, outcome) for kind in ("review", "studio", "changes") for outcome in ("feedback", "question", "validate")]
        cases += [("review", "later"), ("review", "read")]
        case, row, keys = self.filed_changes(len(cases))
        path = case.fixture.review_list
        asked, _ = review_page.submit(case.root, case.body(keys[-1], "question", "Which colors stay?"), case.status)
        assert isinstance(asked, change_page.MessageDelivery)
        case.status.release_owned_claims((asked.attempt,))
        question = case.status.slots(asked.page, asked.row).question
        assert isinstance(question, change_page.OpenQuestion)
        self.assertTrue(case.status.answer_question(asked.page, asked.row, question.question_id, "Blue and green."))
        row = self.link_changes(case, row, tuple(key for key, (kind, _) in zip(keys, cases, strict=True) if kind == "studio"))
        original = path.read_bytes()
        words = {key: "" if outcome == "read" else f"Keep the {kind} {outcome} colors."
                 for key, (kind, outcome) in zip(keys, cases, strict=True)}
        forms: dict[str, tuple[str, str]] = {}
        for key, (kind, outcome) in zip(keys, cases, strict=True):
            address, form = self.old_form(case, row, kind, key, outcome, words[key])
            forms[key] = address, form + ("&later=2099-12-02T18%3A30" if outcome == "later" else "")
            if kind == "review":
                self.assertIn(f'value="{outcome}"'.encode(), self.server.review_cache.get().body(key))

        def saved(key: str) -> tuple[list[str], list[str], list[str]]:
            """Return the events, the feedback and the open questions of one change."""
            item = list_records.load(row.keeper, row.item.id)
            events = [event.words for event in review_events.decode(item_changes.cells(item, key).get("Review log", ""))]
            return (events, [pair.question for pair in item.filed_exchanges if pair.source_key == key],
                    [entry.words for entry in list_question_delivery.work_questions(item, key)])

        self.move_change(case, row, keys)
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "feature_review_id", return_value="")):
            for index, (key, (kind, outcome)) in enumerate(zip(keys, cases, strict=True)):
                with self.subTest(form=kind, outcome=outcome):
                    before = saved(key)
                    headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id(), review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    status, body = self.post(*forms[key], headers=headers)
                    self.assertEqual(status, 200, body)
                    reply = cast(dict[str, object], json.loads(body))
                    # A reply with these fields shows a message in place of the action.
                    self.assertFalse({"kept", "studio_url"} & reply.keys(), body)
                    after = events, feedback, questions = saved(key)
                    added = events[len(before[0]):]
                    if outcome == "feedback":
                        self.assertEqual((feedback, questions), ([words[key]], []))
                    elif outcome == "question":
                        self.assertEqual(questions, [words[key]])
                    elif outcome == "validate":
                        page = change_page.ReviewPage(path, case.fixture.production, (key.partition("/")[2],), "")
                        self.assertTrue(case.status.slots(page, page.rows[0]).validation_requested)
                    elif outcome == "later":
                        self.assertEqual(len(added), 1, added)
                        self.assertRegex(added[0], "^Later until 2099-12-02.*: " + words[key])
                        self.assertIn(key, review_later.times())
                    else:
                        self.assertEqual(added, ["Marked read: " + question.question_id])
                    status, body = self.post(*forms[key], headers=headers)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(saved(key), after)
        self.assertEqual(the_list.feedback_requests(list_records.load(row.keeper, row.item.id)), {})
        self.assertEqual(path.read_bytes(), original)

    def press_studio_form(self, form: str, words: str) -> tuple[str, dict[str, object]]:
        """Press one button two times. Return the request and the first reply. The second press must change nothing."""
        request = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: request, review_page.SAVE_ATTEMPT_HEADER: request + "0" * 8}
        status, body = self.post(list_page.STUDIO_CARD_PATH, form, headers=headers)
        self.assertEqual(status, 200, body)
        keeper, _, identity = parse_qs(form)["studio_item"][0].partition("/")
        saved = list_records.load(staff.StaffId(keeper), identity)
        self.assertEqual(self.post(list_page.STUDIO_CARD_PATH, form, headers=headers)[0], 200)
        self.assertEqual(list_records.load(staff.StaffId(keeper), identity), saved)
        reply = cast(dict[str, object], json.loads(body))
        notices = the_list.feedback_requests(saved)
        self.assertEqual(request in notices, "kept" in reply, reply)
        if request in notices:
            self.assertEqual((reply["applied"], reply["words_saved"], notices[request].words.count(words)), (False, True, 1))
        return request, reply

    def test_fault_goes_to_the_owner_at_the_write_lock(self) -> None:
        case, row, (key,) = self.filed_changes(1)
        row = self.link_changes(case, row, (key,))
        self.move_change(case, row, (key,))
        words = "The title overlaps."
        _, form = self.old_form(case, row, "studio", key, "not works", words)
        write = change_review.checked_review_write

        @contextmanager
        def change_owner(path: Path, root: Path, check: Callable[[], object]) -> Generator[object]:
            _ = the_list.update(row.keeper, row.item.id, {"owner": case.fixture.showrunner_id}, source="nate")
            with write(path, root, check) as current:
                yield current

        with (patch.object(self.server, "root", case.root),
              patch.object(change_review, "checked_review_write", change_owner),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            _, reply = self.press_studio_form(form, words)
            self.assertNotIn("kept", reply)
            self.assertCountEqual([call.args[0] for call in sent.call_args_list if words in cast(str, call.args[2])],
                                  [case.fixture.showrunner_id, row.item.producer])

    def check_old_studio_forms_after_a_check_request(self, *, moved: bool) -> None:
        """A check request on one change gives the item to the showrunner. The forms of the other changes stay valid."""
        cases = ("feedback", "question", "validate", "works", "not works", "not works")
        case, row, (checked, *keys) = self.filed_changes(len(cases) + 1)
        path = case.fixture.review_list
        row = self.link_changes(case, row, (checked, *keys))
        if moved:
            self.move_change(case, row, (checked, *keys))
        _, check = self.old_form(case, row, "studio", checked, "validate", "Check the title.")
        words = {key: "" if outcome == "works" else f"Keep the {key} title." for key, outcome in zip(keys, cases, strict=True)}
        forms = {key: self.old_form(case, row, "studio", key, outcome, words[key])[1]
                 for key, outcome in zip(keys, cases, strict=True)}
        # A page has no receiver name when it cannot name a recipient.
        forms[keys[-1]] = urlencode([field for field in parse_qsl(forms[keys[-1]], keep_blank_values=True) if field[0] != "receiver"])
        if not moved:
            self.move_change(case, row, (checked, *keys))
        self.assertNotEqual(list_records.load(row.keeper, row.item.id).owner, case.fixture.showrunner_id)
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            _, reply = self.press_studio_form(check, "Check the title.")
            self.assertNotIn("kept", reply)
            self.assertEqual(list_records.load(row.keeper, row.item.id).owner, case.fixture.showrunner_id)
            for key, outcome in zip(keys, cases, strict=True):
                with self.subTest(key=key, outcome=outcome):
                    _, reply = self.press_studio_form(forms[key], words[key])
                    item = list_records.load(row.keeper, row.item.id)
                    verdict = change_review.current_verdict(item_changes.cells(item, key)).words
                    if outcome == "not works":
                        self.assertEqual(verdict, "not works: " + words[key])
                        recipients = (case.fixture.showrunner_id, row.item.producer)
                        self.assertCountEqual([call.args[0] for call in sent.call_args_list
                                               if words[key] in cast(str, call.args[2])], recipients)
                        self.assertEqual(reply["sent_to"], " and ".join(map(staff.snapshot().page_name, recipients)))
                        continue
                    self.assertNotIn("kept", reply)
                    self.assertEqual(verdict, "works" if outcome == "works" else "")
                    self.assertEqual([pair.question for pair in item.filed_exchanges if pair.source_key == key],
                                     [words[key]] if outcome == "feedback" else [])
                    self.assertEqual([entry.words for entry in list_question_delivery.work_questions(item, key)],
                                     [words[key]] if outcome == "question" else [])
                    page = change_page.ReviewPage(path, case.fixture.production, (key.partition("/")[2],), "")
                    self.assertEqual(case.status.slots(page, page.rows[0]).validation_requested, outcome == "validate")

    def test_old_studio_forms_from_before_the_move_after_a_check_request(self) -> None:
        self.check_old_studio_forms_after_a_check_request(moved=False)

    def test_old_studio_forms_after_a_check_request(self) -> None:
        self.check_old_studio_forms_after_a_check_request(moved=True)

    def test_studio_form_that_signs_the_recipients_is_valid_until_they_change(self) -> None:
        """An older page signs the owner and the producer, and has no field for the recipients."""
        case, row, keys = self.filed_changes(4)
        row = self.link_changes(case, row, keys)
        self.move_change(case, row, keys)
        cases = tuple(zip(keys, ("feedback", "not works", "validate", "not works"), strict=True))
        members = staff.snapshot()
        forms: list[tuple[str, str]] = []
        for key, outcome in cases:
            change = review_page.read_linked_changes(case.root, {key}, members, zone=user_zone())[key]
            target = review_actions.read_linked_change_target(f"{row.keeper}/{row.item.id}", change)
            fields = dict(parse_qsl(self.old_form(case, row, "studio", key, outcome, "Keep the title.")[1], keep_blank_values=True))
            forms.append((outcome, urlencode({**fields, "revision": review_page.linked_change_revision(
                change, target, with_recipients=True)})))
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            for index, (outcome, form) in enumerate(forms):
                with self.subTest(index=index, outcome=outcome):
                    _, reply = self.press_studio_form(form, "Keep the title.")
                    # The third press changes the owner.
                    self.assertEqual(reply.get("reason"), None if index < 3 else "This change changed. Check it again before saving.")

    def test_undo_after_the_move_cancels_a_press_from_each_old_page(self) -> None:
        kinds = ("review", "studio", "changes")
        case, row, keys = self.filed_changes(len(kinds))
        path = case.fixture.review_list
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
        row = self.link_changes(case, row, keys[1:2])
        original = path.read_bytes()
        origin = f"http://127.0.0.1:{self.port}"
        forms = {key: self.old_form(case, row, kind, key, "feedback", "Keep the title.")
                 for key, kind in zip(keys, kinds, strict=True)}
        holds = {key: send_hold.new_hold_id() for key in keys}
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            with self.list_stop():
                for index, key in enumerate(keys):
                    headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: holds[key],
                               review_page.SAVE_ATTEMPT_HEADER: f"{index:032x}"}
                    status, body = self.post(*forms[key], origin=origin, headers=headers)
                    self.assertEqual(status, 202, body)
            self.move_change(case, row, keys)
            saved = list_records.load(row.keeper, row.item.id)
            for key, kind in zip(keys, kinds, strict=True):
                with self.subTest(form=kind):
                    self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{holds[key]}/undo")[0], 200)
                    self.assertFalse(self.server.send_holds.send_now(holds[key]))
            sent.assert_not_called()
        self.assertEqual(list_records.load(row.keeper, row.item.id), saved)
        self.assertEqual(path.read_bytes(), original)

    def test_undo_keeps_a_change_cancelled_after_release(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=1)
        path = case.fixture.review_list
        original = path.read_bytes()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        form = case.card_body(self.server.review_cache.get(), "page-owner/C1", "feedback", "Keep the title.")
        hold, attempt = send_hold.new_hold_id(), "a" * 32
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: attempt}
        with self.list_stop():
            status, body = self.post(review_page.PAGE_PATH, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
            self.assertEqual(status, 202, body)
        self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{hold}/undo")[0], 200)
        self.move_change(case, row)
        saved = list_records.load(row.keeper, row.item.id)
        self.assertFalse(self.server.send_holds.send_now(hold))
        attempts = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
        self.assertIs(attempts.outcome(attempt, case.status), serve.ReviewSaveAttemptState.UNDONE)
        self.assertEqual(list_records.load(row.keeper, row.item.id), saved)
        self.assertEqual(path.read_bytes(), original)

    def test_damaged_hold_recovers_the_saved_change_after_restart(self) -> None:
        self.check_damaged_moved_save(Family.CHANGES)

    def test_damaged_hold_recovers_the_saved_question_after_restart(self) -> None:
        self.check_damaged_moved_save(Family.QUESTIONS)

    def test_damaged_moved_change_waits_for_the_original_words(self) -> None:
        self.check_damaged_moved_save(Family.CHANGES, other_words="Keep the title.")

    def check_damaged_moved_save(self, family: Family, *, other_words: str = "") -> None:
        words = "Keep the filters."
        if family is Family.QUESTIONS:
            case, key, row = self.filed_studio_team_question()
            form = case.body(key, "answer", words)
            button = "Answer"
        else:
            case, _, row = self.filed_studio_team_question(changes=1)
            key = "page-owner/C1"
            form = case.card_body(self.server.review_cache.get(), key, "feedback", words)
            button = "Feedback"
        hold, attempt = send_hold.new_hold_id(), "1" * 32
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: attempt,
                   "Content-Type": "application/x-www-form-urlencoded"}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        with self.list_stop():
            status, _, reply = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers)
            self.assertEqual((status, reply.get("hold")), (202, hold))
            self.assertTrue(self.server.send_holds.stop_when_idle(TEST_HANG_GUARD_SECS))
        if family is Family.QUESTIONS:
            _ = the_list.close(row.keeper, row.item.id, "Finished the work.", source=case.fixture.unit.name,
                               assigned_to=the_list.ListCloseCaller(case.fixture.unit, True))
            list_settings.write_routes(list_records.folder(row.keeper), {family: Route.MOVED})
        else:
            self.move_change(case, row)
        self.assertEqual(self.server.review_attempts.start_save(attempt), hold)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            url = moved_saves.save_message(case.status, key, hold, button, words, deliver=self.server.deliver_list_notice)
            saved = list_records.load(row.keeper, row.item.id)
            notice, = [event.what for event in saved.log if isinstance(event.what, list_records.PageFeedback)]
            self.assertEqual((notice.request, notice.state), (hold, "sent"))
            self.assertIn(words, notice.words)
            folder = self.server.store_folder / send_hold.HOLD_FOLDER
            _ = (folder / f"{hold}.json").write_text("{")
            attempts = serve.ReviewSaveAttempts(self.server.review_attempts.folder)
            restarted = serve.StudioSendHolds(folder, send_hold.replay_to("127.0.0.1", self.port), attempts=attempts)
            self.addCleanup(restarted.stop_if_idle)
            with patch.object(self.server, "review_attempts", attempts), patch.object(self.server, "send_holds", restarted):
                restarted.recover()
                path = f"{send_hold.HOLD_PATH}/{hold}"
                self.assertEqual(self.held_http("GET", path)[0], 404)
                if other_words:
                    receipt = attempts.folder / hold[:2] / f"{hold}.json"
                    before = receipt.read_bytes()
                    changed = urlencode([(name, other_words if name == "feedback" else value)
                                         for name, value in parse_qsl(form, keep_blank_values=True)])
                    self.assertEqual(self.held_http("POST", review_page.PAGE_PATH, changed.encode(), headers=headers),
                                     (202, "held", {"hold": hold, "seconds": 0}))
                    self.assertEqual(receipt.read_bytes(), before)
                    self.assertEqual(list_records.load(row.keeper, row.item.id), saved)
                    send.assert_called_once()
                status, _, result = self.held_http("POST", review_page.PAGE_PATH, form.encode(), headers=headers)
                self.assertEqual((status, result.get("outcome"), result.get("studio_url")), (200, "saved", url), result)
                self.assertEqual(notice.action, "moved-form")
                self.assertEqual(attempts.outcome(attempt, case.status), serve.SavedReviewAttempt(True, hold, studio_url=url))
            send.assert_called_once()
        self.assertEqual(list_records.load(row.keeper, row.item.id), saved)

    def test_interrupted_change_saves_keep_each_request(self) -> None:
        case, _, row = self.filed_studio_team_question(changes=1)
        path = case.fixture.review_list
        original = path.read_bytes()
        key, words = "page-owner/C1", "Keep the filters."
        form = case.card_body(self.server.review_cache.get(), key, "feedback", words)
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        requests = [(send_hold.new_hold_id(), str(n) * 32) for n in (1, 2)]
        with self.list_stop():
            for hold, attempt in requests:
                headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold, review_page.SAVE_ATTEMPT_HEADER: attempt}
                status, body = self.post(review_page.PAGE_PATH, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
                self.assertEqual(status, 202, body)
        self.move_change(case, row)
        for hold, attempt in requests:
            self.assertEqual(self.server.review_attempts.start_save(attempt), hold)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            first, second = requests
            url = moved_saves.save_message(case.status, key, first[0], "Feedback", words,
                                           deliver=self.server.deliver_list_notice)
            status, report = self.review_save_report(form, first[1], "Lost reply.")
            self.assertEqual((status, report.get("studio_url")), (200, url))
            self.assertEqual(self.review_save_report(form, second[1], "Lost reply.")[0], 202)
            for hold, attempt in requests:
                self.assertTrue(self.server.send_holds.send_now(hold))
                status, _, result = self.held_http("GET", f"{send_hold.HOLD_PATH}/{hold}")
                self.assertEqual(status, 200, result)
                self.assertEqual(self.review_save_report(form, attempt, "Lost reply.")[1]["outcome"], "saved")
        saved = list_records.load(row.keeper, row.item.id)
        notice, = [event.what for event in saved.log if isinstance(event.what, list_records.PageFeedback)]
        self.assertEqual((notice.request, notice.state), (first[0], "sent"))
        self.assertIn(words, notice.words)
        self.assertEqual([pair.question for pair in saved.filed_exchanges if pair.source_key == key], [words])
        self.assertEqual(path.read_bytes(), original)

    def test_old_change_form_follows_the_current_link(self) -> None:
        case, _, original = self.filed_studio_team_question()
        keeper = original.keeper
        keys = ("hana/A1", "hana/D1", "hana/C1")
        family = Family.CHANGES
        list_settings.write_routes(list_records.folder(keeper), {family: Route.MOVED})
        records = tuple(family_move.PlannedRecord(key=key, path="hana.md", digest="", item=original.item.id,
                                                  open=True, group="history") for key in keys)
        stored = family_move.PlannedRecord(key="hana/C2", path="hana.md", digest="", item=family_move.STORED,
                                           open=False, group="stored")
        family_move.write_plan(family_move.Plan(family, keeper, (stored,)))
        self.assertIs(moved_saves.destination(stored["key"]), moved_saves.StoredRecord.WITHOUT_ITEM)
        for key in keys[:2]:
            self.assertFalse(moved_saves.is_moved(key))
        family_move.write_plan(family_move.Plan(family, keeper, (*records, stored)))
        target = the_list.add(keeper, "Check the new layout", owner=case.fixture.unit.id, source="test", changes={})
        requests = {key: send_hold.new_hold_id() for key in keys}
        for key in keys:
            with self.subTest(key=key):
                self.assertTrue(moved_saves.is_moved(key))
                planned = moved_saves.destination(key)
                assert isinstance(planned, list_records.ScannedListRow)
                self.assertEqual(planned.item.id, original.item.id)
                _ = the_list.link(keeper, target.id, (key,), source="test")
                request = requests[key]
                url = moved_saves.save_message(case.status, key, request, "Feedback", "Use blue.", deliver=lambda notice: None)
                self.assertIn(target.id, url)
                notice = the_list.feedback_requests(list_records.load(keeper, target.id))[request]
                self.assertIn("Use blue.", notice.words)
                self.assertIn(review_page.card_url(key), notice.words)
                self.assertNotIn(request, the_list.feedback_requests(list_records.load(keeper, original.item.id)))

        def deliver(delivery: review_actions.ListFeedbackDelivery) -> None:
            the_list.deliver_feedback(delivery.keeper, delivery.identity, delivery.request,
                                      lambda _, feedback: replace(feedback, state="sent"))

        key = "hana/C1"
        request = requests[key]
        current = the_list.add(keeper, "Check the colors", owner=case.fixture.unit.id, source="test", changes={})
        _ = the_list.unlink(keeper, target.id, (key,), source="test")
        _ = the_list.link(keeper, current.id, (key,), source="test")
        with moved_saves.shared_change_targets():
            holder = moved_saves.destination(key)
            assert isinstance(holder, list_records.ScannedListRow)
            self.assertEqual(holder.item.id, current.id)
            retry = moved_saves.save_message(case.status, key, request, "Feedback", "Use blue.", deliver=deliver)
        self.assertIn(target.id, retry)
        self.assertEqual(the_list.feedback_requests(list_records.load(keeper, target.id))[request].state, "sent")
        again = moved_saves.save_message(case.status, key, request, "Feedback", "Use blue.",
                                         deliver=lambda notice: self.fail("The message was already sent."))
        self.assertEqual(again, retry)
        fresh = send_hold.new_hold_id()
        url = moved_saves.save_message(case.status, key, fresh, "Feedback", "Use blue.", deliver=deliver)
        self.assertIn(current.id, url)
        received = the_list.feedback_requests(list_records.load(keeper, current.id))
        self.assertNotIn(request, received)
        self.assertEqual(received[fresh].state, "sent")

        for linked in ("hana/C2", "hana/C3"):
            with self.subTest(linked=linked):
                _ = the_list.link(keeper, target.id, (linked,), source="test")
                self.assertIn(target.id, moved_saves.save_message(
                    case.status, linked, send_hold.new_hold_id(), "Feedback", "Keep this.", deliver=deliver))

        family_move.plan_path(family).unlink()
        for missing in keys:
            with self.subTest(missing=missing):
                self.assertTrue(moved_saves.is_moved(missing))
                with self.assertRaises(FileNotFoundError):
                    _ = moved_saves.save_message(case.status, missing, send_hold.new_hold_id(), "Feedback",
                                                 "Keep this.", deliver=deliver)

    def test_moved_bug_keeps_held_words_picture_and_first_message(self) -> None:
        case, _, row = self.filed_studio_team_question()
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, row.keeper)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        key = review_items.submission_review_key(saved)
        proof = put_old_proof_in_note(saved).proof
        original = saved.path.read_bytes()
        family = Family.INVESTIGATIONS
        held = send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: held,
                   review_page.SAVE_ATTEMPT_HEADER: "e" * 32}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        form = case.body(key, "feedback", "Keep the menu.")
        status, body = self.post(review_page.PAGE_PATH, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
        self.assertEqual(status, 202, body)
        _ = the_list.link(row.keeper, row.item.id, (key,), source="nate")
        planned = family_move.PlannedRecord(key=key, path=str(saved.path), digest="", item=row.item.id,
                                             open=True, group="history")
        plan = family_move.Plan(family, row.keeper, (planned,))
        family_move.write_plan(plan)
        family_move.missing_words(plan)[row.item.id].save()
        list_settings.write_routes(list_records.folder(row.keeper), {family: Route.MOVED})
        run = reply_proofs.ProofMoveRun(dry_run=False, configured_vaults=lambda: ())
        self.assertEqual(investigation.move_reply_proof(saved.path, run=run), 0)
        self.assertEqual(reply_proofs.read(saved.details.proof_identity(saved.id)).reply, proof)
        scoped = new_item_dialog.read_submission_key(saved.key)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            self.assertTrue(self.server.send_holds.send_now(held))
            status, _, result = self.held_http("GET", f"{send_hold.HOLD_PATH}/{held}")
            self.assertEqual(status, 200, result)
            for expected in (review_submissions.ScreenshotAttachment.ATTACHED,
                             review_submissions.ScreenshotAttachment.ALREADY_ATTACHED):
                self.assertIs(review_submissions.attach_submission_screenshot(scoped, base64.b64decode(PNG)), expected)
                review_submissions.recover_stored_question_messages(case.root, stopping=lambda: False)
            self.assertEqual(sent.call_count, 3)
            self.assertIsInstance(save_receipts.check(review_page.PAGE_PATH, headers, form.encode(), held), save_receipts.Done)
            partial = send_hold.new_hold_id()
            _ = moved_saves.save_message(case.status, saved.key, partial, "Feedback", "Use File.", deliver=lambda _: None)
            self.assertIsInstance(save_receipts.moved_receipt(case.root, key, partial, "Use File."), save_receipts.Partly)
            for _ in range(2):
                _ = moved_saves.save_message(case.status, saved.key, partial, "Feedback", "Use File.")
            self.assertIsInstance(save_receipts.moved_receipt(case.root, key, partial, "Use File."), save_receipts.Done)
            self.assertEqual(sent.call_count, 4)
        messages = the_list.feedback_requests(list_records.load(row.keeper, row.item.id))
        self.assertTrue(any("Keep the menu." in notice.words for notice in messages.values()))
        self.assertIn(saved.words, messages[saved.request_id].words)
        picture = messages["screenshot/" + saved.request_id].words.splitlines()[-1]
        self.assertEqual(Path(picture).read_bytes(), base64.b64decode(PNG))
        with review_submissions.scoped_submission(scoped) as located:
            record = located.record
            assert isinstance(record, investigation.Investigation)
            details = replace(located.details, assignment=new_item_dialog.ChosenAssignee(row.keeper))
            investigation.write_review_submission(saved.path, record, details)
        self.assertEqual(investigation.load(row.keeper, saved.id).submission, details)
        for changed in (True, False):
            self.assertIs(review_submissions.answer(saved.key, "Use the menu.", row.keeper), changed)
        self.assertEqual(investigation.load(row.keeper, saved.id).answer, "Use the menu.")
        self.assertEqual(saved.path.read_bytes(), original)

    def test_new_questions_after_move_use_list_paths(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        members = staff.snapshot()
        keeper = review_submissions.list_producer(conf.read("console"), members)
        assert isinstance(keeper, staff.StaffRow)
        list_settings.write_routes(list_records.folder(keeper.id), {Family.QUESTIONS: Route.MOVED})
        scope = read_production(owner, members)
        identities = update_registration.QuestionStaff.for_record(members)
        folder = update_registration.question_folder(scope.doc, identities)
        assert isinstance(folder, update_registration.QuestionFolder)
        with patch.object(update_registration, "review_open_question",
                          return_value=update_registration.ReviewedQuestion("Checked", "Checked")):
            title = "Which color should the page use?"
            entry = update_registration.QuestionForReview(title, "", title)
            update_registration.replace_outstanding(scope, update_registration.outstanding_path(scope),
                update_registration.ReplaceOutstanding((entry,)), identities=identities)
            for unit, title in ((case.fixture.unit.id, "Which layout should the page use?"),
                                ("", "Which font should the page use?")):
                parts = update_registration.QuestionParts(ask=title, context="Both choices fit the page.",
                                                          items=[], recommend="", choices=[])
                update_registration.ask(scope, title, parts, unit, update_registration.Ranking(), identities=identities)
        refusal = case.file_refusal(case.fixture.unit)
        page = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id))
        paths = {record.path for record in update_registration.question_records(scope, identities)}
        self.assertEqual(len(paths), 5)
        self.assertIn(refusal.path, paths)
        self.assertIn(page.path, paths)
        self.assertEqual(paths, {list_records.item_store(keeper.id).path(item.id) for item in the_list.records(keeper.id)})
        self.assertEqual(list(folder.path.glob("*.md")), [])

    def test_old_browser_after_staff_close(self) -> None:
        case, key, row = self.filed_studio_team_question()
        path = case.question_path(key)
        before = path.read_bytes()
        planned = family_move.PlannedRecord(key=key, path=str(path), digest="", item=row.item.id,
                                             open=True, group="history")
        family_move.write_plan(family_move.Plan(Family.QUESTIONS, row.keeper, (planned,)))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        closed = the_list.close(row.keeper, row.item.id, "Finished the work.", source=case.fixture.unit.name,
                                assigned_to=the_list.ListCloseCaller(case.fixture.unit, True))
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        action = "/console/changes.html"
        body = case.body(key, "answer", "Keep this width.")
        request = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: request}
        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            status, result = self.post(action, body, headers=headers)
            self.assertEqual(status, 200, result[:100])
            sent.assert_called_once()
        receipt = save_receipts.check(action, headers, body.encode(), request)
        self.assertIsInstance(receipt, save_receipts.Done)
        item = list_records.load(row.keeper, row.item.id)
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        self.assertIn("Keep this width.", the_list.feedback_requests(item)[request].words)
        self.assertEqual(path.read_bytes(), before)

    def test_release_saves_to_the_closed_item_after_the_move(self) -> None:
        case, key, row = self.filed_studio_team_question()
        form = case.body(key, "answer", "Keep this layout.")
        held = "d" * 24
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: held,
                   review_page.SAVE_ATTEMPT_HEADER: "e" * 32}
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        first = "a" * 24
        prior = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: first,
                 review_page.SAVE_ATTEMPT_HEADER: "b" * 32}
        early = case.body(key, "answer", "Keep the title.") + "&revision=old"
        status, body = self.post(review_page.PAGE_PATH, early, origin=f"http://127.0.0.1:{self.port}", headers=prior)
        self.assertEqual(status, 202, body)
        with self.list_stop():
            status, body = self.post(review_page.PAGE_PATH, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
            self.assertEqual(status, 202, body)
        before = the_list.close(row.keeper, row.item.id, "Finished the work.", source=case.fixture.unit.name,
                                assigned_to=the_list.ListCloseCaller(case.fixture.unit, True))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            self.assertTrue(self.server.send_holds.send_now(first))
            status, _, initial = self.held_result(f"{send_hold.HOLD_PATH}/{first}")
            self.assertEqual(status, 200, initial)
            self.assertTrue(self.server.send_holds.send_now(held))
            status, _, result = self.held_result(f"{send_hold.HOLD_PATH}/{held}")
            self.assertEqual(status, 200, result)
            self.assertIn("reveal=1", str(result["studio_url"]))
            self.assertEqual(initial["studio_url"], result["studio_url"])
            self.assertEqual([call.args[0] for call in sent.call_args_list], [before.owner, before.owner])
        item = list_records.load(row.keeper, row.item.id)
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        self.assertEqual((item.owner, item.marks), (before.owner, before.marks))
        earlier, notice = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertEqual(earlier.request, first)
        self.assertIn("Keep the title.", earlier.words)
        self.assertEqual(notice.request, held)
        self.assertIn("Keep this layout.", notice.words)

    def test_restart_sends_the_pending_message_once(self) -> None:
        case, key, row = self.filed_studio_team_question()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(self.server, "deliver_list_notice"):
            status, body = self.post(review_page.PAGE_PATH, case.body(key, "answer", "Use blue."))
            self.assertEqual(status, 200, body)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            list_page.recover_pending(case.root)
            list_page.recover_pending(case.root)
            sent.assert_called_once()
            self.assertIn("Use blue.", cast(str, sent.call_args.args[2]))
        item = list_records.load(row.keeper, row.item.id)
        notice, = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertEqual(notice.state, "sent")

    def test_closed_record_files_one_working_question(self) -> None:
        case, _, row = self.filed_studio_team_question()
        key = case.question("Choose the other layout.")
        path = case.question_path(key)
        record = update_registration.read_question_record(path)
        update_registration.write_question_record(replace(record, status="closed"))
        original = path.read_bytes()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        form = case.body(key, "answer", "Use green.")
        request = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: request}
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 200, body)
            self.assertEqual(self.post(review_page.PAGE_PATH, form, headers=headers), (status, body))
            receipt = save_receipts.check(review_page.PAGE_PATH, headers, form.encode(), request)
            assert isinstance(receipt, save_receipts.Done)
            self.assertEqual(receipt.response["studio_url"], cast(dict[str, str], json.loads(body))["studio_url"])
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], record.owner)
            self.assertIn("Use green.", cast(str, sent.call_args.args[2]))
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        self.assertIn(f"L{item.number}", cast(dict[str, str], json.loads(body))["studio_url"])
        self.assertEqual(item.item_type, list_records.ItemType.QUESTION)
        self.assertEqual(item.state, list_records.ItemState.WORKING)
        self.assertEqual(item.owner, record.owner)
        assert item.conversation is not None
        opening, = item.conversation.messages
        self.assertEqual(opening.words.count("Use green."), 1)
        self.assertIn("Answer", opening.words)
        self.assertIn(review_page.card_url(key), opening.words)
        self.assertEqual(path.read_bytes(), original)

    def test_owner_leaves_before_the_question_lock(self) -> None:
        case, _, row = self.filed_studio_team_question()
        key = case.question("Choose a size.")
        record = update_registration.read_question_record(case.question_path(key))
        update_registration.write_question_record(replace(record, status="closed"))
        members = staff.snapshot()
        self.assertIsNotNone(members.by_id(record.owner))
        self.assertNotEqual(record.owner, row.keeper)
        remaining = replace(members, rows=tuple(member for member in members.rows if member.id != record.owner))
        locks = investigation.recipient_locks

        @contextmanager
        def after_departure(*owners: staff.StaffId) -> Generator[None]:
            with locks(*owners), staff.supplied_snapshot(remaining):
                yield

        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        form = case.body(key, "answer", "Use the small size.")
        headers = {send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
        with (patch.object(investigation, "recipient_locks", after_departure),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 200, body)
            self.assertEqual(self.post(review_page.PAGE_PATH, form, headers=headers), (status, body))
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], row.keeper)
            self.assertIn("Use the small size.", cast(str, sent.call_args.args[2]))
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        self.assertIn(item.id, cast(dict[str, str], json.loads(body))["studio_url"])
        self.assertEqual((item.item_type, item.state, item.owner),
                         (list_records.ItemType.QUESTION, list_records.ItemState.WORKING, row.keeper))
        assert item.conversation is not None
        opening, = item.conversation.messages
        self.assertIn("Use the small size.", opening.words)

    def test_old_form_retries_missing_keeper_and_list_address(self) -> None:
        case, _, row = self.filed_studio_team_question()
        key = case.question("Choose the menu color.")
        record = update_registration.read_question_record(case.question_path(key))
        update_registration.write_question_record(replace(record, status="closed"))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\nsave.retry_seconds=1\n")
        self.shorten_save_retries()
        producer = review_submissions.list_producer
        receipt = review_actions.submission_list_receipt
        for fault, words in (("keeper", "Use blue."), ("address", "Use green.")):
            failures = 0

            def read_keeper(settings: conf.ConfigRead, members: staff.StaffSnapshot
                            ) -> staff.StaffRow | review_submissions.PageOwnerUnavailable:
                nonlocal failures
                if fault == "keeper" and failures < 2:
                    failures += 1
                    return review_submissions.PageOwnerUnavailable()
                return producer(settings, members)

            def read_item(saved: review_submissions.SavedSubmission, members: staff.StaffSnapshot) -> dict[str, object]:
                nonlocal failures
                if fault == "address" and failures < 2:
                    failures += 1
                    with patch.object(list_records, "load", side_effect=OSError("List read interrupted.")):
                        return receipt(saved, members)
                return receipt(saved, members)

            before = {item.id for item in the_list.records(row.keeper)}
            request = send_hold.new_hold_id()
            headers = {send_hold.REQUEST_HEADER: request, review_page.SAVE_ATTEMPT_HEADER: send_hold.action_id(request),
                       "Content-Type": "application/x-www-form-urlencoded"}
            if fault == "address":
                headers[send_hold.HOLD_HEADER] = "1"
            with (self.subTest(fault=fault), patch.object(review_submissions, "list_producer", read_keeper),
                  patch.object(review_actions, "submission_list_receipt", read_item),
                  patch.object(review_save_bug, "_send", return_value="sent to save-holder"),
                  patch.object(review_save_bug, "save_failed", wraps=review_save_bug.save_failed) as failed,
                  patch.object(review_save_bug, "save_succeeded", wraps=review_save_bug.save_succeeded) as succeeded,
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
                form = case.body(key, "answer", words).encode()
                status, hold, reply = self.held_http("POST", review_page.PAGE_PATH, form, headers=headers)
                self.assertEqual((status, hold, reply.get("hold")), (202, "held", request), reply)
                if fault == "address":
                    self.assertTrue(self.server.send_holds.send_now(request))
                result = self.server.send_holds.result(request, wait=TEST_HANG_GUARD_SECS)
                self.assertIsInstance(result, send_hold.HeldResponse)
                self.assertEqual(failures, 2)
                self.assertEqual([call.args[3] for call in failed.call_args_list], [send_hold.action_id(request)] * 2)
                self.assertTrue(self.review_posts.wait_until_none_run())
                succeeded.assert_called_once_with(review_save_bug.SavePage.REVIEW)
                status, _, reply = self.held_result(f"{send_hold.HOLD_PATH}/{request}")
                self.assertEqual(status, 200, reply)
                self.assertNotIn("reason", reply)
                self.assertNotIn("save_fault", reply)
                self.assertTrue(reply["words_saved"])
                sent.assert_called_once()
                self.assertEqual(sent.call_args.args[0], record.owner)
                self.assertIn(words, cast(str, sent.call_args.args[2]))
                item, = [item for item in the_list.records(row.keeper) if item.id not in before]
                self.assertIn(item.id, str(reply["studio_url"]))
                assert item.conversation is not None
                opening, = item.conversation.messages
                self.assertEqual(opening.words.count(words), 1)

    def test_one_result_read_waits_until_the_save_fault_is_cleared(self) -> None:
        case, key, row = self.filed_studio_team_question()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        clear_fault = review_save_bug.save_succeeded
        clearing, release, reading = threading.Event(), threading.Event(), threading.Event()
        read_result = self.server.send_holds.result

        def read_started(hold_id: str, *, wait: float) -> send_hold.HeldResponse | send_hold.HoldState:
            reading.set()
            return read_result(hold_id, wait=wait)

        def held_clear(page: review_save_bug.SavePage) -> None:
            clearing.set()
            _ = release.wait(TEST_HANG_GUARD_SECS)
            clear_fault(page)

        request = send_hold.new_hold_id()
        headers = {send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: request,
                   review_page.SAVE_ATTEMPT_HEADER: send_hold.action_id(request),
                   "Content-Type": "application/x-www-form-urlencoded"}
        with (patch.object(review_save_bug, "save_succeeded", held_clear),
              patch.object(send_hold, "HANDLER_EXIT_SECONDS", TEST_HANG_GUARD_SECS),
              patch.object(send_hold, "result_wait", return_value=TEST_HANG_GUARD_SECS),
              patch.object(self.server.send_holds, "result", read_started),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
              ThreadPoolExecutor(1) as pool):
            try:
                status, _, reply = self.held_http("POST", review_page.PAGE_PATH,
                                                  case.body(key, "answer", "Use blue.").encode(), headers=headers)
                self.assertEqual(status, 202, reply)
                self.assertTrue(self.server.send_holds.send_now(request))
                self.assertTrue(clearing.wait(TEST_HANG_GUARD_SECS))
                read = pool.submit(self.held_http, "GET", f"{send_hold.HOLD_PATH}/{request}")
                self.assertTrue(reading.wait(TEST_HANG_GUARD_SECS))
                with self.assertRaises(TimeoutError):
                    _ = read.result(timeout=0.2)
            finally:
                release.set()
            status, _, reply = read.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(status, 200, reply)

    def test_failed_message_enters_the_server_retry(self) -> None:
        case, key, row = self.filed_studio_team_question()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as failed:
            status, body = self.post(review_page.PAGE_PATH, case.body(key, "answer", "Use blue."))
            self.assertEqual(status, 200, body)
            failed.assert_called_once()
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            self.server.resend_list_words()
            self.server.resend_list_words()
            sent.assert_called_once()
        notice, = the_list.feedback_requests(list_records.load(row.keeper, row.item.id)).values()
        self.assertEqual(notice.state, "sent")

    def test_studio_answer_to_registered_question_after_move(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        members = staff.snapshot()
        keeper = review_submissions.list_producer(conf.read("console"), members)
        assert isinstance(keeper, staff.StaffRow)
        list_settings.write_routes(list_records.folder(keeper.id), {Family.QUESTIONS: Route.MOVED})
        scope = read_production(owner, members)
        identities = update_registration.QuestionStaff.for_record(members)
        title = "Which layout should the page use?"
        parts = update_registration.QuestionParts(ask=title, context="Both choices fit the page.",
                                                  items=[], recommend="", choices=[])
        with patch.object(update_registration, "review_open_question",
                          return_value=update_registration.ReviewedQuestion("Checked", "Checked")):
            update_registration.ask(scope, title, parts, case.fixture.unit.id, update_registration.Ranking(),
                                    identities=identities)
        record, = update_registration.question_records(scope, identities)
        key = review_items.question_record_key(record)
        _ = self.enterContext(patch.object(self.server, "delivery_status", case.status))
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = self.enterContext(patch.object(self.server, "review_cache", cache))
        form = case.refusal_answer(cache.get(), key, "Keep the draft.")
        headers = {review_page.SAVE_ATTEMPT_HEADER: "a" * 32, review_page.DELIVERY_RESULT_HEADER: "1"}
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            status, body = self.post(review_page.PAGE_PATH, form, headers=headers)
            self.assertEqual(status, 200, body)
            sent.assert_called_once()
        item = list_records.load(keeper.id, record.path.stem)
        self.assertEqual(update_registration.read_question_record(record.path).status, "closed")
        assert item.conversation is not None
        self.assertEqual(item.conversation.messages[-1].request, "review/" + "a" * 32)
        self.assertFalse(the_list.has_open_question_to_nate(item))

    def test_only_a_repeated_browser_answer_after_the_move_returns_the_saved_answer(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        members = staff.snapshot()
        keeper = review_submissions.list_producer(conf.read("console"), members)
        assert isinstance(keeper, staff.StaffRow)
        list_settings.write_routes(list_records.folder(keeper.id), {Family.QUESTIONS: Route.MOVED})
        scope = read_production(owner, members)
        identities = update_registration.QuestionStaff.for_record(members)
        title = "Which layout should the page use?"
        parts = update_registration.QuestionParts(ask=title, context="Both choices fit the page.",
                                                  items=[], recommend="", choices=[])
        with patch.object(update_registration, "review_open_question",
                          return_value=update_registration.ReviewedQuestion("Checked", "Checked")):
            update_registration.ask(scope, title, parts, case.fixture.unit.id, update_registration.Ranking(),
                                    identities=identities)
        record, = update_registration.question_records(scope, identities)
        key = review_items.question_record_key(record)
        revision = urlencode({"question_revision": change_browser.question_route(record, members).signature})
        action = "/console/changes.html"

        def form(words: str) -> str:
            return case.body(key, "answer", words) + "&" + revision

        def answer(words: str, hold: str) -> tuple[int, dict[str, object]]:
            status, body = self.post(action, form(words),
                                     headers={send_hold.REQUEST_HEADER: hold})
            if status == 202:
                # The earlier save of this question still sends its message.
                saved = self.server.send_holds.result(hold, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(saved, send_hold.HeldResponse), saved
                status, body = saved.status, saved.body
            return status, cast(dict[str, object], json.loads(body))

        with (patch.object(self.server, "root", case.root),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            first, second, third = (send_hold.new_hold_id() for _ in range(3))
            for _ in range(2):
                self.assertEqual(answer("Keep the draft.", first), (200, {"answer": "Keep the draft."}))
            self.assertEqual(update_registration.read_question_record(record.path).status, "closed")
            self.assertEqual(the_list.feedback_requests(list_records.load(keeper.id, record.path.stem)), {})
            self.assertEqual(answer("Use the other draft.", second)[0], 200)
            notice, = the_list.feedback_requests(list_records.load(keeper.id, record.path.stem)).values()
            self.assertIn("Use the other draft.", notice.words)

            def receipt(request: str) -> send_hold.Receipt:
                return save_receipts.check(action, {}, form("Keep the draft.").encode(), request)

            # The saved record names its request, so the receipt does not need the hold.
            with patch.object(review_link, "review_root", return_value=self.server.delivery_status.root):
                self.assertEqual(receipt(first), send_hold.Done({"answer": "Keep the draft."}))
                self.assertEqual(receipt(third), send_hold.NotDone())
            self.assertEqual(sum("Keep the draft." in cast(str, call.args[2]) for call in sent.call_args_list), 1)
            status, reply = answer("Keep the draft.", third)
            self.assertEqual((status, reply["outcome"]), (200, "saved"))
            notices = the_list.feedback_requests(list_records.load(keeper.id, record.path.stem))
            self.assertEqual(["Use the other draft." in notices[second].words, "Keep the draft." in notices[third].words],
                             [True, True])
            self.assertEqual(sum("Keep the draft." in cast(str, call.args[2]) for call in sent.call_args_list), 2)
            self.assertEqual(answer("Keep the draft.", first), (200, {"answer": "Keep the draft."}))
            self.assertEqual(len(the_list.feedback_requests(list_records.load(keeper.id, record.path.stem))), 2)

            # A record of an earlier release names no request. Its equal words prove nothing.
            status_file = self.server.delivery_status.path(
                change_page.ReviewPage(record.path, record.path.parent, (record.path.stem,), ""), record.path.stem)
            stored = cast(dict[str, dict[str, object]], json.loads(status_file.read_text()))
            self.assertEqual(stored["user_answer"].pop("request"), send_hold.action_id(first))
            _ = status_file.write_text(json.dumps(stored))
            with patch.object(review_link, "review_root", return_value=self.server.delivery_status.root):
                self.assertEqual(receipt(first), send_hold.NotDone())

    def test_a_form_without_a_request_id_is_a_repeat_only_until_nate_sends_other_words(self) -> None:
        case = self.review_fixture()
        owner = case.ready_submission_recipient()
        members = staff.snapshot()
        keeper = review_submissions.list_producer(conf.read("console"), members)
        assert isinstance(keeper, staff.StaffRow)
        folder = list_records.folder(keeper.id)
        scope = read_production(owner, members)
        identities = update_registration.QuestionStaff.for_record(members)
        action = "/console/changes.html"
        self.server.root = case.root

        def restart() -> None:
            self.server.send_holds = serve.StudioSendHolds(
                self.server.root / send_hold.HOLD_FOLDER, send_hold.replay_to("127.0.0.1", self.port),
                attempts=self.server.review_attempts)

        restart()
        for family_route in (Route.SOURCE, Route.MOVED):
            list_settings.write_routes(folder, {Family.QUESTIONS: Route.MOVED})
            parts = update_registration.QuestionParts(ask=f"Which layout is right for {family_route.value}?",
                                                      context="Both choices fit the page.", items=[], recommend="", choices=[])
            with patch.object(update_registration, "review_open_question",
                              return_value=update_registration.ReviewedQuestion("Checked", "Checked")):
                update_registration.ask(scope, parts["ask"], parts, case.fixture.unit.id, update_registration.Ranking(),
                                        identities=identities)
            record, = (record for record in update_registration.question_records(scope, identities) if record.status == "open")
            key = review_items.question_record_key(record)
            revision = urlencode({"question_revision": change_browser.question_route(record, members).signature})

            def answer(words: str, form_key: str = key, form_revision: str = revision) -> tuple[int, dict[str, object]]:
                status, body = self.post(action, case.body(form_key, "answer", words) + "&" + form_revision)
                return status, cast(dict[str, object], json.loads(body))

            def notices(identity: str = record.path.stem) -> list[str]:
                return [notice.words.rsplit("\n", 1)[-1]
                        for notice in the_list.feedback_requests(list_records.load(keeper.id, identity)).values()]

            with (self.subTest(first_answer=family_route.value),
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed())):
                list_settings.write_routes(folder, {Family.QUESTIONS: family_route})
                for _ in range(2):
                    self.assertEqual(answer("Keep the draft."), (200, {"answer": "Keep the draft."}))
                if family_route is Route.SOURCE:
                    # The closed question refuses other words, so the first answer is still the last one.
                    self.assertGreaterEqual(answer("Use the other draft.")[0], 400)
                    self.assertEqual(answer("Keep the draft."), (200, {"answer": "Keep the draft."}))
                    list_settings.write_routes(folder, {Family.QUESTIONS: Route.MOVED})
                    self.assertEqual(answer("Keep the draft."), (200, {"answer": "Keep the draft."}))
                self.assertEqual(notices(), [])
                expected: list[str] = []
                for words in ("Use the other draft.", "Keep the draft."):
                    expected.append(words)
                    for _ in range(2):
                        self.assertEqual(answer(words)[0], 200)
                        self.assertEqual(notices(), expected)
                def saves(words: str, *, new: bool) -> None:
                    expected.extend([words] * new)
                    self.assertEqual(answer(words)[0], 200)
                    self.assertEqual(notices(), expected)

                restart()
                saves("Keep the draft.", new=False)
                saves("Use the other draft.", new=True)
                restart()
                saves("Keep the draft.", new=True)
                # Other words that wait in a hold file are later words too.
                waiting = send_hold.new_hold_id()
                form = case.body(key, "answer", "Use the third draft.") + "&" + revision
                _ = self.server.send_holds.hold(action, {}, form.encode(), 600, request_id=waiting)
                saves("Keep the draft.", new=True)
                saves("Keep the draft.", new=False)
                self.assertTrue(self.server.send_holds.undo(waiting))
                # So are words from the page of the List item.
                item_page = urlencode({"action": "reply", "keeper": keeper.id, "id": record.path.stem, "text": "Wait."}).encode()
                with self.server.send_holds.direct(list_page.PAGE_PATH, {}, item_page, send_hold.new_hold_id()) as direct:
                    assert isinstance(direct, send_hold.DirectSave)
                    direct.result = send_hold.HeldResponse(200, "application/json", b"{}")
                saves("Keep the draft.", new=True)
                saves("Keep the draft.", new=False)
                # An unread log keeps the words. It proves no repeat.
                with patch.object(save_log, "sends", side_effect=PermissionError("fixture")):
                    saves("Keep the draft.", new=True)
                with patch.object(save_log, "sends", side_effect=AssertionError("A form with a request ID needs no log.")):
                    status, body = self.post(action, form, headers={send_hold.REQUEST_HEADER: send_hold.new_hold_id()})
                    self.assertEqual(status, 200, body)

    def test_close_registered_refusal_after_move(self) -> None:
        case, _, row = self.filed_studio_team_question()
        record = case.file_refusal(case.fixture.unit)
        key = review_items.question_record_key(record)
        card = "close-refusal/" + key.split("/", 1)[1] + "/" + update_registration.staff_question_exchange_id(record.item)
        form = urlencode({"card": card, "token": self.server.new_item_token})
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(change_page, "send_to_staff") as sent:
            status, body = self.post(for_you_page.CLEAR_PATH, form, origin=f"http://127.0.0.1:{self.port}")
            self.assertEqual(status, 200, body)
            sent.assert_not_called()
        self.assertEqual(update_registration.read_question_record(record.path).status, "closed")

    @legacy_question_store()
    def test_close_before_move_needs_no_message(self) -> None:
        case, _, row = self.filed_studio_team_question()
        record = case.file_refusal(case.fixture.unit)
        key = review_items.question_record_key(record)
        card = "close-refusal/" + key.split("/", 1)[1] + "/" + update_registration.staff_question_exchange_id(record.item)
        form = urlencode({"card": card, "token": self.server.new_item_token})
        request = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: request}
        with (patch.object(review_link, "review_root", return_value=self.server.root),
              self.server.send_holds.direct(for_you_page.CLEAR_PATH, headers, form.encode(), request) as pending):
            assert isinstance(pending, send_hold.DirectSave)
            for_you.clear_card(card)
            list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
            self.assertIsInstance(save_receipts.check(for_you_page.CLEAR_PATH, headers, form.encode(), request),
                                  save_receipts.Done)
            later = save_receipts.decide(self.server.root, for_you_page.CLEAR_PATH, {"card": card},
                                         key, request, "", float("inf"))
            self.assertIsInstance(later.receipt, save_receipts.NotDone)
            # A POST over a damaged file has a later time. The first store in the save log keeps the receipt.
            file = self.server.root / send_hold.HOLD_FOLDER / f"{request}.json"
            stored = cast(send_hold.PendingFile, json.loads(file.read_text()))
            first = stored.get("received", stored["due"])
            stored["received"] = stored["due"] = float("inf")
            _ = file.write_text(json.dumps(stored))
            self.assertIsInstance(save_receipts.check(for_you_page.CLEAR_PATH, headers, form.encode(), request),
                                  save_receipts.NotDone)
            stored["first_stored"] = first
            _ = file.write_text(json.dumps(stored))
            self.assertIsInstance(save_receipts.check(for_you_page.CLEAR_PATH, headers, form.encode(), request),
                                  save_receipts.Done)
            pending.result = send_hold.HeldResponse(200, "application/json", b"{}")

    def test_question_alias_uses_the_planned_item(self) -> None:
        case, _, row = self.filed_studio_team_question()
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        key = update_registration.staff_question_source_key(update_registration.read_question_record(saved.path))
        planned = family_move.PlannedRecord(key=key, path=str(saved.path), digest="", item=row.item.id,
                                             open=True, group="history")
        family_move.write_plan(family_move.Plan(Family.QUESTIONS, row.keeper, (planned,)))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for name in (key, "submission/question/" + saved.request_id, saved.key):
                page = self.request(review_page.PAGE_PATH + "?" + urlencode({"filed": name}))
                url = cast(dict[str, str], json.loads(page.body))["url"]
                self.assertIn(row.item.id, url)
                status, body = self.post(review_page.PAGE_PATH, case.body(name, "answer", "Use blue."))
                self.assertEqual(status, 200, body)
                self.assertEqual(cast(dict[str, str], json.loads(body))["studio_url"], url)
            self.assertEqual(sent.call_count, 3)
        self.assertEqual(len(the_list.records(row.keeper)), 1)

    def test_close_item_keeps_the_refusal_open(self) -> None:
        case, _, row = self.filed_studio_team_question()
        record = case.file_refusal(case.fixture.unit)
        key = review_items.question_record_key(record)
        cache = review_page.ReviewSnapshotCache(case.root, start_worker=False)
        self.addCleanup(cache.close)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        identity = f"L{route.destination.number}"
        before = list_records.load(row.keeper, identity)
        card = "close-refusal/" + key.split("/", 1)[1] + "/" + update_registration.staff_question_episode_id("previous")
        form = urlencode({"card": card, "token": self.server.new_item_token})
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        request = send_hold.new_hold_id()
        headers = {send_hold.REQUEST_HEADER: request}
        self.assertIsInstance(save_receipts.check(for_you_page.CLEAR_PATH, headers, form.encode(), request),
                              save_receipts.NotDone)
        with (patch.object(self.server, "review_cache", cache),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            for _ in range(2):
                status, body = self.post(for_you_page.CLEAR_PATH, form, origin=f"http://127.0.0.1:{self.port}", headers=headers)
                self.assertEqual(status, 200, body)
                self.assertIn(identity, cast(dict[str, str], json.loads(body))["studio_url"])
            sent.assert_called_once()
        receipt = save_receipts.check(for_you_page.CLEAR_PATH, headers, form.encode(), request)
        assert isinstance(receipt, save_receipts.Done)
        self.assertIn(identity, str(receipt.response["studio_url"]))
        after = list_records.load(row.keeper, identity)
        self.assertEqual((after.state, after.marks, after.owner), (before.state, before.marks, before.owner))
        notice, = [entry.what for entry in after.log if isinstance(entry.what, list_records.PageFeedback)]
        self.assertIn("Close item", notice.words)
        self.assertIn(review_page.card_url(key), notice.words)

    def test_a_closed_item_keeps_the_request_of_a_moved_bug_open(self) -> None:
        case, _, row = self.filed_studio_team_question()
        with investigation.file_for_list(investigation.InvestigationPurpose.BUG_REPORT):
            saved = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.BUG, row.keeper),
                                              initial_delivery=review_submissions.InitialDelivery())
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()):
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
        destination = investigation.load(saved.owner, saved.id).list_destination
        assert isinstance(destination, ListDestination)
        item = list_records.load(row.keeper, f"L{destination.number}")
        plan = family_move.make_plan(Family.INVESTIGATIONS)
        family_move.write_plan(plan)
        for write in family_move.missing_words(plan).values():
            write.save()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.INVESTIGATIONS: Route.MOVED})
        original = saved.path.read_bytes()
        closed = the_list.close(row.keeper, item.id, "Finished the work.", source="nate")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            change_page.recover_review_messages(change_page.DeliveryStatus(case.root))
            sent.assert_called_once()
            self.assertIn(saved.words, cast(str, sent.call_args.args[2]))
            self.assertEqual(change_page.resend_submission_reply(saved.key), saved.id)
            self.assertEqual(sent.call_count, 2)
        self.assertTrue(review_submissions.answer(saved.key, "The label was wrong.", saved.owner))
        self.assertFalse(review_submissions.answer(saved.key, "The label was wrong.", saved.owner))
        with self.assertRaisesRegex(Exception, "not waiting for a reply"):
            _ = change_page.resend_submission_reply(saved.key)
        with self.assertRaisesRegex(Exception, "no longer accepts this reply"):
            _ = review_submissions.answer(saved.key, "Another answer.", saved.owner)
        current = list_records.load(row.keeper, item.id)
        self.assertIs(current.state, list_records.ItemState.CLOSED)
        self.assertEqual((current.owner, current.marks), (closed.owner, closed.marks))
        self.assertEqual(investigation.load(saved.owner, saved.id).answer, "The label was wrong.")
        self.assertEqual(saved.path.read_bytes(), original)

    def test_late_answer_on_a_closed_item_stays_unread_until_a_read(self) -> None:
        case, _, row = self.filed_studio_team_question()
        saved = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.BUG, row.keeper),
                                          initial_delivery=review_submissions.InitialDelivery())
        key = review_items.submission_review_key(saved)
        listed = the_list.add(row.keeper, "Repair the label", owner=row.keeper, source="nate", changes={})
        _ = the_list.link(row.keeper, listed.id, (key,), source="nate")
        plan = family_move.Plan(Family.INVESTIGATIONS, row.keeper, (family_move.PlannedRecord(
            key=key, path=str(saved.path), digest="", item=listed.id, open=True, group="history"),))
        family_move.write_plan(plan)
        family_move.missing_words(plan)[listed.id].save()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.INVESTIGATIONS: Route.MOVED})
        _ = the_list.close(row.keeper, listed.id, "Finished the work.", source="nate")

        def unread() -> list[tuple[str, str]]:
            item = list_records.load(row.keeper, listed.id)
            self.assertIs(item.state, list_records.ItemState.CLOSED)
            self.assertNotIn(key, {card.key for card in review_items.read_open(case.root)})
            replies = [(entry.what.identity.source_key, entry.what.words) for entry in item.log
                       if isinstance(entry.what, list_records.ReturnedAnswer)
                       and entry.what.identity in list_records.unread_answer_ids(item)]
            chip = list_page.action_state(row.keeper, item)["reply_chip"]
            self.assertEqual(chip == "answered", bool(replies), chip)
            return replies

        before = unread()
        for changed in (True, False):
            self.assertIs(review_submissions.answer(saved.key, "The label was wrong.", saved.owner), changed)
            late = [reply for reply in unread() if reply not in before]
            self.assertEqual([words for _, words in late], ["The label was wrong."])
        _ = the_list.mark_read(row.keeper, listed.id, source="nate")
        self.assertEqual(unread(), [])
        self.assertFalse(review_submissions.answer(saved.key, "The label was wrong.", saved.owner))
        self.assertEqual(unread(), [])

    def test_new_investigation_waits_on_its_item_for_a_producer(self) -> None:
        case, _, row = self.filed_studio_team_question()
        family_move.write_plan(family_move.Plan(Family.INVESTIGATIONS, row.keeper, ()))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.INVESTIGATIONS: Route.MOVED})
        producer = fixture_member("producer", name="layout-owner")
        unavailable = review_submissions.ListFilingUnavailable("Cannot read the producer map.")

        def send() -> tuple[review_submissions.SavedSubmission, list_records.ListItem]:
            request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, producer.id),
                              page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
            saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
            record = saved.record
            assert isinstance(record, investigation.Investigation)
            assert isinstance(record.list_destination, ListDestination)
            return saved, list_records.load(row.keeper, f"L{record.list_destination.number}")

        with patch.object(review_submissions, "_list_filing_producer", return_value=unavailable):
            saved, item = send()
            self.assertEqual((item.owner, item.producer), (producer.id, row.keeper))
            with self.assertRaisesRegex(OSError, "Cannot read the producer map"):
                review_actions.ensure_submission_list_item(saved.address)
            self.assertIsInstance(review_submissions.list_filing_route(saved), review_submissions.ListFilingUnavailable)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for _ in range(2):
                review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
            sent.assert_called_once()
        self.assertEqual(list_records.load(row.keeper, item.id).producer, producer.id)
        self.assertIsInstance(review_submissions.list_filing_route(saved), dict)
        before = {item.id for item in the_list.records(row.keeper)}
        with patch.object(record_store, "list_keeper", return_value=None), self.assertRaisesRegex(OSError, "no active producer"):
            _ = send()
        self.assertEqual({item.id for item in the_list.records(row.keeper)}, before)

    def new_moved_investigation(self) -> tuple[review_submissions.SavedSubmission, list_records.ListItem, staff.StaffId,
                                              change_page.DeliveryStatus]:
        """Save a new investigation on its item while nobody can read its producer."""
        case, _, row = self.filed_studio_team_question()
        family_move.write_plan(family_move.Plan(Family.INVESTIGATIONS, row.keeper, ()))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.INVESTIGATIONS: Route.MOVED})
        producer = fixture_member("producer", name="layout-owner")
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, producer.id),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        with patch.object(review_submissions, "_list_filing_producer",
                          return_value=review_submissions.ListFilingUnavailable("Cannot read the producer map.")):
            saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        record = saved.record
        assert isinstance(record, investigation.Investigation)
        assert isinstance(record.list_destination, ListDestination)
        return saved, list_records.load(row.keeper, f"L{record.list_destination.number}"), producer.id, case.status

    def test_first_answer_after_the_close_of_a_new_investigation(self) -> None:
        saved, item, _, _ = self.new_moved_investigation()
        keeper = item.producer
        _ = the_list.close(keeper, item.id, "Finished the work.", source="nate")
        record = investigation.load(saved.owner, item.id)
        self.assertEqual((record.state, record.answered, record.read), (investigation.InvestigationState.READ, "", ""))
        for changed in (True, False):
            self.assertIs(review_submissions.answer(saved.key, "The label was wrong.", saved.owner), changed)
        current = list_records.load(keeper, item.id)
        self.assertIs(current.state, list_records.ItemState.CLOSED)
        self.assertEqual(investigation.load(saved.owner, item.id).answer, "The label was wrong.")
        self.assertEqual(list_page.action_state(keeper, current)["reply_chip"], "answered")
        self.assertTrue(list_records.unread_answer_ids(current))
        _ = the_list.mark_read(keeper, item.id, source="nate")
        self.assertFalse(list_records.unread_answer_ids(list_records.load(keeper, item.id)))

    def test_close_before_the_producer_recovery_keeps_the_first_message(self) -> None:
        saved, item, producer, status = self.new_moved_investigation()
        keeper = item.producer
        closed = the_list.close(keeper, item.id, "Finished the work.", source="nate")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for _ in range(2):
                review_actions.recover_submission_deliveries(status, review_page.PAGE_PATH)
            sent.assert_called_once()
            self.assertIn(saved.words, cast(str, sent.call_args.args[2]))
        current = list_records.load(keeper, item.id)
        self.assertEqual((current.state, current.closed, current.producer), (closed.state, closed.closed, producer))
        self.assertEqual(current.unread_since, closed.unread_since)
        self.assertIsInstance(review_submissions.list_filing_route(saved), dict)
        self.assertTrue(review_submissions.answer(saved.key, "The label was wrong.", saved.owner))

    def test_later_producer_change_stays_after_the_producer_recovery(self) -> None:
        for returned in (False, True):
            with self.subTest(returned=returned):
                saved, item, _, status = self.new_moved_investigation()
                other = fixture_member("producer", name="page-owner")
                keeper = item.producer
                _ = the_list.update(keeper, item.id, {"producer": other.id}, source="nate")
                if returned:
                    _ = the_list.update(keeper, item.id, {"producer": keeper}, source="nate")
                _ = the_list.close(keeper, item.id, "Finished the work.", source="nate")
                with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                    review_actions.recover_submission_deliveries(status, review_page.PAGE_PATH)
                self.assertEqual(list_records.load(keeper, item.id).producer, keeper if returned else other.id)
                self.assertIsInstance(review_submissions.list_filing_route(saved), dict)

    def test_new_investigation_waits_in_the_server_for_a_list_keeper(self) -> None:
        case, _, row = self.filed_studio_team_question()
        family_move.write_plan(family_move.Plan(Family.INVESTIGATIONS, row.keeper, ()))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.INVESTIGATIONS: Route.MOVED})
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=30\n")
        words = "Find why the label moved."
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, row.keeper), words=words,
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        held = send_hold.new_hold_id()
        headers = {"Origin": f"http://127.0.0.1:{self.port}", send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: held}
        before = {item.id for item in the_list.records(row.keeper)}
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
            reply = self.new_item_http(self.new_item_body(request), headers=headers)
            self.assertEqual(reply.status, 202, reply.body)
            with patch.object(record_store, "list_keeper", return_value=None):
                _ = self.server.send_holds.send_now(held)
                self.assertIs(self.server.send_holds.result(held, wait=0), send_hold.HoldState.PENDING)
            self.assertEqual({item.id for item in the_list.records(row.keeper)}, before)
            kept = cast(dict[str, str], json.loads((self.server.root / send_hold.HOLD_FOLDER / f"{held}.json").read_text()))
            self.assertIn(words, base64.b64decode(kept["body"]).decode())
            _ = self.server.send_holds.send_now(held)
            self.finish_new_item_posts()
            self.assertIsInstance(self.server.send_holds.result(held), send_hold.HeldResponse)
        item, = [item for item in the_list.records(row.keeper) if item.id not in before]
        assert isinstance(item.report, list_records.ListReport)
        self.assertEqual(item.report.words, words)

    def moved_submission(self, words: str) -> tuple[review_submissions.SavedSubmission, str, staff.StaffId]:
        """File one old question of nate, give it a List item and register it as the move does."""
        case, _, row = self.filed_studio_team_question()
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper), words=words,
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        record = update_registration.read_question_record(saved.path)
        review_actions.ensure_submission_list_item(saved.address)
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        the_list.save_moved_history(row.keeper, item.id, answer_sources.moved_question(
            record, item, ListDestination(row.keeper, item.number), staff.snapshot(), was_open=True))
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        return saved, item.id, row.keeper

    def runner_question(self, words: str) -> tuple[review_submissions.SavedSubmission, str, staff.StaffId]:
        """Ask a showrunner a question from New item after the move of the questions."""
        return self.runner_item(QUESTION_FORM, words)

    def runner_item(self, form: SentForm, words: str, *, assigned: bool = False,
                    filer: staff.StaffRow | None = None
                    ) -> tuple[review_submissions.SavedSubmission, str, staff.StaffId]:
        """Send one New item, and give its List item. An assigned item goes to a producer, with a showrunner as its assignee.

        A filer is an agent that files the item with its own words.
        """
        question = form.kind is new_item_dialog.SubmissionKind.QUESTION
        base = self.runner_fixture
        if not self.share_runner_fixture or base is None or (base.family, base.route) != (form.family, form.route):
            case, _, row = self.filed_studio_team_question()
            base = RunnerFixture(form.family, form.route, case, row.keeper, case.ready_submission_recipient(), QuestionAgents())
            self.runner_fixture = base
        recipient = base.agents.asked if form.to_producer or assigned else base.runner
        if form.route is Route.MOVED:
            if not question:
                family_move.write_plan(family_move.Plan(form.family, base.keeper, ()))
            list_settings.write_routes(list_records.folder(base.keeper), {form.family: Route.MOVED})
        # The dialog sends a report to a producer only. An older report can have a showrunner.
        purpose = (investigation.InvestigationPurpose.BUG_REPORT if form.kind is new_item_dialog.SubmissionKind.BUG
                   else investigation.InvestigationPurpose.LIST_INVESTIGATION)
        with (investigation.file_for_list(purpose),
              patch.object(review_submissions, "_list_filing_producer", return_value=base.agents.producer),
              nullcontext() if question else patch.object(review_submissions, "base_kind", return_value="producer")):
            request = replace(base.case.submission_request(form.kind, recipient.id), words=words, page="studio",
                              page_recipient=new_item_dialog.PageRecipient.SELECTED)
            delivery = review_submissions.InitialDelivery()
            if filer is not None:
                request = replace(request, notice=new_item_dialog.SubmissionNotice(form.kind, True, new_item_dialog.CommandFiling(
                    new_item_dialog.StaffFiler(filer.id), new_item_dialog.FilingWords.FILER)))
                delivery = review_submissions.InitialDelivery(author=filer)
            if assigned:
                request = replace(request, page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                                  assignment=new_item_dialog.ChosenAssignee(base.runner.id))
            saved = review_submissions.submit(request, initial_delivery=(
                    review_submissions.NO_INITIAL_DELIVERY if question and not assigned
                    else delivery))
            review_actions.ensure_submission_list_item(saved.address)
        place = review_submissions.list_place(saved.key)
        assert place is not None
        keeper, identity = place
        return saved, identity, keeper

    def question_agents(self, saved: review_submissions.SavedSubmission) -> tuple[staff.StaffRow, staff.StaffRow, staff.StaffRow]:
        """Return the showrunner that nate asked, its producer and the holder of the last resort duty."""
        waiting = new_item_dialog.read_submission_key(saved.key)
        runner = staff.snapshot().by_id(waiting.recipient_id)
        assert runner is not None
        agents = self.runner_fixture.agents if self.runner_fixture is not None else QuestionAgents()
        producer, last = agents.producer, agents.last
        rows = producer_map.ProducerMapSnapshot({runner.id.lower(): producer.id.lower()})
        _ = self.enterContext(patch.object(producer_map, "read_rows", return_value=rows))
        return runner, producer, last

    def route_agents(self, saved: review_submissions.SavedSubmission) -> tuple[staff.StaffRow, ...]:
        """Return each agent of the route in order. A producer that nate asked has no other producer."""
        asked, producer, last = self.question_agents(saved)
        return (asked, last) if asked.kind == producer.kind else (asked, producer, last)

    def assigned_item(self, form: SentForm) -> tuple[review_submissions.SavedSubmission, str, staff.StaffId,
                                                     tuple[staff.StaffRow, staff.StaffRow, staff.StaffRow]]:
        """Send one New item with an assignee. Give its assignee, its producer and the holder of the last resort duty."""
        saved, identity, keeper = self.runner_item(form, "Find why the label moved.", assigned=True)
        producer, mapped, last = self.question_agents(saved)
        item = list_records.load(keeper, identity)
        assignee = staff.snapshot().by_id(staff.StaffId(item.owner))
        assert assignee is not None
        self.assertEqual((saved.owner, item.producer), (producer.id, producer.id))
        self.assertNotEqual(assignee.id, producer.id)
        # The producer of the item is the second agent, also when the map gives the assignee another producer.
        rows = producer_map.ProducerMapSnapshot({assignee.id.lower(): mapped.id.lower()})
        _ = self.enterContext(patch.object(producer_map, "read_rows", return_value=rows))
        return saved, identity, keeper, (assignee, producer, last)

    def first_wait(self, saved: review_submissions.SavedSubmission) -> str:
        """Return the ID of the first wait of a New item."""
        sent = new_item_dialog.read_submission_key(saved.key)
        return saved.id if sent.kind is new_item_dialog.SubmissionKind.QUESTION else sent.item_id

    def first_messages(self) -> tuple[dict[str, str], dict[str, str]]:
        """Send the first messages that wait. Return the messages of the New item and the copies of its assignee, by receiver."""
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            review_actions.recover_submission_deliveries(self.server.delivery_status, review_page.PAGE_PATH)
        primary: dict[str, str] = {}
        copies: dict[str, str] = {}
        for call in send.call_args_list:
            message = cast(str, call.args[2])
            messages = copies if "You are the assignee." in message.splitlines()[0] else primary
            receiver = cast(str, call.args[0]).removeprefix("staff:")
            self.assertNotIn(receiver, messages)
            messages[receiver] = message
        return primary, copies

    def assert_reply_text(self, message: str, form: SentForm, reply: review_submissions.ListReply, command: str) -> None:
        """Check that the message ends with the answer command, and that only a report has the guide, one time."""
        self.assertEqual(reply.command, command)
        question = form.kind is new_item_dialog.SubmissionKind.QUESTION
        self.assertEqual(bool(reply.guide), not question)
        self.assertTrue(message.endswith("\n\n" + (command if question else reply.guide + "\n" + command)), message)
        self.assertEqual((message.count("Answer with the result or a decision."), message.count(command)), (0 if question else 1, 1))

    def record_order(self, saved: review_submissions.SavedSubmission, identity: str, sent: list[tuple[staff.StaffId, str]]
                     ) -> Callable[..., None]:
        """Check that each order has the full words and the full answer command, and keep it."""
        scoped = new_item_dialog.read_submission_key(saved.key)
        noun = scoped.kind.value
        question = saved.id if scoped.kind is new_item_dialog.SubmissionKind.QUESTION else scoped.item_id
        sent_words = {"question": "asked a question", "investigation": "sent an investigation"}.get(noun, f"sent a {noun}")

        def record(recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
            self.assertTrue(urgent and once_key)
            self.assertTrue(text.startswith(f"URGENT: nate {sent_words} on List item "), text)
            self.assertIn(f"\nnate's {noun}: {saved.words}", text)
            self.assertRegex(text, f"the_list.py answer {identity} --keeper .* --question {question} --text '<your answer>'")
            self.assertEqual(text.count(ANSWER_GUIDE), noun != "question")
            self.assertNotIn(saved.details.reply_exchange, text)
            sent.append((recipient.id, text))
        return record

    def answer_as(self, member: staff.StaffRow, identity: str, question: str, words: str) -> str:
        """Run the answer command as this member. Return its refusal, or no text after a save."""
        with redirect_stderr(io.StringIO()) as errors, patch.dict(os.environ, {"CODEX_THREAD_ID": member.current_session}):
            code = the_list.main(["answer", identity, "--question", question, "--text", words])
        self.assertEqual(code, 1 if errors.getvalue() else 0)
        return errors.getvalue()

    def answer_output(self, member: staff.StaffRow, identity: str, question: str, words: str) -> str:
        """Save an answer as this member, and return the output of the command."""
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.answer_as(member, identity, question, words), "")
        return output.getvalue()

    def test_a_notice_of_a_moved_question_has_the_words_of_the_item(self) -> None:
        saved, identity, keeper = self.moved_submission("Which width should the page use?")
        text = saved.path.read_text(encoding="utf-8")
        _ = saved.path.write_text(text.replace("Which width", "Which obsolete width"), encoding="utf-8")
        with review_submissions.submission_for_delivery(saved.address) as located:
            assert isinstance(located, review_submissions.LocatedSubmission)
            self.assertEqual(located.saved().path, list_records.item_store(keeper).path(identity))
            self.assertEqual(located.saved().words, "Which width should the page use?")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            review_actions.recover_submission_deliveries(self.server.delivery_status, review_page.PAGE_PATH)
            sent.assert_called_once()
            notice = cast(str, sent.call_args.args[2])
        self.assertIn("Which width should the page use?", notice)
        self.assertNotIn("obsolete", notice)

    def test_reply_resend_and_delivery_agree_for_a_moved_question(self) -> None:
        saved, identity, keeper = self.moved_submission("Which width should the page use?")
        path = list_records.item_store(keeper).path(identity)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            self.assertEqual(change_page.resend_submission_reply(saved.key), saved.id)
            sent.assert_called_once()
        self.assertTrue(update_registration.pending_review_reply(update_registration.read_question_record(path)))
        # The second question replaces the first. The owner answers it, nate reads the answer, and the item closes.
        opened = list_records.load(keeper, identity).conversation
        assert opened is not None
        first = opened.messages[0].id
        ask = the_list.save_message(keeper, identity, sender=Nate.USER, action=ConversationAction.ASK,
                                    words="Which one is wide?", request="second", recipient=keeper,
                                    supersedes=frozenset({first}))
        assert ask is not None
        _ = the_list.save_message(keeper, identity, sender=keeper, action=ConversationAction.REPLY,
                                  words="The left one.", request="reply", reply_to=ask.message.id)
        closed = the_list.mark_read(keeper, identity, source=list_records.PAGE_SOURCE)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        assert closed.conversation is not None
        self.assertEqual(closed.conversation.cancelled, {first})
        with self.assertRaisesRegex(the_list.ActionChanged, "no open reply"):
            _ = the_list.save_message(keeper, identity, sender=keeper, action=ConversationAction.REPLY,
                                      words="The first answer.", request="late", reply_to=first)
        with self.assertRaisesRegex(Exception, "not waiting for a reply"):
            _ = change_page.resend_submission_reply(saved.key)
        with self.assertRaisesRegex(Exception, "no longer accepts this reply"):
            _ = review_submissions.answer(saved.key, "Use the wide one.", saved.owner)

    def test_a_waiting_new_item_question_goes_along_its_route_and_shows_late(self) -> None:
        """List 5816: the first message to the producer was lost, and no reminder found the question for three days."""
        words = "Why does the page show unknown?"
        saved, identity, keeper = self.runner_question(words)
        runner, producer, last = self.question_agents(saved)
        store, members = list_records.item_store(keeper), staff.snapshot()
        item = list_records.load(keeper, identity)
        waiting, = the_list.waiting_native_questions(item)
        self.assertEqual((waiting.question.question_id, waiting.asked), (saved.id, runner.id))
        asked = datetime.fromisoformat(waiting.question.asked_at)
        sent: list[tuple[staff.StaffId, str]] = []

        def shown_late() -> bool:
            _ = the_list.refresh_list_projections()
            rows = the_list.display_projected_list_records(lambda row: row.studio.display, lambda _keeper, full, _row: full)
            row, = (row for row in rows if row.number == item.number)
            self.assertTrue(row.display_only)
            late = the_list.question_late(list_records.load(keeper, identity), keeper)
            self.assertEqual(the_list.question_late(row, keeper), late)
            return late

        def remind(minutes: int) -> None:
            with patch.object(the_list, "now", return_value=asked + timedelta(minutes=minutes)):
                the_list.remind_unanswered_questions(store, members)

        with (patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
              patch.object(the_list, "_session_stopped", return_value=False),
              patch.object(the_list, "_send_assignment_notice", side_effect=self.record_order(saved, identity, sent)) as send):
            remind(9)
            self.assertEqual(sent, [])
            recorded = cast(object, send.side_effect)
            send.side_effect = list_records.ListError("The send failed.")
            with redirect_stderr(io.StringIO()) as errors:
                remind(10)
            self.assertIn("The send failed.", errors.getvalue())
            send.side_effect = recorded
            remind(11)
            remind(12)
            self.assertEqual([recipient for recipient, _ in sent], [runner.id])
            self.assertFalse(shown_late())
            parked = replace(list_records.load(keeper, identity), parked_until=asked + timedelta(days=9))
            with patch.object(list_records, "load", return_value=parked):
                remind(30)
            self.assertEqual(len(sent), 1)
            remind(30)
            self.assertEqual([recipient for recipient, _ in sent], [runner.id, producer.id])
            self.assertIn(f"it still has no answer from {runner.name}.", sent[1][1])
            self.assertTrue(shown_late())
            remind(39)
            self.assertEqual(len(sent), 2)
            remind(40)
            remind(300)
            self.assertEqual([recipient for recipient, _ in sent], [runner.id, producer.id, last.id])
            self.assertIn(f"it still has no answer from {producer.name}.", sent[2][1])
            self.assertTrue(shown_late())
            # A row saved before the version that names the waiting questions is made again.
            entry, = store.folder().parent.glob(f".*-projection/{identity}.json.z")
            row = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
            del cast(dict[str, str], row["studio_fields"])["waiting_question_ids"]
            _ = entry.write_bytes(zlib.compress(json.dumps({**row, "version": 11}).encode()))
            self.assertTrue(shown_late())
            self.assertEqual(self.answer_as(producer, identity, saved.id, "The model line was hidden."), "")
            self.assertEqual(the_list.waiting_native_questions(list_records.load(keeper, identity)), ())
            self.assertFalse(shown_late())
            for receipt in (store.folder() / ".question-reminders").iterdir():
                receipt.unlink()
            remind(600)
            self.assertEqual(len(sent), 3)

    def asked_time(self, saved: review_submissions.SavedSubmission, identity: str, keeper: staff.StaffId) -> datetime:
        item = list_records.load(keeper, identity)
        if new_item_dialog.read_submission_key(saved.key).kind is new_item_dialog.SubmissionKind.QUESTION:
            waiting, = the_list.waiting_native_questions(item)
            return datetime.fromisoformat(waiting.question.asked_at)
        return datetime.fromisoformat(review_submissions.sent_item(saved.key).filed or list_records.time_text(item.opened))

    def question_job(self, saved: review_submissions.SavedSubmission, identity: str, keeper: staff.StaffId,
                     stopped: set[staff.StaffId], sent: list[tuple[staff.StaffId, str]]
                     ) -> Callable[[int], list[staff.StaffId]]:
        """Return the reminder job at a number of minutes after the question. It gives the receivers of its orders."""
        asked = self.asked_time(saved, identity, keeper)

        def is_stopped(member: staff.StaffRow) -> bool:
            return member.id in stopped

        def run(minutes: int) -> list[staff.StaffId]:
            sent.clear()
            with (patch.object(the_list, "now", return_value=asked + timedelta(minutes=minutes)),
                  patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                  patch.object(the_list, "_session_stopped", side_effect=is_stopped),
                  patch.object(the_list, "_send_assignment_notice", side_effect=self.record_order(saved, identity, sent))):
                the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
            return [recipient for recipient, _ in sent]
        return run

    def question_is_late(self, identity: str, keeper: staff.StaffId) -> bool:
        return the_list.question_late(list_records.load(keeper, identity), keeper)

    def test_a_question_goes_on_when_its_agent_is_not_available(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        stopped: set[staff.StaffId] = set()
        sent: list[tuple[staff.StaffId, str]] = []
        receivers = self.question_job(saved, identity, keeper, stopped, sent)
        # An account move stops a session for a short time. The question stays with its agent.
        stopped.add(runner.id)
        self.assertEqual(receivers(1), [])
        stopped.clear()
        self.assertEqual(receivers(2), [])
        stopped.add(runner.id)
        self.assertEqual(receivers(3), [])
        self.assertEqual(receivers(4), [producer.id])
        self.assertIn(f"{runner.name} is not available.", sent[0][1])
        # The question does not go back.
        stopped.clear()
        self.assertEqual(receivers(5), [])
        stopped.add(producer.id)
        self.assertEqual(receivers(6), [])
        self.assertEqual(receivers(7), [last.id])
        self.assertIn(f"{producer.name} is not available.", sent[0][1])
        # The question is Late when the wait of the last agent ends.
        stopped.clear()
        self.assertEqual(receivers(16), [])
        self.assertFalse(self.question_is_late(identity, keeper))
        self.assertEqual(receivers(17), [])
        self.assertTrue(self.question_is_late(identity, keeper))
        self.assertEqual(receivers(300), [])

    def test_a_question_goes_to_each_agent_one_time(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        store, members = list_records.item_store(keeper), staff.snapshot()
        waiting, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        asked = datetime.fromisoformat(waiting.question.asked_at)
        never = 100
        cases = (
            ("no answer", never, never, never, [(10, runner.id), (20, producer.id), (30, last.id)], 20),
            ("the asked agent stops before its producer has the question", 12, never, never,
             [(10, runner.id), (13, producer.id), (23, last.id)], 23),
            ("the asked agent stops after its producer has the question", 22, never, never,
             [(10, runner.id), (20, producer.id), (30, last.id)], 20),
            ("the run of the send cannot save its file", never, 20, never,
             [(10, runner.id), (20, producer.id), (31, last.id)], 21),
            ("the send fails", never, never, 20, [(10, runner.id), (21, producer.id), (31, last.id)], 20),
        )
        for name, stop_at, save_fails_at, send_fails_at, expected, late_at in cases:
            with self.subTest(name=name):
                shutil.rmtree(store.folder() / ".question-reminders", ignore_errors=True)
                accepted: list[tuple[int, staff.StaffId]] = []
                late: list[int] = []
                keys: set[str] = set()
                for minute in range(1, 61):

                    def is_stopped(member: staff.StaffRow, *, stopped: bool = minute >= stop_at) -> bool:
                        return stopped and member.id == runner.id

                    def send(recipient: staff.StaffRow, _text: str, *, urgent: bool, once_key: str, minute: int = minute,
                             fails: bool = minute == send_fails_at, keys: set[str] = keys,
                             accepted: list[tuple[int, staff.StaffId]] = accepted) -> None:
                        """Drop a repeat, as the message sender does."""
                        self.assertTrue(urgent)
                        if fails:
                            raise list_records.ListError("The send failed.")
                        if once_key not in keys:
                            keys.add(once_key)
                            accepted.append((minute, recipient.id))

                    # This run saves nothing, so the next run sends the order again.
                    fault = (patch.object(the_list, "write_text_atomic", side_effect=OSError("The save failed."))
                             if minute == save_fails_at else nullcontext())
                    with (fault, redirect_stderr(io.StringIO()),
                          patch.object(the_list, "now", return_value=asked + timedelta(minutes=minute)),
                          patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                          patch.object(the_list, "_session_stopped", side_effect=is_stopped),
                          patch.object(the_list, "_send_assignment_notice", side_effect=send)):
                        the_list.remind_unanswered_questions(store, members)
                    if self.question_is_late(identity, keeper):
                        late.append(minute)
                self.assertEqual(accepted, expected)
                self.assertEqual(late, list(range(late_at, 61)))

    def test_a_question_goes_on_when_its_order_is_not_delivered(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        store, members = list_records.item_store(keeper), staff.snapshot()
        waiting, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        asked = datetime.fromisoformat(waiting.question.asked_at)

        def tries(agent: staff.StaffRow, first: int, last_try: int) -> list[tuple[int, str]]:
            return [(minute, agent.id) for minute in range(first, last_try + 1)]

        failed, pending = (3, "FAILED: no route\n"), (5, "PENDING: no proof\n")
        # The last agent has no next agent, so its order is tried again until its delivery.
        never = [*tries(runner, 10, 19), *tries(producer, 20, 29), *tries(last, 30, 45)]
        cases: tuple[tuple[str, tuple[int, str], dict[str, int], list[tuple[int, str]], int], ...] = (
            ("each send fails", failed, {}, never, 20),
            ("each send is pending", pending, {}, never, 20),
            ("a later try delivers the order", pending, {producer.id: 25, last.id: 37},
             [*tries(runner, 10, 19), *tries(producer, 20, 25), *tries(last, 35, 37)], 20),
            ("a later try delivers the order to the asked agent", pending, {runner.id: 15},
             [*tries(runner, 10, 15), *tries(producer, 25, 34), *tries(last, 35, 45)], 25),
        )
        for name, (code, output), delivered_at, expected, late_at in cases:
            with self.subTest(name=name):
                shutil.rmtree(store.folder() / ".question-reminders", ignore_errors=True)
                sent: list[tuple[int, str]] = []
                texts: dict[str, set[str]] = {}
                late: list[int] = []
                for minute in range(1, 46):

                    def send(text: str, *arguments: str, urgent: bool, timeout: float | None = None, minute: int = minute,
                             code: int = code, output: str = output, delivered_at: dict[str, int] = delivered_at,
                             sent: list[tuple[int, str]] = sent, texts: dict[str, set[str]] = texts
                             ) -> subprocess.CompletedProcess[str]:
                        del timeout
                        self.assertTrue(urgent)
                        recipient = arguments[arguments.index("--to") + 1]
                        sent.append((minute, recipient))
                        texts.setdefault(recipient, set()).add(text)
                        if minute >= delivered_at.get(recipient, 100):
                            return subprocess.CompletedProcess([], 0, "SENT: delivered\n", "")
                        return subprocess.CompletedProcess([], code, output, "")

                    with (redirect_stderr(io.StringIO()),
                          patch.object(the_list, "now", return_value=asked + timedelta(minutes=minute)),
                          patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                          patch.object(the_list, "_session_stopped", return_value=False),
                          patch.object(session_send, "send_words", side_effect=send)):
                        the_list.remind_unanswered_questions(store, members)
                    if self.question_is_late(identity, keeper):
                        late.append(minute)
                self.assertEqual(sent, expected)
                self.assertEqual(late, list(range(late_at, 46)))
                # Each try of an order has the same words.
                for agent, reason in ((runner, "it has no answer"), (producer, f"it still has no answer from {runner.name}"),
                                      (last, f"it still has no answer from {producer.name}")):
                    text, = texts[agent.id]
                    self.assertIn(f"and {reason}. Answer it now.", text)

    def test_the_last_agent_gets_one_order_when_nate_asked_it(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, _, _ = self.question_agents(saved)
        sent: list[tuple[staff.StaffId, str]] = []
        receivers = self.question_job(saved, identity, keeper, set(), sent)
        with patch.object(the_list, "question_route", return_value=(runner,)):
            self.assertEqual(receivers(9), [])
            self.assertEqual(receivers(10), [runner.id])
            self.assertIn("and it has no answer.", sent[0][1])
            self.assertEqual(receivers(19), [])
            self.assertFalse(self.question_is_late(identity, keeper))
            for minutes in (20, 30, 300):
                self.assertEqual(receivers(minutes), [])
                self.assertTrue(self.question_is_late(identity, keeper))

    def test_a_question_never_goes_back_when_the_route_changes(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        other = fixture_member("producer", name="other-last-producer")
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.assertEqual((receivers(10), receivers(20)), ([runner.id], [producer.id]))
        members = staff.snapshot()
        exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
        without_producer = replace(members, rows=tuple(
            replace(row, exited=exited) if row.id == producer.id else row for row in members.rows))
        with patch.object(staff, "snapshot", return_value=without_producer):
            self.assertEqual((receivers(21), receivers(22)), ([last.id], []))
        # The producer is at work again. The duty moves to a new holder, then back.
        _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, other.id)
        self.assertEqual((receivers(23), receivers(24)), ([other.id], []))
        _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, last.id)
        self.assertEqual((receivers(25), receivers(300)), ([], []))

    def test_an_agent_that_had_the_question_can_answer_after_the_duty_moves(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        other = fixture_member("producer", name="other-last-producer")
        outsider = fixture_member("producer", name="page-outsider")
        sent: list[tuple[staff.StaffId, str]] = []
        receivers = self.question_job(saved, identity, keeper, set(), sent)
        self.assertEqual((receivers(10), receivers(20), receivers(30)), ([runner.id], [producer.id], [last.id]))
        _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, other.id)
        self.assertEqual(receivers(31), [other.id])
        self.assertIn(f"{last.name} is no longer its agent.", sent[0][1])
        self.assertIn(f"Only {runner.name} or {producer.name} or {other.name} or {last.name} can answer this question.",
                      self.answer_as(outsider, identity, saved.id, "It was lost."))
        self.assertEqual(self.answer_as(last, identity, saved.id, "It was hidden."), "")
        native, = the_list.native_questions(list_records.load(keeper, identity))
        assert native.reply is not None
        self.assertEqual((native.reply.sender, native.reply.words), (last.id, "It was hidden."))

    def test_an_order_goes_out_when_its_files_cannot_be_written(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, _ = self.question_agents(saved)
        waiting, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        asked = datetime.fromisoformat(waiting.question.asked_at)
        stopped: set[staff.StaffId] = set()
        receivers = self.question_job(saved, identity, keeper, stopped, [])
        folder = list_records.folder(keeper) / ".question-reminders"
        with (patch.object(the_list, "write_text_atomic", side_effect=OSError("No space left on device")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(receivers(10), [runner.id])
            # The first check of a stopped session cannot save its file.
            stopped.add(runner.id)
            self.assertEqual(receivers(11), [runner.id])
            # The record from an old receipt cannot be saved.
            folder.mkdir(exist_ok=True)
            _ = (folder / f"{identity}-{saved.id}-owner").write_text((asked + timedelta(minutes=10)).isoformat())
            self.assertEqual(receivers(20), [producer.id])
        for name in ("route", f"stopped-{runner.id}"):
            self.assertIn(f"the_list: {identity}-{saved.id}-{name}: question reminder: No space left", errors.getvalue())

    def test_the_next_run_sends_the_order_when_the_job_stops_before_the_send(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        receivers = self.question_job(saved, identity, keeper, set(), [])
        for minutes, agent in ((10, runner), (21, producer), (32, last)):
            with self.subTest(agent=agent.name):
                # The job makes the text after the first save and before the send.
                with (patch.object(the_list, "_question_order_text", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = receivers(minutes)
                route = list_records.folder(keeper) / ".question-reminders" / f"{identity}-{saved.id}-route"
                self.assertIn(agent.id, route.read_text())
                self.assertEqual(receivers(minutes + 1), [agent.id])
                self.assertEqual(receivers(minutes + 2), [])

    def test_a_bad_route_file_never_stops_its_question(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        waiting, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        receivers = self.question_job(saved, identity, keeper, set(), [])
        folder = list_records.folder(keeper) / ".question-reminders"
        future = (datetime.fromisoformat(waiting.question.asked_at) + timedelta(days=1)).isoformat()
        for content in (b"", b"yesterday waiting agent", f"{waiting.question.asked_at} waiting".encode(), b"\xff late agent",
                        f"{future} waiting {runner.id}".encode(), f"9999-12-31T23:59:59+00:00 waiting {runner.id}".encode()):
            with self.subTest(content=content):
                shutil.rmtree(folder, ignore_errors=True)
                folder.mkdir()
                _ = (folder / f"{identity}-{saved.id}-route").write_bytes(content)
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(receivers(10), [runner.id])
                self.assertIn(f"the_list: {identity}: question reminder:", errors.getvalue())
                self.assertFalse(self.question_is_late(identity, keeper))
                self.assertEqual(receivers(20), [producer.id])
                self.assertTrue(self.question_is_late(identity, keeper))
                self.assertEqual((receivers(30), receivers(300)), ([last.id], []))

    def test_a_damaged_conversation_stops_only_the_orders_of_its_item(self) -> None:
        case, _, row = self.filed_studio_team_question()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        recipient = case.ready_submission_recipient().id
        for words in ("Which width?", "Which height?"):
            _ = review_submissions.submit(replace(
                case.submission_request(new_item_dialog.SubmissionKind.QUESTION, recipient), words=words,
                page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED))
        bad, good = sorted((item.id for item in the_list.records(row.keeper) if item.id != row.item.id),
                           key=lambda identity: int(identity[1:]))
        ask = the_list.save_message(row.keeper, bad, sender=Nate.USER, action=ConversationAction.ASK,
                                    words="Which depth?", request="depth", recipient=row.keeper)
        assert ask is not None and isinstance(ask.message.time, datetime)
        # With this route, the job also reads each conversation for a question on a change.
        list_settings.write_routes(list_records.folder(row.keeper), {Family.CHANGES: Route.MOVED})
        store = list_records.item_store(row.keeper)
        fields, body = store.read(bad)
        thread = cast(dict[str, object], json.loads(fields["conversation"]))
        *earlier, newest = cast(list[dict[str, object]], thread["messages"])

        def without(row: dict[str, object], key: str) -> dict[str, object]:
            return {name: value for name, value in row.items() if name != key}

        def with_newest(message: dict[str, object]) -> dict[str, object]:
            return {**thread, "messages": [*earlier, message]}

        damaged: tuple[tuple[str, dict[str, object]], ...] = (
            *((f"no {key}", without(thread, key)) for key in ("version", "first")),
            *((f"no message {key}", with_newest(without(newest, key))) for key in ("id", "intent", "recorded_sender")),
            ("wrong messages", {**thread, "messages": {"local_question": "Q1", "source_slot": ""}}),
            ("wrong words", with_newest({**newest, "words": 5})),
        )
        for name, conversation in damaged:
            with self.subTest(name=name):
                shutil.rmtree(store.folder() / ".question-reminders", ignore_errors=True)
                store.write(bad, {**fields, "conversation": json.dumps(conversation)}, body)
                with (patch.object(the_list, "now", return_value=ask.message.time + timedelta(minutes=10)),
                      patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                      patch.object(the_list, "_session_stopped", return_value=False),
                      patch.object(the_list, "_send_assignment_notice") as send,
                      redirect_stderr(io.StringIO()) as errors):
                    the_list.remind_unanswered_questions(store, staff.snapshot())
                send.assert_called_once()
                self.assertIn(f":{good}-", cast(str, send.call_args.kwargs["once_key"]))
                # The List questions, the New item questions and the changes each report the item, and go on.
                self.assertEqual(errors.getvalue().count(f"the_list: {bad}: question reminder:"), 3)

    def test_a_receipt_for_each_order_stops_a_second_order(self) -> None:
        """Receipts with one file for each order can be on disk. Only the next-agent receipt names its agent."""
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        waiting, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        asked = datetime.fromisoformat(waiting.question.asked_at)
        receivers = self.question_job(saved, identity, keeper, set(), [])
        folder = list_records.folder(keeper) / ".question-reminders"
        cases: tuple[tuple[str, dict[str, tuple[int, str]], dict[int, list[staff.StaffId]], int], ...] = (
            ("the asked agent has its order", {"owner": (10, "")}, {11: [], 20: [producer.id], 30: [last.id], 300: []}, 20),
            ("the producer has its order", {"owner": (10, ""), "producer": (20, "")}, {21: [], 30: [last.id], 300: []}, 21),
            ("the producer has the question", {"next-agent": (5, f" {producer.id}"), "owner": (15, "")},
             {16: [], 25: [last.id], 300: []}, 25),
            ("the producer has the question and the last agent has its order",
             {"next-agent": (5, f" {producer.id}"), "owner": (15, ""), "producer": (25, "")}, {26: [], 300: []}, 26),
            ("the last agent has the question", {"next-agent": (5, f" {last.id}")}, {6: [], 15: [], 300: []}, 15),
        )
        for name, receipts, expected, late_at in cases:
            with self.subTest(name=name):
                shutil.rmtree(folder, ignore_errors=True)
                folder.mkdir()
                for order, (minutes, agent) in receipts.items():
                    _ = (folder / f"{identity}-{saved.id}-{order}").write_text(
                        f"{(asked + timedelta(minutes=minutes)).isoformat()}{agent}\n")
                for minutes, agents in expected.items():
                    self.assertEqual(receivers(minutes), agents, minutes)
                    self.assertEqual(self.question_is_late(identity, keeper), minutes >= late_at, minutes)
                self.assertNotIn(runner.id, [agent for agents in expected.values() for agent in agents])

    def test_a_list_question_gets_one_order_only_while_it_waits(self) -> None:
        """The conversation holds the question. The questions field can hold it also."""
        _, identity, keeper = self.moved_submission("Which width should the page use?")
        store = list_records.item_store(keeper)
        ask = the_list.save_message(keeper, identity, sender=Nate.USER, action=ConversationAction.ASK,
                                    words="Which height?", request="height", recipient=keeper)
        assert ask is not None and isinstance(ask.message.time, datetime)
        moment = ask.message.time + timedelta(days=1)
        asked = list_records.load(keeper, identity)
        thread = asked.conversation
        assert thread is not None
        # The questions field keeps a question whose message has no request.
        both = replace(thread, messages=tuple(replace(message, request="") if message.id == ask.message.id else message
                                              for message in thread.messages))
        reply = Message("message/reply", keeper, "The low one.", moment, ask.message.id, "reply", ConversationAction.REPLY)
        one = [(identity, "Which height?", the_list.QuestionReminder.FIRST)]

        def orders(headers: dict[str, dict[str, str]]) -> list[tuple[str, str, the_list.QuestionReminder]]:
            return [(item.id, question.words, reminder)
                    for item, question, reminder in the_list.due_question_reminders(store, moment, headers)]

        for in_field, waiting in ((False, thread), (True, both)):
            for name, item, expected in (
                    ("waits", replace(asked, conversation=waiting), one),
                    ("answered", replace(asked, conversation=waiting.append(reply)), []),
                    ("withdrawn", replace(asked, conversation=replace(
                        waiting, cancelled=waiting.cancelled | {ask.message.id})), []),
                    ("parked", replace(asked, conversation=waiting, parked_until=moment + timedelta(days=1)), [])):
                with self.subTest(name=name, in_field=in_field):
                    with store.locked():
                        the_list.save_item(store, item)
                    headers = the_list.question_headers(store)
                    self.assertEqual("null" in headers[identity].get("questions", ""), in_field)
                    self.assertEqual(orders(headers), expected)
                    headers[identity]["state"] = list_records.ItemState.CLOSED
                    self.assertEqual(orders(headers), [])

    def check_two_questions_with_one_id(self, *, list_answer_first: bool) -> None:
        """Ask a List question that gets the ID of the New item question on the same item, and answer both."""
        _, identity, keeper = self.moved_submission("Which width should the page use?")
        native, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        question_id = native.question.question_id
        self.assertRegex(question_id, r"^Q[1-9][0-9]*$")
        number = int(question_id[1:])
        reserved = (f"Q{number - 1}",) if number > 1 else ()
        ask = the_list.save_message(keeper, identity, sender=Nate.USER, action=ConversationAction.ASK,
                                    words="Which height?", request="height", recipient=keeper,
                                    reserved_questions=reserved)
        assert ask is not None and isinstance(ask.message.time, datetime)
        self.assertEqual(ask.message.local_question, question_id)
        keys: list[str] = []
        texts: list[str] = []

        def record(_recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
            self.assertTrue(urgent)
            keys.append(once_key.split(":")[1])
            texts.append(text)

        with (patch.object(the_list, "now", return_value=ask.message.time + timedelta(minutes=10)),
              patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
              patch.object(the_list, "_session_stopped", return_value=False),
              patch.object(the_list, "_send_assignment_notice", side_effect=record)):
            for _ in range(2):
                the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
        self.assertEqual(keys, [f"{identity}-{question_id}-owner", f"{identity}-{question_id}-route"])
        self.assertTrue(texts[0].endswith("nate's question: Which height?"))
        agent = staff.snapshot().by_id(keeper)
        assert agent is not None
        for_new_item = f'answered {identity}: the question from New item, "Which width should the page use?"'
        if list_answer_first:
            _ = the_list.save_message(keeper, identity, sender=keeper, action=ConversationAction.REPLY,
                                      words="The low one.", request=f"reply/{question_id}", reply_to=ask.message.id)
            self.assertEqual(self.answer_output(agent, identity, question_id, "The wide one."), f"{for_new_item}\n")
        else:
            for _ in range(2):
                self.assertEqual(self.answer_output(agent, identity, question_id, "The wide one."),
                                 f"{for_new_item}. A List question with the ID {question_id} is still open. "
                                 + "Answer it with the same command and other words.\n")
                question, = list_records.load(keeper, identity).questions
                self.assertIsNone(question.answer)
            for _ in range(2):
                self.assertEqual(self.answer_output(agent, identity, question_id, "The low one."),
                                 f'answered {identity}: the List question, "Which height?"\n')
        item = list_records.load(keeper, identity)
        native, = the_list.native_questions(item)
        assert native.reply is not None
        self.assertEqual(native.reply.words, "The wide one.")
        question, = item.questions
        assert question.answer is not None
        self.assertEqual(question.answer.text, "The low one.")

    def test_answers_to_two_questions_with_one_id(self) -> None:
        for list_answer_first in (False, True):
            with self.subTest(list_answer_first=list_answer_first):
                self.check_two_questions_with_one_id(list_answer_first=list_answer_first)

    def test_each_agent_on_the_route_can_answer_and_the_first_answer_stays(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        runner, producer, last = self.question_agents(saved)
        outsider = fixture_member("producer", name="page-outsider")
        path = list_records.item_store(keeper).path(identity)
        before = path.read_bytes()
        self.assertIn(f"Only {runner.name} or {producer.name} or {last.name} can answer this question.",
                      self.answer_as(outsider, identity, saved.id, "It was hidden."))
        self.assertIn(saved.id, self.answer_as(last, identity, "Q99999", "It was hidden."))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.answer_as(last, identity, saved.id, "It was hidden."), "")
        after = path.read_bytes()
        self.assertEqual(self.answer_as(last, identity, saved.id, "It was hidden."), "")
        for agent, words in ((runner, "It was hidden."), (last, "It was not there.")):
            with self.subTest(agent=agent.name):
                self.assertIn(f"{last.name} already answered this question. The first answer stays.",
                              self.answer_as(agent, identity, saved.id, words))
        self.assertEqual(path.read_bytes(), after)
        native, = the_list.native_questions(list_records.load(keeper, identity))
        assert native.reply is not None
        self.assertEqual((native.reply.sender, native.reply.words), (last.id, "It was hidden."))

    def test_an_old_command_with_a_code_and_the_new_command_save_one_answer(self) -> None:
        saved, identity, keeper = self.runner_question("Why does the page show unknown?")
        _, producer, _ = self.question_agents(saved)
        self.assertTrue(review_submissions.answer(saved.key, "It was hidden.", saved.owner))
        self.assertIn("already answered this question.", self.answer_as(producer, identity, saved.id, "It was lost."))
        native, = the_list.native_questions(list_records.load(keeper, identity))
        assert native.reply is not None
        self.assertEqual(native.reply.words, "It was hidden.")

    def test_each_new_item_goes_along_one_route_until_an_agent_answers(self) -> None:
        """List 6378: each kind has the same agents, the same times, the same Late mark and the same command."""
        self.share_runner_fixture = True
        for number, form in enumerate(SENT_FORMS):
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agents = self.route_agents(saved)
                names = " or ".join(agent.name for agent in agents)
                outsider = fixture_member("producer", name="page-outsider")
                noun, question = form.kind.value, new_item_dialog.read_submission_key(saved.key).item_id
                if form.kind is new_item_dialog.SubmissionKind.QUESTION:
                    question = saved.id
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual(receivers(9), [])
                for order, agent in enumerate(agents, 1):
                    self.assertEqual((receivers(10 * order), receivers(10 * order + 1)), ([agent.id], []))
                    self.assertEqual(self.question_is_late(identity, keeper), order > 1)
                self.assertEqual(receivers(300), [])
                self.assertIn(f"Only {names} can answer this {noun}.",
                              self.answer_as(outsider, identity, question, "It was lost."))
                self.assertIsNone(review_submissions.sent_item(saved.key).answer)
                answerer = agents[number % len(agents)]
                for _ in range(2):
                    self.assertEqual(self.answer_as(answerer, identity, question, "The label was wrong."), "")
                other = agents[(number + 1) % len(agents)]
                self.assertIn(f"{answerer.name} already answered this {noun}. The first answer stays.",
                              self.answer_as(other, identity, question, "It was lost."))
                self.assertIn(f"can answer this {noun}.",
                              self.answer_as(outsider, identity, question, "It was lost."))
                self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                 review_submissions.SavedAnswer(answerer.id, "The label was wrong."))
                self.assertFalse(self.question_is_late(identity, keeper))
                shutil.rmtree(list_records.folder(keeper) / ".question-reminders")
                self.assertEqual(receivers(600), [])

    def row_markup(self, identity: str, rows: list_page.StudioRows) -> str:
        page = list_page.render(review_link.review_root(), include_counts=False, rows_from=rows).decode()
        row, = (part for part in page.split("data-list-item")[1:]
                if f' data-number="{identity[1:]}"' in part.split(">", 1)[0])
        return row.split("</tr>", 1)[0]

    def studio_row(self, identity: str, keeper: staff.StaffId) -> tuple[str, bool, bool]:
        """Return the chip, the Late mark and the New answer mark. The published row must agree with the record."""
        _ = the_list.refresh_list_projections()

        def shown(rows: list_page.StudioRows) -> tuple[str, bool, bool]:
            row = self.row_markup(identity, rows)
            return (row.split('data-reply-chip="', 1)[1].split('"', 1)[0], "data-question-late" in row,
                    "<small data-new-answer>" in row)

        published = shown(list_page.StudioRows.PUBLISHED)
        self.assertEqual(shown(list_page.StudioRows.RECORDS), published)
        self.assertEqual(list_page.saved_action_state(keeper, identity)["reply_chip"], published[0])
        return published

    def make_old_row(self, identity: str, keeper: staff.StaffId, version: int) -> None:
        """Save the row as a version that did not name the waiting reports."""
        entry, = list_records.item_store(keeper).folder().parent.glob(f".*-projection/{identity}.json.z")
        row = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
        del cast(dict[str, str], row["studio_fields"])["waiting_question_ids"]
        _ = entry.write_bytes(zlib.compress(json.dumps({**row, "version": version}).encode()))

    def test_the_studio_row_of_a_report_shows_each_state(self) -> None:
        self.check_report_rows(Route.MOVED)

    def test_the_studio_row_of_a_report_in_its_source_store_shows_each_state(self) -> None:
        self.check_report_rows(Route.SOURCE)

    def check_report_rows(self, route: Route) -> None:
        """The chip follows the answer and its read. The Late mark follows the wait for the first answer."""
        state, late, new = list_page.ListChip, True, True
        own_state = the_list.OrdinaryStateChip.FROM_ITEM_STATE
        for form in (form for form in SENT_FORMS
                     if form.kind is not new_item_dialog.SubmissionKind.QUESTION and form.route is route):
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                first, second, *_ = self.route_agents(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                rows = {"waiting": self.studio_row(identity, keeper)}
                self.assertEqual((receivers(10), receivers(20)), ([first.id], [second.id]))
                rows["Late"] = self.studio_row(identity, keeper)
                for version in (12, 13, 14):
                    self.make_old_row(identity, keeper, version)
                    self.assertEqual(self.studio_row(identity, keeper), rows["Late"])
                report = new_item_dialog.read_submission_key(saved.key).item_id
                self.assertEqual(self.answer_as(second, identity, report, "The label was wrong."), "")
                rows["answered"] = self.studio_row(identity, keeper)
                _ = the_list.mark_read_after_action(keeper, identity, list_records.load(keeper, identity))
                rows["read"] = self.studio_row(identity, keeper)
                key = (review_items.proposal_key(proposal_issue.read_proposal(saved.path))
                       if form.kind is new_item_dialog.SubmissionKind.PROPOSAL else f"investigation/{saved.owner}/{saved.id}")
                _ = list_question_delivery.ask_work(keeper, identity, key, first.id, "Which label was wrong?",
                                                    change_page.DeliveryStatus(review_link.review_root()))
                rows["follow-up"] = self.studio_row(identity, keeper)
                asked, = list_records.load(keeper, identity).questions
                self.assertEqual(self.answer_as(first, identity, asked.question_id, "The top label."), "")
                rows["follow-up answered"] = self.studio_row(identity, keeper)
                expected = {"waiting": (own_state, not late, not new), "Late": (own_state, late, not new),
                            "answered": (state.ANSWERED, not late, new),
                            "read": (own_state, not late, not new), "follow-up": (state.ANSWERING, not late, not new),
                            "follow-up answered": (state.ANSWERED, not late, new)}
                for name, row in rows.items():
                    self.assertEqual(row, expected[name], name)

    def test_only_an_answer_to_a_report_of_nate_makes_a_new_answer(self) -> None:
        """List 6378: a status line, a report from before the route and a report of an agent give no mark."""
        self.share_runner_fixture = True
        unmarked = (the_list.OrdinaryStateChip.FROM_ITEM_STATE, False, False)
        for form in SENT_FORMS:
            if form.kind not in (new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.PROPOSAL):
                continue
            with self.subTest(form=form, case="old"):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agent, *_ = self.route_agents(saved)
                store = list_records.item_store(keeper)
                with store.locked():
                    the_list.save_item(store, replace(list_records.load(keeper, identity), latest_status="The page is open."))
                self.assertEqual(self.studio_row(identity, keeper), unmarked)
                report = new_item_dialog.read_submission_key(saved.key).item_id
                with patch.object(the_list, "_REPORT_ROUTE_START", datetime.now(UTC) + timedelta(hours=1)):
                    self.assertEqual(self.answer_as(agent, identity, report, "The label was wrong."), "")
                    self.assertEqual(self.studio_row(identity, keeper), unmarked)
                    self.assertFalse(any(entry.exchange_id == "initial"
                                         for entry in list_records.load(keeper, identity).filed_exchanges))
            for requester in (list_records.RequestedBy.NATE, fixture_member("producer", name="page-producer").id):
                with self.subTest(form=form, case="agent", requester=requester):
                    # An agent can link its report to an item of nate.
                    saved, identity, keeper = self.runner_item(form, "Find why the label moved.",
                                                               filer=fixture_member("producer", name="page-producer"))
                    agent, *_ = self.route_agents(saved)
                    store = list_records.item_store(keeper)
                    with store.locked():
                        the_list.save_item(store, replace(list_records.load(keeper, identity), requested_by=requester))
                    report = new_item_dialog.read_submission_key(saved.key).item_id
                    self.assertEqual(self.answer_as(agent, identity, report, "The label was wrong."), "")
                    self.assertEqual(self.studio_row(identity, keeper), unmarked)

    def test_the_time_of_a_report_counts_and_the_time_of_its_item_does_not(self) -> None:
        """List 6378: an agent can link a new report of nate to an old item, or to an item of an agent.

        A new record in the List has no other item, so its time is the time of its item.
        """
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            if form.route is not Route.SOURCE:
                continue
            for nate in (True, False):
                with self.subTest(form=form, nate=nate):
                    saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                    agent, *_ = self.route_agents(saved)
                    now, store = datetime.now(UTC), list_records.item_store(keeper)
                    with store.locked():
                        the_list.save_item(store, replace(
                            list_records.load(keeper, identity), opened=now - timedelta(days=9),
                            requested_by=list_records.RequestedBy.NATE if nate else agent.id))
                    report = new_item_dialog.read_submission_key(saved.key).item_id
                    with patch.object(the_list, "_REPORT_ROUTE_START", now - timedelta(days=2)):
                        self.assertEqual(self.answer_as(agent, identity, report, "The label was wrong."), "")
                        self.assertEqual(self.studio_row(identity, keeper), (list_page.ListChip.ANSWERED, False, True))

    def test_an_answer_that_does_not_reach_the_list_fails_and_the_same_command_finishes_it(self) -> None:
        """List 6378: nate gets the mark only when the List has the answer, so the agent must know about the fault."""
        self.share_runner_fixture = True
        unmarked = (the_list.OrdinaryStateChip.FROM_ITEM_STATE, False, False)
        no_space = OSError(28, "No space left on device")
        faults = (("scan_exchange_destinations", ValueError("L7: Invalid item."), "L7: Invalid item"),
                  ("file_exchanges", no_space, str(no_space)),
                  ("file_exchanges", the_list.ConflictingExchangeReplies("The exchanges claim the same reply."),
                   "The source no longer has eligible exchanges"))
        for form in SENT_FORMS:
            if form.kind is new_item_dialog.SubmissionKind.QUESTION:
                continue
            for position, (write, fault, reason) in enumerate(faults):
                with self.subTest(form=form, reason=reason):
                    full_key = position == 1
                    saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                    agent, *_ = self.route_agents(saved)
                    report = new_item_dialog.read_submission_key(saved.key).item_id

                    def command() -> tuple[int, str, str]:
                        with (redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output,
                              patch.dict(os.environ, {"CODEX_THREAD_ID": agent.current_session})):
                            text = ["--question", report, "--text", "The label was wrong."]
                            code = (change_page.main(["answer-question", "--item", saved.key, *text]) if full_key
                                    else the_list.main(["answer", identity, *text]))
                        return code, output.getvalue(), errors.getvalue()

                    with patch.object(the_list, write, side_effect=fault):
                        code, output, refusal = command()
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn(f"The answer is saved, but the List does not show it yet: {reason}. "
                                  + "Run the same command again.", refusal)
                    self.assertNotIn("The answer is not saved.", refusal)
                    answer = review_submissions.SavedAnswer(agent.id, "The label was wrong.")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer, answer)
                    self.assertEqual(self.studio_row(identity, keeper), unmarked)
                    before = saved.path.read_bytes()
                    self.assertEqual((command()[0], command()[2]), (0, ""))
                    if form.route is Route.SOURCE:
                        self.assertEqual(saved.path.read_bytes(), before)
                    self.assertEqual(review_submissions.sent_item(saved.key).answer, answer)
                    filed = [exchange.exchange_id for exchange in list_records.load(keeper, identity).filed_exchanges]
                    self.assertEqual(filed.count("initial"), 1)
                    self.assertEqual(len(list_records.unread_answer_ids(list_records.load(keeper, identity))), 1)
                    self.assertEqual(self.studio_row(identity, keeper), (list_page.ListChip.ANSWERED, False, True))

    def test_an_action_reads_the_answer_of_each_report_and_an_undone_read_does_not(self) -> None:
        """List 6378: a Bug and a Proposal act as an Investigation."""
        root = review_link.review_root()
        answered = (list_page.ListChip.ANSWERED, False, True)
        unmarked = (the_list.OrdinaryStateChip.FROM_ITEM_STATE, False, False)
        for form in SENT_FORMS:
            if form.kind is new_item_dialog.SubmissionKind.QUESTION:
                continue
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agent, *_ = self.route_agents(saved)
                report = new_item_dialog.read_submission_key(saved.key).item_id
                self.assertEqual(self.answer_as(agent, identity, report, "The label was wrong."), "")
                self.assertEqual(self.studio_row(identity, keeper), answered)

                def press(action: str) -> str:
                    return urlencode({**list_page.signed_tag_request(root, keeper, identity), "keeper": keeper, "id": identity,
                                      "action": action, "words": "", "until": ""})

                _ = write_config_fixture(conf.path("review_links"), "undo_seconds=60\n")
                hold = send_hold.new_hold_id()
                with patch.object(self.server, "root", root):
                    status, body = self.post(list_page.PAGE_PATH, press("read"), origin=f"http://127.0.0.1:{self.port}",
                                             headers={send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold})
                    self.assertEqual(status, 202, body)
                    self.assertEqual(self.held_http("POST", f"{send_hold.HOLD_PATH}/{hold}/undo")[0], 200)
                    self.assertFalse(self.server.send_holds.send_now(hold))
                self.assertEqual(self.studio_row(identity, keeper), answered, "An undone read keeps the mark.")
                _ = list_page.save_action(root, press("top"), top_priority=list_page.TopPriority.SHOWN)
                self.assertEqual(self.studio_row(identity, keeper), unmarked, "An action reads the answer.")

    def test_a_closed_report_shows_only_an_answer_from_after_the_close(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            if form.kind is new_item_dialog.SubmissionKind.QUESTION:
                continue
            for closed_first in (False, True):
                with self.subTest(form=form, closed_first=closed_first):
                    saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                    agent, *_ = self.route_agents(saved)
                    report = new_item_dialog.read_submission_key(saved.key).item_id

                    def shown() -> tuple[str, bool]:
                        item = list_records.load(keeper, identity)
                        self.assertIs(item.state, list_records.ItemState.CLOSED)
                        self.assertNotIn(list_records.ItemMark.NEW_ANSWER, item.marks)
                        return list_page.action_state(keeper, item)["reply_chip"], bool(list_records.unread_answer_ids(item))

                    if closed_first:
                        _ = the_list.close(keeper, identity, "Finished the work.", source="nate")
                    if closed_first and form.kind is new_item_dialog.SubmissionKind.PROPOSAL:
                        # Only a Proposal that the store move brought from its file still takes an answer.
                        paths = (list_records.item_store(keeper).path(identity), saved.path)
                        before = [path.read_bytes() for path in paths]
                        refusal = self.answer_as(agent, identity, report, "The label\nwas wrong.")
                        self.assertIn("This item no longer accepts this reply.", refusal)
                        self.assertIn("The answer is not saved. Your words were:\nThe label\nwas wrong.\n", refusal)
                        self.assertEqual([path.read_bytes() for path in paths], before)
                        self.assertEqual(shown(), ("closed", False))
                        continue
                    self.assertEqual(self.answer_as(agent, identity, report, "The label was wrong."), "")
                    if closed_first:
                        self.assertEqual(shown(), ("answered", True))
                        _ = the_list.mark_read(keeper, identity, source="nate")
                    else:
                        _ = the_list.close(keeper, identity, "Finished the work.", source="nate")
                    self.assertEqual(shown(), ("closed", False))

    def test_the_first_message_of_a_report_tells_how_to_answer(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, _, _ = self.runner_item(form, "Find why the label moved.")
                text = change_page.scoped_reply_message(saved.key, "New report.\n\n").text
                self.assertTrue(text.startswith("New report.\n\n"))
                self.assertIn("the_list.py answer ", text.splitlines()[-1])
                self.assertEqual(text.count(ANSWER_GUIDE), form.kind is not new_item_dialog.SubmissionKind.QUESTION)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_the_page_puts_a_report_row_under_its_chip(self) -> None:
        """Check the chips that the script of the page gives to a Late, an answered and a read report."""
        rows: list[dict[str, str]] = []
        for form in SENT_FORMS:
            if form.route is Route.MOVED and form.kind is not new_item_dialog.SubmissionKind.QUESTION:
                with self.subTest(form=form):
                    rows += self.page_chip_rows(form)
        self.assertEqual(len(rows), 9)
        with redirect_stdout(io.StringIO()):
            prove_list_conversation.check_filters(review_link.review_root(), rows)

    def page_chip_rows(self, form: SentForm) -> list[dict[str, str]]:
        """Return the row of one report when it is Late, answered and read, each with its expected chip."""
        saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
        first, second, *_ = self.route_agents(saved)
        receivers = self.question_job(saved, identity, keeper, set(), [])

        def page_row(chip: str) -> dict[str, str]:
            _ = the_list.refresh_list_projections()
            tag = self.row_markup(identity, list_page.StudioRows.PUBLISHED).split(">", 1)[0]
            data = {re.sub("-(.)", lambda match: match[1].upper(), name): html.unescape(value)
                    for name, value in cast(list[tuple[str, str]], re.findall(r' data-([a-z-]+)="([^"]*)"', tag))}
            return {**data, "expected": json.dumps([chip or data["state"].lower()])}

        self.assertEqual((receivers(10), receivers(20)), ([first.id], [second.id]))
        self.assertTrue(self.question_is_late(identity, keeper))
        rows = [page_row("")]
        report = new_item_dialog.read_submission_key(saved.key).item_id
        self.assertEqual(self.answer_as(second, identity, report, "The label was wrong."), "")
        rows.append(page_row("answered"))
        _ = the_list.mark_read_after_action(keeper, identity, list_records.load(keeper, identity))
        rows.append(page_row(""))
        return rows

    def test_an_old_receipt_of_a_question_is_from_its_producer(self) -> None:
        """An owner receipt has no name. Its order went to the owner of the record, so the assignee gets no late first order."""
        saved, identity, keeper, (assignee, _, last) = self.assigned_item(QUESTION_FORM)
        waiting, = the_list.waiting_native_questions(list_records.load(keeper, identity))
        receivers = self.question_job(saved, identity, keeper, set(), [])
        folder = list_records.folder(keeper) / ".question-reminders"
        folder.mkdir()
        _ = (folder / f"{identity}-{saved.id}-owner").write_text(
            (datetime.fromisoformat(waiting.question.asked_at) + timedelta(minutes=10)).isoformat())
        self.assertEqual((receivers(11), receivers(19), receivers(20), receivers(300)), ([], [], [last.id], []))
        self.assertEqual(self.answer_as(assignee, identity, saved.id, "The label was wrong."), "")

    def shown_agent(self, identity: str, keeper: staff.StaffId, *, sent: bool = True,
                    after_days: int = 1) -> tuple[str, str]:
        """Return the name of each agent that answers, and the version of the row. Each row and the card must agree.

        The card hides its note while a List question is not sent. The page is read after the orders of the test.
        """
        with patch.object(the_list, "now", return_value=datetime.now(UTC) + timedelta(days=after_days)):
            return self.read_shown_agent(identity, keeper, sent)

    def read_shown_agent(self, identity: str, keeper: staff.StaffId, sent: bool) -> tuple[str, str]:
        def named(markup: str, note: str, end: str) -> str:
            shown = re.sub("<[^>]+>", "", markup.split(f" {note}>", 1)[1].split(end, 1)[0])
            return shown.removesuffix(" answering").removesuffix(" will answer.").replace(" will answer. ", ", ")

        _ = the_list.refresh_list_projections()
        published = self.row_markup(identity, list_page.StudioRows.PUBLISHED)
        card = list_page.render_item_detail(
            review_link.review_root(), list_page.ListRecord(keeper, list_records.load(keeper, identity)),
            status=self.server.delivery_status, review_records={}).decode()
        name = named(published, "data-open-question-note", "</small>")
        self.assertEqual(named(self.row_markup(identity, list_page.StudioRows.RECORDS), "data-open-question-note", "</small>"), name)
        self.assertEqual(named(card, "data-waiting-note" if sent else "data-waiting-note hidden", "</p>"), name)
        return name, published.split('data-list-card-version="', 1)[1].split('"', 1)[0]

    def test_the_page_names_the_agent_that_has_the_order_to_answer(self) -> None:
        saved, identity, keeper, agents = self.assigned_item(QUESTION_FORM)
        _, producer, last = agents
        path = list_records.item_store(keeper).path(identity)
        before = path.read_bytes()
        receivers = self.question_job(saved, identity, keeper, set(), [])
        versions: list[str] = []
        for order, agent in enumerate(agents, 1):
            if order == 1:
                self.assertEqual(self.shown_agent(identity, keeper)[0], agent.name)
            self.assertEqual(receivers(10 * order), [agent.id])
            name, version = self.shown_agent(identity, keeper)
            self.assertEqual(name, agent.name)
            versions.append(version)
        # The item does not change, but its row and its open card do.
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(set(versions)), len(agents))
        self.assertEqual(self.shown_agent(identity, keeper), (last.name, versions[-1]))
        # An open follow-up on the List adds its recipient. After the answer to the first question, only that agent stays.
        _ = self.follow_up(saved, identity, keeper, "Which label was wrong?")
        self.assertEqual(self.shown_agent(identity, keeper, sent=False)[0], f"{last.name}, {producer.name}")
        self.assertEqual(self.answer_as(last, identity, saved.id, "The label was wrong."), "")
        self.assertEqual(self.shown_agent(identity, keeper, sent=False)[0], producer.name)

    def test_the_page_names_the_first_agent_at_work_with_no_assignee(self) -> None:
        saved, identity, keeper, (assignee, producer, last) = self.assigned_item(QUESTION_FORM)
        members = staff.snapshot()
        exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
        with patch.object(staff, "snapshot", return_value=replace(members, rows=tuple(
                replace(row, exited=exited) if row.id == assignee.id else row for row in members.rows))):
            self.assertEqual(self.shown_agent(identity, keeper)[0], producer.name)
        store = list_records.item_store(keeper)
        with store.locked():
            the_list.save_item(store, replace(list_records.load(keeper, identity),
                                              owner=list_records.UnassignedOwner.NOT_RECORDED))
        # An item with no owner keeps the assignee that nate chose as its first agent.
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.assertEqual(self.shown_agent(identity, keeper)[0], assignee.name)
        self.assertEqual((receivers(10), receivers(20), receivers(30)), ([assignee.id], [producer.id], [last.id]))
        self.assertEqual(self.shown_agent(identity, keeper)[0], last.name)

    def test_the_page_reads_an_old_or_a_damaged_order_record_with_no_write(self) -> None:
        saved, identity, keeper, (assignee, producer, last) = self.assigned_item(QUESTION_FORM)
        folder = list_records.folder(keeper) / ".question-reminders"
        folder.mkdir()
        moment = datetime.now(UTC).isoformat()
        for order, name in (("owner", producer.name), ("producer", last.name)):
            _ = (folder / f"{identity}-{saved.id}-{order}").write_text(moment)
            self.assertEqual(self.shown_agent(identity, keeper)[0], name)
        self.assertEqual(len(list(folder.iterdir())), 2)
        # The orders read the old receipts when the record has a fault, and so does the page.
        route = folder / f"{identity}-{saved.id}-route"
        _ = route.write_text("damaged\n")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.shown_agent(identity, keeper)[0], last.name)
            self.assertEqual(route.read_text(), "damaged\n")
            for receipt in folder.glob("*-owner"), folder.glob("*-producer"):
                for path in receipt:
                    path.unlink()
            self.assertEqual(self.shown_agent(identity, keeper)[0], assignee.name)
        # A record with a later time than now is damaged too.
        route.unlink()
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.assertEqual((receivers(10), receivers(20)), ([assignee.id], [producer.id]))
        self.assertEqual(self.shown_agent(identity, keeper)[0], producer.name)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.shown_agent(identity, keeper, after_days=0)[0], assignee.name)

    def test_an_unreadable_receipt_of_a_question_stops_no_other_item(self) -> None:
        for damage in ("bytes", "folder"):
            with self.subTest(damage=damage):
                # One fixture gives the two items.
                filed = self.filed_studio_team_question()
                with patch.object(self, "filed_studio_team_question", return_value=filed):
                    saved, identity, keeper, (assignee, producer, _) = self.assigned_item(QUESTION_FORM)
                    second, other, _, _ = self.assigned_item(QUESTION_FORM)
                self.assertNotEqual(identity, other)
                folder = list_records.folder(keeper) / ".question-reminders"
                folder.mkdir()
                for order in ("route", "owner"):
                    path = folder / f"{identity}-{saved.id}-{order}"
                    if damage == "folder":
                        path.mkdir()
                    else:
                        _ = path.write_bytes(b"\xff")
                # An old receipt says that the producer of the other item has its order.
                _ = (folder / f"{other}-{second.id}-owner").write_text(datetime.now(UTC).isoformat())
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(self.shown_agent(identity, keeper)[0], assignee.name)
                    self.assertEqual(self.shown_agent(other, keeper)[0], producer.name)
                self.assertIn(f"the_list: {identity}: question reminder: ", errors.getvalue())
                self.assertNotIn(f"the_list: {other}:", errors.getvalue())

    def test_the_page_names_the_next_agent_when_the_present_one_leaves_the_route(self) -> None:
        """The page does not wait for the next order. A Parked item has no next order."""
        for name in ("owner change", "parked", "left the staff"):
            with self.subTest(name=name):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(QUESTION_FORM)
                new = fixture_member("showrunner", name="new-assignee")
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual(receivers(10), [assignee.id])
                self.assertEqual(self.shown_agent(identity, keeper)[0], assignee.name)
                members = staff.snapshot()
                target = new
                if name == "left the staff":
                    target = producer
                    exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
                    members = replace(members, rows=tuple(
                        replace(row, exited=exited) if row.id == assignee.id else row for row in members.rows))
                else:
                    _ = the_list.update(keeper, identity, {"owner": new.id}, source="nate")
                if name == "parked":
                    store = list_records.item_store(keeper)
                    with store.locked():
                        the_list.save_item(store, replace(list_records.load(keeper, identity),
                                                          parked_until=datetime.now(UTC) + timedelta(days=9)))
                with patch.object(staff, "snapshot", return_value=members):
                    self.assertEqual(self.shown_agent(identity, keeper)[0], target.name)
                    self.assertEqual(receivers(11), [] if name == "parked" else [target.id])
                    self.assertEqual(self.shown_agent(identity, keeper)[0], target.name)

    def test_the_page_names_each_agent_one_time_with_two_open_questions(self) -> None:
        """The follow-up goes to the producer. The first question goes along its route."""
        for orders in (1, 2):
            with self.subTest(orders=orders):
                saved, identity, keeper, agents = self.assigned_item(QUESTION_FORM)
                assignee, producer, _ = agents
                receivers = self.question_job(saved, identity, keeper, set(), [])
                for order, agent in enumerate(agents[:orders], 1):
                    self.assertEqual(receivers(10 * order), [agent.id])
                _ = self.follow_up(saved, identity, keeper, "Which label was wrong?")
                self.assertEqual(self.shown_agent(identity, keeper, sent=False)[0],
                                 f"{assignee.name}, {producer.name}" if orders == 1 else producer.name)

    def shown_reasons(self, identity: str, keeper: staff.StaffId) -> tuple[bool, list[str]]:
        """Tell if the card names the agent that will answer, and return its Waiting reasons. The later read must agree."""
        entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
        root = review_link.review_root()
        card = list_page.render_item_detail(root, entry, status=self.server.delivery_status, review_records={}).decode()

        def reasons(markup: str) -> list[str]:
            return [html.unescape(re.sub("<[^>]+>", "", part.split("</span>", 1)[0]))
                    for part in markup.split("Waiting reason: ")[1:]]

        if review_page.review_detail_keys(entry.item):
            later = list_page.render_review_updates(root, staff.snapshot(), {})
            self.assertEqual(reasons(later.split(f'data-list-review-key="{entry.key}"', 1)[1].split("</template>", 1)[0]),
                             reasons(card))
        return "<p data-waiting-note>" in card, reasons(card)

    def card_reasons(self, form: SentForm, agent: staff.StaffRow) -> list[str]:
        """Return the Waiting reasons of a card that names this agent. The card of a moved Proposal has no part for them."""
        return [] if form == SENT_FORMS[-1] else [review_submissions.answer_reason(agent.name)]

    def later_reasons(self, identity: str, keeper: staff.StaffId) -> tuple[bool, list[str]]:
        """Read the card after the orders of the test."""
        with patch.object(the_list, "now", return_value=datetime.now(UTC) + timedelta(days=1)):
            return self.shown_reasons(identity, keeper)

    def test_the_card_of_a_report_names_the_agent_that_has_its_order(self) -> None:
        for form in SENT_FORMS[1:]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, last) = self.assigned_item(form)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual(self.shown_reasons(identity, keeper), (False, self.card_reasons(form, assignee)))
                for minutes, agent in ((10, assignee), (20, producer), (30, last)):
                    self.assertEqual(receivers(minutes), [agent.id])
                    folder = list_records.folder(keeper) / ".question-reminders"
                    before = {path: path.read_bytes() for path in folder.iterdir()}
                    self.assertEqual(self.later_reasons(identity, keeper), (False, self.card_reasons(form, agent)))
                    # A read of the card writes nothing.
                    self.assertEqual({path: path.read_bytes() for path in folder.iterdir()}, before)

    def test_an_unreadable_receipt_of_a_report_stops_no_other_item(self) -> None:
        for damage in ("bytes", "folder"):
            with self.subTest(damage=damage):
                # One fixture gives the two items.
                filed = self.filed_studio_team_question()
                with patch.object(self, "filed_studio_team_question", return_value=filed):
                    saved, identity, keeper, (assignee, producer, _) = self.assigned_item(SENT_FORMS[1])
                    _, other, _, _ = self.assigned_item(SENT_FORMS[2])
                self.assertLess(int(identity[1:]), int(other[1:]))
                receipt = list_records.folder(keeper) / ".question-reminders" / f"{identity}-{self.first_wait(saved)}-owner"
                receipt.parent.mkdir()
                if damage == "folder":
                    receipt.mkdir()
                else:
                    _ = receipt.write_bytes(b"\xff")
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(self.shown_reasons(identity, keeper), (False, self.card_reasons(SENT_FORMS[1], producer)))
                    self.assertEqual(self.linked_reasons(saved), self.card_reasons(SENT_FORMS[1], producer))
                    self.assertEqual(self.shown_reasons(other, keeper), (False, self.card_reasons(SENT_FORMS[2], assignee)))
                self.assertIn(f"the_list: {identity}: question reminder: ", errors.getvalue())
                self.assertNotIn(f"the_list: {other}:", errors.getvalue())
                # The reminder job also sends the order of the other item.
                start = self.asked_time(saved, identity, keeper)
                with (patch.object(the_list, "now", return_value=start + timedelta(minutes=11)),
                      patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                      patch.object(the_list, "_session_stopped", return_value=False),
                      patch.object(the_list, "_send_assignment_notice") as send, redirect_stderr(io.StringIO()) as errors):
                    the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
                order, = send.call_args_list
                self.assertIn(f" on List item {other[1:]} ", cast(str, order.args[1]))
                self.assertIn(f"the_list: {identity}: question reminder: ", errors.getvalue())

    def linked_reasons(self, saved: review_submissions.SavedSubmission) -> list[str]:
        """Open the linked card of a report, and return its Waiting reason."""
        key = review_submissions.sent_item(saved.key).record_key
        cache = review_page.ReviewSnapshotCache(review_link.review_root(), start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(self.server, "review_cache", cache):
            reply = self.request(review_actions.studio_card_url(key) + "&"
                                 + urlencode({"list-copy": review_page.list_review_copy_at(key, saved.path)}))
        self.assertEqual(reply.status, 200)
        shown = re.search(r"<div data-card-settings hidden>(.*?)</div>", reply.body.decode(), re.DOTALL)
        assert shown is not None
        entry = cast(dict[str, dict[str, str]], json.loads(html.unescape(shown[1])))["entry"]
        return [entry["waitingWhy"]] if "waitingWhy" in entry else []

    def test_the_linked_card_of_a_report_names_the_agent_that_has_its_order(self) -> None:
        for form in SENT_FORMS[1:4]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual(self.linked_reasons(saved), self.card_reasons(form, assignee))
                folder = list_records.folder(keeper) / ".question-reminders"
                for minutes, agent in ((10, assignee), (20, producer)):
                    self.assertEqual(receivers(minutes), [agent.id])
                    before = {path: path.read_bytes() for path in folder.iterdir()}
                    with patch.object(the_list, "now", return_value=datetime.now(UTC) + timedelta(days=1)):
                        self.assertEqual(self.linked_reasons(saved), self.card_reasons(form, agent))
                    # A read of the card writes nothing.
                    self.assertEqual({path: path.read_bytes() for path in folder.iterdir()}, before)
                # A List question of nate replaces the report. The newest open one names its recipient.
                key, proposal = review_submissions.sent_item(saved.key).record_key, form.kind is new_item_dialog.SubmissionKind.PROPOSAL
                for words, agent in (("Which label?", assignee), ("Which page?", producer), ("Which text?", assignee)):
                    _ = list_question_delivery.ask_work(keeper, identity, key, agent.id, words,
                                                        self.server.delivery_status)
                    # The question becomes the reason of a Proposal. That is not a reason of New item, so it stays.
                    self.assertEqual(self.linked_reasons(saved), [words] if proposal else self.card_reasons(form, agent))
                for question in list_records.load(keeper, identity).questions:
                    self.assertEqual(self.answer_as(producer, identity, question.question_id, "The top label."), "")
                self.assertEqual(self.linked_reasons(saved), self.card_reasons(form, producer))

    def test_the_linked_card_of_a_report_with_no_orders_keeps_its_reason(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS[1:4]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                kept, item = self.card_reasons(form, producer), list_records.load(keeper, identity)
                assert isinstance(item.opened, datetime)
                self.assertEqual(self.linked_reasons(saved), self.card_reasons(form, assignee))
                with patch.object(the_list, "_REPORT_ROUTE_START", item.opened + timedelta(microseconds=1)):
                    self.assertEqual(self.linked_reasons(saved), kept)
                with patch.object(review_submissions, "record_place", return_value=None):
                    self.assertEqual(self.linked_reasons(saved), kept)
                for fault in (staff.StaffRefused("no staff"), update_registration.RegistrationFailure("questions", "no record")):
                    with (patch.object(review_submissions, "record_place", side_effect=fault),
                          redirect_stderr(io.StringIO()) as errors):
                        self.assertEqual(self.linked_reasons(saved), kept)
                    self.assertIn(f": waiting reason: {fault}", errors.getvalue())
                store = list_records.item_store(keeper)
                with store.locked():
                    the_list.save_item(store, replace(item, state=list_records.ItemState.WORKING))
                self.assertEqual(self.linked_reasons(saved), kept)
                with store.locked():
                    the_list.save_item(store, item)
                reason = "The build must end first."
                _ = saved.path.write_text(saved.path.read_text(encoding="utf-8").replace(
                    review_submissions.answer_reason(producer.name), reason), encoding="utf-8")
                self.assertEqual(self.linked_reasons(saved), [reason])

    def test_the_card_of_a_report_with_no_orders_keeps_its_reason(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS[1:-1]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                kept = (False, self.card_reasons(form, producer))
                item = list_records.load(keeper, identity)
                assert isinstance(item.opened, datetime)
                with patch.object(the_list, "_REPORT_ROUTE_START", item.opened + timedelta(microseconds=1)):
                    self.assertEqual(self.shown_reasons(identity, keeper), kept)
                store = list_records.item_store(keeper)
                with store.locked():
                    the_list.save_item(store, replace(item, state=list_records.ItemState.WORKING))
                self.assertEqual(self.shown_reasons(identity, keeper), kept)
                with store.locked():
                    the_list.save_item(store, item)
                self.assertEqual(self.shown_reasons(identity, keeper), (False, self.card_reasons(form, assignee)))
                self.assertEqual(self.answer_as(assignee, identity, self.first_wait(saved), "The label was wrong."), "")
                self.assertNotIn(review_submissions.answer_reason(assignee.name), self.shown_reasons(identity, keeper)[1])

    def test_the_card_names_the_present_agent_while_an_agent_waits_for_nate(self) -> None:
        for form in SENT_FORMS[1:]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual((receivers(10), receivers(20)), ([assignee.id], [producer.id]))
                self.ask_nate(identity, keeper, assignee, self.asked_time(saved, identity, keeper), None)
                self.assertEqual(self.later_reasons(identity, keeper)[1], self.card_reasons(form, producer))

    def test_each_report_of_an_item_names_its_own_agent(self) -> None:
        # One fixture gives the two items.
        filed = self.filed_studio_team_question()
        with patch.object(self, "filed_studio_team_question", return_value=filed):
            _, other, _, _ = self.assigned_item(SENT_FORMS[2])
            saved, identity, keeper, (assignee, producer, _) = self.assigned_item(SENT_FORMS[1])
        store, second = list_records.item_store(keeper), list_records.load(keeper, other)
        assert isinstance(second.report, list_records.ListReport)
        with store.locked():
            store.path(other).unlink()
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.assertEqual((receivers(10), receivers(20)), ([assignee.id], [producer.id]))
        item = list_records.load(keeper, identity)
        with store.locked():
            the_list.save_item(store, replace(item, later_reports=(second.report,),
                                              reviews=tuple(dict.fromkeys((*item.reviews, *second.reviews)))))
        self.assertEqual(self.later_reasons(identity, keeper),
                         (False, [review_submissions.answer_reason(agent.name) for agent in (producer, assignee)]))

    def test_the_card_hides_the_new_item_reason_while_it_names_who_answers(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                question = form is QUESTION_FORM
                self.assertEqual(self.shown_reasons(identity, keeper),
                                 (True, []) if question else (False, self.card_reasons(form, assignee)))
                _ = the_list.refresh_list_projections()
                for rows in list_page.StudioRows:
                    for agent in (assignee, producer):
                        self.assertNotIn(review_submissions.answer_reason(agent.name), self.row_markup(identity, rows))
                if question:
                    assert isinstance(saved.record, update_registration.QuestionRecord)
                    update_registration.set_waiting_why(saved.record, "The build must end first.")
                    self.assertEqual(self.shown_reasons(identity, keeper), (True, ["The build must end first."]))

    def test_the_card_of_a_report_hides_the_reason_while_a_list_question_is_open(self) -> None:
        self.share_runner_fixture = True
        waiting = list_question_delivery.WaitingForAnswer()
        for form in (form for form in SENT_FORMS if form is not QUESTION_FORM):
            with self.subTest(form=form):
                _, identity, keeper, (_, producer, _) = self.assigned_item(form)
                item = replace(list_records.load(keeper, identity), questions=(
                    question_record.Question("Q1", datetime.now(UTC).isoformat(), "Which label moved?"),))
                store = list_records.item_store(keeper)
                with store.locked():
                    the_list.save_item(store, item)
                with patch.object(list_question_delivery, "question_visibility", return_value=waiting):
                    self.assertEqual(self.shown_reasons(identity, keeper), (True, []))
                    if form != SENT_FORMS[1]:
                        continue
                    # An Enhancement has no route, so its card does not change.
                    assert isinstance(item.report, list_records.ListReport)
                    with store.locked():
                        the_list.save_item(store, replace(item, report=replace(
                            item.report, kind=list_records.ReportKind.ENHANCEMENT)))
                    self.assertEqual(self.shown_reasons(identity, keeper),
                                     (True, [review_submissions.answer_reason(producer.name)]))

    def test_only_a_reason_of_new_item_is_hidden(self) -> None:
        self.share_runner_fixture = True
        reason = review_submissions.answer_reason("page-producer")
        reasons = list_page.NewItemReasons(frozenset({reason}), line_shown=True)
        saved, identity, keeper, _ = self.assigned_item(QUESTION_FORM)
        self.assertEqual(list_page.shown_reason(reason, new_item_dialog.NoReviewSubmission(), "", reasons), reason)
        self.assertEqual(self.shown_reasons(identity, keeper), (True, []))
        # The reason stays when the card has no line.
        entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
        members = staff.snapshot()
        shown = list_page.new_item_reasons(entry, list_question_delivery.WaitingForAnswer(), members)
        self.assertIn(review_submissions.answer_reason("asked-producer"), shown.saved)
        self.assertTrue(shown.line_shown)
        self.assertFalse(list_page.new_item_reasons(entry, list_question_delivery.QuestionAttention(), members).line_shown)
        _ = self.follow_up(saved, identity, keeper, "Which label was wrong?")
        self.assertEqual(self.shown_reasons(identity, keeper), (False, ["Which label was wrong?"]))
        saved, identity, keeper, _ = self.assigned_item(SENT_FORMS[1])
        assert isinstance(saved.record, investigation.Investigation)
        _ = saved.path.write_text(saved.path.read_text(encoding="utf-8").replace(
            review_submissions.answer_reason("asked-producer"), "The build must end first."), encoding="utf-8")
        self.assertEqual(self.shown_reasons(identity, keeper), (False, ["The build must end first."]))

    def test_the_assignee_of_a_new_item_has_the_first_order_and_its_producer_the_second(self) -> None:
        """List 6378: nate chose the assignee, so the assignee answers first."""
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            for place in range(3):
                with self.subTest(form=form, place=place):
                    saved, identity, keeper, agents = self.assigned_item(form)
                    reply = review_submissions.list_reply(saved.key)
                    assert reply is not None
                    self.assertEqual(reply.route, tuple(agent.id for agent in agents))
                    sent: list[tuple[staff.StaffId, str]] = []
                    receivers = self.question_job(saved, identity, keeper, set(), sent)
                    self.assertEqual(receivers(9), [])
                    for order, agent in enumerate(agents[:place + 1], 1):
                        self.assertEqual(receivers(10 * order), [agent.id])
                    question = sent[0][1].partition(" --question ")[2].split()[0]
                    self.assertEqual(self.answer_as(agents[place], identity, question, "The label was wrong."), "")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                     review_submissions.SavedAnswer(agents[place].id, "The label was wrong."))

    def test_the_new_assignee_of_a_new_item_answers_first(self) -> None:
        """A wait that runs keeps its start time. An agent that had an order can still answer."""
        self.share_runner_fixture = True
        # Before the move, a new owner approves a Proposal, so it waits no more.
        for form in (form for form in SENT_FORMS if form != SENT_FORMS[3]):
            for name, before, after, answers_new in (
                    ("before the first order", {9: None}, {9: None, 10: 3, 20: 0, 30: 1, 40: 2}, True),
                    ("after the first order", {10: 0}, {11: 3, 20: None, 21: 1, 31: 2}, False),
                    ("after the order of the producer", {10: 0, 20: 1}, {21: None, 29: None, 30: 2}, True)):
                with self.subTest(form=form, name=name):
                    saved, identity, keeper, assigned = self.assigned_item(form)
                    agents = (*assigned, fixture_member("showrunner", name="new-assignee"))
                    receivers = self.question_job(saved, identity, keeper, set(), [])

                    def check(expected: Mapping[int, int | None], receivers: Callable[[int], list[staff.StaffId]] = receivers,
                              agents: tuple[staff.StaffRow, ...] = agents) -> None:
                        for minutes, place in expected.items():
                            self.assertEqual(receivers(minutes), [] if place is None else [agents[place].id], minutes)

                    check(before)
                    _ = the_list.update(keeper, identity, {"owner": agents[3].id}, source="nate")
                    self.assertEqual(list_records.load(keeper, identity).owner, agents[3].id)
                    reply = review_submissions.list_reply(saved.key)
                    assert reply is not None
                    self.assertEqual(reply.receiver, agents[3].id)
                    check(after)
                    answerer = agents[3] if answers_new else agents[0]
                    question = self.first_wait(saved)
                    self.assertEqual(self.answer_as(answerer, identity, question, "The label was wrong."), "")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                     review_submissions.SavedAnswer(answerer.id, "The label was wrong."))

    def change_owner(self, saved: review_submissions.SavedSubmission, identity: str, keeper: staff.StaffId,
                     owner: staff.StaffRow, route: tuple[staff.StaffRow, ...]) -> None:
        """Give the item to another agent, and check the route."""
        _ = the_list.update(keeper, identity, {"owner": owner.id}, source="nate")
        reply = review_submissions.list_reply(saved.key)
        assert reply is not None
        self.assertEqual(reply.route, tuple(agent.id for agent in route))

    def test_the_agent_that_nate_asked_stays_on_the_route_after_an_owner_change(self) -> None:
        """Before the move, a new owner approves a Proposal, so it waits no more."""
        sent: list[tuple[staff.StaffId, str]] = []
        for form in (form for form in SENT_FORMS if form != SENT_FORMS[3]):
            with self.subTest(form=form, name="a chosen assignee"):
                saved, identity, keeper, (asked, producer, last) = self.assigned_item(form)
                self.assertEqual(review_submissions.sent_item(saved.key).asked, asked.id)
                new = fixture_member("showrunner", name="new-assignee")
                route = (new, asked, producer, last)
                self.change_owner(saved, identity, keeper, new, route)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                for order, agent in enumerate(route, 1):
                    self.assertEqual(receivers(10 * order), [agent.id])
                    if form is QUESTION_FORM:
                        self.assertEqual(self.shown_agent(identity, keeper)[0], agent.name)
                self.assertEqual(receivers(300), [])
            with self.subTest(form=form, name="no chosen assignee"):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agents = self.route_agents(saved)
                self.assertEqual(review_submissions.sent_item(saved.key).asked, agents[0].id)
                unit = fixture_member("unit", name="label-team", parent=fixture_member("showrunner", name="team-runner").id)
                receivers = self.question_job(saved, identity, keeper, set(), sent)
                # The unit takes the question from the agent that nate asked.
                self.assertEqual(receivers(10), [agents[0].id])
                self.change_owner(saved, identity, keeper, unit, (unit, *agents))
                self.assertEqual(receivers(11), [unit.id])
                self.assertIn("and the item has a new owner. Answer it now.", sent[0][1])
                self.assertEqual([receivers(minutes) for minutes in (20, 21)], [[], [agents[1].id]])

    def test_each_agent_of_the_longer_route_can_answer(self) -> None:
        self.share_runner_fixture = True
        for form in (QUESTION_FORM, SENT_FORMS[4]):
            for place in range(4):
                with self.subTest(form=form, place=place):
                    saved, identity, keeper, agents = self.assigned_item(form)
                    new = fixture_member("showrunner", name="new-assignee")
                    self.change_owner(saved, identity, keeper, new, route := (new, *agents))
                    question = self.first_wait(saved)
                    self.assertEqual(self.answer_as(route[place], identity, question, "The label was wrong."), "")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                     review_submissions.SavedAnswer(route[place].id, "The label was wrong."))

    def test_the_route_with_an_asked_agent_that_left_or_that_is_the_owner_again(self) -> None:
        exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
        for form in (QUESTION_FORM, SENT_FORMS[4]):
            with self.subTest(form=form, name="left"):
                saved, identity, keeper, (asked, producer, last) = self.assigned_item(form)
                new = fixture_member("showrunner", name="new-assignee")
                members = staff.snapshot()
                self.change_owner(saved, identity, keeper, new, (new, asked, producer, last))
                receivers = self.question_job(saved, identity, keeper, set(), [])
                with patch.object(staff, "snapshot", return_value=replace(members, rows=tuple(
                        replace(row, exited=exited) if row.id == asked.id else row for row in members.rows))):
                    self.assertEqual([receivers(minutes) for minutes in (10, 20, 30)], [[new.id], [producer.id], [last.id]])
            # Each agent gets one order, so the question goes on when the asked agent had it.
            for name, before, after in (("owner again before the order of the new owner", {10: 0}, {11: None, 20: 1, 30: 2}),
                                        ("owner again after the order of the new owner", {10: 0, 11: 3}, {12: 1, 22: 2})):
                with self.subTest(form=form, name=name):
                    saved, identity, keeper, agents = self.assigned_item(form)
                    new = fixture_member("showrunner", name="new-assignee")
                    receivers = self.question_job(saved, identity, keeper, set(), [])
                    self.assertEqual(receivers(10), [agents[0].id])
                    self.change_owner(saved, identity, keeper, new, (new, *agents))
                    if 11 in before:
                        self.assertEqual(receivers(11), [new.id])
                    self.change_owner(saved, identity, keeper, agents[0], agents)
                    for minutes, place in after.items():
                        self.assertEqual(receivers(minutes), [] if place is None else [agents[place].id], minutes)

    def ask_nate(self, identity: str, keeper: staff.StaffId, asker: staff.StaffRow, asked: datetime, answered: datetime | None,
                 kind: str = "question") -> None:
        """Save the question of an agent to nate on the item, open or with its answer."""
        item = list_records.load(keeper, identity)
        if kind == "choice":
            item = replace(item, asks=(list_records.Ask(
                "A1", list_records.AskKind.CHOICE, "Which label?", "The two labels differ.", asker.id, False, asked,
                list_records.ChoiceDetails(("Old", "New"), "I use it."),
                list_records.AskOpen() if answered is None else list_records.ChoiceAnswered(answered, "go-1", "Old")),))
        elif kind == "exchange":
            key = f"question/{asker.id}/Q9.md"
            item = replace(item, filed_exchanges=(*(exchange for exchange in item.filed_exchanges
                                                    if exchange.source_key != key), list_exchange.FiledExchange(
                list_exchange.Source.STAFF_QUESTION, key, "Q9", list_exchange.Direction.QUESTION_TO_NATE,
                "Which label?", asked, asker.id, list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.OPEN if answered is None
                else list_exchange.ExchangeAnswer("Old", answered, list_exchange.AnswerRead.READ)),))
        else:
            item = replace(item, agent_questions=(list_records.AgentQuestion(
                "W1", "ask-1", asker.id, "Which label?", asked,
                list_records.FoundWork("Other label", "Which label?", "It is right.", list_records.ItemType.BUG,
                                       list_records.FoundWorkAnswer.ADD, "Users see it.")
                if kind == "found work" else list_records.WaitingWork(),
                list_records.AgentQuestionOpen() if answered is None
                else list_records.AgentQuestionAnswer(answered, "Old", list_records.WordsOnly.ANSWER)),))
        store = list_records.item_store(keeper)
        with store.locked():
            the_list.save_item(store, item)

    def test_an_open_question_to_nate_stops_the_orders_and_late(self) -> None:
        """The turn is with nate. The wait of the present agent starts again at the answer of nate."""
        cases = [(form, "question") for form in SENT_FORMS] + [(QUESTION_FORM, "choice"), (QUESTION_FORM, "exchange")]
        for form, kind in cases:
            with self.subTest(form=form, kind=kind):
                saved, identity, keeper, (assignee, producer, last) = self.assigned_item(form)
                start = self.asked_time(saved, identity, keeper)

                def at(minutes: int, start: datetime = start) -> datetime:
                    return start + timedelta(minutes=minutes)

                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.ask_nate(identity, keeper, assignee, at(5), None, kind)
                self.assertEqual((receivers(10), receivers(30)), ([], []))
                self.ask_nate(identity, keeper, assignee, at(5), at(35), kind)
                self.assertEqual([receivers(minutes) for minutes in (44, 45, 54, 55)], [[], [assignee.id], [], [producer.id]])
                self.assertTrue(self.question_is_late(identity, keeper))
                if form is QUESTION_FORM:
                    self.assertEqual(self.shown_agent(identity, keeper)[0], producer.name)
                self.ask_nate(identity, keeper, producer, at(58), None, kind)
                self.assertFalse(self.question_is_late(identity, keeper))
                self.assertEqual(receivers(90), [])
                if form is QUESTION_FORM:
                    # The note keeps the present agent, because its answer still waits.
                    self.assertEqual(self.shown_agent(identity, keeper)[0], producer.name)
                self.ask_nate(identity, keeper, producer, at(58), at(100), kind)
                self.assertFalse(self.question_is_late(identity, keeper))
                self.assertEqual(receivers(109), [])
                self.assertFalse(self.question_is_late(identity, keeper))
                self.assertEqual(receivers(110), [last.id])
                self.assertTrue(self.question_is_late(identity, keeper))
                self.assertEqual(self.answer_as(last, identity, self.first_wait(saved), "The label was wrong."), "")
                self.assertEqual(receivers(300), [])
                self.assertFalse(self.question_is_late(identity, keeper))

    def test_a_question_to_nate_from_before_the_report_stops_no_order_and_no_late(self) -> None:
        cases = [(form, "choice") for form in SENT_FORMS] + [(SENT_FORMS[1], "question"), (SENT_FORMS[1], "exchange")]
        for form, kind in cases:
            with self.subTest(form=form, kind=kind):
                saved, identity, keeper, (assignee, producer, last) = self.assigned_item(form)
                start = self.asked_time(saved, identity, keeper)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                asked = start - timedelta(days=7)
                self.ask_nate(identity, keeper, assignee, asked, None, kind)
                self.assertEqual((receivers(10), receivers(20)), ([assignee.id], [producer.id]))
                self.assertTrue(self.question_is_late(identity, keeper))
                # Its answer also starts no new wait.
                self.ask_nate(identity, keeper, assignee, asked, start + timedelta(minutes=25), kind)
                self.assertTrue(self.question_is_late(identity, keeper))
                self.assertEqual((receivers(29), receivers(30)), ([], [last.id]))

    def test_a_staff_question_to_nate_in_the_minute_of_the_report_stops_the_orders_and_late(self) -> None:
        """The record of a staff question has its time in whole minutes."""
        saved, identity, keeper, (assignee, _, _) = self.assigned_item(SENT_FORMS[1])
        start = self.asked_time(saved, identity, keeper)
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.ask_nate(identity, keeper, assignee, start.replace(second=0, microsecond=0), None, "exchange")
        self.assertEqual(receivers(10), [])
        path = the_list._holders_path(  # pyright: ignore[reportPrivateUsage]
            list_records.folder(keeper) / ".question-reminders", identity, self.first_wait(saved))
        path.parent.mkdir(exist_ok=True)
        minute = start.replace(second=0, microsecond=0) + timedelta(minutes=20)

        def late(since: datetime, answered: datetime | None) -> bool:
            """Give the present agent its order at 'since', in the minute in which it asked nate or later."""
            the_list._save_holders(path, the_list.QuestionHolders((assignee.id,), since, late=True))  # pyright: ignore[reportPrivateUsage]
            self.ask_nate(identity, keeper, assignee, minute, answered, "exchange")
            return self.question_is_late(identity, keeper)

        answered = minute + timedelta(seconds=40)
        self.assertFalse(late(minute + timedelta(seconds=10), None))
        self.assertFalse(late(minute + timedelta(seconds=10), answered))
        # The wait that starts at the answer can end with no answer of the agent.
        self.assertTrue(late(answered, answered))
        # An order went out after the agent asked nate. The next run removes its mark.
        self.assertTrue(late(minute + timedelta(minutes=1), None))
        self.assertEqual(receivers(22), [])
        self.assertFalse(self.question_is_late(identity, keeper))

    def test_a_fault_of_the_staff_or_of_a_question_record_stops_no_order_of_another_item(self) -> None:
        # One fixture gives the two items.
        filed = self.filed_studio_team_question()
        with patch.object(self, "filed_studio_team_question", return_value=filed):
            saved, identity, keeper, (assignee, _, _) = self.assigned_item(SENT_FORMS[1])
            *_, (receiver, _, _) = self.assigned_item(SENT_FORMS[2])
        read = the_list._read_sent_report  # pyright: ignore[reportPrivateUsage]
        failure = update_registration.RegistrationFailure("questions", "no record")

        def fail_first(item: list_records.ListItem, key: str) -> the_list.NativeQuestion:
            if item.id == identity:
                raise failure
            return read(item, key)

        def orders(minutes: int) -> tuple[list[staff.StaffId], str]:
            with (patch.object(the_list, "now", return_value=self.asked_time(saved, identity, keeper) + timedelta(minutes=minutes)),
                  patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                  patch.object(the_list, "_session_stopped", return_value=False),
                  patch.object(the_list, "_send_assignment_notice") as send, redirect_stderr(io.StringIO()) as errors):
                the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
            return [cast(staff.StaffRow, call.args[0]).id for call in send.call_args_list], errors.getvalue()

        with patch.object(the_list, "_read_sent_report", side_effect=fail_first):
            sent, errors = orders(11)
        self.assertEqual(sent, [receiver.id])
        self.assertIn(f"the_list: {identity}: question reminder: {failure}", errors)
        # A List question goes out before the reports. Its staff fault also stops no report.
        key = review_submissions.sent_item(saved.key).record_key
        _ = list_question_delivery.ask_work(keeper, identity, key, assignee.id, "Which label?", self.server.delivery_status)
        with patch.object(the_list, "_send_question_order", side_effect=staff.StaffRefused("no staff")):
            sent, errors = orders(22)
        self.assertEqual(len(sent), 1)
        self.assertIn(": question reminder: no staff", errors)

    def test_two_holders_of_the_last_resort_duty_stop_no_route(self) -> None:
        saved, identity, keeper, (assignee, producer, _) = self.assigned_item(SENT_FORMS[1])
        with (patch.object(staff, "duty_holder", side_effect=staff.StaffRefused("two holders")),
              redirect_stderr(io.StringIO()) as errors):
            route = the_list.question_route(assignee.id, staff.snapshot(), keeper, producer.id)
            self.assertEqual([agent.id for agent in route], list(dict.fromkeys((assignee.id, producer.id, keeper))))
            self.assertEqual(self.linked_reasons(saved), self.card_reasons(SENT_FORMS[1], assignee))
            self.assertEqual(self.question_job(saved, identity, keeper, set(), [])(10), [assignee.id])
        self.assertIn("question reminder: two holders", errors.getvalue())

    def test_after_an_answer_of_nate_an_item_that_an_agent_took_gives_no_order(self) -> None:
        for form in (form for form in SENT_FORMS if form is not QUESTION_FORM):
            for state in (list_records.ItemState.QUEUED, list_records.ItemState.WORKING):
                with self.subTest(form=form, state=state):
                    saved, identity, keeper, (assignee, *_) = self.assigned_item(form)
                    start = self.asked_time(saved, identity, keeper)
                    receivers = self.question_job(saved, identity, keeper, set(), [])
                    self.ask_nate(identity, keeper, assignee, start, start + timedelta(minutes=5))
                    store = list_records.item_store(keeper)
                    with store.locked():
                        the_list.save_item(store, replace(list_records.load(keeper, identity), state=state))
                    self.assertEqual((receivers(15), receivers(300)), ([], []))
                    self.assertFalse(self.question_is_late(identity, keeper))

    def test_an_order_that_failed_before_a_question_to_nate_goes_out_after_the_new_wait(self) -> None:
        saved, identity, keeper, (assignee, producer, _) = self.assigned_item(QUESTION_FORM)
        start = self.asked_time(saved, identity, keeper)
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.assertEqual(receivers(10), [assignee.id])
        with patch.object(the_list, "_save_holders"):
            self.assertEqual(receivers(20), [producer.id])
        path, = (list_records.folder(keeper) / ".question-reminders").glob("*-route")
        # The run saved its order, and the send failed.
        _ = path.write_text(f"{(start + timedelta(minutes=20)).isoformat()} waiting {assignee.id} {producer.id}\nit has no answer\n")
        self.ask_nate(identity, keeper, assignee, start + timedelta(minutes=21), start + timedelta(minutes=30))
        self.assertEqual([receivers(minutes) for minutes in (31, 39, 40)], [[], [], [producer.id]])

    def test_a_new_owner_gets_its_order_a_full_wait_after_the_answer_of_nate(self) -> None:
        for form in (QUESTION_FORM, SENT_FORMS[4]):
            for failed in (False, True):
                with self.subTest(form=form, failed=failed):
                    saved, identity, keeper, (asked, producer, last) = self.assigned_item(form)
                    start = self.asked_time(saved, identity, keeper)
                    receivers = self.question_job(saved, identity, keeper, set(), [])
                    self.assertEqual(receivers(10), [asked.id])
                    new = fixture_member("showrunner", name="new-assignee")
                    self.change_owner(saved, identity, keeper, new, (new, asked, producer, last))
                    if failed:
                        # The run saved the order to the new owner, and the send failed.
                        path, = (list_records.folder(keeper) / ".question-reminders").glob("*-route")
                        _ = path.write_text(f"{(start + timedelta(minutes=10)).isoformat()} waiting {asked.id} {new.id}\n"
                                            + "the item has a new owner\n")
                    self.ask_nate(identity, keeper, asked, start + timedelta(minutes=11), start + timedelta(minutes=20))
                    self.assertEqual([receivers(minutes) for minutes in (20, 29, 30)], [[], [], [new.id]])
                    self.assertFalse(self.question_is_late(identity, keeper))
                    self.assertEqual([receivers(minutes) for minutes in (39, 40)], [[], [producer.id]])
                    self.assertTrue(self.question_is_late(identity, keeper))

    def test_an_answer_time_with_no_zone_is_utc_and_stops_no_order(self) -> None:
        for kind in ("question", "choice", "exchange"):
            with self.subTest(kind=kind):
                filed = self.filed_studio_team_question()
                with patch.object(self, "filed_studio_team_question", return_value=filed):
                    first, identity, keeper, (assignee, *_) = self.assigned_item(SENT_FORMS[1])
                    _, other, _, _ = self.assigned_item(SENT_FORMS[2])
                self.assertLess(int(identity[1:]), int(other[1:]))
                start = self.asked_time(first, identity, keeper).astimezone(UTC)
                answered = (start + timedelta(minutes=5)).replace(tzinfo=None)
                self.ask_nate(identity, keeper, assignee, start, start + timedelta(minutes=5), kind)
                load = list_records.load

                def without_zone(keeper: staff.StaffId, item_id: str) -> list_records.ListItem:
                    item = load(keeper, item_id)
                    if item_id != identity:
                        return item
                    return replace(
                        item,
                        agent_questions=tuple(replace(question, status=replace(question.status, time=answered))
                                              if isinstance(question.status, list_records.AgentQuestionAnswer) else question
                                              for question in item.agent_questions),
                        asks=tuple(replace(ask, status=replace(ask.status, closed=answered))
                                   if isinstance(ask.status, list_records.ChoiceAnswered) else ask for ask in item.asks),
                        filed_exchanges=tuple(replace(exchange, answer=replace(exchange.answer, time=answered))
                                              if isinstance(exchange.answer, list_exchange.ExchangeAnswer) else exchange
                                              for exchange in item.filed_exchanges))

                def job(minutes: int) -> list[str]:
                    with (patch.object(the_list, "now", return_value=start + timedelta(minutes=minutes)),
                          patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                          patch.object(the_list, "_session_stopped", return_value=False),
                          patch.object(list_records, "load", side_effect=without_zone),
                          patch.object(the_list, "_send_assignment_notice") as send):
                        the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
                    return [cast(str, call.args[1]).split(" on List item ", 1)[1].split(" ", 1)[0] for call in send.call_args_list]

                number, second = identity[1:], other[1:]
                self.assertEqual([job(minutes) for minutes in (14, 16)], [[second], [number]])
                with patch.object(list_records, "load", side_effect=without_zone):
                    self.assertFalse(the_list.question_late(list_records.load(keeper, identity), keeper))
                self.assertEqual(job(26), [number, second])
                with patch.object(list_records, "load", side_effect=without_zone):
                    self.assertTrue(the_list.question_late(list_records.load(keeper, identity), keeper))

    def test_found_work_does_not_stop_the_orders(self) -> None:
        saved, identity, keeper, (assignee, *_) = self.assigned_item(QUESTION_FORM)
        self.ask_nate(identity, keeper, assignee, self.asked_time(saved, identity, keeper), None, "found work")
        self.assertEqual(self.question_job(saved, identity, keeper, set(), [])(10), [assignee.id])

    def report_names(self, identity: str, keeper: staff.StaffId) -> tuple[list[str], list[str]]:
        """Return the agents that the row names and the agents that the card names. The published row must agree."""
        def names(markup: str, note: str, end: str) -> list[str]:
            return [re.sub("<[^>]+>", "", part.split(end, 1)[0]) for part in markup.split(f" {note}>")[1:]]

        _ = the_list.refresh_list_projections()
        row, published = (names(self.row_markup(identity, rows), "data-open-question-note", "</small>") for rows in (
            list_page.StudioRows.RECORDS, list_page.StudioRows.PUBLISHED))
        self.assertEqual(published, row)
        card = list_page.render_item_detail(
            review_link.review_root(), list_page.ListRecord(keeper, list_records.load(keeper, identity)),
            status=self.server.delivery_status, review_records={}).decode()
        return row, names(card, "data-waiting-note", "</p>")

    def test_a_report_names_an_agent_only_while_a_list_question_is_open(self) -> None:
        """The List question replaces the report, so its recipient has the order. An open report shows no line, only its reason."""
        self.share_runner_fixture = True
        for form in SENT_FORMS[1:]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual((self.report_names(identity, keeper), self.shown_reasons(identity, keeper)),
                                 (([], []), (False, self.card_reasons(form, assignee))))
                self.assertEqual((receivers(10), receivers(20)), ([assignee.id], [producer.id]))
                self.assertEqual((self.report_names(identity, keeper), self.later_reasons(identity, keeper)),
                                 (([], []), (False, self.card_reasons(form, producer))))
                proposal = form.kind is new_item_dialog.SubmissionKind.PROPOSAL
                key = (review_items.proposal_key(proposal_issue.read_proposal(saved.path)) if proposal
                       else f"investigation/{saved.owner}/{saved.id}")
                # The card of a report asks its producer. Nate can also ask the assignee.
                for agent in (producer, assignee):
                    _ = list_question_delivery.ask_work(keeper, identity, key, agent.id, "Which label moved?",
                                                        self.server.delivery_status, replace_wait=True)
                    self.assertEqual(self.report_names(identity, keeper),
                                     ([f"{agent.name} answering"], [f"{agent.name} will answer."]))
                    # The agent that both lines name gets the order.
                    with (patch.object(the_list, "now", return_value=datetime.now(UTC) + timedelta(minutes=11)),
                          patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                          patch.object(the_list, "_session_stopped", return_value=False),
                          patch.object(the_list, "_send_assignment_notice") as send):
                        the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
                    self.assertEqual([cast(staff.StaffRow, call.args[0]).id for call in send.call_args_list], [agent.id])
                question = list_records.load(keeper, identity).questions[-1]
                self.assertEqual(self.answer_as(assignee, identity, question.question_id, "The top label."), "")
                self.assertEqual(self.report_names(identity, keeper), ([], []))

    def test_a_report_that_an_agent_took_or_answered_names_no_agent(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS[1:]:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, *_) = self.assigned_item(form)
                self.assertEqual(self.answer_as(assignee, identity, self.first_wait(saved), "The label was wrong."), "")
                self.assertEqual(self.report_names(identity, keeper), ([], []))
                store = list_records.item_store(keeper)
                with store.locked():
                    the_list.save_item(store, replace(list_records.load(keeper, identity), state=list_records.ItemState.WORKING))
                self.assertEqual(self.report_names(identity, keeper), ([], []))

    def test_the_first_message_goes_to_the_producer_after_an_owner_change(self) -> None:
        """The new owner is the first agent of the route. The message still goes to the agent that nate sent it to."""
        # Before the move, a new owner approves a Proposal, so it waits no more.
        for form in (form for form in SENT_FORMS if form != SENT_FORMS[3]):
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, _) = self.assigned_item(form)
                new = fixture_member("showrunner", name="new-assignee")
                _ = the_list.update(keeper, identity, {"owner": new.id}, source="nate")
                primary, copies = self.first_messages()
                self.assertEqual((list(primary), list(copies)), ([producer.id], [assignee.id]))
                command = the_list.question_answer_command(keeper, identity, self.first_wait(saved))
                reply = review_submissions.list_reply(saved.key)
                assert reply is not None
                self.assertEqual(reply.route[:2], (new.id, assignee.id))
                # The asked agent stays on the route, so it can answer too.
                for message in (primary[producer.id], copies[assignee.id]):
                    self.assert_reply_text(message, form, reply, command)

    def test_the_first_message_goes_to_the_first_agent_of_the_route_with_no_producer_at_work(self) -> None:
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, keeper, (assignee, producer, last) = self.assigned_item(form)
                members = staff.snapshot()
                exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
                without_producer = replace(members, rows=tuple(
                    replace(row, exited=exited) if row.id == producer.id else row for row in members.rows))
                with patch.object(staff, "snapshot", return_value=without_producer):
                    reply = review_submissions.list_reply(saved.key)
                    assert reply is not None
                    self.assertEqual(reply.route, (assignee.id, last.id))
                    primary, copies = self.first_messages()
                self.assertEqual((list(primary), list(copies)), ([assignee.id], [assignee.id]))
                command = the_list.question_answer_command(keeper, identity, self.first_wait(saved))
                for message in (primary[assignee.id], copies[assignee.id]):
                    self.assert_reply_text(message, form, reply, command)

    def test_a_new_owner_ends_the_wait_of_a_proposal_before_the_move(self) -> None:
        saved, identity, keeper, _ = self.assigned_item(SENT_FORMS[3])
        _ = the_list.update(keeper, identity, {"owner": fixture_member("showrunner", name="new-assignee").id}, source="nate")
        self.assertFalse(review_submissions.sent_item(saved.key).awaiting_reply)
        reply = review_submissions.list_reply(saved.key)
        assert reply is not None
        self.assertEqual(reply.command, "")
        receivers = self.question_job(saved, identity, keeper, set(), [])
        self.assertEqual((receivers(10), receivers(300)), ([], []))

    def test_the_producer_of_a_new_item_has_the_first_order_with_no_assignee_at_work(self) -> None:
        """An item with no owner keeps the assignee that nate chose as its first agent."""
        for form in SENT_FORMS:
            for gone in (False, True):
                with self.subTest(form=form, gone=gone):
                    saved, identity, keeper, (assignee, producer, last) = self.assigned_item(form)
                    members = staff.snapshot()
                    if gone:
                        exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
                        members = replace(members, rows=tuple(
                            replace(row, exited=exited) if row.id == assignee.id else row for row in members.rows))
                    else:
                        store = list_records.item_store(keeper)
                        with store.locked():
                            the_list.save_item(store, replace(list_records.load(keeper, identity),
                                                              owner=list_records.UnassignedOwner.NOT_RECORDED))
                    receivers = self.question_job(saved, identity, keeper, set(), [])
                    question = self.first_wait(saved)
                    with patch.object(staff, "snapshot", return_value=members):
                        reply = review_submissions.list_reply(saved.key)
                        assert reply is not None
                        route = (producer, last) if gone else (assignee, producer, last)
                        self.assertEqual(reply.route, tuple(agent.id for agent in route))
                        # An assignee that left has no wait.
                        first = 1 if gone else 10
                        self.assertEqual((receivers(first), receivers(first + 9), receivers(first + 10)),
                                         ([route[0].id], [], [route[1].id]))
                    self.assertEqual(self.answer_as(producer, identity, question, "The label was wrong."), "")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                     review_submissions.SavedAnswer(producer.id, "The label was wrong."))

    def test_an_answer_to_a_new_item_never_waits_for_a_delivery(self) -> None:
        """A close takes the delivery lock before the owner lock. The save of an answer has the owner lock."""
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, _ = self.runner_item(form, "Find why the label moved.")
                delivery = review_link.review_root().resolve() / ".review-link-delivery.lock"
                asked, *_ = self.route_agents(saved)
                question = self.first_wait(saved)
                # The limit makes a wait for the delivery lock fail.
                with file_lock.exclusive(delivery), file_lock.wait_limit(1):
                    self.assertEqual(self.answer_as(asked, identity, question, "The label was wrong."), "")
                self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                 review_submissions.SavedAnswer(asked.id, "The label was wrong."))

    def test_each_agent_of_the_route_can_answer_each_kind(self) -> None:
        self.share_runner_fixture = True
        for form in (form for form in SENT_FORMS if not form.to_producer):
            for place in range(3):
                with self.subTest(form=form, place=place):
                    saved, identity, _ = self.runner_item(form, "Find why the label moved.")
                    agent = self.question_agents(saved)[place]
                    question = self.first_wait(saved)
                    self.assertEqual(self.answer_as(agent, identity, question, "The label was wrong."), "")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                     review_submissions.SavedAnswer(agent.id, "The label was wrong."))

    def test_each_new_item_goes_to_the_next_agent_when_its_agent_is_gone(self) -> None:
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                asked, following, *others = self.route_agents(saved)
                receivers = self.question_job(saved, identity, keeper, {asked.id}, [])
                self.assertEqual((receivers(1), receivers(2)), ([], [following.id]))
                if not others:
                    continue
                members = staff.snapshot()
                exited = staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")
                without_producer = replace(members, rows=tuple(
                    replace(row, exited=exited) if row.id == following.id else row for row in members.rows))
                with patch.object(staff, "snapshot", return_value=without_producer):
                    self.assertEqual((receivers(3), receivers(4)), ([others[0].id], []))

    def test_an_item_that_an_agent_took_gives_no_order(self) -> None:
        state = list_records.ItemState
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                first, second, *_ = self.route_agents(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                store, item = list_records.item_store(keeper), list_records.load(keeper, identity)

                def save(changed: list_records.ListItem, store: record_store.NumberedRecords = store) -> None:
                    with store.locked():
                        the_list.save_item(store, changed)

                cases = [("parked", replace(item, parked_until=datetime.now(UTC) + timedelta(days=9)))]
                # The state of a question says nothing before its answer.
                if form.kind is not new_item_dialog.SubmissionKind.QUESTION:
                    self.assertIs(item.state, state.NEW)
                    cases.extend((taken.value, replace(item, state=taken, next_step="Open the page."))
                                 for taken in (state.WORKING, state.QUEUED, state.DELIVERED))
                    cases.append((state.CLOSED.value, replace(item, state=state.CLOSED, closed=datetime.now(UTC),
                                                              closing_words="The label is correct.")))
                for name, changed in cases:
                    with self.subTest(name=name):
                        save(changed)
                        self.assertEqual((receivers(10), receivers(20)), ([], []))
                        self.assertFalse(self.question_is_late(identity, keeper))
                save(item)
                self.assertEqual((receivers(10), receivers(20)), ([first.id], [second.id]))
                self.assertTrue(self.question_is_late(identity, keeper))
                if form.kind is new_item_dialog.SubmissionKind.QUESTION:
                    continue
                if form.kind is new_item_dialog.SubmissionKind.PROPOSAL:
                    self.assertTrue(proposal_issue.record_review(
                        saved.path, "Use the new names.", review_events.ReviewMark.DONE, date.today()))
                else:
                    save(replace(item, state=state.WORKING))
                self.assertEqual((receivers(30), receivers(300)), ([], []))
                self.assertFalse(self.question_is_late(identity, keeper))

    def old_answer_command(self, member: staff.StaffRow, key: str, words: str, code: str = "old-password") -> str:
        """Run a command from an old message, which still has a password. Return its refusal, or no text after a save."""
        with (redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()),
              patch.dict(os.environ, {"CODEX_THREAD_ID": member.current_session})):
            status = change_page.main(["answer-question", "--item", key, "--question", code,
                                       "--machine", remote.local_machine(), "--text", words])
        # A save with no List producer reports that the List has no copy.
        return errors.getvalue() if status else ""

    def test_an_old_command_with_a_password_uses_the_check_of_the_list_command(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                other, answerer, *_ = self.route_agents(saved)
                outsider = fixture_member("producer", name="page-outsider")
                refusal = self.old_answer_command(outsider, saved.key, "It was lost.\nThe label moved.")
                self.assertIn(f"can answer this {form.kind.value}.", refusal)
                self.assertIn("Your words were:\nIt was lost.\nThe label moved.\n", refusal)
                self.assertIn(f"the_list.py answer {identity} --keeper {keeper} --question ", refusal)
                self.assertNotIn("old-password", refusal)
                self.assertIsNone(review_submissions.sent_item(saved.key).answer)
                for _ in range(2):
                    self.assertEqual(self.old_answer_command(answerer, saved.key, "The label was wrong."), "")
                refusal = self.old_answer_command(other, saved.key, "It was lost.")
                self.assertIn(f"{answerer.name} already answered this {form.kind.value}. The first answer stays.", refusal)
                self.assertIn("Your words were:\nIt was lost.\n", refusal)
                self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                 review_submissions.SavedAnswer(answerer.id, "The label was wrong."))

    def test_a_new_item_with_no_list_producer_saves_the_answer_of_its_agents(self) -> None:
        for form in SENT_FORMS:
            # A moved Bug, Investigation or Proposal is only on the List, so it waits for a List producer.
            if form.route is Route.MOVED and form.kind is not new_item_dialog.SubmissionKind.QUESTION:
                continue
            with self.subTest(form=form):
                case, _, _ = self.filed_studio_team_question()
                recipient = case.ready_submission_recipient()
                with patch.object(record_store, "list_keeper", return_value=None):
                    saved = review_submissions.submit(replace(
                        case.submission_request(form.kind, recipient.id), page="studio",
                        page_recipient=new_item_dialog.PageRecipient.SELECTED))
                    self.assertIsNone(review_submissions.list_place(saved.key))
                    # The guide names a state of the List item, so a report with no List item has only the command.
                    text = change_page.scoped_reply_message(saved.key).text
                    self.assertIn("change_page.py answer-question ", text)
                    self.assertNotIn(ANSWER_GUIDE.strip(), text)
                    _, producer, _ = self.question_agents(saved)
                    outsider = fixture_member("producer", name="page-outsider")
                    refusal = self.old_answer_command(outsider, saved.key, "It was lost.")
                    self.assertIn(f"can answer this {form.kind.value}.", refusal)
                    self.assertIn("Your words were:\nIt was lost.\n", refusal)
                    self.assertIn(f"answer-question --item {saved.key} ", refusal)
                    self.assertEqual(self.old_answer_command(producer, saved.key, "The label was wrong."), "")
                    self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                     review_submissions.SavedAnswer(producer.id, "The label was wrong."))

    def follow_up(self, saved: review_submissions.SavedSubmission, identity: str, keeper: staff.StaffId, words: str) -> str:
        """Let nate ask again after an answer. Give the ID of the follow-up."""
        if isinstance(saved.record, update_registration.QuestionRecord):
            asked = the_list.save_message(keeper, identity, sender=Nate.USER, action=ConversationAction.ASK, words=words,
                                          request="review/" + words.replace(" ", "-"), recipient=saved.owner, notify=True)
            assert asked is not None
            return asked.message.local_question
        if isinstance(saved.record, investigation.Investigation):
            _ = investigation.review_action(saved.owner, saved.id, "question", words, next_wait=reply_proofs.new_reply_wait())
        else:
            self.assertTrue(proposal_issue.record_review(
                saved.path, "question: " + words, review_events.ReviewMark.WAITING, date.today(), waiting_why=words,
                next_wait=reply_proofs.new_reply_wait()))
        sent = review_submissions.sent_item(saved.key)
        return f"{new_item_dialog.read_submission_key(saved.key).item_id}-{sent.wait}"

    def test_a_command_from_before_a_follow_up_saves_nothing(self) -> None:
        """List 6378: the first token gives no answer to the follow-up, from either answer command."""
        for form in SENT_FORMS:
            # Before the move, a question on the card of a report is a List question.
            if form.route is Route.SOURCE:
                continue
            with self.subTest(form=form):
                question = form.kind is new_item_dialog.SubmissionKind.QUESTION
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                asked, other, *_ = self.route_agents(saved)
                first = saved.id if question else new_item_dialog.read_submission_key(saved.key).item_id
                code = save_old_proof(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual(self.answer_as(asked, identity, first, "The label was wrong."), "")
                second = self.follow_up(saved, identity, keeper, "Which label was wrong?")
                # A follow-up of a question on the List is a List question.
                self.assertEqual(second, "Q1" if question else first + "-2")
                path = list_records.item_store(keeper).path(identity)
                before = path.read_bytes()
                command = f"the_list.py answer {identity} --keeper {keeper} --question {second} --text "
                for refusal in (self.answer_as(other, identity, first, "The label\nmoved."),
                                self.old_answer_command(other, saved.key, "The label\nmoved.", code),
                                self.old_answer_command(other, saved.key, "The label\nmoved.", "")):
                    self.assertIn(f"{asked.name} already answered this question. The first answer stays." if question
                                  else f"{first} no longer waits for an answer. nate asked a follow-up.", refusal)
                    self.assertIn("The answer is not saved. Your words were:\nThe label\nmoved.\n", refusal)
                    self.assertIn(command, refusal)
                    self.assertEqual(refusal.count("--question "), 1)
                self.assertEqual(path.read_bytes(), before)
                text = change_page.scoped_reply_message(saved.key).text
                self.assertIn(command, text)
                self.assertNotIn(ANSWER_GUIDE.strip(), text, "The first answer to the report did not end this wait.")
                if not question:
                    self.assertIn(f"Unknown question. Use --question {second}.",
                                  self.answer_as(other, identity, first + "-3", "The top label."))
                    self.assertEqual((receivers(10), receivers(300)), ([], []))
                    self.assertFalse(self.question_is_late(identity, keeper))
                # Only the recipient can answer a List question.
                self.assertEqual(self.answer_as(asked if question else other, identity, second, "The top label."), "")
                if question:
                    answered, = list_records.load(keeper, identity).questions
                    assert answered.answer is not None
                    self.assertEqual(answered.answer.text, "The top label.")
                    continue
                self.assertIn(f"{other.name} already answered this {form.kind.value}.",
                              self.answer_as(asked, identity, second, "The low label."))
                self.assertEqual(self.follow_up(saved, identity, keeper, "Is it correct now?"), first + "-3")
                newest = save_old_proof(replace(saved, details=review_submissions.current_reply_details(saved.key)))
                self.assertEqual(self.old_answer_command(asked, saved.key, "Yes, the label is correct.", newest), "")
                self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                 review_submissions.SavedAnswer(asked.id, "Yes, the label is correct."))

    def test_a_follow_up_during_the_text_check_refuses_the_answer(self) -> None:
        saved, identity, keeper = self.runner_item(SENT_FORMS[-3], "Find why the label moved.")
        asked, *_ = self.route_agents(saved)
        first, answer = new_item_dialog.read_submission_key(saved.key).item_id, review_submissions.answer

        def ask_before_the_save(key: str, words: str, answerer: staff.StaffId, *, members: staff.StaffSnapshot, wait: int) -> bool:
            self.assertTrue(investigation.prepare_submission_reply(
                saved.path, new_item_dialog.read_submission_key(key), "It moved.", asked.id, owner=saved.owner)())
            _ = self.follow_up(saved, identity, keeper, "Where did it move?")
            return answer(key, words, answerer, members=members, wait=wait)

        with patch.object(review_submissions, "answer", side_effect=ask_before_the_save):
            refusal = self.answer_as(asked, identity, first, "The label was wrong.")
        self.assertIn("The selected item changed.", refusal)
        self.assertIn(f"--question {first}-2 ", refusal)
        self.assertEqual(review_submissions.sent_item(saved.key).answer, review_submissions.SavedAnswer(asked.id, "It moved."))

    def test_a_report_from_before_the_start_of_the_route_gives_no_order(self) -> None:
        """List 6378: morty has the older reports. A question has no start time."""
        start = datetime(2026, 12, 25, 10, tzinfo=UTC)
        self.assertEqual(getattr(the_list, "_REPORT_ROUTE_START"), start)
        for form in SENT_FORMS:
            with self.subTest(form=form):
                question = form.kind is new_item_dialog.SubmissionKind.QUESTION
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agent, following, *_ = self.route_agents(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                item = list_records.load(keeper, identity)
                sent = datetime.fromisoformat(review_submissions.sent_item(saved.key).filed or list_records.time_text(item.opened))
                with patch.object(the_list, "_REPORT_ROUTE_START", sent + timedelta(microseconds=1)):
                    self.assertEqual((receivers(10), receivers(20)), ([agent.id], [following.id]) if question else ([], []))
                    self.assertEqual(self.question_is_late(identity, keeper), question)
                assert isinstance(item.opened, datetime)
                published = the_list.waiting_new_item_ids(item)
                self.assertTrue(published)
                with patch.object(the_list, "_REPORT_ROUTE_START", item.opened + timedelta(microseconds=1)):
                    self.assertEqual(the_list.waiting_new_item_ids(item), published if question else ())
                    if not question:
                        first = new_item_dialog.read_submission_key(saved.key).item_id
                        self.assertEqual(self.answer_as(agent, identity, first, "The label was wrong."), "")
                        self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                         review_submissions.SavedAnswer(agent.id, "The label was wrong."))

    def test_a_report_from_the_start_of_the_route_gives_an_order(self) -> None:
        for form in SENT_FORMS:
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agent, following, *_ = self.route_agents(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                item = list_records.load(keeper, identity)
                sent = datetime.fromisoformat(review_submissions.sent_item(saved.key).filed or list_records.time_text(item.opened))
                with patch.object(the_list, "_REPORT_ROUTE_START", sent):
                    self.assertEqual((receivers(10), receivers(20)), ([agent.id], [following.id]))
                    self.assertTrue(self.question_is_late(identity, keeper))

    def test_a_proposal_from_before_the_start_that_goes_on_the_list_later_gives_no_order(self) -> None:
        """The List item is from after the start. The day in the Proposal is from before it."""
        saved, identity, keeper = self.runner_item(SENT_FORMS[3], "Move the label.")
        agent, *_ = self.route_agents(saved)
        receivers = self.question_job(saved, identity, keeper, set(), [])
        opened = list_records.load(keeper, identity).opened
        assert isinstance(opened, datetime)
        today = opened.astimezone(user_zone())
        text = saved.path.read_text(encoding="utf-8")
        day = f'date_created: "[[{today.date().isoformat()}]]"'
        self.assertIn(day, text)
        start = today.replace(hour=0, minute=0, second=0, microsecond=0)
        with patch.object(the_list, "_REPORT_ROUTE_START", start):
            _ = saved.path.write_text(text.replace(day, f'date_created: "[[{today.date() - timedelta(days=1)}]]"'), encoding="utf-8")
            self.assertEqual((receivers(10), receivers(20)), ([], []))
            self.assertFalse(self.question_is_late(identity, keeper))
            _ = saved.path.write_text(text, encoding="utf-8")
            self.assertEqual(receivers(30), [agent.id])

    def test_only_a_bug_an_investigation_and_a_proposal_are_reports_with_orders(self) -> None:
        for kind in (list_records.ReportKind.ENHANCEMENT, list_records.ReportKind.FEATURE, list_records.ReportKind.TASK):
            with self.subTest(kind=kind):
                saved, identity, keeper = self.runner_item(SENT_FORMS[1], "Find why the label moved.")
                agent, *_ = self.route_agents(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                store, item = list_records.item_store(keeper), list_records.load(keeper, identity)
                assert isinstance(item.report, list_records.ListReport)
                with store.locked():
                    the_list.save_item(store, replace(item, report=replace(item.report, kind=kind)))
                self.assertEqual((receivers(10), receivers(300)), ([], []))
                self.assertFalse(self.question_is_late(identity, keeper))
                first = new_item_dialog.read_submission_key(saved.key).item_id
                self.assertEqual(self.answer_as(agent, identity, first, "The label was wrong."), "")
                self.assertEqual(review_submissions.sent_item(saved.key).answer,
                                 review_submissions.SavedAnswer(agent.id, "The label was wrong."))
                # Its first answer gives no New answer mark.
                self.assertEqual(list_records.load(keeper, identity).filed_exchanges, ())

    def test_a_report_with_a_question_on_its_card_gives_no_order(self) -> None:
        """The List question replaces the report. A refused answer names its ID."""
        for form in SENT_FORMS[1:]:
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agent, *_ = self.route_agents(saved)
                first = new_item_dialog.read_submission_key(saved.key).item_id
                code = save_old_proof(saved)
                receivers = self.question_job(saved, identity, keeper, set(), [])
                self.assertEqual((receivers(10), receivers(20)[:1] != []), ([agent.id], True))
                self.assertTrue(self.question_is_late(identity, keeper))
                proposal = form.kind is new_item_dialog.SubmissionKind.PROPOSAL
                key = (review_items.proposal_key(proposal_issue.read_proposal(saved.path)) if proposal
                       else f"investigation/{saved.owner}/{saved.id}")
                _ = list_question_delivery.ask_work(keeper, identity, key, agent.id, "Which label moved?",
                                                    change_page.DeliveryStatus(review_link.review_root()), replace_wait=True)
                asked, = list_records.load(keeper, identity).questions
                orders = list[str]()

                def keep_order(_: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
                    self.assertTrue(urgent and once_key)
                    orders.append(text)

                with (patch.object(the_list, "now", return_value=datetime.now(UTC) + timedelta(minutes=40)),
                      patch.object(the_list, "question_wait_minutes", return_value=(10, 10)),
                      patch.object(the_list, "_session_stopped", return_value=False),
                      patch.object(the_list, "_send_assignment_notice", side_effect=keep_order)):
                    the_list.remind_unanswered_questions(list_records.item_store(keeper), staff.snapshot())
                self.assertTrue(orders)
                for order in orders:
                    self.assertIn(f" --question {asked.question_id} ", order)
                self.assertIn(f" --question {asked.question_id} ", change_page.scoped_reply_message(saved.key).text)
                for refusal in (self.answer_as(agent, identity, first, "The top label."),
                                self.old_answer_command(agent, saved.key, "The top label.", code)):
                    self.assertIn(f"This request has a replacement. Answer question {asked.question_id}.", refusal)
                    self.assertIn("Your words were:\nThe top label.\n", refusal)
                    self.assertIn(f"the_list.py answer {identity} --keeper {keeper} --question {asked.question_id} ", refusal)
                self.assertIsNone(review_submissions.sent_item(saved.key).answer)
                self.assertEqual(self.answer_as(agent, identity, asked.question_id, "The top label."), "")
                # The answer of the List question does not open the report again.
                reply = review_submissions.list_reply(saved.key)
                assert reply is not None
                self.assertEqual(reply.command, "")
                self.assertEqual(change_page.scoped_reply_message(saved.key, "New report.\n\n").text, "New report.")
                with (self.assertRaisesRegex(question_record.AnswerRefused, "^The item is not waiting for a reply.$"),
                      change_page.waiting_submission_reply(saved.key)):
                    self.fail("A replaced report gave a reply command.")
                refusal = self.answer_as(agent, identity, first, "The low label.")
                # The answer of the List question also answers the record of some reports.
                answered = review_submissions.sent_item(saved.key).answer is not None
                self.assertIn("The first answer stays.\n" if answered else "This request has a replacement.\n", refusal)
                self.assertIn("Your words were:\nThe low label.\nNo question waits for this answer.\n", refusal)

    def test_a_question_that_comes_during_the_save_of_a_proposal_stops_the_answer(self) -> None:
        self.share_runner_fixture = True
        for form in (SENT_FORMS[3], SENT_FORMS[6]):
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Move the label.")
                agent, *_ = self.route_agents(saved)
                first = new_item_dialog.read_submission_key(saved.key).item_id
                key, record_review = review_items.proposal_key(proposal_issue.read_proposal(saved.path)), proposal_issue.record_review

                def ask_before_the_save(path: Path, words: str, change: review_events.MarkChange, today: date, who: str, *,
                                        submission_reply: proposal_issue.ProposalSubmissionReply) -> bool:
                    _ = list_question_delivery.ask_work(keeper, identity, key, agent.id, "Which label moved?",
                                                        change_page.DeliveryStatus(review_link.review_root()), replace_wait=True)
                    return record_review(path, words, change, today, who, submission_reply=submission_reply)

                with patch.object(proposal_issue, "record_review", side_effect=ask_before_the_save):
                    refusal = self.answer_as(agent, identity, first, "The top label.")
                asked, = list_records.load(keeper, identity).questions
                self.assertIn(f"This request has a replacement. Answer question {asked.question_id}.", refusal)
                self.assertIsNone(review_submissions.sent_item(saved.key).answer)

    def test_an_unknown_question_names_each_open_report_in_any_state(self) -> None:
        self.share_runner_fixture = True
        for form in SENT_FORMS[1:]:
            with self.subTest(form=form):
                saved, identity, keeper = self.runner_item(form, "Find why the label moved.")
                agent, *_ = self.route_agents(saved)
                first = new_item_dialog.read_submission_key(saved.key).item_id
                store, item = list_records.item_store(keeper), list_records.load(keeper, identity)
                with store.locked():
                    the_list.save_item(store, replace(item, state=list_records.ItemState.QUEUED))
                refusal = self.answer_as(agent, identity, "Q99", "It was lost.")
                self.assertIn(f"Unknown question. Use --question {first}.", refusal)
                self.assertIn(f"--keeper {keeper} --question {first} --text ", refusal)
                self.assertEqual(self.answer_as(agent, identity, first, "The label was wrong."), "")
                refusal = self.answer_as(agent, identity, "Q99", "It was lost.")
                self.assertNotIn(first, refusal)
                self.assertIn("Your words were:\nIt was lost.\nNo question waits for this answer.\n", refusal)

    def test_a_new_session_that_the_staff_copy_of_the_mac_does_not_have_can_answer(self) -> None:
        saved, _, _ = self.runner_item(SENT_FORMS[1], "Find why the label moved.")
        agent, outsider = self.route_agents(saved)[0], fixture_member("producer", name="page-outsider")
        members = staff.snapshot()
        late = replace(members, rows=tuple(replace(row, current_session=staff.StaffId("earlier-session")) if row.id == agent.id else row
                                           for row in members.rows))
        self.assertIsNone(late.by_current_session(agent.current_session))
        with (patch.object(staff, "is_owner", return_value=False), patch.object(staff, "local_snapshot", return_value=late),
              patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreachable("natedev")) as authority):
            self.assertIn("The current session has no staff row.", self.old_answer_command(agent, saved.key, "It was lost."))
            authority.assert_called_once()
            authority.side_effect = staff.StaffRefused("The staff command failed.")
            refusal = self.old_answer_command(agent, saved.key, "It was lost.")
            self.assertIn("The current session has no staff row.", refusal)
            self.assertIn("Your words were:\nIt was lost.\n", refusal)
            self.assertEqual(authority.call_count, 2)
            # The copy can have an old route, so a refusal needs the record of natedev one time.
            self.assertIn("can answer this bug.", self.old_answer_command(outsider, saved.key, "It was lost."))
            self.assertEqual(authority.call_count, 3)
            authority.side_effect = None
            authority.return_value = members
            self.assertEqual(self.old_answer_command(agent, saved.key, "The label was wrong."), "")
            self.assertEqual(authority.call_count, 4)
        self.assertEqual(review_submissions.sent_item(saved.key).answer,
                         review_submissions.SavedAnswer(agent.id, "The label was wrong."))

    def test_a_refused_answer_to_an_older_question_gives_the_words_back(self) -> None:
        reason, words = "The selected Question changed.", "The top label."
        for failure in (update_registration.RegistrationFailure("reply", reason), staff.StaffRefused(reason)):
            for key in ("question/owner/file.md", new_item_dialog.KEY_PREFIX + "question/owner/file.md/request"):
                with (self.subTest(failure=type(failure), key=key), patch.object(change_page, "answer_item", side_effect=failure),
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(change_page.main(["answer-question", "--item", key, "--question", "one", "--text", words]), 1)
                    self.assertEqual(errors.getvalue(), f"change page: {reason}\n" + new_item_answer.refused_answer(
                        words, (change_page.reply_command(key, "one"),)) + "\n")

    def test_an_old_route_in_the_staff_copy_of_the_mac_does_not_stop_an_answer(self) -> None:
        saved, _, _ = self.runner_item(SENT_FORMS[1], "Find why the label moved.")
        *_, last = self.route_agents(saved)
        members = staff.snapshot()
        late = replace(members, rows=tuple(replace(row, duties=()) if row.id == last.id else row for row in members.rows))
        with (patch.object(staff, "is_owner", return_value=False), patch.object(staff, "local_snapshot", return_value=late) as copy,
              patch.object(staff, "authority_snapshot", return_value=members) as authority):
            self.assertEqual(self.old_answer_command(last, saved.key, "The label was wrong."), "")
            authority.assert_called_once()
            copy.return_value = members
            self.assertEqual(self.old_answer_command(last, saved.key, "The label was wrong."), "")
            # A copy with the route needs no connection.
            authority.assert_called_once()

    def test_the_route_of_a_question_has_each_agent_one_time(self) -> None:
        runner = fixture_member("showrunner", name="route-runner")
        unit = fixture_member("unit", name="route-unit", parent=runner.id)
        producer = fixture_member("producer", name="route-producer")
        last = fixture_member("producer", name="route-last")
        keeper = fixture_member("producer", name="route-keeper")
        _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, last.id)
        members, exited = staff.snapshot(), staff.Exited("2026-12-17T00:00:00+00:00", "fixture", "an exit request")

        def without(*gone: staff.StaffRow) -> staff.StaffSnapshot:
            ids = {row.id for row in gone}
            return replace(members, rows=tuple(
                replace(row, exited=exited) if row.id in ids else row for row in members.rows))

        cases = (
            ("the unit", unit, producer, members, (unit, producer, last)),
            ("the producer", producer, producer, members, (producer, last)),
            ("the duty holder", last, producer, members, (last,)),
            ("the duty holder is the producer", unit, last, members, (unit, last)),
            ("a retired unit", unit, producer, without(unit), (producer, last)),
            ("a retired unit and showrunner", unit, None, without(unit, runner), (last,)),
            ("a retired unit and producer", unit, producer, without(unit, producer), (last,)),
            ("no duty holder", unit, producer, without(unit, producer, last), (keeper,)),
        )
        for name, asked, mapped, record, expected in cases:
            rows = {runner.id.lower(): mapped.id.lower()} if mapped is not None else {}
            with (self.subTest(name=name),
                  patch.object(producer_map, "read_rows", return_value=producer_map.ProducerMapSnapshot(rows))):
                self.assertEqual([row.name for row in the_list.question_route(asked.id, record, keeper.id)],
                                 [row.name for row in expected])
        rows = producer_map.ProducerMapSnapshot({runner.id.lower(): producer.id.lower()})
        with patch.object(producer_map, "read_rows", return_value=rows):
            for name, record_owner, expected in (("another record owner", keeper, (unit, keeper, last)),
                                                 ("the asked agent owns the record", unit, (unit, producer, last))):
                with self.subTest(name=name):
                    self.assertEqual([row.name for row in the_list.question_route(unit.id, members, keeper.id, record_owner.id)],
                                     [row.name for row in expected])

    def test_reply_and_resend_agree_for_a_stored_question(self) -> None:
        case, _, row = self.filed_studio_team_question()
        saved = self.staged_legacy_question(replace(
            case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
            page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED))
        review_actions.ensure_submission_list_item(saved.address)
        before = saved.path.read_bytes()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        with patch.object(change_page, "send_to_staff") as sent:
            with self.assertRaisesRegex(Exception, "not waiting for a reply"):
                _ = change_page.resend_submission_reply(saved.key)
            with self.assertRaisesRegex(Exception, "no longer accepts this reply"):
                _ = review_submissions.answer(saved.key, "Use the wide one.", saved.owner)
            sent.assert_not_called()
        self.assertEqual(saved.path.read_bytes(), before)

    def test_late_screenshot_uses_the_original_submission(self) -> None:
        case, _, row = self.filed_studio_team_question()
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        history = self.staged_legacy_question(replace(
            case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
            page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED))
        stored = self.staged_legacy_question(replace(
            case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
            page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED))
        record = update_registration.read_question_record(saved.path)
        review_actions.ensure_submission_list_item(saved.address)
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        moved = answer_sources.moved_question(record, item, ListDestination(row.keeper, item.number),
                                             staff.snapshot(), was_open=True)
        the_list.save_moved_history(row.keeper, item.id, moved)
        review_actions.ensure_submission_list_item(history.address)
        linked, = [entry for entry in the_list.records(row.keeper) if entry.id not in (row.item.id, item.id)]
        proof = put_old_proof_in_note(saved).proof
        original = saved.path.read_bytes()
        list_settings.write_routes(list_records.folder(row.keeper), {Family.QUESTIONS: Route.MOVED})
        run = reply_proofs.ProofMoveRun(dry_run=False, configured_vaults=lambda: ())
        self.assertEqual(update_registration.move_reply_proof(saved.path, run=run), 0)
        self.assertEqual(reply_proofs.read(saved.details.proof_identity(saved.id)).reply, proof)
        scoped = new_item_dialog.read_submission_key(saved.key)
        for expected in (review_submissions.ScreenshotAttachment.ATTACHED,
                         review_submissions.ScreenshotAttachment.ALREADY_ATTACHED):
            self.assertIs(review_submissions.attach_submission_screenshot(scoped, base64.b64decode(PNG)), expected)
        current = update_registration.read_question_record(list_records.item_store(row.keeper).path(item.id))
        self.assertIn(review_submissions.PAGE_SCREENSHOT, update_registration.review_submission(current).images)
        self.assertEqual(saved.path.read_bytes(), original)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for old in (history, stored):
                before = old.path.read_bytes()
                target = new_item_dialog.read_submission_key(old.key)
                for expected in (review_submissions.ScreenshotAttachment.ATTACHED,
                                 review_submissions.ScreenshotAttachment.ALREADY_ATTACHED):
                    self.assertIs(review_submissions.attach_submission_screenshot(target, base64.b64decode(PNG)), expected)
                self.assertEqual(old.path.read_bytes(), before)
            self.assertEqual(sent.call_count, 2)
            review_submissions.recover_stored_question_messages(case.root, stopping=lambda: False)
            review_submissions.recover_stored_question_messages(case.root, stopping=lambda: False)
            self.assertEqual(sent.call_count, 4)
        messages = the_list.feedback_requests(list_records.load(row.keeper, linked.id))
        self.assertIn(history.words, messages[history.request_id].words)
        picture = messages["screenshot/" + history.request_id].words.splitlines()[-1]
        self.assertEqual(Path(picture).read_bytes(), base64.b64decode(PNG))
        questions = [entry.conversation for entry in the_list.records(row.keeper) if entry.conversation is not None]
        self.assertEqual(sum(picture in message.words for question in questions for message in question.messages), 1)
