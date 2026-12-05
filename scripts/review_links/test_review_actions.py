"""The user's question supplies the Waiting reason for each Review type."""
from __future__ import annotations

import html
import re
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from shlex import split
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib import file_lock
from scripts.agents.remote import local_machine
from scripts.production import change_review, change_routing, investigation, list_exchange, record_store, staff, the_list, update_registration
from scripts.production.staff_test_support import fixture_member
from scripts.production import test_waiting_why as fixtures
from scripts.review_links import answer_sources, change_browser, change_page, new_item_dialog, reply_tokens, review_actions, review_items, review_page, review_submissions


class WaitingActionTests(unittest.TestCase):
    fixture: fixtures.WaitingWhyTests = fixtures.WaitingWhyTests('runTest')

    @override
    def setUp(self) -> None:
        self.fixture = set_up_fixture(self.addCleanup, fixtures.WaitingWhyTests('runTest'))

    def test_linked_studio_answer_saves_without_reacquiring_the_list_lock(self) -> None:
        root = self.fixture.root
        key = self.fixture.question
        members = staff.snapshot()
        source = next(item.source for item in review_items.read(root) if item.key == key)
        assert isinstance(source, review_items.QuestionSource)
        answer_sources.file_saved_question(source.record, members)
        _ = change_page.console_folder(root)
        snapshot = review_page.build_snapshot(root)
        target = review_actions.studio_question_target(snapshot.records[key])
        card = snapshot.body(key, view=review_page.ReviewBodyView.STUDIO_INLINE,
                             studio_item=f'{target.keeper}/L{target.number}').decode()
        fields = {match[1]: html.unescape(match[2]) for match in
                  re.finditer(r'<input type="hidden" name="(row|token|revision)" value="([^"]*)">', card)}
        self.assertEqual(set(fields), {'row', 'token', 'revision'})
        words = 'Use the wide layout.'
        body = urlencode({**fields, 'outcome': 'answer', 'feedback': words})
        destination_lock = record_store.state_root() / '.list-allocation.lock'
        keeper_lock = the_list.folder(target.keeper) / '.lock'
        orders: list[file_lock.LockAvailability] = []

        @contextmanager
        def timed_lock(path: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            lock = file_lock.exclusive_within(path, 1) if wait else file_lock.exclusive(path, wait=False)
            with lock as result:
                if wait:
                    self.assertIs(result, file_lock.LockResult.ACQUIRED, f'Timed out acquiring {path.name}')
                if result is file_lock.LockResult.ACQUIRED and path.resolve() == keeper_lock.resolve():
                    orders.append(file_lock.probe_existing_exclusive(destination_lock))
                yield result

        status = change_page.DeliveryStatus(root)
        with patch.object(record_store, 'exclusive', side_effect=timed_lock):
            delivery, answer = review_page.submit(root, body, status, snapshot=snapshot)
        self.assertEqual(answer, words)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (target.owner,))
        self.assertTrue(orders)
        self.assertEqual(set(orders), {file_lock.LockAvailability.HELD})
        self.assertEqual(update_registration.read_question_record(source.record.path).status, 'closed')
        item = the_list.load(target.keeper, f'L{target.number}')
        self.assertIs(item.state, the_list.ItemState.WORKING)
        exchange, = item.filed_exchanges
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, words)

    def test_does_not_work_with_a_blank_item_files_a_report_on_the_linked_item(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        keeper = the_list.report_route(owner, staff.snapshot()).keeper
        row = change_review.pending(fixture.review_list)[0] | {change_review.ITEM: ''}
        key = f"page-owner/{row['#']}"
        item = the_list.add(keeper, 'Existing change', owner=owner, source='test',
                            changes={'state': the_list.ItemState.WORKING,
                                     'marks': frozenset({the_list.ItemMark.NEEDS_ME}),
                                     'needs_me_sentence': 'Check the change.'})
        item = the_list.link(keeper, item.id, (key,), source='test')
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        destination = review_actions.file_change_work(fixture.page, row, assignment, 'not works', 'Check the margin.')
        self.assertEqual(destination, investigation.ListDestination(keeper, item.number))
        words = 'Check the other margin.'
        self.assertEqual(review_actions.file_change_work(fixture.page, row, assignment, 'not works', words), destination)
        saved, = the_list.records(keeper, include_closed=True)
        self.assertEqual((saved.id, saved.state), (item.id, the_list.ItemState.WORKING))
        self.assertEqual(saved.report, the_list.ListReport(the_list.ReportKind.CHANGE, key, words))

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
                self.assertEqual(destination, investigation.ListDestination(keeper, item.number))
                saved, = the_list.records(keeper, include_closed=True)
                self.assertEqual(saved.report, the_list.ListReport(the_list.ReportKind.CHANGE, key, words))
                self.assertEqual(saved.state, closed.state)
                self.assertEqual(saved.state_entered, closed.state_entered)
                self.assertEqual(saved.closed, closed.closed)

    def test_does_not_work_skips_a_closed_report_without_its_review_link(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        route = the_list.report_route(owner, staff.snapshot())
        row = change_review.pending(fixture.review_list)[0]
        key = f"page-owner/{row['#']}"
        report = the_list.ListReport(the_list.ReportKind.CHANGE, key, 'Original words.')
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
        self.assertEqual(the_list.load(route.keeper, identity), closed)
        self.assertEqual(the_list.load(route.keeper, f'L{destination.number}').report, replace(report, words=words))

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

        self.assertEqual(destination, investigation.ListDestination(keeper, item.number))
        self.assertEqual(change_review.pending(fixture.review_list)[0][change_review.ITEM], item.id)
        self.assertEqual(probes, [file_lock.LockAvailability.HELD])

    def test_does_not_work_logs_the_words_when_the_item_has_another_report(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        route = the_list.report_route(owner, staff.snapshot())
        original = the_list.ListReport(the_list.ReportKind.CHANGE, 'page-owner/C2', 'Keep these words.')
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
        verdict, = [entry.what for entry in saved.log if isinstance(entry.what, the_list.ChangeVerdict)]
        self.assertEqual((verdict.evidence_key, verdict.words), ('page-owner/C1', words))

    def test_does_not_work_does_not_duplicate_a_legacy_report_on_another_item(self) -> None:
        fixture = self.fixture.fixture
        owner = fixture.unit.id
        route = the_list.report_route(owner, staff.snapshot())
        row = change_review.pending(fixture.review_list)[0]
        key = f"page-owner/{row['#']}"
        report = the_list.ListReport(the_list.ReportKind.CHANGE, key, 'Original words.')
        original = the_list.file_report(route.keeper, report, 'Original work', owner=owner, producer=route.producer,
                                        unit=route.unit, source='test')
        record = the_list.folder(route.keeper) / f'L{original.number}.md'
        _ = record.write_text(''.join(line for line in record.read_text().splitlines(keepends=True)
                                      if not line.startswith('reviews: ')))
        item = the_list.add(route.keeper, 'Selected work', owner=owner, source='test', changes={})
        assignment = change_routing.ChangeAssignment(
            change_routing.StaffRoutedChange(owner, fixture.showrunner_id, 'page-owner'), fixture.production)
        destination = review_actions.file_change_work(fixture.page, row | {change_review.ITEM: item.id},
                                                      assignment, 'not works', 'Check the margin.')
        self.assertEqual(destination, investigation.ListDestination(route.keeper, item.number))
        self.assertEqual(the_list.load(route.keeper, f'L{original.number}').report, report)
        saved = the_list.load(route.keeper, item.id)
        self.assertIs(saved.report, the_list.NoListReport.ABSENT)
        self.assertIn('Check the margin.', str(saved.log[-1].what))

    def test_interrupted_mark_read_recovers_words_from_the_native_log(self) -> None:
        owner = self.fixture.fixture.unit.id
        root = self.fixture.root
        words = 'Keep the saved explanation.  \n'
        for recovery in ('startup', 'retry'):
            with self.subTest(recovery=recovery):
                record = investigation.file(owner, 'Check the reply', 'What caused this?', waiting_why=fixtures.WHY)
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
        record = investigation.file(owner, 'Check the reply', 'What caused this?', waiting_why=fixtures.WHY)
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
        record = investigation.file(owner, 'Check the reply', 'What caused this?', waiting_why=fixtures.WHY)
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
        original = sent.reply_token
        self.assertTrue(review_submissions.answer(sent.key, 'The cause is known.', original))

        owner = self.fixture.fixture.unit.id
        for report_kind in investigation.InvestigationKind:
            record = investigation.file(owner, f'Check the {report_kind}', 'What caused this?',
                                        waiting_why=fixtures.WHY, kind=report_kind)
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

    def test_review_sends_a_followup_with_trailing_spaces_and_a_newline(self) -> None:
        doc = self.fixture.fixture.production
        _ = doc.write_text(doc.read_text() + '\n> **Status: PRODUCTION — running.**\n')
        recipient = staff.snapshot().by_doc(local_machine(), doc)
        assert recipient is not None
        request = new_item_dialog.NewItemRequest(f'r1-{uuid4().hex}-question-{recipient.id}',
            new_item_dialog.SubmissionKind.QUESTION, recipient.id, 'What caused this?', new_item_dialog.NoEvidence())
        sent = review_submissions.submit(request)
        original = sent.reply_token
        self.assertTrue(review_submissions.answer(sent.key, 'The cause is known.', original))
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
        token = command[command.index('--question') + 1]
        self.assertTrue(token != original)
        proof = review_submissions.current_reply_proof(sent.key)
        self.assertTrue(reply_tokens.derive(proof) == token)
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
