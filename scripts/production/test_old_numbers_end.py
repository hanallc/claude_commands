"""Check the numbers that each family uses after its move."""
from __future__ import annotations

import io
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from scripts.console_text.test_support import accepting_console_text
from scripts.lib import atomic_file, conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, list_settings, staff, the_list, update_registration as questions
from scripts.production.list_settings import Family, Route
from scripts.review_links import new_item_dialog, review_items, review_submissions, test_answer_sources, test_review_submissions
from scripts.review_links.test_answer_sources import ASKER, FILED, KEEPER, MEMBERS, OWNER, START


class ProcessStop(BaseException):
    """Stop a write without the normal recovery for an exception."""


class OldNumbersEndTests(unittest.TestCase):
    def test_questions(self) -> None:
        for maker, route in (("ask", Route.MOVED), ("page", Route.MOVED), ("refusal", Route.MOVED),
                             ("registration", Route.MOVED), ("registration", Route.SOURCE),
                             ("reservation", Route.MOVED), ("receipt", Route.MOVED), ("migration", Route.MOVED)):
            with self.subTest(maker=maker, route=route), ExitStack() as cleanup:
                if maker in ("page", "reservation", "receipt"):
                    keeper, record = self.page_question(cleanup, maker)
                else:
                    fixture = test_answer_sources.AnswerSourceTests()
                    _ = cleanup.callback(fixture.doCleanups)
                    fixture.setUp()
                    cleanup.enter_context(accepting_console_text())
                    keeper = KEEPER.id
                    list_settings.write_routes(list_records.folder(keeper), {Family.QUESTIONS: route})
                    record = self.staff_question(maker, route)
                item, = the_list.records(keeper)
                identity = item.id if route is Route.MOVED else "Q1"
                fields = questions.read_question_metadata(item.id, item.question_registration)
                self.assertEqual((record.item.get("review_id"), fields.fields["review_id"]), (identity, identity))
                self.assertEqual(record.path, list_records.item_store(keeper).path(item.id))
                link = questions.question_link(record)
                self.assertEqual([path.name for path in link.parent.iterdir()], [identity])
                self.assertEqual(link.read_text().strip(), f"{keeper}/{item.id}.md")
                if route is Route.MOVED:
                    root = link.parents[2]
                    self.assertEqual(list((root / "record-ids").glob("question.*")), [])
                    if maker == "ask":
                        target = review_items.read_reply_target(root, f"{OWNER.name}/{identity}", MEMBERS)
                        self.assertEqual(target.key, questions.staff_question_source_key(record))

    def staff_question(self, maker: str, route: Route) -> questions.QuestionRecord:
        scope = questions.ProducerQuestions(OWNER)
        identities = questions.QuestionStaff.for_record(MEMBERS)
        if maker == "refusal":
            draft = questions.RefusalQuestion(
                "fixture-refusal", "Archive the draft", "mv draft archive", "The command needs approval.",
                "Keep the draft.", (questions.RefusalAnswer("Archive it", "Move the draft to the archive."),
                                    questions.RefusalAnswer("Keep it here", "Keep the draft here.")),
                "Where should the draft go?")
            return questions.file_refusal_question(ASKER, START, draft)
        if maker == "ask":
            parts = questions.QuestionParts(ask="Which plan?", context="", items=[], recommend="", choices=[])
            with redirect_stdout(io.StringIO()) as output:
                questions.ask(scope, "Choose a plan", parts, "", questions.Ranking(), identities=identities)
            self.assertIn("L1", output.getvalue().splitlines())
        else:
            entry = questions.OutstandingItem(since=FILED, text="Choose a plan", question="Which plan?", asked_by=OWNER.id)
            if maker == "migration":
                def stop_list_write() -> None:
                    raise ProcessStop()

                with self.assertRaises(ProcessStop):
                    questions.store_questions(scope, [entry.copy()], identities, write_list=stop_list_write)
                saved, = the_list.records(KEEPER.id)
                self.assertEqual(saved.title, entry["text"])
            questions.store_questions(scope, [entry], identities, last=(entry,) if route is Route.SOURCE else ())
        record, = questions.question_records(scope, identities)
        return record

    def page_question(self, cleanup: ExitStack, maker: str) -> tuple[staff.StaffId, questions.QuestionRecord]:
        fixture = test_review_submissions.ReviewSubmissionTests()
        _ = cleanup.callback(fixture.doCleanups)
        fixture.setUp()
        keeper = test_review_submissions.PRODUCER
        _ = staff.record_path().write_text(staff.StaffSnapshot((fixture.members.rows[1],)).encode())
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper}\n")
        _ = write_config_fixture(conf.path("the_list"))
        _ = write_config_fixture(conf.path("statusline"))
        _ = conf.path("producer_map").write_text("")
        list_settings.write_routes(list_records.folder(keeper), {Family.QUESTIONS: Route.MOVED})
        request = replace(test_review_submissions.request(new_item_dialog.SubmissionKind.QUESTION, recipient=keeper),
                          request_id="r6-" + uuid4().hex, page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)

        def send() -> review_submissions.SavedSubmission:
            return review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())

        if maker == "reservation":
            with patch.object(the_list, "save_item", side_effect=ProcessStop()), self.assertRaises(ProcessStop):
                _ = send()
            key = f"submission/question/{request.request_id}-question-{keeper}"
            reserved = the_list.exchange_reservation(key)
            assert isinstance(reserved, the_list.ExchangeDestination)
            saved = send()
            store = list_records.item_store(reserved.destination.keeper)
            self.assertEqual(saved.path, store.path(f"L{reserved.destination.number}"))
        elif maker == "receipt":
            failed: list[Path] = []

            def write_until_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
                if path.suffix == ".saved" and not failed:
                    failed.append(path)
                    raise OSError("The receipt write failed.")
                atomic_file.write_text_atomic(path, text, new_file_mode=new_file_mode)

            with patch.object(the_list, "write_text_atomic", write_until_receipt):
                saved = send()
            self.assertEqual(len(failed), 1)
        else:
            saved = send()
        self.assertTrue(review_submissions.answer(saved.key, "Use A.", saved.reply_token))
        retry = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        self.assertEqual((saved.id, retry.key), (saved.path.stem, saved.key))
        item = list_records.load_question_item(retry.path)
        assert item.conversation is not None
        self.assertEqual([reply.words for reply in item.conversation.replies().values()], ["Use A."])
        return keeper, questions.read_question_record(retry.path)
