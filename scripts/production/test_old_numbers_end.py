"""Check the numbers that each family uses after its move."""
from __future__ import annotations

import io
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace

from scripts.console_text.test_support import accepting_console_text
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, list_settings, staff, the_list, update_registration as questions
from scripts.production.list_settings import Family, Route
from scripts.review_links import new_item_dialog, review_submissions, test_answer_sources, test_review_submissions
from scripts.review_links.test_answer_sources import ASKER, FILED, KEEPER, MEMBERS, OWNER, START


class OldNumbersEndTests(unittest.TestCase):
    def test_questions(self) -> None:
        for maker, route in (("ask", Route.MOVED), ("page", Route.MOVED), ("refusal", Route.MOVED),
                             ("registration", Route.MOVED), ("registration", Route.SOURCE)):
            with self.subTest(maker=maker, route=route), ExitStack() as cleanup:
                if maker == "page":
                    keeper, record = self.page_question(cleanup)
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
            questions.store_questions(scope, [entry], identities, last=(entry,) if route is Route.SOURCE else ())
        record, = questions.question_records(scope, identities)
        return record

    def page_question(self, cleanup: ExitStack) -> tuple[staff.StaffId, questions.QuestionRecord]:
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
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        self.assertTrue(review_submissions.answer(saved.key, "Use A.", saved.reply_token))
        retry = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        self.assertEqual((saved.id, retry.key), (saved.path.stem, saved.key))
        item = list_records.load_question_item(retry.path)
        assert item.conversation is not None
        self.assertEqual([reply.words for reply in item.conversation.replies().values()], ["Use A."])
        return keeper, questions.read_question_record(retry.path)
