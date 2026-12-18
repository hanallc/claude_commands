"""Check that Review saves each work question and reply on the same List item."""
from __future__ import annotations

import io
import shlex
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts.message.send import RELAY_FAILED
from scripts.production import delivery_state, record_store, staff, the_list
from scripts.review_links import console, review_page, test_review_page
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production import investigation, list_destination, list_exchange, list_records
from scripts.production.issues import Issue
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import change_page, images, image_store, question_record, review_actions, review_items
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OWNER


class WorkQuestionTests(ListPageFixture):
    def check_reply(self, item: list_records.ListItem) -> None:
        saved = list_records.load(MORTY.id, item.id)
        assert saved.conversation is not None
        question, = saved.conversation.messages
        self.assertEqual(question.words, "Which check failed?")
        self.assertEqual(saved.conversation.turn, OWNER.id)
        self.answer_studio_followup(saved, question_id=question.id, words="The window check failed.", minutes_ago=0)
        updated = list_records.load(MORTY.id, item.id)
        assert updated.conversation is not None
        ask, reply = updated.conversation.messages
        self.assertEqual(ask, question)
        self.assertEqual(reply.reply_to, question.id)
        self.assertEqual(reply.words, "The window check failed.")
        self.assertIs(updated.conversation.turn, list_exchange.ConversationTurn.NATE)
        self.assertIn(question.id, list_records.unread_answer_ids(updated))
        if item.state in list_records.MARKABLE_STATES:
            self.assertIn(list_records.ItemMark.NEW_ANSWER, updated.marks)

    def test_change(self) -> None:
        item, page, status = self.linked_change_records()
        before = page.review_list.read_bytes()
        self.save_linked_change_request(item, status, "C1", "question", "Which check failed?")
        self.check_reply(item)
        self.assertEqual(page.review_list.read_bytes(), before)

    def picture_case(self) -> tuple[list_records.ListItem, image_store.ImageRecord, change_page.DeliveryStatus]:
        item = self.add("Check the picture")
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        record: image_store.ImageRecord = {
            "id": "123456abcdef", "owner": OWNER.id, "registered_at": NOW.isoformat(),
            "list_item": item.id, "list_keeper": MORTY.id, "title": item.title,
            "file": "check.png", "subject": "Window", "look_for": ["Check the window."],
        }
        folder = images.images_root(root) / record["id"]
        folder.mkdir(parents=True)
        image_store.write_record(folder, record)
        return item, record, status

    def test_picture(self) -> None:
        item, record, status = self.picture_case()
        root = status.root
        folder = images.images_root(root) / record["id"]
        delivery = images.ask_question(root, record["id"], "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIn("the_list.py answer", delivery.message)
        _ = images.ask_question(root, record["id"], "Which check failed?", status)
        self.check_reply(item)
        self.assertEqual(image_store.read_record(folder), record)

    def test_picture_retry_after_reply(self) -> None:
        item, record, status = self.picture_case()
        _ = images.ask_question(status.root, record["id"], "Which check failed?", status, attempt="first")
        self.check_reply(item)
        retry = images.ask_question(status.root, record["id"], "Which check failed?", status, attempt="first")
        self.assertIsInstance(retry, change_page.NoMessageDelivery)
        self.assertEqual(len(list_records.load(MORTY.id, item.id).questions), 1)

    def test_picture_reserves_legacy_ids(self) -> None:
        item, record, status = self.picture_case()
        identity = record["id"]
        legacy = question_record.Question("Q1", NOW.isoformat(), "Earlier?", question_record.Answer("Yes.", NOW.isoformat()))
        record["questions"] = [question_record.stored(legacy)]
        image_store.write_record(images.images_root(status.root) / identity, record)
        delivery = images.ask_question(status.root, identity, "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIn("--question Q2", delivery.message)
        self.check_reply(item)
        shown = images.image_review(status, record).record
        self.assertEqual(images.answered_question_ids(shown), {"Q1", "Q2"})
        with patch.object(images, "records", return_value=[record]):
            self.assertEqual(images.waiting_images(console.NewsRequest(status.root)), {identity + ":Q2"})

    def test_picture_keeps_both_pending_deliveries(self) -> None:
        _, record, status = self.picture_case()
        identity = record["id"]
        record["questions"] = [question_record.stored(question_record.Question("Q1", NOW.isoformat(), "Earlier?"))]
        image_store.write_record(images.images_root(status.root) / identity, record)
        _ = images.ask_question(status.root, identity, "Which check failed?", status)
        self.assertEqual(set(images.image_review(status, record).open_questions), {"Q1", "Q2"})

    def test_picture_replacement_preserves_linked_questions(self) -> None:
        _, record, status = self.picture_case()
        _ = images.ask_question(status.root, record["id"], "Which check failed?", status)
        with patch.object(images, "records", return_value=[record]):
            self.assertEqual(images.replace_older_copies(status.root, {**record, "id": "abcdef123456"}), ())

    def test_proposal_new_attempt_after_reply(self) -> None:
        item, review, status = self.review_case(review_items.ReviewType.PROPOSAL)

        def ask() -> change_page.MessageDelivery | change_page.NoMessageDelivery:
            return review_actions.decision_action(review, "question", "Which check failed?", status,
                                                  feedback_revision="same")[0]

        _ = ask()
        self.check_reply(item)
        self.assertIsInstance(ask(), change_page.MessageDelivery)
        self.assertEqual(len(list_records.load(MORTY.id, item.id).questions), 2)

    def test_picture_failure_shows_the_delivery_error(self) -> None:
        _, record, status = self.picture_case()
        delivery = images.ask_question(status.root, record["id"], "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", RELAY_FAILED)),
              patch.object(change_page, "alert_delivery_failures")):
            change_page.deliver(delivery, status)
        view = images.image_review(status, record)
        self.assertEqual(view.open_questions.get("Q1"), delivery_state.QuestionSendState.FAILED)
        self.assertTrue(view.visible())

    def test_picture_wait_and_new_reply(self) -> None:
        item, record, status = self.picture_case()
        delivery = images.ask_question(status.root, record["id"], "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with patch.object(change_page, "send_question", side_effect=FakeQuestionTransport().send):
            change_page.deliver(delivery, status)
        self.assertFalse(images.image_review(status, record).visible())
        self.check_reply(item)
        with patch.object(images, "records", return_value=[record]):
            self.assertEqual(images.waiting_images(console.NewsRequest(status.root)), {record["id"] + ":Q1"})

    def review_case(self, kind: review_items.ReviewType) -> tuple[list_records.ListItem, review_items.ReviewItem, change_page.DeliveryStatus]:
        item = self.add("Check the window")
        destination = list_destination.ListDestination(MORTY.id, item.number)
        path = self.root / "record.md"
        source: review_items.ReviewSource
        if kind in review_items.INVESTIGATION_TYPES:
            record = investigation.Investigation("I1", OWNER.id, item.title, investigation.InvestigationState.OPEN,
                NOW.isoformat(), "", "", "", "", kind=investigation.InvestigationKind(kind.value),
                list_destination=destination)
            source = review_items.InvestigationSource(record, path)
        elif kind is review_items.ReviewType.PROPOSAL:
            source = review_items.ProposalSource(Issue(path, {}))
        else:
            source = review_items.EfficiencySource(path, "Check the window")
        review = review_items.ReviewItem(f"{kind.value}/1", "1", kind, OWNER.id, OWNER.id, item.title,
            review_items.ReviewState.OPEN, review_items.ReviewTimes(NOW, NOW), (), ("question",), source,
            moved_report=destination)
        status = change_page.DeliveryStatus(self.root / "reviews")
        return item, review, status

    def check_review(self, kind: review_items.ReviewType) -> None:
        item, review, status = self.review_case(kind)
        source = review.source
        submit = (review_actions.investigation_action if isinstance(source, review_items.InvestigationSource)
                  else review_actions.decision_action)
        delivery, _ = submit(review, "question", "Which check failed?", status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIn("the_list.py answer", delivery.message)
        self.check_reply(item)
        self.assertFalse((self.root / "record.md").exists())

    def test_investigation(self) -> None:
        self.check_review(review_items.ReviewType.INVESTIGATION)

    def test_bug(self) -> None:
        self.check_review(review_items.ReviewType.BUG)

    def test_proposal(self) -> None:
        self.check_review(review_items.ReviewType.PROPOSAL)

    def test_efficiency(self) -> None:
        self.check_review(review_items.ReviewType.EFFICIENCY)

    def test_recovery_preserves_the_replacement_without_another_send(self) -> None:
        item, review, status = self.review_case(review_items.ReviewType.PROPOSAL)
        ids: list[str] = []
        for words in ("First?", "Second?"):
            delivery, _ = review_actions.decision_action(review, "question", words, status)
            assert isinstance(delivery, change_page.MessageDelivery)
            with patch.object(change_page, "send_question", side_effect=SystemExit), self.assertRaises(SystemExit):
                change_page.deliver(delivery, status)
            attempt = change_page.read_question_attempt(status.path(delivery.page, delivery.row))
            ids.append(attempt.message_id)
        saved = list_records.load(MORTY.id, item.id)
        assert saved.conversation is not None
        first, current = saved.conversation.messages
        assert current.intent is not None
        transport = FakeQuestionTransport()
        with patch.object(change_page, "send_question", side_effect=transport.send):
            change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
        self.assertEqual(transport.calls, [])
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(attempt.source.question_id, current.id)
        self.assertIn(first.id, saved.conversation.cancelled)
        self.assertEqual([q.question_id for q in saved.questions], [current.id])
        with patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO()):
            self.assertNotEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id, "--question", first.id,
                                               "--text", "Late."]), 0)

    def test_proposal_retry_after_receipt_failure(self) -> None:
        item, review, status = self.review_case(review_items.ReviewType.PROPOSAL)
        with patch.object(change_page, "publish_question_attempt", side_effect=OSError("receipt")), self.assertRaises(OSError):
            _ = review_actions.decision_action(review, "question", "Which check failed?", status, question_request="first")
        delivery, _ = review_actions.decision_action(review, "question", "Which check failed?", status, question_request="first")
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertIn("--question Q1", delivery.message)

        def answer() -> the_list.SavedMessage:
            result = the_list.save_message(MORTY.id, item.id, sender=OWNER.id,
                action=list_exchange.ConversationAction.REPLY, words="The window check failed.",
                reply_to="Q1", request="reply/Q1")
            assert result is not None
            return result

        write = record_store.NumberedRecords.write

        def lose_receipt(store: record_store.NumberedRecords, identity: str, fields: Mapping[str, str], body: str) -> None:
            write(store, identity, fields, body)
            raise OSError("Lost the reply receipt.")

        with patch.object(record_store.NumberedRecords, "write", lose_receipt), self.assertRaisesRegex(OSError, "receipt"):
            _ = answer()
        repeated = answer()
        self.assertTrue(repeated.repeated)
        assert repeated.item.conversation is not None
        self.assertEqual([message.reply_to for message in repeated.item.conversation.messages], ["", "Q1"])
        retry, result = review_actions.decision_action(review, "question", "Which check failed?", status, question_request="first")
        self.assertEqual(result, "question saved")
        self.assertIsInstance(retry, change_page.NoMessageDelivery)
        self.assertEqual(len(list_records.load(MORTY.id, item.id).questions), 1)


