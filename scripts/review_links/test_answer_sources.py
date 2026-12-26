"""Test the read-only inventory with native record fixtures."""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Collection, Generator, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Event, current_thread
from typing import override
from unittest.mock import patch
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from scripts.production import list_destination
from scripts.production import list_records, list_settings, new_records
from scripts.console_text import check as console_text
from scripts.console_text.test_support import accepting_console_text, settled_as_given
from scripts.lib import atomic_file
from scripts.lib.file_lock import exclusive
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import (
    change_review, change_routing, delivery_state, investigation, list_exchange, record_store,
    staff, the_list, tidy_wrapped, unrouted_alert, update_registration,
)
from scripts.production.issues import Issue
from scripts.agents.remote import local_machine
from scripts.production.production_doc import Production
from scripts.notify import push_reference, review
from scripts.review_links import list_question_delivery, prove_list_conversation
from scripts.review_links import (
    answer_sources, change_browser, change_page, image_store, images, list_draft, list_page, new_item_dialog,
    question_path, question_record, reply_proofs,
    page_frame, review_actions, review_items, review_later, review_page, review_submissions, staff_names,
)
from scripts.review_links.review_events import ReviewLog, decode, encode, rows


def member(number: int, kind: staff.Kind, name: str) -> staff.StaffRow:
    identity = staff.StaffId(f"00000000-0000-4000-8000-{number:012x}")
    return staff.StaffRow(identity, kind, name, staff.StaffRoot(), current_session=identity)


ASKER = member(1, "showrunner", "question-asker")
OWNER = member(2, "producer", "question-owner")
KEEPER = member(3, "producer", "morty")
MEMBERS = staff.StaffSnapshot((ASKER, OWNER, KEEPER))
START = datetime(2026, 11, 24, 13, tzinfo=UTC)
FILED = START.strftime("%Y-%m-%dT%H:%M")
FIRST_REPLY = START + timedelta(hours=1)
READ = FIRST_REPLY + timedelta(hours=1)
SECOND_ASK = READ + timedelta(hours=1)
SECOND_REPLY = SECOND_ASK + timedelta(hours=1)


def origin(request: str) -> new_item_dialog.ReviewSubmission:
    return new_item_dialog.ReviewSubmission(request, "1" * 64, new_item_dialog.NoEvidence(), ())


def answered_question(identity: str, asked: datetime, answered: datetime) -> question_record.Question:
    return question_record.Question(identity, asked.isoformat(), f"Question {identity}?",
                                    question_record.Answer(f"Answer {identity}.", answered.isoformat()), OWNER.id)


class AnswerSourceTests(unittest.TestCase):
    root: Path = Path()
    state: Path = Path()
    review: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.review = self.root / "review"
        config = self.root / "config"
        config.mkdir()
        for name in ("production", "review_links", "the_list", "statusline"):
            _ = write_config_fixture(config / f"{name}.conf")
        (config / "producer_map.conf").touch()
        _ = (config / "change_review.conf").write_text(f"lists_directory={self.root / 'changes'}\n")
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={KEEPER.id}\n")
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [row.to_json() for row in MEMBERS.rows]}),
                                  encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.state),
            "REVIEW_LINKS_ROOT": str(self.review), "USER_ZONE": "UTC", "CONF_DIR": str(config),
            "STAFF_FILE": str(staff_file)}))

    def native(self, name: str, fields: update_registration.OutstandingItem, *,
               asker: staff.StaffId = ASKER.id, status: str = "open") -> str:
        path = record_store.default_question_folder(OWNER.id) / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        registration = {**fields, "asked_by": asker}
        _ = path.write_text("\n".join((
            "---", "record_type: question", "tags: [question]", f"status: {status}",
            f"production_id: {OWNER.id}", f"asked_by: {asker}",
            "registration: " + json.dumps(registration), "---", "", "# Fixture", "",
        )), encoding="utf-8")
        return f"question/{OWNER.id}/{path.name}"

    def picture(self, identity: str, **link: str) -> None:
        folder = images.images_root(self.review) / identity
        folder.mkdir(parents=True)
        questions = (answered_question("Q1", START, FIRST_REPLY), answered_question("Q2", SECOND_ASK, SECOND_REPLY),
                     question_record.Question("Q3", SECOND_ASK.isoformat(), "Pending picture question."))
        record: image_store.ImageRecord = {
            "id": identity, "owner": OWNER.id, "registered_at": START.isoformat(), "title": "Fixture picture",
            "subject": "", "look_for": [], "file": "fixture.png",
            "questions": [question_record.stored(question) for question in questions],
        }
        if "list_item" in link:
            record["list_item"] = link["list_item"]
        if "list_keeper" in link:
            record["list_keeper"] = link["list_keeper"]
        image_store.write_record(folder, record)
        attempts = image_store.new_answers(record)
        attempts["attempts"]["sent"] = {"message": "Picture feedback", "answered": ["Q1"],
                                          "recipients": [OWNER.id], "confirmed": [OWNER.id]}
        attempts["attempts"]["pending"] = {"message": "More feedback", "answered": ["Q2"],
                                              "recipients": [OWNER.id], "confirmed": []}
        image_store.write_answers(folder.parent, attempts)

    def test_a_list_item_keeps_both_directions_and_excludes_go_and_approval(self) -> None:
        native = self.native("staff", {"since": FILED, "text": "Select a plan", "question": "Which plan?"})
        questions = (answered_question("Q1", START, FIRST_REPLY), answered_question("Q2", SECOND_ASK, SECOND_REPLY),
                     question_record.Question("Q3", SECOND_ASK.isoformat(), "Pending List question."))
        added = list_records.FieldChange("Added", {"title": "Review the plan", "owner": OWNER.id, "producer": KEEPER.id,
                                              "state": list_records.ItemState.WORKING, "eta": list_records.EtaStatus.NOT_ASKED,
                                              "next_step": "", "latest_status": ""})
        log = (list_records.ItemChange(START, added, "nate"),
               list_records.ItemChange(FIRST_REPLY, list_records.QuestionAnswered("Q1"), OWNER.name),
               list_records.ItemChange(READ, list_records.MarkedRead(), list_records.PAGE_SOURCE),
               list_records.ItemChange(SECOND_REPLY, list_records.QuestionAnswered("Q2"), KEEPER.name))
        asks = (list_records.Ask("A1", list_records.AskKind.GO, "Give the go.", "Ready.", OWNER.id, False, START),
                list_records.Ask("A2", list_records.AskKind.APPROVAL, "Approve it.", "Ready.", OWNER.id, False, START))
        item = list_records.ListItem(
            number=7, title="Review the plan", owner=OWNER.id, producer=KEEPER.id, unit="",
            state=list_records.ItemState.WORKING, next_check=list_records.NoTimestamp.UNSET, eta=list_records.EtaStatus.NOT_ASKED,
            unread_since=SECOND_REPLY, parked_until=list_records.NoTimestamp.UNSET, blocked_by=(), related_to=(),
            requested_by=list_records.RequestedBy.NATE, opened=START, updated=SECOND_REPLY,
            closed=list_records.NoTimestamp.UNSET, closing_words="", next_step="", latest_status="", evidence="",
            done_when="", log=log, reviews=(native,), questions=questions, asks=asks,
        )
        the_list.create_records(KEEPER.id, (item,))
        self.assertEqual(list_records.load(KEEPER.id, "L7").questions, questions)
        result = answer_sources.read_exchanges(self.review, members=MEMBERS)
        inline_read, inline_unread, inbound = result.exchanges
        destination = list_destination.ListDestination(KEEPER.id, 7)
        self.assertEqual(inbound, answer_sources.Exchange(answer_sources.Source.STAFF_QUESTION, native, "initial",
            answer_sources.Direction.QUESTION_TO_NATE, "Which plan?", START, ASKER.id, answer_sources.Nate.USER,
            answer_sources.QuestionWithoutAnswer.OPEN, (destination,),
            binding=list_exchange.ExchangeBinding(list_exchange.QuestionRecord("initial"), list_exchange.ReplyWithoutEvent.NO_ANSWER),
            question_route=answer_sources.ResolvedQuestionDestination(destination, list_records.NoQuestionItem.ORDINARY)))
        self.assertEqual(inline_read, answer_sources.Exchange(answer_sources.Source.LIST, f"list/{KEEPER.id}/L7", "Q1",
            answer_sources.Direction.ANSWER_TO_NATE, "Question Q1?", START, answer_sources.Nate.USER, OWNER.id,
            answer_sources.ExchangeAnswer("Answer Q1.", FIRST_REPLY, answer_sources.AnswerRead.READ), (destination,),
            binding=list_exchange.ExchangeBinding(list_exchange.QuestionRecord("Q1"), list_exchange.ReplyWithoutEvent.NATIVE_RECORD)))
        self.assertEqual((inline_unread.exchange_id, inline_unread.answerer, inline_unread.answer), ("Q2", KEEPER.id,
                         answer_sources.ExchangeAnswer("Answer Q2.", SECOND_REPLY, answer_sources.AnswerRead.UNREAD)))

    def test_staff_followups_share_the_source_key_and_keep_their_read_state(self) -> None:
        log = (ReviewLog(SECOND_ASK, "nate", "question: How long?"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Ten minutes."))
        key = self.native("legacy", {
            "since": FILED, "text": "Choose a route", "question": "Which route?",
            "followups": [{"followup": "Which side?", "reply": "The north side."},
                          {"followup": "How long?", "reply": "Ten minutes.", "question_id": "Q1"}],
            "reply_log_positions": {"1": 1}, "review_log": encode(log),
        })
        exchanges = answer_sources.read_exchanges(self.review, members=MEMBERS).exchanges
        first, second, original = exchanges
        self.assertEqual([exchange.source_key for exchange in exchanges], [key] * 3)
        self.assertEqual((first.exchange_id, first.asked_at, first.answer),
                         ("followup:1", answer_sources.TimeNotRecorded.ABSENT,
                          answer_sources.ExchangeAnswer("The north side.", answer_sources.TimeNotRecorded.ABSENT,
                                                        answer_sources.AnswerRead.UNKNOWN)))
        self.assertEqual((second.direction, second.asked_at, second.answer),
                         (answer_sources.Direction.ANSWER_TO_NATE, SECOND_ASK,
                          answer_sources.ExchangeAnswer("Ten minutes.", SECOND_REPLY, answer_sources.AnswerRead.UNREAD)))
        self.assertEqual(original.direction, answer_sources.Direction.QUESTION_TO_NATE)

    def test_question_filing_keeps_the_review_source(self) -> None:
        list_settings.write_model(list_records.folder(KEEPER.id), list_settings.Model.NEW)
        for number, source in enumerate((list_records.PAGE_SOURCE, "nate via New item"), 1):
            with self.subTest(source=source):
                submission = origin(f"r6-{str(number) * 32}-question-{OWNER.id}")
                if source != list_records.PAGE_SOURCE:
                    folder = review_submissions.image_folder(submission).parent
                    folder.mkdir(parents=True)
                    _ = (folder / "list-filing.json").write_text(json.dumps({
                        "keeper": KEEPER.id, "owner": OWNER.id, "producer": OWNER.id, "unit": "", "source": source,
                    }))
                path = the_list.allocate_question(OWNER.id, MEMBERS)
                record = update_registration.QuestionRecord(path, OWNER.id, OWNER.id, {
                    "since": FILED, "text": "Choose a plan", "question": "Which plan?", "review_id": f"Q{number}",
                    "asked_by": OWNER.id, "review_submission": new_item_dialog.stored_submission(submission),
                    "followup": {"text": "Which plan?", "sent": FILED},
                }, "open")
                answer_sources.create_question(record, MEMBERS)
                item = list_records.load_question_item(path)
                self.assertEqual([entry.source for entry in item.log if isinstance(entry.what, list_records.FieldChange)],
                                 [source, list_records.PAGE_SOURCE])

    def test_sent_question_keeps_all_replies_even_while_a_followup_waits(self) -> None:
        log = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The first answer."),
               ReviewLog(READ, "nate", "Marked read"),
               ReviewLog(SECOND_ASK, "nate", "question: Then what?"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The second answer."))
        _ = self.native("sent", {"since": FILED, "text": "Ask for steps", "question": "What first?", "review_id": "Q3",
            "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followup": {"text": "What next?", "sent": "2026-11-24T19:00"},
            "followups": [{"followup": "What first?", "reply": "The first answer."},
                          {"followup": "Then what?", "reply": "The second answer."}],
            "reply_log_positions": {"0": 0, "1": 3}, "review_log": encode(log),
        }, asker=OWNER.id)
        first, second, pending = answer_sources.read_exchanges(self.review, members=MEMBERS).exchanges
        self.assertEqual(first.source_key, "submission/question/request-1234567890")
        self.assertEqual(second.source_key, first.source_key)
        self.assertEqual((first.asked_at, first.answer), (START,
                         answer_sources.ExchangeAnswer("The first answer.", FIRST_REPLY, answer_sources.AnswerRead.READ)))
        self.assertEqual((second.asked_at, second.answer), (SECOND_ASK,
                         answer_sources.ExchangeAnswer("The second answer.", SECOND_REPLY, answer_sources.AnswerRead.UNREAD)))
        self.assertEqual((pending.source_key, pending.question, pending.answer),
                         (first.source_key, "What next?", list_exchange.QuestionWithoutAnswer.OPEN))

    def test_scoped_proposal_reply_requires_an_explicit_question(self) -> None:
        log = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The verdict was applied."),
               ReviewLog(SECOND_ASK, "nate", "question: What changed?"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The filter moved."))
        issue = Issue(self.review / "proposal.md", {
            "review_submission": [json.dumps(new_item_dialog.stored_submission(origin("request-9876543210")))],
            "review_log": [json.dumps(row) for row in rows(log)],
        })
        proposal = review_items.ReviewItem("proposal/fixture", "owner/P1", review_items.ReviewType.PROPOSAL,
            OWNER.id, OWNER.id, "Move the filter", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(START, SECOND_REPLY), log, (), review_items.ProposalSource(issue))
        with patch.object(review_items, "read", return_value=[proposal]):
            reply, = answer_sources.read_exchanges(self.review, members=MEMBERS).exchanges
        self.assertEqual((reply.source, reply.question, reply.asked_at, reply.answer),
                         (answer_sources.Source.SCOPED_REPLY, "What changed?", SECOND_ASK,
                          answer_sources.ExchangeAnswer("The filter moved.", SECOND_REPLY, answer_sources.AnswerRead.UNREAD)))

    def migrate(self, *, apply: bool) -> tuple[int, str]:
        out = io.StringIO()
        args = ["answer_sources", "migrate", *(["--apply"] if apply else [])]
        with patch.object(sys, "argv", args), redirect_stdout(out):
            result = answer_sources.main()
        return result, out.getvalue()

    def test_migration_apply_refuses_an_invalid_row_after_planning(self) -> None:
        key = self.native("unreadable-list", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        item = the_list.add(KEEPER.id, "Existing item", owner=OWNER.id, source="nate", changes={})
        item = the_list.link(KEEPER.id, item.id, (key,), source="nate")
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        folder = list_records.folder(KEEPER.id)
        row = folder / f"{item.id}.md"
        before = row.read_bytes()
        counter = (folder / ".next-number").read_bytes()
        _ = row.write_bytes(b"Invalid List row.\n")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(answer_sources.migrate(inventory, MEMBERS, apply=True), 1)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn(item.id, errors.getvalue())
        self.assertEqual(row.read_bytes(), b"Invalid List row.\n")
        self.assertEqual((folder / ".next-number").read_bytes(), counter)
        self.assertEqual(list(folder.glob("L*.md")), [row])
        self.assertIs(the_list.exchange_reservation(key), the_list.NextNumber.AVAILABLE)
        self.assertFalse(the_list.exchange_filing_started(key))
        _ = row.write_bytes(before)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(answer_sources.migrate(inventory, MEMBERS, apply=True), 0)
        saved, = the_list.records(KEEPER.id)
        filed, = saved.filed_exchanges
        self.assertEqual((saved.id, filed.source_key), (item.id, key))
        self.assertEqual((folder / ".next-number").read_bytes(), counter)

    def test_migration_refreshes_changed_review_links_under_the_filing_lock(self) -> None:
        with (patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given),
              patch.object(the_list, "file_exchanges", side_effect=OSError("The List save stopped."))):
            report = investigation.write_record(OWNER.id, "Choose a route", "Which route?", waiting_why="Check the route.")
            report = investigation.answer(OWNER.id, report.id, "Use the north route.")
        key = review_items.investigation_record_key(report)
        first = the_list.add(KEEPER.id, "First destination", owner=OWNER.id, source="nate", changes={})
        second = the_list.add(KEEPER.id, "Second destination", owner=OWNER.id, source="nate", changes={})
        first = the_list.link(KEEPER.id, first.id, (key,), source="nate")
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        planned, = inventory.exchanges
        self.assertEqual(planned.list_links, (list_destination.ListDestination(KEEPER.id, first.number),))
        first = the_list.unlink(KEEPER.id, first.id, (key,), source="nate")
        second = the_list.link(KEEPER.id, second.id, (key,), source="nate")
        counter = list_records.folder(KEEPER.id) / ".next-number"
        before = counter.read_bytes()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(answer_sources.migrate(inventory, MEMBERS, apply=True), 0)
        self.assertEqual(list_records.load(KEEPER.id, first.id), first)
        saved = list_records.load(KEEPER.id, second.id)
        filed, = saved.filed_exchanges
        self.assertEqual(filed.source_key, key)
        self.assertEqual(the_list.exchange_reservation(key), the_list.ExchangeDestination(
            list_destination.ListDestination(KEEPER.id, second.number), False))
        self.assertEqual(counter.read_bytes(), before)

    def test_migrate_creates_one_row_and_keeps_every_followup(self) -> None:
        key = self.native("open", {"since": FILED, "text": "Pick a route", "question": "Which route?",
            "followups": [{"followup": "How long?", "reply": "Ten minutes."},
                          {"followup": "What next?", "reply": "Wait here."}],
        })
        _ = self.native("closed", {"since": FILED, "text": "No longer needed", "question": "Still needed?"},
                        status="closed")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        result, dry = self.migrate(apply=False)
        self.assertEqual(result, 0)
        self.assertIn("staff-question: sources=1 exchanges=3 linked=0 new-rows=1 unchanged=0", dry)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
        result, applied = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"{key} -> {KEEPER.id}/L1", applied)
        item, = the_list.records(KEEPER.id)
        self.assertEqual(item.owner, ASKER.id)
        self.assertIs(type(item.filed_exchanges[0]), list_exchange.FiledExchange)
        self.assertEqual({exchange.source_key for exchange in item.filed_exchanges}, {key})
        self.assertEqual({exchange.exchange_id for exchange in item.filed_exchanges},
                         {"initial", "followup:1", "followup:2"})
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        result, repeated = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn("staff-question: sources=0 exchanges=0 linked=0 new-rows=0 unchanged=1", repeated)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def move_open(self, *, apply: bool) -> tuple[int, str]:
        out = io.StringIO()
        args = ["answer_sources", "move-open", *(["--apply"] if apply else [])]
        with patch.object(sys, "argv", args), redirect_stdout(out):
            result = answer_sources.main()
        return result, out.getvalue()

    def files(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def review_card(self, key: str) -> review_items.ReviewItem:
        return next(card for card in review_items.read(self.review, members=MEMBERS) if card.key == key)

    def test_closed_question_files_with_its_answered_followup(self) -> None:
        key = self.native("closed-followup", {"since": FILED, "text": "Change the CI", "question": "Which runner?",
            "followups": [{"followup": "What is the delta?", "reply": "Two minutes."}]}, status="closed")
        result, applied = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"{key} -> {KEEPER.id}/L1", applied)
        item = list_records.load(KEEPER.id, "L1")
        self.assertEqual({exchange.exchange_id for exchange in item.filed_exchanges}, {"initial", "followup:1"})
        self.assertEqual(item.title, review_submissions.submission_title("Which runner?"))
        self.assertIs(item.state, list_records.ItemState.CLOSED)

    def test_move_open_files_an_open_staff_question_once(self) -> None:
        key = self.native("open", {"since": FILED, "text": "Pick a route", "question": "Which route?"})
        _ = self.native("closed", {"since": FILED, "text": "No longer needed", "question": "Still needed?"},
                        status="closed")
        self.assertFalse(review_items.on_list(self.review_card(key)))
        before = self.files()
        self.assertEqual(self.move_open(apply=False), (0, f"questions to move: 1\n  {key} Pick a route\n"))
        self.assertEqual(self.files(), before)
        result, applied = self.move_open(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {key} Pick a route -> {KEEPER.id}/L1", applied)
        item, = the_list.records(KEEPER.id)
        self.assertEqual([exchange.exchange_id for exchange in item.filed_exchanges], ["initial"])
        self.assertEqual((item.state, item.marks),
                         (list_records.ItemState.NEW, {list_records.ItemMark.NEEDS_ME}))
        self.assertTrue(review_items.on_list(self.review_card(key)))
        before = self.files()
        self.assertEqual(self.move_open(apply=True), (0, "questions to move: 0\n"))
        self.assertEqual(self.files(), before)

    def test_move_open_adds_the_original_question_to_a_partly_filed_item(self) -> None:
        key = self.native("partial", {"since": FILED, "text": "Change the CI", "question": "Which runner?",
            "followups": [{"followup": "What is the delta?", "reply": "Two minutes."}]}, status="closed")

        def answered_only(exchanges: Iterable[answer_sources.Exchange],
                          previously_filed: bool) -> tuple[answer_sources.Exchange, ...]:
            return tuple(exchange for exchange in exchanges
                         if previously_filed or exchange.answer is not answer_sources.QuestionWithoutAnswer.CLOSED)

        with patch.object(answer_sources, "_filing_group", answered_only):
            self.assertEqual(self.migrate(apply=True)[0], 0)
        partial = list_records.load(KEEPER.id, "L1")
        self.assertEqual([exchange.exchange_id for exchange in partial.filed_exchanges], ["followup:1"])
        self.assertEqual(self.move_open(apply=False), (0, f"questions to move: 1\n  {key} Change the CI\n"))
        result, applied = self.move_open(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {key} Change the CI -> {KEEPER.id}/{partial.id}", applied)
        repaired = list_records.load(KEEPER.id, partial.id)
        self.assertEqual({exchange.exchange_id for exchange in repaired.filed_exchanges}, {"initial", "followup:1"})
        self.assertTrue(review_items.on_list(self.review_card(key)))
        before = self.files()
        self.assertEqual(self.move_open(apply=True), (0, "questions to move: 0\n"))
        self.assertEqual(self.files(), before)

    def test_move_open_files_an_unanswered_sent_question_that_has_a_receipt(self) -> None:
        request = f"r6-{'7' * 32}-question-{OWNER.id}"
        submission = origin(request)
        card = self.native("sent-open", {"since": FILED, "text": "Why is style idle?", "question": "Why is style idle?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(submission),
            "followup": {"text": "Why is style idle?", "sent": FILED}})
        path = record_store.default_question_folder(OWNER.id) / "sent-open.md"
        receipt = review_submissions.NativeSubmissionDestination("Q1", new_item_dialog.SubmissionKind.QUESTION,
            OWNER.id, request, submission.request_digest, path, path, OWNER.id)
        review_submissions._write_location(  # pyright: ignore[reportPrivateUsage]
            review_submissions.image_folder(submission).parent / "receipt.json", receipt)
        self.assertFalse(review_items.on_list(self.review_card(card)))
        before = self.files()
        self.assertEqual(self.move_open(apply=False), (0, "questions to move: 1\n  Q1 Why is style idle?\n"))
        self.assertEqual(self.files(), before)
        result, applied = self.move_open(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  Q1 Why is style idle? -> {KEEPER.id}/L1", applied)
        item = list_records.load(KEEPER.id, "L1")
        self.assertEqual(item.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}"))
        self.assertIs(item.state, list_records.ItemState.WORKING)
        self.assertIs(list_page.list_chip(item.state, parked=False, question=True), list_page.ListChip.ANSWERING)
        self.assertTrue(review_items.on_list(self.review_card(card)))
        before = self.files()
        self.assertEqual(self.move_open(apply=True), (0, "questions to move: 0\n"))
        self.assertEqual(self.files(), before)

    def test_closed_staff_question_with_an_open_followup_stays_working(self) -> None:
        key = "question/staff/closed-with-followup.md"
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which runner?", START, ASKER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.CLOSED)
        followup = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "What is the delta?", FIRST_REPLY, list_exchange.Nate.USER,
            ASKER.id, list_exchange.QuestionWithoutAnswer.OPEN)
        answered = replace(followup, answer=list_exchange.ExchangeAnswer("Two minutes.", READ, list_exchange.AnswerRead.READ))
        cases = (((prompt, followup), the_list.QuestionFiling.LIVE, list_records.ItemState.WORKING),
                 ((prompt, answered), the_list.QuestionFiling.LIVE, list_records.ItemState.CLOSED),
                 ((prompt, followup), the_list.QuestionFiling.HISTORY, list_records.ItemState.CLOSED))
        for exchanges, filing, state in cases:
            with self.subTest(answer=type(exchanges[1].answer).__name__, filing=filing):
                self.assertIs(the_list.question_filing_state(exchanges, filing, model=list_settings.Model.OLD), state)

    def cut_native_question(self, name: str, *, waiting: bool = False, answered: bool = False
                            ) -> update_registration.QuestionRecord:
        fields: update_registration.OutstandingItem = {"since": FILED, "text": name, "question": "Which runner?"}
        events: list[ReviewLog] = []
        if answered:
            events.append(ReviewLog(FIRST_REPLY, "nate", "answer: Use the local runner."))
        if waiting:
            fields["followup"] = {"text": "How long?", "sent": SECOND_ASK.strftime("%Y-%m-%dT%H:%M"),
                                  "recipient": OWNER.id}
            events.append(ReviewLog(SECOND_ASK, "nate", "question: How long?"))
        fields["review_log"] = encode(tuple(events))
        key = self.native(name, fields)
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
        return update_registration.read_question_record(path)

    def test_moved_question_uses_the_open_time_when_since_has_no_zone(self) -> None:
        record = self.cut_native_question("old-zone", answered=True)
        item = the_list.add(KEEPER.id, "Choose a runner", owner=OWNER.id, source="nate", changes={})
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        with patch.dict(os.environ, {"USER_ZONE": "Asia/Taipei"}):
            moved = answer_sources.moved_question(record, replace(item, opened=START), destination, MEMBERS, was_open=False)
        exchange, = moved.exchanges
        self.assertEqual(exchange.asked_at, START)
        self.assertIsInstance(exchange.answer, list_exchange.ExchangeAnswer)
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual((exchange.answer.text, exchange.answer.time), ("Use the local runner.", FIRST_REPLY))

        wrong = replace(exchange, asked_at=START.replace(tzinfo=ZoneInfo("Asia/Taipei")))
        held = replace(item, filed_exchanges=(wrong,))
        for log, previous, expected in ((record.item.get("review_log", ""), held, wrong.asked_at),
                                        ("", held, wrong.asked_at), ("", item, list_exchange.TimeNotRecorded.ABSENT)):
            record.item["review_log"] = log
            result = answer_sources.moved_question(record, previous, destination, MEMBERS, was_open=False)
            self.assertEqual(result.exchanges[0].asked_at, expected)

    def test_move_keeps_a_closed_submission_without_a_reply(self) -> None:
        request = origin("request-1234567890")
        key = self.native("unanswered", {
            "since": FILED, "text": "Choose a runner", "question": "Which runner should we use?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(request),
            "review_log": encode((ReviewLog(FIRST_REPLY, "nate", "feedback sent: Cancel this request."),)),
        }, status="closed")
        record = update_registration.read_question_record(record_store.default_question_folder(OWNER.id) / Path(key).name)
        item = replace(the_list.add(KEEPER.id, "Choose a runner", owner=OWNER.id, source="nate", changes={}), opened=START)
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        moved = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=False)
        exchange, feedback = moved.exchanges
        self.assertEqual((feedback.question, feedback.asked_at), ("Cancel this request.", FIRST_REPLY))
        self.assertEqual(exchange.source_key, "submission/question/" + request.request_id)
        self.assertEqual(exchange.question, "Which runner should we use?")
        self.assertEqual((exchange.asker, exchange.asked_at), (list_exchange.Nate.USER, START))
        self.assertIs(exchange.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
        self.assertIsNone(moved.registration)

        record.item["followups"] = [{"followup": "Which host?", "reply": "The local host."}]
        record.item["followup"] = {"text": "How long?", "sent": FILED}
        result = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=False)
        first, pair, pending, again = result.exchanges
        self.assertEqual(feedback, again)
        self.assertEqual(first.question, exchange.question)
        self.assertEqual(pair.answerer, list_exchange.UNRECORDED_ANSWERER)
        self.assertEqual((pending.question, pending.answer), ("How long?", list_exchange.QuestionWithoutAnswer.CLOSED))

        record.item["followups"] = [{"followup": exchange.question, "reply": "Yes."},
                                     {"followup": "Which host?", "reply": "Yes."}]
        record.item["reply_log_positions"] = {"1": 2}
        record.item["review_log"] = encode((ReviewLog(FIRST_REPLY, "nate", "question: How long?"),
                                            ReviewLog(SECOND_ASK, "nate", "question: Which host?"),
                                            ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Yes.")))
        result = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=False)
        first, second, pending, earlier = result.exchanges
        self.assertEqual((first.answerer, second.answerer), (list_exchange.UNRECORDED_ANSWERER, OWNER.id))
        self.assertEqual((pending.asked_at, earlier.asked_at), (list_exchange.TimeNotRecorded.ABSENT, FIRST_REPLY))
        record.item["review_log"] = encode((ReviewLog(FIRST_REPLY, "nate", "question: " + exchange.question),
                                            ReviewLog(SECOND_ASK, "nate", "question: Which host?"),
                                            ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Yes.")))
        result = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=False)
        self.assertEqual([entry.asked_at for entry in result.exchanges[:2]], [START, FIRST_REPLY])
        record.item["review_log"] = encode((ReviewLog(SECOND_ASK, "nate", "question: Which host?"),
                                            ReviewLog(READ, "nate", "read"), ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Yes.")))
        with self.assertRaisesRegex(list_records.ListError, record.path.name):
            _ = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=False)

    def test_an_answer_in_a_submission_is_a_message_of_nate(self) -> None:
        request = origin("request-1234567890")
        key = self.native("submission-answer", {
            "since": FILED, "text": "Choose a runner", "question": "Which runner should we use?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(request),
            "followups": [{"followup": "Which runner should we use?", "reply": "The local one. Do you want it now?"}],
            "reply_log_positions": {"0": 0},
            "review_log": encode((ReviewLog(FIRST_REPLY, ASKER.id, "Answer: The local one. Do you want it now?"),
                                  ReviewLog(SECOND_ASK, "nate", "answer: Do it."))),
        }, status="closed")
        record = update_registration.read_question_record(record_store.default_question_folder(OWNER.id) / Path(key).name)
        item = replace(the_list.add(KEEPER.id, "Choose a runner", owner=OWNER.id, source="nate", changes={}), opened=START)
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        moved = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=False)
        self.assertEqual([(row.asker, row.question, row.asked_at, row.answerer) for row in moved.exchanges], [
            (list_exchange.Nate.USER, "Which runner should we use?", START, ASKER.id),
            (list_exchange.Nate.USER, "Do it.", SECOND_ASK, OWNER.id)])
        self.assertEqual(moved.exchanges[1].exchange_id, "log:1")
        self.assertIs(moved.exchanges[1].answer, list_exchange.QuestionWithoutAnswer.CLOSED)
        history = answer_sources.source_messages(record, MEMBERS, (), item.opened)
        self.assertEqual((history.prompts, history.replies, history.answers), (2, 1, 0))

    def test_a_question_time_with_no_zone_gets_its_zone_by_the_four_steps(self) -> None:
        """List items 2711 and 2569: a program wrote the first event in UTC, or the item kept a wrong zone."""
        local = "2026-12-11T19:23"
        east, wrong = timezone(timedelta(hours=8)), timezone(timedelta(hours=7))
        moment = datetime.fromisoformat(local)
        opened = datetime(2026, 12, 11, 11, 23, 38, tzinfo=UTC)
        late = opened + timedelta(hours=5, minutes=30)
        item = the_list.add(KEEPER.id, "Choose a runner", owner=OWNER.id, source="nate", changes={})
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        cases = (
            ("the open time wins over an event in UTC", UTC, opened, None, moment.replace(tzinfo=east)),
            ("the open time wins over the time on the item", None, opened, wrong, moment.replace(tzinfo=east)),
            ("the zone of the first event", wrong, late, None, moment.replace(tzinfo=wrong)),
            ("the time on the item", UTC, late, wrong, moment.replace(tzinfo=wrong)),
            ("not recorded", UTC, late, None, list_exchange.TimeNotRecorded.ABSENT),
        )
        for number, (name, log_zone, item_opened, held, expected) in enumerate(cases):
            with self.subTest(name):
                answered = datetime(2026, 12, 12, 3, tzinfo=log_zone or UTC)
                log = (ReviewLog(answered, "nate", "answer: The local one"),) if log_zone else ()
                key = self.native(f"zone-{number}", {
                    "since": local, "text": "Which runner?", "question": "Which runner?", "review_id": f"Q{number + 1}",
                    "review_log": encode(log)}, status="closed" if log else "open")
                record = update_registration.read_question_record(
                    record_store.default_question_folder(OWNER.id) / Path(key).name)
                previous = (list_exchange.FiledExchange(
                    list_exchange.Source.STAFF_QUESTION, key, "initial", list_exchange.Direction.QUESTION_TO_NATE,
                    "Which runner?", moment.replace(tzinfo=held), ASKER.id, list_exchange.Nate.USER,
                    list_exchange.QuestionWithoutAnswer.OPEN),) if held else ()
                current = replace(item, opened=item_opened, filed_exchanges=previous)
                moved = answer_sources.moved_question(record, current, destination, MEMBERS, was_open=not log)
                self.assertEqual([str(row.asked_at) for row in moved.exchanges], [str(expected)])

    def test_a_followup_time_does_not_get_the_zone_of_the_open_time(self) -> None:
        log = (ReviewLog(datetime(2026, 12, 12, 3, tzinfo=UTC), "nate", "answer: The local one"),)
        key = self.native("zone-followup", {
            "since": "2026-12-11T19:23", "text": "Which runner?", "question": "Which runner?", "review_id": "Q1",
            "review_log": encode(log),
            "followup": {"text": "Is it free?", "sent": "2026-12-11T18:23", "recipient": OWNER.id},
        })
        record = update_registration.read_question_record(record_store.default_question_folder(OWNER.id) / Path(key).name)
        history = answer_sources.source_messages(record, MEMBERS, (), datetime(2026, 12, 11, 11, 23, 38, tzinfo=UTC))
        self.assertEqual({turn.identity: str(turn.asked_at) for turn in history.turns}, {
            "initial": "2026-12-11 19:23:00+08:00", "followup:1": str(list_exchange.TimeNotRecorded.ABSENT)})

    def test_moved_registration_preserves_slots_authors_and_closed_prompts(self) -> None:
        record = self.cut_native_question("slots")
        record.item["review_id"] = "Q39"
        answer_sources.file_saved_question(record, MEMBERS, required=True)
        item, = the_list.records(KEEPER.id)
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        record.item["followups"] = [{"followup": "Which host?", "reply": "Local.", "question_id": "first"},
                                     {"followup": "How long?", "reply": "One hour.", "replied_at": SECOND_REPLY.isoformat()}]
        record.item["review_log"] = encode((ReviewLog(START + timedelta(minutes=1), "nate", "question: Which host?", "first"),
                                            ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Local.", "answer:first"),
                                            ReviewLog(READ, "nate", "question: Cancelled?"),
                                            ReviewLog(SECOND_ASK, "nate", "question: How long?")))
        moved = answer_sources.moved_question(record, item, destination, MEMBERS, was_open=True)
        assert moved.registration is not None
        conversation = moved.registration.conversation
        self.assertIs(conversation.turn, list_exchange.ConversationTurn.NATE)
        self.assertEqual(conversation.cancelled, {list_exchange.exchange_message_id(moved.exchanges[-1])})
        link = update_registration.question_link(record)
        path = list_records.item_store(KEEPER.id).path(item.id)
        with patch.object(record_store.NumberedRecords, "write", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                the_list.save_moved_history(KEEPER.id, item.id, moved)
        self.assertFalse(link.exists(), "A reader must never see a link to an unpublished registration.")
        the_list.save_moved_history(KEEPER.id, item.id, moved)
        saved = update_registration.read_question_record(path)
        first, second = saved.item.get("followups", [])
        self.assertEqual((first.get("question_id"), second["reply"]), ("first", "One hour."))
        log = decode(saved.item.get("review_log", ""))
        positions = saved.item.get("reply_log_positions", {})
        self.assertEqual(log[positions["0"]].who, ASKER.id)
        self.assertEqual(log[positions["1"]].who, list_exchange.UNRECORDED_ANSWERER.name)
        self.assertNotIn("followup", saved.item)

    def test_moved_route_keeps_the_planned_state_of_an_unanswered_question(self) -> None:
        record = self.cut_native_question("planned-state")
        item = the_list.add(KEEPER.id, "Choose a runner", owner=OWNER.id, source="nate", changes={})
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        list_settings.write_routes(list_records.folder(KEEPER.id), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        stored = update_registration.read_question_record(record.path)
        self.assertEqual(stored.status, "closed")
        moved = answer_sources.moved_question(stored, item, destination, MEMBERS, was_open=True)
        exchange, = moved.exchanges
        self.assertIs(exchange.answer, list_exchange.QuestionWithoutAnswer.OPEN)

        stored.item["review_log"] = encode((ReviewLog(FIRST_REPLY, "nate", "answer: First."),
                                             ReviewLog(SECOND_ASK, "nate", "answer: Second.")))
        result = answer_sources.moved_question(stored, item, destination, MEMBERS, was_open=False)
        self.assertEqual([(row.exchange_id, row.answer.text) for row in result.exchanges
                          if isinstance(row.answer, list_exchange.ExchangeAnswer)],
                         [("initial:answer:0", "First."), ("initial", "Second.")])

    def test_studio_question_keeps_its_answer_box_after_a_zone_change(self) -> None:
        record = self.cut_native_question("zone-change")
        key = update_registration.staff_question_source_key(record)
        with patch.dict(os.environ, {"USER_ZONE": "Asia/Taipei"}):
            answer_sources.file_saved_question(record, MEMBERS, required=True)
        address = f"{KEEPER.id}/L1"
        _ = change_page.console_folder(self.review)
        with patch.dict(os.environ, {"USER_ZONE": "Asia/Ho_Chi_Minh"}):
            snapshot = review_page.build_snapshot(self.review)
            body = snapshot.list_inline_body(self.review, key, address)
            self.assertIn(b'<textarea', body)
            self.assertIn(b'>Answer</button>', body)
            record.item["since"] = "2026-11-24T05:00+00:00"
            update_registration.write_question_record(record)
            snapshot = review_page.build_snapshot(self.review)
            card = snapshot.list_review_at(self.review, address, key)
            self.assertIn(b'2026-11-24T05:00:00+00:00">Nov 24 12:00</time>', snapshot.render_body(card, {}))

    def test_refusal_retry_saves_one_row_beside_an_unrelated_damaged_row(self) -> None:
        item = the_list.add(KEEPER.id, "Unrelated item", owner=OWNER.id, source=list_records.PAGE_SOURCE, changes={})
        folder = list_records.folder(KEEPER.id)
        damaged = folder / f"{item.id}.md"
        words = damaged.read_text().replace('"requested_by": "nate"', '"requested_by": "invalid requester"')
        _ = damaged.write_text(words)
        with self.assertRaisesRegex(list_records.ListError, "invalid requester"):
            _ = list_records.load(KEEPER.id, item.id)
        draft = update_registration.RefusalQuestion(
            "fixture-refusal", "Archive the draft", "mv draft archive", "The command needs approval.",
            "Keep the draft.", (update_registration.RefusalAnswer("Archive it", "The draft goes to the archive."),
                                update_registration.RefusalAnswer("Keep it here", "The draft stays here.")),
            "Where should the draft go?")

        def fail_receipt(path: Path, content: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("The List receipt write failed.")
            atomic_file.write_text_atomic(path, content, new_file_mode=new_file_mode)

        with accepting_console_text(), redirect_stderr(io.StringIO()):
            with (patch.object(the_list, "write_text_atomic", side_effect=fail_receipt),
                  self.assertRaisesRegex(OSError, "The List receipt write failed")):
                _ = update_registration.file_refusal_question(ASKER, START, draft)
            saved_number = item.number + 1
            saved_path = folder / f"L{saved_number}.md"
            before_retry = saved_path.read_bytes()
            record = update_registration.file_refusal_question(ASKER, START, draft)
            again = update_registration.file_refusal_question(ASKER, START, draft)
        saved = the_list.refusal_studio_item(record)
        assert saved is not None
        destination, row = saved
        self.assertEqual(destination, list_destination.ListDestination(KEEPER.id, saved_number))
        exchange, = row.filed_exchanges
        self.assertEqual(exchange.source_key, update_registration.staff_question_source_key(record))
        self.assertEqual(again.path, record.path)
        self.assertEqual(record.path, saved_path)
        self.assertFalse(list(record_store.default_question_folder(record.owner).glob("*.md")))
        self.assertEqual(sorted(folder.glob("L*.md")), [damaged, saved_path])
        self.assertEqual(damaged.read_text(), words)
        self.assertEqual(saved_path.read_bytes(), before_retry)

    def test_required_filing_refuses_a_damaged_row_with_a_possible_route(self) -> None:
        record = self.cut_native_question("possible-route")
        key = update_registration.staff_question_source_key(record)
        evidence = "/console/review.html#" + urlencode({"jump": key})
        item = the_list.add(KEEPER.id, "Possible destination", owner=OWNER.id, source=list_records.PAGE_SOURCE,
                            changes={"evidence": evidence})
        self.assertEqual(the_list.original_question_link(item), key)
        folder = list_records.folder(KEEPER.id)
        path = folder / f"{item.id}.md"
        before = path.read_text()
        counter = (folder / ".next-number").read_bytes()
        damaged = before.replace('"requested_by": "nate"', '"requested_by": "invalid requester"')
        for text in (damaged, damaged.replace(evidence, "").replace('reviews: "[]"', 'reviews: "["')):
            _ = path.write_text(text)
            with self.assertRaisesRegex(list_records.IncompleteListScan, item.id):
                answer_sources.file_saved_question(record, MEMBERS, required=True)
            self.assertEqual(path.read_text(), text)
            self.assertEqual(list(folder.glob("L*.md")), [path])
            self.assertEqual((folder / ".next-number").read_bytes(), counter)
            self.assertIs(the_list.exchange_reservation(key), the_list.NextNumber.AVAILABLE)
            self.assertFalse(the_list.exchange_filing_started(key))

    def test_required_filing_refuses_a_blank_added_source(self) -> None:
        record = self.cut_native_question("blank-added-source")
        key = update_registration.staff_question_source_key(record)
        evidence = "/console/review.html#" + urlencode({"jump": key})
        item = the_list.add(KEEPER.id, "Existing destination", owner=OWNER.id, source=list_records.PAGE_SOURCE,
                            changes={"evidence": evidence})
        self.assertEqual(the_list.original_question_link(item), key)
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        fields, body = store.read(item.id)
        original_source = '"source": ' + json.dumps(list_records.PAGE_SOURCE)
        self.assertIn(original_source, body)
        store.write(item.id, fields, body.replace(original_source, '"source": ""', 1))
        path = store.path(item.id)
        before = path.read_bytes()
        counter = store.counter_path().read_bytes()

        with self.subTest("filing refuses the unreadable destination"):
            with self.assertRaisesRegex(list_records.IncompleteListScan, item.id):
                answer_sources.file_saved_question(record, MEMBERS, required=True)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((store.counter_path().read_bytes(), the_list.exchange_reservation(key)),
                         (counter, the_list.NextNumber.AVAILABLE))
        self.assertFalse(the_list.exchange_filing_started(key))
        self.assertEqual(list(store.folder().glob("L*.md")), [path])

    def test_required_filing_refuses_both_malformed_report_keys(self) -> None:
        record = self.cut_native_question("malformed-report-key")
        key = update_registration.staff_question_source_key(record)
        item = the_list.add(KEEPER.id, "Choose a plan", owner=OWNER.id, source="nate", changes={})
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        identity = item.id
        fields, body = store.read(identity)
        path = store.path(identity)
        counter = store.counter_path().read_bytes()
        for original_key, review_key in (("old-key", key + "\n"), (key + "\n", "new-key")):
            with self.subTest(review_key=review_key):
                report = json.dumps([list_records.ReportKind.QUESTION, original_key, item.title])
                store.write(identity, {**fields, "report": report,
                                       "report_review_key": review_key}, body)
                before = path.read_bytes()
                with self.assertRaisesRegex(list_records.IncompleteListScan, identity):
                    answer_sources.file_saved_question(record, MEMBERS, required=True)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(store.counter_path().read_bytes(), counter)
                self.assertIs(the_list.exchange_reservation(key), the_list.NextNumber.AVAILABLE)
                self.assertEqual(list(store.folder().glob("L*.md")), [path])

    def test_review_reports_a_recursive_list_row_once_and_keeps_its_neighbor(self) -> None:
        saved = the_list.add(KEEPER.id, "Visible destination", owner=OWNER.id, source="nate", changes={})
        damaged = the_list.add(KEEPER.id, "Unreadable destination", owner=OWNER.id, source="nate", changes={})
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        fields, body = store.read(damaged.id)
        depth = 20_000
        fields["schedule"] = "[" * depth + "0" + "]" * depth
        store.write(damaged.id, fields, body)
        path = store.path(damaged.id)
        with self.assertRaises(RecursionError):
            _ = list_records.load(KEEPER.id, damaged.id)

        with self.assertLogs(review_items.__name__, "WARNING") as logs, redirect_stderr(io.StringIO()) as stderr:
            publication = review_page.ListReviewPublicationInputs.read()

        self.assertEqual([row.item.id for row in publication.rows], [saved.id])
        self.assertEqual(publication.sources.notices, {(path, ""): f"Could not load {path}."})
        self.assertEqual(len(logs.output), 1)
        self.assertIn(str(path), logs.output[0])
        self.assertEqual(stderr.getvalue(), "")

    def test_command_answer_and_withdraw_check_only_the_selected_followup(self) -> None:
        pending = self.cut_native_question("pending", waiting=True)
        scope = update_registration.ProducerQuestions(OWNER)
        before = pending.path.read_bytes()
        for action, close in (("answer", update_registration.answer), ("withdraw", update_registration.withdraw)):
            with self.subTest(action=action):
                with self.assertRaisesRegex(update_registration.RegistrationFailure, "waits for a follow-up answer"):
                    _ = close(scope, pending.item["text"])
                self.assertEqual(pending.path.read_bytes(), before)
                other = self.cut_native_question(action)
                with redirect_stdout(io.StringIO()):
                    _ = close(scope, other.item["text"])
                self.assertEqual(update_registration.read_question_record(other.path).status, "closed")

    def test_close_records_its_caller_on_the_source_and_the_list(self) -> None:
        record = self.cut_native_question("caller")
        answer_sources.file_saved_question(record, MEMBERS)
        row, = the_list.records(KEEPER.id)
        args = ["update_registration.py", "withdraw", "--production", OWNER.name,
                "--item", record.item["text"], "--source", ASKER.name]
        with (patch.object(staff, "caller_identity", return_value=KEEPER.current_session),
              patch.object(sys, "argv", args)):
            self.assertEqual(update_registration.main(), 0)
        saved = update_registration.read_question_record(record.path)
        self.assertEqual(saved.item.get("closed_by"), ASKER.name)
        header = record_store.read_header(record.path, strict=True)
        self.assertEqual(header["closed_by"], [ASKER.name])
        self.assertNotIn('"closed_by":', header["registration"][0])
        item = list_records.load(KEEPER.id, row.id)
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        self.assertEqual((item.closed_by, item.log[-1].source), (ASKER.name, ASKER.name))

    def test_question_closer_name_round_trips_in_the_header(self) -> None:
        for index, name in enumerate(("[build, west]", "[[build|west]]", '"build\\west"'), 1):
            with self.subTest(name=name):
                record = self.cut_native_question(f"header-closer-{index}")
                item = record.item.copy()
                item["closed_by"] = name
                update_registration.write_question_record(replace(record, item=item, status="closed"))
                saved = update_registration.read_question_record(record.path)
                self.assertEqual(saved.item.get("closed_by"), name)

                close = update_registration.ListQuestionWithdrawal(list_destination.ListDestination(KEEPER.id, index),
                    ASKER.id, name, "Close it.", FIRST_REPLY, update_registration.WithdrawalListState.NEW)
                with update_registration.outstanding_lock(update_registration.outstanding_path_for_owner(OWNER.id)):
                    _ = update_registration.save_list_question_withdrawal(saved, close)
                rewritten = update_registration.read_question_record(record.path)
                self.assertEqual(rewritten.item.get("closed_by"), name)
                header = record_store.read_header(record.path, strict=True)
                self.assertEqual(header["closed_by"], [name])
                self.assertNotIn('"closed_by":', header["registration"][0])

    def test_scoped_answer_command_records_the_staff_caller(self) -> None:
        title = "Check the runner"
        key = self.native("sent-question", {"since": FILED, "text": title, "question": "Which runner?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin("sent-question-caller")),
            "followups": [{"followup": "Which runner?", "reply": "The local runner."}]}, asker=OWNER.id)
        args = ["update_registration.py", "answer", "--production", OWNER.name, "--item", title]
        with (patch.object(staff, "caller_identity", return_value=KEEPER.current_session),
              patch.object(sys, "argv", args), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(update_registration.main(), 0, output.getvalue())
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
        record = update_registration.read_question_record(path)
        self.assertEqual(record.status, "closed")
        self.assertEqual([(event.who, event.words) for event in decode(record.item.get("review_log", ""))],
                         [(KEEPER.name, "Marked read")])

    def test_close_refusal_names_the_followup_and_receiver(self) -> None:
        record = self.cut_native_question("Wait for the runner time", waiting=True, answered=True)
        scope = update_registration.ProducerQuestions(OWNER)
        for close in (update_registration.answer, update_registration.withdraw):
            with self.subTest(action=close.__name__):
                with self.assertRaises(update_registration.RegistrationFailure) as error:
                    _ = close(scope, record.item["text"])
                self.assertIn("How long?", str(error.exception))
                self.assertIn(OWNER.name, str(error.exception))

    def test_copy_proof_detects_a_missing_wait_line_and_wrong_counts(self) -> None:
        record = self.cut_native_question("copy-check", waiting=True)
        answer_sources.file_saved_question(record, MEMBERS)
        item, = the_list.records(KEEPER.id)
        source = answer_sources.conversation_source(record, MEMBERS)
        assert source is not None

        def check() -> dict[str, str]:
            return prove_list_conversation.check_row(KEEPER.id, item, source.conversation, MEMBERS)

        # Nate asked back, so the question waits for its unit and not for nate.
        self.assertEqual(check()["expected"], json.dumps(["answering"]))
        with patch.object(list_page, "question_answering_note", return_value=""), self.assertRaises(AssertionError):
            _ = check()
        with patch.object(list_page, "count_list_row", return_value=True), self.assertRaises(AssertionError):
            _ = check()
        with (patch.object(list_records, "unread_answer_ids", side_effect=[frozenset(), frozenset({"Q1"})]),
              self.assertRaises(AssertionError)):
            _ = check()

    def test_question_item_shows_the_picture_that_arrives_after_a_followup(self) -> None:
        record = self.cut_native_question("late-picture", answered=True)
        answer_sources.file_saved_question(record, MEMBERS)
        item, = the_list.records(KEEPER.id)
        _ = list_question_delivery.ask_question(KEEPER.id, item.id, list_records.PageRequest("late", "question", "Image:"),
                                                change_page.DeliveryStatus(self.review))
        asked = list_records.load(KEEPER.id, item.id)
        label = the_list.question_picture_label(item.id, the_list.latest_question_id(asked, "Image:"))
        _ = the_list.save_feedback(KEEPER.id, item.id, list_records.PageFeedback(
            "picture", f"{label}\nPicture 1 (gate.png) /old/pasted/{'0' * 20}.png", action="action-words", recipient=OWNER.id))
        saved = list_records.load(KEEPER.id, item.id)
        self.assertIn("Image:", [question.words for question in saved.questions])
        names = staff_names.StaffNames(MEMBERS)
        links = list_page.AnswerLinks(KEEPER.id, list_page.ListLinks.loaded(KEEPER.id), item.number)
        cards = "".join(card.markup for card in list_page.filed_exchange_cards(saved, START, names, frozenset(), answer_links=links))
        cards += list_page.pending_followup_cards(saved, START, frozenset(), links)
        self.assertIn("Picture not found", cards)
        self.assertNotIn("Image:", cards)
        self.assertNotIn("/pasted/", cards)

    def test_original_command_replies_to_an_imported_followup(self) -> None:
        record = self.cut_native_question("source-only")
        answer_sources.file_saved_question(record, MEMBERS)
        item, = the_list.records(KEEPER.id)
        record = self.cut_native_question("source-only", waiting=True)
        source = answer_sources.conversation_source(record, MEMBERS)
        assert source is not None
        saved = the_list.save_message(KEEPER.id, item.id, sender=list_exchange.Nate.USER,
                                      action=list_exchange.ConversationAction.ASK, words="How long?",
                                      request="second", recipient=OWNER.id, source=source.exchanges)
        assert saved is not None
        self.assertEqual(len(saved.item.filed_exchanges), 1)
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            update_registration.reply(update_registration.ProducerQuestions(OWNER), record.item["text"], "Two minutes.")
        current = list_records.load(KEEPER.id, item.id)
        assert current.conversation is not None
        _, original, second, reply = current.conversation.messages
        self.assertEqual((reply.reply_to, reply.words), (original.id, "Two minutes."))
        self.assertNotIn(second.id, current.conversation.replies())
        self.assertEqual(current.conversation.turn, OWNER.id)
        self.assertEqual(update_registration.read_question_record(record.path).item, record.item)

    def test_command_close_checks_the_pending_studio_followup_on_its_row(self) -> None:
        scope = update_registration.ProducerQuestions(OWNER)
        for close in (update_registration.answer, update_registration.withdraw):
            with self.subTest(action=close.__name__):
                record = self.cut_native_question(close.__name__, answered=True)
                answer_sources.file_saved_question(record, MEMBERS)
                key = review_items.question_record_key(record)
                item, = (item for item in the_list.records(KEEPER.id)
                         if item.native_question == list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, key))
                status = change_page.DeliveryStatus(self.review)
                _ = list_question_delivery.ask_question(KEEPER.id, item.id,
                    list_records.PageRequest(f"studio-{close.__name__}", "question", "Which layout fits?"), status)
                waiting = list_records.load(KEEPER.id, item.id)
                self.assertTrue(the_list.has_open_followup(waiting))
                self.assertNotIn("followup", update_registration.read_question_record(record.path).item)
                before = record.path.read_bytes()
                with (patch.object(list_records, "scan_list_records", wraps=list_records.scan_list_records) as scan,
                      self.assertRaisesRegex(update_registration.RegistrationFailure, "waits for a follow-up answer")):
                    _ = close(scope, record.item["text"])
                scan.assert_not_called()
                self.assertEqual(record.path.read_bytes(), before)
                self.assertEqual(list_records.load(KEEPER.id, item.id), waiting)

                other = self.cut_native_question(f"other-{close.__name__}")
                with redirect_stdout(io.StringIO()):
                    _ = close(scope, other.item["text"])
                self.assertEqual(update_registration.read_question_record(other.path).status, "closed")

    def test_close_command_uses_the_calling_session_without_source(self) -> None:
        for action in ("answer", "withdraw"):
            with self.subTest(action=action):
                record = self.cut_native_question(f"caller-{action}")
                answer_sources.file_saved_question(record, MEMBERS)
                args = ["update_registration.py", action, "--production", OWNER.name, "--item", record.item["text"]]
                with (patch.object(staff, "caller_identity", return_value=KEEPER.current_session),
                      patch.object(sys, "argv", args), redirect_stdout(io.StringIO())):
                    self.assertEqual(update_registration.main(), 0)
                self.assertEqual(update_registration.read_question_record(record.path).item.get("closed_by"), KEEPER.name)
                key = review_items.question_record_key(record)
                item, = (item for item in the_list.records(KEEPER.id, include_closed=True)
                         if item.native_question == list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, key))
                self.assertEqual((item.closed_by, item.log[-1].source), (KEEPER.name, KEEPER.name))

    def test_command_close_accepts_a_saved_reply_before_the_list_refreshes(self) -> None:
        scope = update_registration.ProducerQuestions(OWNER)
        cases = ((close, newer_ask) for close in (update_registration.answer, update_registration.withdraw)
                 for newer_ask in (False, True))
        for close, newer_ask in cases:
            with self.subTest(action=close.__name__, newer_ask=newer_ask):
                record = self.cut_native_question(f"stale-{close.__name__}-{newer_ask}", waiting=True, answered=True)
                answer_sources.file_saved_question(record, MEMBERS)
                key = review_items.question_record_key(record)
                item, = (item for item in the_list.records(KEEPER.id)
                         if item.native_question == list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, key))
                self.assertTrue(the_list.has_open_followup(item))
                with (patch.object(update_registration, "review_console_reply", return_value=console_text.Settled("Two minutes.")),
                      patch.object(update_registration, "_file_list_exchange"), redirect_stdout(io.StringIO())):
                    update_registration.reply(scope, record.item["text"], "Two minutes.")
                self.assertEqual(update_registration.read_question_record(record.path).item, record.item)
                saved = list_records.load(KEEPER.id, item.id)
                assert saved.conversation is not None
                reply = saved.conversation.messages[-1]
                self.assertEqual(reply.words, "Two minutes.")
                self.assertFalse(the_list.has_open_followup(saved))
                assert isinstance(reply.time, datetime)

                if newer_ask:
                    self.assertIs(saved.state, list_records.ItemState.CLOSED)
                    _ = the_list.reopen(KEEPER.id, item.id, source="nate")
                    status = change_page.DeliveryStatus(self.review)
                    _ = list_question_delivery.ask_question(KEEPER.id, item.id,
                        list_records.PageRequest(f"newer-{close.__name__}", "question", "What should we test next?"), status)
                    current = list_records.load(KEEPER.id, item.id)
                    followup, = (question for question in current.questions if question.answer is None)
                    self.assertGreater(datetime.fromisoformat(followup.asked_at),
                                       reply.time)
                    with self.assertRaisesRegex(update_registration.RegistrationFailure, "waits for a follow-up answer"):
                        _ = close(scope, record.item["text"])
                    self.assertEqual(update_registration.read_question_record(record.path).status, "open")
                else:
                    with redirect_stdout(io.StringIO()):
                        _ = close(scope, record.item["text"])
                    self.assertEqual(update_registration.read_question_record(record.path).status, "closed")

    def test_command_close_checks_the_reply_for_each_followup(self) -> None:
        scope = update_registration.ProducerQuestions(OWNER)
        status = change_page.DeliveryStatus(self.review)
        for close in (update_registration.answer, update_registration.withdraw):
            with self.subTest(action=close.__name__):
                title = f"Two follow-ups for {close.__name__}"
                record = self.cut_native_question(title, waiting=True, answered=True)
                answer_sources.file_saved_question(record, MEMBERS)
                key = review_items.question_record_key(record)
                item, = (item for item in the_list.records(KEEPER.id)
                         if item.native_question == list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, key))
                _ = list_question_delivery.ask_question(KEEPER.id, item.id,
                    list_records.PageRequest(f"studio-{close.__name__}", "question", "How long?"), status)
                with patch.object(update_registration, "review_console_reply", return_value=console_text.Settled("Two minutes.")), redirect_stdout(io.StringIO()):
                    update_registration.reply(scope, title, "Two minutes.")

                saved = update_registration.read_question_record(record.path)
                self.assertEqual(saved.item, record.item)
                waiting = list_records.load(KEEPER.id, item.id)
                second, = waiting.questions
                self.assertIsNone(second.answer)
                first, = (exchange for exchange in the_list.displayed_exchanges(waiting) if exchange.exchange_id == "followup:1")
                self.assertIsInstance(first.answer, list_exchange.ExchangeAnswer)
                assert isinstance(first.answer, list_exchange.ExchangeAnswer) and isinstance(first.answer.time, datetime)
                self.assertGreater(first.answer.time, datetime.fromisoformat(second.asked_at))
                before = record.path.read_bytes()
                with self.assertRaisesRegex(update_registration.RegistrationFailure, "waits for a follow-up answer"):
                    _ = close(scope, title)
                self.assertEqual(record.path.read_bytes(), before)
                self.assertEqual(list_records.load(KEEPER.id, item.id), waiting)

                with (accepting_console_text(),
                      patch.object(staff, "caller_identity", return_value=KEEPER.current_session),
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", second.question_id,
                                                    "--text", "Four minutes."]), 0)
                    # The List still has the first reply if the source copy is old.
                    update_registration.write_question_record(record)
                    _ = close(scope, title)
                self.assertEqual(update_registration.read_question_record(record.path).status, "closed")

    def test_reopen_restores_answered_or_new_and_clears_the_closer(self) -> None:
        for answered, expected in ((False, list_records.ItemState.NEW), (True, list_records.ItemState.ANSWERED)):
            with self.subTest(answered=answered):
                record = self.cut_native_question(f"reopen-{answered}", answered=answered)
                answer_sources.file_saved_question(record, MEMBERS)
                key = review_items.question_record_key(record)
                item, = (row for row in the_list.records(KEEPER.id)
                         if any(exchange.source_key == key for exchange in row.filed_exchanges))
                closed = the_list.close(KEEPER.id, item.id, "Close this question.", source=ASKER.name,
                                       assigned_to=the_list.ListCloseCaller(ASKER, True))
                self.assertEqual(closed.closed_by, ASKER.name)
                _ = the_list.reopen(KEEPER.id, item.id, source=KEEPER.name)
                reopened = list_records.load(KEEPER.id, item.id)
                self.assertIs(reopened.state, expected)
                self.assertEqual((reopened.closed, reopened.closing_words, reopened.closed_by),
                                 (list_records.NoTimestamp.UNSET, "", ""))
                self.assertEqual(reopened.filed_exchanges, closed.filed_exchanges)
                if not answered:
                    with patch.object(the_list, "now", return_value=the_list.now() + timedelta(seconds=2)):
                        reclosed = the_list.close(KEEPER.id, item.id, "Close it again.", source=ASKER.name,
                                                  assigned_to=the_list.ListCloseCaller(ASKER, True))
                    self.assertEqual((reclosed.state, reclosed.closing_words), (list_records.ItemState.CLOSED, "Close it again."))

    def test_reopened_new_question_accepts_a_studio_followup_and_stays_open(self) -> None:
        record = self.cut_native_question("Reopen the runner question")
        answer_sources.file_saved_question(record, MEMBERS)
        item, = the_list.records(KEEPER.id)
        _ = the_list.close(KEEPER.id, item.id, "Close this question.", source=ASKER.name,
                           assigned_to=the_list.ListCloseCaller(ASKER, True))
        reopened = the_list.reopen(KEEPER.id, item.id, source=KEEPER.name)
        self.assertIs(reopened.state, list_records.ItemState.NEW)
        closed = update_registration.read_question_record(record.path)
        self.assertEqual(closed.status, "closed")
        answer_sources.file_saved_question(closed, MEMBERS)
        self.assertIs(list_records.load(KEEPER.id, item.id).state, list_records.ItemState.NEW)

        status = change_page.DeliveryStatus(self.review)
        entry = list_page.ListRecord(KEEPER.id, reopened)
        with patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True):
            route = the_list.ListQuestionRouting(MEMBERS).ask_receiver(KEEPER.id, reopened, frozenset())
            detail = list_page.render_item_detail(self.review, entry, status=status, review_records={}).decode()
            request, token = list_page.signed_item_request(entry, list_page.form_secret(self.review),
                                                           ask_signature=route.signature)
            saved = list_page.submit(self.review, urlencode({"keeper": KEEPER.id, "id": item.id,
                "request": request, "token": token, "action": "question", "words": "Is the local runner free?",
                "until": ""}), status)
        self.assertIn("Ask a follow-up", detail)
        self.assertIsInstance(saved, list_page.ListQuestionDelivery)
        answer_sources.file_saved_question(closed, MEMBERS)
        waiting = list_records.load(KEEPER.id, item.id)
        self.assertIs(waiting.state, list_records.ItemState.WORKING)
        self.assertTrue(the_list.has_open_followup(waiting))

    def test_studio_works_close_and_review_answer_allow_another_question_to_wait(self) -> None:
        pending = self.cut_native_question("waiting", waiting=True, answered=True)
        answer_sources.file_saved_question(pending, MEMBERS)
        waiting, = the_list.records(KEEPER.id)
        self.assertTrue(the_list.has_open_followup(waiting))
        before = pending.path.read_bytes()
        status = change_page.DeliveryStatus(self.review)

        def save(item: list_records.ListItem, action: str) -> None:
            request, token = list_page.signed_item_request(list_page.ListRecord(KEEPER.id, item),
                                                           list_page.form_secret(self.review))
            _ = list_page.submit(self.review, urlencode({"keeper": KEEPER.id, "id": item.id,
                "request": request, "token": token, "action": action, "words": "", "until": ""}), status)

        bug = investigation.write_record(OWNER.id, "Broken menu", "Which row hides it?", waiting_why="Check the menu.")
        report = list_records.ListReport(list_records.ReportKind.BUG, review_items.investigation_record_key(bug), bug.question)
        target = the_list.file_report(KEEPER.id, report, bug.title, owner=OWNER.id, producer=KEEPER.id,
                                      unit="", source="nate", state=list_records.ItemState.WORKING)
        repaired = the_list.update(KEEPER.id, f"L{target.number}",
                                   {"state": list_records.ItemState.DELIVERED, "next_step": "Open the menu."}, source=KEEPER.name)
        save(repaired, "works")
        self.assertIs(list_records.load(KEEPER.id, repaired.id).state, list_records.ItemState.CLOSED)

        ordinary = the_list.add(KEEPER.id, "Close this task", owner=OWNER.id, source=KEEPER.name, changes={})
        save(ordinary, "remove")
        closed = list_records.load(KEEPER.id, ordinary.id)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        self.assertEqual(closed.closed_by, list_records.PAGE_SOURCE)

        other = self.cut_native_question("Review-answer")
        question = change_browser.WaitingQuestion(review_items.question_record_key(other), OWNER.name,
                                                  other, OWNER, OWNER.id, ASKER.name)
        change_browser.save_question_record(update_registration.ProducerQuestions(OWNER), question, "answer",
            "Use the local runner.", change_browser.SelectedQuestionSave(), before_write=lambda: None)
        saved = update_registration.read_question_record(other.path)
        self.assertEqual((saved.status, saved.item.get("closed_by")), ("closed", "nate"))
        self.assertEqual(pending.path.read_bytes(), before)
        self.assertTrue(the_list.has_open_followup(list_records.load(KEEPER.id, waiting.id)))

    def partly_filed_staff_question(self, key: str) -> tuple[list_exchange.Exchange, ...]:
        """File only the read follow-up of a closed staff question, as the old migrate did."""
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which runner?", START, ASKER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.CLOSED)
        followup = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "What is the delta?", FIRST_REPLY, list_exchange.Nate.USER,
            ASKER.id, list_exchange.ExchangeAnswer("Two minutes.", READ, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (followup,), followup.question, linked=the_list.NextNumber.AVAILABLE,
                                        owner=ASKER.id, members=staff.snapshot())
        return prompt, followup

    def test_filing_a_closed_prompt_closes_a_working_question_to_nate(self) -> None:
        key = "question/staff/partly-filed.md"
        prompt, followup = self.partly_filed_staff_question(key)
        item = list_records.load(KEEPER.id, "L1")
        self.assertIs(item.state, list_records.ItemState.WORKING)
        filed = replace(item, filed_exchanges=(list_exchange.FiledExchange.from_exchange(prompt), *item.filed_exchanges))
        self.assertTrue(the_list.closed_question_left_working(filed))
        list_reply = answered_question("Q1", SECOND_ASK, SECOND_REPLY)
        self.assertFalse(the_list.closed_question_left_working(replace(filed, questions=(list_reply,))))
        returned = list_records.ReturnedAnswer(list_records.ReturnedAnswerId(key, "followup:1"), "Two minutes.")
        self.assertFalse(the_list.closed_question_left_working(replace(
            filed, log=(*filed.log, list_records.ItemChange(READ, returned, ASKER.name)))))
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (prompt, followup), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                        owner=ASKER.id, members=staff.snapshot())
        closed = list_records.load(KEEPER.id, "L1")
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        self.assertFalse(the_list.closed_question_left_working(closed))

    def test_move_open_closes_a_working_question_to_nate_with_a_closed_prompt(self) -> None:
        key = self.native("left-working", {"since": FILED, "text": "Change the CI", "question": "Which runner?",
            "followups": [{"followup": "What is the delta?", "reply": "Two minutes."}]}, status="closed")
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        exchanges = tuple(exchange for exchange in inventory.exchanges if exchange.source_key == key)
        followup = next(exchange for exchange in exchanges if exchange.exchange_id == "followup:1")
        # Rebuild the old live path: the follow-up files alone, then the original question leaves the item Working.
        with patch.object(the_list, "closed_question_left_working", return_value=False):
            for group in ((followup,), exchanges):
                with the_list.lock_exchange_source(key) as source:
                    _ = the_list.file_exchanges(source, group, followup.question, linked=the_list.NextNumber.AVAILABLE,
                                                owner=ASKER.id, members=MEMBERS)
        self.assertIs(list_records.load(KEEPER.id, "L1").state, list_records.ItemState.WORKING)
        self.assertEqual(self.move_open(apply=False), (0, f"questions to move: 1\n  {key} Change the CI\n"))
        result, applied = self.move_open(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {key} Change the CI -> {KEEPER.id}/L1", applied)
        self.assertIs(list_records.load(KEEPER.id, "L1").state, list_records.ItemState.CLOSED)
        before = self.files()
        self.assertEqual(self.move_open(apply=True), (0, "questions to move: 0\n"))
        self.assertEqual(self.files(), before)

    def test_linked_question_migrates_on_its_parked_row(self) -> None:
        key = self.native("linked", {"since": FILED, "text": "Select a plan", "question": "Which plan?"})
        item = the_list.add(KEEPER.id, "Review the plan", owner=OWNER.id, source="nate", changes={
            "state": list_records.ItemState.WORKING})
        item = the_list.park(KEEPER.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        item = the_list.link(KEEPER.id, item.id, (key,), source="nate")
        result, applied = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"{key} -> {KEEPER.id}/{item.id}", applied)
        filed, = the_list.records(KEEPER.id)
        exchange, = filed.filed_exchanges
        self.assertEqual(exchange.source_key, key)
        self.assertEqual(filed.state, item.state)
        self.assertEqual(filed.parked_until, item.parked_until)
        self.assertEqual(filed.marks, {list_records.ItemMark.NEEDS_ME})
        self.assertEqual(filed.log[:-1], item.log)
        self.assertEqual(filed.log[-1].what, list_records.FieldChange("Updated", {"marks": filed.marks}))

    def test_failed_list_save_keeps_review_answer_and_retry_uses_the_reserved_number(self) -> None:
        key = self.native("sent", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followups": [{"followup": "Which plan?", "reply": "Use plan A."}],
        })
        with patch.object(the_list, "_save", side_effect=OSError("The List write failed.")):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        available, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual(available.key, key)
        self.assertEqual(available.response.answer if available.response else "", "Use plan A.")
        self.assertEqual(the_list.records(KEEPER.id), [])
        self.assertEqual(self.migrate(apply=True)[0], 0)
        item, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(item.id, "L1")
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        self.assertEqual(review_items.read(self.review, members=MEMBERS, show="open"), [])
        _ = change_page.console_folder(self.review)
        snapshot = review_page.build_snapshot(self.review)
        self.assertEqual(snapshot.filed_item_url(self.review, key),
                         review_page.report_url(list_destination.ListDestination(KEEPER.id, 1)) + "&reveal=1")

    def test_filed_proposal_answer_keeps_the_pending_verdict(self) -> None:
        log = (ReviewLog(SECOND_ASK, "nate", "question: What changed?"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The filter moved."))
        issue = Issue(self.review / "proposal.md", {"review_log": [json.dumps(row) for row in rows(log)]})
        proposal = review_items.ReviewItem("proposal/fixture", "owner/P1", review_items.ReviewType.PROPOSAL,
            OWNER.id, OWNER.id, "Move the filter", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(START, SECOND_REPLY), log, ("approve", "decline"), review_items.ProposalSource(issue))
        with patch.object(review_items, "read_current", return_value=proposal):
            answer_sources.file_saved_review(proposal, MEMBERS)
        current, = answer_sources.apply_review_handoffs([proposal], user_zone())
        self.assertFalse(review_items.on_list(current))
        self.assertFalse(current.unread_answer)
        self.assertEqual(current.actions, ("approve", "decline"))
        self.assertTrue(current.for_you(SECOND_REPLY))
        item, = the_list.records(KEEPER.id)
        self.assertEqual(item.filed_exchanges[0].source_key, proposal.key)

    def test_dry_migration_does_not_alert_for_an_unrouted_change(self) -> None:
        folder = self.root / "changes"
        folder.mkdir()
        listing = folder / "change-review - fixture.md"
        listing.touch()
        row = {"#": "C1", "Producer": "missing", "Change": "Check the route"}
        record = replace(MEMBERS, production=True)
        snapshot = change_review.ReviewListSnapshot("", [row], [], [])
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with (patch.object(staff, "snapshot", return_value=record),
              patch.object(change_review, "review_snapshot", return_value=snapshot),
              patch.object(change_routing, "waits_for_user", return_value=True),
              patch.object(unrouted_alert, "notify") as alert,
              patch("scripts.production.session_staff.member_sources") as live_members):
            self.assertEqual(self.migrate(apply=False)[0], 0)
            alert.assert_not_called()
            live_members.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def test_failed_list_directory_sync_keeps_the_answer_in_review(self) -> None:
        key = self.native("during-sync", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followups": [{"followup": "Which plan?", "reply": "Use plan A."}],
        })
        row = list_records.folder(KEEPER.id) / "L1.md"
        seen: list[str] = []
        original = atomic_file.sync_folder

        def sync(folder: Path) -> None:
            if folder == row.parent and row.exists() and not seen:
                self.assertTrue(list_records.load(KEEPER.id, "L1").filed_exchanges)
                seen.extend(item.key for item in review_items.read(self.review, members=MEMBERS, show="open"))
                raise OSError("List directory sync failed after replacement.")
            original(folder)

        with patch.object(atomic_file, "sync_folder", sync):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        self.assertEqual(seen, [key])
        self.assertFalse(row.exists())
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertTrue(row.exists())
        self.assertEqual(review_items.read(self.review, members=MEMBERS, show="open"), [])

    def test_sent_question_that_creates_a_list_item_waits_for_the_receipt(self) -> None:
        words = "Use the compact layout."
        key = self.native("new-list-item", {
            "since": FILED, "text": "Choose a layout", "question": "Which layout?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followups": [{"followup": "Which layout?", "reply": words, "replied_at": FIRST_REPLY.isoformat()}],
            "answered_at": FIRST_REPLY.isoformat(),
        })

        def fail_receipt(path: Path, content: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, content, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", fail_receipt):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        row, = the_list.records(KEEPER.id)
        exchange, = row.filed_exchanges
        destination = list_destination.ListDestination(KEEPER.id, row.number)
        self.assertFalse(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)))
        returned, = (entry.what for entry in row.log if isinstance(entry.what, list_records.ReturnedAnswer))
        self.assertEqual(returned.words, words)

        for linked_later in (False, True):
            with self.subTest(linked_later=linked_later):
                if linked_later:
                    row = the_list.link(KEEPER.id, row.id, (key,), source="nate")
                visible_items = review_items.read(self.review, members=MEMBERS, show="open")
                self.assertEqual([item.key for item in visible_items], [key])
                visible, = visible_items
                self.assertIs(visible.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
                self.assertTrue(visible.unread_answer)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))
        self.assertEqual(list_records.load(KEEPER.id, row.id), row)

    def test_question_linked_before_its_first_answer_still_needs_a_receipt(self) -> None:
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a layout", "question": "Which layout?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followup": {"text": "Which layout?", "sent": FILED},
        }
        key = self.native("linked-before-answer", fields)
        item = the_list.add(KEEPER.id, "Layout", owner=OWNER.id, source="nate", changes={})
        _ = the_list.link(KEEPER.id, item.id, (key,), source="nate")
        del fields["followup"]
        words = "Use the compact layout."
        fields["followups"] = [{"followup": "Which layout?", "reply": words, "replied_at": FIRST_REPLY.isoformat()}]
        fields["answered_at"] = FIRST_REPLY.isoformat()
        _ = self.native("linked-before-answer", fields)

        def fail_receipt(path: Path, content: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, content, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", fail_receipt):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        row = list_records.load(KEEPER.id, item.id)
        exchange, = row.filed_exchanges
        returned, = (entry.what for entry in row.log if isinstance(entry.what, list_records.ReturnedAnswer))
        self.assertEqual(returned.words, words)
        destination = list_destination.ListDestination(KEEPER.id, row.number)
        self.assertFalse(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)))
        visible_items = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual([item.key for item in visible_items], [key])
        visible, = visible_items
        self.assertTrue(visible.unread_answer)
        self.assertIs(visible.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_review_keeps_the_answer_until_a_list_retry_saves_the_receipt(self) -> None:
        words = "Use the compact layout."
        submission = origin("request-1234567890")
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a layout", "question": "Which layout?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(submission),
            "followup": {"text": "Which layout?", "sent": FILED},
        }
        key = self.native("during-retry", fields)
        _ = change_page.console_folder(self.review)
        item = the_list.add(KEEPER.id, "Choose a layout", owner=OWNER.id, source="nate", changes={})
        _ = the_list.link(KEEPER.id, item.id, (key,), source="nate")
        del fields["followup"]
        fields["followups"] = [{"followup": "Which layout?", "reply": words, "replied_at": FIRST_REPLY.isoformat()}]
        _ = self.native("during-retry", fields)

        def fail_receipt(path: Path, content: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, content, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", fail_receipt):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        row, = the_list.records(KEEPER.id)
        self.assertEqual(row.number, item.number)
        exchange, = row.filed_exchanges
        destination = list_destination.ListDestination(KEEPER.id, row.number)
        self.assertFalse(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)))
        observed: list[tuple[bytes, set[str]]] = []

        def read_during_retry(path: Path, content: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                current = list_records.load(KEEPER.id, row.id)
                list_html = list_page.render_item_detail(self.review, list_page.ListRecord(KEEPER.id, current),
                    status=change_page.DeliveryStatus(self.review), review_records=list_page.LinkedReviewRead.FROM_DISK)
                snapshot = review_page.build_snapshot(self.review)
                observed.append((list_html, {entry["key"] for entry in snapshot.entries}))
            atomic_file.write_text_atomic(path, content, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", read_during_retry):
            self.assertEqual(self.migrate(apply=True)[0], 0)
        (list_html, review_keys), = observed
        self.assertIn(words.encode(), list_html)
        self.assertIn(key, review_keys)
        self.assertNotIn(key, {entry["key"] for entry in review_page.build_snapshot(self.review).entries})
        self.assertEqual(the_list.confirmed_exchanges(exchange.source_key, destination, (exchange,)), {exchange})
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))
        self.assertEqual(list_records.load(KEEPER.id, row.id), row)

    def test_stale_inventory_cannot_file_a_withdrawn_question(self) -> None:
        for file_open_first in (False, True):
            with self.subTest(file_open_first=file_open_first):
                key = self.native("withdraw-" + str(file_open_first),
                                  {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
                before = answer_sources.read_exchanges(self.review, members=MEMBERS)
                if file_open_first:
                    self.assertEqual(self.migrate(apply=True)[0], 0)
                path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
                _ = path.write_text(path.read_text().replace("status: open", "status: closed"))
                if file_open_first:
                    current, = update_registration.selected_question_records([path], (), None)
                    answer_sources.file_saved_question(current, MEMBERS)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(answer_sources.migrate(before, MEMBERS, apply=True), 0)
                filed = [(item, exchange) for item in the_list.records(KEEPER.id, include_closed=True)
                         for exchange in item.filed_exchanges if exchange.source_key == key]
                self.assertEqual([exchange.answer for _, exchange in filed],
                    [answer_sources.QuestionWithoutAnswer.CLOSED] if file_open_first else [])
                self.assertTrue(all(item.state is list_records.ItemState.CLOSED for item, _ in filed))

    def test_withdraw_command_closes_the_filed_question_without_a_warning(self) -> None:
        title = "Choose a plan"
        key = self.native("withdraw-command", {"since": FILED, "text": title,
                                              "question": "Which plan?", "review_id": "Q1"})
        self.assertEqual(self.migrate(apply=True)[0], 0)
        row, = the_list.records(KEEPER.id)
        exchange, = row.filed_exchanges
        self.assertEqual((exchange.source_key, exchange.answer), (key, answer_sources.QuestionWithoutAnswer.OPEN))

        script = Path(__file__).parents[1] / "production/update_registration.py"
        result = subprocess.run([sys.executable, "-B", str(script), "withdraw", "--production", OWNER.name,
                                 "--item", title], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                                env={**os.environ, "XDG_STATE_HOME": str(self.root / "xdg-state"),
                                     "XDG_CACHE_HOME": str(self.root / "cache")})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Review saved", result.stderr)
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
        self.assertEqual(update_registration.read_question_record(path).status, "closed")
        closed = list_records.load(KEEPER.id, row.id)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        self.assertEqual(closed.filed_exchanges, (replace(exchange, answer=answer_sources.QuestionWithoutAnswer.CLOSED),))

    def test_withdrawal_serializes_with_the_first_list_save(self) -> None:
        key = self.native("withdraw-during-save", {"since": FILED, "text": "Choose a plan",
                                                  "question": "Which plan?", "review_id": "Q1"})
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
        selected, = update_registration.selected_question_records([path], (), None)
        outstanding = update_registration.outstanding_path_for_owner(OWNER.id)
        original_lock = update_registration.outstanding_lock
        save = the_list.file_exchanges
        migration_thread = current_thread()
        waiting = Event()
        withdrawals: list[Future[update_registration.OutstandingItem]] = []

        @contextmanager
        def observe_lock(target: Path, *, existing_only: bool = False) -> Generator[None]:
            if current_thread() is not migration_thread and target == outstanding:
                waiting.set()
            with original_lock(target, existing_only=existing_only):
                yield

        with ThreadPoolExecutor(max_workers=1) as threads:
            def save_while_withdrawal_starts(
                    source: the_list.LockedExchangeSource, exchanges: tuple[list_exchange.Exchange, ...], title: str, *,
                    linked: list_destination.ListDestination | the_list.NextNumber, owner: staff.StaffId,
                    members: staff.StaffSnapshot, question_filing: the_list.QuestionFiling,
                    unresolved_reply_ids: frozenset[str],
                    submission_question: list_records.NativeQuestionItem | list_records.NoQuestionItem
                    ) -> list_destination.ListDestination:
                if current_thread() is migration_thread:
                    self.assertEqual(the_list.records(KEEPER.id), [])
                    with outstanding.with_suffix(".lock").open("a") as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    withdrawal = threads.submit(update_registration.write_selected_item, selected,
                        update_registration.ProducerQuestions(OWNER), "withdraw", lambda _item, _now: None, close=True)
                    withdrawals.append(withdrawal)
                    self.assertTrue(waiting.wait(timeout=3))
                    self.assertFalse(withdrawal.done())
                    current, = update_registration.selected_question_records([path], (), None)
                    self.assertEqual(current.status, "open")
                return save(source, exchanges, title, linked=linked, owner=owner, members=members,
                            question_filing=question_filing, unresolved_reply_ids=unresolved_reply_ids,
                            submission_question=submission_question)

            with (patch.object(update_registration, "outstanding_lock", observe_lock),
                  patch.object(the_list, "file_exchanges", side_effect=save_while_withdrawal_starts)):
                self.assertEqual(self.migrate(apply=True)[0], 0)
        withdrawal, = withdrawals
        _ = withdrawal.result()
        current, = update_registration.selected_question_records([path], (), None)
        self.assertEqual(current.status, "closed")
        row, = the_list.records(KEEPER.id, include_closed=True)
        self.assertIs(row.state, list_records.ItemState.CLOSED)
        self.assertEqual([exchange.answer for exchange in row.filed_exchanges],
                         [answer_sources.QuestionWithoutAnswer.CLOSED])

    def test_migration_studio_ask_and_review_answer_complete_together(self) -> None:
        # Run the real locks in a child process so a deadlock cannot retain the fixture.
        test = "scripts.review_links.test_answer_sources.AnswerSourceTests._exercise_filing_lock_order"
        try:
            result = subprocess.run([sys.executable, "-B", "-m", "unittest", test], capture_output=True,
                                    text=True, timeout=8, env={**os.environ, "TMPDIR": str(self.root)})
        except subprocess.TimeoutExpired:
            self.fail("Timed out while migration, Studio Ask, and Review Answer held their locks.")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _exercise_filing_lock_order(self) -> None:
        key = self.native("lock-order", {"since": FILED, "text": "Choose a plan",
                                         "question": "Which plan?", "review_id": "Q1"})
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
        record, = update_registration.selected_question_records([path], (), None)
        question = change_browser.WaitingQuestion(key, OWNER.name, record, OWNER, OWNER.id, ASKER.name)
        item = the_list.add(KEEPER.id, "Check the result", owner=KEEPER.id, source="test", changes={})
        request = list_records.PageRequest("lock-order", "question", "Is it ready?")
        status = change_page.DeliveryStatus(self.review)
        owner_path = update_registration.outstanding_path_for_owner(OWNER.id)
        at_list, at_owner, at_delivery, proceed = Event(), Event(), Event(), Event()
        save_exchanges = the_list.file_exchanges
        owner_lock = update_registration.outstanding_lock
        delivery_lock = status.locked

        def pause_before_list(source: the_list.LockedExchangeSource, exchanges: tuple[list_exchange.Exchange, ...],
                              title: str, *, linked: list_destination.ListDestination | the_list.NextNumber,
                              owner: staff.StaffId, members: staff.StaffSnapshot,
                              question_filing: the_list.QuestionFiling,
                              unresolved_reply_ids: frozenset[str],
                              submission_question: list_records.NativeQuestionItem | list_records.NoQuestionItem
                              ) -> list_destination.ListDestination:
            at_list.set()
            self.assertTrue(proceed.wait(timeout=4))
            return save_exchanges(source, exchanges, title, linked=linked, owner=owner, members=members,
                                  question_filing=question_filing, unresolved_reply_ids=unresolved_reply_ids,
                                  submission_question=submission_question)

        @contextmanager
        def pause_before_owner(target: Path) -> Generator[None]:
            if current_thread().name.startswith("review-answer") and target == owner_path:
                at_owner.set()
                self.assertTrue(proceed.wait(timeout=4))
            with owner_lock(target):
                yield

        @contextmanager
        def signal_before_delivery() -> Generator[None]:
            if current_thread().name.startswith("studio-ask"):
                at_delivery.set()
            with delivery_lock():
                yield

        with (patch.object(the_list, "file_exchanges", side_effect=pause_before_list),
              patch.object(update_registration, "outstanding_lock", pause_before_owner),
              patch.object(status, "locked", signal_before_delivery),
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="migration") as migration,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-answer") as answer,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-ask") as ask):
            filing = migration.submit(self.migrate, apply=True)
            try:
                self.assertTrue(at_list.wait(timeout=3))
                answering = answer.submit(change_browser.submit_question, question, "answer", "Use plan A.", status,
                                          save=change_browser.SelectedQuestionSave())
                self.assertTrue(at_owner.wait(timeout=3))
                asking = ask.submit(list_question_delivery.ask_question, KEEPER.id, item.id, request, status)
                self.assertTrue(at_delivery.wait(timeout=3))
            finally:
                proceed.set()
            self.assertEqual(filing.result()[0], 0)
            self.assertEqual(answering.result()[1], "Use plan A.")
            delivery = asking.result()
            self.assertIsInstance(delivery, change_page.PageQuestionSend)
            assert isinstance(delivery, change_page.PageQuestionSend)
            if isinstance(delivery.job, change_page.QuestionJob):
                delivery.job.release()
        saved_question, = list_records.load(KEEPER.id, item.id).questions
        self.assertEqual(saved_question.words, request.words)
        self.assertTrue(any(exchange.source_key == key for row in the_list.records(KEEPER.id)
                            for exchange in row.filed_exchanges))

    def test_reservation_recovers_after_counter_advances(self) -> None:
        _ = self.native("interrupted", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        with patch.object(the_list, "_save_exchange_reservation", side_effect=OSError("Reservation write failed.")):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        self.assertEqual((list_records.folder(KEEPER.id) / ".next-number").read_text(), "2\n")
        other = the_list.add(KEEPER.id, "Another item", owner=OWNER.id, source="test", changes={})
        self.assertEqual(other.id, "L2")
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual({item.id for item in the_list.records(KEEPER.id)}, {"L1", "L2"})

    def test_legacy_journal_keeps_the_next_batch_after_counter_advancement(self) -> None:
        key = self.native("legacy-journal", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        with (patch.object(record_store.NumberedRecords, "finish_exchange_number",
                           new=record_store.NumberedRecords.finish_reserved_number),
              patch.object(the_list, "_save_exchange_reservation", side_effect=OSError("The reservation write stopped."))):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        journal = record_store.state_root() / ".list-exchange-allocation"
        folder = list_records.folder(KEEPER.id)
        marker = folder / ".list-allocation-only"
        self.assertTrue(journal.is_file())
        self.assertFalse(marker.exists())
        self.assertEqual((folder / ".next-number").read_text(), "2\n")

        def draft(number: int) -> list_records.ListItem:
            return the_list._new_item(number, "Batch row", OWNER.id, KEEPER.id, "nate", {})  # pyright: ignore[reportPrivateUsage]

        with self.assertRaisesRegex(list_records.ListError, "next available number is L2"):
            the_list.create_records(KEEPER.id, (draft(1),))
        self.assertFalse(journal.exists())
        self.assertEqual(the_list.exchange_reservation(key), the_list.ExchangeDestination(
            list_destination.ListDestination(KEEPER.id, 1), True))
        the_list.create_records(KEEPER.id, (draft(2),))
        row, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(row.number, 2)

    def test_fresh_list_creation_recovers_exchange_allocation_without_reading_sources(self) -> None:
        for method in ("add", "create_records"):
            for stage in ("before counter", "after counter"):
                with (self.subTest(method=method, stage=stage),
                      patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / method / stage)})):
                    key = self.native("interrupted", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
                    stop = (patch.object(record_store.NumberedRecords, "finish_reserved_number",
                                         side_effect=OSError("The counter write stopped."))
                            if stage == "before counter" else
                            patch.object(the_list, "_save_exchange_reservation",
                                         side_effect=OSError("The reservation write stopped.")))
                    with stop:
                        self.assertEqual(self.migrate(apply=True)[0], 1)
                    journal = record_store.state_root() / ".list-exchange-allocation"
                    self.assertTrue(journal.is_file())
                    invalid = list_records.folder(ASKER.id) / "L30.md"
                    invalid.parent.mkdir(parents=True)
                    _ = invalid.write_text("Invalid row.")
                    keeper = KEEPER.id
                    config = self.root / "config" / "console.conf"
                    if stage == "after counter":
                        keeper = OWNER.id
                    _ = write_config_fixture(config, f"page.list.owner={keeper}\n")
                    with patch.object(list_records, "scan_list_records", side_effect=AssertionError("Unexpected source scan.")):
                        if method == "add":
                            with self.assertRaisesRegex(list_records.ListError, "next available number"):
                                _ = the_list.add(keeper, "Reserved", owner=OWNER.id, source="nate", changes={}, number=1)
                            fresh = the_list.add(keeper, "New row", owner=OWNER.id, source="nate", changes={})
                        else:
                            fresh = the_list._new_item(31, "New batch", OWNER.id, keeper, "nate", {})  # pyright: ignore[reportPrivateUsage]
                            the_list.create_records(keeper, (fresh,))
                    self.assertGreater(fresh.number, 1)
                    self.assertFalse(journal.exists())
                    reserved = list_destination.ListDestination(KEEPER.id, 1)
                    self.assertEqual(the_list.exchange_reservation(key), the_list.ExchangeDestination(reserved, True))
                    other = self.native("another-source", {"since": FILED, "text": "Another question",
                                                          "question": "Which result?"})
                    self.assertEqual(self.migrate(apply=True)[0], 1)
                    self.assertIs(the_list.exchange_reservation(other), the_list.NextNumber.AVAILABLE)
                    invalid.unlink()
                    self.assertEqual(self.migrate(apply=True)[0], 0)
                    self.assertEqual(list_records.load(KEEPER.id, "L1").filed_exchanges[0].source_key, key)
                    second = the_list.exchange_reservation(other)
                    assert isinstance(second, the_list.ExchangeDestination)
                    self.assertGreater(second.destination.number, fresh.number)
                    _ = write_config_fixture(config, f"page.list.owner={KEEPER.id}\n")

    def test_the_source_scan_reads_only_its_own_rows(self) -> None:
        key = self.native("own-source", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        self.assertEqual(self.migrate(apply=True)[0], 0)
        linked = the_list.add(KEEPER.id, "Linked row", owner=OWNER.id, source="nate", changes={})
        for title in ("Other row", "Last row"):
            _ = the_list.add(KEEPER.id, title, owner=OWNER.id, source="nate", changes={})

        def found(source: str, **options: list_destination.ListDestination) -> list[int]:
            return sorted(row.item.number for row in the_list.scan_exchange_destinations(source, **options))

        self.assertEqual(found(key), [1])
        self.assertEqual(found(key, linked=list_destination.ListDestination(KEEPER.id, linked.number)), [1, linked.number])
        # A row can hold this key in another encoding, so the scan reads each row.
        self.assertEqual(the_list.exchange_naming("question/owner/a name.md"), ())
        self.assertEqual(found("question/owner/a name.md"), [1, 2, 3, 4])

    def test_the_source_scan_finds_a_key_in_an_encoded_link(self) -> None:
        key = self.native("encoded-source", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        self.assertEqual(self.migrate(apply=True)[0], 0)
        link = "https://console.example/console/review.html#jump=" + quote(key, safe="")
        named = the_list.add(KEEPER.id, "Row with an encoded link", owner=OWNER.id, source="nate", changes={"evidence": link})
        _ = the_list.add(KEEPER.id, "Other row", owner=OWNER.id, source="nate", changes={})
        saved = list_records.item_store(KEEPER.id).path(f"L{named.number}").read_text()
        self.assertNotIn(key, saved)
        naming = the_list.exchange_naming(key)
        self.assertEqual(naming, (key.rpartition("/")[2],))
        self.assertEqual(sorted(row.item.number for row in list_records.scan_list_records(naming=naming)), [1, named.number])

    def test_corrected_list_batch_uses_the_sequence_recovered_by_another_call(self) -> None:
        key = self.native("interrupted-batch", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        with patch.object(record_store.NumberedRecords, "finish_reserved_number",
                          side_effect=OSError("The counter write stopped.")):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        alias = list_records.folder(OWNER.id)
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(list_records.folder(KEEPER.id), target_is_directory=True)
        _ = write_config_fixture(self.root / "config" / "console.conf", f"page.list.owner={OWNER.id}\n")

        def draft(number: int) -> list_records.ListItem:
            return the_list._new_item(number, "Batch row", OWNER.id, OWNER.id, "nate", {})  # pyright: ignore[reportPrivateUsage]

        retired = replace(KEEPER, retirement=staff.RetiredProducer("claude:sonnet:high"))
        authority = staff.StaffSnapshot((ASKER, OWNER, retired))

        with patch.object(list_records, "scan_list_records", side_effect=AssertionError("Unexpected source scan.")):
            with self.assertRaisesRegex(list_records.ListError, "next available number is L2"):
                _ = the_list.add(OWNER.id, "Reserved", owner=OWNER.id, source="nate", changes={}, number=1)
            self.assertFalse((record_store.state_root() / ".list-exchange-allocation").exists())
            with self.assertRaisesRegex(list_records.ListError, "next available number is L2"):
                the_list.create_records(OWNER.id, (draft(1),))
            with self.assertRaisesRegex(list_records.ListError, "item numbers must be unique"):
                the_list.create_records(OWNER.id, (draft(2), draft(2)))
            with self.assertRaisesRegex(list_records.ListError, "L9: no list item"):
                the_list.create_records(OWNER.id, (replace(draft(2), related_to=(9,)),))
            with (patch.object(staff, "authority_snapshot", return_value=authority),
                  self.assertRaises(the_list.RetiredListProducer)):
                the_list.create_records(OWNER.id, (replace(draft(2), producer=KEEPER.id),))
            the_list.create_records(OWNER.id, (draft(2),))
        saved = list_destination.ListDestination(KEEPER.id, 1)
        self.assertEqual(the_list.exchange_reservation(key), the_list.ExchangeDestination(saved, True))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual([row.number for row in the_list.records(OWNER.id, include_closed=True)], [1, 2])
        for row in alias.glob("L*.md"):
            row.unlink()
        with self.assertRaisesRegex(list_records.ListError, "already has a number sequence"):
            the_list.create_records(OWNER.id, (draft(3),))

    def test_list_alias_shares_the_lock_destination_and_receipt(self) -> None:
        key = self.native("alias-question", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        with patch.object(the_list, "_save_exchange_reservation", side_effect=OSError("The reservation write stopped.")):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        old = list_records.folder(KEEPER.id)
        alias = list_records.folder(OWNER.id)
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.symlink_to(old, target_is_directory=True)
        config = self.root / "config" / "console.conf"
        _ = write_config_fixture(config, f"page.list.owner={OWNER.id}\n")
        acquired: list[Path] = []

        @contextmanager
        def no_second_lock(path: Path) -> Generator[object]:
            if path.resolve() == old / ".lock":
                self.assertFalse(acquired)
                acquired.append(path)
            with exclusive(path) as lock:
                yield lock

        with patch.object(record_store, "exclusive", side_effect=no_second_lock):
            extra = the_list.add(OWNER.id, "Another row", owner=OWNER.id, source="nate", changes={})
        self.assertEqual(extra.number, 2)
        self.assertEqual(acquired, [alias / ".lock"])

        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved = list_destination.ListDestination(KEEPER.id, 1)
        self.assertEqual(the_list.exchange_reservation(key), the_list.ExchangeDestination(saved, True))
        row = list_records.load(KEEPER.id, "L1")
        rows = list_records.scan_list_records()
        self.assertEqual(len(rows), 2)
        entries = list_page.records(include_closed=True)
        alias_entry, = (entry for entry in entries if entry.item.number == 1)
        self.assertEqual(alias_entry.keeper, OWNER.id)
        alias_destination = list_destination.ListDestination(alias_entry.keeper, row.number)
        self.assertEqual(the_list.confirmed_exchanges(key, alias_destination, row.filed_exchanges), set(row.filed_exchanges))
        with the_list.lock_exchange_source(key) as locked:
            receipt = locked.reservation.with_suffix(".saved")
            payload = receipt.read_bytes()
        self.assertTrue(payload.startswith(f"{KEEPER.id}/L1 ".encode()))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(receipt.read_bytes(), payload)
        item = next(card for card in review_items.read(self.review, members=MEMBERS) if card.key == key)
        self.assertTrue(review_items.on_list(item))

    def test_receipt_matches_the_key_and_scope_of_one_report(self) -> None:
        path = self.root / "proposal.md"
        request = f"r6-{'5' * 32}-proposal-{OWNER.id}"
        details = origin(request)
        saved = review_submissions.SavedSubmission(
            "P1", new_item_dialog.SubmissionKind.PROPOSAL, OWNER.id, request, details.request_digest, path, path,
            OWNER.id, Issue(path, {}), attachments=review_submissions.VerifiedAttachments(), details=details)
        key = review_items.submission_review_key(saved)
        first = list_records.ListReport(list_records.ReportKind.BUG, "bug/B1", "Check the width.", "first")
        later = list_records.ListReport(list_records.ReportKind.PROPOSAL, key, "Use a wider page.", saved.key)
        item = the_list.add(KEEPER.id, "Check the width", owner=OWNER.id, source="nate", changes={})
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        reservation = review_submissions.list_filing_reservation(saved)
        reservation.parent.mkdir(parents=True, exist_ok=True)
        _ = reservation.write_text(destination.encode())
        store = list_records.item_store(KEEPER.id)
        for reports, linked in (((first, later), True), ((later, first), True),
                                ((first, replace(later, evidence_key="new", original_evidence_key=key)), True),
                                ((replace(first, submission_scope=saved.key), replace(later, submission_scope="other")), False)):
            with self.subTest(reports=reports):
                the_list.save_item(store, replace(item, report=reports[0], later_reports=(reports[1],)))
                self.assertTrue(investigation.list_destination_has_submission(destination, saved.key))
                self.assertFalse(investigation.list_destination_has_submission(destination, "unknown"))
                with patch.object(list_records, "load", wraps=list_records.load) as loads:
                    receipt = review_actions.submission_list_receipt(saved, MEMBERS)
                self.assertEqual(loads.call_count, 1)
                self.assertEqual("list_url" in receipt, linked)

        record = self.registered_staff_question()
        question = replace(saved, id="Q1", kind=new_item_dialog.SubmissionKind.QUESTION,
                           path=record.path, original_path=record.path, record=record)
        question_key = review_items.submission_review_key(question)
        reservation = review_submissions.list_filing_reservation(question)
        reservation.parent.mkdir(parents=True, exist_ok=True)
        _ = reservation.write_text(destination.encode())
        change = list_records.ListReport(list_records.ReportKind.CHANGE, "sdlc/C1", "Keep the width.")
        the_list.save_item(store, replace(item, reviews=(question_key,), report=change))
        receipt = review_actions.submission_list_receipt(question, MEMBERS)
        self.assertEqual(receipt["list_url"], page_frame.STUDIO_PAGE_PATH +
                         page_frame.list_item_fragment(KEEPER.id, item.number))

    def test_moved_report_matches_the_kind_of_the_selected_report(self) -> None:
        key = self.native("moved", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                           "review_log": encode((ReviewLog(START, "nate", "moved to List item 1"),))})
        card = self.review_card(key)
        item = the_list.add(KEEPER.id, "Choose a plan", owner=OWNER.id, source="nate", changes={})
        question = list_records.ListReport(list_records.ReportKind.QUESTION, "renamed", "Which plan?")
        bug = list_records.ListReport(list_records.ReportKind.BUG, key, "The page closed.")
        for first, later, linked in (
                (replace(question, submission_scope=key), (), True),
                (replace(question, original_evidence_key=key), (), True),
                (bug, (question,), False),
                (question, (bug,), False),
                (replace(bug, evidence_key="B1"), (replace(question, submission_scope=key),), True)):
            with self.subTest(first=first, later=later):
                saved = replace(item, report=first, later_reports=later)
                the_list.save_item(list_records.item_store(KEEPER.id), saved)
                row = the_list.read_review_handoff(KEEPER.id, item.id, user_zone())
                rows = answer_sources.ReviewHandoffRows(reports=(row,))
                result = answer_sources.apply_review_handoff(card, key, rows, user_zone(), MEMBERS, None)
                self.assertEqual(review_items.on_list(result), linked)

    def test_moved_question_requires_a_readable_report_for_its_source(self) -> None:
        key = self.native("moved-question", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                                           "review_log": encode((ReviewLog(START, "nate", "moved to List item 1"),))})
        unrelated = self.native("unrelated-question", {"since": FILED, "text": "Another question",
                                                       "question": "Which result?"})
        report = list_records.ListReport(list_records.ReportKind.QUESTION, key, "Choose a plan")
        destination = the_list.file_report(KEEPER.id, report, "Choose a plan", owner=OWNER.id,
                                           producer=OWNER.id, unit="", source="nate")
        row = list_records.folder(destination.keeper) / f"L{destination.number}.md"
        record = row.read_text()
        _ = change_page.console_folder(self.review)
        cache = review_page.ReviewSnapshotCache(self.review, start_worker=False)
        self.addCleanup(cache.close)
        repaired = cache.get()
        self.assertNotIn(key, {entry["key"] for entry in repaired.entries})
        self.assertIn(row, repaired.source_stamps)

        read_handoff = the_list.read_review_handoff

        def unreadable(keeper: staff.StaffId, identity: str, zone: ZoneInfo, *,
                       exchange_keys: Collection[str] = (), sources: list[Path] | None = None,
                       projection_limit: int | None = None) -> the_list.ReviewHandoffRow:
            if (keeper, identity) == (destination.keeper, row.stem):
                raise PermissionError("The List row is unreadable.")
            return read_handoff(keeper, identity, zone, exchange_keys=exchange_keys, sources=sources,
                                projection_limit=projection_limit)

        for fault in ("missing", "invalid", "unreadable", "broken link", "wrong source", "wrong kind"):
            with self.subTest(fault=fault):
                match fault:
                    case "missing":
                        row.unlink()
                    case "invalid":
                        _ = row.write_text("Invalid row.")
                    case "broken link":
                        row.unlink()
                        row.symlink_to(self.root / "missing-row")
                    case "wrong source":
                        _ = row.write_text(record.replace(key, unrelated))
                    case "wrong kind":
                        _ = row.write_text(record.replace(r'\"Question\"', r'\"Proposal\"'))
                    case "unreadable":
                        pass
                read = (patch.object(the_list, "read_review_handoff", side_effect=unreadable)
                        if fault == "unreadable" else nullcontext())
                with read:
                    opened = review_items.read(self.review, members=MEMBERS, show="open")
                    self.assertEqual({card.key for card in opened}, {key, unrelated})
                    changed, item = cache.publish_record(repaired, key, members=MEMBERS)
                    assert isinstance(item, review_items.ReviewItem)
                    self.assertFalse(review_items.on_list(item))
                    self.assertIn(b"Choose a plan", changed.body(key))
                    fresh = review_page.build_snapshot(self.review)
                    self.assertTrue({key, unrelated}.issubset(entry["key"] for entry in fresh.entries))
                if row.is_symlink():
                    row.unlink()
                _ = row.write_text(record)
                repaired, item = cache.publish_record(changed, key, members=MEMBERS)
                assert isinstance(item, review_items.ReviewItem)
                self.assertTrue(review_items.on_list(item))
                self.assertNotIn(key, {entry["key"] for entry in repaired.entries})

    def test_closed_moved_question_returns_to_review_when_its_report_disappears(self) -> None:
        key = self.native("closed-moved", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                                          "review_log": encode((ReviewLog(START, "nate", "moved to List item 1"),))},
                          status="closed")
        report = list_records.ListReport(list_records.ReportKind.QUESTION, key, "Choose a plan")
        destination = the_list.file_report(KEEPER.id, report, "Choose a plan", owner=OWNER.id, producer=OWNER.id,
                                           unit="", source="nate")
        _ = change_page.console_folder(self.review)
        snapshot = review_page.build_snapshot(self.review)
        self.assertNotIn(key, {entry["key"] for entry in snapshot.entries})
        row = list_records.folder(destination.keeper) / f"L{destination.number}.md"
        saved = row.read_bytes()
        row.unlink()
        snapshot = review_page.build_snapshot(self.review)
        item, = (entry for entry in snapshot.entries if entry["key"] == key)
        self.assertIs(item["state"], review_items.ReviewState.DONE)
        _ = row.write_bytes(saved)
        self.assertNotIn(key, {entry["key"] for entry in review_page.build_snapshot(self.review).entries})

    def test_showrunner_and_unit_ask_use_the_list_without_question_notes(self) -> None:
        doc = self.root / "production.md"
        _ = doc.write_text("# Example\n")
        parent = replace(ASKER, doc=staff.LiveDoc(local_machine(), doc))
        unit = replace(member(4, "unit", "layout"), parent=staff.ReportsTo(parent.id))
        members = staff.StaffSnapshot((parent, unit, KEEPER))
        production = Production(doc, parent.name, "main", self.root, self.root / "log.md", user_zone(), parent)
        with (staff.supplied_snapshot(members), redirect_stdout(io.StringIO()),
              patch.object(review, "review_question", return_value=review.QuestionAccepted("Which plan?"))):
            for sender, reference in ((parent, ""), (unit, unit.id)):
                parts = update_registration.QuestionParts(ask="Which plan?", context="", items=[], recommend="", choices=[])
                update_registration.ask(production, "Choose a plan for " + sender.name, parts, reference,
                    update_registration.Ranking(), identities=update_registration.QuestionStaff.for_record(members))
        saved = update_registration.question_records_for_document(doc, update_registration.QuestionStaff.for_record(members))
        self.assertEqual({question.asker for question in saved}, {unit.id, parent.id})
        self.assertEqual({question.path.name for question in saved}, {"L1.md", "L2.md"})
        self.assertFalse(list(record_store.default_question_folder(parent.id).glob("*.md")))

    def test_old_number_finds_a_reply_target_without_a_list_item(self) -> None:
        key = self.native("legacy", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q19", "followup": {"text": "How long?", "sent": "2026-11-24T15:00", "recipient": OWNER.id}})
        target = review_items.read_reply_target(self.review, f"{OWNER.name}/Q19", MEMBERS)
        self.assertEqual(target.key, key)
        assert isinstance(target.source, review_items.QuestionSource)
        self.assertEqual(the_list.records(KEEPER.id), [])
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            update_registration.reply_record(target.source.record, "Two minutes.", OWNER.name,
                                              identities=update_registration.QuestionStaff.for_record(MEMBERS))
        item, = the_list.records(KEEPER.id)
        assert item.conversation is not None
        self.assertEqual(item.conversation.messages[-1].words, "Two minutes.")

    def test_old_number_finds_a_reply_target_after_filing(self) -> None:
        key = self.native("legacy", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q19", "followup": {"text": "How long?", "sent": "2026-11-24T15:00", "recipient": OWNER.id}})
        target = review_items.read_reply_target(self.review, f"{OWNER.name}/Q19", MEMBERS)
        self.assertEqual(target.key, key)
        assert isinstance(target.source, review_items.QuestionSource)
        answer_sources.file_saved_question(target.source.record, MEMBERS)
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            update_registration.reply_record(target.source.record, "Two minutes.", OWNER.name,
                                              identities=update_registration.QuestionStaff.for_record(MEMBERS))
        item, = the_list.records(KEEPER.id)
        assert item.conversation is not None
        self.assertEqual(item.conversation.messages[-1].words, "Two minutes.")

    def registered_staff_question(self) -> update_registration.QuestionRecord:
        entry = update_registration.OutstandingItem(since=FILED, text="Choose a plan", question="Which plan?",
                                                    asked_by=OWNER.id)
        update_registration.store_questions(update_registration.ProducerQuestions(OWNER), [entry],
            update_registration.QuestionStaff.for_record(MEMBERS), last=(entry,))
        saved = update_registration.numbered_question(OWNER.id, "Q1")
        assert saved is not None
        return saved

    def test_staff_withdraw_retires_the_notice_without_a_second_list_lock(self) -> None:
        saved = self.registered_staff_question()
        with patch("scripts.notify.question_pushes.answer_saved") as retire:
            update_registration.withdraw(update_registration.ProducerQuestions(OWNER), saved.item["text"])
        retire.assert_called_once_with(saved.path)
        self.assertEqual(update_registration.read_question_record(saved.path, OWNER.id).status, "closed")

    def test_queue_answer_saves_the_words_on_the_list(self) -> None:
        _ = write_config_fixture(self.root / "config/send.conf")
        saved = self.registered_staff_question()
        question = change_browser.WaitingQuestion(review_items.question_record_key(saved), OWNER.name,
                                                   saved, OWNER, OWNER.id, OWNER.name)
        _ = change_browser.submit_question(question, "answer", "Plan A.", change_page.DeliveryStatus(self.review))
        row = list_records.load(KEEPER.id, saved.path.stem)
        assert row.conversation is not None
        self.assertEqual(row.conversation.replies()[row.conversation.first].words, "Plan A.")

        subject = list_records.FoundWork("Fix the runner", "The runner skips tests.", "The runner runs all tests.",
                                         list_records.ItemType.BUG, list_records.FoundWorkAnswer.QUEUE,
                                         "The release needs all tests.")
        folder = list_records.folder(KEEPER.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        write = record_store.NumberedRecords.write

        def interrupt(store: record_store.NumberedRecords, key: str, fields: Mapping[str, str], body: str) -> None:
            if store.folder() == folder and key != parent.id:
                raise OSError("Interrupted child write")
            write(store, key, fields, body)

        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                record = self.cut_native_question("stopped" if stopped else "ordinary")
                answer_sources.file_saved_question(record, MEMBERS)
                target = answer_sources.filed_question_row(record)
                assert target is not None
                parent = target.item
                work = the_list.found_work(KEEPER.id, parent.id, ASKER, subject, request="found")
                before = set(folder.glob("L*.md"))
                choice = list_records.FoundWorkAnswer.QUEUE
                if stopped:
                    with (patch.object(record_store.NumberedRecords, "write", interrupt),
                          self.assertRaisesRegex(OSError, "Interrupted child write")):
                        _ = the_list.answer_question(KEEPER.id, parent.id, work.question_id, choice, "Use Studio.", "queue")
                question = change_browser.WaitingQuestion(review_items.question_record_key(record), OWNER.name,
                                                          record, OWNER, OWNER.id, ASKER.name)
                route = change_browser.question_route(record, MEMBERS)
                with update_registration.outstanding_lock(update_registration.outstanding_path_for_owner(record.owner)):
                    if stopped:
                        _ = change_browser.save_checked_queue_outcome(route, question, "answer", "Plan A.", ASKER.id)
                        self.assertEqual(list_records.load(KEEPER.id, parent.id).agent_questions, (work,))
                    else:
                        _ = change_browser.submit_question(question, "answer", "Plan A.", change_page.DeliveryStatus(self.review),
                                                           route=route)
                closed = list_records.load(KEEPER.id, parent.id)
                self.assertIs(closed.state, list_records.ItemState.CLOSED)
                agent_question, = closed.agent_questions
                if stopped:
                    child, = set(folder.glob("L*.md")) - before
                    answer = agent_question.status
                    assert isinstance(answer, list_records.AgentQuestionAnswer)
                    self.assertEqual((answer.answer, answer.words, f"L{answer.number}"), (choice, "Use Studio.", child.stem))
                else:
                    self.assertIsInstance(agent_question.status, list_records.AgentQuestionWithdrawal)

    def test_staff_question_starts_on_the_list_and_keeps_the_reply_number(self) -> None:
        entry = update_registration.OutstandingItem(since=FILED, text="Choose a plan", question="Which plan?",
                                                     asked_by=OWNER.id)
        update_registration.store_questions(update_registration.ProducerQuestions(OWNER), [entry],
            update_registration.QuestionStaff.for_record(MEMBERS), last=(entry,))
        item, = the_list.records(KEEPER.id)
        assert item.conversation is not None
        self.assertEqual([message.words for message in item.conversation.messages], ["Which plan?"])
        saved = update_registration.numbered_question(OWNER.id, "Q1")
        assert saved is not None
        self.assertEqual(saved.path, list_records.item_store(KEEPER.id).path(item.id))
        push = push_reference.admission_reference("decision.choices", str(saved.path))
        assert push["kind"] == "question"
        self.assertEqual(push["since"], FILED)
        self.assertFalse(list(record_store.default_question_folder(OWNER.id).glob("*.md")))
        target = review_items.read_reply_target(self.review, f"{OWNER.name}/Q1", MEMBERS)
        self.assertEqual(target.key, update_registration.staff_question_source_key(saved))
        action = review_actions.list_question_action(saved, "answer", "Plan A.", change_page.DeliveryStatus(self.review),
                                                      OWNER.id, request="", verify_revision=lambda: None)
        self.assertIsNotNone(action)
        result = list_records.load(KEEPER.id, item.id)
        assert result.conversation is not None
        self.assertEqual(result.conversation.replies()[result.conversation.first].words, "Plan A.")
        with self.assertRaisesRegex(ValueError, "closed"):
            _ = push_reference.admission_reference("decision.choices", str(saved.path))

    def studio_record(self) -> update_registration.QuestionRecord:
        request = f"r6-{'7' * 32}-question-{OWNER.id}"
        submission = origin(request)
        parts = update_registration.QuestionParts(ask="Which plan?", context="", items=[], recommend="", choices=[])
        return update_registration._file_question(  # pyright: ignore[reportPrivateUsage]
            update_registration.QuestionRecord(record_store.default_question_folder(OWNER.id) / "sent.md",
                OWNER.id, OWNER.id, {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                "asked_by": OWNER.id, "parts": parts, "followup": {"text": "Which plan?", "sent": FILED},
                "review_submission": new_item_dialog.stored_submission(submission)}, "open"))

    def test_review_answer_during_list_close_keeps_both_writes(self) -> None:
        record = self.registered_staff_question()
        path = update_registration.outstanding_path_for_owner(record.owner)
        status = change_page.DeliveryStatus(self.review)
        attempted = Event()
        closer = current_thread()
        lock = update_registration.outstanding_lock

        @contextmanager
        def observe(target: Path, *, existing_only: bool = False, wait: bool = True) -> Generator[None]:
            if target == path and current_thread() is not closer:
                attempted.set()
            with lock(target, existing_only=existing_only, wait=wait):
                yield

        def answer() -> None:
            saved = review_actions.list_question_action(record, "answer", "Plan A.", status, OWNER.id,
                                                        request="answer", verify_revision=lambda: None)
            self.assertIsNotNone(saved)

        with patch.object(update_registration, "outstanding_lock", observe), ThreadPoolExecutor(1) as pool:
            with lock(path):
                pending = pool.submit(answer)
                pending.add_done_callback(lambda _: attempted.set())
                self.assertTrue(attempted.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(pending.done(), "Review finished while the closer held the owner lock.")
                _ = the_list.close(KEEPER.id, record.path.stem, "Resolved.", source=OWNER.name,
                                   assigned_to=the_list.ListCloseCaller(OWNER, False))
            pending.result(timeout=TEST_HANG_GUARD_SECS)
        row = list_records.load_question_item(record.path)
        self.assertEqual((row.state, row.closing_words), (list_records.ItemState.CLOSED, "Resolved."))
        assert row.conversation is not None
        self.assertEqual(row.conversation.replies()[row.conversation.first].words, "Plan A.")

    def test_link_during_staff_question_close_releases_the_destination(self) -> None:
        record = self.registered_staff_question()
        identity = record.path.stem
        original = update_registration.filed_staff_question_lock
        key = "review-during-close"

        @contextmanager
        def link_during_close(owner: staff.StaffId, filename: str) -> Generator[None]:
            with original(owner, filename):
                linking = pool.submit(the_list.link, KEEPER.id, identity, (key,), source="test")
                with self.assertRaises(BlockingIOError) as busy:
                    _ = linking.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(str(busy.exception),
                                 f"{identity}: another writer holds the question lock for {owner}. Run the command again.")
                yield

        with (ThreadPoolExecutor(1) as pool,
              patch.object(update_registration, "filed_staff_question_lock", side_effect=link_during_close) as closing):
            item = the_list.close(KEEPER.id, identity, "Resolved.", source=OWNER.name,
                                  assigned_to=the_list.ListCloseCaller(OWNER, False))
        closing.assert_called_once()
        self.assertEqual(item.closing_words, "Resolved.")
        self.assertNotIn(key, list_records.load_question_item(record.path).reviews)

    def test_damaged_registration_names_the_list_item(self) -> None:
        record = self.registered_staff_question()
        store = list_records.question_store(record.path)
        identity = record.path.stem
        fields, body = store.read(identity)
        fields["question_registration"] = json.dumps(["bad/owner", "open", {"since": FILED}])
        store.write(identity, fields, body)
        with self.assertRaises(list_records.ListError) as failure:
            _ = the_list.link(KEEPER.id, identity, ("review",), source="test")
        self.assertEqual(str(failure.exception), f"{identity}: invalid List question registration.")

    def test_direct_owner_lock_request_under_the_list_lock_names_the_busy_owner(self) -> None:
        path = update_registration.outstanding_path_for_owner(OWNER.id)

        def request_owner() -> None:
            with list_records.item_store(KEEPER.id).locked(), update_registration.outstanding_lock(path):
                self.fail("The second writer acquired the busy owner lock.")

        with ThreadPoolExecutor(1) as pool:
            with update_registration.outstanding_lock(path):
                request = pool.submit(request_owner)
                with self.assertRaises(record_store.QuestionOwnerLockBusy) as busy:
                    request.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(str(busy.exception),
                         f"another writer holds the question lock for {OWNER.id}. Run the command again.")

    def test_busy_question_owner_prevents_evidence_write_and_names_the_item_and_its_owner(self) -> None:
        record = self.registered_staff_question()
        identity = record.path.stem
        before = record.path.read_bytes()
        path = update_registration.outstanding_path_for_owner(record.owner)
        with ThreadPoolExecutor(1) as pool:
            with update_registration.outstanding_lock(path):
                writing = pool.submit(the_list.refresh_evidence, KEEPER.id, identity, "New evidence.")
                with self.assertRaises(record_store.QuestionOwnerLockBusy) as busy:
                    _ = writing.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(str(busy.exception),
                         f"{identity}: another writer holds the question lock for {record.owner}. Run the command again.")
        self.assertEqual(record.path.read_bytes(), before)
        saved = the_list.refresh_evidence(KEEPER.id, identity, "New evidence.")
        self.assertEqual(saved.evidence, "New evidence.")

    def test_registered_close(self) -> None:
        from scripts.lib.file_lock import wait_limit
        saved = self.registered_staff_question()
        with wait_limit(2):
            row = the_list.close(KEEPER.id, saved.path.stem, "Resolved.", source=OWNER.name,
                                 assigned_to=the_list.ListCloseCaller(OWNER, False))
        self.assertEqual(row.closing_words, "Resolved.")
        self.assertEqual(update_registration.read_question_record(saved.path, OWNER.id).status, "closed")

    def two_asks(self, first: str) -> update_registration.QuestionRecord:
        record = self.registered_staff_question()
        for request, words in (("first", first), ("second", "How long?")):
            self.assertIsNotNone(the_list.save_message(KEEPER.id, record.path.stem, sender=list_exchange.Nate.USER,
                action=list_exchange.ConversationAction.ASK, words=words, request=request, recipient=OWNER.id))
        return record

    def test_identical_asks(self) -> None:
        record = self.two_asks("How long?")
        self.assertTrue(answer_sources.save_source_reply(record, MEMBERS, words="Two minutes.",
                                                         question_id="Q1", prompt="How long?"))
        conversation = list_records.load_question_item(record.path).conversation
        assert conversation is not None
        self.assertEqual(tuple(conversation.replies()), ("Q1",))

    def test_read_retry(self) -> None:
        record = self.two_asks("How much?")
        scope = update_registration.ProducerQuestions(OWNER)
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            update_registration.reply(scope, record.item["text"], "Two minutes.")
            _ = the_list.mark_read(KEEPER.id, record.path.stem, source=list_records.PAGE_SOURCE,
                                   page_request=list_records.PageRequest("ack", "read", "Thanks."))
            update_registration.reply(scope, record.item["text"], "Two minutes.")
        conversation = list_records.load_question_item(record.path).conversation
        assert conversation is not None
        self.assertEqual(tuple(conversation.replies()), ("Q2",))

    def test_repeat_after_two_replies_keeps_the_first_ask_open(self) -> None:
        record = self.two_asks("How much?")
        _ = the_list.save_message(KEEPER.id, record.path.stem, sender=list_exchange.Nate.USER,
            action=list_exchange.ConversationAction.ASK, words="Which day?", request="third", recipient=OWNER.id)
        scope = update_registration.ProducerQuestions(OWNER)
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            update_registration.reply(scope, record.item["text"], "Monday.")
            update_registration.reply(scope, record.item["text"], "Two minutes.")
            before = record.path.read_bytes()
            update_registration.reply(scope, record.item["text"], "Two minutes.")
        self.assertEqual(record.path.read_bytes(), before)
        self.assertEqual(update_registration.read_question_record(record.path).pending_id, "Q1")
        sent = self.studio_record()
        sent_before = sent.path.read_bytes()
        key = update_registration.ByQuestionKey(update_registration.open_item_key(record))
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            with self.assertRaises(update_registration.RegistrationFailure):
                update_registration.reply(scope, record.item["text"], "Ten dollars.")
            update_registration.reply(scope, key, "Ten dollars.")
            update_registration.mark_important(scope, key)
            current = update_registration.read_question_record(record.path)
            self.assertEqual(current.item.get("urgency"), "user")
            _ = update_registration.followup(scope, key, "Which day?")
            update_registration.reply(scope, key, "Monday.")
            current = update_registration.read_question_record(record.path)
            self.assertFalse(current.pending_id)
            with patch("scripts.notify.question_pushes.answer_saved") as retire:
                update_registration.withdraw(scope, key)
            retire.assert_called_once_with(record.path)
        self.assertEqual(sent.path.read_bytes(), sent_before)
        self.assertEqual(update_registration.read_question_record(record.path).status, "closed")

    def test_ambiguous_repeat_requires_an_ask_id(self) -> None:
        record = self.two_asks("How much?")
        _ = the_list.save_message(KEEPER.id, record.path.stem, sender=list_exchange.Nate.USER,
            action=list_exchange.ConversationAction.ASK, words="Which day?", request="third", recipient=OWNER.id)
        for identity, prompt in (("Q3", "Which day?"), ("Q2", "How long?")):
            self.assertTrue(answer_sources.save_source_reply(record, MEMBERS, words="Unknown.",
                                                             question_id=identity, prompt=prompt))
        before = record.path.read_bytes()
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(update_registration.RegistrationFailure, "Ask ID"):
                update_registration.reply(update_registration.ProducerQuestions(OWNER), record.item["text"], "Unknown.")
            update_registration.reply_record(record, "Unknown.", OWNER.name,
                identities=update_registration.QuestionStaff.for_record(MEMBERS), question_id="Q2")
        self.assertEqual(record.path.read_bytes(), before)

    def interrupted_publication(self) -> tuple[update_registration.QuestionRecord, Path]:
        with patch.object(record_store, "list_keeper", return_value=None):
            record = self.studio_record()
        link = update_registration.question_link(record)
        private = record.path.read_bytes()
        target = link.read_bytes()
        the_list.allocate_saved_question(record, MEMBERS)
        public, = update_registration.list_question_paths(OWNER.id)
        # Restore the state after publication and before the link write.
        _ = record.path.write_bytes(private)
        _ = link.write_bytes(target)
        return record, public

    def test_retry_merges_private_reply_with_public_ask(self) -> None:
        record, public = self.interrupted_publication()
        assert "review_submission" in record.item
        request = new_item_dialog.read_submission(record.item["review_submission"]).request_id
        _ = the_list.save_message(KEEPER.id, public.stem, sender=list_exchange.Nate.USER,
            action=list_exchange.ConversationAction.ASK, words="Which day?", request="next", recipient=OWNER.id)
        self.assertTrue(answer_sources.save_source_reply(record, MEMBERS, words="Plan A.",
                                                         question_id=request, prompt="Which plan?"))
        the_list.allocate_saved_question(record, MEMBERS)
        item = list_records.load_question_item(public)
        assert item.conversation is not None
        self.assertEqual([message.words for message in item.conversation.messages],
                         ["Which plan?", "Which day?", "Plan A."])
        self.assertEqual(item.conversation.replies()[item.conversation.first].words, "Plan A.")
        self.assertEqual(update_registration.read_question_record(public).pending_id, "Q1")

    def test_retry_preserves_the_public_reply_before_the_link_changes(self) -> None:
        record, public = self.interrupted_publication()
        item = list_records.load_question_item(public)
        assert item.conversation is not None
        _ = the_list.save_message(KEEPER.id, item.id, sender=OWNER.id, action=list_exchange.ConversationAction.REPLY,
                                  words="Plan A.", reply_to=item.conversation.first, request="public-reply")
        before = public.read_bytes()
        the_list.allocate_saved_question(record, MEMBERS)
        self.assertEqual(public.read_bytes(), before)
        self.assertEqual(list(update_registration.list_question_paths(OWNER.id)), [public])
        self.assertFalse(record.path.exists())

    def test_invalid_registration_does_not_stop_private_recovery(self) -> None:
        with patch.object(record_store, "list_keeper", return_value=None):
            record = self.studio_record()
        bad = record.path.with_name("Q999.md")
        fields, body = list_records.question_store(record.path).read("L" + record.path.stem[1:])
        fields["id"] = "L999"
        fields["number"] = "999"
        fields["question_registration"] = json.dumps([OWNER.id, "open", {"asked_by": OWNER.id}])
        list_records.question_store(bad).write("L999", fields, body)
        with (patch.object(Path, "glob", return_value=iter((bad, record.path))),
              redirect_stderr(io.StringIO()) as errors):
            review_actions.recover_submission_deliveries(change_page.DeliveryStatus(self.review), "/review")
        self.assertIn(str(bad), errors.getvalue())
        self.assertIn("invalid question registration", errors.getvalue())
        self.assertFalse(record.path.exists())
        self.assertEqual(len(list(the_list.records(KEEPER.id))), 1)

    def test_keeper_returns(self) -> None:
        with patch.object(record_store, "list_keeper", return_value=None):
            record = self.studio_record()
            assert "review_submission" in record.item
            request = new_item_dialog.read_submission(record.item["review_submission"]).request_id
            self.assertTrue(answer_sources.save_source_reply(record, MEMBERS, words="Plan A.",
                                                             question_id=request, prompt="Which plan?"))
        for _ in range(2):
            review_actions.recover_submission_deliveries(change_page.DeliveryStatus(self.review), "/review")
        item, = the_list.records(KEEPER.id)
        self.assertFalse(record.path.exists())
        self.assertEqual(list(update_registration.list_question_paths(OWNER.id)), [list_records.item_store(KEEPER.id).path(item.id)])
        assert item.conversation is not None
        self.assertEqual([message.words for message in item.conversation.messages], ["Which plan?", "Plan A."])

    def test_studio_creates_one_list_item_and_scoped_reply(self) -> None:
        saved = self.studio_record()
        assert "review_submission" in saved.item
        request = new_item_dialog.read_submission(saved.item["review_submission"]).request_id
        item, = the_list.records(KEEPER.id)
        self.assertEqual(saved.path, list_records.item_store(KEEPER.id).path(item.id))
        self.assertFalse(list(record_store.default_question_folder(OWNER.id).glob("*.md")))
        self.assertTrue(answer_sources.save_source_reply(saved, MEMBERS, words="Plan A.", question_id=request,
                                                         prompt="Which plan?"))
        current = list_records.load(KEEPER.id, item.id)
        assert current.conversation is not None
        self.assertEqual([message.words for message in current.conversation.messages], ["Which plan?", "Plan A."])
        current_record = update_registration.read_review_question(saved.path, OWNER.id)
        self.assertNotIn("followup", current_record.item)
        update_registration.review_sent_question(current_record, update_registration.ProducerQuestions(OWNER), "read", "")
        self.assertEqual(update_registration.read_review_question(saved.path, OWNER.id).status, "closed")

    def test_list_ask_accepts_the_original_staff_reply_command(self) -> None:
        scope = update_registration.ProducerQuestions(OWNER)
        entry = update_registration.OutstandingItem(since=FILED, text="Choose a plan", question="Which plan?",
                                                     asked_by=OWNER.id)
        update_registration.store_questions(scope, [entry], update_registration.QuestionStaff.for_record(MEMBERS),
                                            last=(entry,))
        item, = the_list.records(KEEPER.id)
        saved = update_registration.numbered_question(OWNER.id, "Q1")
        assert saved is not None
        first = review_actions.list_question_action(saved, "question", "What is the cost?",
            change_page.DeliveryStatus(self.review), OWNER.id, request="review-ask", verify_revision=lambda: None)
        assert first is not None
        send = first[0]
        if isinstance(send, change_page.PageQuestionSend) and isinstance(send.job, change_page.QuestionJob):
            send.job.release()
        delivery = list_question_delivery.ask_question(KEEPER.id, item.id,
            list_records.PageRequest("ask-again", "question", "How long?"), change_page.DeliveryStatus(self.review))
        if isinstance(delivery, change_page.PageQuestionSend) and isinstance(delivery.job, change_page.QuestionJob):
            delivery.job.release()
        with accepting_console_text(), redirect_stdout(io.StringIO()):
            update_registration.reply(scope, entry["text"], "Two minutes.")
            update_registration.reply(scope, entry["text"], "Two minutes.")
        current = list_records.load(KEEPER.id, item.id)
        assert current.conversation is not None
        _, earlier, prompt, reply = current.conversation.messages
        self.assertNotIn(earlier.id, current.conversation.replies())
        self.assertEqual((reply.reply_to, reply.words), (prompt.id, "Two minutes."))

    def test_the_list_answer_command_replies_to_a_question_on_a_staff_question(self) -> None:
        """List 5816: nate asks about a question of staff. The List command answers him with the ID in the order."""
        saved = self.registered_staff_question()
        asked = review_actions.list_question_action(saved, "question", "What is the cost?",
            change_page.DeliveryStatus(self.review), OWNER.id, request="review-ask", verify_revision=lambda: None)
        assert asked is not None
        send = asked[0]
        if isinstance(send, change_page.PageQuestionSend) and isinstance(send.job, change_page.QuestionJob):
            send.job.release()
        item, = the_list.records(KEEPER.id)
        question, = item.questions
        self.assertEqual(the_list.waiting_native_questions(item), ())
        with (patch.object(staff, "caller_identity", return_value=OWNER.current_session), accepting_console_text(),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(the_list.main(["answer", item.id, "--question", question.question_id,
                                            "--text", "It costs nothing."]), 0, errors.getvalue())
        current = list_records.load(KEEPER.id, item.id)
        assert current.conversation is not None
        _, prompt, reply = current.conversation.messages
        self.assertEqual((prompt.words, reply.reply_to, reply.words), ("What is the cost?", prompt.id, "It costs nothing."))
        self.assertEqual(the_list.open_question_ids(current), set())

    def test_keyed_staff_ask_retry_files_the_existing_question(self) -> None:
        request = reply_proofs.StaffQuestionRequestKey("the-same-request")
        key = self.native("keyed", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                                    "review_id": "Q1"})
        identity = reply_proofs.StaffQuestionIdentity(OWNER.id, "Q1")
        with reply_proofs.publishing(identity, reply_proofs.NoteProof(request=request)):
            pass
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]
        saved, = update_registration.selected_question_records([path], (), None)
        scope = update_registration.ProducerQuestions(OWNER)
        parts = update_registration.QuestionParts(ask="Which plan?", context="", items=[], recommend="", choices=[])
        with patch.object(update_registration, "keyed_question", return_value=saved):
            result = update_registration.ask(scope, saved.item["text"], parts, "", update_registration.Ranking(),
                identities=update_registration.QuestionStaff.for_record(MEMBERS),
                outgoing=update_registration.KeyedStaffQuestion(request))
        self.assertEqual(result, saved)
        item, = the_list.records(KEEPER.id)
        self.assertEqual(item.filed_exchanges[0].source_key, key)

    def change_with_log(self, log: tuple[ReviewLog, ...],
                        question: delivery_state.OpenQuestion | delivery_state.AnsweredQuestion) -> review_items.ReviewItem:
        path = self.root / "changes" / "change-review - fixture.md"
        assignment = change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(ASKER.id, ASKER.name),
                                                    path.with_name("production.md"))
        slots = delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery(), question)
        source = review_items.ChangeSource(path, {"Review log": encode(log)}, assignment, slots)
        return review_items.ReviewItem("fixture/C1", "C1", review_items.ReviewType.CHANGE, ASKER.id, ASKER.id,
            "Check the result", review_items.ReviewState.OPEN, review_items.ReviewTimes(START, SECOND_REPLY),
            log, ("works", "not works"), source, answer_time=SECOND_REPLY)

    def test_change_handoff_requires_the_keyed_fault_or_validation_attempt(self) -> None:
        item = the_list.add(KEEPER.id, "Check the switch", owner=OWNER.id, source="nate", changes={})
        marker = ReviewLog(START, "nate", f"moved to List item {item.number}")
        card = self.change_with_log((marker,), delivery_state.OpenQuestion("q", "Which switch?", delivery_state.NoDelivery()))
        assert isinstance(card.source, review_items.ChangeSource)
        source = card.source
        list_settings.write_routes(list_records.folder(KEEPER.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        publication = list_records.ListReport(list_records.ReportKind.CHANGE, card.key, "A blue switch.")
        validation = list_records.ListReport(list_records.ReportKind.VALIDATION, card.key, "Check the switch.")
        for key, verdict, attempt, linked in (
                (card.key, "", "", False), (card.key, "works", "", False),
                ("fixture/C2", "not works", "", False), (card.key, "not works", "", True),
                (card.key, "", "earlier", False), (card.key, "", "current", True)):
            with self.subTest(key=key, verdict=verdict, attempt=attempt):
                details: new_records.ChangeDetails = {
                    "listing": source.path.name, "merge": "", "live": "", "check": "Try the switch.", "image": "",
                    "production": "", "producer": "", "from_record": True, "request": "", "urgency": ""}
                current = card
                if verdict:
                    details["verdict"] = {"words": verdict, "date": "2026-12-20"}
                if attempt:
                    details["validation"] = {"attempt": attempt}
                    slots = replace(source.slots, validation=delivery_state.ValidationRequested("current", ""))
                    current = replace(card, source=replace(source, slots=slots))
                saved = replace(item, report=replace(publication, evidence_key=key, submission_scope=card.key),
                                later_reports=(validation,) if attempt else (), record_details={key: details})
                the_list.save_item(list_records.item_store(KEEPER.id), saved)
                row = the_list.read_review_handoff(KEEPER.id, saved.id, user_zone())
                rows = answer_sources.ReviewHandoffRows(reports=(row,))
                result = answer_sources.apply_review_handoff(current, card.key, rows, user_zone(), MEMBERS, None)
                self.assertEqual(review_items.on_list(result), linked)

    def test_reply_uses_its_exchange_id_and_saved_author_after_owner_changes(self) -> None:
        first_id = "first"
        log = (ReviewLog(START, "nate", "question: Which plan?", first_id),
               ReviewLog(SECOND_ASK, "nate", "question: How long?", "second"),
               ReviewLog(SECOND_REPLY, OWNER.name, "Answer: Use plan A.", question_path.answer_log_id(first_id)))
        item = self.change_with_log(log, delivery_state.OpenQuestion("second", "How long?", delivery_state.NoDelivery()))
        _ = (self.root / "config" / "producer_map.conf").write_text(f"{OWNER.id}={OWNER.id}\n")
        with patch.object(review_items, "read_current", return_value=item):
            answer_sources.file_saved_review(item, MEMBERS)
        row, = the_list.records(KEEPER.id)
        exchange, = row.filed_exchanges
        self.assertEqual((exchange.exchange_id, exchange.question, row.owner, row.producer),
                         ("question:first", "Which plan?", OWNER.id, OWNER.id))

    def test_legacy_change_reply_uses_the_saved_slot_question(self) -> None:
        log = (ReviewLog(START, "nate", "question: An older question?"),
               ReviewLog(SECOND_ASK, "nate", "question: Which side?", "saved"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The east side."))
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The west side."))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, source=replace(item.source, answered_by=OWNER.id, answered_at=SECOND_REPLY))
        with patch.object(review_items, "read", return_value=[item]):
            exchange, = answer_sources.read_exchanges(self.review, members=MEMBERS).exchanges
        self.assertEqual((exchange.exchange_id, exchange.question, exchange.answerer),
                         ("question:saved", "Which side?", OWNER.id))
        self.assertEqual(exchange.answer, answer_sources.ExchangeAnswer(
            "The west side.", SECOND_REPLY, answer_sources.AnswerRead.UNREAD))

    def test_slot_only_answer_keeps_earlier_untagged_feedback_and_uses_the_saved_author(self) -> None:
        log = (ReviewLog(START, "nate", "feedback: Check the result."),
               ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Yes."),
               ReviewLog(SECOND_ASK, "nate", "question: Is it ready?", "saved"))
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Is it ready?", "Yes."))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, source=replace(item.source, answered_by=OWNER.id, answered_at=SECOND_REPLY))
        with patch.object(review_items, "read_current", return_value=item):
            answer_sources.file_saved_review(item, MEMBERS)
        row, = the_list.records(KEEPER.id)
        exchange, = row.filed_exchanges
        self.assertEqual((exchange.exchange_id, exchange.answerer, row.owner), ("question:saved", OWNER.id, OWNER.id))
        self.assertEqual(exchange.answer, answer_sources.ExchangeAnswer(
            "Yes.", SECOND_REPLY, answer_sources.AnswerRead.UNREAD))
        projected, = answer_sources.apply_review_handoffs([item], user_zone())
        handoff = projected.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.answer_events, frozenset())
        self.assertTrue(projected.unread_answer)
        inputs = review_page.ReviewBodyInputs(change_page.ReviewBrowser("test"), MEMBERS, 4, {}, user_zone(),
                                             staff_names.StaffNames(MEMBERS))
        markup = review_page.details(projected, inputs)
        self.assertIn("Yes.", markup)
        self.assertIn('value="read">Mark read', markup)

    def test_slot_answer_keeps_late_untagged_feedback_with_the_same_words(self) -> None:
        log = (ReviewLog(START, "nate", "feedback: Check the result."),
               ReviewLog(SECOND_ASK, "nate", "question: Is it ready?", "saved"),
               ReviewLog(SECOND_REPLY, ASKER.id, "Answer: Yes."))
        saved_time = SECOND_REPLY + timedelta(minutes=10)
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Is it ready?", "Yes."))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, source=replace(item.source, answered_by=OWNER.id, answered_at=saved_time),
                       answer_time=saved_time)
        with patch.object(review_items, "read_current", return_value=item):
            answer_sources.file_saved_review(item, MEMBERS)
        row, = the_list.records(KEEPER.id)
        exchange, = row.filed_exchanges
        self.assertEqual((exchange.exchange_id, exchange.answerer, row.owner), ("question:saved", OWNER.id, OWNER.id))
        self.assertEqual(exchange.answer, answer_sources.ExchangeAnswer(
            "Yes.", saved_time, answer_sources.AnswerRead.UNREAD))
        projected, = answer_sources.apply_review_handoffs([item], user_zone())
        handoff = projected.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.answer_events, frozenset())
        self.assertTrue(projected.unread_answer)
        inputs = review_page.ReviewBodyInputs(change_page.ReviewBrowser("test"), MEMBERS, 4, {}, user_zone(),
                                             staff_names.StaffNames(MEMBERS))
        markup = review_page.details(projected, inputs)
        self.assertIn("Yes.", markup)
        self.assertIn('value="read">Mark read', markup)

    def test_migration_keeps_the_legacy_reply_id_after_the_slot_changes(self) -> None:
        for index, (tag, expected_id) in enumerate((("saved", "question:saved"), ("", "log:0")), 1):
            with self.subTest(tag=tag):
                log = (ReviewLog(START, "nate", "question: Which side?", tag),
                       ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."),
                       ReviewLog(SECOND_ASK, "nate", "question: How long?", "later"))
                original = self.change_with_log(log[:2], delivery_state.AnsweredQuestion(
                    "saved", "Which side?", "The east side."))
                if not tag:
                    original = replace(original, key=f"fixture/C{index}")
                    with patch.object(review_items, "read", return_value=[original]):
                        unresolved = answer_sources.read_exchanges(self.review, members=MEMBERS)
                    self.assertEqual(unresolved.unresolved, ((original.key, 1),))
                    candidate, = unresolved.exchanges
                    self.assertEqual(candidate.answerer, list_exchange.UNRECORDED_ANSWERER)
                    self.assertEqual(candidate.binding, list_exchange.ExchangeBinding(
                        list_exchange.QuestionSlot("saved"), list_exchange.ReplyWithoutEvent.SLOT))
                assert isinstance(original.source, review_items.ChangeSource)
                original = replace(original, source=replace(
                    original.source, answered_by=OWNER.id, answered_at=FIRST_REPLY))
                later = self.change_with_log(log, delivery_state.OpenQuestion("later", "How long?", delivery_state.NoDelivery()))
                key = f"fixture/C{index}"
                for current in (original, later):
                    item = replace(current, key=key, answer_time=FIRST_REPLY)
                    with (patch.object(review_items, "read", return_value=[item]),
                          patch.object(review_items, "read_current", return_value=item)):
                        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
                        identity, = (exchange.exchange_id for exchange in inventory.exchanges)
                        if tag:
                            self.assertEqual(identity, expected_id)
                        else:
                            self.assertTrue(identity.startswith("log:sha256:"))
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(answer_sources.migrate(inventory, MEMBERS, apply=True), 0)
                    exchanges = [exchange for row in the_list.records(KEEPER.id)
                                 for exchange in row.filed_exchanges if exchange.source_key == key]
                    self.assertEqual([exchange.exchange_id for exchange in exchanges], [identity])
                    projected, = answer_sources.apply_review_handoffs([item], user_zone())
                    handoff = projected.exchange_handoff
                    assert isinstance(handoff, review_items.FiledReviewExchange)
                    self.assertEqual(handoff.answer_events, frozenset({1}))
                    self.assertFalse(projected.unread_answer)

    def test_older_tagged_question_reports_an_unresolved_untagged_reply(self) -> None:
        log = (ReviewLog(START, "nate", "feedback: Check the result."),
               ReviewLog(SECOND_ASK, "nate", "question: Which side?", "saved"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The east side."),
               ReviewLog(SECOND_REPLY + timedelta(hours=1), "nate", "question: How long?", "later"))
        item = self.change_with_log(log, delivery_state.OpenQuestion("later", "How long?", delivery_state.NoDelivery()))
        result, preview = self.migrate_change(item, apply=False)
        self.assertEqual(result, 0)
        self.assertIn("Unresolved legacy replies: 1", preview)
        self.assertIn(f"  {item.key}: 1", preview)
        self.assertNotIn("The east side.", preview)
        self.assertEqual(self.migrate_change(item)[0], 0)
        self.assertEqual(the_list.records(KEEPER.id), [])
        projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
        self.assertTrue(projected.unread_answer)
        self.assertEqual(projected.log, log)

    def migrate_change(self, item: review_items.ReviewItem, *, apply: bool = True) -> tuple[int, str]:
        with (patch.object(review_items, "read", return_value=[item]),
              patch.object(review_items, "read_current", return_value=item)):
            return self.migrate(apply=apply)

    def check_change_handoff(self, item: review_items.ReviewItem, positions: frozenset[int], *,
                             unread: bool) -> review_items.FiledReviewExchange:
        projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
        handoff = projected.exchange_handoff
        self.assertIsInstance(handoff, review_items.FiledReviewExchange)
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.answer_events, positions)
        self.assertEqual(projected.unread_answer, unread)
        return handoff

    def test_filed_untagged_reply_survives_another_question_and_feedback(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?", "saved"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."))
        original = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The east side."))
        assert isinstance(original.source, review_items.ChangeSource)
        original = replace(original, source=replace(original.source, answered_at=FIRST_REPLY, answered_by=OWNER.id))
        self.assertEqual(self.migrate_change(original)[0], 0)
        row, = the_list.records(KEEPER.id)
        saved, = row.filed_exchanges
        later = self.change_with_log((*log,
            ReviewLog(SECOND_ASK, "nate", "question: How long?", "later"),
            ReviewLog(SECOND_REPLY, "nate", "feedback: Check the result.", "feedback")),
            review_items.OpenFeedback("feedback", "Check the result.", delivery_state.NoDelivery()))
        for _ in range(2):
            handoff = self.check_change_handoff(replace(later, answer_time=FIRST_REPLY), frozenset({1}), unread=False)
            self.assertEqual(handoff.destination.number, row.number)
            self.assertEqual(self.migrate_change(later)[0], 0)
            current, = the_list.records(KEEPER.id)
            self.assertEqual(current.filed_exchanges, (saved,))
        self.assertEqual(saved.exchange_id, "question:saved")

    def test_delayed_feedback_cannot_replace_a_filed_slot_answer(self) -> None:
        log = (ReviewLog(START, "nate", "feedback: Check the result."),
               ReviewLog(SECOND_ASK, "nate", "question: Which side?", "saved"),
               ReviewLog(SECOND_REPLY, ASKER.id, "Answer: The east side."))
        original = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The west side."))
        saved_at = SECOND_REPLY + timedelta(minutes=10)
        assert isinstance(original.source, review_items.ChangeSource)
        original = replace(original, source=replace(original.source, answered_at=saved_at, answered_by=OWNER.id))
        self.assertEqual(self.migrate_change(original)[0], 0)
        row, = the_list.records(KEEPER.id)
        saved, = row.filed_exchanges
        later = self.change_with_log((*log,
            ReviewLog(saved_at + timedelta(hours=1), "nate", "question: How long?", "later")),
            delivery_state.OpenQuestion("later", "How long?", delivery_state.NoDelivery()))
        self.assertEqual(self.migrate_change(later)[0], 0)
        current, = the_list.records(KEEPER.id)
        self.assertEqual(current.filed_exchanges, (saved,))
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("The west side.", saved_at, list_exchange.AnswerRead.UNREAD))
        _ = self.check_change_handoff(later, frozenset(), unread=True)

    def test_filed_id_survives_later_feedback_with_partial_legacy_metadata(self) -> None:
        asked_at = START + timedelta(minutes=25)
        log = (ReviewLog(asked_at, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: The east side."),
               ReviewLog(READ, "nate", "Marked read"),
               ReviewLog(SECOND_ASK, "nate", "feedback: Check the result.", "feedback"),
               ReviewLog(SECOND_REPLY, OWNER.name, "Answer: The east side."))
        for number, (has_author, has_time) in enumerate(((True, False), (False, True), (True, True), (False, False)), 1):
            with self.subTest(author=has_author, time=has_time):
                original = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The east side."))
                assert isinstance(original.source, review_items.ChangeSource)
                key = f"fixture/C{number}"
                original = replace(original, key=key, answer_time=SECOND_REPLY,
                    source=replace(original.source, answered_by=OWNER.id if has_author else staff.StaffId(""),
                        answered_at=FIRST_REPLY if has_time else question_path.NO_ANSWER_TIME))
                old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "question:saved",
                    list_exchange.Direction.ANSWER_TO_NATE, "Which side?", START, list_exchange.Nate.USER, OWNER.id,
                    list_exchange.ExchangeAnswer("The east side.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
                with the_list.lock_exchange_source(key) as locked:
                    row = the_list.file_exchanges(locked, (old,), "Which side?", linked=the_list.NextNumber.AVAILABLE,
                                                  owner=OWNER.id, members=MEMBERS)
                self.assertEqual(self.migrate_change(original)[0], 0)
                saved_exchanges = list_records.load(row.keeper, f"L{row.number}").filed_exchanges
                self.assertEqual(len(saved_exchanges), 1)
                saved, = saved_exchanges
                self.assertEqual((saved.exchange_id, saved.asked_at, saved.answerer), ("question:saved", asked_at, OWNER.id))
                self.assertEqual(saved.answer, list_exchange.ExchangeAnswer(
                    "The east side.", FIRST_REPLY, list_exchange.AnswerRead.READ))
                _ = self.check_change_handoff(original, frozenset({1}), unread=True)
                later = self.change_with_log((*log,
                    ReviewLog(SECOND_REPLY + timedelta(hours=1), "nate", "question: How long?", "later"),
                    ReviewLog(SECOND_REPLY + timedelta(hours=2), "nate", "feedback: Check again.", "again")),
                    review_items.OpenFeedback("again", "Check again.", delivery_state.NoDelivery()))
                later = replace(later, key=key)
                self.assertEqual(self.migrate_change(later)[0], 0)
                self.assertEqual(list_records.load(row.keeper, f"L{row.number}").filed_exchanges, (saved,))
                _ = self.check_change_handoff(later, frozenset({1}), unread=True)

    def test_old_filed_id_gains_its_log_locator_after_slot_replacement(self) -> None:
        asked_at = START + timedelta(minutes=10)
        log = (ReviewLog(asked_at, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: The east side."),
               ReviewLog(SECOND_ASK, "nate", "question: How long?", "later"),
               ReviewLog(SECOND_REPLY, "nate", "feedback: Check the result.", "feedback"))
        later = self.change_with_log(log, review_items.OpenFeedback("feedback", "Check the result.",
                                                                   delivery_state.NoDelivery()))
        later = replace(later, answer_time=FIRST_REPLY)
        old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, later.key, "question:saved",
            list_exchange.Direction.ANSWER_TO_NATE, "Which side?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("The east side.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(later.key) as locked:
            row = the_list.file_exchanges(locked, (old,), "Which side?", linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=MEMBERS)
        for _ in range(2):
            self.assertEqual(self.migrate_change(later)[0], 0)
            recorded = list_records.load(row.keeper, f"L{row.number}").filed_exchanges
            self.assertEqual(len(recorded), 1)
            saved, = recorded
            self.assertEqual((saved.exchange_id, saved.asked_at), ("question:saved", asked_at))
            self.assertEqual(saved.answer, old.answer)
            _ = self.check_change_handoff(later, frozenset({1}), unread=False)

    def test_slot_without_a_question_event_keeps_its_id_after_replacement(self) -> None:
        original = self.change_with_log((), delivery_state.AnsweredQuestion("saved", "Which side?", "The east side."))
        assert isinstance(original.source, review_items.ChangeSource)
        original = replace(original, source=replace(original.source, answered_by=OWNER.id, answered_at=FIRST_REPLY))
        self.assertEqual(self.migrate_change(original)[0], 0)
        row, = the_list.records(KEEPER.id)
        saved, = row.filed_exchanges
        later = self.change_with_log((ReviewLog(SECOND_ASK, "nate", "question: Which side?", "later"),),
                                     delivery_state.OpenQuestion("later", "Which side?", delivery_state.NoDelivery()))
        self.assertEqual(self.migrate_change(later)[0], 0)
        self.assertEqual(self.migrate_change(later)[0], 0)
        rows_after = the_list.records(KEEPER.id)
        self.assertEqual(rows_after, [row])
        self.assertEqual(saved.exchange_id, "question:saved")
        _ = self.check_change_handoff(replace(later, answer_time=question_path.NO_ANSWER_TIME), frozenset(), unread=False)

    def test_unconfirmed_change_binding_survives_slot_replacement_and_retry(self) -> None:
        for number, fail_receipt in enumerate((False, True), 1):
            with self.subTest(receipt=fail_receipt):
                log = (ReviewLog(START, "nate", "question: Which side?", "saved"),
                       ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."))
                original = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The east side."))
                assert isinstance(original.source, review_items.ChangeSource)
                key = f"fixture/C{number}"
                original = replace(original, key=key, answer_time=FIRST_REPLY,
                    source=replace(original.source, answered_at=FIRST_REPLY, answered_by=OWNER.id))
                write = atomic_file.write_text_atomic

                def write_receipt(path: Path, words: str, *, new_file_mode: int) -> None:
                    if path.suffix == ".saved":
                        raise OSError("The receipt write failed.")
                    write(path, words, new_file_mode=new_file_mode)

                failure = (patch.object(the_list, "write_text_atomic", write_receipt) if fail_receipt
                           else patch.object(the_list, "_save", side_effect=OSError("The List write failed.")))
                with failure:
                    self.assertEqual(self.migrate_change(original)[0], 1)
                projected, = answer_sources.apply_review_handoffs([original], user_zone(), members=MEMBERS)
                self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
                self.assertTrue(projected.unread_answer)
                later = self.change_with_log((*log,
                    ReviewLog(SECOND_ASK, "nate", "question: How long?", "later"),
                    ReviewLog(SECOND_REPLY, "nate", "feedback: Check the result.", "feedback")),
                    review_items.OpenFeedback("feedback", "Check the result.", delivery_state.NoDelivery()))
                later = replace(later, key=key, answer_time=FIRST_REPLY)
                for _ in range(2):
                    self.assertEqual(self.migrate_change(later)[0], 0)
                    handoff = self.check_change_handoff(later, frozenset({1}), unread=False)
                    self.assertEqual(handoff.destination.number, number)
                row = list_records.load(KEEPER.id, f"L{number}")
                self.assertEqual([exchange.exchange_id for exchange in row.filed_exchanges], ["question:saved"])

    def test_filed_staff_question_keeps_its_identity_when_answered(self) -> None:
        fields: update_registration.OutstandingItem = {"since": FILED, "text": "Choose a plan",
                                                        "question": "Which plan?"}
        key = self.native("answered-after-filing", fields)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        before, = the_list.records(KEEPER.id)
        self.assertEqual((before.state, before.marks),
                         (list_records.ItemState.NEW, {list_records.ItemMark.NEEDS_ME}))
        self.assertEqual(before.log[-1].what, list_records.FieldChange("Updated", {"marks": before.marks}))
        errors = io.StringIO()
        with patch.object(staff, "caller_identity", return_value=ASKER.id), redirect_stderr(errors):
            self.assertEqual(the_list.main(["start", before.id, "--eta", "No ETA yet"]), 1)
        self.assertEqual(errors.getvalue(), "the_list: You cannot set a question's state directly.\n")
        _ = self.native("answered-after-filing", {**fields, "review_log": encode((
            ReviewLog(FIRST_REPLY, "nate", "answer: Use plan A."),))}, status="closed")
        self.assertEqual(self.migrate(apply=True)[0], 0)
        after, = the_list.records(KEEPER.id)
        self.assertIs(after.state, list_records.ItemState.WORKING)
        self.assertIs(after.eta, list_records.EtaStatus.NO_ETA_YET)
        self.assertFalse(after.marks)
        self.assertEqual(after.log[len(before.log):][-1].what, list_records.FieldChange("Updated", {"state": after.state}))
        self.assertIn(list_records.FieldChange("Updated", {"marks": frozenset()}),
                      [entry.what for entry in after.log[len(before.log):]])
        saved, = after.filed_exchanges
        self.assertEqual((before.id, before.filed_exchanges[0].exchange_id), (after.id, saved.exchange_id))
        self.assertEqual(saved.source_key, key)
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("Use plan A.", FIRST_REPLY, list_exchange.AnswerRead.NOT_TRACKED))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(list_records.load(KEEPER.id, after.id), after)
        command = ["close", "--id", after.id, "--words", "Used plan A.", "--source", ASKER.name]
        errors = io.StringIO()
        with patch.object(staff, "caller_identity", return_value=OWNER.id), redirect_stderr(errors):
            self.assertEqual(the_list.main(command), 1)
        self.assertEqual(errors.getvalue(), "the_list: Only the asker can close this question.\n")
        with patch.object(staff, "caller_identity", return_value=ASKER.id):
            self.assertEqual(the_list.main(command), 0)
        closed = list_records.load(KEEPER.id, after.id)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        self.assertEqual(closed.log[-1].what, list_records.FieldChange("Closed", {
            "closing_words": "Used plan A.", "closer_name": ASKER.name}))

    def test_only_native_questions_get_a_saved_workflow_kind(self) -> None:
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "", "initial",
            list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Plan A.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        sources = (("submission/question/request", list_records.QuestionItemKind.FROM_NATE, list_records.ItemState.ANSWERED),
                   ("sdlc/C1", list_records.NoQuestionItem.ORDINARY, list_records.ItemState.NEW),
                   ("submission/bug/request", list_records.NoQuestionItem.ORDINARY, list_records.ItemState.NEW),
                   ("investigation/owner/I1", list_records.NoQuestionItem.ORDINARY, list_records.ItemState.NEW))
        for key, kind, state in sources:
            with self.subTest(key=key), the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (replace(reply, source_key=key),), reply.question,
                                              linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
                item = list_records.load(row.keeper, f"L{row.number}")
                self.assertIs(item.question_kind, kind)
                self.assertIs(item.state, state)
                fields, _ = list_draft.list_records(row.keeper, list_records.ListError).read(item.id)
                self.assertEqual(fields.get("question_kind"), kind.value if isinstance(kind, list_records.QuestionItemKind)
                                 else None)
                self.assertEqual(fields.get("question_source_key"), key if isinstance(kind, list_records.QuestionItemKind)
                                 else None)

    def test_question_rules_follow_the_current_type(self) -> None:
        key = "submission/question/request"
        asked = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "initial",
            list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (asked,), asked.question,
                                          linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
        item = list_records.load(row.keeper, f"L{row.number}")
        self.assertEqual((item.question_kind, item.state), (list_records.QuestionItemKind.FROM_NATE, list_records.ItemState.WORKING))
        changes: the_list.ItemChanges = {"item_type": list_records.ItemType.ENHANCEMENT}
        typed = the_list.update(row.keeper, item.id, changes, source="morty")
        self.assertIs(typed.question_kind, list_records.NoQuestionItem.ORDINARY)
        self.assertIsInstance(typed.native_question, list_records.NativeQuestionItem)
        answered = replace(asked, answer=list_exchange.ExchangeAnswer("Plan A.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (answered,), asked.question,
                                        linked=list_destination.ListDestination(row.keeper, row.number), owner=OWNER.id,
                                        members=MEMBERS)
        self.assertIs(list_records.load(row.keeper, item.id).state, list_records.ItemState.WORKING)
        read = the_list.mark_read(row.keeper, item.id, source="nate")
        self.assertIs(read.state, list_records.ItemState.WORKING)
        _ = the_list.close(row.keeper, item.id, "Plan A shipped.", source="nate")
        self.assertIs(the_list.reopen(row.keeper, item.id, source="nate").state, list_records.ItemState.NEW)

    def test_asker_and_producer_can_close_questions_to_nate(self) -> None:
        states = list_records.ItemState
        kinds = list_records.QuestionItemKind
        wrong_caller = "Only the asker or the item's producer can close this New question."
        unit_close_roles = "Only the asker, the item's producer or the asker's parent showrunner"
        parent = member(4, "showrunner", "parent-showrunner")
        other_showrunner = member(5, "showrunner", "other-showrunner")
        unit = replace(member(6, "unit", "asking-unit"), parent=staff.ReportsTo(parent.id),
                       unit_type=staff.UnitDetails("direct"))
        unit_members = staff.StaffSnapshot((*MEMBERS.rows, parent, other_showrunner, unit))
        one_line = "source must have one nonempty line"
        invalid_sources = {
            "empty source": ("", ASKER, one_line),
            "separator in source": ("a — b", OWNER, "A log source cannot contain its separator."),
            "blank source": ("   ", OWNER, one_line),
            "CR in source": ("a\rb", OWNER, one_line),
            "LF in source": ("a\nb", OWNER, one_line),
            "clock in source": ("nate 16:46 EST", ASKER, "Omit the clock time from --source because the tool adds the time."),
        }
        cases = (
            (kinds.TO_NATE, states.WORKING, KEEPER, KEEPER, KEEPER, "Plan A works.", "", ""),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", ""),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", ""),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "close it", "", "closed source"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "close it", "", "closed source"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "close it", "", "closed source notice failure"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "close it", "", "closed source with legacy Added"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, KEEPER, "Close it.", wrong_caller, "closed source"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", ".saved"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "ordinary recovery"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "source write"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Question closed.", "", "withdraw filing recovery"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Question closed.", "", "withdraw filing recovery"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Question closed.", "", "ordinary withdrawal"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.",
             "Only the asker can close this question.", "answer filing"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.",
             "Only the asker can close this question.", "open source with answer"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, OWNER, "Plan A works.",
             "Only the asker can close this question.", ""),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, KEEPER, "Close it.", wrong_caller, ""),
            (kinds.FROM_NATE, states.WORKING, ASKER, OWNER, OWNER, "Close it.",
             "A question from nate cannot be closed this way.", ""),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "receipt sync"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", "journal removal sync"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", "type edit after journal removal sync"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "Studio conversion"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "producer type edit"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "producer notice"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "notice failure"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "type edit after notice failure"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "notice lock failure"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.",
             "The initial answer conflicts with another saved reply. "
             + "Ask the List producer to resolve which question the reply answers.", "initial reply conflict"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.",
             "The source has no question to Nate. Ask the List producer to check the source link.", "missing initial"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.",
             "The source exchange ID differs from the List exchange ID. Ask the List producer to check the linked exchange.",
             "different exchange"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.",
             "The source asker differs from the List asker. Ask the List producer to verify the asker on both records.",
             "different asker"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, OWNER, "Keep the old decision.", "", "legacy withdrawal"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, ASKER, "Keep the old decision.", "", "legacy type edit"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, ASKER, "Keep the old decision.", "", "legacy producer retry"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, ASKER, "Keep the old decision.", "", "legacy producer pending retry"),
            (kinds.TO_NATE, states.NEW, unit, OWNER, parent, "Keep the old decision.", "", "parent pending retry"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, ASKER, "Keep the old decision.", "", "legacy source details"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", "caller name in log"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, ASKER, "Close it.", "", "Needs me mark"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", "unread reply"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "missing asker row"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", ".pending"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Question closed.", "", "withdraw receipt recovery"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Use plan B.", "", "withdraw receipt recovery"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "notice after pending"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", "closed source receipt sync"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "notice receipt sync"),
            (kinds.TO_NATE, states.WORKING, ASKER, OWNER, ASKER, "Question closed.", "", "Working receipt sync"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Close it.", "", "restored pending"),
            (kinds.TO_NATE, states.NEW, unit, OWNER, parent, "Close it.", "", "unit showrunner"),
            (kinds.TO_NATE, states.WORKING, unit, OWNER, parent, "Close it.", "", "unit transfer"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, OWNER, "Close it.", "", "session replacement"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Keep the first words.", "", "keyless withdrawal"),
            (kinds.TO_NATE, states.NEW, ASKER, OWNER, ASKER, "Keep the first words.", "", "conflicting keyless kind"),
            *((kinds.TO_NATE, states.NEW, ASKER, OWNER, closer, "Close it.", "", case)
              for case, (_, closer, _) in invalid_sources.items()),
        )
        for index, (kind, state, asker, producer, closer, words, refusal, failure) in enumerate(cases):
            with self.subTest(kind=kind, state=state, asker=asker.name, closer=closer.name, failure=failure):
                legacy = failure.startswith("legacy ")
                legacy_receipt_failure = failure in ("legacy type edit", "legacy producer retry")
                pending_retry = failure in ("legacy producer pending retry", "parent pending retry")
                retry_closer = producer if legacy else asker
                keyless_withdrawal = failure in ("keyless withdrawal", "conflicting keyless kind")
                unit_showrunner = failure in ("unit showrunner", "parent pending retry", "unit transfer")
                missing_initial = failure == "missing initial"
                legacy_added = failure == "closed source with legacy Added"
                working_receipt_sync = failure == "Working receipt sync"
                working_closed_prompt = working_receipt_sync or failure == "unit transfer"
                closed_source = legacy_added or working_closed_prompt or failure in (
                    "closed source", "closed source notice failure", "closed source receipt sync")
                checks_notice_conversion = legacy_added or failure in (
                    "type edit after notice failure", "closed source notice failure")
                title = f"Choose plan {index}"
                source_path = record_store.default_question_folder(OWNER.id) / f"close-{index}.md"
                members = unit_members if unit_showrunner else MEMBERS
                if state is states.NEW or working_closed_prompt:
                    key = self.native(f"close-{index}", {"since": FILED, "text": title, "question": "Which plan?"},
                                      asker=asker.id)
                    if checks_notice_conversion or unit_showrunner or keyless_withdrawal or failure in (
                            "producer type edit", "withdraw receipt recovery", "notice after pending",
                            "closed source receipt sync", "notice receipt sync", "Working receipt sync",
                            "restored pending", "journal removal sync", "type edit after journal removal sync",
                            "session replacement",
                    ) or failure in invalid_sources:
                        answer_sources.file_saved_question(update_registration.read_question_record(source_path), members)
                    else:
                        with patch.object(the_list, "_send_assignment_notice", side_effect=AssertionError(
                                "A fixture sent a notice outside the close test.")):
                            self.assertEqual(self.migrate(apply=True)[0], 0)
                    item, = (item for item in the_list.records(KEEPER.id) if item.native_question ==
                             list_records.NativeQuestionItem(kind, key))
                    row = list_destination.ListDestination(KEEPER.id, item.number)
                    item = the_list.update(row.keeper, item.id, {"producer": producer.id}, source=KEEPER.name)
                    if closed_source:
                        native_fields: update_registration.OutstandingItem = {"since": FILED, "text": title,
                                                                              "question": "Which plan?"}
                        if not refusal and not working_closed_prompt:
                            native_fields["followups"] = [{"followup": "How long?", "reply": "Two minutes.",
                                                           "replied_at": READ.isoformat()}]
                        _ = self.native(f"close-{index}", native_fields, asker=asker.id, status="closed")
                        prompt, = the_list.question_item_exchanges(item)
                        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
                        followups = tuple(list_exchange.FiledExchange.from_exchange(exchange)
                                          for exchange in inventory.exchanges
                                          if exchange.source_key == key and exchange.exchange_id == "followup:1")
                        store = list_draft.list_records(row.keeper, list_records.ListError)
                        with store.locked():
                            row_fields, body = store.read(item.id)
                            row_fields.update(marks="[]", unread_since=FIRST_REPLY.isoformat(),
                                              filed_exchanges=list_exchange.encode((
                                                  replace(prompt, answer=list_exchange.QuestionWithoutAnswer.CLOSED), *followups)))
                            if legacy_added:
                                sections, heading, log = body.partition("## Log\n\n")
                                _, _, remaining_log = log.partition("\n")
                                first = item.log[0]
                                body = (f'{sections}{heading}- {first.time.isoformat(" ")} '
                                        + f'Added; title: {json.dumps(item.title)} — {first.source}\n{remaining_log}')
                            store.write(item.id, row_fields, body)
                        item = list_records.load(row.keeper, item.id)
                        if failure == "closed source receipt sync" or working_closed_prompt:
                            answer_sources.file_saved_question(update_registration.read_question_record(source_path), members)
                            item = list_records.load(row.keeper, item.id)
                            self.assertEqual(the_list.confirmed_exchanges(key, row, item.filed_exchanges),
                                             frozenset(item.filed_exchanges))
                        if working_closed_prompt:
                            with store.locked():
                                row_fields, body = store.read(item.id)
                                row_fields["state"] = states.WORKING.value
                                store.write(item.id, row_fields, body)
                            item = list_records.load(row.keeper, item.id)
                        if legacy_added:
                            added = next(event for entry in item.log if isinstance(event := entry.what, list_records.FieldChange)
                                         and event.action == "Added")
                            self.assertNotIn("state", added.fields)
                elif legacy:
                    key = self.native(f"close-{index}", {"since": FILED, "text": title, "question": "Which runner?",
                        "followups": [{"followup": "What is the delta?", "reply": "Two minutes.", "replied_at": READ.isoformat()}]},
                        asker=asker.id, status="closed")
                    prompt, followup = self.partly_filed_staff_question(key)
                    item, = (item for item in the_list.records(KEEPER.id) if item.native_question ==
                             list_records.NativeQuestionItem(kind, key))
                    row = list_destination.ListDestination(KEEPER.id, item.number)
                    store = list_draft.list_records(row.keeper, list_records.ListError)
                    with store.locked():
                        fields, body = store.read(item.id)
                        fields["filed_exchanges"] = list_exchange.encode(tuple(
                            list_exchange.FiledExchange.from_exchange(exchange) for exchange in (prompt, followup)))
                        store.write(item.id, fields, body)
                    item = the_list.update(row.keeper, item.id, {"producer": producer.id}, source=KEEPER.name)
                else:
                    if kind is kinds.FROM_NATE:
                        key = f"submission/question/close-{index}"
                        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "initial",
                            list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER,
                            producer.id, list_exchange.QuestionWithoutAnswer.OPEN)
                    else:
                        key = f"question/staff/close-{index}.md"
                        exchange = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
                            list_exchange.Direction.QUESTION_TO_NATE, "Which plan?", START, asker.id,
                            list_exchange.Nate.USER, list_exchange.ExchangeAnswer(
                                "Plan A.", FIRST_REPLY, list_exchange.AnswerRead.NOT_TRACKED))
                    with the_list.lock_exchange_source(key) as source:
                        row = the_list.file_exchanges(source, (exchange,), exchange.question,
                            linked=the_list.NextNumber.AVAILABLE, owner=producer.id, members=MEMBERS)
                    item = list_records.load(row.keeper, f"L{row.number}")
                self.assertIs(item.state, state)
                self.assertEqual(item.producer, producer.id)
                if closed_source and not working_closed_prompt:
                    self.assertNotIn(list_records.ItemMark.NEEDS_ME, item.marks)
                    self.assertEqual(item.unread_since, FIRST_REPLY)
                elif state is states.NEW:
                    self.assertIn(list_records.ItemMark.NEEDS_ME, item.marks)

                if failure == "unread reply":
                    _ = self.native(f"close-{index}", {"since": FILED, "text": title, "question": "Which plan?",
                        "followups": [{"followup": "How long?", "reply": "Two minutes.",
                                       "replied_at": FIRST_REPLY.isoformat()}]}, asker=asker.id)
                    answer_sources.file_saved_question(update_registration.read_question_record(source_path), MEMBERS)
                    item = list_records.load(row.keeper, item.id)
                    self.assertEqual(list_records.unread_answer_ids(item), {list_records.ReturnedAnswerId(key, "followup:1")})
                    self.assertIsInstance(item.unread_since, datetime)
                if failure == "Needs me mark":
                    item = the_list.update(row.keeper, item.id,
                        {"marks": frozenset({list_records.ItemMark.NEEDS_ME}), "needs_me_sentence": "Read the plan."},
                        source=KEEPER.name)
                if failure == "different exchange":
                    initial, = item.filed_exchanges
                    store = list_draft.list_records(row.keeper, list_records.ListError)
                    with store.locked():
                        fields, body = store.read(item.id)
                        fields["filed_exchanges"] = list_exchange.encode((replace(initial, exchange_id="old-initial"),))
                        store.write(item.id, fields, body)
                    item = list_records.load(row.keeper, item.id)
                if failure == "different asker":
                    _ = self.native(f"close-{index}", {"since": FILED, "text": title, "question": "Which plan?"},
                                    asker=KEEPER.id)
                if failure == "initial reply conflict":
                    reply = list_exchange.ExchangeAnswer("Use plan A.", FIRST_REPLY, list_exchange.AnswerRead.READ)
                    followup = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
                        list_exchange.Direction.ANSWER_TO_NATE, "Which other plan?", START,
                        list_exchange.Nate.USER, list_exchange.UNRECORDED_ANSWERER, reply)
                    with the_list.lock_exchange_source(key) as locked:
                        self.assertEqual(the_list.file_exchanges(locked, (followup,), title,
                            linked=row, owner=producer.id, members=MEMBERS), row)
                    item = list_records.load(row.keeper, item.id)
                    _ = self.native(f"close-{index}", {"since": FILED, "text": title, "question": "Which plan?",
                        "review_log": encode((ReviewLog(FIRST_REPLY, "nate", "answer: Use plan A."),))}, asker=asker.id)
                resolve = answer_sources.ExchangeVerifier.resolve

                def resolve_without_initial(verifier: answer_sources.ExchangeVerifier, source_key: str,
                                            links: tuple[answer_sources.ListLink, ...]) -> answer_sources.AcceptedExchanges:
                    result = resolve(verifier, source_key, links)
                    return replace(result, exchanges=tuple(exchange for exchange in result.exchanges
                                   if exchange.direction is not list_exchange.Direction.QUESTION_TO_NATE))

                notices: list[tuple[staff.StaffRow, str]] = []
                notice_keys: list[str] = []
                fails_notice_send = failure in ("notice failure", "notice after pending") or checks_notice_conversion
                source = closer.name
                cli_source = closer.name if failure in (
                    "notice lock failure", "legacy type edit", "legacy producer retry") else "nate"

                def send_notice(recipient: staff.StaffRow, text: str, *, once_key: str) -> None:
                    saved = list_records.load(row.keeper, item.id)
                    self.assertEqual((saved.state, saved.closing_words), (states.CLOSED, words))
                    initial = next(exchange for exchange in the_list.question_item_exchanges(saved)
                                   if exchange.exchange_id == "initial"
                                   and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE)
                    self.assertEqual(the_list.confirmed_exchanges(key, row, (initial,)), {initial})
                    notices.append((recipient, text))
                    notice_keys.append(once_key)
                    if fails_notice_send and len(notices) == 1:
                        raise OSError("The notice service is unavailable.")

                answer_log = encode((ReviewLog(FIRST_REPLY, "nate", "answer: Use plan A."),))

                def fail_exchange_write(path: Path, content: str | bytes, *, new_file_mode: int | None = None,
                                        mode: int | None = None) -> None:
                    if (path.suffix == failure or (path.suffix == ".saved" and (
                            legacy_receipt_failure or failure in ("withdraw receipt recovery", "restored pending"))) or
                        (path.suffix == ".pending" and (keyless_withdrawal or failure in (
                            "answer filing", "ordinary recovery", "withdraw filing recovery", "Studio conversion",
                            "producer type edit", "ordinary withdrawal", "notice after pending",
                            "legacy producer pending retry", "parent pending retry")))):
                        raise OSError("The exchange write failed.")
                    if isinstance(content, bytes):
                        atomic_file.write_bytes_atomic(path, content, mode=mode)
                    else:
                        atomic_file.write_text_atomic(path, content, new_file_mode=new_file_mode)

                @contextmanager
                def block_exchange_write() -> Generator[None]:
                    with (patch.object(the_list, "write_text_atomic", fail_exchange_write),
                          patch.object(the_list, "write_bytes_atomic", fail_exchange_write)):
                        yield

                def fail_source_write(path: Path, content: str) -> None:
                    if path == source_path:
                        raise OSError("The source write failed.")
                    atomic_file.write_text_atomic(path, content)

                if failure in ("answer filing", "open source with answer"):
                    _ = self.native(f"close-{index}", {"since": FILED, "text": title, "question": "Which plan?",
                        "review_log": answer_log}, asker=asker.id,
                        status="closed" if failure == "answer filing" else "open")
                    if failure == "answer filing":
                        record = update_registration.read_question_record(source_path)
                        with block_exchange_write(), redirect_stderr(io.StringIO()):
                            answer_sources.file_saved_question(record, MEMBERS)
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                argv = ["close", "--id", item.id, "--words", words, "--source", cli_source]
                errors = io.StringIO()
                output = io.StringIO()
                staff_file = self.root / "close-staff.json"
                if failure == "missing asker row":
                    _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [
                        member.to_json() for member in MEMBERS.rows if member.id != asker.id]}), encoding="utf-8")
                elif unit_showrunner or failure == "session replacement":
                    _ = staff_file.write_text(members.encode(), encoding="utf-8")
                with (patch.object(staff, "caller_identity", return_value=closer.id),
                      patch.object(the_list, "_send_assignment_notice", send_notice),
                      patch.object(console_text, "require"), redirect_stderr(errors), redirect_stdout(output),
                      patch.dict(os.environ, {"STAFF_FILE": str(staff_file)})
                      if failure in ("missing asker row", "session replacement") or unit_showrunner else nullcontext()):
                    if failure in invalid_sources:
                        invalid_source, _, message = invalid_sources[failure]
                        before = source_path.read_bytes()
                        self.assertEqual(the_list.main([*argv[:-1], invalid_source]), 1)
                        self.assertEqual(errors.getvalue(), f"the_list: {message}\n")
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        self.assertEqual(source_path.read_bytes(), before)
                        continue
                    if failure == "Needs me mark":
                        self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(errors.getvalue(), "the_list: Clear the Needs me mark before you close this question.\n")
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        item = the_list.update(row.keeper, item.id, {"marks": frozenset()}, source=KEEPER.name)
                    if failure == "unit showrunner":
                        before = source_path.read_bytes()
                        with (patch.object(staff, "caller_identity", return_value=other_showrunner.id),
                              redirect_stderr(io.StringIO()) as unrelated_error):
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(unrelated_error.getvalue(), f"the_list: {unit_close_roles} can close this New question.\n")
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        self.assertEqual(source_path.read_bytes(), before)
                        self.assertEqual(notices, [])
                    if failure in ("unit transfer", "session replacement"):
                        before = source_path.read_bytes()
                        lock_source = the_list.lock_exchange_source
                        if failure == "unit transfer":
                            transferred_unit = replace(unit, parent=staff.ReportsTo(other_showrunner.id))
                            changed_members = staff.StaffSnapshot((*MEMBERS.rows, parent, other_showrunner,
                                                                  transferred_unit))
                            refusal_text = f"the_list: {unit_close_roles} can close this question.\n"
                        else:
                            replacement = member(7, "producer", "replacement").current_session
                            changed_members = staff.StaffSnapshot(tuple(
                                replace(row, current_session=replacement) if row.id == closer.id else row
                                for row in MEMBERS.rows))
                            refusal_text = "the_list: The current session no longer has the same staff row.\n"

                        @contextmanager
                        def change_staff_under_source_lock(source_key: str) -> Generator[the_list.LockedExchangeSource]:
                            with lock_source(source_key) as locked:
                                _ = staff_file.write_text(changed_members.encode(), encoding="utf-8")
                                yield locked

                        with patch.object(the_list, "lock_exchange_source", change_staff_under_source_lock):
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(errors.getvalue(), refusal_text)
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        self.assertEqual(source_path.read_bytes(), before)
                        self.assertEqual(notices, [])
                        continue
                    if keyless_withdrawal:
                        initial, = item.filed_exchanges
                        with the_list.lock_exchange_source(key) as locked:
                            pending = locked.reservation.with_suffix(".pending")
                        journal = list_exchange.encode((initial,)).encode()
                        atomic_file.write_bytes_atomic(pending, journal, mode=0o600)
                        with block_exchange_write():
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertIn("The exchange write failed.", errors.getvalue())
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        record = update_registration.read_question_record(source_path)
                        withdrawal = update_registration.list_question_withdrawal(record)
                        assert isinstance(withdrawal, update_registration.ListQuestionWithdrawal)
                        saved_source = source_path.read_bytes()
                        store = list_draft.list_records(row.keeper, list_records.ListError)
                        with store.locked():
                            fields, body = store.read(item.id)
                            del fields["question_source_key"]
                            fields["item_type"] = list_records.ItemType.QUESTION.value
                            if failure == "conflicting keyless kind":
                                fields["question_kind"] = kinds.FROM_NATE.value
                            store.write(item.id, fields, body)
                        with redirect_stderr(io.StringIO()) as filing_errors:
                            answer_sources.file_saved_question(record, members)
                        recovered = list_records.load(row.keeper, item.id)
                        self.assertEqual(source_path.read_bytes(), saved_source)
                        if failure == "conflicting keyless kind":
                            self.assertIs(recovered.state, states.NEW)
                            closed_initial = replace(initial, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
                            self.assertEqual(the_list.confirmed_exchanges(key, row, (closed_initial,)), frozenset())
                            self.assertEqual(store.read(item.id), (fields, body))
                            self.assertEqual(pending.read_bytes(), journal)
                            self.assertIn("The List withdrawal does not match the filed question.", filing_errors.getvalue())
                            continue
                        self.assertEqual(filing_errors.getvalue(), "")
                        self.assertEqual(recovered.native_question, item.native_question)
                        self.assertEqual((recovered.state, recovered.closing_words, recovered.closed),
                                         (states.CLOSED, words, withdrawal.closed_at))
                        close_entries = [(entry.time, entry.source, entry.what.fields.get("closing_words"))
                                         for entry in recovered.log if isinstance(entry.what, list_records.FieldChange)
                                         and entry.what.action == "Closed"]
                        self.assertEqual(close_entries, [(withdrawal.closed_at, source, words)])
                        saved_initial, = the_list.question_item_exchanges(recovered)
                        self.assertIs(saved_initial.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
                        self.assertEqual(the_list.confirmed_exchanges(key, row, (saved_initial,)), {saved_initial})
                        self.assertEqual(the_list.main(argv), 0, errors.getvalue())
                        self.assertEqual(list_records.load(row.keeper, item.id), recovered)
                        continue
                    if failure == "answer filing":
                        with block_exchange_write(), redirect_stderr(io.StringIO()):
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                    if failure == "source write":
                        with patch.object(update_registration, "write_text_atomic", fail_source_write):
                            self.assertEqual(the_list.main(argv), 1)
                        before_answer = list_records.load(row.keeper, item.id)
                        record = update_registration.read_question_record(source_path)
                        _ = update_registration.write_selected_item(
                            record, update_registration.ProducerQuestions(OWNER), "answer",
                            lambda entry, _moment: entry.update(review_log=answer_log), close=True)
                        self.assertEqual(before_answer, item)
                        current = list_records.load(row.keeper, item.id)
                        self.assertIs(current.state, states.WORKING)
                        initial, = the_list.question_item_exchanges(current)
                        self.assertEqual(initial.answer, list_exchange.ExchangeAnswer(
                            "Use plan A.", FIRST_REPLY, list_exchange.AnswerRead.NOT_TRACKED))
                        continue
                    if refusal:
                        with (patch.object(answer_sources.ExchangeVerifier, "resolve", resolve_without_initial)
                              if missing_initial else nullcontext()):
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(errors.getvalue(), f"the_list: {refusal}\n")
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        self.assertEqual(notices, [])
                        if failure in ("answer filing", "open source with answer"):
                            answer_sources.file_saved_question(update_registration.read_question_record(source_path), MEMBERS)
                            current = list_records.load(row.keeper, item.id)
                            self.assertIs(current.state, states.WORKING)
                            initial, = the_list.question_item_exchanges(current)
                            self.assertEqual(initial.answer, list_exchange.ExchangeAnswer(
                                "Use plan A.", FIRST_REPLY, list_exchange.AnswerRead.NOT_TRACKED))
                        continue
                    if failure in ("withdraw filing recovery", "ordinary withdrawal", "withdraw receipt recovery"):
                        with block_exchange_write(), redirect_stderr(io.StringIO()):
                            update_registration.withdraw(update_registration.ProducerQuestions(OWNER), title)
                        if failure == "withdraw receipt recovery":
                            saved_close = list_records.load(row.keeper, item.id)
                            self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, "Question closed."))
                            initial, = the_list.question_item_exchanges(saved_close)
                            self.assertEqual(the_list.confirmed_exchanges(key, row, (initial,)), frozenset())
                            before = source_path.read_bytes()
                            with redirect_stdout(io.StringIO()) as retry_output:
                                self.assertEqual(the_list.main(argv), 0, errors.getvalue())
                            if words != saved_close.closing_words:
                                self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\nQuestion closed.\n")
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                            self.assertEqual(source_path.read_bytes(), before)
                            self.assertEqual(the_list.confirmed_exchanges(key, row, (initial,)), {initial})
                            continue
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        if failure == "ordinary withdrawal":
                            answer_sources.file_saved_question(update_registration.read_question_record(source_path), MEMBERS)
                            closed = list_records.load(row.keeper, item.id)
                            self.assertEqual((closed.state, closed.closing_words), (states.CLOSED, "Question closed."))
                            continue
                        with patch.object(staff, "caller_identity", return_value=KEEPER.id):
                            self.assertEqual(the_list.main([*argv[:-1], KEEPER.name]), 1)
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        with redirect_stderr(io.StringIO()) as retry_error:
                            self.assertEqual(the_list.main(argv), 0, retry_error.getvalue())
                        self.assertEqual(retry_error.getvalue(), "")
                        closed = list_records.load(row.keeper, item.id)
                        self.assertEqual((closed.state, closed.closing_words), (states.CLOSED, words))
                        answer_sources.file_saved_question(update_registration.read_question_record(source_path), MEMBERS)
                        self.assertEqual(list_records.load(row.keeper, item.id).closing_words, "Question closed.")
                    if pending_retry:
                        with block_exchange_write():
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertIn("The exchange write failed.", errors.getvalue())
                        self.assertEqual(list_records.load(row.keeper, item.id), item)
                        saved_source = source_path.read_bytes()
                        withdrawal = update_registration.list_question_withdrawal(
                            update_registration.read_question_record(source_path))
                        self.assertIsInstance(withdrawal, update_registration.ListQuestionWithdrawal)
                        assert isinstance(withdrawal, update_registration.ListQuestionWithdrawal)
                        self.assertEqual((withdrawal.caller, withdrawal.words), (closer.id, words))
                        with (patch.object(staff, "caller_identity", return_value=retry_closer.id),
                              redirect_stdout(io.StringIO()) as retry_output):
                            retry = [*argv[:4], "Use plan B.", "--source", retry_closer.name]
                            self.assertEqual(the_list.main(retry), 0, errors.getvalue())
                        self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\n{words}\n")
                        self.assertEqual(source_path.read_bytes(), saved_source)
                    elif legacy_receipt_failure:
                        with the_list.lock_exchange_source(key) as locked:
                            receipt = locked.reservation.with_suffix(".saved")
                        original_receipt = receipt.read_bytes()
                        with block_exchange_write():
                            self.assertEqual(the_list.main(argv), 1)
                        saved_close = list_records.load(row.keeper, item.id)
                        self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                        self.assertEqual(receipt.read_bytes(), original_receipt)
                        with patch.object(staff, "caller_identity", return_value=producer.id):
                            if failure == "legacy type edit":
                                result = the_list.main(["update", "--id", item.id, "--item-type", "Enhancement"])
                                self.assertEqual(result, 1)
                                self.assertIn("Finish the saved question close", errors.getvalue())
                            else:
                                self.assertEqual(the_list.main([*argv[:-1], producer.name]), 1)
                                self.assertIn("Only the asker can close this question.", errors.getvalue())
                        self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                        self.assertEqual(receipt.read_bytes(), original_receipt)
                    elif failure == "receipt sync":
                        with the_list.lock_exchange_source(key) as locked:
                            receipt = locked.reservation.with_suffix(".saved")
                            pending = locked.reservation.with_suffix(".pending")
                        original_receipt = receipt.read_bytes()
                        sync_folder = atomic_file.sync_folder

                        def fail_receipt_sync(folder: Path) -> None:
                            if folder == receipt.parent and receipt.read_bytes() != original_receipt:
                                raise OSError("The receipt directory sync failed.")
                            sync_folder(folder)

                        with (patch.object(atomic_file, "sync_folder", fail_receipt_sync),
                              patch.object(the_list, "sync_folder", fail_receipt_sync)):
                            self.assertEqual(the_list.main(argv), 1)
                            pending_close = pending.read_bytes()
                            saved_close = list_records.load(row.keeper, item.id)
                            self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                            self.assertEqual(the_list.main(argv), 1)
                            self.assertEqual(pending.read_bytes(), pending_close)
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                        self.assertEqual(errors.getvalue().count("The receipt directory sync failed."), 2)
                    elif failure in ("journal removal sync", "type edit after journal removal sync"):
                        with the_list.lock_exchange_source(key) as locked:
                            pending = locked.reservation.with_suffix(".pending")

                        def fail_journal_removal_sync(folder: Path) -> None:
                            if folder == pending.parent and not pending.is_file():
                                raise OSError("The journal removal directory sync failed.")
                            atomic_file.sync_folder(folder)

                        previous_umask = os.umask(0o022)
                        try:
                            with patch.object(the_list, "sync_folder", fail_journal_removal_sync):
                                self.assertEqual(the_list.main(argv), 1)
                        finally:
                            _ = os.umask(previous_umask)
                        self.assertIn("The journal removal directory sync failed.", errors.getvalue())
                        self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o600)
                        saved_close = list_records.load(row.keeper, item.id)
                        self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                        if failure == "type edit after journal removal sync":
                            self.assertEqual(the_list.pending_exchanges(key), saved_close.filed_exchanges)
                            with patch.object(staff, "caller_identity", return_value=producer.id):
                                self.assertEqual(the_list.main(["update", "--id", item.id, "--item-type", "Enhancement"]), 0)
                            converted = list_records.load(row.keeper, item.id)
                            self.assertEqual((converted.item_type, converted.state, converted.closing_words),
                                             (list_records.ItemType.ENHANCEMENT, states.CLOSED, words))
                            self.assertEqual(the_list.pending_exchanges(key), ())
                            self.assertEqual(the_list.confirmed_exchanges(key, row, converted.filed_exchanges),
                                             frozenset(converted.filed_exchanges))
                            self.assertEqual(notices, [])
                            continue
                        with redirect_stdout(io.StringIO()) as retry_output:
                            self.assertEqual(the_list.main([*argv[:4], "Use plan B.", *argv[5:]]), 0, errors.getvalue())
                        self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\n{words}\n")
                        self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                    elif working_receipt_sync or failure == "closed source receipt sync":
                        with the_list.lock_exchange_source(key) as locked:
                            receipt_folder = locked.reservation.parent
                        sync_folder = atomic_file.sync_folder

                        def fail_existing_receipt_sync(folder: Path) -> None:
                            if folder == receipt_folder:
                                raise OSError("The existing receipt directory sync failed.")
                            sync_folder(folder)

                        with patch.object(the_list, "sync_folder", fail_existing_receipt_sync):
                            if working_receipt_sync:
                                record = update_registration.read_question_record(source_path)
                                answer_sources.file_saved_question(record, MEMBERS)
                            else:
                                self.assertEqual(the_list.main(argv), 1)
                        self.assertIn("The existing receipt directory sync failed.", errors.getvalue())
                        saved_close = list_records.load(row.keeper, item.id)
                        self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                        self.assertEqual(the_list.confirmed_exchanges(key, row, saved_close.filed_exchanges),
                                         frozenset(saved_close.filed_exchanges))
                        with redirect_stdout(io.StringIO()) as retry_output:
                            self.assertEqual(the_list.main([*argv[:4], "Use plan B.", *argv[5:]]), 0, errors.getvalue())
                        self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\n{words}\n")
                        if working_receipt_sync:
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                            self.assertEqual(notices, [])
                            continue
                    elif failure == "notice receipt sync":
                        with the_list.lock_exchange_source(key) as locked:
                            notice_receipt = locked.reservation.with_suffix(".close-notice")
                        sync_folder = atomic_file.sync_folder

                        def fail_notice_receipt_sync(folder: Path) -> None:
                            if folder == notice_receipt.parent and notice_receipt.is_file():
                                raise OSError("The notice receipt directory sync failed.")
                            sync_folder(folder)

                        with patch.object(atomic_file, "sync_folder", fail_notice_receipt_sync):
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertIn("The notice receipt directory sync failed.", errors.getvalue())
                        saved_close = list_records.load(row.keeper, item.id)
                        self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                        retry = [*argv[:4], "Use plan B.", *argv[5:]]
                        with redirect_stdout(io.StringIO()) as retry_output:
                            self.assertEqual(the_list.main(retry), 0, errors.getvalue())
                        self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\n{words}\n")
                        self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                        self.assertEqual(len(notices), 1)
                        self.assertEqual(the_list.main(retry), 1)
                        self.assertIn("already withdrawn with different closing words.", errors.getvalue())
                    elif failure == "restored pending":
                        with the_list.lock_exchange_source(key) as locked:
                            pending = locked.reservation.with_suffix(".pending")
                        with block_exchange_write():
                            self.assertEqual(the_list.main(argv), 1)
                        pending_close = pending.read_bytes()
                        self.assertEqual(the_list.main(argv), 0, errors.getvalue())
                        saved_close = list_records.load(row.keeper, item.id)
                        before = source_path.read_bytes()
                        _ = pending.write_bytes(pending_close)
                        sync_folder = atomic_file.sync_folder
                        synced_pending = pending_close

                        def sync_pending(folder: Path) -> None:
                            nonlocal synced_pending
                            sync_folder(folder)
                            if folder == pending.parent:
                                synced_pending = pending.read_bytes() if pending.is_file() else b""

                        retry = [*argv[:4], "Use plan B.", *argv[5:]]
                        with (patch.object(the_list, "sync_folder", sync_pending),
                              redirect_stdout(io.StringIO()) as retry_output):
                            self.assertEqual(the_list.main(retry), 0, errors.getvalue())
                        self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\n{words}\n")
                        if synced_pending:
                            _ = pending.write_bytes(synced_pending)
                        self.assertEqual(the_list.main(retry), 1)
                        self.assertIn("already withdrawn with different closing words.", errors.getvalue())
                        self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                        self.assertEqual(source_path.read_bytes(), before)
                    elif fails_notice_send and failure != "notice after pending":
                        self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(errors.getvalue(), f"the_list: {item.id} close is saved. "
                                         + f"Repeat the close to send only the notice to {asker.name}. "
                                         + "The notice service is unavailable.\n")
                        self.assertEqual(list_records.load(row.keeper, item.id).closing_words, words)
                        if checks_notice_conversion:
                            saved_close = list_records.load(row.keeper, item.id)
                            with redirect_stderr(io.StringIO()) as conversion_error:
                                self.assertEqual(the_list.main(["update", "--id", item.id, "--item-type", "Enhancement"]), 1)
                            self.assertEqual(conversion_error.getvalue(), "the_list: Finish the saved question close "
                                             + "before you change the question type.\n")
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                    elif failure == "notice lock failure":
                        with the_list.lock_exchange_source(key) as locked:
                            notice_lock = locked.reservation.with_suffix(".close-notice.lock")
                        notice_lock.mkdir()
                        self.assertEqual(the_list.main(argv), 1)
                        self.assertTrue(errors.getvalue().startswith(f"the_list: {item.id} close is saved. "
                                        + f"Repeat the close to send only the notice to {asker.name}. "))
                        self.assertIn(str(notice_lock), errors.getvalue())
                        saved_close = list_records.load(row.keeper, item.id)
                        self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                        self.assertEqual(notices, [])
                        notice_lock.rmdir()
                    elif failure and failure not in ("producer notice", "closed source", "legacy source details",
                                                      "caller name in log", "Needs me mark", "unread reply",
                                                      "legacy withdrawal", "withdraw filing recovery", "missing asker row",
                                                      "unit showrunner"):
                        with self.subTest(step="first close"), block_exchange_write():
                            self.assertEqual(the_list.main(argv), 1)
                        self.assertEqual(notices, [])
                        saved_close = list_records.load(row.keeper, item.id)
                        if failure == ".saved":
                            self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                            record = update_registration.read_question_record(source_path)
                            assert "list_withdrawal" in record.item
                            _ = record.item["list_withdrawal"].pop("list_state")
                            _ = self.native(f"close-{index}", record.item, asker=asker.id, status="closed")
                        else:
                            with patch.object(staff, "caller_identity", return_value=KEEPER.id):
                                self.assertEqual(the_list.main([*argv[:-1], KEEPER.name]), 1)
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                            self.assertEqual(saved_close, item)
                        if failure in (".pending", "notice after pending"):
                            saved_source = source_path.read_bytes()
                            retry = [*argv[:4], "Use plan B.", *argv[5:]]
                            if failure == "notice after pending":
                                with redirect_stderr(io.StringIO()) as notice_error:
                                    self.assertEqual(the_list.main(retry), 1)
                                self.assertIn("The notice service is unavailable.", notice_error.getvalue())
                                saved_close = list_records.load(row.keeper, item.id)
                                self.assertEqual((saved_close.state, saved_close.closing_words), (states.CLOSED, words))
                            with redirect_stdout(io.StringIO()) as retry_output:
                                self.assertEqual(the_list.main(retry), 0, errors.getvalue())
                            self.assertEqual(retry_output.getvalue(), f"{item.id} closed with saved words:\n{words}\n")
                            self.assertEqual(source_path.read_bytes(), saved_source)
                            retried = list_records.load(row.keeper, item.id)
                            self.assertEqual((retried.state, retried.closing_words), (states.CLOSED, words))
                        if failure == "ordinary recovery":
                            answer_sources.file_saved_question(update_registration.read_question_record(source_path), MEMBERS)
                            self.assertEqual(len(notices), 1)
                        if failure == "Studio conversion":
                            with self.assertRaisesRegex(list_records.ListError, "Finish the saved question close"):
                                _ = the_list.make_work_item(row.keeper, item.id, the_list.WorkItemKind.ENHANCEMENT,
                                                            source=list_records.PAGE_SOURCE)
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                        if failure == "producer type edit":
                            self.assertEqual(the_list.main(["update", "--id", item.id, "--item-type", "Enhancement"]), 1)
                            self.assertIn("Finish the saved question close", errors.getvalue())
                            self.assertEqual(list_records.load(row.keeper, item.id), saved_close)
                    if failure == ".pending":
                        before_retry = source_path.read_bytes()
                        self.assertEqual(the_list.main([*argv[:-1], "another author"]), 0, errors.getvalue())
                        self.assertEqual(source_path.read_bytes(), before_retry)
                    else:
                        self.assertEqual(the_list.main(argv), 0, errors.getvalue())
                    closed = list_records.load(row.keeper, item.id)
                    self.assertIs(closed.state, states.CLOSED)
                    self.assertEqual(closed.closing_words, words)
                    if failure == "unread reply":
                        self.assertEqual(list_records.unread_answer_ids(closed), {list_records.ReturnedAnswerId(key, "followup:1")})
                        self.assertEqual(closed.unread_since, item.unread_since)
                    else:
                        self.assertIs(closed.unread_since, list_records.NoTimestamp.UNSET)
                    close_entries = [(entry.source, entry.what.fields.get("closing_words")) for entry in closed.log
                                     if isinstance(entry.what, list_records.FieldChange) and entry.what.action == "Closed"]
                    self.assertEqual(close_entries, [(source, words)])
                    if failure == "caller name in log" or unit_showrunner or pending_retry:
                        caller_names = [entry.what.fields.get("closer_name") for entry in closed.log
                                        if isinstance(entry.what, list_records.FieldChange) and entry.what.action == "Closed"]
                        self.assertEqual(caller_names, [retry_closer.name if pending_retry else closer.name])
                    if closed_source:
                        reply, = (exchange for exchange in the_list.question_item_exchanges(closed)
                                  if exchange.exchange_id == "followup:1")
                        self.assertEqual(reply.answer, list_exchange.ExchangeAnswer(
                            "Two minutes.", READ, list_exchange.AnswerRead.READ))
                    self.assertEqual(the_list.main(argv), 0)
                    self.assertEqual(list_records.load(row.keeper, item.id), closed)
                    if closer.id == asker.id or failure == "missing asker row":
                        self.assertEqual(notices, [])
                    elif fails_notice_send or failure in (
                            "closed source", "producer notice", "notice lock failure", ".saved", "ordinary recovery",
                            "legacy withdrawal", "withdraw filing recovery", ".pending", "unit showrunner",
                            "parent pending retry"):
                        message = (f"{closer.name} withdrew the question on List item {item.number}: {item.title}\n"
                                   + f"{source}'s closing words:\n{words}")
                        self.assertEqual(notices, [(asker, message)] * (2 if fails_notice_send else 1))
                        if fails_notice_send:
                            self.assertEqual(notice_keys[0], notice_keys[1])
                    if closed_source and closer.id == asker.id:
                        with the_list.lock_exchange_source(key) as locked:
                            receipt = locked.reservation.with_suffix(".saved")
                            saved_receipt = receipt.read_bytes()
                        before = source_path.read_bytes()
                        with redirect_stderr(io.StringIO()) as refused_words:
                            self.assertEqual(the_list.main(["close", "--id", item.id, "--words", "Use plan B.",
                                                            "--source", "nate"]), 1)
                        self.assertEqual(refused_words.getvalue(), "the_list: The source question was already withdrawn.\n")
                        self.assertEqual(source_path.read_bytes(), before)
                        self.assertEqual(list_records.load(row.keeper, item.id), closed)
                        self.assertEqual(receipt.read_bytes(), saved_receipt)
                    if (state is states.NEW and (not closed_source or closer.id != asker.id)
                            or failure == "legacy source details"):
                        record = update_registration.read_question_record(source_path)
                        withdrawal = update_registration.list_question_withdrawal(record)
                        if not isinstance(withdrawal, update_registration.ListQuestionWithdrawal):
                            self.fail("The question record has no saved List close.")
                        self.assertEqual((withdrawal.caller, withdrawal.source, withdrawal.words),
                                         (closer.id, source, words))
                if state is states.NEW or legacy:
                    scope = update_registration.ProducerQuestions(OWNER)
                    table = io.StringIO()
                    with redirect_stdout(table):
                        update_registration.questions_table(scope)
                    self.assertNotIn(title, table.getvalue())
                    with self.assertRaisesRegex(update_registration.RegistrationFailure, "0 open items match"):
                        _ = update_registration.answer(scope, title, only_open=True)
                    if state is states.NEW and not closed_source and failure != "unread reply":
                        prompt, = the_list.question_item_exchanges(closed)
                    else:
                        prompt = next(exchange for exchange in the_list.question_item_exchanges(closed)
                                      if exchange.exchange_id == "initial"
                                      and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE)
                    self.assertIs(prompt.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
                    self.assertEqual(the_list.confirmed_exchanges(key, row, (prompt,)), {prompt})
                    if checks_notice_conversion:
                        with (patch.object(staff, "caller_identity", return_value=producer.id),
                              patch.object(console_text, "require"), redirect_stdout(io.StringIO())):
                            self.assertEqual(the_list.main(["update", "--id", item.id, "--item-type", "Enhancement"]), 0)
                        converted = list_records.load(row.keeper, item.id)
                        self.assertEqual((converted.item_type, converted.state, converted.closing_words),
                                         (list_records.ItemType.ENHANCEMENT, states.CLOSED, words))
                        if failure == "type edit after notice failure":
                            _ = the_list.reopen(row.keeper, item.id, source=producer.name)
                            record = update_registration.read_question_record(source_path)
                            _ = self.native(f"close-{index}", {**record.item, "followups": [
                                {"followup": "How long?", "reply": "Two minutes.", "replied_at": SECOND_REPLY.isoformat()}
                            ]}, asker=asker.id, status="closed")
                            with redirect_stderr(io.StringIO()) as filing_errors:
                                answer_sources.file_saved_question(update_registration.read_question_record(source_path), MEMBERS)
                            self.assertEqual(filing_errors.getvalue(), "")
                            reopened = list_records.load(row.keeper, item.id)
                            self.assertEqual((reopened.state, reopened.closing_words), (states.NEW, ""))
                            close_entries = [entry for entry in reopened.log
                                             if isinstance(entry.what, list_records.FieldChange) and entry.what.action == "Closed"]
                            self.assertEqual(len(close_entries), 1)
                            followup, = (exchange for exchange in reopened.filed_exchanges
                                         if exchange.exchange_id == "followup:1")
                            self.assertEqual(the_list.confirmed_exchanges(key, row, (followup,)), {followup})
                    if legacy_receipt_failure:
                        with (patch.object(staff, "caller_identity", return_value=producer.id),
                              patch.object(console_text, "require"), redirect_stdout(io.StringIO())):
                            self.assertEqual(the_list.main(["update", "--id", item.id, "--item-type", "Enhancement"]), 0)
                        converted = list_records.load(row.keeper, item.id)
                        self.assertEqual((converted.item_type, converted.state, converted.closing_words),
                                         (list_records.ItemType.ENHANCEMENT, states.CLOSED, words))

    def test_an_ordinary_item_cannot_take_the_answered_state(self) -> None:
        changes: the_list.ItemChanges = {"state": list_records.ItemState.ANSWERED}
        with self.assertRaisesRegex(list_records.ListError, "Only a question can be Answered"):
            _ = the_list.add(KEEPER.id, "Check the plan", owner=OWNER.id, source="nate", changes=changes)
        item = the_list.add(KEEPER.id, "Check the plan", owner=OWNER.id, source="nate", changes={})
        with self.assertRaisesRegex(list_records.ListError, "Only a question can be Answered"):
            _ = the_list.update(KEEPER.id, item.id, changes, source="nate")
        self.assertEqual(list_records.load(KEEPER.id, item.id), item)

    def test_question_migration_uses_the_saved_list_acknowledgment(self) -> None:
        key = "submission/question/acknowledged"
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Plan A.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (reply,), reply.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=MEMBERS)
        item = list_records.load(row.keeper, f"L{row.number}")
        store = list_draft.list_records(row.keeper, list_records.ListError)
        with store.locked():
            fields, body = store.read(item.id)
            del fields["question_kind"]
            del fields["question_source_key"]
            fields["state"] = list_records.ItemState.NEW.value
            body = body.removesuffix("\n").rsplit("\n", 1)[0] + "\n"
            store.write(item.id, fields, body)
        read = the_list.mark_read(row.keeper, item.id, source=list_records.PAGE_SOURCE)
        saved_answer = read.filed_exchanges[0].answer
        assert isinstance(saved_answer, list_exchange.ExchangeAnswer)
        self.assertIs(saved_answer.read, list_exchange.AnswerRead.UNREAD)
        self.assertIs(list_records.load(row.keeper, item.id).state, list_records.ItemState.NEW)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        migrated = list_records.load(row.keeper, item.id)
        self.assertIs(migrated.state, list_records.ItemState.CLOSED)
        self.assertEqual(list_records.unread_answer_ids(migrated), frozenset())
        self.assertEqual(migrated.log[:-1], read.log)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(list_records.load(row.keeper, item.id), migrated)

    def test_pending_sent_question_stays_on_review_until_the_receipt_saves(self) -> None:
        key = self.native("pending", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followup": {"text": "Which plan?", "sent": FILED},
        })

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", side_effect=write):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        persisted, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(len(persisted.filed_exchanges), 1)
        _ = change_page.console_folder(self.review)
        snapshot = review_page.build_snapshot(self.review)
        self.assertIn(key, {row["key"] for row in snapshot.entries})
        self.assertEqual(self.migrate(apply=True)[0], 0)
        snapshot = review_page.build_snapshot(self.review)
        self.assertNotIn(key, {row["key"] for row in snapshot.entries})

    def test_move_review_wait_defers_a_question_until_its_list_receipt_saves(self) -> None:
        request = f"r6-{'4' * 32}-question-{OWNER.id}"
        key = self.native("move-without-list-receipt", {
            "since": FILED, "text": "Choose a plan", "question": "Which plan?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followup": {"text": "Which plan?", "sent": FILED},
        })
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[-1]

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.suffix == ".saved":
                raise OSError("Could not save the List receipt.")
            atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

        with patch.object(the_list, "write_text_atomic", side_effect=write):
            self.assertEqual(self.migrate(apply=True)[0], 1)
        item, = the_list.records(KEEPER.id, include_closed=True)
        destination = list_destination.ListDestination(KEEPER.id, item.number)
        source = f"submission/question/{request}"
        self.assertEqual(the_list.confirmed_exchanges(source, destination, item.filed_exchanges), frozenset())
        before = path.read_bytes()
        pending = next(card for card in review_items.read(self.review, members=MEMBERS) if card.key == key)
        self.assertTrue(review_items.can_move_wait(pending))
        self.assertEqual(the_list.move_review_waits(self.review, MEMBERS), [])
        self.assertEqual(the_list.records(KEEPER.id, include_closed=True), [item])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.confirmed_exchanges(source, destination, item.filed_exchanges),
                         frozenset(item.filed_exchanges))
        self.assertEqual(the_list.move_review_waits(self.review, MEMBERS), [])
        self.assertEqual(the_list.records(KEEPER.id, include_closed=True), [item])
        self.assertEqual(path.read_bytes(), before)
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        with store.locked():
            self.assertEqual(store.next_number(), item.number + 1)

    def test_question_filing_rechecks_a_move_that_finished_after_planning(self) -> None:
        request = f"r6-{'5' * 32}-question-{OWNER.id}"
        key = self.native("move-after-planning", {
            "since": FILED, "text": "Choose a plan", "question": "Which plan?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followup": {"text": "Which plan?", "sent": FILED},
        })
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        exchange, = inventory.exchanges
        self.assertIs(exchange.question_route, answer_sources.QuestionRoute.NEW)
        destination, = the_list.move_review_waits(self.review, MEMBERS)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(answer_sources.migrate(inventory, MEMBERS, apply=True), 0)
        item, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(item.number, destination.number)
        self.assertEqual(item.report, list_records.ListReport(list_records.ReportKind.QUESTION, key, "Choose a plan"))
        self.assertIs(item.native_question, list_records.NoQuestionItem.ORDINARY)
        self.assertEqual([filed.source_key for filed in item.filed_exchanges], [exchange.source_key])

    def test_migration_closes_questions_that_nate_already_answered(self) -> None:
        fields: update_registration.OutstandingItem = {"since": FILED, "text": "Choose a plan",
                                                        "question": "Which plan?"}
        closed_key = self.native("answered-before-512", {**fields, "review_log": encode((
            ReviewLog(FIRST_REPLY, "nate", "answer: Use plan A."),))}, status="closed")
        open_key = self.native("waiting-for-nate", fields)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        items = {item.filed_exchanges[0].source_key: item for item in the_list.records(KEEPER.id, include_closed=True)}
        closed = items[closed_key]
        self.assertEqual((items[open_key].state, items[open_key].marks),
                         (list_records.ItemState.NEW, {list_records.ItemMark.NEEDS_ME}))
        self.assertIs(closed.question_kind, list_records.QuestionItemKind.TO_NATE)
        for item in (closed, items[open_key]):
            self.assertEqual(item.requested_by, ASKER.id)
            self.assertEqual(next(the_list.log_field_changes(item))["requested_by"], ASKER.id)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        self.assertEqual(closed.log[-1].what, list_records.FieldChange(
            "Closed", {"closing_words": "Closed when questions became items"}))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(list_records.load(KEEPER.id, closed.id), closed)

    def test_migration_moves_a_closed_sent_question_with_an_unread_reply_to_answered(self) -> None:
        key = self.native("closed-linked-question", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin("request-1234567890")),
            "followups": [{"followup": "Which plan?", "reply": "Plan A.", "replied_at": FIRST_REPLY.isoformat()}],
        })
        number = the_list.add_review_item(KEEPER.id, "Which plan?", item_type=list_records.ItemType.QUESTION, owner=OWNER.id, producer=OWNER.id, unit="",
            words="Which plan?", evidence="", review_key=key, source="nate via New item",
            reservation=self.root / "list-number")
        identity = f"L{number}"
        closed = the_list.close(KEEPER.id, identity, "The first plan is ready.", source="nate")
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        exchanges = tuple(list_exchange.FiledExchange.from_exchange(exchange) for exchange in inventory.exchanges)
        self.assertTrue(exchanges)
        projected = the_list.project_question_migration(closed, exchanges, model=list_settings.Model.OLD,
            submission_question=inventory.exchanges[0].question_origin)
        self.assertIs(projected.state, list_records.ItemState.ANSWERED)
        self.assertEqual(list_records.load(KEEPER.id, identity), closed)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved = list_records.load(KEEPER.id, identity)
        self.assertIs(saved.state, list_records.ItemState.ANSWERED)
        self.assertEqual(saved.native_question, projected.native_question)
        self.assertEqual(list_records.unread_answer_ids(saved), list_records.unread_answer_ids(projected))
        self.assertTrue(list_records.unread_answer_ids(saved))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(list_records.load(KEEPER.id, identity), saved)

    def test_migration_uses_the_original_request_for_a_legacy_list_question(self) -> None:
        request = f"r6-{'1' * 32}-question-{OWNER.id}"
        key = self.native("legacy-list-question", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followups": [{"followup": "Which plan?", "reply": "Plan A.", "replied_at": FIRST_REPLY.isoformat()}],
            "review_log": encode((ReviewLog(READ, "nate", "read"),)),
        })
        address = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION, OWNER.id, "Q1", request)
        evidence = "/console/review.html?show=all#" + urlencode({"show": "open", "jump": address})
        item = the_list.add(KEEPER.id, "Which plan?", owner=OWNER.id, source=list_records.PAGE_SOURCE,
                            changes={"state": list_records.ItemState.WORKING, "evidence": evidence})
        _ = the_list.link(KEEPER.id, item.id, (key,), source=list_records.PAGE_SOURCE)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved = list_records.load(KEEPER.id, item.id)
        self.assertEqual(saved.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}"))
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertFalse(list_records.unread_answer_ids(saved))

    def test_migration_files_a_transferred_question_on_its_reserved_row(self) -> None:
        self.check_transferred_question_destination(reserved=True)

    def test_migration_files_a_transferred_question_using_the_move_receipt(self) -> None:
        self.check_transferred_question_destination(reserved=False)

    def test_question_resolver_keeps_the_reservation_when_a_second_item_links_the_question(self) -> None:
        request, key, number, _ = self.transfer_linked_question(reserved=True)
        record = update_registration.read_review_question(
            record_store.default_question_folder(ASKER.id) / "question-after-transfer.md", ASKER.id)
        second = the_list.add(KEEPER.id, "Duplicate link", owner=OWNER.id, source="nate", changes={})
        current = review_items.question_record_key(record)
        second = the_list.link(KEEPER.id, second.id, (key, current), source="nate")
        entry = list_records.ScannedListRow(KEEPER.id, second)
        links = answer_sources.ReviewListLinks(current={current: [entry]}, created={current: [entry]})
        origin = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}")
        destination = list_destination.ListDestination(KEEPER.id, number)
        self.assertEqual(answer_sources.resolve_legacy_question_destination(origin, links, record=record),
                         answer_sources.ResolvedQuestionDestination(destination, origin))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(list_records.load(KEEPER.id, f"L{number}").native_question, origin)
        self.assertEqual(list_records.load(KEEPER.id, second.id), second)

    def test_question_resolver_uses_the_creation_link_after_unlink_before_the_first_exchange(self) -> None:
        request = f"r6-{'3' * 32}-question-{OWNER.id}"
        key = self.native("unlinked-first", {"since": FILED, "text": "Which plan?", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followup": {"text": "Which plan?", "sent": FILED}})
        number = the_list.add_review_item(KEEPER.id, "Which plan?", item_type=list_records.ItemType.QUESTION, owner=OWNER.id, producer=OWNER.id, unit="",
            words="Which plan?", evidence="/console/review.html#" + urlencode({"jump": key}), review_key=key,
            source="nate via New item", reservation=self.root / "legacy-number")
        row = the_list.unlink(KEEPER.id, f"L{number}", (key,), source="nate")
        self.assertEqual(row.reviews, ())
        record = update_registration.read_review_question(record_store.default_question_folder(OWNER.id) / "unlinked-first.md", OWNER.id)
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}")
        links = answer_sources.ReviewListLinks(created={key: [list_records.ScannedListRow(KEEPER.id, row)]})
        self.assertEqual(answer_sources.resolve_legacy_question_destination(native, links, record=record),
            answer_sources.ResolvedQuestionDestination(list_destination.ListDestination(KEEPER.id, number), native))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual((saved.id, saved.reviews, saved.native_question), (row.id, (), native))

    def test_question_resolver_allows_a_new_row_without_destination_history(self) -> None:
        request = f"r6-{'4' * 32}-question-{OWNER.id}"
        _ = self.native("no-destination-history", {"since": FILED, "text": "Which plan?", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followup": {"text": "Which plan?", "sent": FILED}})
        record = update_registration.read_review_question(
            record_store.default_question_folder(OWNER.id) / "no-destination-history.md", OWNER.id)
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}")
        self.assertIs(answer_sources.resolve_legacy_question_destination(native, answer_sources.ReviewListLinks(), record=record),
                      answer_sources.QuestionRoute.NEW)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(saved.native_question, native)

    def test_question_resolver_leaves_a_receipt_without_an_original_link_unresolved(self) -> None:
        request = f"r6-{'5' * 32}-question-{OWNER.id}"
        key = self.native("receipt-without-original", {"since": FILED, "text": "Which plan?", "question": "Which plan?",
            "review_id": "Q1", "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followup": {"text": "Which plan?", "sent": FILED}})
        path = record_store.default_question_folder(OWNER.id) / "receipt-without-original.md"
        folder = review_submissions.image_folder(origin(request)).parent
        receipt = review_submissions.NativeSubmissionDestination("Q1", new_item_dialog.SubmissionKind.QUESTION,
            OWNER.id, request, origin(request).request_digest, path, path, OWNER.id)
        review_submissions._write_location(folder / "receipt.json", receipt)  # pyright: ignore[reportPrivateUsage]
        row = the_list.add(KEEPER.id, "Link added later", owner=OWNER.id, source="nate", changes={})
        row = the_list.link(KEEPER.id, row.id, (key,), source="nate")
        record = update_registration.read_review_question(path, OWNER.id)
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}")
        links = answer_sources.ReviewListLinks(current={key: [list_records.ScannedListRow(KEEPER.id, row)]})
        self.assertIs(answer_sources.resolve_legacy_question_destination(native, links, record=record),
                      answer_sources.QuestionRoute.UNRESOLVED)
        status, output = self.migrate(apply=True)
        self.assertEqual(status, 0)
        self.assertIn("Unresolved question destinations: 1", output)
        self.assertEqual(the_list.records(KEEPER.id, include_closed=True), [row])

    def transfer_linked_question(self, *, reserved: bool) -> tuple[str, str, int, Path]:
        request = f"r6-{'2' * 32}-question-{OWNER.id}"
        submission = origin(request)
        key = self.native("question-before-transfer", {
            "since": FILED, "text": "Which plan?", "question": "Which plan?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(submission),
            "followup": {"text": "Which plan?", "sent": FILED},
        })
        folder = review_submissions.image_folder(submission).parent
        folder.mkdir(parents=True)
        if reserved:
            _ = (folder / "list-filing.json").write_text(json.dumps({
                "keeper": KEEPER.id, "owner": OWNER.id, "producer": OWNER.id, "unit": "", "source": "nate via New item",
            }), encoding="utf-8")
        number = the_list.add_review_item(KEEPER.id, "Which plan?", item_type=list_records.ItemType.QUESTION, owner=OWNER.id, producer=OWNER.id, unit="",
            words="Which plan?", evidence="/console/review.html#" + urlencode({"jump": key}), review_key=key,
            source="nate via New item", reservation=(folder if reserved else self.root) / "list-number")
        source = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[1]
        receipt = review_submissions.NativeSubmissionDestination("Q1", new_item_dialog.SubmissionKind.QUESTION,
            OWNER.id, request, submission.request_digest, source, source, OWNER.id)
        review_submissions._write_location(folder / "receipt.json", receipt)  # pyright: ignore[reportPrivateUsage]
        destination = record_store.default_question_folder(ASKER.id) / "question-after-transfer.md"
        destination.parent.mkdir(parents=True)
        document = self.root / "parent.md"
        document.touch()
        move = tidy_wrapped.ReviewRecordMove.plan(source, destination, OWNER.id, ASKER.id, "Q1",
                                                 new_item_dialog.SubmissionKind.QUESTION, submission)
        with review_later.locked() as later:
            tidy_wrapped.apply_review_moves([move], document, update_registration.QuestionStaff.for_record(MEMBERS), later)
        self.assertFalse(source.exists())
        current = update_registration.read_review_question(destination, ASKER.id)
        self.assertEqual(review_submissions.native_origin(current), submission)
        self.assertNotEqual(review_items.question_record_key(current), key)
        return request, key, number, folder

    def check_transferred_question_destination(self, *, reserved: bool) -> None:
        request, key, number, folder = self.transfer_linked_question(reserved=reserved)
        self.assertEqual((folder / "list-number").exists(), reserved)
        self.assertTrue((folder / "moved.json").is_file())
        record = update_registration.read_review_question(
            record_store.default_question_folder(ASKER.id) / "question-after-transfer.md", ASKER.id)
        original = list_records.load(KEEPER.id, f"L{number}")
        links = answer_sources.ReviewListLinks(created={key: [list_records.ScannedListRow(KEEPER.id, original)]})
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}")
        self.assertEqual(answer_sources.resolve_legacy_question_destination(native, links, record=record),
            answer_sources.ResolvedQuestionDestination(list_destination.ListDestination(KEEPER.id, number), native))
        dry_status, preview = self.migrate(apply=False)
        self.assertEqual(dry_status, 0)
        self.assertIn("sent-question/scoped-reply: sources=1 exchanges=1 linked=1 new-rows=0", preview)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(saved.number, number)
        self.assertEqual(saved.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}"))
        self.assertEqual(saved.reviews, (key,))
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        with store.locked():
            self.assertEqual(store.next_number(), number + 1)
            fields, body = store.read(saved.id)
            del fields["question_source_key"]
            store.write(saved.id, fields, body)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(list_records.load(KEEPER.id, saved.id), saved)

    def test_migration_leaves_a_transferred_question_without_verified_destination_unresolved(self) -> None:
        request, _, number, folder = self.transfer_linked_question(reserved=False)
        moved = folder / "moved.json"
        receipt = folder / "receipt.json"
        original = moved.read_text(encoding="utf-8")
        _ = moved.write_text(original.replace("1" * 64, "0" * 64), encoding="utf-8")
        key = f"submission/question/{request}"
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        row = list_records.load(KEEPER.id, f"L{number}")
        self.assertFalse((folder / "list-number").exists())
        for proof in ("wrong digest", "missing move receipt", "missing both receipts"):
            with self.subTest(proof=proof):
                if proof == "missing move receipt":
                    moved.unlink()
                if proof == "missing both receipts":
                    receipt.unlink()
                for apply in (False, True):
                    status, log = self.migrate(apply=apply)
                    self.assertEqual(status, 0)
                    self.assertIn("Unresolved question destinations: 1", log)
                    self.assertIn(f"{key}: no verified List destination", log)
                self.assertEqual(the_list.records(KEEPER.id, include_closed=True), [row])
                with store.locked():
                    self.assertEqual(store.next_number(), number + 1)

    def test_migration_reports_an_unresolved_keyless_row_and_files_the_next_question(self) -> None:
        request, _, number, folder = self.transfer_linked_question(reserved=False)
        (folder / "moved.json").unlink()
        key = f"submission/question/{request}"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER, ASKER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        identity = f"L{number}"
        with store.locked():
            fields, body = store.read(identity)
            fields["question_kind"] = list_records.QuestionItemKind.FROM_NATE.value
            fields["filed_exchanges"] = list_exchange.encode((list_exchange.FiledExchange.from_exchange(exchange),))
            store.write(identity, fields, body)

        valid_key = "submission/question/reserved-keyless"
        with the_list.lock_exchange_source(valid_key) as source:
            reserved = the_list.file_exchanges(source, (replace(exchange, source_key=valid_key),), exchange.question,
                                              linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
        with store.locked():
            valid_fields, valid_body = store.read(f"L{reserved.number}")
            del valid_fields["question_source_key"]
            store.write(f"L{reserved.number}", valid_fields, valid_body)

        next_key = self.native("independent-ask", {"since": FILED, "text": "Pick a route", "question": "Which route?"})
        for apply in (False, True):
            status, output = self.migrate(apply=apply)
            self.assertEqual(status, 0)
            self.assertIn("Unresolved question destinations: 1", output)
            self.assertIn(f"{key}: no verified List destination", output)
            self.assertIn(f"{KEEPER.id}/{identity}: cannot resolve the original question source", output)
        self.assertEqual(store.read(identity), (fields, body))
        self.assertEqual(list_records.load(KEEPER.id, f"L{reserved.number}").native_question,
            list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, valid_key))
        self.assertEqual(list_records.load(KEEPER.id, f"L{reserved.number + 1}").native_question,
            list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, next_key))
        with store.locked():
            self.assertEqual(store.next_number(), reserved.number + 2)

    def test_unlinked_staff_question_files_on_its_original_item_through_planning_and_final_pass(self) -> None:
        key = self.native("original-staff-question", {"since": FILED, "text": "Choose a plan", "question": "Which plan?"})
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, key)
        number = the_list.add_review_item(KEEPER.id, "Choose a plan", item_type=list_records.ItemType.QUESTION, owner=OWNER.id, producer=OWNER.id, unit="",
            words="Which plan?", evidence="/console/review.html#" + urlencode({"jump": key}), review_key=key,
            source="nate via New item", reservation=self.root / "staff-list-number")
        identity = f"L{number}"
        _ = the_list.unlink(KEEPER.id, identity, (key,), source="nate")
        destination = list_destination.ListDestination(KEEPER.id, number)
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        exchange, = inventory.exchanges
        self.assertEqual(exchange.question_route, answer_sources.ResolvedQuestionDestination(destination, native))

        # Model a legacy writer that saved the exchange but left the item ordinary.
        with the_list.lock_exchange_source(key) as source:
            self.assertEqual(the_list.file_exchanges(source, (exchange,), exchange.question, linked=destination,
                                                   owner=OWNER.id, members=MEMBERS), destination)
        self.assertIs(list_records.load(KEEPER.id, identity).native_question, list_records.NoQuestionItem.ORDINARY)
        status, output = self.migrate(apply=True)
        self.assertEqual(status, 0)
        self.assertIn("staff-question: sources=0 exchanges=0 linked=0 new-rows=0 unchanged=1", output)
        item, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual((item.number, item.reviews, item.native_question), (number, (), native))
        self.assertEqual((item.state, item.marks),
                         (list_records.ItemState.NEW, {list_records.ItemMark.NEEDS_ME}))

    def test_move_review_wait_preserves_the_requester_for_each_question_direction(self) -> None:
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a plan", "question": "Which plan?",
            "followup": {"text": "Which plan?", "sent": FILED},
        }
        staff_key = self.native("staff-wait", fields)
        request = f"r6-{'3' * 32}-question-{OWNER.id}"
        nate_key = self.native("nate-wait", {**fields, "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin(request))})

        self.assertEqual(len(the_list.move_review_waits(self.review, MEMBERS)), 2)
        items = {item.report.evidence_key: item for item in the_list.records(KEEPER.id)
                 if isinstance(item.report, list_records.ListReport)}
        for key, requester in ((staff_key, ASKER.id), (nate_key, list_records.RequestedBy.NATE)):
            with self.subTest(key=key):
                item = items[key]
                self.assertEqual(item.requested_by, requester)
                self.assertEqual(next(the_list.log_field_changes(item))["requested_by"], requester)

    def test_move_review_wait_question_report_keeps_its_destination_and_ordinary_workflow(self) -> None:
        request = f"r6-{'3' * 32}-question-{OWNER.id}"
        submission = origin(request)
        physical = self.native("moved-wait", {
            "since": FILED, "text": "Choose a plan", "question": "Which plan?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(submission),
            "followup": {"text": "Which plan?", "sent": FILED},
        })
        path = record_store.default_question_folder(OWNER.id) / physical.rsplit("/", 1)[1]
        receipt = review_submissions.NativeSubmissionDestination("Q1", new_item_dialog.SubmissionKind.QUESTION,
            OWNER.id, request, submission.request_digest, path, path, OWNER.id)
        folder = review_submissions.image_folder(submission).parent
        review_submissions._write_location(folder / "receipt.json", receipt)  # pyright: ignore[reportPrivateUsage]
        destination, = the_list.move_review_waits(self.review, MEMBERS)
        key = f"submission/question/{request}"
        self.assertIs(the_list.exchange_reservation(key), the_list.NextNumber.AVAILABLE)
        item, = the_list.records(KEEPER.id)
        saved = item.report
        assert isinstance(saved, list_records.ListReport)
        self.assertEqual((saved.kind, saved.evidence_key), (list_records.ReportKind.QUESTION, physical))
        record = update_registration.read_review_question(path, OWNER.id)
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, key)
        other = replace(item, number=item.number + 1)
        wrong = answer_sources.ReviewListLinks(current={physical: [list_records.ScannedListRow(KEEPER.id, other)]})
        self.assertIs(answer_sources.resolve_legacy_question_destination(native, wrong, record=record),
                      answer_sources.QuestionRoute.UNRESOLVED)
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        exchange, = inventory.exchanges
        self.assertEqual(exchange.question_route,
                         answer_sources.ResolvedQuestionDestination(destination, list_records.NoQuestionItem.ORDINARY))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        filed, = the_list.records(KEEPER.id)
        self.assertEqual((filed.number, filed.report, filed.state), (item.number, saved, item.state))
        self.assertIs(filed.question_kind, list_records.NoQuestionItem.ORDINARY)
        self.assertEqual([row.source_key for row in filed.filed_exchanges], [key])

    def test_keyless_question_without_a_native_record_shows_as_an_ordinary_list_item(self) -> None:
        item = the_list.add(KEEPER.id, "Visible legacy row", owner=OWNER.id, source="nate", changes={})
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        with store.locked():
            fields, body = store.read(item.id)
            fields["question_kind"] = list_records.QuestionItemKind.FROM_NATE.value
            fields["state"] = list_records.ItemState.ANSWERED.value
            store.write(item.id, fields, body)
        with redirect_stderr(io.StringIO()) as notices:
            page = list_page.render(self.review, include_counts=False, query="show=all").decode()
        self.assertIn('data-title="visible legacy row"', page)
        self.assertNotIn(' data-question-item=""', page)
        self.assertEqual([line for line in notices.getvalue().splitlines() if "List question conversion" in line],
                         [f"List question conversion for {KEEPER.id}/{item.id}: no saved source key."])
        self.assertEqual(store.read(item.id), (fields, body))
        self.assertIn(f"{KEEPER.id}/{item.id}: cannot resolve the original question source", self.migrate(apply=True)[1])
        self.assertEqual(store.read(item.id), (fields, body))

    def test_migration_calls_the_same_resolver_for_planning_conversion_and_apply(self) -> None:
        request, _, number, _ = self.transfer_linked_question(reserved=True)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        store = list_draft.list_records(KEEPER.id, list_records.ListError)
        identity = f"L{number}"
        with store.locked():
            fields, body = store.read(identity)
            del fields["question_source_key"]
            store.write(identity, fields, body)

        _ = self.native("pending-apply", {"since": FILED, "text": "Which route?", "question": "Which route?",
            "review_id": "Q2", "review_submission": new_item_dialog.stored_submission(origin("pending-apply-request")),
            "followup": {"text": "Which route?", "sent": FILED}})
        native = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, f"submission/question/{request}")
        pending = list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, "submission/question/pending-apply-request")
        resolver = answer_sources.resolve_legacy_question_destination
        with patch.object(answer_sources, "resolve_legacy_question_destination", wraps=resolver) as resolve:
            inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
            self.assertTrue(any(call.args[0] == pending for call in resolve.call_args_list))
            self.assertEqual(inventory.keyless[0].origin, native)
            resolve.reset_mock()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(answer_sources.migrate(inventory, MEMBERS, apply=True), 0)
            self.assertTrue(any(call.args[0] == native for call in resolve.call_args_list))
            self.assertTrue(any(call.args[0] == pending for call in resolve.call_args_list))
        self.assertEqual(list_records.load(KEEPER.id, identity).native_question, native)
        self.assertEqual(list_records.load(KEEPER.id, f"L{number + 1}").native_question, pending)

    def test_question_migration_keeps_replies_read_after_legacy_park_or_close(self) -> None:
        for action in ("Park", "Close"):
            key = f"submission/question/read-by-{action.lower()}"
            reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER, OWNER.id,
                list_exchange.ExchangeAnswer("Plan A.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (reply,), reply.question, linked=the_list.NextNumber.AVAILABLE,
                                              owner=OWNER.id, members=MEMBERS)
            identity = f"L{row.number}"
            store = list_draft.list_records(row.keeper, list_records.ListError)
            with store.locked():
                fields, body = store.read(identity)
                del fields["question_kind"]
                del fields["question_source_key"]
                fields["state"] = list_records.ItemState.WORKING.value
                body = body.removesuffix("\n").rsplit("\n", 1)[0] + "\n"
                store.write(identity, fields, body)
            with patch.object(the_list, "now", return_value=READ):
                if action == "Park":
                    read = the_list.park(row.keeper, identity, READ + timedelta(days=1), source="nate")
                else:
                    read = the_list.close(row.keeper, identity, "Plan A works.", source="nate")
            self.assertFalse(list_records.unread_answer_ids(read))
            if action == "Close":
                with store.locked():
                    fields, body = store.read(identity)
                    fields["question_kind"] = list_records.QuestionItemKind.FROM_NATE.value
                    store.write(identity, fields, body)

        self.assertEqual(self.migrate(apply=True)[0], 0)
        first = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(len(first), 2)
        for saved in first:
            self.assertIs(saved.state, list_records.ItemState.CLOSED)
            self.assertFalse(list_records.unread_answer_ids(saved))
            self.assertEqual(len(saved.legacy_read_replies), 1)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.records(KEEPER.id, include_closed=True), first)

    def test_legacy_question_keeps_its_first_link_when_the_second_files_first(self) -> None:
        first, second = (self.native(name, {
            "since": FILED, "text": words, "question": words, "review_id": identity,
            "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followup": {"text": words, "sent": FILED},
        }) for name, words, identity, request in (
            ("original", "Which plan?", "Q1", "request-original"),
            ("second", "Which route?", "Q2", "request-second"),
        ))
        number = the_list.add_review_item(KEEPER.id, "Which plan?", item_type=list_records.ItemType.QUESTION, owner=OWNER.id, producer=OWNER.id, unit="",
            words="Which plan?", evidence="", review_key=first, source="nate via New item",
            reservation=self.root / "list-number")
        item = the_list.link(KEEPER.id, f"L{number}", (second,), source="nate")
        folder = record_store.default_question_folder(OWNER.id)
        for key, expected_origin in (
            (second, list_records.NoQuestionItem.ORDINARY),
            (first, list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, "submission/question/request-original")),
        ):
            record = update_registration.read_review_question(folder / key.rsplit("/", 1)[1], OWNER.id)
            answer_sources.file_saved_question(record, MEMBERS)
            saved = list_records.load(KEEPER.id, item.id)
            self.assertEqual(saved.native_question, expected_origin)
            self.assertEqual(saved.reviews, (first, second))
        saved = list_records.load(KEEPER.id, item.id)
        self.assertEqual({exchange.source_key for exchange in saved.filed_exchanges},
                         {"submission/question/request-original", "submission/question/request-second"})

    def test_conversion_saves_the_original_question_source_before_loading(self) -> None:
        primary = "submission/question/original-legacy"
        secondary = "submission/question/linked-later"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, primary, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which plan?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(primary) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question,
                                          linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
        identity = f"L{row.number}"
        with the_list.lock_exchange_source(secondary) as source:
            _ = the_list.file_exchanges(source, (replace(exchange, source_key=secondary),), exchange.question,
                                        linked=row, owner=OWNER.id, members=MEMBERS)
        store = list_draft.list_records(row.keeper, list_records.ListError)
        with store.locked():
            fields, body = store.read(identity)
            del fields["question_source_key"]
            exchanges = list_exchange.decode(fields["filed_exchanges"])
            fields["filed_exchanges"] = list_exchange.encode(tuple(reversed(exchanges)))
            store.write(identity, fields, body)

        with patch.object(list_records, "native_question_origins") as infer, redirect_stderr(io.StringIO()):
            self.assertIs(list_records.load(row.keeper, identity).native_question, list_records.NoQuestionItem.ORDINARY)
        infer.assert_not_called()
        self.assertEqual(self.migrate(apply=True)[0], 0)
        with store.locked():
            fields, body = store.read(identity)
            self.assertEqual(fields["question_source_key"], primary)
            fields["filed_exchanges"] = list_exchange.encode(exchanges)
            store.write(identity, fields, body)
        with patch.object(list_records, "native_question_origins") as infer:
            saved = list_records.load(row.keeper, identity)
            self.assertEqual(saved.native_question, list_records.NativeQuestionItem(list_records.QuestionItemKind.FROM_NATE, primary))
            infer.assert_not_called()

    def test_work_item_keeps_its_queue_place_while_a_question_to_nate_is_open(self) -> None:
        item = the_list.add(KEEPER.id, "Choose the plan", owner=ASKER.id, source="nate",
                            changes={"item_type": list_records.ItemType.TASK})
        _ = the_list.queue_item(KEEPER.id, item.id, top=False, source="nate")
        key = "question/staff/plan.md"
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which plan?", START, ASKER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        destination = list_destination.ListDestination(KEEPER.id, item.number)

        def file(exchange: list_exchange.Exchange) -> list_records.ListItem:
            with the_list.lock_exchange_source(key) as source:
                self.assertEqual(the_list.file_exchanges(source, (exchange,), item.title, linked=destination,
                                                        owner=ASKER.id, members=MEMBERS), destination)
            return list_records.load(KEEPER.id, item.id)

        waiting = file(prompt)
        self.assertEqual((waiting.state, waiting.marks),
                         (list_records.ItemState.QUEUED, {list_records.ItemMark.NEEDS_ME}))
        row, = the_list.owner_queue(ASKER.id, (waiting,), MEMBERS)
        self.assertEqual((row.place, row.mark), (1, "Needs me"))

        reply = list_exchange.ExchangeAnswer("Use plan A.", FIRST_REPLY, list_exchange.AnswerRead.NOT_TRACKED)
        answered = file(replace(prompt, answer=reply))
        self.assertEqual((answered.state, answered.marks), (waiting.state, set()))
        self.assertEqual(answered.filed_exchanges[0].answer, reply)
        row, = the_list.owner_queue(ASKER.id, (answered,), MEMBERS)
        self.assertEqual((row.place, row.mark), (1, None))

    def test_studio_followup_reply_moves_the_question_to_answers(self) -> None:
        key = "question/staff/asked.md"
        incoming = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which plan?", START, ASKER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Plan A.", FIRST_REPLY, list_exchange.AnswerRead.NOT_TRACKED))
        with the_list.lock_exchange_source(key) as source:
            destination = the_list.file_exchanges(source, (incoming,), incoming.question,
                linked=the_list.NextNumber.AVAILABLE, owner=ASKER.id, members=MEMBERS)
        item = list_records.load(destination.keeper, f"L{destination.number}")
        self.assertIs(item.state, list_records.ItemState.WORKING)
        with patch.object(change_page, "send_question") as send:
            delivery = list_question_delivery.ask_question(KEEPER.id, item.id,
                list_records.PageRequest("followup", "question", "What did the check show?"),
                change_page.DeliveryStatus(self.review))
            send.assert_not_called()
        assert isinstance(delivery, change_page.PageQuestionSend)
        if isinstance(delivery.job, change_page.QuestionJob):
            delivery.job.release()
        with (patch.object(staff, "caller_identity", return_value=KEEPER.id),
              patch.object(console_text, "settle", return_value=console_text.Settled("Plan A works.")),
              redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "Plan A works."]), 0)
        answered = list_records.load(KEEPER.id, item.id)
        self.assertIs(answered.state, list_records.ItemState.ANSWERED)
        self.assertEqual(list_records.unread_answer_ids(answered), {"Q1"})
        page = list_page.render(self.review, include_counts=False, query="show=needs-me")
        self.assertIn(b'data-question-read', page)
        detail = list_page.render_item_detail(self.review, list_page.ListRecord(KEEPER.id, answered),
            status=change_page.DeliveryStatus(self.review), review_records=list_page.LinkedReviewRead.FROM_DISK)
        self.assertIn(b'value="read">Mark read</button>', detail)
        read = the_list.mark_read(KEEPER.id, item.id, source=list_records.PAGE_SOURCE)
        # List 2495: Mark read on the last answer closes the question.
        self.assertIs(read.state, list_records.ItemState.CLOSED)
        self.assertEqual(list_records.unread_answer_ids(read), frozenset())

    def test_filed_reply_round_trips_its_verified_origins(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?", "saved"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."))
        original = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The east side."))
        self.assertEqual(self.migrate_change(original)[0], 0)
        row, = the_list.records(KEEPER.id)
        filed, = row.filed_exchanges
        binding = filed.binding
        self.assertIsInstance(binding, list_exchange.ExchangeBinding)
        assert isinstance(binding, list_exchange.ExchangeBinding)
        self.assertEqual(binding.question, list_exchange.QuestionSlot("saved"))
        self.assertIsInstance(binding.reply, list_exchange.LoggedReply)
        assert isinstance(binding.reply, list_exchange.LoggedReply)
        self.assertEqual(binding.reply.position, 1)
        self.assertEqual(len(binding.reply.digest), 64)

    def test_repeated_questions_without_a_locator_keep_their_own_ids(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."),
               ReviewLog(SECOND_ASK, "nate", "question: Which side?"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The east side."))
        original = self.change_with_log(log, delivery_state.AnsweredQuestion("second", "Which side?", "The east side."))
        assert isinstance(original.source, review_items.ChangeSource)
        original = replace(original, source=replace(original.source, answered_by=OWNER.id, answered_at=SECOND_REPLY))
        old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, original.key, "question:first",
            list_exchange.Direction.ANSWER_TO_NATE, "Which side?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("The east side.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(original.key) as locked:
            row = the_list.file_exchanges(locked, (old,), "Which side?", linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=MEMBERS)
        self.assertEqual(self.migrate_change(original)[0], 0)
        saved = list_records.load(row.keeper, f"L{row.number}").filed_exchanges
        self.assertEqual([exchange.exchange_id for exchange in saved], ["question:first", "question:second"])
        _ = self.check_change_handoff(original, frozenset(), unread=True)

    def test_migration_retains_the_id_already_filed_for_a_legacy_reply(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."))
        answered = delivery_state.AnsweredQuestion("saved", "Which side?", "The east side.")
        original = self.change_with_log(log, answered)
        earlier_filing = list_exchange.Exchange(
            list_exchange.Source.SCOPED_REPLY, original.key, "question:saved", list_exchange.Direction.ANSWER_TO_NATE,
            "Which side?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("The east side.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(original.key) as locked:
            row = the_list.file_exchanges(locked, (earlier_filing,), "Which side?",
                                         linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
        read_log = (*log, ReviewLog(READ, "nate", "Marked read"))
        changed_slot = delivery_state.OpenQuestion("later", "How long?", delivery_state.NoDelivery())
        for item in (self.change_with_log(read_log, answered),
                     self.change_with_log((*read_log, ReviewLog(SECOND_ASK, "nate", "question: How long?", "later")),
                                          changed_slot)):
            with (patch.object(review_items, "read", return_value=[item]),
                  patch.object(review_items, "read_current", return_value=item)):
                result, _ = self.migrate(apply=True)
            self.assertEqual(result, 0)
            saved = list_records.load(row.keeper, f"L{row.number}").filed_exchanges
            self.assertEqual([exchange.exchange_id for exchange in saved], ["question:saved"])
            self.assertEqual(saved[0].answer, list_exchange.ExchangeAnswer(
                "The east side.", FIRST_REPLY, list_exchange.AnswerRead.READ))
            projected, = answer_sources.apply_review_handoffs([item], user_zone())
            handoff = projected.exchange_handoff
            assert isinstance(handoff, review_items.FiledReviewExchange)
            self.assertEqual(handoff.answer_events, frozenset({1}))
            self.assertIn("question:saved", handoff.exchange_ids)

    def test_migration_retains_the_filed_id_when_a_legacy_slot_has_author_and_time(self) -> None:
        asked_at = START + timedelta(minutes=25)
        log = (ReviewLog(asked_at, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: The east side."),
               ReviewLog(READ, "nate", "Marked read"))
        original = self.change_with_log(log, delivery_state.AnsweredQuestion("saved", "Which side?", "The east side."))
        assert isinstance(original.source, review_items.ChangeSource)
        original = replace(original, source=replace(original.source, answered_by=OWNER.id, answered_at=FIRST_REPLY))
        earlier_filing = list_exchange.Exchange(
            list_exchange.Source.SCOPED_REPLY, original.key, "question:saved", list_exchange.Direction.ANSWER_TO_NATE,
            "Which side?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("The east side.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(original.key) as locked:
            row = the_list.file_exchanges(locked, (earlier_filing,), "Which side?",
                                         linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
        later = self.change_with_log((*log, ReviewLog(SECOND_ASK, "nate", "question: How long?", "later")),
                                     delivery_state.OpenQuestion("later", "How long?", delivery_state.NoDelivery()))
        for item in (original, later):
            with (patch.object(review_items, "read", return_value=[item]),
                  patch.object(review_items, "read_current", return_value=item)):
                inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
                with redirect_stdout(io.StringIO()):
                    result = answer_sources.migrate(inventory, MEMBERS, apply=True)
            self.assertEqual(result, 0)
            self.assertEqual([exchange.exchange_id for exchange in inventory.exchanges], ["question:saved"])
            saved, = list_records.load(row.keeper, f"L{row.number}").filed_exchanges
            self.assertEqual((saved.exchange_id, saved.asked_at, saved.answerer), ("question:saved", asked_at, OWNER.id))
            self.assertEqual(saved.answer, list_exchange.ExchangeAnswer(
                "The east side.", FIRST_REPLY, list_exchange.AnswerRead.READ))
            projected, = answer_sources.apply_review_handoffs([item], user_zone())
            handoff = projected.exchange_handoff
            assert isinstance(handoff, review_items.FiledReviewExchange)
            self.assertEqual(handoff.answer_events, frozenset({1}))
            self.assertEqual(handoff.exchange_ids, frozenset({"question:saved"}))

    def test_filed_answer_keeps_an_unread_feedback_reply_with_the_same_text(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which plan?", "first"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Yes.", question_path.answer_log_id("first")),
               ReviewLog(SECOND_ASK, "nate", "feedback: Check the result.", "feedback"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Yes.", question_path.answer_log_id("feedback")))
        item = self.change_with_log(log, review_items.CompletedFeedback("feedback", "Check the result.", "Yes."))
        with patch.object(review_items, "read_current", return_value=item):
            answer_sources.file_saved_review(item, MEMBERS)
        current, = answer_sources.apply_review_handoffs([item], user_zone())
        handoff = current.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.answer_events, frozenset({1}))
        self.assertEqual(handoff.exchange_ids, frozenset({"question:first"}))
        self.assertTrue(review_page.can_acknowledge_answer(current))
        names = staff_names.StaffNames(MEMBERS)
        inputs = review_page.ReviewBodyInputs(change_page.ReviewBrowser("test"), MEMBERS, 4, {}, user_zone(), names)
        markup = review_page.details(current, inputs)
        self.assertIn("Answer filed on the List", markup)
        self.assertIn("Yes.", markup)
        self.assertIn('value="read">Mark read', markup)

    def test_new_investigation_answer_files_when_the_source_saves(self) -> None:
        with patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given):
            record = investigation.write_record(OWNER.id, "Choose a route", "Which route?",
                                        waiting_why="The owner must check the route.")
            self.assertEqual(the_list.records(KEEPER.id), [])
            _ = investigation.answer(OWNER.id, record.id, "Use the north route.")
        item, = the_list.records(KEEPER.id)
        exchange, = item.filed_exchanges
        self.assertEqual((item.owner, exchange.asker, exchange.answerer), (OWNER.id, answer_sources.Nate.USER, OWNER.id))
        answer = exchange.answer
        self.assertIsInstance(answer, answer_sources.ExchangeAnswer)
        assert isinstance(answer, answer_sources.ExchangeAnswer)
        self.assertEqual((answer.text, answer.read), ("Use the north route.", answer_sources.AnswerRead.UNREAD))

    def test_identical_slot_question_does_not_reuse_an_anonymous_log_question(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side."))
        for number, reply in enumerate(("The east side.", "The west side."), 1):
            with self.subTest(reply=reply):
                first = self.change_with_log(log, delivery_state.AnsweredQuestion(
                    "first", "Which side?", "The east side."))
                assert isinstance(first.source, review_items.ChangeSource)
                first = replace(first, key=f"fixture/C{number}",
                                source=replace(first.source, answered_at=FIRST_REPLY, answered_by=OWNER.id))
                self.assertEqual(self.migrate_change(first)[0], 0)
                second = self.change_with_log(log, delivery_state.AnsweredQuestion("second", "Which side?", reply))
                assert isinstance(second.source, review_items.ChangeSource)
                second = replace(second, key=first.key, source=replace(second.source, answered_by=OWNER.id))
                for _ in range(2):
                    self.assertEqual(self.migrate_change(second)[0], 0)
                    row = list_records.load(KEEPER.id, f"L{number}")
                    first_saved, second_saved = row.filed_exchanges
                    self.assertTrue(first_saved.exchange_id.startswith("log:sha256:"))
                    self.assertEqual(second_saved.exchange_id, "question:second")
                    self.assertEqual(second_saved.answer, list_exchange.ExchangeAnswer(
                        reply, list_exchange.TimeNotRecorded.ABSENT, list_exchange.AnswerRead.UNKNOWN))
                    handoff = self.check_change_handoff(second, frozenset({1}), unread=False)
                    self.assertEqual(handoff.filed_slot_id, "second")

    def test_investigation_first_filing_after_two_replies_keeps_the_pairs(self) -> None:
        with (patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given),
              patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed."))):
            report = investigation.write_record(OWNER.id, "Choose a route", "Which route?", waiting_why="Check the route.")
            _ = investigation.answer(OWNER.id, report.id, "Use the north route.")
            _ = investigation.review_action(OWNER.id, report.id, "question", "How long?")
            _ = investigation.answer(OWNER.id, report.id, "Ten minutes.")
        for _ in range(2):
            self.assertEqual(self.migrate(apply=True)[0], 0)
            row, = the_list.records(KEEPER.id)
            self.assertEqual(self.saved_pairs(row), {"Which route?": "Use the north route.", "How long?": "Ten minutes."})
            self.assertEqual(len(row.filed_exchanges), 2)
            self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_replacement_investigation_question_owns_the_first_reply(self) -> None:
        kind = new_item_dialog.SubmissionKind.INVESTIGATION
        submission = origin(f"r1-{'0' * 32}-{kind}-{OWNER.id}")
        report = investigation.write_record(OWNER.id, "Choose a route", "Which route?", waiting_why="Check the route.",
                                    submission=submission)
        _ = investigation.review_action(OWNER.id, report.id, "question", "How long?", next_wait=reply_proofs.new_reply_wait())
        path = investigation.folder(OWNER.id) / (report.id + ".md")
        key = new_item_dialog.read_submission_key(new_item_dialog.submission_key(
            kind, OWNER.id, report.id, submission.request_id))
        with patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given):
            self.assertTrue(investigation.answer_submission(path, key, "Ten minutes.", OWNER.id, owner=OWNER.id))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        row, = the_list.records(KEEPER.id)
        self.assertEqual(self.saved_pairs(row), {"How long?": "Ten minutes."})
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def saved_pairs(self, row: list_records.ListItem) -> dict[str, str]:
        return {exchange.question: exchange.answer.text for exchange in row.filed_exchanges
                if isinstance(exchange.answer, list_exchange.ExchangeAnswer)}

    def test_investigation_stays_visible_until_the_pending_reply_has_a_receipt(self) -> None:
        with (patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given),
              patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed."))):
            report = investigation.write_record(OWNER.id, "Choose a route", "Which route?", waiting_why="Check the route.")
            _ = investigation.answer(OWNER.id, report.id, "Use the north route.")
        key = review_items.investigation_record_key(report)
        _ = investigation.review_action(OWNER.id, report.id, "question", "How long?")
        self.assertEqual(self.migrate(apply=True)[0], 0)
        waiting, = review_items.read(self.review, members=MEMBERS)
        self.assertEqual((waiting.key, waiting.state), (key, review_items.ReviewState.WAITING))
        waiting_handoff = waiting.exchange_handoff
        assert isinstance(waiting_handoff, review_items.FiledReviewExchange)
        self.assertFalse(waiting_handoff.hides_card)

        write = atomic_file.write_text_atomic

        def fail_receipt(path: Path, words: str, *, new_file_mode: int) -> None:
            if path.suffix == ".saved":
                raise OSError("The receipt write failed.")
            write(path, words, new_file_mode=new_file_mode)

        with patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given), patch.object(the_list, "write_text_atomic", fail_receipt):
            _ = investigation.answer(OWNER.id, report.id, "Ten minutes.")
        row, = the_list.records(KEEPER.id)
        self.assertEqual(self.saved_pairs(row), {"Which route?": "Use the north route.", "How long?": "Ten minutes."})
        receipted = the_list.confirmed_exchanges(key, waiting_handoff.destination, row.filed_exchanges)
        self.assertEqual({exchange.question for exchange in receipted}, {"Which route?"})
        visible, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual(visible.key, key)
        self.assertTrue(visible.unread_answer)
        inputs = review_page.ReviewBodyInputs(change_page.ReviewBrowser("test"), MEMBERS, 4, {}, user_zone(),
                                             staff_names.StaffNames(MEMBERS))
        self.assertIn("Ten minutes.", review_page.details(visible, inputs))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_suspect_investigation_filing_leaves_the_later_reply_in_review(self) -> None:
        with (patch.object(console_text, "require"), patch.object(console_text, "settle", side_effect=settled_as_given),
              patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed."))):
            report = investigation.write_record(OWNER.id, "Choose a route", "Which route?", waiting_why="Check the route.")
            _ = investigation.answer(OWNER.id, report.id, "Use the north route.")
            _ = investigation.review_action(OWNER.id, report.id, "question", "How long?")
            report = investigation.answer(OWNER.id, report.id, "Ten minutes.")
        key = review_items.investigation_record_key(report)
        filed = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "initial",
            list_exchange.Direction.ANSWER_TO_NATE, report.question, datetime.fromisoformat(report.filed),
            list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer(report.answer, datetime.fromisoformat(report.answered), list_exchange.AnswerRead.UNREAD),
            binding=list_exchange.ExchangeBinding(list_exchange.QuestionRecord("initial"),
                                                   list_exchange.ReplyWithoutEvent.NATIVE_RECORD))
        with the_list.lock_exchange_source(key) as locked:
            row = the_list.file_exchanges(locked, (filed,), report.title, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=MEMBERS)
        result, preview = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {key}: 2", preview)
        visible, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertTrue(visible.unread_answer)
        self.assertEqual(list_records.load(row.keeper, f"L{row.number}").filed_exchanges,
                         (list_exchange.FiledExchange.from_exchange(filed),))

    def test_native_reply_times_claim_only_one_verified_event(self) -> None:
        for number, count in enumerate((0, 1, 2), 1):
            with self.subTest(count=count):
                reply: update_registration.FollowupExchange = {
                    "followup": "How long?", "reply": "Ten minutes.", "replied_at": FIRST_REPLY.isoformat(),
                }
                log = tuple(ReviewLog(FIRST_REPLY, OWNER.name, "Answer: Ten minutes.") for _ in range(count))
                key = self.native(f"time-{number}", {
                    "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": f"Q{number}",
                    "review_submission": new_item_dialog.stored_submission(origin(f"request-123456789{number}")),
                    "followups": [reply], "review_log": encode((*log, ReviewLog(READ, "nate", "Marked read"))),
                }, asker=OWNER.id)
                inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
                exchange, = (row for row in inventory.exchanges if row.source_key.endswith(f"request-123456789{number}"))
                self.assertEqual(exchange.answerer, OWNER.id)
                self.assertEqual(exchange.question, "How long?")
                assert isinstance(exchange.binding, list_exchange.ExchangeBinding)
                self.assertEqual(isinstance(exchange.binding.reply, list_exchange.LoggedReply), count == 1)
                self.assertEqual(dict(inventory.unresolved).get(exchange.source_key, 0), count if count != 1 else 0)
                self.assertEqual(self.migrate(apply=True)[0], 0)
                visible = {item.key for item in review_items.read(self.review, members=MEMBERS, show="open")}
                self.assertEqual(key in visible, count > 1)

    def test_native_replies_cannot_reuse_one_event_or_hide_an_unmatched_reply(self) -> None:
        log = (ReviewLog(FIRST_REPLY, OWNER.name, "Answer: Ten minutes."),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Use the north route."))
        request = "request-1234567890"
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin(request)),
            "followups": [{"followup": "How long?", "reply": "Ten minutes.", "replied_at": FIRST_REPLY.isoformat()},
                          {"followup": "Is that the limit?", "reply": "Ten minutes.", "replied_at": FIRST_REPLY.isoformat()}],
            "review_log": encode(log),
        }
        key = self.native("competing", fields, asker=OWNER.id)
        source = f"submission/question/{request}"
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        self.assertEqual(inventory.unresolved, ((source, 4),))
        self.assertFalse(inventory.exchanges)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        item, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual(item.key, key)
        handoff = item.exchange_handoff
        self.assertIs(handoff, review_items.NoFiledReviewExchange.ABSENT)
        self.assertTrue(item.unread_answer)
        self.assertIn(log[-1], item.log)
        first, second = fields["followups"]
        _ = self.native("competing", {**fields, "reply_log_positions": {"0": 0},
                        "followups": [first, {**second, "replied_at": (FIRST_REPLY + timedelta(minutes=1)).isoformat()}]},
                        asker=OWNER.id)
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        self.assertEqual(inventory.unresolved, ((source, 1),))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        current, = review_items.read(self.review, members=MEMBERS, show="open")
        handoff = current.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(len(handoff.answer_events), 1)
        self.assertEqual(handoff.exchange_ids, {"followup:1", "followup:2"})
        self.assertIn(log[-1], current.log)

    def test_old_binding_row_pending_write_and_receipt_migrate_in_place(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?", "saved"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: The east side.", question_path.answer_log_id("saved")))
        legacy = {"question": {"kind": "event", "position": 0, "tag": "saved", "slot_id": ""},
                  "reply": {"kind": "tag", "tag": question_path.answer_log_id("saved")}}
        for number, pending in enumerate((False, True), 1):
            with self.subTest(pending=pending):
                item = self.change_with_log(log, delivery_state.AnsweredQuestion(
                    "saved", "Which side?", "The east side."))
                item = replace(item, key=f"fixture/C{number}", answer_time=FIRST_REPLY)
                with (patch.object(list_exchange, "_store_binding", return_value=legacy),
                      patch.object(the_list, "_save", side_effect=OSError("The List write failed.")) if pending
                      else nullcontext()):
                    self.assertEqual(self.migrate_change(item)[0], int(pending))
                with the_list.lock_exchange_source(item.key) as locked:
                    journal = locked.reservation.with_suffix(".pending")
                    receipt = locked.reservation.with_suffix(".saved")
                saved, = the_list.exchange_history(item.key)
                self.assertTrue(saved.legacy_binding)
                raw = list_exchange.encode((saved,))
                digest = hashlib.sha256(raw.encode()).hexdigest()
                if pending:
                    self.assertEqual(journal.read_text(), raw)
                    self.assertFalse(receipt.exists())
                else:
                    self.assertEqual(receipt.read_text(), f"{KEEPER.id}/L{number} {digest}\n")
                    _ = self.check_change_handoff(item, frozenset({1}), unread=False)

                    def fail_receipt(path: Path, words: str, *, new_file_mode: int) -> None:
                        if path == receipt:
                            raise OSError("The replacement receipt write failed.")
                        atomic_file.write_text_atomic(path, words, new_file_mode=new_file_mode)

                    with patch.object(the_list, "write_text_atomic", fail_receipt):
                        self.assertEqual(self.migrate_change(item)[0], 1)
                    self.assertIn(digest, receipt.read_text())
                    projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
                    self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
                    self.assertTrue(projected.unread_answer)
                self.assertEqual(self.migrate_change(item)[0], 0)
                upgraded, = list_records.load(KEEPER.id, f"L{number}").filed_exchanges
                self.assertEqual(upgraded, replace(saved, legacy_binding=""))
                self.assertFalse(journal.exists())
                self.assertNotIn(digest, receipt.read_text())
                handoff = self.check_change_handoff(item, frozenset({1}), unread=False)
                self.assertEqual(handoff.destination, list_destination.ListDestination(KEEPER.id, number))
                before = receipt.read_bytes()
                self.assertEqual(self.migrate_change(item)[0], 0)
                self.assertEqual(receipt.read_bytes(), before)

    def legacy_report(self, number: int, log: tuple[ReviewLog, ...], *,
                      answer: str = "Use the north route.", read: str = "",
                      kind: investigation.InvestigationKind = investigation.InvestigationKind.BUG) -> str:
        store = record_store.NumberedRecords(OWNER.id, "investigations", "I", "investigation",
                                             list_destination.InvestigationError)
        store.folder().mkdir(parents=True, exist_ok=True)
        identity = f"I{number}"
        question = "Which route?"
        answered_at = max((event.time for event in log if event.words.startswith("Answer: ")), default=FIRST_REPLY)
        store.write(identity, {"id": identity, "owner": OWNER.id, "title": "Choose a route", "kind": kind,
                               "state": investigation.InvestigationState.READ if read else investigation.InvestigationState.ANSWER_READY,
                               "filed": START.isoformat(), "answered": answered_at.isoformat(), "read": read,
                               "question_length": str(len(question)), "review_log": encode(log)},
                    question + record_store.section("Answer") + answer)
        return f"investigation/{OWNER.id}/{identity}"

    def test_legacy_bug_initial_reply_uses_native_question(self) -> None:
        keys: list[str] = []
        expected: dict[str, list_exchange.ExchangeAnswer] = {}
        for number in (2, 3, 4):
            read = number == 3
            reply = f"Use route {number}."
            log = (ReviewLog(START, "nate", "Sent"),
                   ReviewLog(START + timedelta(minutes=1), OWNER.id, "Started checking."),
                   ReviewLog(FIRST_REPLY, OWNER.name, "Answer: " + reply))
            if read:
                log += (ReviewLog(READ, "nate", "Marked read"),)
            if number == 4:
                log += (ReviewLog(READ, "nate", "feedback: Check the result."),)
            key = self.legacy_report(number, log, answer=reply, read=READ.isoformat() if read else "")
            keys.append(key)
            expected[key] = list_exchange.ExchangeAnswer(
                reply, FIRST_REPLY, list_exchange.AnswerRead.READ if read else list_exchange.AnswerRead.UNREAD)
        self.assertEqual({item.key for item in review_items.read(self.review, members=MEMBERS)}, set(keys))
        for _ in range(2):
            self.assertEqual(self.migrate(apply=True)[0], 0)
            items = the_list.records(KEEPER.id, include_closed=True)
            exchanges = [entry for item in items for entry in item.filed_exchanges]
            self.assertEqual({entry.source_key for entry in exchanges}, set(keys))
            self.assertEqual(len(exchanges), len(keys))
            for entry in exchanges:
                self.assertEqual((entry.exchange_id, entry.question, entry.asked_at, entry.answerer, entry.answer),
                                 ("initial", "Which route?", START, OWNER.id, expected[entry.source_key]))
            self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))
            archived = review_items.read(self.review, members=MEMBERS)
            self.assertEqual({item.key for item in archived}, set(keys))
            for item in archived:
                handoff = item.exchange_handoff
                assert isinstance(handoff, review_items.FiledReviewExchange)
                self.assertTrue(handoff.hides_card)
                self.assertEqual(handoff.answer_events, frozenset({3}))

    def test_legacy_bug_initial_reply_rejects_conflicts(self) -> None:
        answer = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Use the north route.")
        cases = (
            ((ReviewLog(START, "nate", "question: Which other route?"), answer), "Use the north route."),
            ((ReviewLog(START, "nate", "feedback: Check the map."), answer), "Use the north route."),
            ((replace(answer, who=ASKER.id),), "Use the north route."),
            ((answer, replace(answer, time=SECOND_REPLY)), "Use the north route."),
            ((answer,), "Use the west route."),
        )
        keys = {self.legacy_report(number, log, answer=body)
                for number, (log, body) in enumerate(cases, 1)}
        result, preview = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn("Unresolved legacy replies: 6", preview)
        self.assertFalse(the_list.records(KEEPER.id))
        visible = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual({item.key for item in visible if item.unread_answer}, keys)

    def test_legacy_bug_keeps_initial_and_followup_answers(self) -> None:
        log = (ReviewLog(START, "nate", "Sent"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Use the north route."),
               ReviewLog(SECOND_ASK, "nate", "question: How long?"),
               ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Ten minutes."))
        _ = self.legacy_report(1, log, answer="Ten minutes.")
        for _ in range(2):
            self.assertEqual(self.migrate(apply=True)[0], 0)
            row, = the_list.records(KEEPER.id)
            self.assertEqual(self.saved_pairs(row), {"Which route?": "Use the north route.", "How long?": "Ten minutes."})
            initial, later = row.filed_exchanges
            self.assertEqual(initial.exchange_id, "initial")
            self.assertTrue(later.exchange_id.startswith("log:sha256:"))
            self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_native_interval_recovers_legacy_metadata(self) -> None:
        for number, tag in enumerate(("", "Q1"), 1):
            prompt = ReviewLog(SECOND_ASK, "nate", "followup: How long?", tag)
            reply = ReviewLog(SECOND_REPLY, ASKER.name, "Answer: Ten minutes.")
            log = (prompt, ReviewLog(SECOND_ASK + timedelta(minutes=1), OWNER.id, "Started checking."), reply)
            followup: update_registration.FollowupExchange = {"followup": "How long?", "reply": "Ten minutes."}
            if tag:
                followup["question_id"] = tag
                log += (ReviewLog(SECOND_REPLY + timedelta(minutes=1), "nate", "feedback sent: Thanks."),)
            key = self.native(f"interval-{number}", {
                "since": FILED, "text": "Choose a route", "question": "Which route?",
                "followups": [followup], "review_log": encode(log),
            })
            self.assertEqual(self.migrate(apply=True)[0], 0)
            saved, = (exchange for exchange in the_list.exchange_history(key) if exchange.exchange_id == "followup:1")
            self.assertEqual((saved.question, saved.asked_at, saved.answerer, saved.answer),
                             ("How long?", SECOND_ASK, ASKER.id, list_exchange.ExchangeAnswer(
                                 "Ten minutes.", SECOND_REPLY,
                                 list_exchange.AnswerRead.READ if tag else list_exchange.AnswerRead.UNREAD)))
            self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_native_interval_respects_stronger_evidence(self) -> None:
        original: update_registration.FollowupExchange = {"followup": "How long?", "reply": "Ten minutes."}
        prompt = ReviewLog(START, "nate", "question: How long?")
        reply = ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Ten minutes.")
        timed: update_registration.FollowupExchange = {**original, "replied_at": SECOND_REPLY.isoformat()}
        tagged: update_registration.FollowupExchange = {**original, "question_id": "Q1"}
        cases = (
            ((prompt, reply), [timed]),
            ((replace(prompt, feedback_request_id="Q2"), reply), [tagged]),
            ((prompt, replace(reply, feedback_request_id=question_path.answer_log_id("Q2"))), [tagged]),
            ((prompt, replace(prompt, time=START + timedelta(minutes=1)), reply), [original]),
            ((prompt, ReviewLog(START + timedelta(minutes=1), "nate", "feedback: Check again."), reply), [original]),
            ((prompt, reply), [original, original]),
        )
        for number, (log, followups) in enumerate(cases, 1):
            key = self.native(f"conflict-{number}", {
                "since": FILED, "text": "Choose a route", "question": "Which route?",
                "followups": followups, "review_log": encode(log),
            })
            self.assertEqual(self.migrate(apply=True)[0], 0)
            pairs = [saved for saved in the_list.exchange_history(key) if saved.exchange_id.startswith("followup:")]
            self.assertEqual([(pair.question, pair.answerer) for pair in pairs], [("How long?", OWNER.id)] * len(followups))
            for pair in pairs:
                assert isinstance(pair.answer, list_exchange.ExchangeAnswer)
                assert isinstance(pair.binding, list_exchange.ExchangeBinding)
                self.assertEqual(pair.answer.text, "Ten minutes.")
                self.assertIs(pair.binding.reply, list_exchange.ReplyWithoutEvent.NATIVE_RECORD)
            visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
            handoff = visible[key].exchange_handoff
            assert isinstance(handoff, review_items.FiledReviewExchange)
            self.assertFalse(handoff.answer_events)
            self.assertEqual(dict(answer_sources.read_exchanges(self.review, members=MEMBERS).unresolved)[key], 1)

    def test_handoff_survives_reply_relocation(self) -> None:
        reply = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Use the north route.")
        key = self.legacy_report(1, (reply,), kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved, = the_list.exchange_history(key)
        with the_list.lock_exchange_source(key) as locked:
            receipt = locked.reservation.with_suffix(".saved")
        original = receipt.read_bytes()
        note = ReviewLog(START, OWNER.id, "Started checking.")
        _ = self.legacy_report(1, (note, reply), kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.exchange_history(key), (saved,))
        self.assertEqual(receipt.read_bytes(), original)
        receipt.unlink()
        item, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertTrue(item.unread_answer)
        self.assertIs(item.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
        _ = receipt.write_bytes(original)
        _ = self.legacy_report(1, (note, reply, reply), kind=investigation.InvestigationKind.INVESTIGATION)
        item, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertTrue(item.unread_answer)
        self.assertIs(item.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
        self.assertEqual(the_list.exchange_history(key), (saved,))
        self.assertEqual(receipt.read_bytes(), original)

    def test_moved_question_does_not_block_next_reply(self) -> None:
        first_pair = (ReviewLog(SECOND_ASK, "nate", "question: How long?"),
                      ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Ten minutes."))
        log = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Use the north route."), *first_pair)
        key = self.legacy_report(1, log, answer="Ten minutes.", kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        before = the_list.exchange_history(key)
        initial, later = before
        self.assertEqual(initial.exchange_id, "initial")
        self.assertTrue(later.exchange_id.startswith("log:sha256:"))
        second_pair = (ReviewLog(SECOND_REPLY + timedelta(minutes=1), "nate", "question: Which side?"),
                       ReviewLog(SECOND_REPLY + timedelta(minutes=2), OWNER.id, "Answer: The east side."))
        log = (ReviewLog(START, OWNER.id, "Started checking."), *log, *second_pair)
        _ = self.legacy_report(1, log, answer="The east side.", kind=investigation.InvestigationKind.INVESTIGATION)
        pending, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertTrue(pending.unread_answer)
        handoff = pending.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.answer_events, frozenset({2, 4}))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        row, = the_list.records(KEEPER.id)
        self.assertEqual(self.saved_pairs(row), {"Which route?": "Use the north route.",
                                                "How long?": "Ten minutes.", "Which side?": "The east side."})
        self.assertEqual(the_list.exchange_history(key)[:2], before)
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_native_reply_cannot_take_anonymous_interval_with_conflicting_later_tag(self) -> None:
        prompt = ReviewLog(START, "nate", "question: How long?")
        reply = ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Ten minutes.")
        conflict = ReviewLog(SECOND_ASK, "nate", "question: Which route?", "Q1")
        key = self.native("later-tag-conflict", {
            "since": FILED, "text": "Choose a route", "question": "Pick a plan?",
            "followups": [{"followup": "How long?", "reply": "Ten minutes.", "question_id": "Q1"}],
            "review_log": encode((prompt, reply, conflict)),
        })
        result, preview = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {key}: 1", preview)
        saved, = (entry for entry in the_list.exchange_history(key) if entry.exchange_id == "followup:1")
        self.assertEqual((saved.question, saved.answerer), ("How long?", OWNER.id))
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer(
            "Ten minutes.", list_exchange.TimeNotRecorded.ABSENT, list_exchange.AnswerRead.UNKNOWN))
        self.assertEqual(saved.binding, list_exchange.ExchangeBinding(
            list_exchange.QuestionRecord("followup:1"), list_exchange.ReplyWithoutEvent.NATIVE_RECORD))
        visible, = review_items.read(self.review, members=MEMBERS, show="open")
        handoff = visible.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.answer_events)
        self.assertTrue(visible.unread_answer)
        self.assertIn(reply, visible.log)

    def test_new_question_can_use_a_moved_questions_old_position(self) -> None:
        first = (ReviewLog(START, "nate", "question: How long?"),
                 ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Ten minutes."))
        second = (ReviewLog(SECOND_ASK, "nate", "question: Which side?"),
                  ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The east side."))
        kind = investigation.InvestigationKind.INVESTIGATION
        log = (ReviewLog(START - timedelta(minutes=2), OWNER.id, "Started checking."),
               ReviewLog(START - timedelta(minutes=1), OWNER.id, "Checked the map."), *first)
        key = self.legacy_report(1, log, answer="Ten minutes.", kind=kind)
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        candidate, = (value for value in inventory.exchanges if value.source_key == key)
        with the_list.lock_exchange_source(key) as locked:
            _ = the_list.file_exchanges(locked, (replace(candidate, exchange_id="log:2"),), "How long?",
                                       linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
            receipt = locked.reservation.with_suffix(".saved")
        saved, = the_list.exchange_history(key)
        self.assertEqual(saved.exchange_id, "log:2")
        original = receipt.read_bytes()
        _ = self.legacy_report(1, (*first, *second), answer="The east side.", kind=kind)
        item, = review_items.read(self.review, members=MEMBERS, show="open")
        handoff = item.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.answer_events, frozenset({2}))
        self.assertTrue(item.unread_answer)
        ids: list[str] = []
        for _ in range(2):
            self.assertEqual(self.migrate(apply=True)[0], 0)
            previous, added = the_list.exchange_history(key)
            self.assertEqual(previous, saved)
            self.assertNotEqual(added.exchange_id, saved.exchange_id)
            ids.append(added.exchange_id)
            row, = the_list.records(KEEPER.id)
            self.assertEqual(self.saved_pairs(row), {"How long?": "Ten minutes.", "Which side?": "The east side."})
            self.assertTrue(receipt.read_bytes().startswith(original))
            self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))
        self.assertEqual(ids[0], ids[1])

    def test_legacy_bug_feedback_reply_does_not_prove_a_different_initial_answer(self) -> None:
        first = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Use the north route.")
        last = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: The west route is faster.")
        for number, request in enumerate(("feedback: Check the map.", "question: Which side?"), 1):
            log = (ReviewLog(START, "nate", "Sent"), first,
                   ReviewLog(SECOND_ASK, "nate", request),
                   last if number == 1 else replace(last, who=ASKER.id))
            key = self.legacy_report(number, log, answer="The west route is faster.")
            result, preview = self.migrate(apply=True)
            self.assertEqual(result, 0)
            self.assertIn(f"  {key}: 2", preview)
            self.assertFalse(the_list.exchange_history(key))
            visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
            self.assertTrue(visible[key].unread_answer)
            self.assertIs(visible[key].exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)

    def test_change_history_files_three_verified_pairs_and_keeps_ambiguous_slot_reply(self) -> None:
        words = (("Which part?", "The filter."), ("When?", "At noon."),
                 ("Who checks?", "The owner."), ("Is it ready?", "Yes."))
        log = tuple(event for index, (prompt, reply) in enumerate(words)
                    for event in (ReviewLog(START + timedelta(minutes=2 * index), "nate", "question: " + prompt),
                                  ReviewLog(START + timedelta(minutes=2 * index + 1), OWNER.name, "Answer: " + reply)))
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("current", *words[-1]))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, answer_time=log[-1].time, source=replace(item.source, answered_by=OWNER.id))
        for _ in range(2):
            result, preview = self.migrate_change(item)
            self.assertEqual(result, 0)
            self.assertIn(f"  {item.key}: 1", preview)
            row, = the_list.records(KEEPER.id)
            self.assertEqual(self.saved_pairs(row), dict(words))
            saved = {exchange.exchange_id: exchange for exchange in row.filed_exchanges}
            history = [exchange for exchange in row.filed_exchanges if exchange.exchange_id.startswith("log:sha256:")]
            self.assertEqual([(exchange.question, exchange.answerer) for exchange in history],
                             [(prompt, OWNER.id) for prompt, _ in words[:-1]])
            self.assertEqual(saved["question:current"].binding, list_exchange.ExchangeBinding(
                list_exchange.QuestionSlot("current"), list_exchange.ReplyWithoutEvent.SLOT))
            _ = self.check_change_handoff(item, frozenset({1, 3, 5}), unread=True)

    def test_change_history_keeps_feedback_response_separate(self) -> None:
        feedback = review_items.CompletedFeedback("feedback", "Check the map.", "The route is safe.")
        log = (ReviewLog(START, "nate", "question: Which route?"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: Use the north route."),
               ReviewLog(SECOND_ASK, "nate", "feedback: " + feedback.text),
               ReviewLog(SECOND_REPLY, OWNER.name, "Answer: " + feedback.answer))
        item = self.change_with_log(log, feedback)
        result, preview = self.migrate_change(item)
        self.assertEqual(result, 0)
        self.assertIn("Unresolved legacy replies: 0", preview)
        row, = the_list.records(KEEPER.id)
        self.assertEqual(self.saved_pairs(row), {"Which route?": "Use the north route."})
        _ = self.check_change_handoff(item, frozenset({1}), unread=True)
        uncertain = self.change_with_log((log[0], replace(log[1], who="Unknown author"), *log[2:]), feedback)
        uncertain = replace(uncertain, key="fixture/C2")
        result, preview = self.migrate_change(uncertain)
        self.assertEqual(result, 0)
        self.assertIn(f"  {uncertain.key}: 1", preview)
        self.assertFalse(the_list.exchange_history(uncertain.key))
        projected, = answer_sources.apply_review_handoffs([uncertain], user_zone(), members=MEMBERS)
        self.assertTrue(projected.unread_answer)

    def test_sent_question_recovers_initial_reply_before_the_next_request(self) -> None:
        reply = ReviewLog(FIRST_REPLY, OWNER.name, "Answer: Use the north route.")
        approval = ReviewLog(READ, "nate", "answer: Proceed.")
        extra = (ReviewLog(SECOND_ASK, "nate", "question: How long?"),
                 ReviewLog(SECOND_REPLY, OWNER.id, "Answer: Ten minutes."))
        original: update_registration.FollowupExchange = {"followup": "Which route?", "reply": "Use the north route."}
        later: update_registration.FollowupExchange = {"followup": "How long?", "reply": "Ten minutes."}
        for number, log in enumerate(((reply, approval), (reply, *extra)), 1):
            request = f"request-123456789{number}"
            key = self.native(f"sent-initial-{number}", {
                "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": f"Q{number}",
                "review_submission": new_item_dialog.stored_submission(origin(request)), "review_log": encode(log),
                "followups": [original] if number == 1 else [original, later],
            }, asker=OWNER.id, status="closed" if number == 1 else "open")
            self.assertEqual(self.migrate(apply=True)[0], 0)
            entries = the_list.exchange_history(f"submission/question/{request}")
            self.assertEqual([entry.question for entry in entries],
                             ["Which route?"] if number == 1 else ["Which route?", "How long?"])
            for position, saved in enumerate(entries):
                expected = original if position == 0 else later
                self.assertEqual(saved.answerer, OWNER.id)
                self.assertEqual(saved.answer, list_exchange.ExchangeAnswer(
                    expected["reply"], FIRST_REPLY if position == 0 else SECOND_REPLY,
                    list_exchange.AnswerRead.READ if number == 1 else list_exchange.AnswerRead.UNREAD))
            self.assertEqual(entries[0].asked_at, START)
            self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))
            all_items = {item.key: item for item in review_items.read(self.review, members=MEMBERS)}
            handoff = all_items[key].exchange_handoff
            assert isinstance(handoff, review_items.FiledReviewExchange)
            self.assertTrue(handoff.hides_card)
            self.assertEqual(len(handoff.answer_events), number)

    def test_closed_staff_question_recovers_verified_log_pair_without_followups(self) -> None:
        log = (ReviewLog(START, "nate", "question: How long?\nPlease check."),
               ReviewLog(FIRST_REPLY, ASKER.name, "Answer: Ten minutes."),
               ReviewLog(READ, "nate", "answer: Proceed."))
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a route", "question": "Which route?",
            "waiting_why": "How long? Please check.", "review_log": encode(log),
        }
        key = self.native("closed-staff", fields, status="closed")
        for _ in range(2):
            self.assertEqual(self.migrate(apply=True)[0], 0)
            entries = {entry.exchange_id: entry for entry in the_list.exchange_history(key)}
            saved = entries["legacy-followup"]
            self.assertEqual((saved.question, saved.asked_at, saved.answerer), ("How long?\nPlease check.", START, ASKER.id))
            self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("Ten minutes.", FIRST_REPLY, list_exchange.AnswerRead.READ))
            self.assertEqual(entries["initial"].answer, list_exchange.ExchangeAnswer(
                "Proceed.", READ, list_exchange.AnswerRead.NOT_TRACKED))
            item, = review_items.read(self.review, members=MEMBERS)
            handoff = item.exchange_handoff
            assert isinstance(handoff, review_items.FiledReviewExchange)
            self.assertTrue(handoff.hides_card)
            self.assertEqual(handoff.answer_events, frozenset({2}))
        other = self.native("closed-staff-other", {**fields, "waiting_why": "A different reason."}, status="closed")
        result, preview = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {other}: 1", preview)
        self.assertEqual([entry.exchange_id for entry in the_list.exchange_history(other)], ["initial"])
        items = {item.key: item for item in review_items.read(self.review, members=MEMBERS)}
        unresolved = items[other].exchange_handoff
        assert isinstance(unresolved, review_items.FiledReviewExchange)
        self.assertFalse(unresolved.answer_events)
        self.assertFalse(unresolved.hides_card)

    def test_duplicate_native_tag_keeps_both_saved_pairs_unbound(self) -> None:
        log = (ReviewLog(START, "nate", "question: How long?"),
               ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Ten minutes."))
        key = self.native("duplicate-tag", {
            "since": FILED, "text": "Choose a route", "question": "Which route?", "review_log": encode(log),
            "followups": [{"followup": "How long?", "reply": "Ten minutes.", "question_id": "Q1"},
                          {"followup": "Which side?", "reply": "East.", "question_id": "Q1"}],
        })
        self.assertEqual(self.migrate(apply=True)[0], 0)
        replies = [entry for entry in the_list.exchange_history(key) if entry.exchange_id.startswith("followup:")]
        self.assertEqual([(entry.exchange_id, entry.question, entry.answerer) for entry in replies], [
            ("followup:1", "How long?", OWNER.id), ("followup:2", "Which side?", OWNER.id)])
        self.assertEqual([entry.answer for entry in replies], [
            list_exchange.ExchangeAnswer(text, list_exchange.TimeNotRecorded.ABSENT, list_exchange.AnswerRead.UNKNOWN)
            for text in ("Ten minutes.", "East.")])
        for entry in replies:
            self.assertEqual(entry.binding, list_exchange.ExchangeBinding(list_exchange.QuestionRecord(entry.exchange_id),
                                                                          list_exchange.ReplyWithoutEvent.NATIVE_RECORD))
        item, = review_items.read(self.review, members=MEMBERS, show="open")
        handoff = item.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.answer_events)
        self.assertIn(log[1], item.log)

    def test_moved_legacy_row_recovers_its_id_before_filing_new_reply(self) -> None:
        first = (ReviewLog(START, "nate", "question: How long?"),
                 ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Ten minutes."))
        second = (ReviewLog(SECOND_ASK, "nate", "question: Which side?"),
                  ReviewLog(SECOND_REPLY, OWNER.id, "Answer: East."))
        key = self.legacy_report(1, (*first, *second), answer="East.", kind=investigation.InvestigationKind.INVESTIGATION)
        candidate = next(entry for entry in answer_sources.read_exchanges(self.review, members=MEMBERS).exchanges
                         if entry.source_key == key and entry.question == "How long?")
        old = replace(candidate, exchange_id="log:2", binding=list_exchange.UnboundExchange.LEGACY)
        with the_list.lock_exchange_source(key) as locked:
            _ = the_list.file_exchanges(locked, (old,), "How long?", linked=the_list.NextNumber.AVAILABLE,
                                       owner=OWNER.id, members=MEMBERS)
            receipt = locked.reservation.with_suffix(".saved")
        original = receipt.read_bytes()
        self.assertEqual(self.migrate(apply=False)[0], 0)
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved = the_list.exchange_history(key)
        self.assertEqual([(entry.question, entry.answerer) for entry in saved],
                         [("How long?", OWNER.id), ("Which side?", OWNER.id)])
        self.assertEqual(saved[0].exchange_id, "log:2")
        self.assertTrue(saved[1].exchange_id.startswith("log:sha256:"))
        self.assertEqual(saved[0].answer, old.answer)
        row, = the_list.records(KEEPER.id)
        destination = list_destination.ListDestination(KEEPER.id, row.number)
        self.assertEqual(the_list.confirmed_exchanges(key, destination, saved), frozenset(saved))
        upgraded = receipt.read_bytes()
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.exchange_history(key), saved)
        self.assertEqual(receipt.read_bytes(), upgraded)
        self.assertFalse(review_items.read(self.review, members=MEMBERS, show="open"))

    def test_bug_replacement_uses_the_same_ownership_rules_as_history(self) -> None:
        first = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: Use the north route.")
        request = ReviewLog(SECOND_ASK, "nate", "question: Which side?", "Q1")
        last = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: East.", "answer:Q1")
        later = ReviewLog(SECOND_REPLY, "nate", "question: How long?", "Q1")
        for number, (log, saved) in enumerate((((first, request, last), "West."),
                                                ((first, request, later, last), "East.")), 1):
            key = self.legacy_report(number, log, answer=saved)
            self.assertEqual(self.migrate(apply=True)[0], 0)
            self.assertFalse(the_list.exchange_history(key))
            visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
            self.assertIs(visible[key].exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
            self.assertIn(last, visible[key].log)

    def test_tagged_slot_conflict_keeps_the_log_visible(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?", "current"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East.", "answer:current"))
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("current", "Which side?", "West."))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, source=replace(item.source, answered_by=OWNER.id))
        self.assertEqual(self.migrate_change(item)[0], 0)
        saved, = the_list.exchange_history(item.key)
        self.assertEqual((saved.exchange_id, saved.question), ("question:current", "Which side?"))
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("West.", list_exchange.TimeNotRecorded.ABSENT,
                                                                    list_exchange.AnswerRead.UNKNOWN))
        self.assertEqual(saved.binding, list_exchange.ExchangeBinding(list_exchange.QuestionSlot("current"),
                                                                     list_exchange.ReplyWithoutEvent.SLOT))
        handoff = self.check_change_handoff(item, frozenset(), unread=True)
        self.assertEqual(handoff.filed_slot_id, "current")

    def test_legacy_row_cannot_supply_slot_proof_without_a_reply_time(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East."))
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("current", "Which side?", "West."))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, source=replace(item.source, answered_by=OWNER.id))
        old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, item.key, "log:0",
            list_exchange.Direction.ANSWER_TO_NATE, "Which side?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("East.", list_exchange.TimeNotRecorded.ABSENT, list_exchange.AnswerRead.UNKNOWN))
        with the_list.lock_exchange_source(item.key) as locked:
            _ = the_list.file_exchanges(locked, (old,), "Which side?", linked=the_list.NextNumber.AVAILABLE,
                                       owner=OWNER.id, members=MEMBERS)
        self.assertEqual(self.migrate_change(item)[0], 0)
        legacy, current = the_list.exchange_history(item.key)
        self.assertEqual(legacy, list_exchange.FiledExchange.from_exchange(old))
        self.assertEqual((current.exchange_id, current.question), ("question:current", "Which side?"))
        _ = self.check_change_handoff(item, frozenset(), unread=True)

    def test_submitted_initial_pair_cannot_take_a_later_reply(self) -> None:
        prompt = ReviewLog(SECOND_ASK, "nate", "question: Which route?")
        reply = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: North.")
        cases = (("approve: Good.", OWNER.id), ("decline: Wait.", OWNER.id),
                 ("feedback: Check again.", OWNER.id), ("question: Which other route?", OWNER.id),
                 ("superseded followup: Which route?", ASKER.id))
        for number, (boundary, author) in enumerate(cases, 1):
            with self.subTest(boundary=boundary):
                request = f"request-123456789{number}"
                key = self.native(f"initial-boundary-{number}", {
                    "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": f"Q{number}",
                    "review_submission": new_item_dialog.stored_submission(origin(request)),
                    "review_log": encode((ReviewLog(FIRST_REPLY, "nate", boundary), prompt, replace(reply, who=author))),
                    "followups": [{"followup": "Which route?", "reply": "North."}],
                })
                self.assertEqual(self.migrate(apply=True)[0], 0)
                saved, = the_list.exchange_history(f"submission/question/{request}")
                self.assertEqual((saved.exchange_id, saved.question, saved.asked_at, saved.answerer),
                                 ("followup:1", "Which route?", START, OWNER.id))
                self.assertEqual(saved.binding, list_exchange.ExchangeBinding(list_exchange.QuestionRecord("followup:1"),
                                                                              list_exchange.ReplyWithoutEvent.NATIVE_RECORD))
                visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
                handoff = visible[key].exchange_handoff
                assert isinstance(handoff, review_items.FiledReviewExchange)
                self.assertFalse(handoff.answer_events)
                self.assertIn(replace(reply, who=author), visible[key].log)

    def test_staff_handoff_survives_a_note_before_its_prompt(self) -> None:
        log = (ReviewLog(START, "nate", "question: How long?"),
               ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Ten minutes."),
               ReviewLog(READ, "nate", "answer: Proceed."))
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a route", "question": "Which route?", "waiting_why": "How long?",
            "review_log": encode(log),
        }
        key = self.native("moved-staff", fields, status="closed")
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved = the_list.exchange_history(key)
        with the_list.lock_exchange_source(key) as locked:
            receipt = locked.reservation.with_suffix(".saved")
        before = receipt.read_bytes()
        note = ReviewLog(START - timedelta(minutes=1), ASKER.id, "I checked the map.")
        _ = self.native("moved-staff", {**fields, "review_log": encode((note, *log))}, status="closed")
        item, = review_items.read(self.review, members=MEMBERS)
        handoff = item.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertTrue(handoff.hides_card)
        self.assertEqual(handoff.answer_events, frozenset({3}))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.exchange_history(key), saved)
        self.assertEqual(receipt.read_bytes(), before)

    def test_staff_handoff_keeps_a_conflicting_reply_visible(self) -> None:
        prompt = ReviewLog(START, "nate", "question: How long?")
        reply = ReviewLog(FIRST_REPLY, ASKER.id, "Answer: Ten minutes.")
        approval = ReviewLog(READ, "nate", "answer: Proceed.")
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a route", "question": "Which route?", "waiting_why": "How long?",
            "review_log": encode((prompt, reply, approval)),
        }
        key = self.native("staff-reply-conflict", fields, status="closed")
        self.assertEqual(self.migrate(apply=True)[0], 0)
        before = the_list.exchange_history(key)
        changed = replace(reply, words="Answer: Twenty minutes.")
        _ = self.native("staff-reply-conflict", {**fields, "review_log": encode((prompt, changed, approval))},
                        status="closed")
        result, preview = self.migrate(apply=True)
        self.assertEqual(result, 0)
        self.assertIn(f"  {key}: 1", preview)
        self.assertEqual(the_list.exchange_history(key), before)
        item, = review_items.read(self.review, members=MEMBERS)
        handoff = item.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.hides_card)
        self.assertFalse(handoff.answer_events)
        self.assertIn(changed, item.log)

    def file_fixture_exchange(self, exchange: list_exchange.Exchange) -> None:
        with the_list.lock_exchange_source(exchange.source_key) as locked:
            _ = the_list.file_exchanges(locked, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                       owner=OWNER.id, members=MEMBERS)

    def test_copied_reply_digest_cannot_file_under_another_request(self) -> None:
        first = (ReviewLog(START, "nate", "question: Which side?"),
                 ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East."))
        other = ReviewLog(SECOND_ASK, "nate", "question: Which road?")
        slot = delivery_state.OpenQuestion("current", "When?", delivery_state.NoDelivery())
        for number, legacy in enumerate((False, True), 1):
            key = f"fixture/C{number}"
            original = replace(self.change_with_log(first, slot), key=key, answer_time=FIRST_REPLY)
            if legacy:
                self.file_fixture_exchange(list_exchange.Exchange(
                    list_exchange.Source.SCOPED_REPLY, key, "log:2", list_exchange.Direction.ANSWER_TO_NATE,
                    "Which side?", START, list_exchange.Nate.USER, OWNER.id,
                    list_exchange.ExchangeAnswer("East.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD)))
            else:
                self.assertEqual(self.migrate_change(original)[0], 0)
            old = the_list.exchange_history(key)
            later = replace(self.change_with_log((*first, other, first[1]), slot), key=key, answer_time=FIRST_REPLY)
            status, preview = self.migrate_change(later)
            self.assertEqual(status, 0)
            self.assertIn(f"  {key}: 2", preview)
            self.assertEqual(the_list.exchange_history(key), old)
            projected, = answer_sources.apply_review_handoffs([later], user_zone(), members=MEMBERS)
            self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
            self.assertTrue(projected.unread_answer)

    def test_slot_only_filing_reserves_the_reply_against_a_late_log_copy(self) -> None:
        item = self.change_with_log((), delivery_state.AnsweredQuestion("saved", "Which side?", "East."))
        assert isinstance(item.source, review_items.ChangeSource)
        item = replace(item, source=replace(item.source, answered_by=OWNER.id, answered_at=FIRST_REPLY))
        self.assertEqual(self.migrate_change(item)[0], 0)
        old, = the_list.exchange_history(item.key)
        self.assertEqual(old.exchange_id, "question:saved")
        log = (ReviewLog(START, "nate", "question: Which road?"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: East."))
        slot = delivery_state.OpenQuestion("current", "When?", delivery_state.NoDelivery())
        later = replace(self.change_with_log(log, slot), answer_time=FIRST_REPLY)
        status, preview = self.migrate_change(later)
        self.assertEqual(status, 0)
        self.assertIn(f"  {item.key}: 2", preview)
        self.assertEqual(the_list.exchange_history(item.key), (old,))
        projected, = answer_sources.apply_review_handoffs([later], user_zone(), members=MEMBERS)
        self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
        self.assertTrue(projected.unread_answer)

    def test_foreign_filed_replacement_cannot_prove_a_bug_initial_reply(self) -> None:
        first = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: North.")
        prompt = ReviewLog(SECOND_ASK, "nate", "question: Which side?", "Q1")
        reply = ReviewLog(SECOND_REPLY, ASKER.id, "Answer: East.", "answer:Q1")
        binding = list_exchange.ExchangeBinding(list_exchange.QuestionSlot("Q1"), list_exchange.TaggedReply("answer:Q1"))
        for number, prior in enumerate((binding, list_exchange.UnboundExchange.LEGACY), 1):
            with self.subTest(binding=prior):
                key = self.legacy_report(number, (first, prompt, reply), answer="East.")
                old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "question:Q1",
                    list_exchange.Direction.ANSWER_TO_NATE, "Which side?", SECOND_ASK, list_exchange.Nate.USER, ASKER.id,
                    list_exchange.ExchangeAnswer("East.", SECOND_REPLY, list_exchange.AnswerRead.UNREAD), binding=prior)
                self.file_fixture_exchange(old)
                status, preview = self.migrate(apply=True)
                self.assertEqual(status, 0)
                self.assertIn(f"  {key}: 2", preview)
                self.assertEqual(the_list.exchange_history(key), (list_exchange.FiledExchange.from_exchange(old),))
                visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
                self.assertTrue(visible[key].unread_answer)
                self.assertIn(reply, visible[key].log)
                handoff = visible[key].exchange_handoff
                if isinstance(handoff, review_items.FiledReviewExchange):
                    self.assertFalse(handoff.answer_events)
                    self.assertFalse(handoff.filed_investigation_answer)

    def test_open_change_slot_keeps_its_tagged_reply_visible_even_with_a_receipt(self) -> None:
        prompt = ReviewLog(START, "nate", "question: Which side?", "current")
        reply = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East.", "answer:current")
        open_slot = delivery_state.OpenQuestion("current", "Which side?", delivery_state.NoDelivery())
        item = replace(self.change_with_log((prompt, reply), open_slot), answer_time=FIRST_REPLY)
        status, preview = self.migrate_change(item)
        self.assertEqual(status, 0)
        self.assertIn(f"  {item.key}: 1", preview)
        self.assertFalse(the_list.exchange_history(item.key))
        answer = delivery_state.AnsweredQuestion("current", "Which side?", "East.")
        self.assertEqual(self.migrate_change(self.change_with_log((prompt, reply), answer))[0], 0)
        saved, = the_list.exchange_history(item.key)
        self.assertEqual((saved.exchange_id, saved.question), ("question:current", "Which side?"))
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("East.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        self.assertEqual(self.migrate_change(item)[0], 0)
        self.assertEqual(the_list.exchange_history(item.key), (saved,))
        handoff = self.check_change_handoff(item, frozenset(), unread=True)
        self.assertFalse(handoff.filed_slot_id)

    def test_submitted_tagged_initial_requires_owner_and_respects_terminal_boundaries(self) -> None:
        prompt = ReviewLog(START, "nate", "question: Which route?", "Q1")
        reply = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: North.", "answer:Q1")
        cases = (((), ASKER.id), *(((ReviewLog(READ, "nate", words),), OWNER.id) for words in (
            "approve: Continue.", "decline: Stop.", "Superseded followup: Which route?",
            "User chose approve before the answer; superseded the previous wait.",
            "Review C1: works superseded the question Q1 before the answer arrived.",
            "Change review #2290: works superseded the question before the answer arrived.")))
        for number, (events, author) in enumerate(cases, 1):
            with self.subTest(events=events, author=author):
                name, request = f"tagged-initial-{number}", f"request-123456789{number}"
                fields: update_registration.OutstandingItem = {
                    "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": f"Q{number}",
                    "review_submission": new_item_dialog.stored_submission(origin(request)),
                    "review_log": encode((prompt, reply)),
                    "followups": [{"followup": "Which route?", "reply": "North.", "question_id": "Q1"}],
                }
                key = self.native(name, fields)
                self.assertEqual(self.migrate(apply=True)[0], 0)
                source_key = f"submission/question/{request}"
                saved, = the_list.exchange_history(source_key)
                self.assertEqual((saved.exchange_id, saved.question, saved.answerer), ("followup:1", "Which route?", OWNER.id))
                self.assertEqual(saved.answer, list_exchange.ExchangeAnswer(
                    "North.", SECOND_REPLY, list_exchange.AnswerRead.UNREAD))
                wrong = replace(reply, who=author)
                _ = self.native(name, {**fields, "review_log": encode((prompt, *events, wrong))})
                status, preview = self.migrate(apply=True)
                self.assertEqual(status, 0)
                self.assertIn(f"  {source_key}: 1", preview)
                self.assertEqual(the_list.exchange_history(source_key), (saved,))
                visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
                self.assertTrue(visible[key].unread_answer)
                self.assertIn(wrong, visible[key].log)
                handoff = visible[key].exchange_handoff
                if isinstance(handoff, review_items.FiledReviewExchange):
                    self.assertFalse(handoff.answer_events)
                    self.assertFalse(handoff.hides_card)

    def test_scoped_tagged_reply_after_supersession_cannot_file_or_claim(self) -> None:
        prompt = ReviewLog(START, "nate", "question: Which side?", "Q1")
        reply = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: East.", "answer:Q1")
        boundary = ReviewLog(READ, "nate", "Superseded followup: Which side?")
        slot = delivery_state.OpenQuestion("current", "When?", delivery_state.NoDelivery())
        for number, filing in enumerate(("new", "bound", "legacy"), 1):
            key = f"fixture/C{number}"
            original = replace(self.change_with_log((prompt, reply), slot), key=key)
            if filing == "bound":
                self.assertEqual(self.migrate_change(original)[0], 0)
            elif filing == "legacy":
                self.file_fixture_exchange(list_exchange.Exchange(
                    list_exchange.Source.SCOPED_REPLY, key, "question:Q1", list_exchange.Direction.ANSWER_TO_NATE,
                    "Which side?", START, list_exchange.Nate.USER, OWNER.id,
                    list_exchange.ExchangeAnswer("East.", SECOND_REPLY, list_exchange.AnswerRead.UNREAD)))
            before = the_list.exchange_history(key)
            changed = replace(self.change_with_log((prompt, boundary, reply), slot), key=key)
            status, preview = self.migrate_change(changed)
            self.assertEqual(status, 0)
            self.assertIn(f"  {key}: 1", preview)
            self.assertEqual(the_list.exchange_history(key), before)
            projected, = answer_sources.apply_review_handoffs([changed], user_zone(), members=MEMBERS)
            self.assertTrue(projected.unread_answer)
            self.assertIn(reply, projected.log)
            handoff = projected.exchange_handoff
            if isinstance(handoff, review_items.FiledReviewExchange):
                self.assertFalse(handoff.answer_events)

    def test_same_tag_cannot_restore_a_staff_reply_after_supersession(self) -> None:
        prompt = ReviewLog(START, "nate", "question: Which side?", "Q1")
        reply = ReviewLog(SECOND_REPLY, ASKER.id, "Answer: East.", "answer:Q1")
        approval = ReviewLog(SECOND_REPLY + timedelta(minutes=1), "nate", "answer: Proceed.")
        superseded = ReviewLog(READ, "nate", "Superseded followup: Which side?")
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a route", "question": "Which route?", "waiting_why": "Which side?",
            "review_log": encode((prompt, reply, approval)),
        }
        key = self.native("staff-tag-supersession", fields, status="closed")
        self.assertEqual(self.migrate(apply=True)[0], 0)
        saved = the_list.exchange_history(key)
        self.assertEqual([exchange.exchange_id for exchange in saved], ["initial", "legacy-followup"])
        _ = self.native("staff-tag-supersession", {**fields, "review_log": encode((prompt, superseded, reply, approval))},
                        status="closed")
        status, preview = self.migrate(apply=True)
        self.assertEqual(status, 0)
        self.assertIn(f"  {key}: 1", preview)
        self.assertEqual(the_list.exchange_history(key), saved)
        item, = review_items.read(self.review, members=MEMBERS)
        self.assertIn(reply, item.log)
        handoff = item.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.answer_events)
        self.assertFalse(handoff.hides_card)

    def test_tagged_replacement_after_supersession_cannot_prove_a_bug_initial_reply(self) -> None:
        first = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: North.")
        prompt = ReviewLog(SECOND_ASK, "nate", "question: Which side?", "Q1")
        boundary = ReviewLog(SECOND_ASK + timedelta(minutes=1), "nate", "Superseded followup: Which side?")
        reply = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: East.", "answer:Q1")
        for number, prior in enumerate((False, True), 1):
            key = self.legacy_report(number, (first, prompt, reply), answer="East.")
            if prior:
                self.assertEqual(self.migrate(apply=True)[0], 0)
            before = the_list.exchange_history(key)
            self.assertEqual([entry.exchange_id for entry in before], ["initial", "question:Q1"] if prior else [])
            _ = self.legacy_report(number, (first, prompt, boundary, reply), answer="East.")
            status, preview = self.migrate(apply=True)
            self.assertEqual(status, 0)
            self.assertIn(f"  {key}: 2", preview)
            self.assertEqual(the_list.exchange_history(key), before)
            visible = {item.key: item for item in review_items.read(self.review, members=MEMBERS, show="open")}
            self.assertTrue(visible[key].unread_answer)
            self.assertIn(reply, visible[key].log)

    def test_owner_name_and_id_cannot_file_the_same_anonymous_reply_twice(self) -> None:
        reply = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East.")
        copy = replace(reply, who=OWNER.name)
        log = (ReviewLog(START, "nate", "question: Which side?"), reply,
               ReviewLog(SECOND_ASK, "nate", "question: Which road?"), copy)
        slot = delivery_state.OpenQuestion("current", "When?", delivery_state.NoDelivery())
        item = replace(self.change_with_log(log, slot), answer_time=FIRST_REPLY)
        for _ in range(2):
            status, preview = self.migrate_change(item)
            self.assertEqual(status, 0)
            self.assertIn(f"  {item.key}: 2", preview)
            self.assertFalse(the_list.exchange_history(item.key))
            projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
            self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
            self.assertTrue(projected.unread_answer)

    def test_vanished_log_reply_still_reserves_its_identity_against_a_slot(self) -> None:
        reply = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East.")
        log = (ReviewLog(START, "nate", "question: Which side?"), reply)
        original = self.change_with_log(log, delivery_state.OpenQuestion("current", "When?", delivery_state.NoDelivery()))
        self.assertEqual(self.migrate_change(original)[0], 0)
        before = the_list.exchange_history(original.key)
        later = self.change_with_log((), delivery_state.AnsweredQuestion("later", "Which road?", "East."))
        assert isinstance(later.source, review_items.ChangeSource)
        later = replace(later, source=replace(later.source, answered_by=staff.StaffId(OWNER.name), answered_at=FIRST_REPLY),
                        answer_time=FIRST_REPLY)
        self.assertEqual(self.migrate_change(later)[0], 0)
        self.assertEqual(the_list.exchange_history(later.key), before)
        projected, = answer_sources.apply_review_handoffs([later], user_zone(), members=MEMBERS)
        self.assertTrue(projected.unread_answer)
        self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)

    def test_authoritative_slot_reserves_its_reply_before_anonymous_history(self) -> None:
        prompt = ReviewLog(START, "nate", "question: Which side?")
        reply = ReviewLog(FIRST_REPLY, OWNER.name, "Answer: East.")
        for number, historical_tag in enumerate(("", "historical"), 1):
            tagged_prompt = replace(prompt, feedback_request_id=historical_tag)
            tagged_reply = replace(reply, feedback_request_id=question_path.answer_log_id(historical_tag)) if historical_tag else reply
            item = self.change_with_log((tagged_prompt, tagged_reply), delivery_state.AnsweredQuestion("current", "Which road?", "East."))
            assert isinstance(item.source, review_items.ChangeSource)
            item = replace(item, key=f"fixture/C{number}", answer_time=FIRST_REPLY,
                           source=replace(item.source, answered_by=OWNER.id, answered_at=FIRST_REPLY))
            status, preview = self.migrate_change(item)
            self.assertEqual(status, 0)
            self.assertIn(f"  {item.key}: 2", preview)
            self.assertFalse(the_list.exchange_history(item.key))
            projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
            self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
            self.assertTrue(projected.unread_answer)

    def test_feedback_and_replacement_bound_tagged_submitted_initial(self) -> None:
        prompt = ReviewLog(START, "nate", "question: Which route?", "Q1")
        reply = ReviewLog(SECOND_REPLY, OWNER.id, "Answer: North.", "answer:Q1")
        note = ReviewLog(SECOND_ASK, OWNER.id, "Checked the map.")
        for number, words in enumerate(("feedback: Check again.", "question: Which road?"), 1):
            request = f"request-123456789{number}"
            name = f"initial-request-boundary-{number}"
            fields: update_registration.OutstandingItem = {
                "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": f"Q{number}",
                "review_submission": new_item_dialog.stored_submission(origin(request)),
                "review_log": encode((prompt, note, reply)),
                "reply_log_positions": {"0": 2},
                "followups": [{"followup": "Which route?", "reply": "North.", "question_id": "Q1",
                               "replied_at": SECOND_REPLY.isoformat()}],
            }
            key = self.native(name, fields)
            source_key = f"submission/question/{request}"
            self.assertEqual(self.migrate(apply=True)[0], 0)
            before = the_list.exchange_history(source_key)
            self.assertEqual([exchange.exchange_id for exchange in before], ["followup:1"])
            self.assertNotIn(key, {item.key for item in review_items.read(self.review, members=MEMBERS, show="open")})
            events = (prompt, replace(note, who="nate", words=words), reply)
            _ = self.native(name, {**fields, "review_log": encode(events)})
            raw = next(item for item in review_items.read(self.review, members=MEMBERS, sources=[], include_filed=True)
                       if item.key == key)
            verifier = answer_sources.ExchangeVerifier(raw, user_zone(), MEMBERS, before)
            for proof in answer_sources.ReplyProof:
                with self.subTest(proof=proof, words=words):
                    self.assertIs(verifier.verify(answer_sources.NativePairReply(0, 2), proof),
                                  answer_sources.UnverifiedReply.CONFLICT)
            status, preview = self.migrate(apply=True)
            self.assertEqual(status, 0)
            self.assertIn(f"  {source_key}: 1", preview)
            self.assertEqual(the_list.exchange_history(source_key), before)
            visible = next(item for item in review_items.read(self.review, members=MEMBERS, show="open") if item.key == key)
            self.assertTrue(visible.unread_answer)
            self.assertIn(reply, visible.log)
            handoff = visible.exchange_handoff
            assert isinstance(handoff, review_items.FiledReviewExchange)
            self.assertFalse(handoff.answer_events)

    def test_later_submitted_reply_requires_its_owner_for_all_proofs(self) -> None:
        prompt = ReviewLog(SECOND_ASK, "nate", "question: Which side?", "Q2")
        first = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: North.")
        last = ReviewLog(SECOND_REPLY, OWNER.name, "Answer: East.", "answer:Q2")
        request = "request-1234567890"
        fields: update_registration.OutstandingItem = {
            "since": FILED, "text": "Choose a route", "question": "Which route?", "review_id": "Q1",
            "review_submission": new_item_dialog.stored_submission(origin(request)),
            "review_log": encode((first, prompt, last)),
            "reply_log_positions": {"0": 0, "1": 2},
            "followups": [{"followup": "Which route?", "reply": "North."},
                          {"followup": "Which side?", "reply": "East.", "question_id": "Q2",
                           "replied_at": SECOND_REPLY.isoformat()}],
        }
        key = self.native("later-foreign", fields)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        source_key = f"submission/question/{request}"
        before = the_list.exchange_history(source_key)
        self.assertEqual([(exchange.exchange_id, exchange.answerer) for exchange in before],
                         [("followup:1", OWNER.id), ("followup:2", OWNER.id)])
        foreign = replace(last, who=ASKER.id)
        _ = self.native("later-foreign", {**fields, "review_log": encode((first, prompt, foreign))})
        raw, = review_items.read(self.review, members=MEMBERS, sources=[], include_filed=True)
        verifier = answer_sources.ExchangeVerifier(raw, user_zone(), MEMBERS, before)
        for proof in answer_sources.ReplyProof:
            with self.subTest(proof=proof):
                self.assertIs(verifier.verify(answer_sources.NativePairReply(1, 2), proof),
                              answer_sources.UnverifiedReply.CONFLICT)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.exchange_history(source_key), before)
        visible, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual(visible.key, key)
        self.assertTrue(visible.unread_answer)
        self.assertIn(foreign, visible.log)
        handoff = visible.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertEqual(handoff.exchange_ids, frozenset({"followup:1"}))
        self.assertEqual({visible.log[position] for position in handoff.answer_events}, {first})

    def test_investigation_keeps_a_foreign_followup_in_review(self) -> None:
        first = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: North.")
        prompt = ReviewLog(SECOND_ASK, "nate", "question: Which side?", "Q2")
        foreign = ReviewLog(SECOND_REPLY, ASKER.id, "Answer: East.", "answer:Q2")
        binding = list_exchange.ExchangeBinding(list_exchange.QuestionSlot("Q2"), list_exchange.TaggedReply("answer:Q2"))
        for number, prior_binding in enumerate((None, binding, list_exchange.UnboundExchange.LEGACY), 1):
            with self.subTest(binding=prior_binding):
                key = self.legacy_report(number, (first, prompt, foreign), answer="East.",
                                         kind=investigation.InvestigationKind.INVESTIGATION)
                if prior_binding is not None:
                    old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "question:Q2",
                        list_exchange.Direction.ANSWER_TO_NATE, "Which side?", SECOND_ASK, list_exchange.Nate.USER, ASKER.id,
                        list_exchange.ExchangeAnswer("East.", SECOND_REPLY, list_exchange.AnswerRead.UNREAD), binding=prior_binding)
                    self.file_fixture_exchange(old)
                before = the_list.exchange_history(key)
                raw = next(item for item in review_items.read(self.review, members=MEMBERS, sources=[], include_filed=True)
                           if item.key == key)
                verifier = answer_sources.ExchangeVerifier(raw, user_zone(), MEMBERS, before)
                candidate = (answer_sources.FiledReply("question:Q2", 2) if prior_binding is binding
                             else answer_sources.LegacyReply("question:Q2", 1, 2) if prior_binding is not None
                             else answer_sources.HistoryReply(1, 2))
                for proof in answer_sources.ReplyProof:
                    with self.subTest(proof=proof):
                        self.assertIs(verifier.verify(candidate, proof), answer_sources.UnverifiedReply.CONFLICT)
                status, preview = self.migrate(apply=True)
                self.assertEqual(status, 0)
                self.assertIn(f"  {key}: 2", preview)
                self.assertEqual(the_list.exchange_history(key), before)
                visible = next(item for item in review_items.read(self.review, members=MEMBERS, show="open") if item.key == key)
                self.assertTrue(visible.unread_answer)
                self.assertIn(foreign, visible.log)
                handoff = visible.exchange_handoff
                if isinstance(handoff, review_items.FiledReviewExchange):
                    self.assertFalse(handoff.filed_investigation_answer)
                    self.assertFalse(handoff.answer_events)

    def test_restored_investigation_log_uses_the_native_receipt(self) -> None:
        log = (ReviewLog(START, "nate", "Sent"),)
        key = self.legacy_report(1, log, answer="North.", kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        original = the_list.exchange_history(key)
        before, = original
        self.assertEqual(before.exchange_id, "initial")
        self.assertEqual(before.binding, list_exchange.ExchangeBinding(
            list_exchange.QuestionRecord("initial"), list_exchange.ReplyWithoutEvent.NATIVE_RECORD))
        with the_list.lock_exchange_source(key) as locked:
            receipt = locked.reservation.with_suffix(".saved")
        content = receipt.read_bytes()
        record = investigation.review_action(OWNER.id, "I1", "question", "Which side?")
        restored = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: North.")
        self.assertIn(restored, record.log)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        after = the_list.exchange_history(key)
        self.assertEqual(after, original)
        self.assertEqual(list_exchange.encode(after), list_exchange.encode(original))
        self.assertEqual(hash(after), hash(original))
        self.assertEqual(receipt.read_bytes(), content)
        waiting, = review_items.read(self.review, members=MEMBERS, show="active")
        self.assertIs(waiting.state, review_items.ReviewState.WAITING)
        self.assertFalse(waiting.unread_answer)
        handoff = waiting.exchange_handoff
        assert isinstance(handoff, review_items.FiledReviewExchange)
        self.assertFalse(handoff.hides_card)
        self.assertEqual(handoff.exchange_ids, frozenset({"initial"}))
        self.assertEqual({waiting.log[position] for position in handoff.answer_events}, {restored})

    def test_failed_pending_read_leaves_only_that_card_without_a_handoff(self) -> None:
        positions = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: North."),)
        for number in (1, 2):
            _ = self.legacy_report(number, positions, answer="North.", kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        first, second = sorted(review_items.read(self.review, members=MEMBERS, sources=[], include_filed=True),
                               key=lambda item: item.key)
        filed_first, filed_second = answer_sources.apply_review_handoffs([first, second], user_zone(), members=MEMBERS)
        first_handoff, second_handoff = filed_first.exchange_handoff, filed_second.exchange_handoff
        assert isinstance(first_handoff, review_items.FiledReviewExchange)
        assert isinstance(second_handoff, review_items.FiledReviewExchange)
        self.assertTrue(first_handoff.hides_card)
        self.assertNotEqual(first_handoff.destination, second_handoff.destination)
        waiting = replace(second, state=review_items.ReviewState.WAITING, exchange_handoff=first_handoff)
        pending = the_list.pending_exchanges

        def fail_selected(key: str, *, sources: list[Path] | None = None) -> tuple[list_exchange.FiledExchange, ...]:
            if key == second.key:
                raise OSError("The pending exchange could not be read.")
            return pending(key, sources=sources)

        for items in ([first, waiting], [waiting, first]):
            with (patch.object(the_list, "pending_exchanges", side_effect=fail_selected),
                  self.assertLogs(review_items.__name__, level="WARNING")):
                projected = answer_sources.apply_review_handoffs(items, user_zone(), members=MEMBERS)
            result = {item.key: item for item in projected}
            self.assertEqual(result[first.key].exchange_handoff, first_handoff)
            self.assertEqual(result[second.key], replace(waiting, exchange_handoff=review_items.NoFiledReviewExchange.ABSENT))
            self.assertFalse(review_items.on_list(result[second.key]))

    def test_saved_anonymous_reply_and_current_slot_stay_unresolved(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?", "historical"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: East."))
        for number, previously_filed in enumerate((False, True), 1):
            with self.subTest(previously_filed=previously_filed):
                old = self.change_with_log(log, delivery_state.OpenQuestion("current", "Which road?", delivery_state.NoDelivery()))
                old = replace(old, key=f"fixture/C{number}", answer_time=FIRST_REPLY)
                if previously_filed:
                    self.assertEqual(self.migrate_change(old)[0], 0)
                before = the_list.exchange_history(old.key)
                with the_list.lock_exchange_source(old.key) as locked:
                    receipt = locked.reservation.with_suffix(".saved")
                receipt_before = receipt.read_bytes() if previously_filed else b""
                assert isinstance(old.source, review_items.ChangeSource)
                current = delivery_state.AnsweredQuestion("current", "Which road?", "East.")
                item = replace(old, source=replace(old.source, answered_by=OWNER.id, answered_at=FIRST_REPLY,
                                                   slots=replace(old.source.slots, question=current)))
                for _ in range(2):
                    status, preview = self.migrate_change(item)
                    self.assertEqual(status, 0)
                    self.assertIn(f"  {item.key}: 2", preview)
                    self.assertEqual(the_list.exchange_history(item.key), before)
                    projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
                    self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
                    self.assertTrue(projected.unread_answer)
                if previously_filed:
                    saved, = before
                    self.assertEqual((saved.exchange_id, saved.question), ("question:historical", "Which side?"))
                    self.assertEqual(receipt.read_bytes(), receipt_before)
                else:
                    self.assertFalse(receipt.exists())

    def test_unknown_change_slot_requires_its_receipt_before_the_card_hides(self) -> None:
        slot = delivery_state.AnsweredQuestion("current", "Which road?", "East.")
        item = self.change_with_log((), slot)
        assert isinstance(item.source, review_items.ChangeSource)
        event = ReviewLog(FIRST_REPLY, ASKER.name, "Answer: East.", question_path.answer_log_id(slot.question_id))
        item = replace(item, source=replace(item.source, answered_at=FIRST_REPLY), log=(event,), answer_time=FIRST_REPLY)

        visible, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
        self.assertFalse(review_items.on_list(visible))
        self.assertTrue(visible.unread_answer)
        for _ in range(2):
            self.assertEqual(self.migrate_change(item)[0], 0)
        row, = the_list.records(KEEPER.id)
        saved, = row.filed_exchanges
        self.assertEqual(row.owner, ASKER.id)
        self.assertEqual((saved.exchange_id, saved.question), ("question:current", slot.text))
        self.assertEqual(saved.answerer, list_exchange.UNRECORDED_ANSWERER)
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("East.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD))
        self.assertEqual(saved.binding, list_exchange.ExchangeBinding(
            list_exchange.QuestionSlot("current"), list_exchange.ReplyWithoutEvent.SLOT))
        with the_list.lock_exchange_source(item.key) as locked:
            receipt = locked.reservation.with_suffix(".saved")
        exact_receipt = receipt.read_bytes()
        handoff = self.check_change_handoff(item, frozenset({0}), unread=False)
        self.assertEqual(handoff.filed_slot_id, slot.question_id)
        self.assertTrue(handoff.hides_card)

        validating = replace(item, state=review_items.ReviewState.VALIDATING)
        handoff = self.check_change_handoff(validating, frozenset({0}), unread=False)
        self.assertFalse(handoff.hides_card)

        _ = receipt.unlink()
        visible, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
        self.assertFalse(review_items.on_list(visible))
        self.assertTrue(visible.unread_answer)
        self.assertEqual(self.migrate_change(item)[0], 0)
        self.assertEqual(receipt.read_bytes(), exact_receipt)
        self.assertTrue(self.check_change_handoff(item, frozenset({0}), unread=False).hides_card)

    def test_unknown_change_slot_checks_unclaimed_anonymous_copy_for_the_same_time(self) -> None:
        log = (ReviewLog(START, "nate", "feedback: Check the result."),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: East."))
        item = self.change_with_log(log, delivery_state.AnsweredQuestion("current", "Which road?", "East."))
        assert isinstance(item.source, review_items.ChangeSource)
        same_time = replace(item, source=replace(item.source, answered_at=FIRST_REPLY), answer_time=FIRST_REPLY)
        status, preview = self.migrate_change(same_time)
        self.assertEqual(status, 0)
        self.assertIn(f"  {item.key}: 2", preview)
        self.assertFalse(the_list.exchange_history(item.key))
        projected, = answer_sources.apply_review_handoffs([same_time], user_zone(), members=MEMBERS)
        self.assertTrue(projected.unread_answer)
        self.assertFalse(review_items.on_list(projected))

        other_time = replace(item, source=replace(item.source, answered_at=SECOND_REPLY), answer_time=SECOND_REPLY)
        status, preview = self.migrate_change(other_time)
        self.assertEqual(status, 0)
        self.assertIn("Unresolved legacy replies: 0", preview)
        saved, = the_list.exchange_history(item.key)
        self.assertEqual(saved.answerer, list_exchange.UNRECORDED_ANSWERER)
        self.assertEqual(saved.answer, list_exchange.ExchangeAnswer("East.", SECOND_REPLY, list_exchange.AnswerRead.UNREAD))
        handoff = self.check_change_handoff(other_time, frozenset(), unread=True)
        self.assertFalse(handoff.hides_card)

    def test_validator_fallback_resolves_once_and_unknown_author_blocks_an_anonymous_copy(self) -> None:
        log = (ReviewLog(START, "nate", "question: Which side?"),
               ReviewLog(FIRST_REPLY, OWNER.name, "Answer: East."))
        slot = delivery_state.AnsweredQuestion("current", "Which road?", "East.")
        for validators in ((OWNER.id,), (), (OWNER.id, ASKER.id)):
            with self.subTest(validators=validators):
                item = self.change_with_log(log, slot)
                assert isinstance(item.source, review_items.ChangeSource)
                item = replace(item, answer_time=FIRST_REPLY, source=replace(
                    item.source, validators=validators, answered_at=FIRST_REPLY))
                status, preview = self.migrate_change(item)
                self.assertEqual(status, 0)
                self.assertIn(f"  {item.key}: 2", preview)
                self.assertFalse(the_list.exchange_history(item.key))
                projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
                self.assertIs(projected.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
                self.assertTrue(projected.unread_answer)
        source = item.source
        assert isinstance(source, review_items.ChangeSource)
        safe = replace(item, source=replace(source, validators=(OWNER.id,),
                       slots=replace(source.slots, question=replace(slot, answer="West."))))
        self.assertEqual(self.migrate_change(safe)[0], 0)
        saved = the_list.exchange_history(item.key)
        self.assertEqual({row.exchange_id: row.answerer for row in saved if row.question == slot.text},
                         {"question:current": OWNER.id})

    def test_investigation_keeps_the_current_answer_visible_when_only_a_different_reply_is_filed(self) -> None:
        log = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East."),)
        key = self.legacy_report(1, log, answer="East.", kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        before, = the_list.exchange_history(key)
        self.assertEqual(before.exchange_id, "initial")
        with the_list.lock_exchange_source(key) as locked:
            receipt = locked.reservation.with_suffix(".saved")
        receipt_before = receipt.read_bytes()
        _ = self.legacy_report(1, log, answer="West.", kind=investigation.InvestigationKind.INVESTIGATION)
        current, = review_items.read(self.review, members=MEMBERS, show="open")
        self.assertEqual(current.key, key)
        self.assertTrue(current.unread_answer)
        self.assertFalse(review_items.on_list(current))
        self.assertIn(log[0], current.log)
        self.assertIs(current.exchange_handoff, review_items.NoFiledReviewExchange.ABSENT)
        inventory = answer_sources.read_exchanges(self.review, members=MEMBERS)
        self.assertFalse(inventory.exchanges)
        self.assertEqual(inventory.unresolved, ((key, 1),))
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertEqual(the_list.exchange_history(key), (before,))
        self.assertEqual(receipt.read_bytes(), receipt_before)

        fresh = self.legacy_report(2, log, answer="West.", kind=investigation.InvestigationKind.INVESTIGATION)
        expanded = (*log, ReviewLog(SECOND_ASK, "nate", "question: Which road?", "later"),
                    ReviewLog(SECOND_REPLY, OWNER.id, "Answer: West.", "answer:later"))
        explained = self.legacy_report(3, expanded, answer="West.", kind=investigation.InvestigationKind.INVESTIGATION)
        self.assertEqual(self.migrate(apply=True)[0], 0)
        self.assertFalse(the_list.exchange_history(fresh))
        self.assertEqual({row.question: row.answer.text for row in the_list.exchange_history(explained)
                          if isinstance(row.answer, list_exchange.ExchangeAnswer)},
                         {"Which route?": "East.", "Which road?": "West."})
        visible = {item.key for item in review_items.read(self.review, members=MEMBERS, show="open")}
        self.assertEqual(visible, {key, fresh})

    def test_list_write_rejects_all_conflicting_pending_and_incoming_replies(self) -> None:
        key = "fixture/C1"
        first = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "question:first",
            list_exchange.Direction.ANSWER_TO_NATE, "Which side?", START, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("East.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD),
            binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("first"), list_exchange.LoggedReply(1, "a" * 64)))
        duplicate = replace(first, exchange_id="question:second", question="Which road?",
                            answerer=list_exchange.RecordedAnswerer(OWNER.name),
                            binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("second"), list_exchange.ReplyWithoutEvent.SLOT))
        other = replace(first, exchange_id="question:third", question="When?",
                        answer=list_exchange.ExchangeAnswer("Now.", SECOND_REPLY, list_exchange.AnswerRead.UNREAD),
                        binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("third"), list_exchange.TaggedReply("answer:third")))
        with the_list.lock_exchange_source(key) as locked:
            with self.assertRaises(the_list.ConflictingExchangeReplies):
                _ = the_list.file_exchanges(locked, (first, duplicate), first.question,
                    linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
            self.assertFalse(locked.reservation.exists())
            pending = locked.reservation.with_suffix(".pending")
            original = (list_exchange.FiledExchange.from_exchange(first),)
            _ = pending.write_text(list_exchange.encode(original), encoding="utf-8")
            for _ in range(2):
                destination = the_list.file_exchanges(locked, (duplicate, other), other.question,
                    linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
                row = list_records.load(destination.keeper, f"L{destination.number}")
                expected = list_exchange.FiledExchange.from_exchange(other)
                self.assertEqual(row.filed_exchanges, (expected,))
                self.assertEqual(the_list.confirmed_exchanges(key, destination, row.filed_exchanges), {expected})
                self.assertEqual(list_exchange.decode(pending.read_text(encoding="utf-8")), original)

    def test_list_write_matches_an_unknown_author_to_any_author(self) -> None:
        key = "fixture/C1"
        answer = list_exchange.ExchangeAnswer("East.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD)
        unknown = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "question:unknown",
            list_exchange.Direction.ANSWER_TO_NATE, "Which side?", START, list_exchange.Nate.USER,
            list_exchange.UNRECORDED_ANSWERER, answer,
            binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("unknown"), list_exchange.ReplyWithoutEvent.SLOT))
        replies = (replace(unknown, exchange_id="question:owner", answerer=OWNER.id,
                           binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("owner"),
                                                                 list_exchange.TaggedReply("answer:owner"))),
                   replace(unknown, exchange_id="question:asker", answerer=ASKER.id,
                           binding=list_exchange.ExchangeBinding(list_exchange.QuestionSlot("asker"),
                                                                 list_exchange.TaggedReply("answer:asker"))))
        with the_list.lock_exchange_source(key) as locked:
            with self.assertRaises(the_list.ConflictingExchangeReplies):
                _ = the_list.file_exchanges(locked, (unknown, *replies), unknown.question,
                    linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
            self.assertFalse(locked.reservation.exists())
            pending = locked.reservation.with_suffix(".pending")
            _ = pending.write_text(list_exchange.encode((list_exchange.FiledExchange.from_exchange(unknown),)),
                                   encoding="utf-8")
            with self.assertRaises(the_list.ConflictingExchangeReplies):
                _ = the_list.file_exchanges(locked, replies, unknown.question,
                    linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=MEMBERS)
            self.assertFalse(locked.reservation.exists())
            pending.unlink()
            destination = the_list.file_exchanges(locked, replies, unknown.question, linked=the_list.NextNumber.AVAILABLE,
                                                  owner=OWNER.id, members=MEMBERS)
        saved = the_list.exchange_history(key)
        self.assertEqual({row.answerer for row in saved}, {OWNER.id, ASKER.id})
        with the_list.lock_exchange_source(key) as locked:
            with self.assertRaises(the_list.ConflictingExchangeReplies):
                _ = the_list.file_exchanges(locked, (unknown,), unknown.question, linked=destination,
                                            owner=OWNER.id, members=MEMBERS)
        self.assertEqual(the_list.exchange_history(key), saved)
        self.assertEqual(the_list.confirmed_exchanges(key, destination, saved), set(saved))

    def test_random_reply_claims_and_review_receipts(self) -> None:
        choices = random.Random(46712)
        hidden = visible = 0
        unknown_with_copy = unknown_without_copy = 0
        for number in range(1, 65):
            case_state = self.state / f"case-{number}"
            with (self.subTest(case=number),
                  patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(case_state)})):
                historical_tag = choices.choice(("", "historical"))
                reply_tag = question_path.answer_log_id(historical_tag) if historical_tag and choices.choice((True, False)) else ""
                log = (ReviewLog(START, "nate", "question: Which side?", historical_tag),
                       ReviewLog(FIRST_REPLY, choices.choice((OWNER.name, OWNER.id)), "Answer: East.", reply_tag))
                if choices.choice((True, False)):
                    log += (ReviewLog(SECOND_ASK, "nate", "question: When?", "later"),
                            ReviewLog(SECOND_REPLY, OWNER.name, "Answer: Now.", "answer:later"))
                key = f"fixture/C{number}"
                old_slot = delivery_state.OpenQuestion("current", "Which road?", delivery_state.NoDelivery())
                old = replace(self.change_with_log(log, old_slot), key=key, answer_time=FIRST_REPLY)
                prior = choices.choice(("fresh", "pending", "saved"))
                if prior != "fresh":
                    proposed = answer_sources.ExchangeVerifier(old, user_zone(), MEMBERS).resolve(key, ()).exchanges
                    saved = next(exchange for exchange in proposed if exchange.question == "Which side?")
                    if prior == "saved":
                        self.file_fixture_exchange(saved)
                    else:
                        with the_list.lock_exchange_source(key) as locked:
                            _ = locked.reservation.with_suffix(".pending").write_text(
                                list_exchange.encode((list_exchange.FiledExchange.from_exchange(saved),)), encoding="utf-8")
                current_words = choices.choice(("East.", "West."))
                if choices.choice((True, False)):
                    source = old.source
                    assert isinstance(source, review_items.ChangeSource)
                    slot = delivery_state.AnsweredQuestion("current", old_slot.text, current_words)
                    source = replace(source, slots=replace(source.slots, question=slot), answered_at=FIRST_REPLY,
                                     answered_by=choices.choice((OWNER.id, staff.StaffId(OWNER.name), staff.StaffId(""))),
                                     validators=choices.choice(((), (OWNER.id,))))
                    old = replace(old, source=source)
                with patch.object(review_items, "read_current", return_value=old):
                    for _ in range(2):
                        answer_sources.file_saved_review(old, MEMBERS)
                durable = [exchange for row in the_list.records(KEEPER.id)
                           for exchange in row.filed_exchanges if exchange.source_key == key]
                source = old.source
                if isinstance(source, review_items.ChangeSource) and isinstance(
                        source.slots.question, delivery_state.AnsweredQuestion):
                    current_rows = [exchange for exchange in durable if exchange.exchange_id == "question:current"]
                    unknown = not source.answered_by and not source.validators
                    if current_words == "East.":
                        self.assertFalse(current_rows)
                        self.assertEqual(any(exchange.question == "Which side?" for exchange in durable), prior == "saved")
                        unknown_with_copy += int(unknown)
                    elif unknown:
                        current_row, = current_rows
                        self.assertEqual(current_row.answerer, list_exchange.UNRECORDED_ANSWERER)
                        unknown_without_copy += 1
                identities: set[tuple[staff.StaffId, datetime, str]] = set()
                claimants: dict[tuple[datetime, str], set[staff.StaffId]] = {}
                for exchange in durable:
                    if not isinstance(exchange.answer, list_exchange.ExchangeAnswer):
                        continue
                    assert isinstance(exchange.answer.time, datetime)
                    author = exchange.answerer
                    if isinstance(author, list_exchange.RecordedAnswerer):
                        author = staff.StaffId(author.name)
                    identity = (OWNER.id if author == OWNER.name else staff.StaffId(author),
                                exchange.answer.time, exchange.answer.text.rstrip())
                    self.assertNotIn(identity, identities)
                    identities.add(identity)
                    authors = claimants.setdefault(identity[1:], set())
                    missing_author = staff.StaffId(list_exchange.UNRECORDED_ANSWERER.name)
                    self.assertNotIn(missing_author, authors)
                    if identity[0] == missing_author:
                        self.assertFalse(authors)
                    authors.add(identity[0])

                report_log = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East."),)
                if choices.choice((True, False)):
                    report_log += (ReviewLog(SECOND_ASK, "nate", "question: When?", "later"),
                                   ReviewLog(SECOND_REPLY, OWNER.name, "Answer: Now.", "answer:later"))
                last_words = report_log[-1].words[8:]
                report_key = self.legacy_report(number, report_log, answer=last_words,
                                                kind=investigation.InvestigationKind.INVESTIGATION)
                path = investigation.review_record_path(OWNER.id, f"I{number}")
                record = investigation.read_review_record(path)
                item = review_items.investigation_item(record, MEMBERS, path)
                with patch.object(review_items, "read_current", return_value=item):
                    answer_sources.file_saved_review(item, MEMBERS)
                with the_list.lock_exchange_source(report_key) as locked:
                    receipt = locked.reservation.with_suffix(".saved")
                kept = choices.choice((True, False))
                current = choices.choice((True, False))
                if not kept:
                    receipt_lines = receipt.read_text(encoding="utf-8").splitlines(keepends=True)
                    if len(receipt_lines) > 1:
                        _ = receipt.write_text(choices.choice(receipt_lines), encoding="utf-8")
                    else:
                        _ = receipt.unlink()
                if not current:
                    item = review_items.investigation_item(replace(record, answer="Later."), MEMBERS, path)
                projected, = answer_sources.apply_review_handoffs([item], user_zone(), members=MEMBERS)
                handoff = projected.exchange_handoff
                hides_card = isinstance(handoff, review_items.FiledReviewExchange) and handoff.hides_card
                self.assertEqual(hides_card, current and kept)
                if hides_card:
                    assert isinstance(handoff, review_items.FiledReviewExchange)
                    row = list_records.load(handoff.destination.keeper, f"L{handoff.destination.number}")
                    actual = the_list.confirmed_exchanges(report_key, handoff.destination, row.filed_exchanges)
                    filed = {(entry.answer.text, entry.answer.time) for entry in actual
                             if isinstance(entry.answer, list_exchange.ExchangeAnswer)}
                    for event in report_log:
                        if event.words.startswith("Answer: "):
                            self.assertIn((event.words[8:], event.time), filed)
                    self.assertIn((last_words, report_log[-1].time), filed)
                    hidden += 1
                else:
                    self.assertTrue(projected.unread_answer)
                    visible += 1
        self.assertGreater(hidden, 0)
        self.assertGreater(visible, 0)
        self.assertGreater(unknown_with_copy, 0)
        self.assertGreater(unknown_without_copy, 0)

        # File identical replies from different investigations in one List.
        reply = (ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East."),)
        reports: dict[str, review_items.ReviewItem] = {}
        for number in (2, 4):
            key = self.legacy_report(number, reply, answer="East.",
                                     kind=investigation.InvestigationKind.INVESTIGATION)
            path = investigation.review_record_path(OWNER.id, f"I{number}")
            record = investigation.read_review_record(path)
            item = review_items.investigation_item(record, MEMBERS, path)
            reports[key] = item
            with patch.object(review_items, "read_current", return_value=item):
                answer_sources.file_saved_review(item, MEMBERS)
        rows = the_list.records(KEEPER.id)
        self.assertCountEqual(
            [(exchange.source_key, exchange.answerer, exchange.answer.text, exchange.answer.time)
             for row in rows for exchange in row.filed_exchanges
             if isinstance(exchange.answer, list_exchange.ExchangeAnswer)],
            [(key, OWNER.id, "East.", FIRST_REPLY) for key in reports],
        )
        projected_reports = answer_sources.apply_review_handoffs(list(reports.values()), user_zone(), members=MEMBERS)
        handoffs = {item.key: item.exchange_handoff for item in projected_reports}
        for key in reports:
            (row, exchange), = ((row, exchange) for row in rows for exchange in row.filed_exchanges
                                 if exchange.source_key == key)
            destination = list_destination.ListDestination(KEEPER.id, row.number)
            actual = the_list.confirmed_exchanges(key, destination, row.filed_exchanges)
            self.assertEqual(actual, {exchange}, key)
            handoff = handoffs[key]
            hides_card = isinstance(handoff, review_items.FiledReviewExchange) and handoff.hides_card
            self.assertTrue(hides_card, key)

    def test_shared_verifier_applies_conflicts_to_all_reply_proofs(self) -> None:
        tag = "Q1"
        prompt = ReviewLog(START, "nate", "question: Which side?", tag)
        reply = ReviewLog(FIRST_REPLY, OWNER.id, "Answer: East.", "answer:Q1")
        note = ReviewLog(START + timedelta(minutes=1), OWNER.id, "I checked the map.")
        boundary = replace(note, who="nate", words="Superseded followup: Which side?")
        open_slot = delivery_state.OpenQuestion(tag, "Which side?", delivery_state.NoDelivery())
        answered = delivery_state.AnsweredQuestion(tag, "Which side?", "East.")
        cases = {
            "duplicate tag": ((prompt, note, reply, replace(prompt, words="question: When?")), answered),
            "tagged after supersession": ((prompt, boundary, reply), answered),
            "open slot": ((prompt, note, reply), open_slot),
            "slot has another answer": ((prompt, note, reply), replace(answered, answer="West.")),
            "copied digest": ((prompt, note, reply), answered),
            "copied owner name": ((prompt, note, replace(reply, who=OWNER.name)), answered),
        }
        for name, (log, slot) in cases.items():
            item = self.change_with_log(log, slot)
            previous = ()
            if name.startswith("copied"):
                old = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, item.key, "log:1",
                    list_exchange.Direction.ANSWER_TO_NATE, "Which road?", START, list_exchange.Nate.USER, OWNER.id,
                    list_exchange.ExchangeAnswer("East.", FIRST_REPLY, list_exchange.AnswerRead.UNREAD),
                    binding=list_exchange.ExchangeBinding(list_exchange.QuestionEvent(0),
                        list_exchange.LoggedReply(1, answer_sources.event_digest(reply))))
                previous = (list_exchange.FiledExchange.from_exchange(old),)
            if previous:
                unresolved: list[tuple[str, int]] = []
                result = answer_sources.ExchangeVerifier(item, user_zone(), MEMBERS, previous).resolve(item.key, (), unresolved)
                self.assertFalse(result.exchanges)
                self.assertEqual(unresolved, [(item.key, 2)])
                continue
            for proof in answer_sources.ReplyProof:
                with self.subTest(proof=proof, case=name):
                    verifier = answer_sources.ExchangeVerifier(item, user_zone(), MEMBERS, previous)
                    self.assertIs(verifier.verify(answer_sources.HistoryReply(0, 2), proof),
                                  answer_sources.UnverifiedReply.CONFLICT)
        item = self.change_with_log((prompt, note, reply), answered)
        verifier = answer_sources.ExchangeVerifier(item, user_zone(), MEMBERS)
        result = verifier.verify(answer_sources.HistoryReply(0, 2))
        assert isinstance(result, answer_sources.VerifiedReply)
        self.assertEqual(result.binding, list_exchange.ExchangeBinding(
            list_exchange.QuestionSlot(tag), list_exchange.TaggedReply(reply.feedback_request_id)))
        item = self.change_with_log((replace(prompt, feedback_request_id=""), replace(reply, feedback_request_id="")), answered)
        verifier = answer_sources.ExchangeVerifier(item, user_zone(), MEMBERS)
        self.assertIs(verifier.verify(answer_sources.HistoryReply(0, 1)), answer_sources.UnverifiedReply.MISSING)

    def test_count_reports_bad_links_and_keeps_repeat_keys_without_writes(self) -> None:
        self.picture("000000000001", list_item="L29", list_keeper=KEEPER.id)
        self.picture("000000000002")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        first = answer_sources.read_exchanges(self.review, members=MEMBERS)
        second = answer_sources.read_exchanges(self.review, members=MEMBERS)
        self.assertEqual(first, second)
        self.assertEqual([(exchange.source_key, exchange.exchange_id) for exchange in first.exchanges],
                         [("image/000000000001", "Q1"), ("image/000000000001", "Q2"),
                          ("image/000000000002", "Q1"), ("image/000000000002", "Q2")])
        out = io.StringIO()
        with patch.object(sys, "argv", ["answer_sources", "count"]), redirect_stdout(out):
            self.assertEqual(answer_sources.main(), 0)
        self.assertEqual(out.getvalue().splitlines(), [
            "staff-question: records=0 exchanges=0 unread=0 read=0 linked=0 new-rows=0",
            "sent-question/scoped-reply: records=0 exchanges=0 unread=0 read=0 linked=0 new-rows=0",
            "list: records=0 exchanges=0 unread=0 read=0 linked=0 new-rows=0",
            "picture: records=2 exchanges=4 unread=2 read=2 linked=1 new-rows=1",
            f"  Bad List link: image/000000000001 -> {KEEPER.id}/L29 (item missing)",
        ])
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
