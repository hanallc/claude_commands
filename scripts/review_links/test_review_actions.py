"""The user's question supplies the Waiting reason for each Review type."""
from __future__ import annotations

import base64
import json
import unittest
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr
from io import StringIO
from dataclasses import replace
from pathlib import Path
from shlex import split
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from scripts.production.question_test_support import legacy_question_store
from scripts.production import family_move, list_destination
from scripts.production import list_records, list_settings
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib import file_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.list_stop import admission
from scripts.agents.remote import local_machine
from scripts.production import change_review, change_routing, investigation, record_store, staff, the_list, update_registration
from scripts.production.staff_test_support import fixture_member
from scripts.production import test_waiting_why as fixtures
from scripts.review_links import answer_sources, moved_saves, reply_proofs, save_receipts
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, ReviewPageFixture
from scripts.review_links.test_review_submissions import PNG
from scripts.review_links import change_browser, change_page, list_page, new_item_dialog, review_actions, review_items, review_page, review_submissions
from scripts.review_links.old_reply_test_support import old_proof, put_old_proof_in_note, save_old_proof


class MovedSubmissionTests(ReviewLinksServerFixture):
    def test_feedback_supersedes_wait_only_after_close(self) -> None:
        from scripts.production.production_doc import read_production
        from scripts.production.test_list_questions import WORK
        from scripts.review_links import review_events

        case = self.review_fixture()
        keeper = staff.list_keeper_id()
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        owner = case.ready_submission_recipient()
        members = staff.snapshot()
        scope = read_production(owner, members)
        sent = review_submissions.submit(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id))
        record = update_registration.read_question_record(sent.path)
        item = review_items.question_item(record, members)
        self.assertEqual(item.state, review_items.ReviewState.WAITING)
        pending = record.item.get("followup")
        assert pending is not None
        parent = sent.path.stem
        question = the_list.found_work(keeper, parent, owner, WORK, request="found")
        with (patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Interrupted write")),
              self.assertRaisesRegex(OSError, "Interrupted write")):
            _ = the_list.answer_question(keeper, parent, question.question_id, list_records.FoundWorkAnswer.START,
                                         "Use Studio.", "start")

        def feedback() -> None:
            _ = review_actions.sent_question_action(item, record, scope, "feedback", "Keep it.", case.status)

        event = review_actions.superseded_words("feedback")
        before = review_events.decode(record.item.get("review_log", ""))
        scope.log.touch(exist_ok=True)
        for retry in (False, True):
            with self.subTest(retry=retry):
                if retry:
                    the_list.recover_found_answers()
                    feedback()
                else:
                    with self.assertRaisesRegex(list_records.ListError, "Retry the change"):
                        feedback()
                current = update_registration.read_question_record(sent.path)
                log = review_events.decode(current.item.get("review_log", ""))
                if retry:
                    self.assertEqual(current.status, "closed")
                    self.assertEqual([entry.words for entry in log[len(before):]],
                                     [event, "Superseded followup: " + pending["text"],
                                      "feedback sent: Keep it."])
                else:
                    self.assertEqual(current.status, "open")
                    self.assertEqual(current.item.get("followup"), pending)
                    self.assertEqual(log, before)
                self.assertEqual(scope.log.read_text().count(event), int(retry))

    def test_first_message_retries_a_failed_claim_or_startup_scan(self) -> None:
        case = self.review_fixture()
        recipient = fixture_member("producer", name="first-recipient")
        for fault in ("claim", "scan", "dispatch", "thread", "admission"):
            with (self.subTest(fault=fault), patch.object(self.server, "delivery_status", case.status),
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
                request = case.submission_request(new_item_dialog.SubmissionKind.BUG, recipient.id)
                saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
                if fault == "thread":
                    delivery = review_actions.prepare_submission_delivery(saved, request.words, case.status)
                    assert isinstance(delivery, change_page.MessageDelivery)
                    with patch("threading.Thread.start", side_effect=RuntimeError("Thread limit.")):
                        _ = self.server.start_new_item_delivery(
                            lambda: change_page.deliver(delivery, case.status), claim=delivery)
                    case.status.release_owned_claims((delivery.attempt,))
                elif fault == "admission":
                    delivery = review_actions.prepare_submission_delivery(saved, request.words, case.status)
                    assert isinstance(delivery, change_page.MessageDelivery)

                    def fail_read() -> None:
                        # The server releases this lock after it transfers the claim to the thread.
                        with case.status.locked():
                            raise OSError("Admission read failed.")

                    with patch.object(admission, "state_root", return_value=case.root), patch.object(
                            admission, "read", side_effect=fail_read):
                        admission.prepare()
                        thread = self.server.start_new_item_delivery(
                            lambda: change_page.deliver(delivery, case.status), claim=delivery)
                        assert thread is not None
                        thread.join(TEST_HANG_GUARD_SECS)
                        self.assertFalse(thread.is_alive())
                elif fault == "dispatch":
                    with patch.object(case.status, "save_dispatch_start", side_effect=OSError("Write failed.")):
                        review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
                elif fault == "scan":
                    with patch.object(review_submissions, "pending_initial_deliveries", side_effect=OSError("Scan failed.")):
                        review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
                else:
                    with patch.object(case.status, "write_slots", side_effect=OSError("Claim failed.")), self.assertRaises(OSError):
                        _ = review_actions.prepare_submission_delivery(saved, request.words, case.status)
                sent.assert_not_called()
                pending = list(review_submissions.pending_initial_deliveries(case.root))
                if fault in ("claim", "scan"):
                    self.assertTrue(pending)
                else:
                    self.assertEqual(pending, [])
                self.server.retry_review_words()
                sent.assert_called_once()
                self.server.retry_review_words()
                sent.assert_called_once()
                self.assertIn(request.words, cast(str, sent.call_args.args[2]))
                self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_damaged_claim_does_not_block_another_first_message(self) -> None:
        case = self.review_fixture()
        recipient = fixture_member("producer", name="claim-recipient")
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, recipient.id)
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        delivery = review_actions.prepare_submission_delivery(saved, request.words, case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        case.status.release_owned_claims((delivery.attempt,))
        path = case.status.path(delivery.page, delivery.row)
        fields = cast(dict[str, object], json.loads(path.read_text()))
        message = cast(dict[str, object], fields["review_message"])
        message["row"] = None
        _ = path.write_text(json.dumps(fields))

        other = replace(case.submission_request(new_item_dialog.SubmissionKind.BUG, recipient.id),
                        words="Check the second report.")
        pending = review_submissions.submit(other, initial_delivery=review_submissions.InitialDelivery())
        case.status.keep_first_message(review_submissions.initial_marker(pending.address))
        with (patch.object(self.server, "delivery_status", case.status), redirect_stderr(StringIO()) as errors,
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent):
            self.server.retry_review_words()
            self.assertIn(path.name, errors.getvalue())
            sent.assert_called_once()
            self.assertIn(other.words, cast(str, sent.call_args.args[2]))
            self.server.retry_review_words()
            sent.assert_called_once()

    def test_bad_delivery_file_reports_once_and_sends_after_repair(self) -> None:
        case = self.review_fixture()
        request = case.submission_request(new_item_dialog.SubmissionKind.BUG, case.ready_submission_recipient().id)
        delivery = review_actions.prepare_submission_delivery(review_submissions.submit(request), request.words, case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        path = case.status.path(delivery.page, delivery.row)
        original = path.read_bytes()
        _ = path.write_bytes(b"{")
        errors = StringIO()
        with (patch.object(self.server, "delivery_status", change_page.DeliveryStatus(case.root)),
              patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent,
              redirect_stderr(errors)):
            self.server.restore_action_words()
            self.server.retry_action_words()
            self.server.retry_action_words()
            self.assertEqual(errors.getvalue().count("review-links recovery " + path.name + ":"), 1, errors.getvalue())
            self.assertEqual(path.read_bytes(), b"{")
            sent.assert_not_called()
            _ = path.write_bytes(original)
            self.server.retry_action_words()
            self.server.retry_action_words()
            sent.assert_called_once()
            self.assertIn(request.words, cast(str, sent.call_args.args[2]))

    def test_question_keeps_the_complete_form(self) -> None:
        case, key, row = self.filed_studio_team_question()
        message = f"nate: Answer\n{review_page.card_url(key)}\n{'a' * 20_000}"
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            url = moved_saves.file_question(case.status, key, uuid4().hex, message)
            sent.assert_called_once()
        question, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        self.assertIn(question.id, url)
        self.assertEqual(question.item_type, list_records.ItemType.QUESTION)
        assert question.conversation is not None
        self.assertEqual(question.conversation.messages[0].words, message)

    def test_replay_and_one_failed_question_keep_first_messages(self) -> None:
        case, _, row = self.filed_studio_team_question()
        for words in ("Check the width.", "Check the height."):
            request = case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper)
            _ = self.staged_legacy_question(replace(request, words=words, page="studio",
                                                    page_recipient=new_item_dialog.PageRecipient.SELECTED))
        first, second = tuple(review_submissions.pending_initial_deliveries(case.root))
        list_settings.write_routes(list_records.folder(row.keeper), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        save = moved_saves.save_stored_message

        def interrupt(root: Path, key: str, request: str, button: str, words: str) -> str:
            if request == first.address.request_id:
                raise OSError("The item is busy.")
            return save(root, key, request, button, words)

        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            review_actions.recover_submission_deliveries(case.status, review_page.PAGE_PATH)
            errors = StringIO()
            with patch.object(moved_saves, "save_stored_message", interrupt), redirect_stderr(errors):
                review_submissions.recover_stored_question_messages(case.root, stopping=lambda: False)
            self.assertIn(first.address.request_id, errors.getvalue())
            self.assertIn("The item is busy.", errors.getvalue())
            self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [first], errors.getvalue())
            sent.assert_called_once()
            review_submissions.recover_stored_question_messages(case.root, stopping=lambda: False)
            self.assertEqual(sent.call_count, 2)
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])
        self.assertNotEqual(first.address, second.address)

    def moved_investigation(self) -> tuple[ReviewPageFixture, list_page.ListRecord, staff.StaffId,
                                           review_submissions.SavedSubmission]:
        """File an investigation with an assignee, then move the investigations to the List."""
        case, _, row = self.filed_studio_team_question()
        assignee = fixture_member("producer", name="study-assignee").id
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, row.keeper),
                          page="review", page_recipient=new_item_dialog.PageRecipient.PRODUCER,
                          assignment=new_item_dialog.ChosenAssignee(assignee))
        saved = review_submissions.submit(request, initial_delivery=review_submissions.InitialDelivery())
        key = review_items.submission_review_key(saved)
        _ = the_list.link(row.keeper, row.item.id, (key,), source="nate")
        family = list_settings.Family.INVESTIGATIONS
        planned = family_move.PlannedRecord(key=key, path=str(saved.path), digest="", item=row.item.id,
                                            open=True, group="history")
        plan = family_move.Plan(family, row.keeper, (planned,))
        original = saved.path.read_bytes()
        family_move.write_plan(plan)
        family_move.missing_words(plan)[row.item.id].save()
        list_settings.write_routes(list_records.folder(row.keeper), {family: list_settings.Route.MOVED})
        self.assertEqual(saved.path.read_bytes(), original)
        with review_submissions.submission_for_delivery(saved.address) as located:
            assert isinstance(located, review_submissions.LocatedSubmission)
            self.assertTrue(located.saved().awaiting_reply)
        return case, row, assignee, saved

    def test_moved_investigation_retries_only_the_missing_first_message(self) -> None:
        case, row, assignee, saved = self.moved_investigation()
        original = saved.path.read_bytes()
        body = json.dumps({"request_id": saved.request_id}).encode()

        def receipt() -> save_receipts.Receipt:
            return save_receipts.check(new_item_dialog.NEW_ITEM_PATH, {}, body, saved.request_id)

        def save_only(root: Path, source: str, identity: str, button: str, words: str) -> str:
            return moved_saves.save_message(change_page.DeliveryStatus(root), source, identity, button, words,
                                            deliver=lambda _: None)

        with patch.object(moved_saves, "save_stored_message", save_only):
            review_submissions.recover_stored_question_messages(case.root, stopping=lambda: False)
        self.assertEqual([entry.address for entry in review_submissions.pending_initial_deliveries(case.root)], [saved.address])
        self.assertEqual(receipt(), save_receipts.Partly("owner-message"))
        # A previous server could remove the marker while the item still needed delivery.
        review_submissions.clear_initial_delivery(saved.address)
        self.assertEqual(receipt(), save_receipts.Partly("owner-message"))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            with (patch.object(review_actions, "claim_saved_assignee_copy", side_effect=OSError("Server stopped.")),
                  self.assertRaisesRegex(OSError, "Server stopped")):
                _ = review_actions.prepare_submission_delivery(saved, saved.words, case.status)
            self.assertEqual(receipt(), save_receipts.Partly("assignee-message"))
            for _ in range(2):
                _ = review_actions.prepare_submission_delivery(saved, saved.words, change_page.DeliveryStatus(case.root))
                self.assertIsInstance(receipt(), save_receipts.Done)
            owner = row.item.producer if isinstance(row.item.owner, list_records.UnassignedOwner) else row.item.owner
            self.assertEqual([call.args[0] for call in sent.call_args_list], [owner, assignee])
            for call in sent.call_args_list:
                self.assertIn(saved.words, cast(str, call.args[2]))
        self.assertEqual(saved.path.read_bytes(), original)

    def test_the_next_check_sends_a_moved_first_message_that_was_not_confirmed(self) -> None:
        case, row, assignee, saved = self.moved_investigation()

        def save_only(root: Path, source: str, identity: str, button: str, words: str) -> str:
            return moved_saves.save_message(change_page.DeliveryStatus(root), source, identity, button, words,
                                            deliver=lambda _: None)

        with patch.object(moved_saves, "save_stored_message", save_only):
            _ = review_actions.prepare_submission_delivery(saved, saved.words, case.status)
            self.assertTrue(case.status.has_first_messages())
            review_actions.retry_submission_deliveries(case.status, review_page.PAGE_PATH)
            self.assertTrue(case.status.has_first_messages())
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            for _ in range(2):
                review_actions.retry_submission_deliveries(case.status, review_page.PAGE_PATH)
                self.assertFalse(case.status.has_first_messages())
            owner = row.item.producer if isinstance(row.item.owner, list_records.UnassignedOwner) else row.item.owner
            self.assertEqual([call.args[0] for call in sent.call_args_list], [owner, assignee])
        self.assertEqual(list(review_submissions.pending_initial_deliveries(case.root)), [])

    def test_registered_delivery_and_late_screenshot_with_inline_proof(self) -> None:
        case, _, row = self.filed_studio_team_question()
        request = replace(case.submission_request(new_item_dialog.SubmissionKind.QUESTION, row.keeper),
                          page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
        saved = self.staged_legacy_question(request)
        review_actions.ensure_submission_list_item(saved.address)
        proof = put_old_proof_in_note(saved).proof
        original = saved.path.read_bytes()
        record = update_registration.read_question_record(saved.path)
        item, = [item for item in the_list.records(row.keeper) if item.id != row.item.id]
        destination = list_destination.ListDestination(row.keeper, item.number)
        moved = answer_sources.moved_question(record, item, destination, staff.snapshot(), was_open=True)
        the_list.save_moved_history(row.keeper, item.id, moved)
        list_settings.write_routes(list_records.folder(row.keeper), {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        run = reply_proofs.ProofMoveRun(dry_run=False, configured_vaults=lambda: ())
        self.assertEqual(update_registration.move_reply_proof(saved.path, run=run), 0)
        scoped = new_item_dialog.read_submission_key(saved.key)
        self.assertIs(review_submissions.attach_submission_screenshot(scoped, base64.b64decode(PNG)),
                      review_submissions.ScreenshotAttachment.ATTACHED)
        path = list_records.item_store(row.keeper).path(item.id)
        current = update_registration.read_question_record(path)
        self.assertIn(review_submissions.PAGE_SCREENSHOT, update_registration.review_submission(current).images)
        self.assertEqual(reply_proofs.read(saved.details.proof_identity(saved.id)).reply, proof)
        self.assertEqual(saved.path.read_bytes(), original)
        delivery = review_actions.prepare_submission_delivery(saved, saved.words, case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.page.review_list, path)
        body = json.dumps({"request_id": saved.request_id}).encode()
        self.assertEqual(save_receipts.check(new_item_dialog.NEW_ITEM_PATH, {}, body, saved.request_id),
                         save_receipts.Partly("owner-message"))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            change_page.deliver(delivery, case.status)
            sent.assert_called_once()
        self.assertIsInstance(save_receipts.check(new_item_dialog.NEW_ITEM_PATH, {}, body, saved.request_id),
                              save_receipts.Done)


class WaitingActionTests(unittest.TestCase):
    fixture: fixtures.WaitingWhyTests = fixtures.WaitingWhyTests('runTest')

    @override
    def setUp(self) -> None:
        self.fixture = set_up_fixture(self.addCleanup, fixtures.WaitingWhyTests('runTest'))

    def test_does_not_work_with_a_blank_item_files_a_report_on_the_linked_item(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        keeper = the_list.report_route(owner, staff.snapshot()).keeper
        row = change_review.pending(fixture.review_list)[0] | {change_review.ITEM: ''}
        key = f"page-owner/{row['#']}"
        item = the_list.add(keeper, 'Existing change', owner=owner, source='test',
                            changes={'state': list_records.ItemState.WORKING,
                                     'marks': frozenset({list_records.ItemMark.NEEDS_ME}),
                                     'needs_me_sentence': 'Check the change.'})
        item = the_list.link(keeper, item.id, (key,), source='test')
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        destination = review_actions.file_change_work(fixture.page, row, assignment, 'not works', 'Check the margin.')
        self.assertEqual(destination, list_destination.ListDestination(keeper, item.number))
        words = 'Check the other margin.'
        self.assertEqual(review_actions.file_change_work(fixture.page, row, assignment, 'not works', words), destination)
        saved, = the_list.records(keeper, include_closed=True)
        self.assertEqual((saved.id, saved.state), (item.id, list_records.ItemState.WORKING))
        self.assertEqual(saved.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))

    def test_does_not_work_files_on_the_closed_item_saved_in_the_row(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        keeper = the_list.report_route(owner, staff.snapshot()).keeper
        item = the_list.add(keeper, 'Original work', owner=owner, source='test', changes={})
        row = change_review.pending(fixture.review_list)[0] | {change_review.ITEM: item.id}
        key = f"page-owner/{row['#']}"
        _ = the_list.link(keeper, item.id, (key,), source='test')
        closed = the_list.close(keeper, item.id, 'Finished', source='test')
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        for words in ('Check the left margin.', 'Check the right margin.'):
            with self.subTest(words=words):
                destination = review_actions.file_change_work(fixture.page, row, assignment, 'not works', words)
                self.assertEqual(destination, list_destination.ListDestination(keeper, item.number))
                saved, = the_list.records(keeper, include_closed=True)
                self.assertEqual(saved.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
                self.assertEqual(saved.state, closed.state)
                self.assertEqual(saved.state_entered, closed.state_entered)
                self.assertEqual(saved.closed, closed.closed)

    def test_does_not_work_skips_a_closed_report_without_its_review_link(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        route = the_list.report_route(owner, staff.snapshot())
        row = change_review.pending(fixture.review_list)[0]
        key = f"page-owner/{row['#']}"
        report = list_records.ListReport(list_records.ReportKind.CHANGE, key, 'Original words.')
        original = the_list.file_report(route.keeper, report, 'Original work', owner=owner, producer=route.producer,
                                        unit=route.unit, source='test')
        identity = f'L{original.number}'
        _ = the_list.unlink(route.keeper, identity, (key,), source='test')
        closed = the_list.close(route.keeper, identity, 'Finished', source='test')
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        row[change_review.ITEM] = identity
        words = 'Check the margin.'

        destination = review_actions.file_change_work(fixture.page, row, assignment, 'not works', words)

        self.assertNotEqual(destination, original)
        self.assertEqual(review_actions.file_change_work(fixture.page, row, assignment, 'not works', words), destination)
        self.assertEqual(list_records.load(route.keeper, identity), closed)
        self.assertEqual(list_records.load(route.keeper, f'L{destination.number}').report, replace(report, words=words))

    def test_does_not_work_locks_images_before_the_list(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        keeper = the_list.report_route(owner, staff.snapshot()).keeper
        row = change_review.pending(fixture.review_list)[0]
        key = f"page-owner/{row['#']}"
        item = the_list.add(keeper, 'Existing change', owner=owner, source='test', changes={})
        _ = the_list.link(keeper, item.id, (key,), source='test')
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        image_lock = change_routing.review_root() / '.change-image-references.lock'
        probes: list[file_lock.LockAvailability] = []

        @contextmanager
        def list_lock(path: Path) -> Generator[file_lock.LockResult]:
            if path.name == '.list-allocation.lock':
                probes.append(file_lock.probe_existing_exclusive(image_lock))
            with file_lock.exclusive(path) as result:
                yield result

        with patch.object(record_store, 'exclusive', side_effect=list_lock):
            destination = review_actions.file_change_work(fixture.page, row, assignment, 'not works', 'Check the margin.')

        self.assertEqual(destination, list_destination.ListDestination(keeper, item.number))
        self.assertEqual(change_review.pending(fixture.review_list)[0][change_review.ITEM], item.id)
        self.assertEqual(probes, [file_lock.LockAvailability.HELD])

    def test_does_not_work_logs_the_words_when_the_item_has_another_report(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        route = the_list.report_route(owner, staff.snapshot())
        original = list_records.ListReport(list_records.ReportKind.CHANGE, 'page-owner/C2', 'Keep these words.')
        destination = the_list.file_report(route.keeper, original, 'Original work', owner=owner, producer=route.producer,
                                           unit=route.unit, source='test')
        item_id = f'L{destination.number}'
        row = change_review.pending(fixture.review_list)[0] | {change_review.ITEM: item_id}
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        words = 'Check the margin.\nKeep the second line.'
        for _attempt in range(2):
            self.assertEqual(review_actions.file_change_work(fixture.page, row, assignment, 'not works', words), destination)
        saved, = the_list.records(route.keeper, include_closed=True)
        self.assertEqual(saved.report, original)
        verdict, = [entry.what for entry in saved.log if isinstance(entry.what, list_records.ChangeVerdict)]
        self.assertEqual((verdict.evidence_key, verdict.words), ('page-owner/C1', words))

    def test_does_not_work_does_not_duplicate_a_legacy_report_on_another_item(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        route = the_list.report_route(owner, staff.snapshot())
        row = change_review.pending(fixture.review_list)[0]
        key = f"page-owner/{row['#']}"
        report = list_records.ListReport(list_records.ReportKind.CHANGE, key, 'Original words.')
        original = the_list.file_report(route.keeper, report, 'Original work', owner=owner, producer=route.producer,
                                        unit=route.unit, source='test')
        record = list_records.folder(route.keeper) / f'L{original.number}.md'
        _ = record.write_text(''.join(line for line in record.read_text().splitlines(keepends=True)
                                      if not line.startswith('reviews: ')))
        item = the_list.add(route.keeper, 'Selected work', owner=owner, source='test', changes={})
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        destination = review_actions.file_change_work(fixture.page, row | {change_review.ITEM: item.id},
                                                      assignment, 'not works', 'Check the margin.')
        self.assertEqual(destination, list_destination.ListDestination(route.keeper, item.number))
        self.assertEqual(list_records.load(route.keeper, f'L{original.number}').report, report)
        saved = list_records.load(route.keeper, item.id)
        self.assertIs(saved.report, list_records.NoListReport.ABSENT)
        self.assertIn('Check the margin.', str(saved.log[-1].what))

    def test_interrupted_mark_read_recovers_words_from_the_native_log(self) -> None:
        owner = self.fixture.fixture.unit.id
        root = self.fixture.root
        words = 'Keep the saved explanation.  \n'
        for recovery in ('startup', 'retry'):
            with self.subTest(recovery=recovery):
                record = investigation.write_record(owner, 'Check the reply', 'What caused this?', waiting_why=fixtures.WHY)
                _ = investigation.answer(owner, record.id, 'The cause is known.')
                key = review_items.investigation_record_key(record)
                item = next(item for item in review_items.read(root) if item.key == key)
                status = change_page.DeliveryStatus(root)
                with patch.object(status, 'mark_review_saved', side_effect=OSError('The receipt did not save.')):
                    with self.assertRaisesRegex(OSError, 'The receipt did not save'):
                        _ = review_actions.investigation_action(item, 'read', words, status)
                saved = investigation.load(owner, record.id)
                self.assertIs(saved.state, investigation.InvestigationState.READ)
                self.assertEqual(saved.log[-1].words, 'Marked read: ' + words)

                restarted = change_page.DeliveryStatus(root)
                with (patch.object(change_page, 'send_to_staff', return_value=None) as send,
                      patch.object(investigation, 'mark_read', side_effect=AssertionError('Mark read repeated'))):
                    if recovery == 'retry':
                        result = review_actions.retry_action_feedback(restarted, key, 'read', words, '', '')
                        assert not isinstance(result, review_actions.NoActionFeedbackReceipt)
                        delivery, answer = result
                        self.assertEqual(answer, 'marked read')
                        change_page.deliver(delivery, restarted)
                    change_page.recover_review_messages(restarted)
                    change_page.recover_review_messages(restarted)
                    send.assert_called_once()
                    self.assertTrue(send.call_args.kwargs['key'] == saved.log[-1].feedback_request_id)
                    self.assertIn("Nate's words:\n" + words.strip(), cast(str, send.call_args.args[2]))
                    result = review_actions.retry_action_feedback(restarted, key, 'read', words, '', '')
                    assert not isinstance(result, review_actions.NoActionFeedbackReceipt)
                    self.assertIsInstance(result[0], change_page.NoMessageDelivery)
                    self.assertEqual(result[1], 'marked read')
                self.assertEqual(investigation.load(owner, record.id), saved)

    def test_unsaved_mark_read_cannot_claim_a_later_requests_words(self) -> None:
        owner = self.fixture.fixture.unit.id
        root = self.fixture.root
        record = investigation.write_record(owner, 'Check the reply', 'What caused this?', waiting_why=fixtures.WHY)
        key = review_items.investigation_record_key(record)
        words = 'Keep this explanation.'

        def waiting_item() -> review_items.ReviewItem:
            return next(item for item in review_items.read(root) if item.key == key)

        first = waiting_item()
        first_revision = review_page.record_revision(first, {})
        status = change_page.DeliveryStatus(root)
        # Stop after the provisional words save.
        write_slots = status.write_slots

        def stop_before_mark_read(page: change_page.ReviewPage, row: str,
                                  slots: change_page.DeliverySlots) -> None:
            write_slots(page, row, slots)
            raise OSError('The action did not start.')

        with patch.object(status, 'write_slots', side_effect=stop_before_mark_read):
            with self.assertRaisesRegex(OSError, 'The action did not start'):
                _ = review_actions.investigation_action(first, 'read', words, status, feedback_revision=first_revision)
        self.assertEqual(investigation.load(owner, record.id), record)

        status = change_page.DeliveryStatus(root)
        with patch.object(change_page, 'send_to_staff', return_value=None) as send:
            investigation.set_waiting_why(owner, record.id, 'Wait for the revised explanation.')
            second = waiting_item()
            second_revision = review_page.record_revision(second, {})
            self.assertNotEqual(second_revision, first_revision)
            delivery, _ = review_actions.investigation_action(second, 'read', words, status,
                                                              feedback_revision=second_revision)
            change_page.deliver(delivery, status)
            restarted = change_page.DeliveryStatus(root)
            change_page.recover_review_messages(restarted)
            send.assert_called_once()
            result = review_actions.retry_action_feedback(restarted, key, 'read', words, first_revision, '')
            self.assertIsInstance(result, review_actions.NoActionFeedbackReceipt)

    def test_startup_releases_an_unsaved_mark_read_for_the_same_form(self) -> None:
        owner = self.fixture.fixture.unit.id
        root = self.fixture.root
        record = investigation.write_record(owner, 'Check the reply', 'What caused this?', waiting_why=fixtures.WHY)
        key = review_items.investigation_record_key(record)
        _ = change_page.console_folder(root)
        snapshot = review_page.build_snapshot(root)
        words = 'Keep this explanation.'
        revision = review_page.record_revision(snapshot.records[key], snapshot.assets)
        fields = {'row': [key], 'token': [change_browser.row_token(snapshot.browser, key)],
                  'outcome': ['read'], 'feedback': [words], 'revision': [revision]}
        status = change_page.DeliveryStatus(root)
        write_slots = status.write_slots

        def interrupt(page: change_page.ReviewPage, row: str, slots: change_page.DeliverySlots) -> None:
            write_slots(page, row, slots)
            raise OSError('The action did not start.')

        with patch.object(status, 'write_slots', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'The action did not start'):
                _ = review_page.submit_snapshot(root, snapshot, fields, status)
        self.assertEqual(investigation.load(owner, record.id), record)

        restarted = change_page.DeliveryStatus(root)
        with patch.object(change_page, 'send_to_staff', return_value=None) as send:
            change_page.recover_review_messages(restarted)
            change_page.recover_review_messages(restarted)
            send.assert_not_called()
            page = review_actions.action_feedback_page(restarted, key, 'read', words, revision, '')
            stored = restarted.metadata_page(page)
            assert isinstance(stored, change_page.ReviewMessagePage)
            self.assertFalse(stored.saved['saved'])
            self.assertIsInstance(restarted.slots(stored, page.rows[0]).verdict, change_page.NoDelivery)
            result = review_page.submit_snapshot(root, snapshot, fields, restarted)
            self.assertEqual(result.answer, 'marked read')
            assert isinstance(result.delivery, change_page.MessageDelivery)
            change_page.deliver(result.delivery, restarted)
            change_page.recover_review_messages(change_page.DeliveryStatus(root))
            send.assert_called_once()
            saved = investigation.load(owner, record.id)
            self.assertIs(saved.state, investigation.InvestigationState.READ)
            mark, = [event for event in saved.log if event.words == 'Marked read: ' + words]
            self.assertTrue(send.call_args.kwargs['key'] == mark.feedback_request_id)

    def test_producer_notice_says_to_assign_a_bug_with_no_assignee(self) -> None:
        producer = fixture_member('producer', name='bob')
        request = new_item_dialog.NewItemRequest(
            f'r6-{uuid4().hex}', new_item_dialog.SubmissionKind.BUG, producer.id,
            'Check the Builds queue.', new_item_dialog.NoEvidence(), page='builds',
            page_recipient=new_item_dialog.PageRecipient.PRODUCER, assignment=new_item_dialog.ProducerAssigns())
        saved = review_submissions.submit(request)
        deliveries = review_actions.prepare_submission_deliveries(
            saved, request.words, change_page.DeliveryStatus(self.fixture.root),
            evidence_page='', members=staff.snapshot())
        assert isinstance(deliveries.primary, change_page.MessageDelivery)
        self.assertEqual(deliveries.primary.recipients, (producer.id,))
        self.assertIn('\nYou assign it.\n', deliveries.primary.message)
        self.assertIsInstance(deliveries.assignee, change_page.NoMessageDelivery)

    def test_user_question_automatically_stores_its_text_for_each_type(self) -> None:
        doc = self.fixture.fixture.production
        _ = doc.write_text(doc.read_text() + '\n> **Status: PRODUCTION — running.**\n')
        recipient = staff.snapshot().by_doc(local_machine(), doc)
        assert recipient is not None
        request = new_item_dialog.NewItemRequest(f'r1-{uuid4().hex}-question-{recipient.id}',
            new_item_dialog.SubmissionKind.QUESTION, recipient.id, 'What caused this?', new_item_dialog.NoEvidence())
        sent = review_submissions.submit(request)
        self.assertTrue(review_submissions.answer(sent.key, 'The cause is known.', sent.owner))

        owner = self.fixture.fixture.unit.id
        for report_kind in investigation.InvestigationKind:
            record = investigation.write_record(owner, f'Check the {report_kind}', 'What caused this?',
                                        waiting_why=fixtures.WHY, kind=report_kind)
            # Keep the answer on Review to exercise its own Waiting reason.
            with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
                _ = investigation.answer(owner, record.id, 'The cause is known.')
        for kind in review_items.REVIEW_TYPES:
            with self.subTest(kind=kind):
                item = next(item for item in review_items.read(self.fixture.root) if item.type == kind)
                words = 'Which evidence resolves this ' + kind.value + '?'
                status = change_page.DeliveryStatus(self.fixture.root)
                if kind == review_items.ReviewType.CHANGE:
                    _ = status.ask(self.fixture.fixture.page, 'C1', words)
                elif kind == review_items.ReviewType.QUESTION:
                    browser = change_page.ReviewBrowser('private', kind='questions')
                    question = next(value for value in change_browser.prepare(browser, status).questions if value.key == item.key)
                    identities = update_registration.QuestionStaff.read()
                    scope = update_registration.question_scope(item.owner, identities.record)
                    _ = change_browser.save_outcome(scope, question, 'question', words, identities)
                elif kind == review_items.ReviewType.RESPONSE:
                    folder = change_page.console_folder(self.fixture.root)
                    browser = change_page.ReviewBrowser(*change_browser.browser_manifest(folder))
                    body = urlencode({'row': item.key, 'token': change_browser.row_token(browser, item.key),
                                      'outcome': 'question', 'feedback': words})
                    _ = review_page.submit(self.fixture.root, body, status)
                elif isinstance(item.source, review_items.InvestigationSource):
                    _ = review_actions.investigation_action(item, 'question', words, status)
                else:
                    _ = review_actions.decision_action(item, 'question', words, status)
                current = next(value for value in review_items.read(self.fixture.root) if value.key == item.key)
                self.assertEqual(current.state, review_items.ReviewState.WAITING)
                self.assertEqual(current.waiting_why, words)

    @legacy_question_store()
    def test_review_sends_a_followup_with_trailing_spaces_and_a_newline(self) -> None:
        doc = self.fixture.fixture.production
        _ = doc.write_text(doc.read_text() + '\n> **Status: PRODUCTION — running.**\n')
        recipient = staff.snapshot().by_doc(local_machine(), doc)
        assert recipient is not None
        request = new_item_dialog.NewItemRequest(f'r1-{uuid4().hex}-question-{recipient.id}',
            new_item_dialog.SubmissionKind.QUESTION, recipient.id, 'What caused this?', new_item_dialog.NoEvidence())
        sent = review_submissions.submit(request)
        original = save_old_proof(sent)
        self.assertTrue(review_submissions.answer(sent.key, 'The cause is known.', sent.owner))
        root = self.fixture.root
        item = next(item for item in review_items.read(root) if item.type == review_items.ReviewType.RESPONSE)
        browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(root)))
        words = 'Which evidence shows the cause?'
        body = urlencode({'row': item.key, 'token': change_browser.row_token(browser, item.key),
                          'outcome': 'question', 'feedback': words + '  \n'})
        status = change_page.DeliveryStatus(root)
        delivery, _ = review_page.submit(root, body, status)
        assert isinstance(delivery, change_page.MessageDelivery)
        with patch.object(change_page, 'send_to_staff', return_value=None) as send:
            change_page.deliver(delivery, status)
        self.assertIn('\n' + words + '\nAnswer with this command:', delivery.message)
        self.assertEqual(send.call_count, 1)
        message = cast(str, send.call_args.args[2])
        command = split(message.splitlines()[-1])
        self.assertEqual(command[command.index('--question') + 1], new_item_dialog.read_submission_key(sent.key).item_id + '-2')
        details = review_submissions.current_reply_details(sent.key)
        self.assertFalse(new_item_dialog.matches_reply_reference(details, original))
        current = review_submissions.submit(request)
        self.assertEqual(current.details.reply_exchange, details.reply_exchange)
        # The messages of an old version named the wait by the hash of its code.
        token, proof = save_old_proof(current), old_proof(current)
        assert isinstance(delivery.page, change_page.UserQuestionPage)
        legacy: change_page.StoredUserAnswer = {
            **delivery.page.saved, "scoped_reply": {"key": sent.key, "token_sha256": proof.sha256},
        }
        before_move = replace(delivery, page=replace(delivery.page, saved=legacy))
        self.assertTrue(change_page.outbound_review_message(before_move).text == message)
        for path in (sent.path, status.path(delivery.page, delivery.row), status.closeout_path(delivery.page, delivery.row)):
            note = path.read_text(encoding="utf-8")
            self.assertFalse(token in note)
            self.assertFalse(proof.sha256 in note)
        send.assert_called_once_with(recipient.id, change_page.SENDER, message,
                                     key=change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt))


if __name__ == '__main__':
    _ = unittest.main()