class LinkedReviewTests(unittest.TestCase):
    def test_linked_owner_wait_and_native_followup(self) -> None:
        for kind in (investigation.InvestigationKind.INVESTIGATION, investigation.InvestigationKind.BUG):
            with self.subTest(kind=kind):
                case = test_review_page.ReviewPageTests("runTest")
                case.setUp()
                try:
                    report = case.investigation(kind=kind)
                    key = investigation.investigation_record_key(report)
                    for words in ("First?", "Second?"):
                        delivery, _ = review_page.submit(case.root, case.body(key, "question", words), case.status)
                        assert isinstance(delivery, change_page.MessageDelivery)
                        self.assertIn("the_list.py answer", delivery.message)
                        current = next(row for row in review_items.read(case.root) if row.key == key)
                        self.assertEqual((current.state, current.waiting_why), (review_items.ReviewState.WAITING, words))
                    with self.assertRaises(list_destination.InvestigationError):
                        _ = investigation.answer(report.owner, report.id, "Late.")
                    args = shlex.split(delivery.message.split("the_list.py answer ", 1)[1].splitlines()[0])
                    owner = staff.snapshot().by_id(current.owner)
                    assert owner is not None
                    self.assertIn(owner.id, delivery.recipients)
                    with patch.object(staff, "caller_identity", return_value=owner.current_session):
                        self.assertEqual(the_list.main(["answer", *args[:args.index("--text")], "--text", "Done."]), 0)
                    answered = next(row for row in review_items.read(case.root) if row.key == key)
                    self.assertEqual(answered.state, review_items.ReviewState.OPEN)
                    self.assertNotIn(answered.waiting_why, ("First?", "Second?"))
                    _ = investigation.review_action(report.owner, report.id, "question", "Native?")
                    self.assertEqual(investigation.answer(report.owner, report.id, "Yes.").answer, "Yes.")
                finally:
                    case.doCleanups()

    def test_linked_open_report_refuses_the_previous_native_answer(self) -> None:
        case = test_review_page.ReviewPageTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        report = case.investigation(False)
        path = investigation.folder(report.owner) / (report.id + ".md")
        keeper = fixture_member("producer", name="morty").id
        row = the_list.add(keeper, report.title, owner=report.owner, source="test", changes={})
        _ = the_list.link(keeper, row.id, (investigation.investigation_record_key(report),), source="test")
        destination = list_destination.ListDestination(keeper, row.number)
        saved = investigation.file_on_list(path, lambda _: destination)
        item = review_items.investigation_item(saved, staff.snapshot(), path)
        _ = review_actions.investigation_action(item, "question", "Replacement?", case.status)
        with self.assertRaises(list_destination.InvestigationError):
            _ = investigation.answer(report.owner, report.id, "An answer to the old request.")

    def test_linked_proposal_wait_uses_only_the_current_question(self) -> None:
        case = test_review_page.ReviewPageTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        key, _ = case.decisions()
        keeper = fixture_member("producer", name="morty").id
        item = the_list.add(keeper, "Check the proposal", owner=case.fixture.unit.id, source="test", changes={})
        _ = the_list.link(keeper, item.id, (key,), source="test")
        for words in ("First?", "Second?"):
            _ = review_page.submit(case.root, case.body(key, "question", words), case.status)
        shown = next(row for row in review_items.read(case.root) if row.key == key)
        self.assertEqual((shown.state, shown.waiting_why), (review_items.ReviewState.WAITING, "Second?"))
        self.assertEqual([q.words for q in list_records.load(keeper, item.id).questions], ["Second?"])
