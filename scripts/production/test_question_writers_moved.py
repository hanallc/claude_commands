"""Check question writes after the List takes ownership of old questions."""
from __future__ import annotations

import base64
import unittest
from collections.abc import Callable
from dataclasses import replace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.console_text.test_support import accepting_console_text
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_send
from scripts.production import list_exchange, list_records, list_settings, record_store, staff, the_list
from scripts.production import update_registration as questions
from scripts.production.list_destination import ListDestination
from scripts.production.question_test_support import legacy_question_store
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, move_question_history, question_record, test_answer_sources
from scripts.review_links import change_browser, change_page, reply_proofs, review_actions, review_items, review_page
from scripts.review_links import test_change_page, test_review_submissions, review_submissions, new_item_dialog
from scripts.review_links.test_answer_sources import ASKER, FILED, KEEPER, MEMBERS, OWNER


class MovedQuestionTests(unittest.TestCase):
    def test_history_move_leaves_found_answer_for_recovery(self) -> None:
        from scripts.production.test_list_questions import WORK

        fixture = test_answer_sources.AnswerSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        key = fixture.native("question-runner", {"since": FILED, "text": "Choose a runner",
                                                "question": "Which runner?"}, status="closed")
        record = questions.read_question_record(record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[1])
        folder = list_records.folder(KEEPER.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        item = the_list.add(KEEPER.id, "Deliver the page", owner=OWNER.id, source="nate", changes={})
        parent = KEEPER.id, item.id
        question = the_list.found_work(*parent, OWNER, WORK, request="ask")
        claim = folder / f".found-work-{item.id}-{question.question_id}"
        choice = list_records.FoundWorkAnswer.START
        with (patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Interrupted write")),
              self.assertRaisesRegex(OSError, "Interrupted write")):
            _ = the_list.answer_question(*parent, question.question_id, choice, "Use Studio.", "answer")
        original = claim.read_bytes()
        moved = answer_sources.moved_question(record, list_records.load(*parent),
                                              ListDestination(KEEPER.id, item.number), MEMBERS, was_open=False)
        the_list.save_moved_history(*parent, moved)
        self.assertTrue(claim.is_file(), "The history move consumed the Found work claim.")
        self.assertEqual(claim.read_bytes(), original)
        saved, = the_list.records(KEEPER.id, include_closed=True)
        self.assertEqual(saved.id, item.id)
        self.assertEqual(saved.agent_questions, (question,))
        history, = saved.filed_exchanges
        self.assertEqual((history.source_key, history.question), (key, "Which runner?"))

        the_list.recover_found_answers()
        self.assertFalse(claim.exists())
        the_list.recover_found_answers()
        child, = [row for row in the_list.records(KEEPER.id, include_closed=True) if row.id != item.id]
        recovered = list_records.load(*parent)
        answer = recovered.agent_questions[0].status
        assert isinstance(answer, list_records.AgentQuestionAnswer)
        self.assertEqual((answer.answer, answer.words, answer.number), (choice, "Use Studio.", child.number))
        self.assertEqual(recovered.filed_exchanges, saved.filed_exchanges)

    def test_first_registration_preserves_the_item(self) -> None:
        fixture = test_answer_sources.AnswerSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        key = fixture.native("question-plan", {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                                               "review_id": "Q1"}, asker=OWNER.id)
        path = record_store.default_question_folder(OWNER.id) / key.rsplit("/", 1)[1]
        original = path.read_bytes()
        record = questions.read_question_record(path)
        answer_sources.file_saved_question(record, MEMBERS, required=True)
        before, = the_list.records(KEEPER.id)
        self.assertFalse(before.question_registration)
        store = list_records.item_store(KEEPER.id)
        fields, body = store.read(before.id)
        # Older records can use different JSON spacing and end the log with a newline.
        fields["marks"] = "[ " + fields["marks"][1:]
        body += "\n"
        store.write(before.id, fields, body)
        moved = answer_sources.moved_question(record, before, ListDestination(KEEPER.id, before.number),
                                              MEMBERS, was_open=True)
        assert moved.registration is not None
        with (patch.object(session_send, "send_argv") as send,
              patch.object(the_list, "notify_producer_assignment") as notify):
            the_list.save_moved_history(KEEPER.id, before.id, moved)
            send.assert_not_called()
            notify.assert_not_called()
        saved_fields, saved_body = store.read(before.id)
        for name in ("filed_exchanges", "conversation", "question_registration"):
            _ = fields.pop(name, None)
            _ = saved_fields.pop(name, None)
        self.assertEqual(saved_fields, fields)
        self.assertEqual(saved_body, body)
        after = list_records.load(KEEPER.id, before.id)
        self.assertEqual(after, replace(before, question_registration=questions.question_metadata(record),
                                        conversation=moved.registration.conversation))
        list_settings.write_routes(list_records.folder(KEEPER.id), {Family.QUESTIONS: Route.MOVED})
        current = questions.numbered_question(OWNER.id, "Q1")
        assert current is not None
        self.assertEqual(current.path, list_records.item_store(KEEPER.id).path(before.id))
        request = reply_proofs.StaffQuestionRequestKey("choose-plan")
        identity = reply_proofs.StaffQuestionIdentity(OWNER.id, "Q1")
        with reply_proofs.publishing(identity, reply_proofs.NoteProof(request=request)):
            pass
        self.assertEqual(questions.keyed_question(questions.ProducerQuestions(OWNER),
                         questions.QuestionStaff.for_record(MEMBERS), request), current)
        with self.subTest(writer="record_review_log"):
            questions.record_review_log(current, "Checked the plan.")
            saved = questions.read_question_record(current.path)
            self.assertIn("Checked the plan.", saved.item.get("review_log", ""))
        with self.subTest(writer="Row.save"):
            row = move_question_history.Row(KEEPER.id, list_records.load(KEEPER.id, before.id))
            row.records[key] = "Which plan?"
            self.assertTrue(row.save())
            self.assertIn("Which plan?", list_records.load(KEEPER.id, before.id).question_history)
        scope = questions.ProducerQuestions(OWNER)
        identities = questions.QuestionStaff.for_record(MEMBERS)
        parts = questions.QuestionParts(ask="Which date?", context="", items=[], recommend="", choices=[])
        outgoing = questions.KeyedStaffQuestion(reply_proofs.StaffQuestionRequestKey("choose-date"))
        with accepting_console_text():
            new = questions.ask(scope, "Choose a date", parts, "", questions.Ranking(),
                                identities=identities, outgoing=outgoing)
        questions.withdraw(scope, questions.ByQuestionKey(f"question/{OWNER.id}/{new.path.stem}"), identities=identities)
        self.assertEqual(questions.read_question_record(new.path).status, "closed")
        with self.subTest(writer="list_question_action"):
            outgoing = questions.KeyedStaffQuestion(reply_proofs.StaffQuestionRequestKey("choose-color"))
            with accepting_console_text():
                asked = questions.ask(scope, "Choose a color", {**parts, "ask": "Which color?"}, "",
                                      questions.Ranking(), identities=identities, outgoing=outgoing)
            open_question = questions.read_question_record(asked.path)
            self.assertIsNotNone(review_actions.list_question_action(
                open_question, "answer", "Use blue.", change_page.DeliveryStatus(fixture.review), OWNER.id,
                request="choose-color", verify_revision=lambda: None))
            # The answer closes the question and leaves the filed copy open.
            copy, = the_list.question_item_exchanges(list_records.load(KEEPER.id, asked.path.stem))
            self.assertIs(copy.answer, list_exchange.QuestionWithoutAnswer.OPEN)
            question = review_items.question_item(questions.read_question_record(asked.path), MEMBERS)
            card, = answer_sources.apply_review_handoffs([question], ZoneInfo("UTC"), members=MEMBERS)
            self.assertIs(card.state, review_items.ReviewState.DONE)
            self.assertEqual(review_page.filter_index([card], MEMBERS), [])
        old = questions.numbered_question(OWNER.id, "Q1")
        assert old is not None
        self.assertEqual((old.path, old.status), (current.path, "open"))
        self.assertEqual(path.read_bytes(), original)

    def test_old_question_writers_find_no_open_question(self) -> None:
        fixture = test_answer_sources.AnswerSourceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        name = f"question-{ASKER.id}-refusal-plan"
        key = fixture.native(name, {"since": FILED, "text": "Choose a plan", "question": "Which plan?",
                                    "review_id": "Q2", "permission_refusals": ["plan"],
                                    "followup": {"text": "How long?", "sent": FILED}})
        path = record_store.default_question_folder(OWNER.id) / f"{name}.md"
        original = path.read_bytes()
        record = questions.read_question_record(path)
        scope = questions.ProducerQuestions(OWNER)
        identities = questions.QuestionStaff.for_record(MEMBERS)
        waiting = change_browser.WaitingQuestion(key, OWNER.name, record, OWNER, OWNER.id, OWNER.name)
        withdrawal = questions.ListQuestionWithdrawal(ListDestination(KEEPER.id, 1), OWNER.id, "studio",
            "Close the plan.", test_answer_sources.START, questions.WithdrawalListState.NEW)
        page = change_page.ReviewPage(path, path.parent, (name,), "")
        status = change_page.DeliveryStatus(fixture.review)
        list_settings.write_routes(list_records.folder(KEEPER.id), {Family.QUESTIONS: Route.MOVED})

        def end_refusal() -> None:
            with questions.save_studio_refusal_end(record, test_answer_sources.START, "studio"):
                self.fail("The old refusal was open.")

        writers: dict[str, Callable[[], object]] = {
            "save_studio_refusal_end": end_refusal,
            "_write_selected_item": lambda: questions.write_selected_item(
                record, scope, "withdraw", lambda item, now: None, close=True),
            "save_list_question_withdrawal": lambda: questions.save_list_question_withdrawal(record, withdrawal),
            "review_sent_question": lambda: questions.review_sent_question(record, scope, "answer", "Use A."),
            "prepare_reply_record": lambda: questions.prepare_reply_record(record, "One day.", OWNER.name,
                                                                            identities=identities)(),
            "answer_native_question": lambda: change_page.answer_native_question(
                record, page, name, key, "ask", "One day.", OWNER.name, status, MEMBERS),
        }
        for writer, write in writers.items():
            with self.subTest(writer=writer):
                with self.assertRaisesRegex(questions.RegistrationFailure, "no longer open"):
                    _ = write()
                self.assertEqual(path.read_bytes(), original)
        with self.subTest(writer="set_waiting_why"):
            with self.assertRaisesRegex(questions.RegistrationFailure, "not Waiting"):
                questions.set_waiting_why(record, "Check the plan.")
        with self.subTest(writer="save_question_record"):
            with self.assertRaisesRegex(review_items.ReviewRecordChanged, "no longer open"):
                change_browser.save_question_record(scope, waiting, "answer", "Use A.",
                    change_browser.ExactQuestionSave(lambda: None), before_write=lambda: None)
        with self.subTest(writer="close_refusal_questions"):
            self.assertIs(questions.close_refusal_questions(ASKER, test_answer_sources.START),
                          questions.RefusalQuestionClose.ALREADY_CLOSED)
        with self.subTest(writer="store_questions"):
            questions.store_questions(scope, [], identities)
            self.assertEqual(questions.native_question_records(scope, identities)[0].status, "closed")
        with self.subTest(writer="move_reply_proof"):
            run = reply_proofs.ProofMoveRun(dry_run=False, configured_vaults=lambda: ())
            self.assertEqual(questions.move_reply_proof(path, run=run), 0)
            legacy = fixture.native("question-proof", {"since": FILED, "text": "Choose a check",
                                    "question": "Which check?", "review_id": "Q3"})
            note = path.parent / legacy.rsplit("/", 1)[1]
            _ = note.write_text(note.read_text().replace('registration: {', 'registration: {"request_key":"check", ', 1))
            before = note.read_bytes()
            removal = reply_proofs.prepare_note_removal(note.read_text(), reply_proofs.ProofNoteLayout.QUESTION)
            self.assertEqual(removal.proof.request, "check")
            self.assertEqual(questions.move_reply_proof(note, run=run), 0)
            self.assertEqual(run.summary().notes, 0)
            self.assertEqual(note.read_bytes(), before)
        self.assertEqual(path.read_bytes(), original)

    def test_review_writers_leave_the_old_file_closed(self) -> None:
        fixture = test_change_page.ChangePageTests()
        self.addCleanup(fixture.doCleanups)
        fixture.set_up_review(changes=1)
        _ = write_config_fixture(conf.path("production"))
        key = fixture.file_user_question()
        members = staff.snapshot()
        item, = review_items.read(fixture.root, members=members, reply_target=key)
        assert isinstance(item.source, review_items.QuestionSource)
        record = item.source.record
        answer_sources.file_saved_question(record, members, required=True)
        filed = review_items.read_current(fixture.root, item, members)
        target = review_actions.studio_question_target(filed)
        route = change_browser.question_route(record, members)
        status = change_page.DeliveryStatus(fixture.root)
        page = change_page.ReviewPage(fixture.review_list, fixture.production, ("C1",), "test-form")
        ask = status.ask(page, "C1", "Which plan?")
        assert isinstance(ask, change_page.QuestionDelivery)
        original = record.path.read_bytes()
        list_settings.write_routes(list_records.folder(target.keeper), {Family.QUESTIONS: Route.MOVED})
        with self.subTest(writer="studio_question_action"):
            with self.assertRaisesRegex(review_items.ReviewRecordChanged, "no longer open"):
                _ = review_actions.studio_question_action(filed, record, "answer", "Use A.", status, route,
                                                          target, verify_revision=lambda: None)
        with self.subTest(writer="DeliveryStatus.save_question_answer"):
            _ = status.save_question_answer(page, "C1", ask.question_id, "Use B.")
            self.assertEqual(status.slots(page, "C1").question,
                             change_page.AnsweredQuestion(ask.question_id, ask.text, "Use B."))
        with self.subTest(writer="close_questions"):
            questions.close_questions(fixture.production, questions.QuestionStaff.for_record(members))
            self.assertEqual(questions.read_question_record(record.path).status, "closed")
        self.assertEqual(record.path.read_bytes(), original)

    def test_submission_writers_save_to_the_list(self) -> None:
        fixture = test_review_submissions.ReviewSubmissionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_review_submissions.PRODUCER
        _ = staff.record_path().write_text(staff.StaffSnapshot((fixture.members.rows[1],)).encode())
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper}\n")
        _ = write_config_fixture(conf.path("the_list"))
        _ = write_config_fixture(conf.path("statusline"))
        _ = conf.path("producer_map").write_text("")
        request = replace(test_review_submissions.request(new_item_dialog.SubmissionKind.QUESTION, recipient=keeper),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        with legacy_question_store():
            saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        old = saved.path
        status = change_page.DeliveryStatus(fixture.root / "review")
        pending, = review_submissions.pending_initial_deliveries(status.root)
        self.assertEqual(pending.address, saved.address)
        original = old.read_bytes()
        record = questions.read_question_record(old)
        review_actions.ensure_submission_list_item(saved.address)
        before, = the_list.records(keeper)
        self.assertEqual(before.native_question, list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, f"submission/question/{saved.request_id}"))
        destination = ListDestination(keeper, before.number)
        moved = answer_sources.moved_question(record, before, destination, fixture.members, was_open=True)
        self.assertIsNotNone(moved.registration)
        the_list.save_moved_history(keeper, before.id, moved)
        list_settings.write_routes(list_records.folder(keeper), {Family.QUESTIONS: Route.MOVED})
        current = questions.numbered_question(saved.owner, saved.id, request_id=saved.request_id)
        assert current is not None
        self.assertEqual(current.path, list_records.item_store(keeper).path(before.id))
        self.assertEqual(old.read_bytes(), original)
        scoped = new_item_dialog.read_submission_key(saved.key)
        with review_submissions.scoped_submission(scoped) as located:
            saved = located.saved()
        page = change_page.ReviewPage(saved.path, saved.path.parent, (saved.request_id,), "")
        with self.subTest(writer="_ensure_studio_question_filing"):
            review_actions.ensure_submission_list_item(saved.address)
            item, = the_list.records(keeper)
            self.assertEqual(saved.path, list_records.item_store(keeper).path(item.id))
            self.assertEqual(the_list.review_reservation(review_submissions.list_filing_reservation(saved)),
                             ListDestination(keeper, item.number))
            self.assertEqual(old.read_bytes(), original)
        with self.subTest(writer="recover_submission_deliveries"):
            self.assertEqual(list(review_submissions.pending_initial_deliveries(status.root)), [pending])
            sent: list[staff.StaffId] = []

            def accept(recipient: staff.StaffId, sender: str, message: str, *, key: str) -> change_page.DeliveryConfirmed:
                self.assertIsInstance(status.slots(page, saved.request_id).verdict, change_page.DeliveryIntent)
                self.assertTrue(sender and key)
                self.assertIn(f"List item {destination.number}", message)
                sent.append(recipient)
                return change_page.DeliveryConfirmed()

            with patch.object(change_page, "send_to_staff", new=accept):
                review_actions.recover_submission_deliveries(status, "/console/review.html")
                review_actions.recover_submission_deliveries(change_page.DeliveryStatus(status.root), "/console/review.html")
            self.assertEqual(sent, [saved.owner])
            self.assertEqual(list(review_submissions.pending_initial_deliveries(status.root)), [])
            self.assertEqual(old.read_bytes(), original)
        with self.subTest(writer="_write_registration"):
            record = questions.read_question_record(saved.path)
            details = replace(saved.details, notice=new_item_dialog.SubmissionNotice(saved.kind, from_command=True))
            _ = questions.write_review_submission(record, new_item_dialog.stored_submission(details))
            registered = questions.read_question_record(saved.path)
            self.assertEqual(questions.review_submission(registered).notice, details.notice)
            self.assertEqual(old.read_bytes(), original)
        with self.subTest(writer="attach_submission_screenshot"):
            result = review_submissions.attach_submission_screenshot(scoped, base64.b64decode(test_review_submissions.PNG))
            self.assertIs(result, review_submissions.ScreenshotAttachment.ATTACHED)
            current = questions.read_question_record(saved.path)
            self.assertIn(review_submissions.PAGE_SCREENSHOT, questions.review_submission(current).images)
            self.assertEqual(old.read_bytes(), original)
        with self.subTest(writer="DeliveryStatus.save_question_answer", source="moved"):
            # A scoped question has no open Change slot. Its reply belongs to the item.
            with self.assertRaises(question_record.AnswerRefused):
                _ = status.save_question_answer(page, saved.request_id, current.pending_id, "Use A.")
            self.assertEqual(old.read_bytes(), original)
        with self.subTest(writer="answer_native_question"):
            unanswered = saved.path.read_bytes()
            item = list_records.load(keeper, f"L{destination.number}")
            native, = the_list.native_questions(item)
            the_list.answer_native_question(keeper, item, native, "Use A.", fixture.members.rows[1], fixture.members)
            # This command leaves the filed copy open.
            copy, = the_list.question_item_exchanges(list_records.load(keeper, item.id))
            self.assertIs(copy.answer, list_exchange.QuestionWithoutAnswer.OPEN)
            question = review_items.question_item(questions.read_question_record(saved.path), fixture.members)
            self.assertIs(question.type, review_items.ReviewType.RESPONSE)
            card, = answer_sources.apply_review_handoffs([question], ZoneInfo("UTC"), members=fixture.members)
            self.assertFalse(review_page.listed_in_review(card))
            _ = saved.path.write_bytes(unanswered)
        with self.subTest(writer="prepare_submission_reply"):
            self.assertTrue(review_submissions.answer(saved.key, "Use A.", saved.reply_token))
            conversation = list_records.load_question_item(saved.path).conversation
            assert conversation is not None
            self.assertEqual(conversation.messages[-1].words, "Use A.")
        self.assertEqual(old.read_bytes(), original)
