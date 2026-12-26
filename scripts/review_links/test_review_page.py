"""Check the shared review records, signed actions and table behavior."""
from __future__ import annotations
from scripts.review_links import review_save_bug
from scripts.production.question_test_support import legacy_question_store
from scripts.production import (
    list_destination, list_records, list_settings, issues as issue_store, list_exchange, refused_actions, change_review,
    change_routing, investigation, investigation_items, new_item_answer, proposal_issue, record_store, staff, the_list,
    update_registration,
)
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.change_review_test_support import pictured_changes
import shutil
import base64
import io
import html
import json
import re
import os
import subprocess
import sys
import time
import threading
import unittest
from itertools import product
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from typing import BinaryIO, Callable, TextIO, cast, override
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import atomic_file, conf, file_lock, urgency
from scripts.lib.user_zone import user_zone
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY, Mock, patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from scripts.agents.remote import local_machine
from scripts.nightly_review import candidates
from scripts.notify import review
from scripts.production.issues import Issue
from scripts.production.investigation import InvestigationKind
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.review_links import (
    answer_sources, change_browser, change_page, question_record, for_you, page_frame, review_items, review_page, review_link,
    decision_items, for_you_page, list_page, efficiency_reviews, new_item_dialog, review_events,
    review_later, review_submissions, staff_names,
)
from scripts.review_links.change_answer_test_support import answer_as_owner
from scripts.review_links.refusal_answer_index import RefusalAnswerSending
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT, firefox_probe_results, source_retry_results
from scripts.review_links.test_review_submissions import PNG
from scripts.review_links.review_links_test_support import (
    unpack_index as unpack_index, BODY_READY_SCRIPT as BODY_READY_SCRIPT,
    CONTROL_SAVE_TIMEOUT as CONTROL_SAVE_TIMEOUT, EXPIRE_SAVE as EXPIRE_SAVE, snapshot_probe_page,
    browser_markup as browser_markup, retained_body as retained_body, old_review_report_rows, browser_pages,
    ReviewPageFixture,
)


class ScanAfterWrite(threading.Event):
    """Replace the ready event of the Review worker: each scan call permits one scan, and shutdown wakes it."""

    def __init__(self) -> None:
        super().__init__()
        self._permits: threading.Semaphore = threading.Semaphore(0)

    def scan(self) -> None:
        self._permits.release()

    @override
    def wait(self, timeout: float | None = None) -> bool:
        _ = self._permits.acquire()
        return self.is_set()

    @override
    def set(self) -> None:
        super().set()
        self._permits.release()


class ReviewPageTests(ReviewPageFixture):
    def test_refusal_answer_buttons_share_the_native_studio_question(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(sum(entry['key'] == key for entry in snapshot.entries), 0)
        self.assertIsInstance(snapshot.records[key].source, review_items.QuestionSource)
        body, _ = self.refusal_studio_body(snapshot, key)
        self.assertEqual(body.count(b'value="answer"'), 2)
        self.assertIn(b'<h2>Move the file?</h2>', body)
        self.assertIn(b'class="primary" data-refusal-answer="Move it"', body)
        self.assertIn(b'<p>The file stays here.</p>', body)

    def test_refusal_command_with_a_question_mark_keeps_one_copy_block(self) -> None:
        command = "cat 'example?.md'\n# ```"
        for form in ('indented', 'fenced'):
            with self.subTest(form=form):
                with patch.object(update_registration, 'file_open_refusal_in_studio'):
                    question = self.file_refusal(self.fixture.unit, form, command=command)
                text = question.item.get('question', '')
                saved_command = f'\n````\n{command}\n````\n'
                self.assertTrue(text.endswith(saved_command.rstrip('\n')))
                indent = '\n'.join('    ' + line for line in command.splitlines())
                code = f'````sh\n{command}\n````' if form == 'fenced' else indent
                _ = question.item.pop('refusal_card')
                question.item['question'] = (f'The unit is stopped.\n\n{code}\n\n'
                                             'The permission check refused the command.\n\nThe archive needs the file.')
                update_registration.write_question_record(question)
                update_registration.file_open_refusal_in_studio(question, staff.snapshot())
                key = review_items.question_record_key(question)
                snapshot = review_page.build_snapshot(self.root)
                studio_body, _ = self.refusal_studio_body(snapshot, key)
                row, = (row for row in for_you.read().open_rows if row.key == key)
                with patch.object(for_you, 'read_for_console',
                                  return_value=for_you.ForYouSnapshot((row,), (), members=snapshot.members)):
                    for_you_body = for_you_page.render()

                for page, body in (('Review', snapshot.body(key)), ('Studio', studio_body), ('For you', for_you_body)):
                    with self.subTest(page=page):
                        self.assert_command_only_in_closed_detail(body, command)
                        self.assertEqual(body.count(b'<button type="button" data-copy-code'), 1)
                        self.assertIn(b'The archive needs the file.', body)

    def test_a_studio_question_keeps_the_refused_command_in_the_closed_detail(self) -> None:
        command = 'mv old new'
        with patch.object(update_registration, 'file_open_refusal_in_studio'):
            question = self.file_refusal(self.fixture.unit, command=command)
        saved = question.item.get('question', '')
        old = ('The permission check refused this command.\n\n'
               + '\n'.join('    ' + line for line in command.splitlines()) + '\n\nThe archive needs the file.')
        for form, text in (('saved', saved), ('old', old)):
            for paragraphs in (False, True):
                with self.subTest(form=form, paragraphs=paragraphs):
                    markup = list_page.exchange_question_html(text, str, paragraphs=paragraphs).encode()
                    self.assert_command_only_in_closed_detail(markup, command)
                    self.assertIn(b'The archive needs the file.', markup)
        plain = list_page.exchange_question_html('Run this?\n\n```\nls\n```', str)
        self.assertNotIn('refusal-command', plain)

    def test_filed_question_uses_its_actual_studio_keeper_in_the_dialog(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        snapshot = review_page.build_snapshot(self.root)
        href = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(destination.keeper, destination.number)
        self.assertIn(f'data-review-item-link="" aria-haspopup="dialog" href="{href}"'.encode(), snapshot.body(key))

    def test_refusal_text_opens_the_referenced_item_in_the_shared_dialog(self) -> None:
        keeper = fixture_member('producer', name='morty').id
        target = the_list.add(keeper, 'Verify the result', owner=self.fixture.unit.id,
                              source='test', changes={}, number=2461)
        unit = self.fixture.unit
        draft = update_registration.RefusalQuestion(
            f'{unit.id}/{unit.current_session}/verify', 'The unit tried to verify the result.', 'verify',
            'The permission check refused the command.', 'The evidence is on #2461.',
            (update_registration.RefusalAnswer('Close #2461', 'Verify the result in #2461.'),
             update_registration.RefusalAnswer('Skip', 'Keep the current result.')), 'Verify the result?')
        question = update_registration.file_refusal_question(unit, the_list.now(), draft)
        key = review_items.question_record_key(question)
        snapshot = review_page.build_snapshot(self.root)
        row, = (row for row in for_you.read().open_rows if row.key == key)
        with patch.object(for_you, 'read_for_console',
                          return_value=for_you.ForYouSnapshot((row,), (), members=snapshot.members)):
            for_you_body = for_you_page.render()
        href = html.escape(page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(keeper, target.number, only_item=True))
        anchor = (f'<a class="list-number-reference" data-review-item-link="" aria-haspopup="dialog" href="{href}"'
                  ' title="Verify the result">#2461</a>').encode()
        review_bodies = (snapshot.body(key), snapshot.body(key, view=review_page.ReviewBodyView.CARD), for_you_body)
        for body in review_bodies:
            self.assertIn(anchor, body)
        studio_body, _ = self.refusal_studio_body(snapshot, key)
        for body in (*review_bodies, studio_body):
            self.assertIn(b'>Close #2461</button>', body)
            self.assertIn(b'Verify the result in <a ', body)

    @legacy_question_store()
    def test_for_you_hides_a_closed_studio_refusal_with_an_open_source(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        path = list_records.folder(destination.keeper) / f'L{destination.number}.md'
        content = path.read_text()
        self.assertIn('state: "New"', content)
        _ = path.write_text(content.replace('state: "New"', 'state: "Closed"', 1)
                            .replace('closed: ""', f'closed: "{the_list.now().isoformat()}"', 1)
                            .replace('closing_words: ""', 'closing_words: "Closed in Studio."', 1)
                            .replace('closed_by: ""', f'closed_by: "{list_records.PAGE_SOURCE}"', 1))
        self.assertIs(list_records.load(destination.keeper, f'L{destination.number}').state, list_records.ItemState.CLOSED)

        self.assertEqual(update_registration.read_question_record(question.path, question.owner).status, 'open')
        self.assertFalse(any(row.key == key for row in for_you.read().open_rows))
        href = html.escape(page_frame.STUDIO_PAGE_PATH
                           + page_frame.list_item_fragment(destination.keeper, destination.number) + '&reveal=1')
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(f'data-review-item-link="" aria-haspopup="dialog" href="{href}"'.encode(), snapshot.body(key))

    @legacy_question_store()
    def test_studio_actions_keep_or_close_the_native_refusal(self) -> None:
        source = list_records.PAGE_SOURCE
        now = the_list.now()
        until = now + timedelta(days=1)
        for action in ('Answer', 'Close', 'Mark read', 'Turn into', 'Later'):
            with self.subTest(action=action):
                question = self.file_refusal(self.fixture.unit, action.lower().replace(' ', '-'))
                key = review_items.question_record_key(question)
                route = the_list.exchange_reservation(key)
                assert isinstance(route, the_list.ExchangeDestination)
                keeper, identity = route.destination.keeper, f'L{route.destination.number}'
                self.assertTrue(any(row.key == key for row in for_you.read().open_rows))

                if action == 'Answer':
                    snapshot = review_page.build_snapshot(self.root)
                    receipt = review_page.submit(self.root, self.refusal_answer(snapshot, key, 'Keep the draft.'),
                                                 self.status, snapshot=snapshot)
                    pending, = (row for row in for_you.read().open_rows if row.key == key)
                    self.assertEqual(pending.refusal_delivery, RefusalAnswerSending())
                    assert isinstance(receipt.delivery, change_page.MessageDelivery)
                    with patch.object(change_page, 'send_to_staff', return_value='sent'):
                        self.assertIsInstance(change_page.deliver_with_outcome(receipt.delivery, self.status),
                                              change_page.DeliveryConfirmed)
                elif action == 'Close':
                    notice = the_list.PageItemNotice('close-refusal', 'Studio: nate closed the item.', 'remove', '')
                    _ = the_list.close(keeper, identity, 'Closed in Studio.', source=source, notice=notice)
                elif action == 'Mark read':
                    _ = the_list.mark_read_edit(keeper, identity, source=source,
                        update=the_list.ReadCurrentUpdate.CURRENT, page_request=the_list.NoPageRequest.ABSENT,
                        prepare_reply_read=lambda _: the_list.PreparedReplyRead(now, True, False, lambda: None))
                elif action == 'Turn into':
                    _ = the_list.make_work_item(keeper, identity, the_list.WorkItemKind.BUG, source=source)
                else:
                    _ = the_list.park(keeper, identity, until, source=source)

                saved = update_registration.read_question_record(question.path, question.owner)
                stays_open = action in ('Mark read', 'Later')
                self.assertEqual(saved.status, 'open' if stays_open else 'closed')
                self.assertEqual(any(row.key == key for row in for_you.read().open_rows), action == 'Mark read')
                item = list_records.load(keeper, identity)
                self.assertEqual(the_list.has_open_question_to_nate(item), stays_open)
                if action == 'Close':
                    self.assertIs(item.state, list_records.ItemState.CLOSED)
                elif action == 'Later':
                    self.assertEqual(item.parked_until, until)
                elif action == 'Turn into':
                    self.assertIs(list_records.item_type(item), list_records.ItemType.BUG)

    @legacy_question_store()
    def test_studio_converts_a_refusal_with_a_missing_source_and_closes_its_prompt(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        keeper, identity = route.destination.keeper, f'L{route.destination.number}'
        before = list_records.load(keeper, identity)
        prompt, = before.filed_exchanges
        self.assertTrue(the_list.has_open_question_to_nate(before))
        question.path.unlink()

        _ = the_list.make_work_item(keeper, identity, the_list.WorkItemKind.BUG, source=list_records.PAGE_SOURCE)

        item = list_records.load(keeper, identity)
        self.assertIs(item.state, list_records.ItemState.WORKING)
        self.assertIs(list_records.item_type(item), list_records.ItemType.BUG)
        self.assertFalse(the_list.has_open_question_to_nate(item))
        self.assertEqual(item.filed_exchanges, (replace(prompt, answer=list_exchange.QuestionWithoutAnswer.CLOSED),))
        self.assertFalse(question.path.exists())

    def test_studio_refusal_stays_open_when_later_does_not_save(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        keeper, identity = route.destination.keeper, f'L{route.destination.number}'
        before = list_records.load(keeper, identity)
        with (patch('scripts.production.the_list._save', side_effect=OSError('Cannot save Later.')),
              self.assertRaisesRegex(OSError, 'Cannot save Later')):
            _ = the_list.park(keeper, identity, the_list.now() + timedelta(days=1), source=list_records.PAGE_SOURCE)
        self.assertEqual(list_records.load(keeper, identity), before)
        self.assertEqual(update_registration.read_question_record(question.path, question.owner), question)
        self.assertTrue(any(row.key == key for row in for_you.read().open_rows))

    def test_for_you_and_studio_close_the_same_refusal_without_deadlock(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        linked = the_list.refusal_studio_item(question)
        assert linked is not None
        destination, item = linked
        keeper = destination.keeper
        saved = the_list.save_message(keeper, item.id, sender=list_exchange.Nate.USER,
            action=list_exchange.ConversationAction.ASK, words="Which file?", request="ask-file", recipient=question.owner)
        assert saved is not None
        identity, = the_list.open_question_ids(saved.item)
        path = question_record.lock_path(list_records.item_store(keeper).path(item.id), identity)
        studio_locked = threading.Event()
        for_you_started = threading.Event()

        @contextmanager
        def acquire(target: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            if target == path and studio_locked.is_set():
                for_you_started.set()
            with file_lock.exclusive(target, wait=wait) as lock:
                if target == path and not studio_locked.is_set():
                    studio_locked.set()
                    self.assertTrue(for_you_started.wait(TEST_HANG_GUARD_SECS))
                    # Detect an inverted lock order without blocking the test.
                    with update_registration.outstanding_lock(
                            update_registration.outstanding_path_for_owner(question.owner), wait=False):
                        pass
                yield lock

        def studio() -> None:
            with file_lock.wait_limit(TEST_HANG_GUARD_SECS):
                _ = the_list.close(keeper, item.id, "Closed in Studio.", source=list_records.PAGE_SOURCE)

        def card() -> None:
            with file_lock.wait_limit(TEST_HANG_GUARD_SECS):
                the_list.close_refusal_from_for_you(question.owner, question.source_name or question.path.name,
                                                   update_registration.staff_question_exchange_id(question.item))

        with patch.object(the_list, "exclusive", acquire), ThreadPoolExecutor(2) as pool:
            first = pool.submit(studio)
            self.assertTrue(studio_locked.wait(TEST_HANG_GUARD_SECS))
            second = pool.submit(card)
            first.result(timeout=TEST_HANG_GUARD_SECS)
            second.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertIs(list_records.load(keeper, item.id).state, list_records.ItemState.CLOSED)

    def test_for_you_closes_a_refusal_after_a_reply_during_the_lock_wait(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        linked = the_list.refusal_studio_item(question)
        assert linked is not None
        destination, item = linked
        keeper = destination.keeper
        saved = the_list.save_message(keeper, item.id, sender=list_exchange.Nate.USER,
            action=list_exchange.ConversationAction.ASK, words="Which file?", request="ask-file", recipient=question.owner)
        assert saved is not None
        path = question_record.lock_path(list_records.item_store(keeper).path(item.id), saved.message.id)
        waiting = threading.Event()

        @contextmanager
        def acquire(target: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            if target == path:
                with file_lock.exclusive(path, wait=False) as probe:
                    self.assertEqual(probe, file_lock.LockResult.BUSY)
                waiting.set()
            with file_lock.exclusive(target, wait=wait) as lock:
                yield lock

        def card() -> None:
            with file_lock.wait_limit(TEST_HANG_GUARD_SECS):
                the_list.close_refusal_from_for_you(question.owner, question.source_name or question.path.name,
                                                   update_registration.staff_question_exchange_id(question.item))

        with patch.object(the_list, "exclusive", acquire), ThreadPoolExecutor(1) as pool:
            with file_lock.exclusive(path):
                close = pool.submit(card)
                self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
                reply = the_list.save_message(keeper, item.id, sender=question.owner,
                    action=list_exchange.ConversationAction.REPLY, words="The archive.", request="reply-file",
                    reply_to=saved.message.id)
                assert reply is not None
                self.assertIsNot(reply.item.state, list_records.ItemState.CLOSED)
            close.result(timeout=TEST_HANG_GUARD_SECS)
        current = list_records.load(keeper, item.id)
        self.assertIs(current.state, list_records.ItemState.CLOSED)
        assert current.conversation is not None
        self.assertIn(reply.message, current.conversation.messages)

    def test_studio_can_close_a_refusal_after_later_expires(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        keeper, identity = route.destination.keeper, f'L{route.destination.number}'
        until = the_list.now() + timedelta(days=1)
        _ = the_list.park(keeper, identity, until, source=list_records.PAGE_SOURCE)
        self.assertFalse(any(row.key == key for row in for_you.read().open_rows))
        with patch.object(the_list, 'now', return_value=until):
            self.assertTrue(any(row.key == key for row in for_you.read().open_rows))
            notice = the_list.PageItemNotice('close-refusal', 'Studio: nate closed the item.', 'remove', '')
            _ = the_list.close(keeper, identity, 'Closed in Studio.', source=list_records.PAGE_SOURCE, notice=notice)
            self.assertFalse(any(row.key == key for row in for_you.read().open_rows))
        self.assertEqual(update_registration.read_question_record(question.path, question.owner).status, 'closed')
        self.assertIs(list_records.load(keeper, identity).state, list_records.ItemState.CLOSED)

    @legacy_question_store()
    def test_refusal_scan_files_a_saved_studio_close_after_filing_fails(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        identity = f'L{destination.number}'
        until = the_list.now() + timedelta(days=1)
        _ = the_list.park(destination.keeper, identity, until, source=list_records.PAGE_SOURCE)
        errors = io.StringIO()
        with (patch('scripts.production.the_list._save_linked_exchanges', side_effect=OSError('Cannot file close.')),
              redirect_stderr(errors)):
            _ = the_list.make_work_item(destination.keeper, identity, the_list.WorkItemKind.BUG,
                                        source=list_records.PAGE_SOURCE)
        self.assertIn('Cannot file close.', errors.getvalue())
        saved = update_registration.read_question_record(question.path, question.owner)
        self.assertEqual(saved.status, 'closed')
        item = list_records.load(destination.keeper, identity)
        self.assertTrue(the_list.has_open_question_to_nate(item))
        self.assertEqual(item.parked_until, until)

        members = staff.snapshot()
        update_registration.file_open_refusal_in_studio(saved, members)
        item = list_records.load(destination.keeper, identity)
        self.assertFalse(the_list.has_open_question_to_nate(item))
        self.assertEqual(item.parked_until, until)
        self.assertEqual(the_list.confirmed_exchanges(key, destination, item.filed_exchanges),
                         frozenset(item.filed_exchanges))
        with patch.object(answer_sources, 'file_saved_question') as file_question:
            update_registration.file_open_refusal_in_studio(saved, members)
        file_question.assert_not_called()

    @legacy_question_store()
    def test_refusal_scan_files_a_saved_studio_answer_after_filing_fails(self) -> None:
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        identity = f'L{destination.number}'
        snapshot = review_page.build_snapshot(self.root)
        words = 'Keep the draft.'
        body = self.refusal_answer(snapshot, key, words)
        with (patch('scripts.production.the_list._save_linked_exchanges', side_effect=OSError('Cannot file answer.')) as save,
              redirect_stderr(io.StringIO()) as errors):
            _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
        save.assert_called_once()
        self.assertIn('Cannot file answer.', errors.getvalue())
        saved = update_registration.read_question_record(question.path, question.owner)
        self.assertEqual(saved.status, 'closed')
        self.assertEqual(saved.item.get('closed_by'), 'nate')
        self.assertTrue(the_list.has_open_question_to_nate(list_records.load(destination.keeper, identity)))

        members = staff.snapshot()
        scratch = self.fixture.temporary
        job = refused_actions.RefusalScan(scratch / 'projects', scratch / 'refusals', scratch / 'send.py',
                                         staff.OWNER_MACHINE, time.time(), time.monotonic() + 10, 10,
                                         refused_actions.RefusalCommandLimits(2000, 40))
        refused_actions.scan(job, members)

        item = list_records.load(destination.keeper, identity)
        self.assertFalse(the_list.has_open_question_to_nate(item))
        exchange, = item.filed_exchanges
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, words)
        self.assertEqual(the_list.confirmed_exchanges(key, destination, (exchange,)), frozenset((exchange,)))
        self.assertEqual(update_registration.read_question_record(question.path, question.owner), saved)
        with patch.object(answer_sources, 'file_saved_question') as file_question:
            refused_actions.scan(job, members)
        file_question.assert_not_called()

    def test_refusal_studio_card_keeps_the_full_command_in_one_code_block(self) -> None:
        unit = self.fixture.unit
        command = 'const result = a ? b : c;\n\n```\nconst ticks = "`````";\n'
        draft = update_registration.RefusalQuestion(
            f'{unit.id}/{unit.current_session}/refusal', 'The unit tried to close it.', command,
            'The action changes a shared record.', 'The user settled the question.',
            (update_registration.RefusalAnswer('Close it', 'Run `review close`.'),
             update_registration.RefusalAnswer('Leave it', 'The question stays open.')), 'Close the question?',
            tool='REPL', omitted=81)
        record = update_registration.file_refusal_question(unit, datetime.now(user_zone()), draft)
        self.assertIn(f'\n``````\n{command}\n``````\n', record.item.get('question', ''))
        snapshot = review_page.build_snapshot(self.root)
        body, _ = self.refusal_studio_body(snapshot, review_items.question_record_key(record))
        self.assertEqual(body.count(b'<pre><code>'), 1)
        self.assertIn(f'<pre><code>{html.escape(command)}</code></pre>'.encode(), body)
        # The cut note shows while the command section is closed.
        self.assertLess(body.index(b'</details>'), body.index(b'The command is cut.'))
        self.assertLess(body.index(b'The command is cut.'), body.index(b'81 more characters are not shown.'))
        self.assertIn(b'<div class="refusal-tool">REPL</div>', body)
        self.assertIn(b'<details class="refusal-command"><summary>Refused command</summary>', body)
        self.assertIn(b'>Close it</button><p>Run <code>review close</code>.</p>', body)

    def test_the_refused_command_detail_is_closed_by_default(self) -> None:
        unit = self.fixture.unit
        draft = update_registration.RefusalQuestion(
            f'{unit.id}/{unit.current_session}/refusal', 'The unit tried to close it.', 'review close 7',
            'The action changes a shared record.', 'The user settled the question.',
            (update_registration.RefusalAnswer('Close it', 'The question closes.'),
             update_registration.RefusalAnswer('Leave it', 'The question stays open.')), 'Close the question?')
        record = update_registration.file_refusal_question(unit, datetime.now(user_zone()), draft)
        snapshot = review_page.build_snapshot(self.root)
        body, _ = self.refusal_studio_body(snapshot, review_items.question_record_key(record))
        tags = re.findall(rb'<details class="refusal-command"[^>]*>', body)
        self.assertEqual(tags, [b'<details class="refusal-command">'])

    @legacy_question_store()
    def test_unfiled_refusal_stays_a_native_question_in_review(self) -> None:
        members = staff.snapshot()
        with patch.object(answer_sources, 'file_saved_question', return_value=None):
            question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        row, = [row for row in for_you.read(members=members).open_rows if row.key == key]
        self.assertEqual(row.question_href, '')
        snapshot = review_page.build_snapshot(self.root)
        self.assertIsInstance(snapshot.records[key].source, review_items.QuestionSource)
        self.assertEqual(sum(entry['key'] == key for entry in snapshot.entries), 1)
        self.assertFalse(any('Studio' in notice or question.path.name in notice for notice in snapshot.notices))

    def test_refusal_link_waits_for_the_studio_receipt(self) -> None:
        members = staff.snapshot()
        question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        item = list_records.load(destination.keeper, f'L{destination.number}')
        sources: list[Path] = []
        self.assertTrue(the_list.confirmed_exchanges(key, destination, item.filed_exchanges, sources=sources))
        receipt, = [path for path in sources if path.suffix == '.saved']
        receipt.unlink()

        row, = [row for row in for_you.read(members=members).open_rows if row.key == key]
        self.assertEqual(row.question_href, '')

        update_registration.file_open_refusal_in_studio(question, members)
        row, = [row for row in for_you.read(members=members).open_rows if row.key == key]
        body, href = self.refusal_studio_body(review_page.build_snapshot(self.root), key)
        self.assertEqual(row.question_href, href)
        self.assertEqual(body.count(b'value="answer"'), 2)

    @legacy_question_store()
    def test_studio_opens_a_refusal_before_the_snapshot_sees_the_filing(self) -> None:
        with patch.object(answer_sources, 'file_saved_question'):
            question = self.file_refusal(self.fixture.unit)
        key = review_items.question_record_key(question)
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        retained = cache.get()
        update_registration.file_open_refusal_in_studio(question, staff.snapshot())
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        address = f'{route.destination.keeper}/L{route.destination.number}'
        self.assertFalse(review_page.studio_question_open(retained.records[key]))

        with self.assertRaises(LookupError):
            _ = cache.studio_inline_body(retained, key, f'{route.destination.keeper}/L999')
        body, version = cache.studio_inline_body(retained, key, address)

        self.assertIn(b'value="answer"', body)
        self.assertEqual(cache.get().version, version)
        self.assertTrue(review_page.studio_question_at(cache.get().records[key], address))

    def test_refusal_question_answer_reaches_a_standalone_unit(self) -> None:
        producer = fixture_member('producer', name='standalone-producer')
        unit = replace(self.fixture.unit, parent=staff.ReportsTo(producer.id))
        rows = tuple(unit if row.id == unit.id else row for row in staff.snapshot().rows)
        self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot(rows)))
        owner = next(row for row in rows if row.name == 'page-owner')
        with patch.object(update_registration, 'refusal_review_owner', return_value=owner):
            question = self.file_refusal(unit)
        key = review_items.question_record_key(question)
        snapshot = review_page.build_snapshot(self.root)
        words = 'Keep both files.'
        delivery, _ = review_page.submit(self.root, self.refusal_answer(snapshot, key, words),
                                         self.status, snapshot=snapshot)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (unit.id,))
        with patch.object(change_page, 'send_to_staff') as send:
            change_page.deliver(delivery, self.status)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], unit.id)
        self.assertIn(words, cast(str, send.call_args.args[2]))

    @legacy_question_store()
    def test_refusal_after_transfer_keeps_the_first_answer(self) -> None:
        unit = self.fixture.unit
        words = 'Keep both files.'
        first = self.file_refusal(unit, 'first')

        def answer(question: update_registration.QuestionRecord) -> None:
            key = review_items.question_record_key(question)
            snapshot = review_page.build_snapshot(self.root)
            delivery, _ = review_page.submit(self.root, self.refusal_answer(snapshot, key, words),
                                             self.status, snapshot=snapshot)
            assert isinstance(delivery, change_page.MessageDelivery)
            self.assertEqual(delivery.recipients, (unit.id,))
            with patch.object(change_page, 'send_to_staff') as send:
                change_page.deliver(delivery, self.status)
            self.assertEqual(send.call_args.args[0], unit.id)

        answer(first)
        closed = update_registration.read_question_record(first.path, first.owner)
        destination = self.fixture.production.with_name('destination.md')
        _ = destination.write_text(self.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), destination))
        with staff.row_operation(unit.id):
            _ = staff.move(unit.id, staff.ReportsTo(runner.id))
        current = staff.snapshot()
        second = self.file_refusal(unit, 'second')
        second_key = review_items.question_record_key(second)
        self.assertEqual(second.owner, runner.id)
        self.assertNotEqual(second.item.get('review_id'), first.item.get('review_id'))
        self.assertEqual(update_registration.read_question_record(first.path, first.owner), closed)

        rows = for_you.read(members=current).open_rows
        refusal, = [row for row in rows if row.question_href]
        self.assertEqual(refusal.key, f'question/{runner.id}/{second.path.name}')
        _body, href = self.refusal_studio_body(review_page.build_snapshot(self.root), second_key)
        self.assertEqual(refusal.question_href, href)
        second_route = the_list.exchange_reservation(second_key)
        assert isinstance(second_route, the_list.ExchangeDestination)
        self.assertNotEqual(second_route, the_list.exchange_reservation(review_items.question_record_key(first)))
        answer(second)
        saved = update_registration.read_question_record(second.path, second.owner)
        self.assertIn('answer: ' + words, [event.words for event in review_events.decode(saved.item.get('review_log', ''))])
        for question in (first, second):
            key = review_items.question_record_key(question)
            exchange, = the_list.exchange_history(key)
            assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
            self.assertEqual(exchange.answer.text, words)

    @legacy_question_store()
    def test_reopen_recovers_a_saved_refusal_answer_after_filing_fails(self) -> None:
        unit = self.fixture.unit
        moment = datetime.now(user_zone())
        first = self.file_refusal(unit, 'first')
        key = review_items.question_record_key(first)
        words = 'Keep the draft.'
        event = update_registration.question_review_event(first.item, moment, 'nate', 'answer: ' + words)
        answered = replace(first, status='closed', item={**first.item, 'review_log': review_events.encode((event,))})
        update_registration.write_question_record(answered)
        self.assertEqual(update_registration.read_question_record(first.path, first.owner).status, 'closed')
        previous, = the_list.exchange_history(key)
        self.assertIs(previous.answer, list_exchange.QuestionWithoutAnswer.OPEN)

        _ = self.reopen_legacy_refusal(first)
        initial, current = the_list.exchange_history(key)
        assert isinstance(initial.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(initial.answer.text, words)
        self.assertEqual(initial.question, previous.question)
        self.assertIs(current.answer, list_exchange.QuestionWithoutAnswer.OPEN)

    @legacy_question_store()
    def test_reopen_recovers_the_source_answer_without_a_prior_studio_item(self) -> None:
        with patch.object(answer_sources, 'file_saved_question', return_value=None):
            first = self.file_refusal(self.fixture.unit, 'first')
        key = review_items.question_record_key(first)
        self.assertEqual(the_list.exchange_history(key), ())
        words = 'Keep the draft.'
        event = update_registration.question_review_event(first.item, datetime.now(user_zone()), 'nate',
                                                          'answer: ' + words)
        answered = replace(first, status='closed', item={**first.item, 'review_log': review_events.encode((event,))})
        update_registration.write_question_record(answered)

        _ = self.reopen_legacy_refusal(first)

        initial, current = the_list.exchange_history(key)
        self.assertEqual(initial.exchange_id, 'initial')
        self.assertEqual(initial.question, first.item.get('question', ''))
        self.assertEqual(initial.answer, list_exchange.ExchangeAnswer(words, event.time,
                                                                      list_exchange.AnswerRead.NOT_TRACKED))
        self.assertIs(current.answer, list_exchange.QuestionWithoutAnswer.OPEN)

    @legacy_question_store()
    def test_list_withdrawal_closes_the_reopened_refusal_and_keeps_the_first_answer(self) -> None:
        unit = self.fixture.unit
        moment = datetime.now(user_zone())
        first = self.file_refusal(unit, 'first')
        key = review_items.question_record_key(first)
        snapshot = review_page.build_snapshot(self.root)
        _ = review_page.submit(self.root, self.refusal_answer(snapshot, key, 'Keep the draft.'),
                               self.status, snapshot=snapshot)
        reopened = self.reopen_legacy_refusal(first)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        words = 'The unit no longer needs an answer.'
        with patch.object(the_list, 'now', return_value=moment + timedelta(minutes=1)):
            closed = the_list.close(destination.keeper, f'L{destination.number}', words, source=unit.name,
                                    assigned_to=the_list.ListCloseCaller(unit, False))
            retried = the_list.close(destination.keeper, closed.id, words, source=unit.name,
                                     assigned_to=the_list.ListCloseCaller(unit, False))
        source = update_registration.read_question_record(reopened.path, reopened.owner)
        self.assertEqual(source.status, 'closed')
        withdrawal = update_registration.list_question_withdrawal(source)
        assert isinstance(withdrawal, update_registration.ListQuestionWithdrawal)
        self.assertEqual(withdrawal.words, words)
        self.assertEqual(closed.state, list_records.ItemState.CLOSED)
        self.assertEqual(retried, closed)
        initial, current = the_list.question_item_exchanges(closed)
        assert isinstance(initial.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(initial.answer.text, 'Keep the draft.')
        self.assertIs(current.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
        self.assertEqual(the_list.confirmed_exchanges(key, destination, (current,)), frozenset({current}))

    @legacy_question_store()
    def test_refiling_an_open_refusal_keeps_a_working_followup(self) -> None:
        unit = self.fixture.unit
        first = self.file_refusal(unit, 'first')
        key = review_items.question_record_key(first)
        snapshot = review_page.build_snapshot(self.root)
        _ = review_page.submit(self.root, self.refusal_answer(snapshot, key, 'Keep the draft.'),
                               self.status, snapshot=snapshot)
        reopened = self.reopen_legacy_refusal(first)
        route = the_list.exchange_reservation(key)
        assert isinstance(route, the_list.ExchangeDestination)
        destination = route.destination
        snapshot = review_page.build_snapshot(self.root)
        body = self.refusal_answer(snapshot, key, 'Which file failed?').replace('outcome=answer', 'outcome=question')
        _ = review_page.submit(self.root, body, self.status, snapshot=snapshot)
        pending = update_registration.read_question_record(reopened.path, reopened.owner)
        self.assertEqual(pending.item.get('followup', {}).get('text'), 'Which file failed?')
        answer_sources.file_saved_question(pending, staff.snapshot())
        waiting = list_records.load(destination.keeper, f'L{destination.number}')
        self.assertIs(waiting.state, list_records.ItemState.WORKING)
        self.assertTrue(the_list.has_open_followup(waiting))
        answer_sources.file_saved_question(pending, staff.snapshot())
        self.assertEqual(list_records.load(destination.keeper, waiting.id), waiting)

    @legacy_question_store()
    def test_refusal_answers_in_the_question_queue_keep_the_reopening_id(self) -> None:
        unit = self.fixture.unit
        words = 'Keep both files.'
        second_id = f'{unit.id}/{unit.current_session}/second'
        def answer(record: update_registration.QuestionRecord) -> change_browser.WaitingQuestion:
            row = staff.snapshot().by_id(record.owner)
            assert row is not None
            question = change_browser.WaitingQuestion(change_browser.question_key(record), row.name, record, row,
                                                      record.owner, unit.id)
            delivery, _ = change_browser.submit_question(question, 'answer', words, self.status)
            self.assertEqual(delivery.recipients, (unit.id,))
            with patch.object(change_page, 'send_to_staff'):
                change_page.deliver(delivery, self.status)
            return question

        first = self.file_refusal(unit, 'first')
        _ = answer(first)
        question = answer(self.reopen_legacy_refusal(first))
        with self.assertRaises(change_page.QuestionAnswerRefused):
            _ = change_browser.submit_question(question, 'answer', words, self.status)
        saved = update_registration.read_question_record(question.record.path, question.owner)
        events = review_events.decode(saved.item.get('review_log', ''))
        answers = [event for event in events if event.words == 'answer: ' + words]
        self.assertEqual([event.feedback_request_id for event in answers], ['', second_id])

    def test_staff_owners_sources_and_log_names_have_role_colors(self) -> None:
        _ = self.question()
        _ = self.investigation(False, kind=investigation.InvestigationKind.BUG)
        snapshot = review_page.build_snapshot(self.root)
        owner_menu = snapshot.render().decode().partition('id="list-owner"')[2].partition('</div>')[0]
        entry = next(entry for entry in snapshot.entries if entry['type'] == review_items.ReviewType.BUG)
        for name, markup in ((entry['ownerName'], entry['ownerHtml']), (entry['sourceName'], entry['sourceHtml'])):
            self.assertIn('class="staff-name"', markup)
            escaped_name = re.escape(html.escape(name, quote=True))
            self.assertRegex(owner_menu, rf'data-owner-name="{escaped_name}"[^>]* aria-pressed="false"'
                                         + rf'[^>]*>{re.escape(markup)} <b>')
        body = ''.join(snapshot.body(item.key).decode() for item in snapshot.records.values())
        self.assertRegex(body, r'data-color-text="role.showrunner"[^>]*>page-owner</span>')
        self.assertRegex(body, r'data-color-text="role.unit-director"[^>]*>builder-unit</span>')
        self.assertNotRegex(body, r'class="staff-name"[^>]*>nate</span>')
        item = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.QUESTION)
        unknown = replace(item, owner=staff.StaffId('nate'), source_unit=staff.StaffId('unknown-source'))
        plain = self.card_details(unknown)
        self.assertIn('Owner: nate · Source: unknown-source</p>', plain)
        entry, = review_page.filter_index([unknown], staff.snapshot())
        self.assertEqual((entry['ownerHtml'], entry['sourceHtml']), ('nate', 'unknown-source'))

    def test_a_named_old_reply_uses_its_ask_id_when_two_asks_have_the_same_words(self) -> None:
        key = self.question()
        path = self.question_path(key)
        record = update_registration.read_question_record(path)
        prompt, reply = 'Which layout fits?', 'The wide layout fits.'
        stamp = datetime.now(user_zone())
        events = (
            review_events.ReviewLog(stamp, 'nate', 'question: ' + prompt),
            review_events.ReviewLog(stamp + timedelta(minutes=1), 'nate', 'question: ' + prompt, 'newer'),
            review_events.ReviewLog(stamp + timedelta(minutes=2), record.asker, 'Answer: ' + reply),
        )
        record.item['followups'] = [update_registration.FollowupExchange(followup=prompt, reply=reply, question_id='earlier')]
        record.item['reply_log_positions'] = {'0': 2}
        for ask_id in ('', 'earlier'):
            with self.subTest(ask_id=ask_id):
                record.item['review_log'] = review_events.encode((replace(events[0], feedback_request_id=ask_id), *events[1:]))
                update_registration.write_question_record(record)
                snapshot = review_page.build_snapshot(self.root)
                log = snapshot.records[key].log
                earlier, newer = change_page.native_asks(log)
                answer, = (index for index, event in enumerate(log) if event.words == 'Answer: ' + reply)
                indices = [int(match[1]) for match in re.finditer(rb'data-log-index="(\d+)"', snapshot.body(key))]
                shown = [index for index in indices if index in (earlier, newer, answer)]
                self.assertEqual(shown, [newer, earlier, answer])

    def test_legacy_question_names_the_answer_relay_in_both_views(self) -> None:
        self.fixture.start_review_server()
        asker = fixture_member('producer', name='question-asker')
        key = self.fixture.file_user_question(asker=asker)
        snapshot = review_page.build_snapshot(self.root)
        review = snapshot.body(key).decode()
        browser = self.fixture.browser('questions')[2]
        for page in (review, browser):
            answer = re.search(r'<button [^>]*data-send-receiver="([^"]+)"[^>]*value="answer"', page)
            assert answer is not None
            self.assertEqual(html.unescape(answer[1]), asker.name)
        delivery, _ = review_page.submit(self.root, self.card_body(snapshot, key, 'answer', 'Use wide cards.'),
                                         self.status, snapshot=snapshot)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (asker.id,))

        renamed_key = self.fixture.file_user_question('Check feedback after an owner rename', asker=asker)
        initial = review_page.build_snapshot(self.root)
        original = self.card_body(initial, renamed_key, 'feedback', 'Keep this draft.')
        members = staff.snapshot()
        retained_question = initial.records[renamed_key]
        owner = members.by_id(retained_question.owner)
        assert owner is not None
        old_revision = review_page.record_revision(retained_question, initial.assets, members)
        renamed = staff.rename(owner.id, 'renamed-page-owner')
        new_revision = review_page.record_revision(retained_question, initial.assets, staff.snapshot())
        self.assertNotEqual(old_revision, new_revision)
        refreshed = review_page.build_snapshot(self.root)
        with self.assertRaisesRegex(review_items.ReviewRecordChanged, review_page.REVIEW_REVISION_CHANGED):
            _ = review_page.submit(self.root, original, self.status, snapshot=refreshed)
        current = self.card_body(refreshed, renamed_key, 'feedback', 'Keep this draft.')
        delivery, _ = review_page.submit(self.root, current+'&'+urlencode({'receiver': renamed.name}),
                                         self.status, snapshot=refreshed)
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (renamed.id,))
        self.assertIn('Keep this draft.', delivery.message)
        _ = staff.rename(owner.id, owner.name)

        moved_key = self.fixture.file_user_question('Check the relay after a move')
        queue_key = self.fixture.file_user_question('Check the Changes queue after a move')
        path, forms, _ = self.fixture.browser('questions')
        browser = change_browser.page_at(self.root, path+'?type=questions')
        old_queue = self.fixture.browser_fields(forms, queue_key, 'answer', 'Keep this queue draft.')
        initial = review_page.build_snapshot(self.root)
        original = self.card_body(initial, moved_key, 'answer', 'Keep these words.')
        source = initial.records[moved_key].source
        assert isinstance(source, review_items.QuestionSource)
        retained = source.record.path.read_bytes()
        destination = self.fixture.temporary/'destination.md'
        _ = destination.write_text(self.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), destination))
        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(runner.id))
        refreshed = review_page.build_snapshot(self.root)
        self.assertEqual(initial.records[moved_key], refreshed.records[moved_key])
        with self.assertRaisesRegex(review_items.ReviewRecordChanged, review_page.REVIEW_REVISION_CHANGED):
            _ = review_page.submit(self.root, original, self.status, snapshot=refreshed)
        self.assertEqual(source.record.path.read_bytes(), retained)
        markup = refreshed.body(moved_key).decode()
        answer = re.search(r'<button [^>]*data-send-receiver="([^"]+)"[^>]*value="answer"', markup)
        assert answer is not None
        shown = html.unescape(answer[1])
        self.assertEqual(shown, runner.name)
        current = self.card_body(refreshed, moved_key, 'answer', 'Keep these words.')
        identities = update_registration.QuestionStaff.read()
        scope = update_registration.question_scope(source.record.owner, identities.record)
        original_relay = change_browser.question_relay(source.record, scope, identities)
        next_relay = update_registration.AnswerRelay('The relay moved again.', asker.id)
        with patch.object(change_browser, 'question_relay', side_effect=(original_relay, next_relay)) as route:
            delivery, _ = review_page.submit(self.root, current+'&'+urlencode({'receiver': shown}),
                                             self.status, snapshot=refreshed)
        route.assert_called_once()
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (runner.id,))
        self.assertIn('Keep these words.', delivery.message)

        without_revision = {key: value for key, value in old_queue.items() if key != 'question_revision'}
        for name, fields in (('stale revision', old_queue), ('missing revision', without_revision)):
            with self.subTest(form=name):
                refusal = self.fixture.http_request(path, fields)
                self.assertEqual(refusal.status, 409, refusal.body)
                self.assertIn('This item changed', refusal.body)
        _, forms, _ = self.fixture.browser('questions')
        queue = self.fixture.browser_fields(forms, queue_key, 'answer', 'Keep this queue draft.')
        with patch.object(update_registration, 'answer_relay', side_effect=(original_relay, next_relay)) as route:
            delivery, _ = change_browser.submit(browser, urlencode(queue), self.status)
        route.assert_called_once()
        assert isinstance(delivery, change_page.MessageDelivery)
        self.assertEqual(delivery.recipients, (runner.id,))
        self.assertIn('Keep this queue draft.', delivery.message)

    def test_sent_rows_keep_native_types_and_reopen_only_questions(self) -> None:
        owner = self.ready_submission_recipient()
        _ = fixture_member('producer', name='morty')
        doc = self.fixture.temporary / 'producer.md'
        proposals = doc.parent / 'producer-proposals'
        _ = doc.write_text(f'# Producer\n- **Proposals:** {proposals}\n')
        producer = fixture_member('producer', name='producer', doc=staff.LiveDoc(local_machine(), doc))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        initial = cache.get()
        cases = ((new_item_dialog.SubmissionKind.QUESTION, owner, review_items.ReviewType.QUESTION),
                 (new_item_dialog.SubmissionKind.PROPOSAL, producer, review_items.ReviewType.PROPOSAL),
                 (new_item_dialog.SubmissionKind.INVESTIGATION, owner, review_items.ReviewType.INVESTIGATION),
                 (new_item_dialog.SubmissionKind.BUG, owner, review_items.ReviewType.BUG))
        published: list[review_page.PublishedSubmission] = []
        for kind, recipient, review_type in cases:
            with self.subTest(kind=kind):
                request = self.submission_request(kind, recipient.id)
                if kind == new_item_dialog.SubmissionKind.QUESTION:
                    with patch.object(record_store, "list_keeper", return_value=None):
                        created = cache.create_submission(request)
                else:
                    created = cache.create_submission(request)
                published.append(created)
                snapshot = cache.get()
                row = snapshot.records[created.key]
                self.assertEqual((row.state, row.type, row.owner), (review_items.ReviewState.WAITING, review_type, recipient.id))
                self.assertEqual(review_items.source_path(row), created.saved.path)
                self.assertIn(created.saved.path.parent, snapshot.source_stamps)
                entries = {entry['key']: entry for entry in unpack_index(review_page.index_json(snapshot.entries))}
                if review_type in review_items.INVESTIGATION_TYPES or review_type == review_items.ReviewType.PROPOSAL:
                    self.assertNotIn(created.key, entries)
                else:
                    self.assertEqual(entries[created.key].get('waitingWhy'), f'{recipient.name} answers this')
                self.assertNotIn(created.saved.details.reply_exchange.encode(), retained_body(snapshot, created.key))
                self.assertNotIn(created.saved.key.encode(), snapshot.index_response())
                self.assertNotIn(created.key, initial.records)
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual([item.key for item in review_items.read(
            self.root, kinds=(review_items.ReviewType.BUG,))], [published[-1].key])
        self.assertIn(proposals, snapshot.source_stamps)
        for created in published:
            with self.subTest(key=created.key):
                self.assertEqual(snapshot.records[created.key], cache.get().records[created.key])
                self.assertNotIn(created.key, {item.key for item in review_items.read_open(self.root)})
                with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
                    if review_submissions.list_place(created.saved.key) is None:
                        # The Question and the Proposal have no List item, so the fault does not stop the answer.
                        self.assertIn(created, published[:2])
                        self.assertTrue(review_submissions.answer(created.saved.key, 'The check passed.', created.saved.owner))
                    else:
                        with self.assertRaisesRegex(new_item_answer.AnswerNotOnList, "The List save failed."):
                            _ = review_submissions.answer(created.saved.key, 'The check passed.', created.saved.owner)
        open_keys = {item.key for item in review_items.read_open(self.root)}
        new_keys = {item.key for item in published}
        self.assertEqual(open_keys & new_keys, {item.key for item in published[:2]})
        self.assertEqual(review_items.investigations(self.fixture.production, staff.snapshot()), 0)
        reopened = review_page.build_snapshot(self.root)
        visible = {entry['key'] for entry in reopened.entries}
        self.assertEqual(visible & new_keys, {published[0].key})
        self.assertEqual([reopened.records[created.key].type for created in published],
                         [review_items.ReviewType.RESPONSE, *[case[2] for case in cases[1:]]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    @patch.object(record_store, "list_keeper", new=Mock(return_value=None))
    def test_old_review_tab_refreshes_a_response_as_a_question(self) -> None:
        owner = self.ready_submission_recipient()
        request = self.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id)
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        created = cache.create_submission(request)
        before = cache.get().render(show='all').decode()
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            self.assertTrue(review_submissions.answer(created.saved.key, 'Use the wide layout.', created.saved.owner))
        fresh = review_page.build_snapshot(self.root)
        self.assertEqual(fresh.records[created.key].type, review_items.ReviewType.RESPONSE)

        old_sources = Path(__file__).with_name('fixtures') / 'old_commits' / 'eb6e3239d'
        source = (old_sources / 'review_page.py.fixture').read_text(encoding='utf-8')
        start = '(reviewPlace => {'
        shared_script = review_page.SCRIPT.split(start, 1)[0]
        old_script = start + source.split("r'''"+start, 1)[1].rsplit("''')", 1)[0]
        old_table_source = (old_sources / 'record_table.py.fixture').read_text(encoding='utf-8')
        old_table = old_table_source.split("SCRIPT = r'''", 1)[1].split("'''\n", 1)[0]
        # Use the controls and table code that an open tab retains.
        before = re.sub(r'<button [^>]*id="filter-type-response"[^>]*>.*?</button>', '', before, count=1)

        def old_chip(match: re.Match[str]) -> str:
            tag, group, value = match[0], match[1], match[2]
            saved_value = '' if value == 'all' and group != 'show' else value.removeprefix('staff:')
            return tag.replace(f'data-filter-value="{value}"', f'data-{group}-chip="{saved_value}"')

        before = re.sub(r'<button [^>]*id="filter-(type|show|owner)-[^"]*" data-filter-value="([^"]+)"',
                        old_chip, before)
        before = re.sub(r' data-filter-row="(?:type|show|owner)"', '', before)
        markup = before.replace(review_page.SCRIPT, shared_script+'{\n'+old_table+old_script+'\n}', 1)
        setup = r'''<script>
const nextReview=SNAPSHOT, responseKey=KEY, nativeFetch=fetch;
window.fetch=(url,options)=>{
 const params=new URL(url,location.href).searchParams;
 if(params.has('index') || (params.has('version') && !params.has('body')))
  return Promise.resolve(Response.json(nextReview));
 return nativeFetch(url,options);
};
</script>'''.replace('SNAPSHOT', fresh.index_response().decode()).replace('KEY', json.dumps(created.key))
        probe = r'''<script>(async()=>{
 const review=document.querySelector('[data-review]'), failures=[];
 const row=()=>review.querySelector('[data-key="'+CSS.escape(responseKey)+'"]');
 const questions=review.querySelector('#filter-type-question');
 questions.click();
 review.querySelector('#filter-show-all').click();
 if(row()?.dataset.state!=='Waiting') failures.push('The old tab shows the Waiting Question.');
 const refreshed=new Promise(resolve=>review.addEventListener('review-refreshed',resolve,{once:true}));
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await refreshed;
 if(review.dataset.version!==nextReview.version || row()?.dataset.state!=='Open' || row()?.dataset.type!=='question')
  failures.push('The old tab refreshes the Response as an Open Question.');
 if(questions.getAttribute('aria-pressed')!=='true') failures.push('The old tab keeps the Questions filter.');
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        markup = markup.replace('<head>', '<head>'+setup, 1).replace('</body>', probe+'</body>', 1)
        self.assertEqual(self.firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_response_card_opens_a_legacy_link_and_keeps_the_filters_on_submit(self) -> None:
        owner = self.ready_submission_recipient()
        request = replace(self.submission_request(new_item_dialog.SubmissionKind.QUESTION, owner.id),
                          words='Which layout should I use?')
        with legacy_question_store():
            saved = review_submissions.submit(request)
        with patch.object(the_list, "file_exchanges", side_effect=OSError("The List save failed.")):
            self.assertTrue(review_submissions.answer(saved.key, 'Use the wide layout.', saved.owner))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        initial = cache.get()
        source = browser_pages(initial, ('open',))['open']
        key = f'question/{owner.id}/{saved.path.name}'
        followup = cache.save(self.card_body(initial, key, 'question', 'Can I use it on a phone?'), self.status)
        assert isinstance(followup.item, review_items.ReviewItem)
        assert isinstance(followup.detail, review_page.ConfirmedReviewDetail)
        result = {'answer': followup.answer, 'words_saved': followup.words_saved, 'state': followup.item.state,
                  'type': followup.item.type, 'later': 0, 'detail_html': followup.detail.body}
        followup_reply = json.dumps(result).replace('</', '<\\/')
        for action, state in (('read', 'Done'), ('question', 'Waiting')):
            with self.subTest(action=action):
                save_reply = followup_reply if action == 'question' else json.dumps(
                    {'answer': 'saved', 'words_saved': False, 'state': state, 'type': 'response', 'later': 0})
                self.check_card_motion(source, 'const action='+json.dumps(action)+',saveReply='+save_reply+r""";
 const chip=(name,value)=>document.querySelector('[data-filter-row="'+name+'"] [data-filter-value="'+
  (name==='owner' && value ? CSS.escape(staffChipValue(value)) : value || 'all')+'"]');
 const selected=name=>document.querySelector('[data-filter-row="'+name+'"] [data-filter-value][aria-pressed="true"]');
 const responses=chip('type','response');
 check(responses.hidden && chip('type','question').hidden,
  'Review hides the legacy types until a link selects one.');
 const row=rows().find(item=>item.dataset.type==='response');
 history.replaceState(null,'','#'+new URLSearchParams({type:'response',show:'Validating',item:row.dataset.key}));
 dispatchEvent(new HashChangeEvent('hashchange'));
 check(selected('type')===responses && !responses.hidden && chip('type','question').hidden &&
  responses.textContent.trim()==='Answers 1',
  'The legacy link selects Answers and shows a count of one.');
 check(!chip('show','Validating') && chip('show','Done')?.querySelector('b').textContent==='0' &&
  selected('show')===chip('show','open'),
  'Answers starts in Open with a Done count.');
 check(selected('show')===chip('show','open') && !chip('show','Waiting') &&
  recordIsOpen(row),
  'The saved Response link opens the card under Open.');
 row.querySelector('.list-toggle').click();
 chip('owner',row.dataset.owner).click();
 const show=action==='question' ? 'open' : 'all';
 chip('show',show).click();
 const words=document.querySelector('#list-search');
 words.value='which layout';words.dispatchEvent(new Event('input',{bubbles:true}));
 document.querySelector('[data-sort="3"]').click();
 const place=()=>{
  const params=new URLSearchParams(location.hash.slice(1));
  for(const field of ['item','item-kind','linked','reveal']) params.delete(field);
  return params.toString();
 };
 const form=await openCard(rows().find(item=>item.dataset.key===row.dataset.key));
 const before=place(),card=form.closest('.review-panel');
 check(card.querySelector('[data-review-body]').textContent.includes('Which layout should I use?') &&
  card.querySelector('.response-answer h3').textContent==='Answer from page-owner' &&
  card.querySelector('.response-answer time')?.dateTime &&
  card.querySelector('.response-answer').textContent.includes('Use the wide layout.'),
  'The Response shows the question, answer, owner and answer time.');
 check(card.querySelector('.list-log').textContent.includes('Answered — page-owner') && !card.querySelector('.review-source'),
  'The Response log names the owner.');
 check([...form.querySelectorAll('.review-action-group')].map(group=>group.textContent.trim()).join('|')===
  'Closes the itemGot it|Sends to page-ownerAsk a follow-up' && form.elements.feedback.labels[0].textContent==='Your words',
  'The Response shows both labeled actions and Your words.');
 check(form.querySelector('.review-action-group:last-child [data-color-text="role.showrunner"]')?.textContent==='page-owner',
  'The Response action heading shows the showrunner color.');
 check(form.elements.feedback.placeholder==='Got it sends your words and closes the item. Ask a follow-up sends a question.',
  'The placeholder explains both actions.');
 const data=new URLSearchParams({outcome:'read'});
 check(sendActionReceiver(form,data)===null,'Got it without words has no receiver.');
 data.set('feedback','Thank you.');
 check(sendActionReceiver(form,data)==='page-owner','Got it with words names the owner.');
 const id=recordFromDetail(form).dataset.key;
 if(action==='question'){
  form.elements.feedback.value='Can I use it on a phone?';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 }
 form.requestSubmit(form.querySelector('[value="'+action+'"]'));
 const motion=copy(id)?.getAnimations()[0];
 if(!motion || !posts.has(row.dataset.key)) throw new Error('The Response save must start the fade.');
 posts.get(row.dataset.key)(Response.json(saveReply));
 motion.finish();
 const settled=await frameUntil(()=>{
  const row=rows().find(item=>item.dataset.key===id);
  return action==='question' ? row?.dataset.state==='Waiting' : !row;
 });
 const current=rows().find(item=>item.dataset.key===id);
 check(postCount===1 && settled,
  'A follow-up stays under Answers in Open. Got it removes the row. '+
  JSON.stringify({postCount,present:Boolean(current),state:current?.dataset.state}));
 check(place()===before && filterControl.ownerId(selected('owner'))===row.dataset.owner &&
  selected('type')===responses && selected('show')===chip('show',show) && words.value==='which layout',
  'The Response submit keeps each filter and the sort. '+JSON.stringify({
   before,after:place(),owner:filterControl.ownerId(selected('owner')),expectedOwner:row.dataset.owner,
   type:selected('type').dataset.filterValue,show:selected('show').dataset.filterValue,words:words.value}));
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_retry_hides_the_source_failure_until_the_read_fails(self) -> None:
        markup = browser_markup(self.root).replace(
            '<ul data-review-source-notices hidden></ul>', '<ul data-review-source-notices><li>Source unavailable.</li></ul>'
        ).replace('data-retry-review-read hidden', 'data-retry-review-read')
        self.assertEqual(source_retry_results(markup), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_response_followup_hides_the_card_before_undo_shows(self) -> None:
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=30\n')
        owner = self.ready_submission_recipient()
        _ = self.file_response(owner.id)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,posts,until}=fixtureUndo(),failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const respond=window.fetch;
 let releaseHold,releaseUndo;
 window.fetch=(url,options)=>{
  if(String(url).endsWith('/undo')) return new Promise(resolve=>{releaseUndo=()=>resolve(respond(url,options));});
  if(options?.method==='POST')
   return new Promise(resolve=>{releaseHold=()=>resolve(respond(url,options));});
  return respond(url,options);
 };
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  const row=()=>document.querySelector('[data-list-item][data-type="response"]');
  row().querySelector('.list-toggle').click();
  const form=await readyReviewCard(row());
  const words='Can I use it on a phone?';
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="question"]'));
  await until(()=>releaseHold,'The follow-up did not request a hold.');
  check(!row(),'The Response leaves before the hold reply.');
  releaseHold();
  const toast=()=>window.top.document.querySelector('[data-send-undo]');
  await until(()=>toast()?.querySelector('button'),'The follow-up Undo toast did not show.');
  check(!row() && toast().querySelector('span').textContent==='Sent to page-owner.',
   'The response leaves the table when the toast names the owner.');
  check(toast().getAnimations().some(animation=>animation.effect.getKeyframes().at(-1).opacity==='0'),
   'The toast fades out.');
  toast().querySelector('button').click();
  check(releaseUndo && row() && recordIsOpen(row()),'Undo must restore the Response before the reply.');
  releaseUndo();
  await until(()=>recordIsOpen(row()) && !toast(),'Undo did not return the Response.');
  const restored=await readyReviewCard(row());
  check(restored.elements.feedback.value===words && posts.length===1 && posts[0].get('outcome')==='question',
   'Undo restores the draft and sends no second follow-up.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_response_delivery_failure_keeps_the_card_and_words(self) -> None:
        self.check_response_delivery_failure(lost=False)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_lost_response_delivery_failure_keeps_the_card_words_and_retry(self) -> None:
        self.check_response_delivery_failure(lost=True)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_words_require_explicit_save_confirmation(self) -> None:
        self.use_legacy_change_index()
        ready = self.legacy_investigation(kind=InvestigationKind.BUG)
        investigation_key = f'investigation/{ready.owner}/{ready.id}'
        question = self.question()
        change = self.change_with_unread_answer()
        markup = browser_markup(self.root)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[];
 const {key,action,words,result,expected}=CASE,content=document.querySelector('[data-review]');
 const fetchPage=window.fetch;
 window.fetch=(url,options)=>{
  if(options?.method==='POST') return Promise.resolve(Response.json(result));
  const query=new URL(url,location.href).searchParams;
  if(query.get('version')==='1')
   return Promise.resolve(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}));
  return fetchPage(url,options);
 };
 try{
  const row=content.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row),field=form.elements.feedback;
  field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));
  const button=form.querySelector('[value="'+action+'"]');
  if(!button) throw new Error('The action is missing.');
  if(action==='answer'){
   field.value='  ';field.dispatchEvent(new Event('input',{bubbles:true}));
   if(!button.disabled) failures.push('Blank words must disable Answer.');
   field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));
   if(button.disabled) failures.push('Words must enable Answer.');
  }
  form.requestSubmit(button);
  const newer='These words came later.';
  if(expected==='newer'){
   field.value=newer;
   field.dispatchEvent(new Event('input',{bubbles:true}));
  }
  await until(()=>!form.dataset.sending,'The save did not finish.');
  const copy=()=>content.querySelector('[data-unsaved-review-key="'+CSS.escape(key)+'"] textarea');
  if(expected==='retained') await until(copy,'The acknowledgement did not show the draft after the fade.');
  if(expected==='cleared' && (field.value || copy()))
   failures.push('The confirmed words clear from the field and the notice.');
  if(result.applied===false && expected==='cleared'){
   const saved=()=>content.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
   await until(()=>saved() && !recordIsOpen(saved()),'The card must close after its words are saved.');
   saved().querySelector('.list-toggle').click();
   const next=await readyReviewCard(saved());
   if(next.elements.feedback.value) failures.push('The reopened card must have no words.');
   next.elements.feedback.value=newer;
   next.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
   if(next.querySelector('[value="'+action+'"]').disabled) failures.push('The card must accept another answer.');
  }else if(result.applied===false){
   await until(()=>field.isConnected && field.getClientRects().length,'The card must stay open.');
   if(expected==='newer' && (field.value!==newer || reviewDraftWords(key)!==newer))
    failures.push('The newer draft must stay.');
  }
  if(expected==='retained' && copy()?.value!==words)
   failures.push('The acknowledgement leaves the words in the notice.');
  if(expected==='unconfirmed' && (!field.isConnected || field.value!==words ||
    form.querySelector('[data-send-status]').textContent))
   failures.push('A missing or invalid confirmation keeps the form and its words.');
  if(expected==='unconfirmed' && content.querySelector('[data-hidden-action-status]').textContent)
   failures.push('A missing confirmation must leave the line above the rows empty.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        for key, action, words, fields, expected in (
            (investigation_key, 'read', 'The repair passed.', {'words_saved': True}, 'cleared'),
            (question, 'answer', 'marked read', {'words_saved': True}, 'cleared'),
            (change, 'read', 'Keep this draft.', {'words_saved': False, 'state': 'Open'}, 'retained'),
            (question, 'answer', 'Keep this row.', {'applied': False, 'words_saved': True}, 'cleared'),
            (question, 'answer', 'First answer.', {'applied': False, 'words_saved': True}, 'newer'),
            (question, 'answer', 'Still unsent.', {'applied': False, 'words_saved': False}, 'unconfirmed'),
            (question, 'answer', 'Keep this answer.', {'answer': 'Keep this answer.'}, 'unconfirmed'),
            (question, 'answer', 'Keep this reply.', {'answer': 'Keep this reply.', 'words_saved': 'true'}, 'unconfirmed'),
        ):
            with self.subTest(key=key, fields=fields, expected=expected):
                result = {'answer': 'marked read', 'detail_closed': True, 'state': 'Done', **fields}
                case = dict(key=key, action=action, words=words, result=result, expected=expected)
                page = markup.replace('</body>', probe.replace('CASE', json.dumps(case))+'</body>')
                self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_refresh_keeps_unsent_words_when_a_response_disappears(self) -> None:
        owner = self.ready_submission_recipient()
        _ = self.file_response(owner.id)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[];
 const content=document.querySelector('[data-review]');
 const row=content.querySelector('[data-list-item][data-type="response"]');
 const index=JSON.parse(content.querySelector('[data-review-index]').textContent);
 const fresh={version:'after-close',index:{...index,r:index.r.filter(entry=>entry[0]!==row.dataset.key)},
  facts:pageRefreshFacts()};
 try{
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row),words='These words are still unsent.';
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  window.fetch=(url,options)=>{
   const query=new URL(url,location.href).searchParams;
   if(query.has('index') || query.get('version')==='1') return Promise.resolve(Response.json(fresh));
   return realFetch(url,options);
  };
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await until(()=>content.dataset.version===fresh.version,'The index did not refresh.');
  const current=()=>content.querySelector('[data-list-item][data-type="response"]');
  const field=()=>recordDetails(current()).querySelector('textarea[name="feedback"]');
  if(!recordIsOpen(current()) || field().value!==words || content.querySelector('.review-drafts'))
   failures.push('Keep the words in the open card.');
  current().querySelector('.list-toggle').click();
  await nextFrame(2);
  if(!current() || current().hidden) failures.push('Keep the collapsed row.');
  current().querySelector('.list-toggle').click();
  const reopened=await readyReviewCard(current());
  if(reopened.elements.feedback.value!==words) failures.push('Restore the draft.');
  field().value='';
  field().dispatchEvent(new Event('input',{bubbles:true}));
  await until(()=>!current(),'Delete the empty row.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_collapsed_draft_survives_refresh_closure_filter_and_reload(self) -> None:
        self.use_legacy_change_index()
        markup = browser_markup(self.root)
        setup = """
if(parent.closedDraft){
 const source=document.querySelector('[data-review-index]');
 source.textContent=JSON.stringify(parent.closedDraft);
}
"""
        markup = markup.replace('let index=readIndex', setup+'let index=readIndex')
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[],key='page-owner/C1',words='Check again.';
 const content=document.querySelector('[data-review]');
 const row=()=>content.querySelector('[data-list-item][data-key="'+key+'"]');
 try{
  if(!parent.closedDraft){
   row().querySelector('.list-toggle').click();
   const form=await readyReviewCard(row());
   form.elements.feedback.value=words;
   form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
   row().querySelector('.list-toggle').click();
   const snapshot=JSON.parse(content.querySelector('[data-review-index]').textContent);
   for(const version of ['still-open','closed']){
    if(version==='closed') snapshot.r=snapshot.r.filter(item=>item[0]!==key);
    window.fetch=async()=>Response.json({version,index:snapshot,facts:pageRefreshFacts()});
    dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
    await until(()=>content.dataset.version===version,'Missing refresh '+version);
   }
   parent.closedDraft=snapshot;
   history.replaceState(null,'','#filter-key=page-owner%2FC2');
   location.reload();
   return;
  }
  await until(()=>row()?.getClientRects().length,'The link filter hid the draft.');
  row().querySelector('.list-toggle').click();
  const restored=await readyReviewCard(row());
  if(restored.elements.feedback.value!==words || restored.querySelector('[value="works"]').disabled)
   failures.push('Restore the editable words and the action.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_reload_follows_the_pending_review_save(self) -> None:
        self.use_legacy_change_index()
        markup = browser_markup(self.root)
        transport = r"""
const originalFetch=window.fetch;
window.fetch=async(url,options)=>{
 if(String(url).endsWith('/confirm')) return Response.json({});
 if(options?.method!=='POST' || url==='/results') return originalFetch(url,options);
 if(!new URLSearchParams(options.body).has('feedback')) return Response.json({});
 const id=new Headers(options.headers).get('X-Undo-Request');
 (parent.ids ??= []).push(id);
 return new Promise(resolve=>{
  window.completeSave=refuse=>resolve(refuse===true ? Response.json({reason:'Try another layout.'},{status:400}) :
   refuse ? Response.json({answer:'saved',words_saved:false}) :
   Response.json({answer:'saved',words_saved:true,detail_closed:true}));
 });
};
"""
        markup = markup.replace('const fixtureFetch=fetch', transport+'const fixtureFetch=fetch')
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[],words='Only once.';
 window.fetch=realFetch;
 try{
  const row=()=>document.querySelector('[data-list-item][data-key="page-owner/C1"]');
  if(!recordIsOpen(row())) row().querySelector('.list-toggle').click();
  const form=await readyReviewCard(row()),send=form.querySelector('[value="works"]');
  if(!parent.ids){
   form.elements.feedback.value=words;
   form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
   form.requestSubmit(send);
   await until(()=>window.completeSave,'The first save did not start.');
   location.reload();
   return;
  }
  if(send.disabled || form.elements.feedback.value) failures.push('Open an empty editor while the outbox sends.');
  await until(()=>window.completeSave,'The outbox did not resume.');
  const newer=NEWER;
  if(newer){
   form.elements.feedback.value=newer;
   form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  }
  const refuse=REFUSE;
  window.completeSave(refuse);
  if(refuse){
   await until(()=>form.elements.feedback.value.includes(words),'The refused words did not return.');
   if(form.elements.feedback.value!==(newer?newer+'\n\n':'')+words || send.disabled)
    failures.push('Keep both drafts in order.');
   if(form.querySelector('[data-send-status]').textContent!==(refuse===true?'Try another layout.':'The server response is unreadable.'))
    failures.push('Show the refusal.');
  }else if(newer){
   await until(()=>!JSON.stringify(sessionStorage).includes(words),'The sent words remain in storage.');
   await until(()=>send.isConnected && !send.disabled,'The edited card cannot send after recovery.');
   if(form.elements.feedback.value!==newer || !JSON.stringify(sessionStorage).includes(newer))
    failures.push('Keep the new words in the editor and storage.');
  }else await until(()=>!row() || !recordIsOpen(row()),'The saved card stayed open.');
  if(parent.ids.length!==2 || !parent.ids[0] || parent.ids[0]!==parent.ids[1]) failures.push('Keep one request ID. '+JSON.stringify(parent.ids));
  if(!refuse && JSON.stringify(sessionStorage).includes(words)) failures.push('The saved draft remains in storage.');
  if(newer && !refuse){
   form.requestSubmit(send);
   await until(()=>parent.ids.length===3,'The newer words cannot send.');
   if(parent.ids[2]===parent.ids[0]) failures.push('The newer words need a separate request.');
   window.completeSave(false);
  }
 }catch(error){failures.push(String(error));}
 await originalFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        for newer, refuse in (*product(('', 'Send these new words.'), (False, True)), ('', 'unsaved')):
            with self.subTest(newer=newer, refuse=refuse):
                script = probe.replace('NEWER', json.dumps(newer)).replace('REFUSE', json.dumps(refuse))
                self.assertEqual(firefox_probe_results(markup.replace('</body>', script+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_missing_response_shows_the_refusal_with_a_copy_of_the_words(self) -> None:
        owner = self.ready_submission_recipient()
        _ = self.file_response(owner.id)
        markup = browser_markup(self.root)
        probe = r"""<script>
(async()=>{
 const realFetch=window.fetch,failures=[],content=document.querySelector('[data-review]');
 const reason='This item is already Done.',empty={version:'after-close',index:{n:[],r:[]},facts:pageRefreshFacts()};
 window.fetch=(url,options)=>{
  if(options?.method==='POST') return Promise.resolve(Response.json({reason},{status:409}));
  const query=new URL(url,location.href).searchParams;
  if(query.get('version')==='1' || query.has('index')) return Promise.resolve(Response.json(empty));
  return realFetch(url,options);
 };
 try{
  const row=content.querySelector('[data-list-item][data-type="response"]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row),words='Keep these words.\nAnd this second line.';
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="read"]'));
  const end=performance.now()+8000;
  while(content.dataset.version!==empty.version && performance.now()<end) await nextFrame();
  const current=content.querySelector('[data-list-item][data-type="response"]');
  const draft=recordDetails(current)?.querySelector('textarea[name="feedback"]');
  if(!draft?.getClientRects().length || draft.readOnly || draft.value!==words ||
     !content.textContent.includes(reason)) failures.push('Keep the refusal and editable words on the card.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(markup.replace('</body>', probe+'</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_refused_response_shows_its_words_while_another_card_is_open(self) -> None:
        self.check_response_refusal_notice(retry=False)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_confirmed_response_retry_removes_the_refusal_notice(self) -> None:
        self.check_response_refusal_notice(retry=True)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_shows_the_alert_on_the_card_line(self) -> None:
        self.check_not_saved_list(r"""
  const pageFetch=window.fetch;
  window.fetch=(url,options)=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) : pageFetch(url,options);
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  const failedAttempt='b'.repeat(32);
  refuse(0,400,'Review refused the save.',failedAttempt);
  await until(()=>filings.length===1 && entry(key),'The refusal did not reach the list.');
  check(noAlert(),'Keep the status empty before the report.');
  check(filings[0].body.get('failure_attempt')===failedAttempt,'Use the attempt from the refusal.');
  const text='Save failed at 7:30 AM; sent to save-holder';
  filings[0].respond(Response.json({outcome:'refused',save_fault:text}));
  await until(()=>!reviewSaveReports.active,'The report did not finish.');
  check(noAlert() && visibleReason('Review refused the save.'),'Show the refusal without the holder alert.');
  check(!content.querySelector('.review-drafts'),'The card has no drawer.');
  check(currentForm(key).elements.feedback.value===words,'Keep the submitted words.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_shows_only_not_saved_when_the_alert_fails(self) -> None:
        self.check_not_saved_list(r"""
  const pageFetch=window.fetch;
  window.fetch=(url,options)=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) : pageFetch(url,options);
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  refuse(0,400,'The first save was refused.','b'.repeat(32));
  await until(()=>filings.length===1,'The first report is missing.');
  filings[0].respond(Response.json({outcome:'refused',save_fault:'Save failed at 7:30 AM; sent to save-holder'}));
  await until(()=>!reviewSaveReports.active && visibleReason('The first save was refused.') && !currentForm(key)?.querySelector('[value="read"]')?.disabled,
   'The first refusal is missing.');
  await until(()=>!content.querySelector('[data-record-motion]') && currentForm(key)?.isConnected,'The card did not settle.');
  currentForm(key).requestSubmit(currentForm(key).querySelector('[value="read"]'));
  await until(()=>requests.length===2,'The retry did not submit.');
  refuse(1,400,'The retry was refused.','c'.repeat(32));
  await until(()=>filings.length===2 && visibleReason('The retry was refused.'),
   'The card draft did not receive the new refusal.');
  filings[1].respond(Response.json({outcome:'refused',reason:'The retry was refused.'}));
  await until(()=>!reviewSaveReports.active,'The report did not finish.');
  check(noAlert() &&
   currentForm(key).elements.feedback.value===words,
   'Keep the words when the alert fails.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_retries_the_alert_for_a_missing_save(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,attempts=[],reports=[];
  let finishAlert;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(String(url)===reviewSaveFailurePath){
    reports.push(new URLSearchParams(options.body));
    if(reports.length===1)
     return Response.json({outcome:'missing',reason:'The connection dropped.',alert_pending:true});
    return new Promise(resolve=>{finishAlert=()=>resolve(Response.json({outcome:'missing',
     save_fault:'Save failed at 7:31 AM; sent to save-holder'}));});
   }
   if(options?.method==='POST'){
    attempts.push(new Headers(options.headers).get(reviewSaveAttemptHeader));
    return Response.json({reason:'The connection dropped.',failure_attempt:attempts[0]},{status:400});
   }
   return fixtureFetch(url,options);
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>finishAlert && entry(key),'The report did not retry the alert.');
  check(noAlert(),'Keep the status empty until the alert arrives.');
  finishAlert();
  await until(()=>!reviewSaveReports.active,'The next report did not finish.');
  check(reports.length===2 && reports.every(report=>report.get('failure_attempt')===attempts[0]),
   'Retry the report for the same save.');
  check(noAlert() && visibleReason('The connection dropped.') &&
   currentForm(key).elements.feedback.value===words,'Show the refusal and keep the words.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_alert_retries_after_503_and_a_network_error(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,realTimeout=window.setTimeout,reports=[];
  window.setTimeout=(callback,delay,...args)=>realTimeout(callback,delay>=1000 ? delay/10 : delay,...args);
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url!==reviewSaveFailurePath) return fixtureFetch(url,options);
   reports.push(new URLSearchParams(options.body));
   if(reports.length===1) return Response.json({outcome:'refused',reason:'Save refused.',alert_pending:true});
   if(reports.length===2) return Response.json({reason:'Service unavailable.'},{status:503});
   if(reports.length===3) throw new TypeError('Connection lost.');
   return Response.json({outcome:'refused',reason:'Save refused.',
    save_fault:'Save failed at 7:31 AM; sent to save-holder'});
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  const attempt='b'.repeat(32);
  refuse(0,400,'Save refused.',attempt);
  await until(()=>reports.length===4 && !reviewSaveReports.active,'The alert did not recover.');
  check(reports.length===4 && reports.every(report=>report.get('failure_attempt')===attempt),
   'Each report uses the same save attempt.');
  check(noAlert() && visibleReason('Save refused.') &&
   currentForm(key).elements.feedback.value===words,'Show the refusal and keep the words.');
  await reviewSaveReports.flush();
  check(reports.length===4,'Stop the reports when the alert arrives.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_alert_reports_retry_independently(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,blocked='a'.repeat(32),ready='b'.repeat(32);
  let finishBlocked,blockedReports=0,readyReports=0;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url!==reviewSaveFailurePath) return fixtureFetch(url,options);
   const attempt=new URLSearchParams(options.body).get('failure_attempt');
   if(attempt===blocked){
    blockedReports++;
    return new Promise(resolve=>{finishBlocked=()=>resolve(Response.json({outcome:'undone'}));});
   }
   readyReports++;
   return Response.json(readyReports===1 ? {outcome:'missing',alert_pending:true} :
    {outcome:'missing',save_fault:'Save failed at 7:31 AM; sent to save-holder'});
  };
  const report=attempt=>({body:new URLSearchParams({row:key,failure_attempt:attempt})});
  reviewSaveReports.add(blocked,report(blocked));
  reviewSaveReports.add(ready,report(ready));
  await until(()=>readyReports===2,'The blocked report stopped the other report from retrying.');
  check(blockedReports===1 && reviewSaveReports.active,'The first report is still in flight.');
  finishBlocked();
  await until(()=>!reviewSaveReports.active,'The reports did not finish.');
  await reviewSaveReports.flush();
  check(blockedReports===1 && readyReports===2,'Undo and the alert stop their reports.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_alert_reports_retry_unfinished_replies_but_stop_on_400_and_403(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,counts=new Map();
  const wrong='a'.repeat(32),denied='b'.repeat(32),unfinished='c'.repeat(32);
  const reply=attempt=>({body:new URLSearchParams({row:key,failure_attempt:attempt})});
  const timeout=window.setTimeout;
  window.setTimeout=(callback,delay,...args)=>timeout(callback,delay>=1000 ? delay/10 : delay,...args);
  let stage=0;
  const replies=[
   ()=>Response.json({reason:'Try again.'},{status:503}),
   ()=>{throw new TypeError('The connection dropped.');},
   ()=>{throw new DOMException('The request timed out.','TimeoutError');},
   ()=>new Response('Invalid JSON.'),
   ()=>Response.json({outcome:'unsupported'}),
   ()=>Response.json({outcome:'pending'},{status:202}),
   ()=>Response.json({outcome:'unknown'}),
   ()=>Response.json({outcome:'missing',alert_pending:true}),
   ()=>Response.json({outcome:'missing',save_fault:'Save failed at 7:30 AM; sent to save-holder'}),
  ];
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url!==reviewSaveFailurePath) return fixtureFetch(url,options);
   const attempt=new URLSearchParams(options.body).get('failure_attempt');
   counts.set(attempt,(counts.get(attempt) || 0)+1);
   if(attempt!==unfinished) return Response.json({}, {status:attempt===wrong ? 400 : 403});
   return replies[stage++]?.() ?? Response.json({outcome:'undone'});
  };
  for(const attempt of [wrong,denied,unfinished]) reviewSaveReports.add(attempt,reply(attempt));
  await until(()=>!reviewSaveReports.active,'The first reports did not finish.');
  for(let index=1;index<replies.length;index++) await reviewSaveReports.flush();
  check(counts.get(wrong)===1 && counts.get(denied)===1,'A 400 or 403 ends its report.');
  check(stage===replies.length,'Retry malformed, unavailable, and unfinished replies until the alert arrives.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_terminal_alert_reply_keeps_a_replacement_and_stops_timer_and_online_retries(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,realTimeout=window.setTimeout,realClear=window.clearTimeout,checks=[];
  const timers=new Map(),attempt='b'.repeat(32),other='c'.repeat(32);
  let timer=-1;
  window.setTimeout=(callback,delay,...args)=>{
   if(delay>=2000 && delay<=16000){timers.set(--timer,callback);return timer;}
   return realTimeout(callback,delay,...args);
  };
  window.clearTimeout=id=>{if(id<0) timers.delete(id);else realClear(id);};
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(url!==reviewSaveFailurePath) return fixtureFetch(url,options);
   return new Promise(reply=>checks.push({body:new URLSearchParams(options.body),reply}));
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  refuse(0,400,'Keep the refusal.','b'.repeat(32));
  await until(()=>checks.length===1 && entry(key),'The refused save did not report.');
  const original=checks[0],record=reviewDrafts.get(key),pending=reviewDrafts.pendingSaveReports;
  const body=new URLSearchParams(original.body);
  body.set('reason','The replacement report.');
  reviewSaveReports.add(attempt,{body,edit:record.edit});
  reviewSaveReports.add(other,{body:new URLSearchParams({row:key,failure_attempt:other})});
  const replacement=pending.get(attempt);
  original.reply(Response.json({}, {status:403}));
  await nextFrame(2);
  check(pending.get(attempt)===replacement,'The older 403 leaves the replacement report queued.');
  checks.find(check=>String(check.body)===String(body)).reply(Response.json({}, {status:400}));
  checks.find(check=>check.body.get('failure_attempt')===other).reply(Response.json({outcome:'pending'},{status:202}));
  await nextFrame(2);
  check(!pending.has(attempt) && pending.has(other),'Remove the terminal report and keep the pending report.');
  for(const [id,callback] of [...timers]){timers.delete(id);callback();}
  await until(()=>checks.length===4,'The pending report did not retry.');
  checks.at(-1).reply(Response.json({outcome:'undone'}));
  await nextFrame(2);
  window.dispatchEvent(new Event('online'));
  await nextFrame(2);
  check(checks.filter(check=>check.body.get('failure_attempt')===attempt).length===2,
   'Timer expiry and reconnect do not retry either terminal report.');
  check(checks.filter(check=>check.body.get('failure_attempt')===other).length===2,'The other report retries on time.');
  check(noAlert() && currentForm(key).elements.feedback.value===words,
   'The terminal response keeps the failure line and the draft.');
 """)







    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_reports_a_lost_save_after_reconnect(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,attempts=[],reports=[];
  let reachable=false;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url===reviewSaveFailurePath){
    reports.push(new URLSearchParams(options.body));
    return Response.json({outcome:'missing',reason:'Connection lost.',save_fault:'Save failed at 7:31 AM; sent to save-holder'});
   }
   if(options?.method==='POST'){
    attempts.push(new Headers(options.headers).get(reviewSaveAttemptHeader));
    if(!reachable) throw new TypeError('Connection lost.');
    return Response.json({reason:'Connection lost.',failure_attempt:attempts.at(-1)},{status:400});
   }
   return fixtureFetch(url,options);
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>attempts.length && entry(key),'The save did not start.');
  check(!reports.length && !reviewDrafts.get(key).message && reviewDraftWords(key)===words,
   'The pending send keeps the words without an error.');
  reachable=true;
  window.dispatchEvent(new Event('online'));
  await until(()=>reports.length && !reviewSaveReports.active && visibleReason('Connection lost.'),'Show the refusal.');
  check(noAlert() && currentForm(key).elements.feedback.value===words,'Keep the words without the alert.');
  check(attempts.length>=2 && attempts.every(id=>id===attempts[0]),'The retry keeps the attempt.');
  const report=reports.at(-1);
  check(reports.length===1 && report.get('failure_attempt')===attempts[0] && report.get('row')===key &&
   report.get('feedback')===words && report.get('reason')==='Connection lost.',
   'The report keeps the original attempt, card, words, and reason.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_waits_for_the_refusal_and_shows_its_alert(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,reason='The card changed while the save was in progress.';
  let checks=0,refused=false;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(url===reviewSaveFailurePath){
    checks++;
    return Promise.resolve(refused ? Response.json({outcome:'refused',reason,save_fault:'Save failed at 7:30 AM; sent to save-holder'}) :
     Response.json({outcome:'pending'},{status:202}));
   }
   if(options?.method!=='POST') return fixtureFetch(url,options);
   return Response.json({});
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>checks>0 && currentForm(key)?.isConnected,'The outcome check did not start.');
  check(currentForm(key).elements.feedback.value===words &&
   noAlert(),'The pending attempt keeps the draft.');
  check(!currentForm(key).querySelector('[data-send-status]').innerText.trim() && !inline(key),
   'Show no message while the save is pending.');
  refused=true;
  await reviewFetch(location.pathname+'?version=1');
  await until(()=>checks>=2 && visibleReason(reason),'Review did not show the refusal.');
  check(noAlert() && currentForm(key).elements.feedback.value===words,'The refusal replaces the unknown message and keeps the words.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_removes_a_lost_reply_that_the_server_saved(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,ids=[];
  let respond;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url===reviewSaveFailurePath || options?.method!=='POST') return fixtureFetch(url,options);
   ids.push(new Headers(options.headers).get('X-Undo-Request'));
   if(ids.length===1) throw new TypeError('Connection lost.');
   return new Promise(resolve=>{respond=resolve;});
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>respond && entry(key),'The lost reply did not cause a retry.');
  check(!filings.length && !reviewDrafts.get(key).message && ids[0] && ids[0]===ids[1] &&
   reviewDraftWords(key)===words,'The retry keeps the ID and words without an error.');
  respond(Response.json({answer:'got it',words_saved:true,detail_closed:true}));
  await until(()=>!entry(key),'A saved attempt stayed in the list.');
  check(!reviewDrafts.has(key) && !inline(key),'The draft and its inline copy are removed.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_checks_unknown_replay_until_the_save_finishes(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,hold='a'.repeat(24),reads=[];
  let attempt,finish;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url===reviewSaveFailurePath) return fixtureFetch(url,options);
   if(options?.method==='POST'){
    attempt=new Headers(options.headers).get(reviewSaveAttemptHeader);
    check(new URLSearchParams(options.body).get('feedback')===words,'Send the original words.');
    return Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
   }
   if(url==='/send-hold/'+hold){
    reads.push(url);
    if(reads.length===1) return Response.json({},{status:503});
    if(reads.length===2) return Response.json({},{status:202,headers:{'X-Send-Hold':'pending'}});
    return new Promise(resolve=>{finish=resolve;});
   }
   return fixtureFetch(url,options);
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>finish && entry(key),'The pending save did not retry.');
  check(attempt && !filings.length && reads.length===3 && reviewDraftWords(key)===words,
   'The watch reads the same hold and keeps the draft.');
  finish(Response.json({answer:'got it',words_saved:true,detail_closed:true},{headers:{'X-Send-Hold-Outcome':'result'}}));
  await until(()=>!entry(key),'The confirmed save did not clear the draft.');
  await reviewFetch(location.pathname+'?version=1');
  check(reads.length===3,'A confirmed save ends the status checks.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_keeps_words_after_a_lost_mark_read_reply(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,attempts=[];
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(url===reviewSaveFailurePath || options?.method!=='POST') return fixtureFetch(url,options);
   attempts.push(new Headers(options.headers).get('X-Undo-Request'));
   if(attempts.length===1) throw new TypeError('Connection lost.');
   return Response.json({});
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>filings.length===1 && entry(key),'The lost reply was not reported.');
  check(attempts.length===2 && attempts[0] && attempts[0]===attempts[1],'The retry keeps the hold ID.');
  filings[0].respond(Response.json({outcome:'saved',words_saved:false}));
  await until(()=>!reviewSaveReports.active,'The outcome check did not finish.');
  check(reviewDraftWords(key)===words && form.elements.feedback.value===words,
   'Mark read leaves the draft in the list and the form.');
  check(noAlert() &&
   visibleReason('Saved. Your words are still unsent.'),'The confirmed acknowledgement keeps the draft.');
 """, card_key=self.change_with_unread_answer())

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_linked_review_card_reports_a_lost_save_after_it_reopens(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        key = 'page-owner/C1'
        snapshot = review_page.build_snapshot(self.root)
        card = snapshot.body(key, view=review_page.ReviewBodyView.CARD).decode()
        card = card.replace('</head>', '<script>parent.installCardTransport(window);</script></head>', 1)
        markup = '<dialog data-list-review-dialog open></dialog><script>' + UNDO_ACTION_SCRIPT + r"""
const drafts=new Map(),reports=[],attempts=[];
let reachable=false;
function installCardTransport(view){
 view.fetch=async(url,options)=>{
  if(url==='/console/review-save-failure'){
   reports.push(new URLSearchParams(options.body));
   if(reports.length===1) return Response.json({outcome:'pending'},{status:202});
   if(!reachable) return Response.json({outcome:'missing',alert_pending:true});
   return Response.json({outcome:'missing',reason:'Connection lost.',save_fault:'Save failed at 7:31 AM; sent to save-holder'});
  }
  if(String(url).endsWith('/confirm')) return Response.json({});
  attempts.push(new Headers(options.headers).get('X-Review-Save-Attempt'));
  if(attempts.length===1) throw new TypeError('Connection lost.');
  return Response.json({});
 };
}
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[];
 const dialog=document.querySelector('dialog');
 const openCard=async()=>{
  const frame=document.createElement('iframe');
  frame.linkedReviewDrafts=drafts;
  frame.src='/console/review.html?body=page-owner%2FC1';
  const loaded=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  dialog.append(frame);
  await loaded;
  return frame;
 };
 try{
  const card=await openCard();
  const form=card.contentDocument.querySelector('[data-review-form]');
  const words='Keep the words from the closed card.';
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new card.contentWindow.Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="works"]'));
  await until(()=>reports.length && !drafts.pendingSaveReports?.values().next().value?.checking && !card.hasAttribute('data-saving') &&
   !card.contentDocument.querySelector('[data-review-card-notice]').textContent,
   'The linked save failure did not show.');
  card.reviewDraft.release();
  card.remove();
  const count=reports.length;
  reachable=true;
  const reopened=await openCard();
  if(reopened.contentDocument.querySelector('[name="feedback"]').value!==words)
   failures.push('The reopened card lost the draft.');
  const notice=reopened.contentDocument.querySelector('[data-review-card-notice]');
  await until(()=>notice.textContent==='Connection lost.','The reopened card did not show the reason.');
  if(reopened.contentDocument.body.innerText.includes('save-holder')) failures.push('Keep the holder alert private.');
  const report=reports.at(-1);
  if(attempts[0]!==attempts[1] || reports.length!==count+1 || report.get('feedback')!==words || report.get('failure_attempt')!==attempts[0])
   failures.push('The reopened card did not report the original attempt and words.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(window_probe_results(
            {'/list': markup.encode(), review_page.PAGE_PATH: card.encode()}, '/list', 'firefox'), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_reports_an_undo_admission_refusal(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,reason='The send is empty or too large.';
  let attempt;
  window.fetch=(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(url===reviewSaveFailurePath || options?.method!=='POST') return fixtureFetch(url,options);
   const headers=new Headers(options.headers);
   check(headers.get('X-Undo-Hold')==='1','The save requests Undo.');
   attempt=headers.get(reviewSaveAttemptHeader);
   return Promise.resolve(Response.json({reason,failure_attempt:attempt},{status:400}));
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>reviewDrafts.get(key)?.message.includes(reason),'The refusal is missing.');
  await until(()=>filings.length===1,'The Undo admission refusal did not file a report.');
  const report=filings[0];
  check(report.body.get('feedback')===words && report.body.get('reason')===reason &&
   report.body.get('failure_attempt')===attempt,'The report includes the refusal, original words, and attempt.');
  report.respond(Response.json({outcome:'refused',reason,save_fault:'Save failed at 07:45; sent to save-holder'}));
  await until(()=>!reviewSaveReports.active && visibleReason(reason),'Keep the refusal.');
  check(noAlert() && currentForm(key).elements.feedback.value===words,'Keep the words without the alert.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_undo_refusal_retires_the_hold_for_the_same_words(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,ids=[];
  const reason='The server could not record the hold.';
  window.fetch=(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(url!==location.pathname || options?.method!=='POST') return fixtureFetch(url,options);
   ids.push(new Headers(options.headers).get('X-Undo-Request'));
   const headers=ids.length===2 ? {'X-Send-Hold':'refused'} : {};
   return Promise.resolve(Response.json({reason},{status:ids.length===1 ? 503 : 400,headers}));
  };
  const init={method:'POST',body:new URLSearchParams({feedback:words})};
  for(let index=0;index<2;index++) await heldFetch(location.pathname,init);
  check(ids.length===3 && ids[0] && ids[0]===ids[1],
   'An unconfirmed server failure keeps the hold ID.');
  check(ids[2] && ids[2]!==ids[1],'A confirmed refusal gives the same words a new hold ID.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_reports_an_expired_held_result(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,reports=[],hold='a'.repeat(24);
  const reason='This send was undone or its result expired.';
  const attempts=[],ids=[];
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Response.json({});
   if(url===reviewSaveFailurePath){
    reports.push(new URLSearchParams(options.body));
    return Response.json({outcome:'missing',reason,save_fault:'Save failed at 07:44; sent to save-holder'});
   }
   if(options?.method==='POST'){
    const headers=new Headers(options.headers);
    attempts.push(headers.get(reviewSaveAttemptHeader));
    ids.push(headers.get('X-Undo-Request'));
    check(new URLSearchParams(options.body).get('feedback')===words,'Keep the submitted words.');
    if(attempts.length===1) return Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
    return Response.json({reason,failure_attempt:attempts[0]},{status:400});
   }
   if(url==='/send-hold/'+hold) return Response.json({reason,hold_state:'missing',keep_seconds:2592000},
    {status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
   return fixtureFetch(url,options);
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>reports.length && !reviewSaveReports.active && visibleReason(reason),'The refusal is missing.');
  check(ids.length===2 && ids[0] && ids[0]===ids[1] && attempts[0] && attempts[0]===attempts[1],
   'Repeat the missing request with the same ID and attempt.');
  check(reports.length===1 && reports[0].get('failure_attempt')===attempts[0] && reports[0].get('reason')===reason &&
   noAlert() && currentForm(key).elements.feedback.value===words,'Keep the reason and words without the alert.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_keeps_an_undone_hold_without_a_bug(self) -> None:
        self.check_not_saved_list(r"""
  const fixtureFetch=window.fetch,hold='a'.repeat(24);
  let resultRead=false;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(url===reviewSaveFailurePath) return fixtureFetch(url,options);
   if(options?.method==='POST') return Response.json({hold,seconds:0},{status:202,headers:{'X-Send-Hold':'held'}});
   if(url==='/send-hold/'+hold){
    resultRead=true;
    await until(()=>!row(key),'The row did not leave the page.');
    await nextFrame(3);
    return Response.json({reason:'This send was undone.',hold_state:'undone'},{status:404,headers:{'X-Send-Hold-Outcome':'undone'}});
   }
   return fixtureFetch(url,options);
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>resultRead && entry(key) && currentForm(key)?.querySelector('[value="read"]')?.disabled===false,
   'Undo did not finish.');
  check(filings.length===0,'A confirmed Undo files no Bug report.');
  check(noAlert(),'A confirmed Undo shows no save failure alert.');
  check(currentForm(key).elements.feedback.value===words,'A confirmed Undo restores the feedback words.');
 """)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_shows_the_new_400_after_the_card_reopens(self) -> None:
        self.check_not_saved_list(r"""
  const pageFetch=window.fetch;
  window.fetch=(url,options)=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) : pageFetch(url,options);
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  refuse(0,400,'The first save was refused.');
  await until(()=>visibleReason('The first save was refused.') &&
   !currentForm(key)?.querySelector('[value="read"]')?.disabled,'The list did not show the first refusal.');
  await until(()=>!content.querySelector('[data-record-motion]') && currentForm(key)?.isConnected,'The card did not settle.');
  currentForm(key).requestSubmit(currentForm(key).querySelector('[value="read"]'));
  await until(()=>requests.length===2,'The list did not retry.');
  const start=scrollY;
  scrollBy(0,innerHeight+80);await nextFrame(2);
  check(scrollY-start>=innerHeight,'The page scrolls a viewport during the retry.');
  const other=[...content.querySelectorAll('[data-list-item][data-type="change"]')]
   .find(item=>item.getBoundingClientRect().top>200 && item.getBoundingClientRect().top<400);
  await open(other);
  await until(()=>row(key) || !content.querySelector('[data-record-motion]'),'The pending card did not settle.');
  scrollTo(0,start);await nextFrame(2);
  await until(()=>row(key)?.querySelector('.list-toggle'),'The pending card did not return.');
  const reopened=await open(row(key));
  check(recordIsOpen(row(key)) && reopened.elements.feedback.value===words,'The reopened card shows the words.');
  refuse(1,400,'The retry was refused for a different reason.');
  await until(()=>!currentForm(key)?.querySelector('[value="read"]')?.disabled,'The refusal did not settle.');
  check(noAlert() &&
   visibleReason('The retry was refused for a different reason.') &&
   currentForm(key).elements.feedback.value===words,'The card shows the new refusal and the same words.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_inline_copy_shows_the_409_while_the_not_saved_list_stays_open(self) -> None:
        self.check_not_saved_list(r"""
  const pageFetch=window.fetch;
  window.fetch=(url,options)=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) : pageFetch(url,options);
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  const other=content.querySelector('[data-list-item][data-type="change"]');
  const otherForm=await open(other);
  await until(()=>inline(key)?.getClientRects().length,'The first draft copy did not appear.');
  check(noAlert(),
   'The draft has no holder alert.');
  otherForm.requestSubmit(otherForm.querySelector('[value="works"]'));
  const clip=content.querySelector('[data-record-motion-key="'+CSS.escape(other.dataset.key)+'"] .record-motion-clip');
  const fade=clip?.getAnimations()[0];
  if(!fade) throw new Error('The other card did not start to fade.');
  fade.pause();fade.currentTime=0;
  try{
   refuse(0,409,'this item changed while Review was open.');
   const expected='this item changed while Review was open.';
   await until(()=>inline(key).querySelector('p').textContent===expected,'The inline copy did not show the 409.');
   check(clip.isConnected && fade.playState==='paused' && noAlert(),
    'Show the refusal without the holder alert during the fade.');
  }finally{
   fade.finish();
  }
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_closes_on_escape_from_the_card_words(self) -> None:
        self.check_not_saved_list(r"""
  const field=form.elements.feedback;
  field.focus();
  field.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  check(reviewDraftWords(key)===words && !content.querySelector('.review-drafts'),'Keep the draft on Escape.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_loads_a_new_revision_before_retrying_an_open_card(self) -> None:
        self.check_not_saved_list(r"""
  const posts=[],fixtureFetch=window.fetch,revision=form.elements.revision.value;
  let fresh=false,bodyReads=0;
  window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
   if(options?.method==='POST') posts.push(new URLSearchParams(options.body));
   const response=await fixtureFetch(url,options);
   if(!fresh || new URL(url,location.href).searchParams.get('body')!==key) return response;
   bodyReads++;
   const text=(await response.text()).replace(/name="revision" value="[^"]+"/,'name="revision" value="current"');
   return new Response(text,{headers:response.headers});
  };
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'Got it did not submit.');
  const other=content.querySelector('[data-list-item][data-type="change"]');
  await open(other);
  refuse(0,409,'this item changed while Review was open.');
  await until(()=>reviewDrafts.get(key)?.message==='this item changed while Review was open.' &&
   !currentForm(key)?.querySelector('[value="read"]')?.disabled,'The list did not show the 409.');
  await until(()=>row(key),'The response did not return.');
  fresh=true;
  const reopened=await open(row(key));
  check(reopened.elements.revision.value!==revision,'The reopened card reads the new revision.');
  await until(()=>!content.querySelector('[data-record-motion]') && currentForm(key)?.isConnected,'The card did not settle.');
  currentForm(key).requestSubmit(currentForm(key).querySelector('[value="read"]'));
  await until(()=>requests.length===2,'The list did not retry.');
  check(bodyReads===1 && posts[1].get('revision')==='current' && posts[1].get('outcome')==='read' &&
   posts[1].get('feedback')===words,'The button loads the new revision and sends the action with its words.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_uses_the_card_action_label(self) -> None:
        for outcome, label in (('feedback', 'Send feedback'), ('question', 'Ask question')):
            with self.subTest(outcome=outcome):
                self.check_not_saved_list(f'const outcome={json.dumps(outcome)},label={json.dumps(label)};'+r"""
  const change=content.querySelector('[data-list-item][data-type="change"]');
  const changeForm=await open(change),action=changeForm.querySelector('[value="'+outcome+'"]');
  changeForm.elements.feedback.value=words;
  changeForm.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  changeForm.requestSubmit(action);
  await until(()=>requests.length===1,'The card action did not submit.');
  refuse(0,400,'The save was refused.');
  await until(()=>entry(change.dataset.key)?.message==='The save was refused.','The refusal did not arrive.');
  check(reviewDraftWords(change.dataset.key)===words,'Keep the words after the refusal.');
  check(action.textContent===label && !content.querySelector('.review-drafts'),'Keep the card action label.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_retries_the_original_later_deadline(self) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf',
                                 'undo_seconds=0\nlater_soon_minutes=30\n')
        key = 'page-owner/C1'
        records = review_items.read(self.root)
        page, initial = self.browser_snapshot(records)
        change = next(item for item in records if item.key == key)
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        updated = replace(change, source=replace(source, row={**source.row, 'Change': 'Updated summary'}))
        _, fresh = self.browser_snapshot([updated if item.key == key else item for item in records])
        self.assertNotEqual(initial['version'], fresh['version'])
        self.check_not_saved_snapshot_retry(page, initial, fresh, r"""
  const key='page-owner/C1',words='Read these notes in 30 minutes.';
  const form=await open(key),soon=form.querySelector('[data-later-preset="soon"]');
  const recipients=JSON.parse(form.dataset.reviewRecipients)['later-with-words'];
  const start=Date.now();
  form.elements.feedback.value=words;
  form.querySelector('[data-later-toggle]').click();
  check(soon.querySelector('span').textContent==='30 minutes','The open menu shows the configured preset.');
  soon.click();
  const current=await refuse(key);
  check(Math.abs(Date.parse(posts[0].get('later'))-start-30*60000)<5000,'Use the configured deadline.');
  check(posts.length===1 && current.elements.feedback.value===words && recipients.length>0,
   'Keep the words until the user chooses a new deadline.');
  current.querySelector('[data-later-toggle]').click();
  const now=Date.now,secondStart=now()+60000;
  Date.now=()=>secondStart;
  try{current.querySelector('[data-later-preset="soon"]').click();}
  finally{Date.now=now;}
  await until(()=>posts.length===2,'the second Later action');
  check(posts[1].get('outcome')==='later' && Math.abs(Date.parse(posts[1].get('later'))-secondStart-30*60000)<5000 &&
   posts[1].get('feedback')===words && posts[1].get('revision')!==posts[0].get('revision'),'Send Later with the new deadline and revision.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_requires_a_new_choice_for_a_changed_approval_recipient(self) -> None:
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=0\n')
        key, _ = self.decisions()
        other = self.question()
        with old_review_report_rows():
            page, initial = self.browser_snapshot(review_items.read(self.root))
        doc = self.fixture.temporary / 'destination.md'
        _ = doc.write_text(self.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), doc))
        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(runner.id))
        records = review_items.read(self.root)
        self.assertEqual(next(item.owner for item in records if item.key == key), runner.id)
        with old_review_report_rows():
            _, fresh = self.browser_snapshot(records)
        self.assertNotEqual(initial['version'], fresh['version'])
        steps = r"""
  const pageFetch=window.fetch;
  window.fetch=(url,options)=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) : pageFetch(url,options);
  const key=KEY,words='Approve this proposal with these notes.',assignee=ASSIGNEE;
  const form=await open(key);
  check(form.elements.assignee.options[0].textContent==='page-owner decides','The original owner is the default recipient.');
  form.elements.assignee.value=assignee;
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="approve"]'));
  const current=await refuse(key);
  check(posts.length===1 && current.elements.feedback.value===words && current.elements.assignee.value===assignee,
   'Keep the words and explicit choice until the user sends again.');
  if(!assignee) check(current.elements.assignee.selectedOptions[0].textContent==='destination decides',
   'Show the new default recipient.');
  current.requestSubmit(current.querySelector('[value="approve"]'));
  await until(()=>posts.length===2,'the new approval');
  check(posts[1].get('outcome')==='approve' && posts[1].get('feedback')===words && (posts[1].get('assignee') || '')===assignee,'Send the current choice.');
"""
        for assignee in ('', self.fixture.unit.id):
            with self.subTest(assignee=assignee):
                self.check_not_saved_snapshot_retry(page, initial, fresh, steps.replace(
                    'KEY', json.dumps(key)).replace('ASSIGNEE', json.dumps(assignee)), other_key=other)

    def test_review_draft_retry_refuses_a_recipient_change_after_the_card_loads(self) -> None:
        key = 'page-owner/C1'
        snapshot = review_page.build_snapshot(self.root)
        request = self.card_body(snapshot, key, 'works', 'The layout works.')
        recipients = (self.fixture.unit.id, self.fixture.showrunner_id)
        retry = request+'&'+urlencode({'retry_recipients': json.dumps(recipients)})
        doc = self.fixture.temporary/'destination.md'
        _ = doc.write_text(self.fixture.production.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), doc))
        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(runner.id))
        fresh = review_page.build_snapshot(self.root)
        self.assertEqual(review_page.record_revision(snapshot.records[key], snapshot.assets),
                         review_page.record_revision(fresh.records[key], fresh.assets))
        with patch.object(change_browser, 'submit_review_change') as send:
            with self.assertRaisesRegex(review_items.ReviewRecordChanged, 'Open the card to choose again'):
                _ = review_page.submit(self.root, retry, self.status, snapshot=snapshot)
            send.assert_not_called()

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_requires_the_original_card_state_and_action(self) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=0\n')
        key = 'page-owner/C1'
        records = review_items.read(self.root)
        page, initial = self.browser_snapshot(records)
        delivery, _ = review_page.submit(self.root, self.body(key, 'validate'), self.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        change_page.deliver(delivery, self.status)
        validating = review_items.read(self.root)
        self.assertEqual(next(item.state for item in validating if item.key == key), review_items.ReviewState.VALIDATING)
        _, fresh = self.browser_snapshot(validating)
        fresh_bodies = cast(dict[str, str], fresh['bodies'])
        initial_bodies = cast(dict[str, str], initial['bodies'])
        state_changed = {**fresh, 'bodies': {**fresh_bodies, key: fresh_bodies[key].replace(
            '>Ask a question</button>', '>Ask question</button>')}}
        action_index = cast(dict[str, object], json.loads(cast(str, initial['index'])))
        action_index['version'] = 'action-changed'
        without_ask, removed = re.subn(r'<button\b[^>]*\bvalue="question"[^>]*>Ask question</button>', '', initial_bodies[key])
        self.assertEqual(removed, 1)
        action_changed = {**initial, 'version': action_index['version'], 'index': json.dumps(action_index), 'bodies': {
            **initial_bodies, key: without_ask}}
        steps = r"""
  const fetchSnapshot=window.fetch,posts=[];
  window.fetch=(url,options)=>String(url).endsWith('/confirm') ? Promise.resolve(Response.json({})) : options?.method==='POST'
   ? new Promise(resolve=>posts.push(resolve))
   : fetchSnapshot(url,options);
  const card=key=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
  const open=async key=>{
   const row=card(key);
   row.querySelector('.list-toggle').click();
   return readyReviewCard(row);
  };
  const key='page-owner/C1',words='Can you check the new layout?';
  const form=await open(key),ask=form.querySelector('button[value="question"]');
  check(card(key).dataset.state==='Open' && ask.textContent==='Ask question','The first card asks an open Change question.');
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(ask);
  await until(()=>posts.length===1,'the first question');
  await open('page-owner/C2');
  shown='fresh';
  posts[0](Response.json({reason:'this item changed while Review was open.'},{status:409}));
  const content=document.querySelector('[data-review]');
  await until(()=>content.dataset.version===snapshots.fresh.version,'the refreshed index');
  const current=await open(key);
  check(posts.length===1 && current.elements.feedback.value===words &&
   card(key).dataset.state===STATE && (current.querySelector('button[value="question"]')?.textContent ?? null)===LABEL,
   'Show the new card action and the draft before another send.');
"""
        for change, snapshot, state, label in (
                ('state and action', fresh, 'Validating', 'Ask a question'),
                ('state only', state_changed, 'Validating', 'Ask question'),
                ('action removed', action_changed, 'Open', None)):
            with self.subTest(change=change):
                self.assertEqual(firefox_probe_results(snapshot_probe_page(
                    page, {'initial': initial, 'fresh': snapshot},
                    steps.replace('STATE', json.dumps(state)).replace('LABEL', json.dumps(label)))), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_retries_an_offscreen_refusal_through_the_card(self) -> None:
        self.check_not_saved_list(r"""
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>requests.length===1,'The first save did not start.');
  const other=content.querySelector('[data-list-item][data-type="change"]');
  const otherForm=await open(other);
  otherForm.elements.feedback.value='Another note.';
  otherForm.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  refuse(0,400,'The owner changed.');
  await until(()=>entry(key)?.message==='The owner changed.' && visibleReason('The owner changed.'),'The refusal did not arrive.');
  const reopened=await open(row(key));
  await until(()=>!content.querySelector('[data-record-motion]') && reopened.isConnected,'The card did not settle.');
  check(reopened.elements.feedback.value===words,'Restore the first draft.');
  reopened.requestSubmit(reopened.querySelector('[value="read"]'));
  await until(()=>requests.length===2,'The second save did not start.');
  requests[1](Response.json({applied:false,words_saved:true}));
  await until(()=>!entry(key) && !recordIsOpen(row(key)),'Close the card after the server keeps the words.');
  check(reviewDraftWords(other.dataset.key)==='Another note.','Keep the other draft.');
""")
        self.use_legacy_change_index()
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch:fetchPage,until}=fixtureUndo(),failures=[],content=document.querySelector('[data-review]');
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const words='Use the compact layout on narrow screens.\nKeep the wide layout on desktop.';
 const refusal='this item changed while Review was open.',laterRefusal='The item changed again.';
 const indexData=JSON.parse(content.querySelector('[data-review-index]').textContent);
 const posts=[];
 let version=content.dataset.version,completeSend,responseKey;
 window.fetch=async(url,options)=>{
   if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  if(options?.method==='POST'){
   posts.push(new URLSearchParams(options.body));
   return new Promise(resolve=>{completeSend=resolve;});
  }
  const query=new URL(url,location.href).searchParams;
  const facts=pageRefreshFacts();
  if(query.has('index')) return Response.json({version,index:indexData,facts});
  if(query.get('version')==='1') return Response.json({version,facts});
  const response=await fetchPage(url,options);
  if(!response.ok || query.get('body')!==responseKey || !version.startsWith('after-'))
   return response;
  const revision=version,text=(await response.text()).replace(/name="revision" value="[^"]+"/,
   'name="revision" value="'+revision+'"');
  response.headers.set('X-Review-Version',version);
  return {...response,text:async()=>text};
 };
 function refuse(reason){
  version='after-'+posts.length;
  completeSend(Response.json({reason},{status:409}));
 }
 try{
  top.document.body.style.margin='0';
  frameElement.style.cssText='display:block;width:100vw;height:100vh;border:0';
  await nextFrame(2);
  const sort=content.querySelector('[data-sort="1"]');
  sort.click();
  if(sort.closest('th').getAttribute('aria-sort')!=='descending') sort.click();
  const response=content.querySelector('[data-list-item][data-type="response"]');
  responseKey=response.dataset.key;
  response.querySelector('.list-toggle').click();
  const form=await readyReviewCard(response);
  form.elements.feedback.value=words;
  form.requestSubmit(form.querySelector('[value="read"]'));
  await until(()=>posts.length===1,'Got it did not submit.');
  scrollTo(0,1250);await nextFrame(2);
  const other=[...content.querySelectorAll('[data-list-item][data-type="change"]')]
   .find(row=>row.getBoundingClientRect().top>200 && row.getBoundingClientRect().top<400);
  other.querySelector('.list-toggle').click();
  await readyReviewCard(other);
  refuse(refusal);
  const inline=()=>content.querySelector('[data-unsaved-review-key]');
  await until(()=>inline()?.textContent.includes(refusal) && content.dataset.version===version,'The refusal did not appear.');
  check(inline().getBoundingClientRect().bottom<0 && inline().querySelector('label').textContent==='Your words',
   'The inline copy is above the viewport and uses the card label.');
  const otherKey=other.dataset.key,otherWords='These words belong to another card.';
  const row=key=>content.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
  const open=async key=>{
   await until(()=>row(key) && !content.querySelector('[data-record-motion]'),'The row did not return.');
   if(!recordIsOpen(row(key))) row(key).querySelector('.list-toggle').click();
   return readyReviewCard(row(key));
  };
  const second=await open(otherKey);
  second.elements.feedback.value=otherWords;
  second.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  scrollTo(0,0);
  const reopened=await open(responseKey);
  check(reopened.elements.feedback.value===words,'Restore the first draft.');
  const send=reopened.querySelector('[value="read"]');
  send.click();send.click();
  await until(()=>posts.length===2,'The first retry did not submit.');
  await nextFrame(2);
  check(posts.length===2 && posts[1].get('row')===responseKey && posts[1].get('outcome')==='read' &&
   posts[1].get('feedback')===words && posts[1].get('token')===posts[0].get('token') &&
   posts[1].get('revision')==='after-1','Send one copy with the token and the first new revision.');
  refuse(laterRefusal);
  await until(()=>content.dataset.version===version && content.innerText.includes(laterRefusal),'Show the second refusal.');
  await open(responseKey);
  const currentForm=()=>recordDetails(row(responseKey))?.querySelector('[data-review-form]');
  await until(()=>currentForm()?.elements.revision.value==='after-2' && !currentForm().querySelector('[value="read"]').disabled,
   'The second revision did not arrive.');
  const latest=currentForm();
  check(latest.elements.feedback.value===words,'The second refusal keeps the words.');
  latest.querySelector('[value="read"]').click();
  await until(()=>posts.length===3,'The next retry did not submit.');
  check(posts[2].get('revision')==='after-2' && posts[2].get('feedback')===words &&
   posts[2].get('token')===posts[0].get('token') && posts[2].get('outcome')==='read','Use the second revision.');
  completeSend(Response.json({answer:'feedback sent',words_saved:true,state:'Done',detail_closed:true}));
  await until(()=>!reviewDrafts.has(responseKey) && (!row(responseKey) || !recordIsOpen(row(responseKey))),
   'Remove the saved draft and close the card.');
  scrollTo(0,1250);
  const remaining=await open(otherKey);
  check(posts.length===3 && remaining.elements.feedback.value===otherWords,'Keep the other draft.');
  remaining.elements.feedback.value=' \n ';
  remaining.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  row(otherKey).querySelector('.list-toggle').click();
  await nextFrame(2);
  check(!content.querySelector('[data-unsaved-review-key]'),'Whitespace clears the last draft.');
 }catch(error){failures.push(String(error));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = self.long_review_with_response().replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode(), window_size=(1440, 900)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_not_saved_list_keeps_undo_a_direct_child_of_the_page_and_modal(self) -> None:
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=30\n')
        owner = self.ready_submission_recipient()
        _ = self.file_response(owner.id)
        probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[],host=top.document;
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 try{
  host.body.style.margin='0';
  frameElement.style.cssText='display:block;width:100vw;height:100vh;border:0';
  await nextFrame(2);
  const response=document.querySelector('[data-list-item][data-type="response"]');
  response.querySelector('.list-toggle').click();
  const form=await readyReviewCard(response);
  form.elements.feedback.value='Please check the narrow layout.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="question"]'));
  const stack=()=>host.querySelector('[data-send-undo-stack]');
  await until(()=>stack()?.querySelector('button'),'Undo did not show.');
  await nextFrame(2);
  const undo=stack().querySelector('button'),before=stack().getBoundingClientRect();
  check(!document.querySelector('.review-drafts') && stack().parentElement===host.body && before.width>0,
   'Undo stays on the page.');
  const dialog=host.createElement('dialog');
  host.body.append(dialog);dialog.showModal();
  await until(()=>stack().parentElement===dialog,'Undo did not move directly into the modal.');
  const box=undo.getBoundingClientRect();
  check(host.elementFromPoint(box.left+box.width/2,box.top+box.height/2)===undo,'The modal Undo button stays clickable.');
  dialog.close();
  await until(()=>stack().parentElement===host.body,'Undo did not return directly to the page.');
  undo.click();
  await until(()=>!stack(),'Undo did not finish.');
  check(reviewDraftWords(response.dataset.key)==='Please check the narrow layout.','Undo keeps the draft.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        markup = browser_markup(self.root).replace('</body>', probe+'</body>')
        self.assertEqual(firefox_probe_results(markup.encode(), window_size=(390, 330)), [[]])

    def test_page_feedback_uses_the_native_review_reply_and_keeps_its_data(self) -> None:
        owner = self.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        request = self.submission_request(new_item_dialog.SubmissionKind.INVESTIGATION, owner.id)
        evidence = new_item_dialog.PageDataEvidence("The List", (("Item", "State"), ("The console", "Open <1>")))
        created = cache.create_submission(replace(request, evidence=evidence))
        self.assertEqual(created.saved.details.evidence, evidence)
        card = retained_body(cache.get(), created.key)
        self.assertNotIn(b'<h3>Page data</h3>', card)
        self.assertNotIn(b'Open &lt;1&gt;', card)
        answered = review_submissions.answer(created.saved.key, 'The display is correct.', created.saved.owner)
        self.assertTrue(answered)
        self.assertNotIn(created.key, {item.key for item in review_items.read_open(self.root)})
        record = investigation.load(created.saved.owner, created.saved.id)
        destination = record.list_destination
        assert isinstance(destination, list_destination.ListDestination)
        link = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(destination.keeper, destination.number)
        self.assertIn(f'<a href="{link}">Open List item {destination.number}</a>'.encode(), card)
        evidence_link = "http://console.test" + review_page.PAGE_PATH + "#" + urlencode({"item": created.key})
        prefix = change_page.list_report_delivery_prefix(record, f"Feedback\n\nEvidence in Review\n{evidence_link}")
        self.assertEqual(prefix, "Feedback\n\nEvidence on the List\nhttp://console.test" + link)
        row = list_records.load(destination.keeper, f"L{destination.number}")
        assert isinstance(row.report, list_records.ListReport)
        self.assertEqual((row.report.kind, row.report.evidence_key, row.report.words),
                         (list_records.ReportKind.INVESTIGATION, created.key, request.words))
        self.assertEqual(record.answer, 'The display is correct.')

    def test_bug_card_shows_the_screenshot_without_page_details_or_data(self) -> None:
        owner = self.ready_submission_recipient()
        _ = fixture_member("producer", name="morty")
        _ = write_config_fixture(conf.path("console"), f"page.review.owner={owner.id}\n")
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        evidence = new_item_dialog.PageDataEvidence("Review", (("Page", "Console"),))
        state = new_item_dialog.BugPageState(
            "http://127.0.0.1/console/review.html#owner=builds", new_item_dialog.PageViewport(1280, 800, True),
            2.4, ("Could not load brain.",), (), "Type All · State Open · Owner <builds>", True)
        request = self.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id)
        viewport = new_item_dialog.PageViewport(1280, 800, True)
        created = cache.create_submission(
            replace(request, page="review", evidence=evidence, page_state=state),
            screenshot=new_item_dialog.PageScreenshot(base64.b64decode(PNG), viewport))
        self.assertIn(b"Screenshot of Review", cache.get().body(created.key))
        self.assertEqual(created.saved.details.evidence, evidence)
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(snapshot.records[created.key].state, review_items.ReviewState.WAITING)
        card = snapshot.body(created.key).decode()
        self.assertNotIn('<h3>Page data</h3>', card)
        self.assertNotIn('<summary>Page details</summary>', card)
        self.assertIn('<figure><a data-image-zoom href="', card)
        self.assertIn(f'id={review_submissions.PAGE_SCREENSHOT.id}" loading="lazy" alt="Screenshot of Review"', card)
        self.assertIn('<figcaption>Screenshot of Review</figcaption>', card)

    def test_moved_reports_display_the_original_source_unit(self) -> None:
        owner = self.ready_submission_recipient()
        unit = self.fixture.unit
        reports: list[investigation.Investigation] = []
        for kind in investigation.InvestigationKind:
            request = self.submission_request(new_item_dialog.SubmissionKind(kind.value), unit.id)
            origin = new_item_dialog.ReviewSubmission(
                request.request_id, 'a'*64, request.evidence, ())
            reports.append(investigation.write_record(owner.id, request.words, request.words, kind=kind,
                                               waiting_why='The owner checks the report.', submission=origin))
        snapshot = review_page.build_snapshot(self.root)
        owner_html = snapshot.names.html(owner.id, owner.name)
        unit_html = snapshot.names.html(unit.id, unit.name)
        for report in reports:
            with self.subTest(kind=report.kind):
                key = f'investigation/{owner.id}/{report.id}'
                entry = review_page.card_entry(snapshot.records[key], snapshot.members, snapshot.names, snapshot.zone)
                self.assertEqual((entry['owner'], entry['ownerName']), (owner.id, owner.name))
                self.assertEqual((entry['sourceOwner'], entry['sourceName']), (unit.id, unit.name))
                details = retained_body(snapshot, key).decode()
                self.assertIn(f'Owner: {owner_html} · Source: {unit_html}</p>', details)

    def test_each_worker_build_writes_one_report_line_with_its_count_seconds_and_cause(self) -> None:
        lines: list[str] = []
        pack = review_page.pack_complete_snapshot

        def slow_pack(snapshot: review_page.ReviewSnapshot, started: float) -> review_page.ReviewSnapshot:
            time.sleep(0.3)
            return pack(snapshot, started)

        _ = self.enterContext(patch.object(review_page, 'pack_complete_snapshot', slow_pack))
        cache = review_page.ReviewSnapshotCache(self.root, report=lines.append)
        self.addCleanup(cache.close)
        _ = cache.get()
        while len(lines) < 2:
            built = len(lines)
            cache.invalidate()
            cache.synchronize()
            self.assertEqual(len(lines), built + 1)
        first = re.fullmatch(r'Review build 1: (\d+\.\d\d) s, CPU \d+\.\d\d s \(asked\): (.+)', lines[0])
        assert first is not None, lines[0]
        steps = [part.rpartition(' ') for part in first[2].split(', ')]
        self.assertEqual([name for name, _, _ in steps], [
            'actions', 'questions', 'ranges and ledgers', 'documents', 'changes', 'List publication', 'investigations',
            'proposals', 'efficiencies', 'order', 'handoffs', 'cards', 'List records', 'page', 'clean-up'])
        self.assertGreaterEqual(float(steps[-2][2]), 0.3)
        # Each shown number is rounded. A pause outside the steps can only make their sum smaller than the total.
        self.assertLessEqual(sum(float(seconds) for _, _, seconds in steps), float(first[1]) + 0.1)
        self.assertRegex(lines[1], r'^Review build 2: \d+\.\d\d s, CPU \d+\.\d\d s \(asked\)$')

    def test_send_rejects_a_snapshot_built_before_publication(self) -> None:
        owner = self.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(self.root)
        self.addCleanup(cache.close)
        previous = cache.get()
        entered, release = threading.Event(), threading.Event()
        original = review_page.build_snapshot

        def rebuild(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            snapshot = original(root, prepared=prepared)
            if not entered.is_set():
                entered.set()
                if not release.wait(TEST_HANG_GUARD_SECS):
                    raise TimeoutError('The test did not release the snapshot.')
            return snapshot

        with patch.object(review_page, 'build_snapshot', side_effect=rebuild):
            cache.invalidate()
            self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
            try:
                created = cache.create_submission(self.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id))
                self.assertNotIn(created.key, previous.records)
                self.assertIn(created.key, cache.get().records)
            finally:
                release.set()
            cache.synchronize()
            self.assertIn(created.key, cache.get().records)

    def test_a_pending_screenshot_at_server_start_does_not_stop_the_first_snapshot(self) -> None:
        owner = self.ready_submission_recipient()
        previous = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        created = previous.create_submission(self.submission_request(new_item_dialog.SubmissionKind.BUG, owner.id))
        saved = created.saved
        target = new_item_dialog.ScopedSubmissionKey(saved.kind, saved.recipient_id, saved.id, saved.request_id)
        screenshot = new_item_dialog.PageScreenshot(b'fixture screenshot', new_item_dialog.PageViewport(100, 100, False))
        published = Mock()
        cache = review_page.ReviewSnapshotCache(self.root, interval=0.02, start_worker=False, initialize_on_start=True,
                                                on_review_publication=published)
        self.addCleanup(cache.close)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original = review_page.build_snapshot
        built = Mock()

        def build(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            snapshot = original(root, prepared=prepared)
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError('The test did not release the snapshot.')
            built()
            return snapshot

        with patch.object(review_page, 'build_snapshot', side_effect=build):
            cache.start()
            self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
            # The first build has already read the records when each of these writers comes.
            attached = cache.attach_deferred_page_screenshot(target, screenshot)
            cache.publish_submission_evidence(saved.request_id)
            cache.publish_delivery_result(created.key)
            self.assertIs(attached, review_submissions.ScreenshotAttachment.ATTACHED)
            release.set()
            cache.synchronize()
            submission = review_items.submission_origin(cache.get().records[created.key])
        assert isinstance(submission, new_item_dialog.ReviewSubmission)
        self.assertIn(review_submissions.PAGE_SCREENSHOT, submission.images)
        # The first build publishes, then one more build reads the records that changed during it.
        self.assertEqual((built.call_count, published.call_count), (2, 2))

    def test_sent_proposal_uses_its_own_prerequisite(self) -> None:
        owner = self.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        created = cache.create_submission(self.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id))
        source = created.saved.path
        related = source.parent / 'prerequisite.md'
        _ = source.write_text(source.read_text().replace('---\n', '---\ndepends_on: [prerequisite]\n', 1))
        for proposer, expected in ((self.fixture.unit.id, str(related)), ('another-owner', '')):
            with self.subTest(proposer=proposer):
                _ = related.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                                       + f'proposed_by: {proposer}\n---\n')
                fresh = review_page.build_snapshot(self.root)
                retained = fresh.records[created.key]
                self.assertEqual(retained.queue_after, expected)
                self.assertEqual(review_items.read_current(self.root, retained, fresh.members), retained)

    def test_current_proposal_prerequisite_precedes_an_archive_with_the_same_name(self) -> None:
        owner = self.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        request = self.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id)
        created = cache.create_submission(request)
        source = created.saved.path
        _ = source.write_text(source.read_text().replace('---\n', '---\ndepends_on: [aardvark]\n', 1))
        current = source.with_name('aardvark.md')
        archived = source.parent / 'archive' / current.name
        archived.parent.mkdir()
        header = ('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                  f'proposed_by: {self.fixture.unit.id}\n---\n')
        _ = archived.write_text(header)
        archive_cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        archive_snapshot = archive_cache.get()
        record = archive_snapshot.records[created.key]
        self.assertEqual(record.queue_after, str(archived))
        with (patch('scripts.production.record_store.known_folders',
                    side_effect=AssertionError('The exact read scanned folders.')),
              patch.object(review_items, 'store_paths', side_effect=AssertionError('The exact read listed records.'))):
            self.assertEqual(review_items.read_current(self.root, record, archive_snapshot.members), record)
            retry = archive_cache.create_submission(request)
            self.assertEqual(retry.version, archive_snapshot.version)
            outcome = archive_cache.save(
                self.card_body(archive_snapshot, created.key, 'question', 'Which archive supplied the prerequisite?'),
                self.status)
            self.assertEqual(outcome.answer, 'question sent')
            assert isinstance(outcome.item, review_items.ReviewItem)
            self.assertEqual(outcome.item.queue_after, str(archived))

        _ = current.write_text(header)
        rebuilt = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        snapshot = rebuilt.get()
        record = snapshot.records[created.key]
        self.assertEqual(record.queue_after, str(current))
        self.assertEqual(review_items.read_current(self.root, record, snapshot.members), record)
        outcome = rebuilt.save(self.card_body(snapshot, created.key, 'feedback', 'Check the current prerequisite.'),
                               self.status)
        self.assertEqual(outcome.answer, 'feedback sent')

    def test_save_sent_proposal_with_local_urgency_times(self) -> None:
        owner = self.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        local_time = datetime(2026, 11, 30, 15, 30)
        for level in (urgency.Urgency(urgency.SOON, due=local_time), urgency.mark(local_time)):
            with self.subTest(level=level.level):
                request = self.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id)
                created = cache.create_submission(replace(request, words=f'Check the {level.level} Proposal.'))
                _ = proposal_issue.set_urgency(created.saved.path, level, local_time.date())
                rebuilt = review_page.ReviewSnapshotCache(self.root, start_worker=False)
                snapshot = rebuilt.get()
                time = local_time.replace(tzinfo=snapshot.zone)
                expected = replace(level, due=time if level.due else None, marked=time if level.marked else None)
                self.assertEqual(snapshot.records[created.key].urgency, expected)
                outcome = rebuilt.save(self.card_body(snapshot, created.key, 'feedback', 'Check the urgency.'),
                                       self.status)
                self.assertEqual(outcome.answer, 'feedback sent')
                self.assertIsInstance(outcome.detail, review_page.ClosedReviewDetail)
                assert isinstance(outcome.item, review_items.ReviewItem)
                self.assertEqual(outcome.item.urgency, expected)

    def test_asking_a_sent_proposal_keeps_its_card_after_the_reply_wait_changes(self) -> None:
        owner = self.ready_submission_recipient()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        created = cache.create_submission(self.submission_request(new_item_dialog.SubmissionKind.PROPOSAL, owner.id))
        self.assertTrue(review_submissions.answer(created.saved.key, 'The proposal is ready.',
                                                created.saved.owner))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        words = 'Which checks should the proposal run?'
        before = cache.get()
        self.assertEqual(before.records[created.key].state, review_items.ReviewState.OPEN)
        reply = cache.save(self.card_body(before, created.key, 'question', words), self.status)
        self.assertEqual(reply.answer, 'question sent')
        self.assertIsInstance(reply.detail, review_page.ClosedReviewDetail)
        snapshot = cache.get()
        record = snapshot.records[created.key]
        self.assertEqual((record.state, record.waiting_why), (review_items.ReviewState.WAITING, words))
        origin = review_items.submission_origin(record)
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        self.assertEqual(origin.request_id, created.saved.request_id)
        self.assertNotEqual(origin.reply_exchange, created.saved.details.reply_exchange)
        self.assertEqual(snapshot.submission_keys[origin.request_id], created.key)
        self.assertIn(words.encode(), retained_body(snapshot, created.key))

    def test_legacy_question_titles_are_short_but_search_and_details_keep_the_full_text(self) -> None:
        key = self.question()
        source = next(item.source for item in review_items.read(self.root) if item.key == key)
        assert isinstance(source, review_items.QuestionSource)
        path = source.record.path
        original = path.read_text()
        for title in ('Long <title> '+ 'x'*100, 'Short <title>\nThe full question follows.'):
            with self.subTest(title=title):
                item = source.record.item.copy()
                item['text'] = title
                item['parts'] = update_registration.QuestionParts(ask=title, context='Context remains visible.',
                    items=[], choices=[], recommend='')
                registration_line = next(line for line in original.splitlines() if line.startswith('registration: '))
                _ = path.write_text(original.replace(registration_line, 'registration: '+json.dumps(item)))
                snapshot = review_page.build_snapshot(self.root)
                self.assert_index_title(snapshot.records[key], title)
                self.assertEqual(snapshot.title_limit, 100)
                detail = snapshot.body(key).decode()
                for line in title.splitlines():
                    self.assertIn(html.escape(line), detail)
                self.assertIn('Context remains visible.', detail)

    def test_question_links_its_ask_and_context_to_the_saved_list_item_and_tag(self) -> None:
        keeper = fixture_member('producer', name='morty').id
        target = the_list.add(keeper, 'Compare <the> results', owner=self.fixture.unit.id,
                              source='test', changes={}, number=2262)
        _ = the_list.add_tag(keeper, target.id, list_records.Tag('gpuhana'), source='test')
        key = self.fixture.file_user_question(
            question='Can we check item 2262?\n\nUse List 2262 after 3 runs. Read #gpuhana, not #other.')
        snapshot = review_page.build_snapshot(self.root)
        with patch.object(list_records, 'load', side_effect=AssertionError('A Review body read a List item.')):
            body = snapshot.body(key).decode()
        place = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(keeper, target.number, only_item=True)
        href = html.escape(place)
        anchor = (f'<a class="list-number-reference" data-review-item-link="" aria-haspopup="dialog" href="{href}"'
                  ' title="Compare &lt;the&gt; results">2262</a>')
        self.assertIn(f'check item {anchor}?', body)
        self.assertIn(f'Use List {anchor} after 3 runs.', body)
        studio = '/console/?' + urlencode({'page': 'studio', 'at.studio': page_frame.STUDIO_PAGE_PATH
                                           + page_frame.list_tag_fragment('gpuhana')})
        self.assertIn(f'Read <a class="list-number-reference" target="_top" href="{html.escape(studio)}">#gpuhana</a>, not #other.', body)

    def test_question_at_the_title_limit_shows_its_full_text_once_in_details(self) -> None:
        key = self.question()
        source = next(item.source for item in review_items.read(self.root) if item.key == key)
        assert isinstance(source, review_items.QuestionSource)
        title = 'W'*100
        for structured in (False, True):
            with self.subTest(structured=structured):
                source.record.item['text'] = title
                source.record.item['question'] = title
                if structured:
                    source.record.item['parts'] = update_registration.QuestionParts(
                        ask=title, context='', items=[], choices=[], recommend='')
                else:
                    _ = source.record.item.pop('parts', None)
                update_registration.write_question_record(source.record)
                snapshot = review_page.build_snapshot(self.root)
                self.assert_index_title(snapshot.records[key], title)
                self.assertEqual(snapshot.title_limit, len(title))
                detail = snapshot.render_body(snapshot.records[key], snapshot.assets).decode().split('data-review-body>', 1)[1]
                self.assertEqual(detail.count(title), 1)
                self.assertNotIn('<h3>Item</h3>', detail)

    def test_short_change_title_appears_in_the_item_section(self) -> None:
        item = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        title = 'Check the spacing'
        detail = self.card_details(replace(item, title=title))
        self.assertIn('<h3>Item</h3><p>'+title+'</p>', detail)
        self.assertEqual(detail.split('<div data-review-body>', 1)[0].count(title), 1)

    def test_question_with_a_distinct_ask_shows_title_and_ask_once_in_details(self) -> None:
        key = self.question()
        source = next(item.source for item in review_items.read(self.root) if item.key == key)
        assert isinstance(source, review_items.QuestionSource)
        title, ask = 'Layout choice', 'Which width should the page use?'
        source.record.item['text'] = title
        source.record.item['parts'] = update_registration.QuestionParts(
            ask=ask, context='Choose the width.', items=[], choices=[], recommend='')
        update_registration.write_question_record(source.record)
        snapshot = review_page.build_snapshot(self.root)
        detail = snapshot.render_body(snapshot.records[key], snapshot.assets).decode()
        self.assertIn('<h3>Item</h3><p>'+title+'</p>', detail)
        self.assertEqual(detail.count(title), 1)
        self.assertEqual(detail.count(ask), 1)
        self.assertIn('Choose the width.', detail)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_card_shows_the_title_ask_and_feedback_once(self) -> None:
        self.use_legacy_change_index()
        long_title = 'W'*100
        equal = self.fixture.file_user_question(long_title, question=long_title)
        title, ask = 'Layout choice', 'Which width should the page use?'
        distinct = self.question(title)
        source = next(item.source for item in review_items.read(self.root) if item.key == distinct)
        assert isinstance(source, review_items.QuestionSource)
        source.record.item['parts'] = update_registration.QuestionParts(
            ask=ask, context='Choose the width.', items=[], choices=[], recommend='')
        update_registration.write_question_record(source.record)
        change, words = 'page-owner/C1', 'Adjust the spacing.'
        _ = review_page.submit(self.root, self.body(change, 'feedback', words), self.status)

        page = browser_markup(self.root)
        cases = json.dumps([(equal, [long_title]), (distinct, [title, ask]), (change, [words])])
        probe = r'''<script>
(async()=>{
 const failures=[];
 try{
  frameElement.style.width='1280px';frameElement.style.height='820px';
  document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
  for(const [key,phrases] of CASES){
   const row=document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
   if(!row) throw new Error('The row is missing: '+key);
   row.querySelector('.list-toggle').click();
   const end=performance.now()+8000;
   while(!recordDetails(row)?.querySelector('.review-panel')){
    if(performance.now()>end) throw new Error('The card did not load: '+key);
    await nextFrame();
   }
   const detail=recordDetails(row);
   if(!fixtureBodies[key].includes('data-review-summary') || detail.querySelector('[data-review-summary]'))
    failures.push(key+': the response summary stays outside the card.');
   const shown=detail.innerText;
   for(const phrase of phrases){
    if(shown.split(phrase).length!==2) failures.push(key+': the card shows '+phrase+' once.');
   }
  }
 }catch(error){failures.push(String(error));}
 await fixtureFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''.replace('CASES', cases)
        markup = page.replace('</body>', probe+'</body>').encode()
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    def test_investigation_shows_its_question_title_once_in_details(self) -> None:
        title = 'Why did the gate stop?'
        filed = investigation.write_record(self.fixture.unit.id, title, title, waiting_why='The owner must complete the investigation.')
        with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
            investigation_record = investigation.answer(filed.owner, filed.id, 'The test failed. The repair is ready.')
        item = next(item for item in review_items.read(self.root)
                    if item.key == f'investigation/{investigation_record.owner}/{investigation_record.id}')
        self.assertEqual(item.title, investigation_record.question)
        detail = self.card_details(item).split('data-review-body>', 1)[1]
        self.assertIn('<h3>You asked</h3>', detail)
        self.assertEqual(detail.count(html.escape(item.title)), 1)
        self.assertNotIn('<h3>Item</h3>', detail)
        self.assertIn(html.escape(investigation_record.answer), detail)

    def change_with_dates(self, merged: str, day: str, verdict: str = 'works') -> review_items.ReviewItem:
        item = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        source = item.source
        assert isinstance(source, review_items.ChangeSource)
        row = {**source.row, 'Merged': merged, 'Date': day, 'Verdict': verdict}
        return review_items.change_item(source.path, row, source.assignment, staff.snapshot(), item.queue,
                                        source.path, source.slots, zone=user_zone())

    def linked_card(self, item: review_items.ReviewItem) -> str:
        snapshot = review_page.build_snapshot(self.root)
        assets: dict[str, str] = {}
        review_page.retain_asset(item, assets)
        keeper = self.fixture.unit.id
        return review_page.details(item, review_page.ReviewBodyInputs(
            snapshot.browser, snapshot.members, snapshot.words_rows, assets, snapshot.zone, snapshot.names,
            linked_change=change_page.LinkedChange(keeper, 'L1', keeper, keeper)))

    def date_cards(self, item: review_items.ReviewItem) -> tuple[str, str]:
        # Random hexadecimal values can contain the year 1970.
        with (patch.object(change_browser, 'row_token', return_value='token'),
              patch.object(change_review, 'image_path', return_value='/change-images/aaaaaaaaaaaa/image.png'),
              patch.object(review_page, 'record_revision', return_value='revision'),
              patch.object(review_page, 'linked_change_revision', return_value='revision')):
            return self.card_details(item), self.linked_card(item)

    def test_a_change_date_is_its_merge_date_or_its_verdict_date(self) -> None:
        for merged, day in (('', 20), ('4ed9960e42 on main', 20), ('2026-11-18 4ed9960e42', 18)):
            with self.subTest(merged=merged):
                item = self.change_with_dates(merged, '2026-11-20')
                self.assertEqual(item.times.filed, datetime(2026, 11, day, tzinfo=user_zone()))
                self.assertEqual(item.undated_log, ())
                for card in self.date_cards(item):
                    self.assertIn(f'Nov {day} 00:00</time>', card)
                    self.assertNotIn('1970', card)

    def test_a_change_with_no_date_shows_no_date_and_no_age(self) -> None:
        for verdict in ('works', ''):
            with self.subTest(verdict=verdict):
                item = self.change_with_dates('4ed9960e42 on main', '', verdict)
                absent = review_items.NoReviewDate.ABSENT
                self.assertEqual(item.times, review_items.ReviewTimes(absent, absent))
                self.assertEqual(item.log, ())
                members = staff.snapshot()
                entry = review_page.card_entry(item, members, staff_names.StaffNames(members), user_zone())
                self.assertEqual((entry['filed'], entry['updated']), (0, ''))
                for card in self.date_cards(item):
                    self.assertIn('Filed for your check', card)
                    for text in ('1970', 'Jan 01', '<time'):
                        self.assertNotIn(text, card)

    def test_a_waiting_change_with_no_date_stays_before_a_dated_change(self) -> None:
        undated = self.change_with_dates('4ed9960e42 on main', '', '')
        dated = replace(self.change_with_dates('2026-11-18 4ed9960e42', '', ''), key='dated', queue_key='dated')
        self.assertEqual(review_items.ordered([dated, undated], None, user_zone()), [undated, dated])

    def test_change_shows_its_title_once_when_the_proof_contains_it(self) -> None:
        item = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        assert isinstance(item.source, review_items.ChangeSource)
        title = 'The spacing agrees'
        source = replace(item.source, row={**item.source.row, 'What you see': title})
        detail = self.card_details(replace(item, title=title, source=source)).split('data-review-body>', 1)[1]
        self.assertIn('<h3>Proof</h3><p>'+title+'</p>', detail)
        self.assertEqual(detail.split('<img ', 1)[0].count(title), 1)
        self.assertNotIn('<h3>Item</h3>', detail)

    def test_each_review_type_limits_the_title_and_keeps_it_in_details(self) -> None:
        _ = self.question()
        title = 'A full <title> '+ 'x'*100+'\nMore facts.'
        _ = self.investigation()
        _ = self.decisions()
        for item in review_items.read(self.root):
            with self.subTest(kind=item.type):
                item = replace(item, title=title)
                self.assert_index_title(item, title)
                detail = self.card_details(item)
                for line in title.splitlines():
                    self.assertIn(html.escape(line), detail)

    def test_render_reads_the_title_limit_once_for_all_rows_and_details(self) -> None:
        title = 'A title '+ 'x'*70
        _ = self.question(title)
        _ = self.investigation()
        reads: list[str] = []
        read_config = conf.read_or_repository

        class TitleLimit:
            def whole(self, key: str) -> int:
                if key == 'question_title_max_chars':
                    reads.append(key)
                    return 40
                # The Git history read takes its time limit from the same file.
                return read_config('production', missing_keys_from_repository=True).whole(key)

        def config(stem: str, *, missing_keys_from_repository: bool = False) -> conf.ConfigRead | TitleLimit:
            if stem == 'production':
                return TitleLimit()
            return read_config(stem, missing_keys_from_repository=missing_keys_from_repository)

        with patch.object(conf, 'read_or_repository', side_effect=config):
            rendered = review_page.render(self.root).decode()
        self.assertEqual(reads, ['question_title_max_chars'])
        self.assertIn('data-title-limit="40"', rendered)
        self.assertIn(title, rendered.split('data-review-index>', 1)[1].split('</script>', 1)[0])

    def test_review_scope_after_numbered_proposal_publish(self) -> None:
        folder = self.fixture.temporary / 'published-proposals'
        folder.mkdir()
        path = folder / 'smaller-checks.md'
        draft = self.fixture.temporary / 'draft.md'
        _ = draft.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
                             + f'proposed_by: {self.fixture.unit.id}\n---\n# Smaller checks\n\nRun fewer checks.\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Proposals:** {folder}\n')
        _ = proposal_issue.publish_numbered_draft(path, draft, date(2026, 12, 2))
        key = review_items.proposal_record_key(path)
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(key, snapshot.records)
        _ = self.assert_filed_decision(snapshot, key, list_records.ReportKind.PROPOSAL)
        self.assertIn(b'Run fewer checks.', retained_body(snapshot, key))

    def test_review_scope_after_efficiency_record_command(self) -> None:
        folder = self.fixture.temporary / 'nightly-review'
        report = folder / '2026-12-02' / 'report.md'
        report.parent.mkdir(parents=True)
        _ = report.write_text('# Faster checks\n\n**Target:** tests\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Efficiency ledger:** {folder / "ledger.md"}\n')
        _ = write_config_fixture(conf.path('nightly_review'), 'title_characters=90\n')
        with (patch.object(candidates, 'state_root', return_value=folder),
              patch.dict(os.environ, {'NIGHTLY_REVIEW_NOTE': str(folder / 'note.md')}), redirect_stdout(io.StringIO())):
            self.assertEqual(candidates.main(['record', str(report)]), 0)
        key = f'efficiency/{folder / "ledger.md"}/0'
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(key, snapshot.records)
        row = self.assert_filed_decision(snapshot, key, list_records.ReportKind.EFFICIENCY)
        self.assertIn(list_records.Tag("efficiency"), row.tags)
        self.assertIn(b'Faster checks', retained_body(snapshot, key))

    def test_generated_style_proposal_saves_its_list_report_before_receipt(self) -> None:
        folder = self.fixture.temporary / 'style-proposals'
        folder.mkdir()
        path = folder / 'check-style.md'
        template = folder / 'template.txt'
        result = folder / 'receipt.txt'
        _ = template.write_text('---\nstatus: open\n---\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Proposals:** {folder}\n')
        owner = staff.snapshot().by_doc(local_machine(), doc.resolve())
        assert owner is not None
        def publish() -> bool:
            return proposal_issue.create(
                path, "alpha", "a", self.fixture.unit.id, ["style"], "names",
                "alpha", "blob", 1, "Check the example.", template, date(2026, 12, 2),
                initial_fields={}, owner=owner.id, result_file=result)

        with (patch.object(the_list, "file_report", side_effect=OSError("The List save failed.")),
              self.assertRaisesRegex(OSError, "The List save failed.")):
            _ = publish()
        self.assertTrue(path.is_file())
        self.assertFalse(result.exists())
        self.assertFalse(publish())
        self.assertEqual(result.read_text(), str(path))
        snapshot = review_page.build_snapshot(self.root)
        _ = self.assert_filed_decision(snapshot, review_items.proposal_record_key(path), list_records.ReportKind.PROPOSAL)

    def test_raw_investigation_filing_saves_its_list_report(self) -> None:
        owner = self.fixture.unit.id
        report = investigation.file(owner, "Why did the check stop?", "Inspect the report.",
                                    waiting_why="The owner checks the report.")
        key = review_items.investigation_record_key(report)
        snapshot = review_page.build_snapshot(self.root)
        row = self.assert_filed_decision(snapshot, key, list_records.ReportKind.INVESTIGATION)
        self.assertEqual(report.list_destination, snapshot.records[key].moved_report)
        self.assertEqual(row.title, report.title)

    def test_improvement_entry_and_typed_report_keep_the_same_chat_key(self) -> None:
        ledger = self.fixture.temporary / 'improvements.md'
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Improvement queue:** {ledger}\n')
        members = staff.snapshot()
        owner = members.by_doc(local_machine(), doc.resolve())
        assert owner is not None
        title = 'Keep the test result with the log'
        destination = decision_items.add_improvement(owner.id, title, members)
        self.assertEqual(decision_items.add_improvement(owner.id, title, members), destination)
        self.assertEqual(len(ledger.read_text().splitlines()), 1)
        key = f'proposal/backlog: {ledger}: {title}'
        snapshot = review_page.build_snapshot(self.root)
        _ = self.assert_filed_decision(snapshot, key, list_records.ReportKind.PROPOSAL)
        self.assertEqual(snapshot.records[key].text, f'{title}\n{ledger}')
        self.assertEqual(snapshot.records[key].actions, ())

    def test_a_refused_improvement_title_saves_after_one_change(self) -> None:
        """List 2237: the title of one improvement gets one refusal, and a save clears it."""
        ledger = self.fixture.temporary / 'improvements.md'
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Improvement queue:** {ledger}\n')
        members = staff.snapshot()
        owner = members.by_doc(local_machine(), doc.resolve())
        assert owner is not None
        refused = review.QuestionReviewFailed('', ('Name the result.',))
        with patch.object(review, 'review_question', return_value=refused) as reader:
            with self.assertRaisesRegex(ValueError, 'Name the result.'):
                _ = decision_items.add_improvement(owner.id, 'Keep the result', members)
            self.assertFalse(ledger.exists())
            title = 'Keep the test result with the log'
            _ = decision_items.add_improvement(owner.id, title, members)
            reader.assert_called_once()
            self.assertIn(title, ledger.read_text())
            with self.assertRaisesRegex(ValueError, 'Name the result.'):
                _ = decision_items.add_improvement(owner.id, 'Show the result', members)
            self.assertEqual(reader.call_count, 2)

    def test_review_scope_after_an_action_and_reply(self) -> None:
        proposal, efficiency = self.decisions()
        report = self.legacy_investigation()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        with patch.object(the_list, 'file_exchanges', side_effect=OSError('The List save failed.')):
            for key in (review_items.investigation_record_key(report), proposal, efficiency):
                with self.subTest(key=key):
                    before = cache.get()
                    fields = self.body(key, 'question', 'Does the new check pass?') + '&' + urlencode({
                        'revision': review_page.record_revision(before.records[key], before.assets, before.members)})
                    saved = cache.save(fields, self.status)
                    with self.subTest(boundary='save reply'):
                        self.assertIsInstance(saved.detail, review_page.ClosedReviewDetail)
                    assert isinstance(saved.delivery, change_page.MessageDelivery)
                    request = self.status.slots(saved.delivery.page, saved.delivery.row).question
                    assert isinstance(request, change_page.OpenQuestion)
                    _ = answer_as_owner(key, 'The new check passes.', request.question_id, self.status)
                    refreshed = review_page.build_snapshot(self.root)
                    self.assertEqual(refreshed.records[key].state, review_items.ReviewState.OPEN)
                    self.assert_studio_report(refreshed, key,
                                              page_frame.STUDIO_PAGE_PATH + '?' + urlencode({'report': key}))

    def test_review_scope_after_the_list_handoff_disappears(self) -> None:
        _ = fixture_member('producer', name='morty')
        proposal, efficiency = self.decisions()
        record = self.legacy_investigation()
        investigation_key = review_items.investigation_record_key(record)
        members = staff.snapshot()
        source = {item.key: item for item in review_items.read(self.root, members=members)}
        report = source[investigation_key].source
        assert isinstance(report, review_items.InvestigationSource)
        destinations = {investigation_key: investigation_items.file_item(report, members)}
        for kind, key in (('proposal', proposal), ('efficiency', efficiency)):
            destinations[key] = decision_items.file_item(decision_items.DECISIONS[kind], source[key], members)
        before = review_page.build_snapshot(self.root)
        moved: dict[Path, record_store.FileStamp] = {}
        for key, destination in destinations.items():
            self.assertTrue(review_items.on_list(before.records[key]))
            url = review_page.filed_item_target(destination, before.item_targets).studio_url()
            self.assert_studio_report(before, key, url)
            path = list_records.folder(destination.keeper) / f'L{destination.number}.md'
            path.unlink()
            moved[path] = review_page.source_stamp(path)
        after = review_page.refresh_list_handoffs(before, moved, review_root=self.root)
        for key in destinations:
            self.assertFalse(review_items.on_list(after.records[key]))
            self.assert_studio_report(after, key, page_frame.STUDIO_PAGE_PATH + '?' + urlencode({'report': key}))

    def test_delivered_efficiencies_share_list_reads(self) -> None:
        def check_reads(reads: Mock, expected_full: int) -> None:
            all_items = list_records.AllItems.INCLUDED
            selections: list[object] = [call.kwargs.get("only_items", all_items) for call in reads.call_args_list]
            self.assertEqual(sum(ids is all_items for ids in selections), expected_full)
            self.assertEqual([ids for ids in selections if ids is not all_items], [holders] if holders else [])

        keeper = fixture_member("producer", name="morty").id
        list_settings.write_routes(list_records.folder(keeper), {list_settings.Family.EFFICIENCY: list_settings.Route.MOVED})
        ledger = self.fixture.temporary / "ledger.md"
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f"- **Efficiency ledger:** {ledger}\n")
        before = review_page.build_snapshot(self.root)
        index = the_list.handoff_index_path()
        keys: list[str] = []
        holders: set[str] = set()
        _ = the_list.add(keeper, "Other work", owner=keeper, source="test", changes={})
        for count in (0, 1, 4):
            pending = [candidates.ledger_candidate(f"- 2026-11-01 tests: Faster check {n} — proposed")
                       for n in range(len(keys), count)]
            with redirect_stdout(io.StringIO()):
                filed = decision_items.file_new_efficiencies(ledger, self.root / "report.md",
                                                             pending, before.members)
            holders.update(filed)
            for identity in filed:
                _ = the_list.update(keeper, identity, {"state": list_records.ItemState.WORKING}, source="morty")
                item = the_list.update(keeper, identity, {"state": list_records.ItemState.DELIVERED,
                                                           "next_step": "Nothing is open."}, source="morty")
                assert isinstance(item.report, list_records.ListReport)
                keys.append(item.report.evidence_key)
            self.assertEqual(len(keys), count)
            with patch.object(list_records, "scan_list_records", wraps=list_records.scan_list_records) as reads:
                refreshed = review_page.refresh_list_handoffs(
                    before, {index: review_page.source_stamp(index)}, review_root=self.root)
                with self.subTest(count=count, build="refresh"):
                    check_reads(reads, 0)
                reads.reset_mock()
                full = review_page.build_snapshot(self.root)
                with self.subTest(count=count, build="full"):
                    check_reads(reads, 1)
            for snapshot in (refreshed, full):
                for key in keys:
                    self.assertEqual(snapshot.list_detail_records[key].state, review_items.ReviewState.DONE)

    def test_efficiency_lines_become_tagged_list_items_that_close_as_declined_or_assign_as_approved(self) -> None:
        keeper = fixture_member("producer", name="morty")
        unit = fixture_member("producer", name="ledger-owner")
        _ = write_config_fixture(self.fixture.temporary / 'config/nightly_review.conf', 'state_folder=nightly-review\n')
        ledger = self.fixture.temporary / 'efficiency.md'
        _ = ledger.write_text('- 2026-11-01 tests: Faster checks — proposed\n'
                              + '- 2026-11-02 tests: An old change — declined\n'
                              + '- 2026-11-03 tests: Fewer builds — proposed\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Efficiency ledger:** {ledger}\n')
        open_key, closed_key = f'efficiency/{ledger}/0', f'efficiency/{ledger}/1'
        with patch.object(review_link, 'review_root', return_value=self.root), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(decision_items.move('efficiency', write=True), 0)
            self.assertEqual(decision_items.move('efficiency', write=True), 0)
        self.assertEqual(output.getvalue().splitlines(),
                         ['3 efficiencies move: 2 open, 1 closed.', '0 List items of efficiencies get the tag efficiency.',
                          '0 List items of closed efficiencies close.', 'List 1 · tests: Faster checks',
                          'List 2 · tests: An old change', 'List 3 · tests: Fewer builds',
                          '0 efficiencies move: 0 open, 0 closed.', '0 List items of efficiencies get the tag efficiency.',
                          '0 List items of closed efficiencies close.'])
        opened, closed, _ = sorted(the_list.records(keeper.id, include_closed=True), key=lambda row: row.number)
        efficiency = list_records.Tag('efficiency')
        self.assertEqual((opened.title, opened.state, opened.tags), ('tests: Faster checks', list_records.ItemState.NEW, (efficiency,)))
        self.assertEqual((closed.state, closed.tags, closed.closing_words),
                         (list_records.ItemState.CLOSED, (efficiency,), 'The efficiency ledger records: declined.'))
        self.assertEqual([row.report for row in (opened, closed)],
                         [list_records.ListReport(list_records.ReportKind.EFFICIENCY, key, title)
                          for key, title in ((open_key, 'tests: Faster checks'), (closed_key, 'tests: An old change'))])
        snapshot = review_page.build_snapshot(self.root)
        self.assertFalse([entry['key'] for entry in snapshot.entries if entry['key'].startswith('efficiency/')])
        with self.assertRaises(review_page.OpenStudioReport):
            _ = snapshot.body(open_key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=f'{keeper.id}/L1')
        detail = list_page.render_item_detail(
            self.root, list_page.ListRecord(keeper.id, opened), status=change_page.DeliveryStatus(self.root),
            review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('value="top">Make top priority</button>', detail)
        self.assertNotIn('value="approve"', detail)
        self.assertNotIn('value="decline"', detail)
        _ = the_list.update(keeper.id, 'L3', {'owner': unit.id}, source='morty')
        lines = ledger.read_text().splitlines()
        self.assertTrue(lines[2].endswith(' — proposed'))
        self.assertEqual([(event.words, event.who) for event in efficiency_reviews.read(ledger)['E3'].log],
                         [('moved to List item 3', 'nate'), ('Approve: #3 assigned to ledger-owner', 'nate')])
        self.assertIs(efficiency_reviews.read(ledger)['E3'].mark, review_events.ReviewMark.DONE)
        with patch.object(review_link, 'review_root', return_value=self.root), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(decision_items.move('efficiency', write=True), 0)
        self.assertIn('0 List items of closed efficiencies close.', output.getvalue().splitlines())
        self.assertIs(list_records.load(keeper.id, 'L3').state, list_records.ItemState.NEW)
        _ = the_list.close(keeper.id, 'L3', 'Done with it.', source='morty')
        self.assertTrue(ledger.read_text().splitlines()[2].endswith(' — proposed'))
        _ = the_list.close(keeper.id, 'L1', 'Not now.', source=list_records.PAGE_SOURCE)
        self.assertTrue(ledger.read_text().splitlines()[0].endswith(' — declined'))
        self.assertEqual([event.words for event in efficiency_reviews.read(ledger)['E1'].log],
                         ['moved to List item 1', 'Decline: #1 closed'])
        done = list_records.load(keeper.id, 'L1')
        self.assertEqual((done.state, done.closing_words), (list_records.ItemState.CLOSED, 'Not now.'))

        with self.subTest(source='producer command'):
            producer = fixture_member('producer', name='brain')
            with ledger.open('a', encoding='utf-8') as stream:
                _ = stream.write('- 2026-11-04 tests: Shorter checks — proposed\n')
            with patch.object(review_link, 'review_root', return_value=self.root), redirect_stdout(io.StringIO()):
                self.assertEqual(decision_items.move('efficiency', write=True), 0)
            item = the_list.update(keeper.id, 'L4', {'producer': producer.id}, source='morty')
            words = 'Keep the current checks.'
            command = [sys.executable, the_list.__file__, 'close', '--source', producer.name, '--id', item.id,
                       '--words', words]
            result = subprocess.run(command, env={**os.environ, 'CODEX_THREAD_ID': '',
                                    'CLAUDE_CODE_SESSION_ID': producer.current_session},
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            saved = list_records.load(keeper.id, item.id)
            self.assertEqual((saved.state, saved.closing_words), (list_records.ItemState.CLOSED, words))
            self.assertEqual((result.returncode, result.stderr), (0, ''), result.stderr)
            self.assertEqual(ledger.read_text().splitlines()[3], '- 2026-11-04 tests: Shorter checks — declined')
            self.assertEqual([event.words for event in efficiency_reviews.read(ledger)['E4'].log],
                             ['moved to List item 4', 'Decline: #4 closed'])

    def test_proposals_become_untagged_list_items_that_close_as_declined_or_assign_as_approved(self) -> None:
        keeper = fixture_member("producer", name="morty")
        folder = self.fixture.temporary / 'moved-proposals'
        folder.mkdir()
        head = f'---\ntags: [proposal]\nstage: backlog\nproposed_by: {self.fixture.unit.id}\ndate_created: 2026-11-01\n'
        for number, extra, title in ((1, 'status: open\n', 'Fewer checks'),
                                     (2, 'status: open\nstyle_answer: declined\n', 'Old idea'),
                                     (3, 'status: open\n', 'Some later idea'),
                                     (4, 'status: open\n', 'Tidy logs')):
            _ = (folder / f'{title}.md').write_text(f'{head}{extra}proposal_id: P{number}\n---\n# {title}\n\nRun fewer checks.\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text() + f'- **Proposals:** {folder}\n')
        open_key, declined_key, later_key, logs_key = (f'proposal/{folder}/{title}.md' for title in
                                                       ('Fewer checks', 'Old idea', 'Some later idea', 'Tidy logs'))
        with patch.object(review_link, 'review_root', return_value=self.root), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(decision_items.move('proposal', write=True), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[:2], ['4 proposals move: 3 open, 1 closed.', '0 List items of closed proposals close.'])
        self.assertEqual(lines[2:], ['List 1 · Fewer checks', 'List 2 · Old idea',
                                     'List 3 · Some later idea', 'List 4 · Tidy logs'])
        opened, declined, later, logs = sorted(the_list.records(keeper.id, include_closed=True), key=lambda row: row.number)
        self.assertEqual([(row.title, row.state, row.tags) for row in (opened, declined, later, logs)],
                         [('Fewer checks', list_records.ItemState.NEW, ()),
                          ('Old idea', list_records.ItemState.CLOSED, ()),
                          ('Some later idea', list_records.ItemState.NEW, ()),
                          ('Tidy logs', list_records.ItemState.NEW, ())])
        self.assertEqual(declined.closing_words, 'You declined the proposal.')
        self.assertEqual([(row.report.kind, row.report.evidence_key) for row in (opened, declined, later, logs)
                          if isinstance(row.report, list_records.ListReport)],
                         [(list_records.ReportKind.PROPOSAL, key) for key in (open_key, declined_key, later_key, logs_key)])
        snapshot = review_page.build_snapshot(self.root)
        self.assertFalse([entry['key'] for entry in snapshot.entries if entry['key'].startswith('proposal/')])
        with self.assertRaises(review_page.OpenStudioReport):
            _ = snapshot.body(open_key, view=review_page.ReviewBodyView.STUDIO_INLINE, studio_item=f'{keeper.id}/L1')
        detail = list_page.render_item_detail(
            self.root, list_page.ListRecord(keeper.id, opened), status=change_page.DeliveryStatus(self.root),
            review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Run fewer checks.', detail)
        self.assertIn('value="top">Make top priority</button>', detail)
        self.assertNotIn('value="approve"', detail)
        self.assertNotIn('value="decline"', detail)
        _ = the_list.update(keeper.id, 'L1', {'owner': self.fixture.unit.id}, source='morty')
        issue = Issue(folder / 'Fewer checks.md', issue_store.frontmatter(folder / 'Fewer checks.md'))
        self.assertIsInstance(proposal_issue.proposal_progress(issue), proposal_issue.InProgress)
        self.assertEqual(issue.value('unit'), self.fixture.unit.id)
        self.assertIn('Approve: #1 assigned to', proposal_issue.review_log(issue)[-1].words)
        self.assertIs(list_records.load(keeper.id, 'L1').state, list_records.ItemState.NEW)
        _ = the_list.close(keeper.id, 'L4', 'Not now.', source=list_records.PAGE_SOURCE)
        logs_issue = Issue(folder / 'Tidy logs.md', issue_store.frontmatter(folder / 'Tidy logs.md'))
        self.assertIsInstance(proposal_issue.decision_answer(logs_issue), proposal_issue.DeclinedDecision)
        self.assertEqual(logs_issue.value('style_answer_words'), 'Not now.')
        self.assertEqual(proposal_issue.review_log(logs_issue)[-1].words, 'Decline: #4 closed')
        later_issue = folder / 'Some later idea.md'
        _ = later_issue.write_text(later_issue.read_text().replace('status: open', 'status: closed', 1))
        with patch.object(review_link, 'review_root', return_value=self.root), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(decision_items.move('proposal', write=True), 0)
        self.assertEqual(output.getvalue().splitlines(),
                         ['0 proposals move: 0 open, 0 closed.', '1 List items of closed proposals close.',
                          'List item 3: closed'])
        self.assertEqual(list_records.load(keeper.id, 'L3').closing_words, 'The proposal is closed.')
        self.assertIs(list_records.load(keeper.id, 'L1').state, list_records.ItemState.NEW)

    def test_save_projection_matches_the_current_snapshot_for_every_source(self) -> None:
        issue, efficiency = self.decisions()
        question = self.question()
        with patch("scripts.review_links.answer_sources.file_saved_investigation"):
            report = self.investigation()
        investigation_key = f'investigation/{report.owner}/{report.id}'
        ledger = self.fixture.temporary/'backlog.md'
        linked = ledger.with_name('check-notes.md')
        _ = linked.write_text('Proposed 2026-11-01 by builder-unit\n')
        _ = ledger.write_text('- 2026-11-01 Run the checks (check-notes.md) — proposed\n'
                              +'- 2026-11-02 Review other checks — proposed\n')
        doc = self.fixture.production
        _ = doc.write_text(doc.read_text()+f'- **Improvement queue:** {ledger}\n')
        backlog = f'proposal/backlog: {ledger}: Run the checks'
        change = 'page-owner/C1'
        before = review_page.build_snapshot(self.root)

        def check(key: str, snapshot: review_page.ReviewSnapshot, retained: review_items.ReviewItem) -> None:
            item = review_items.read_current(self.root, retained, snapshot.members)
            normalized = review_items.normalize_times(item, snapshot.zone)
            self.assertEqual(normalized, snapshot.records[key])
            self.assertEqual(review_page.filter_index([normalized], snapshot.members),
                             [entry for entry in snapshot.entries if entry['key'] == key])

        for key in (change, question, issue, backlog, investigation_key, efficiency):
            with self.subTest(source=key):
                check(key, before, before.records[key])
        until = datetime.now(user_zone())+timedelta(days=1)
        review_later.save(question, until)
        check(question, review_page.build_snapshot(self.root), before.records[question])

        destination = self.fixture.temporary/'destination.md'
        _ = destination.write_text(doc.read_text())
        runner = fixture_member('showrunner', name='destination', doc=staff.LiveDoc(local_machine(), destination))
        _ = staff.move(self.fixture.unit.id, staff.ReportsTo(runner.id))
        moved = review_page.build_snapshot(self.root)
        for key in (issue, change, investigation_key, question, efficiency, backlog):
            with self.subTest(transfer=key):
                check(key, moved, before.records[key])
        self.assertEqual(moved.records[issue].owner, runner.id)

        members = replace(moved.members, rows=(runner, *(
            member for member in moved.members.rows if member.id != runner.id)))
        with self.subTest(transfer='shared Efficiency ledger'), patch.object(staff, 'snapshot', return_value=members):
            fresh = review_page.build_snapshot(self.root)
            self.assertEqual(fresh.records[efficiency].owner, runner.id)
            check(efficiency, fresh, fresh.records[efficiency])
            with self.assertRaises(review_items.ReviewRecordChanged):
                _ = review_page.submit(self.root, self.card_body(before, efficiency, 'feedback', 'Check it.'),
                                       self.status, snapshot=fresh)

        _ = ledger.write_text(ledger.read_text().replace('Run the checks (check-notes.md) — proposed',
                                                        'Run the checks (check-notes.md) — deferred'))
        with self.subTest(state='deferred'):
            self.assertNotIn(backlog, review_page.build_snapshot(self.root).records)
            with self.assertRaises(review_items.ReviewRecordMissing):
                _ = review_items.read_current(self.root, moved.records[backlog], staff.snapshot())
        _ = ledger.write_text(ledger.read_text().replace(' — deferred', ' — proposed'))

        for label in ('unrouted-a', 'unrouted-b'):
            target = change_review.list_file(label)
            _ = change_review.append_rows(target, pictured_changes([change_review.Visible(label, 'Check it', 'Proof')]),
                datetime(2026, 11, 1).date(), '', doc,
                producers=[staff.StaffId('missing-'+label)], record=staff.snapshot())
        snapshot = review_page.build_snapshot(self.root)
        for label in ('unrouted-a', 'unrouted-b'):
            key = f'{label}/C1'
            with self.subTest(unrouted=label):
                source = snapshot.records[key]
                assert isinstance(source.source, review_items.ChangeSource)
                self.assertIsInstance(source.source.assignment.owner, change_routing.UnroutedChange)
                check(key, snapshot, source)

        opening = cast(Callable[..., TextIO], Path.open)
        proposal_path = Path(issue.removeprefix('proposal/'))

        def unreadable(path: Path, *args: str, **kwargs: str) -> TextIO:
            if path == proposal_path:
                raise PermissionError('The proposal is unreadable.')
            return opening(path, *args, **kwargs)

        def unreadable_link(path: Path, *args: str, **kwargs: str) -> TextIO:
            if path == linked:
                raise PermissionError('The backlog notes are unreadable.')
            return opening(path, *args, **kwargs)

        with self.subTest(source='unused backlog notes'), patch.object(Path, 'open', unreadable_link):
            fresh = review_page.build_snapshot(self.root)
            check(backlog, fresh, before.records[backlog])
            self.assertIn(f'proposal/backlog: {ledger}: Review other checks', fresh.records)

        def unreadable_ledger(path: Path, *args: str, **kwargs: str) -> TextIO:
            if path == ledger:
                raise PermissionError('The backlog ledger is unreadable.')
            return opening(path, *args, **kwargs)

        with self.subTest(source='unreadable backlog ledger'), patch.object(Path, 'open', unreadable_ledger):
            fresh = review_page.build_snapshot(self.root)
            self.assertNotIn(backlog, fresh.records)
            self.assertIn(issue, fresh.records)
            self.assertTrue(any(str(ledger) in entry for entry in fresh.notices))
            with self.assertRaises(PermissionError):
                _ = review_items.read_current(self.root, before.records[backlog], staff.snapshot())

        unrelated = self.fixture.temporary/'unrelated.md'
        _ = fixture_member('showrunner', name='unrelated', doc=staff.LiveDoc(local_machine(), unrelated))
        for condition in ('unreadable', 'missing'):
            with self.subTest(document=condition):
                if condition == 'unreadable':
                    _ = unrelated.write_text('# Unrelated production\n')
                else:
                    unrelated.unlink()
                reads: list[Path] = []

                def read_document(path: Path, *args: str, **kwargs: str) -> TextIO:
                    if path == unrelated:
                        reads.append(path)
                        if condition == 'unreadable':
                            raise PermissionError('The unrelated document is unreadable.')
                    return opening(path, *args, **kwargs)

                with patch.object(Path, 'open', read_document):
                    fresh = review_page.build_snapshot(self.root)
                    reads.clear()
                    for key in (issue, change, question, backlog, investigation_key, efficiency):
                        with self.subTest(key=key):
                            check(key, fresh, moved.records[key])
                    self.assertEqual(reads, [], 'Exact projection reads only the selected production.')

        dependency = proposal_path.with_name('P2.md')
        issue_text = proposal_path.read_text()
        _ = dependency.write_text(issue_text.replace('proposal_id: P1', 'proposal_id: P2'))
        _ = proposal_path.write_text(issue_text.replace('proposal_id: P1', 'proposal_id: P1\ndepends_on: [P2]'))
        prerequisite = review_page.build_snapshot(self.root)
        self.assertEqual(prerequisite.records[issue].after, 'proposal/'+str(dependency))

        def read_dependency(path: Path, *args: str, **kwargs: str) -> TextIO:
            if path == dependency:
                raise PermissionError('The prerequisite is unreadable.')
            return opening(path, *args, **kwargs)

        with patch.object(Path, 'open', read_dependency):
            fresh = review_page.build_snapshot(self.root)
            self.assertEqual(fresh.records[issue].after, '')
            self.assertTrue(any(str(dependency) in notice for notice in fresh.notices))
            check(issue, fresh, prerequisite.records[issue])

        with patch.object(Path, 'open', unreadable):
            with self.subTest(source='unreadable proposal'):
                broken = review_page.build_snapshot(self.root)
                self.assertNotIn(issue, broken.records)
                self.assertIn(question, broken.records)
                self.assertTrue(any(str(proposal_path) in notice for notice in broken.notices))
                with self.assertRaises(PermissionError):
                    _ = review_items.read_current(self.root, moved.records[issue], staff.snapshot())

        before_route = before.body(change).decode()
        match = re.search(r'<button data-send-receiver="([^"]+)"[^>]+value="question"', before_route)
        assert match is not None
        words = 'Keep my question.'
        original = self.card_body(before, change, 'question', words)+'&'+urlencode({'receiver': match[1]})
        change_before = self.fixture.review_list.read_bytes()
        with self.assertRaises(review_items.ReviewRecordChanged):
            _ = review_page.submit(self.root, original, self.status, snapshot=moved)
        legacy = self.body(change, 'question', words)+'&'+urlencode({'receiver': match[1]})
        with self.assertRaisesRegex(change_page.QuestionAnswerRefused, 'This item changed.'):
            _ = change_browser.submit(moved.browser, legacy, self.status)
        self.assertEqual(self.fixture.review_list.read_bytes(), change_before)
        self.assertEqual(self.fixture.messages, [])
        fresh = moved.body(change).decode()
        displayed = re.search(r'<button data-send-receiver="([^"]+)"[^>]+value="question"', fresh)
        assert displayed is not None
        self.assertNotEqual(displayed[1], match[1])
        resent = self.card_body(moved, change, 'question', words)+'&'+urlencode({'receiver': displayed[1]})
        delivery, _ = review_page.submit(self.root, resent, self.status, snapshot=moved)
        self.deliver_review_message(delivery, self.status)
        self.assertEqual([recipient for recipient, _, message in self.fixture.messages if words in message],
                         [displayed[1]])

    def test_snapshot_retains_proposals_from_a_producer_document(self) -> None:
        doc = self.fixture.temporary / 'producer.md'
        folder = self.fixture.temporary / 'producer-proposals'
        folder.mkdir()
        _ = doc.write_text(f'# Producer\n- **Proposals:** {folder}\n')
        producer = fixture_member('producer', name='producer', doc=staff.LiveDoc(local_machine(), doc))
        path = folder / 'P1.md'
        _ = path.write_text('---\nstatus: open\ntags: [proposal]\nstage: backlog\n'
            +f'proposed_by: {producer.id}\nproposal_id: P1\ndate_created: 2026-11-01\n---\n'
            +'# Reduce the build time\n')

        snapshot = review_page.build_snapshot(self.root)
        proposals = [item for item in snapshot.records.values() if item.type == review_items.ReviewType.PROPOSAL]
        self.assertEqual(review_items.count_items(proposals, datetime.now(snapshot.zone)), 1)
        self.assertNotIn('proposal/'+str(path), {entry['key'] for entry in snapshot.entries})
        self.assertEqual(proposals[0].owner, producer.id)
        self.assertIn(doc, snapshot.source_stamps)
        self.assertEqual(snapshot.notices, ())

    def test_snapshot_tracks_unavailable_producer_documents_without_a_notice(self) -> None:
        directory = self.fixture.temporary / 'brain'
        directory.mkdir()
        missing_producer = self.fixture.temporary / 'current.md'
        missing_production = self.fixture.temporary / 'production-missing.md'
        _ = fixture_member('producer', name='brain', doc=staff.LiveDoc(local_machine(), directory))
        _ = fixture_member('producer', name='morty', doc=staff.LiveDoc(local_machine(), missing_producer))
        _ = fixture_member('showrunner', name='missing', doc=staff.LiveDoc(local_machine(), missing_production))

        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(f'Could not load {missing_production}.', snapshot.notices)
        for path in (directory, missing_producer):
            self.assertNotIn(f'Could not load {path}.', snapshot.notices)
            self.assertIn(path, snapshot.source_stamps)

    def test_change_projection_isolates_an_unreadable_production_path(self) -> None:
        doc = self.fixture.temporary / 'unreadable.md'
        listing = change_review.list_file('unreadable')
        _ = doc.write_text(f'# Unreadable\n- **Change review:** `{listing}`\n')
        runner = fixture_member('showrunner', name='unreadable', doc=staff.LiveDoc(local_machine(), doc))
        _ = change_review.append_rows(listing, pictured_changes([change_review.Visible('Another Change', 'Check it', 'Proof')]),
            datetime(2026, 11, 1).date(), '', doc, producers=[runner.id], record=staff.snapshot())
        before = review_page.build_snapshot(self.root)
        key = 'page-owner/C1'
        is_file = Path.is_file

        def check(path: Path, *, follow_symlinks: bool = True) -> bool:
            if path == doc:
                raise PermissionError('The fixture production path is unreadable.')
            return is_file(path, follow_symlinks=follow_symlinks)

        with patch.object(Path, 'is_file', check):
            fresh = review_page.build_snapshot(self.root)
            self.assertNotIn('unreadable/C1', fresh.records)
            self.assertTrue(any(str(doc) in entry for entry in fresh.notices), fresh.notices)
            current = review_items.read_current(self.root, before.records[key], fresh.members)
            self.assertEqual(review_items.normalize_times(current, fresh.zone), fresh.records[key])
            _ = review_page.submit(self.root, self.card_body(fresh, key, 'works'), self.status, snapshot=fresh)

    def test_projection_skips_records_with_unreadable_dependencies(self) -> None:
        proposal, efficiency = self.decisions()
        change = 'page-owner/C1'
        question = self.question()
        _ = review_page.submit(self.root, self.body(change, 'question', 'What did you find?'), self.status)
        item = next(item for item in review_items.read(self.root) if item.key == efficiency)
        assert isinstance(item.source, review_items.EfficiencySource)
        _ = efficiency_reviews.path(item.source.path).write_text('{"E1":{"log":[],"mark":"waiting"}}')
        review_later.save(question, datetime.now(user_zone())+timedelta(days=1))
        snapshot = review_page.build_snapshot(self.root)
        queue = snapshot.records[change].queue
        urgency.pin(queue, snapshot.records[change].queue_key)
        opening = cast(Callable[..., TextIO], Path.open)

        def unreadable(path: Path, *args: str, **kwargs: str) -> TextIO:
            if path == target:
                raise PermissionError('The review dependency is unreadable.')
            return opening(path, *args, **kwargs)

        for target, key, unaffected in (
            (change_routing.delivery_path(self.root, self.fixture.review_list, 'C1'), change, question),
            (efficiency_reviews.path(item.source.path), efficiency, question),
            (review_later.path(), question, ''),
            (urgency.state_dir()/(queue+'.json'), change, question),
            (Path(proposal.removeprefix('proposal/')), proposal, question),
        ):
            with self.subTest(path=target), patch.object(Path, 'open', unreadable):
                if target == review_later.path() or target.parent == urgency.state_dir():
                    # A shared source serves many rows: the rows stay and the notice names the source (L592).
                    fresh = review_page.build_snapshot(self.root)
                    self.assertIn(key, fresh.records)
                    self.assertTrue(any(str(target) in notice for notice in fresh.notices), fresh.notices)
                else:
                    fresh = review_page.build_snapshot(self.root)
                    self.assertNotIn(key, fresh.records)
                    self.assertIn(unaffected, fresh.records)
                    self.assertTrue(any(str(target) in notice for notice in fresh.notices), fresh.notices)
                with self.assertRaises(PermissionError):
                    _ = review_items.read_current(self.root, snapshot.records[key], staff.snapshot())

    def test_question_note_does_not_block_native_id_allocation(self) -> None:
        key = self.question()
        first = self.question_path(key)
        folder = first.parent
        record, = update_registration.selected_question_records([first], (), None)
        update_registration.write_question_record(record, assign_id=True)
        _ = (folder/'question-notes.md').write_text('# Notes about questions\n')
        _ = (folder/'question-broken.md').write_text('---\nrecord_type: question\n')
        _ = (folder/'question-other.md').write_text('---\nrecord_type: note\n---\n')
        filed = self.question('Does the ID follow the earlier question?')
        path = folder / filed.rsplit('/', 1)[-1]
        record, = update_registration.selected_question_records([path], (), None)
        update_registration.write_question_record(record, assign_id=True)
        self.assertEqual(review_page.build_snapshot(self.root).records[filed].id, 'page-owner/Q2')

    def test_snapshot_isolates_bad_sources_and_records_until_they_are_repaired(self) -> None:
        proposal, efficiency = self.decisions()
        good = self.question()
        source = Path(proposal.removeprefix('proposal/'))
        template = source.read_text()
        header = source.with_name('P2.md')
        log = source.with_name('P3.md')
        date = source.with_name('P4.md')
        list_path = self.fixture.review_list.with_name(change_review.PREFIX+'broken.md')
        listing = self.fixture.review_list.read_text()
        row = next(line for line in listing.splitlines() if line.startswith('| C1 |'))
        repairs = {
            header: template.replace('P1', 'P2'),
            log: template.replace('P1', 'P3'),
            date: template.replace('P1', 'P4'),
            list_path: listing,
        }
        broken = {
            header:'---\nstatus: open\n',
            log:repairs[log].replace('date_created: 2026-11-01',
                'date_created: 2026-11-01\nreview_log:\n  - {bad'),
            date:repairs[date].replace('2026-11-01', '2026-22-01'),
            list_path:listing.replace(row, '| C1 | too few cells |'),
        }
        keys = {header:'proposal/'+str(header), log:'proposal/'+str(log),
                date:'proposal/'+str(date), list_path:'broken/C1'}
        for path, text in broken.items():
            try:
                with self.subTest(bad_source=path.name):
                    _ = path.write_text(text)
                    isolated = review_page.build_snapshot(self.root)
                    self.assertNotIn(keys[path], isolated.records)
            finally:
                path.unlink()
        for path, text in broken.items():
            _ = path.write_text(text)
        snapshot = review_page.build_snapshot(self.root)
        self.assertTrue({proposal, efficiency, good, 'page-owner/C1'} <= snapshot.records.keys())
        self.assertTrue(keys.keys() <= snapshot.source_stamps.keys())
        self.assertFalse(set(keys.values()) & snapshot.records.keys())
        cache = review_page.ReviewSnapshotCache(self.root, interval=0.02)
        self.addCleanup(cache.close)
        _ = cache.get()
        for path, repaired in repairs.items():
            with self.subTest(path=path.name):
                published = threading.Event()
                original = review_page.build_snapshot
                def observe(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
                    fresh = original(root, prepared=prepared)
                    if keys[path] in fresh.records:
                        published.set()
                    return fresh
                with patch.object(review_page, 'build_snapshot', side_effect=observe):
                    _ = path.write_text(repaired)
                    self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
                    cache.synchronize()
                self.assertIn(keys[path], cache.get().records)

    def test_snapshot_worker_rebuilds_when_git_history_adds_a_proposals_folder(self) -> None:
        current, _ = self.decisions()
        doc = self.fixture.production
        former = doc.parent / 'former-proposals'
        former.mkdir()
        issue = former / 'P2.md'
        _ = issue.write_text(Path(current.removeprefix('proposal/')).read_text().replace('P1', 'P2'))
        key = 'proposal/'+str(issue)

        self.enterContext(patch.dict(os.environ, fixture_git_environment(doc.parent), clear=True))

        def git(*arguments: str) -> str:
            return subprocess.run(['git', '-C', str(doc.parent), '-c', 'user.name=Fixture',
                                   '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false', *arguments],
                                  check=True, capture_output=True, text=True,
                                  timeout=TEST_HANG_GUARD_SECS).stdout.strip()

        _ = git('add', doc.name)
        _ = git('commit', '-m', 'Set the current proposals folder.')
        _ = git('switch', '--detach')
        old_folder = Path(current.removeprefix('proposal/')).parent
        _ = doc.write_text(doc.read_text().replace(f'**Proposals:** {old_folder}', f'**Proposals:** {former}'))
        _ = git('commit', '-am', 'Set a former proposals folder.')
        commit = git('rev-parse', 'HEAD')
        _ = git('switch', 'main')

        cache = review_page.ReviewSnapshotCache(self.root, interval=0.02)
        self.addCleanup(cache.close)
        before = cache.get()
        self.assertNotIn(key, before.records)
        self.assertIn(doc.parent / '.git/refs/heads', before.source_stamps)
        doc_stamp = review_page.source_stamp(doc)
        published = threading.Event()
        build_snapshot = review_page.build_snapshot

        def observe(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            fresh = build_snapshot(root, prepared=prepared)
            if key in fresh.records:
                published.set()
            return fresh

        with patch.object(review_page, 'build_snapshot', side_effect=observe):
            _ = git('update-ref', 'refs/heads/former-proposals', commit)
            self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
        self.assertEqual(review_page.source_stamp(doc), doc_stamp)
        self.assertIn(current, cache.get().records)
        self.assertIn(key, cache.get().records)

    def test_linked_only_review_is_absent_from_the_browser_index(self) -> None:
        keeper, identity, key = self.done_change_and_list_item()
        before = review_page.build_snapshot(self.root)
        _ = the_list.link(keeper, identity, (key,), source='test')
        after = review_page.build_snapshot(self.root)
        list_only = after.list_detail_records
        self.assertIn(key, list_only)
        self.assertEqual(list_only[key].state, review_items.ReviewState.DONE)
        self.assertNotIn(key, after.records)
        self.assertEqual(json.loads(before.index_response())['index'], json.loads(after.index_response())['index'])

    def test_linked_only_review_tracks_link_and_source_changes(self) -> None:
        class FixtureCache(review_page.ReviewSnapshotCache):
            def rebuild(self, snapshot: review_page.ReviewSnapshot, source: Path) -> review_page.ReviewSnapshot:
                return self._rebuild(snapshot, {source: review_page.source_stamp(source)}, requested=False)

        keeper, identity, key = self.done_change_and_list_item()
        cache = FixtureCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.get()
        path = list_records.folder(keeper) / f'{identity}.md'
        review_list = self.fixture.review_list
        build = review_page.build_snapshot

        _ = the_list.link(keeper, identity, (key,), source='test')
        with patch.object(review_page, 'build_snapshot', wraps=build) as full:
            linked = cache.rebuild(before, path)
        full.assert_not_called()
        self.assertIn(key, linked.list_detail_records)
        original = linked.list_detail_records[key].title
        self.assertIn(review_list, linked.source_stamps)

        replacement = 'Updated title for the completed change'
        _ = review_list.write_text(review_list.read_text().replace(original, replacement))
        changed = cache.rebuild(linked, review_list)
        self.assertEqual(changed.list_detail_records[key].title, replacement)

        _ = the_list.unlink(keeper, identity, (key,), source='test')
        with patch.object(review_page, 'build_snapshot', wraps=build) as full:
            unlinked = cache.rebuild(changed, path)
        full.assert_not_called()
        self.assertNotIn(key, unlinked.list_detail_records)

    def test_worker_republishes_a_linked_investigation_and_list_link(self) -> None:
        class FixtureCache(review_page.ReviewSnapshotCache):
            def after_write(self, path: Path) -> review_page.ReviewSnapshot:
                stamp = review_page.source_stamp(path)
                with self._condition:
                    if not self._condition.wait_for(
                            lambda: self.get().source_stamps.get(path) == stamp, timeout=TEST_HANG_GUARD_SECS):
                        raise AssertionError(f'The worker did not publish the change to {path}.')
                    return self.get()

        keeper, identity, key, path = self.completed_list_investigation()
        unrelated = self.legacy_investigation()
        _ = investigation.mark_read(unrelated.owner, unrelated.id)
        unrelated_path = investigation.review_record_path(unrelated.owner, unrelated.id)
        row = list_records.folder(keeper) / f'{identity}.md'
        with patch.object(investigation, 'read_review_record', wraps=investigation.read_review_record) as read_body:
            cache = FixtureCache(self.root, start_worker=False, interval=0.02)
        self.addCleanup(cache.close)
        body_paths = [cast(Path, call.args[0]) for call in read_body.call_args_list]
        self.assertIn(path, body_paths, 'The build reads the linked Investigation body.')
        self.assertNotIn(unrelated_path, body_paths, 'The build skips the unrelated completed Investigation body.')
        status = change_page.DeliveryStatus(self.root)

        def detail(snapshot: review_page.ReviewSnapshot) -> bytes:
            item = list_records.load(keeper, identity)
            return list_page.render_item_detail(self.root, list_page.ListRecord(keeper, item), status=status,
                                                review_records=snapshot.records)

        original = path.read_bytes()
        self.assertIn(b'Reviews done', detail(cache.get()))
        _ = path.write_bytes(original.replace(b'Original cause', b'Updated cause'))
        cache.start()
        updated = cache.after_write(path)
        self.assertEqual(updated.list_detail_records[key].title, 'Updated cause')
        with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
            self.assertIn(b'Reviews done', detail(updated))
        read.assert_not_called()
        _ = the_list.unlink(keeper, identity, (key,), source='test')
        unlinked = cache.after_write(row)
        self.assertNotIn(b'Reviews done', detail(unlinked))
        _ = path.write_bytes(original.replace(b'Original cause', b'Final cause'))
        self.assertNotIn(key, cache.after_write(path).list_detail_records)
        _ = the_list.link(keeper, identity, (key,), source='test')
        relinked = cache.after_write(row)
        self.assertEqual(relinked.list_detail_records[key].title, 'Final cause')

    def test_unreadable_list_only_investigation_has_the_disk_read_notice(self) -> None:
        _, _, key, path = self.completed_list_investigation()
        original = path.read_bytes()
        invalid = re.sub(rb'(?m)^question_length: .*$', b'question_length: "invalid"', original)
        self.assertNotEqual(invalid, original)
        _ = path.write_bytes(invalid)
        members = staff.snapshot()
        sources = review_items.ReviewSourceStamps()
        with patch.object(review_items, 'log_source_failure'):
            disk = list_page.read_linked_reviews(self.root, members=members, sources=sources)
            snapshot = review_page.build_snapshot(self.root)
        self.assertNotIn(key, {item.key for item in disk})
        notice = f'Could not load {path}.'
        self.assertIn(notice, sources.notices.values())
        self.assertIn(notice, snapshot.notices)

    def test_malformed_linked_investigation_with_an_old_filename_keeps_the_notice(self) -> None:
        _, _, key, current = self.completed_list_investigation()
        archived = current.parent / 'archive' / 'old-report.md'
        archived.parent.mkdir()
        original = current.read_bytes()
        invalid = re.sub(rb'(?m)^question_length: .*$', b'question_length: "invalid"', original)
        self.assertNotEqual(invalid, original)
        _ = archived.write_bytes(invalid)
        sources = review_items.ReviewSourceStamps()
        with patch.object(review_items, 'log_source_failure'):
            disk = list_page.read_linked_reviews(self.root, members=staff.snapshot(), sources=sources)
            snapshot = review_page.build_snapshot(self.root)
        notice = f'Could not load {archived}.'
        self.assertIn(notice, sources.notices.values())
        self.assertIn(notice, snapshot.notices)
        self.assertEqual(snapshot.list_detail_records[key], {item.key: item for item in disk}[key])

    def test_linked_question_uses_the_same_copy_as_the_full_read(self) -> None:
        keeper, identity, key, current, archived = self.linked_question_copies()
        path = list_records.folder(keeper) / f'{identity}.md'
        with (patch.object(review_items, 'question_items', wraps=review_items.question_items) as questions,
              patch.object(review_items, 'investigation_items', wraps=review_items.investigation_items) as reports):
            snapshot = review_page.build_snapshot(self.root)
            refreshed = review_page.refresh_list_handoffs(
                snapshot, {path: review_page.source_stamp(path)}, review_root=self.root)
        questions.assert_called_once()
        reports.assert_called_once()
        self.assertEqual(refreshed.list_detail_records[key], snapshot.list_detail_records[key])
        self.assertEqual(review_items.source_path(snapshot.records[key]), current.path)
        disk = {item.key: item for item in list_page.read_linked_reviews(self.root, members=snapshot.members)}
        self.assertEqual(review_items.source_path(disk[key]), archived)
        records = snapshot.records
        assert isinstance(records, review_page.ReviewCardRecords)
        entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
        with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
            self.assertEqual(review_items.source_path(
                list_page.linked_reviews(self.root, snapshot.members, records, entry.item)[key]), current.path)
            detail = list_page.render_item_detail(self.root, entry, status=self.status, review_records=records)
        read.assert_not_called()
        with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
            from_disk = list_page.render_item_detail(
                self.root, entry, status=self.status, review_records=list_page.LinkedReviewRead.FROM_DISK)
        read.assert_called_once()
        self.assertEqual(read.call_args.kwargs['keys'], frozenset({key}))
        marker = b'<div data-list-review-links>'
        reviewed = detail.partition(marker)[2].partition(b'</div>')[0]
        self.assertIn(b'1 review for you', reviewed)
        self.assertEqual(reviewed, from_disk.partition(marker)[2].partition(b'</div>')[0])

    def test_snapshot_uses_the_list_projection_and_reads_a_stale_row(self) -> None:
        keeper, identity, key, _, _ = self.linked_question_copies()
        path = list_records.folder(keeper) / f'{identity}.md'
        original_open = Path.open
        reads: list[Path] = []

        def open_file(source: Path, mode: str = 'r', buffering: int = -1, encoding: str | None = None,
                      errors: str | None = None, newline: str | None = None) -> TextIO | BinaryIO:
            if source == path:
                reads.append(source)
            return cast(TextIO | BinaryIO, original_open(source, mode, buffering, encoding, errors, newline))

        with patch.object(Path, 'open', open_file):
            snapshot = review_page.build_snapshot(self.root)
        self.assertIn(key, snapshot.list_detail_records)
        self.assertIn(path, snapshot.source_stamps)
        self.assertEqual(reads, [])

        content = path.read_text()
        _ = path.write_text(content.replace('Follow up on the question', 'Check the current question', 1))
        with patch.object(Path, 'open', open_file):
            snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(reads, [path])
        self.assertIn(key, snapshot.list_detail_records)
        self.assertEqual(snapshot.item_targets.items[int(identity[1:])].title, 'Check the current question')

    def test_snapshot_reuses_question_history_for_a_linked_done_copy(self) -> None:
        _, _, key, current, archive = self.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        queue = review_items.QuestionQueueCache()
        with patch.object(review_items, 'question_items', wraps=review_items.question_items) as questions:
            snapshot = review_page.build_snapshot(self.root, prepared=review_page.prepare_review_questions(
                self.root, question_queue=queue))
            again = review_page.build_snapshot(self.root, prepared=review_page.prepare_review_questions(
                self.root, question_queue=queue))
            questions.assert_called_once()
        expected = snapshot.list_detail_records[key]
        self.assertEqual(review_items.source_path(expected), archive)
        self.assertEqual(again.list_detail_records[key], expected)
        cache = list_page.LinkedReviewCache(queue)
        with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
            copies = cache.read(self.root, snapshot.members, keys=frozenset((key,)))
        self.assertEqual(pick := review_page.pick_list_review(copies, snapshot.members), expected)
        read.assert_not_called()
        update_registration.write_question_record(current)
        self.assertNotEqual(review_page.pick_list_review(
            cache.read(self.root, snapshot.members, keys=frozenset((key,))), snapshot.members), pick)
        rebuilt = review_page.build_snapshot(self.root, prepared=review_page.prepare_review_questions(
            self.root, question_queue=queue))
        self.assertEqual(review_items.source_path(rebuilt.list_detail_records[key]), current.path)

    def test_a_completed_question_loads_its_body_only_for_a_link(self) -> None:
        question = self.question('Can we preserve the old answer?')
        path = self.question_path(question)
        record = update_registration.read_question_record(path)
        update_registration.write_question_record(replace(record, status='closed'))
        key = review_items.question_record_key(record)
        queue = review_items.QuestionQueueCache()
        with patch.object(update_registration, 'read_question_record', wraps=update_registration.read_question_record) as read:
            snapshot = review_page.build_snapshot(self.root, prepared=review_page.prepare_review_questions(
                self.root, question_queue=queue))
            read.assert_not_called()
            cold, = (item for item in snapshot.numbered_reviews if item.key == key)
            self.assertIsInstance(cold.source, review_items.ColdQuestionSource)
            self.assertEqual(cold.log, ())
            links = queue.completed_links(snapshot.members, snapshot.zone, frozenset({key}),
                                          review_items.ReviewSourceStamps())
            read.assert_called_once()
        item, = links.candidates
        self.assertEqual(item.title, 'Can we preserve the old answer?')
        self.assertTrue(item.log)

        request = self.submission_request(new_item_dialog.SubmissionKind.QUESTION, record.owner)
        origin = new_item_dialog.ReviewSubmission(request.request_id, "a" * 64, request.evidence, ())
        update_registration.write_question_record(replace(record, status="closed", item={
            **record.item, "review_id": "Q554",
            "review_submission": new_item_dialog.stored_submission(origin)}))
        snapshot = review_page.build_snapshot(self.root, prepared=review_page.prepare_review_questions(
            self.root, question_queue=review_items.QuestionQueueCache()))
        cold, = (item for item in snapshot.numbered_reviews if item.key == key)
        self.assertIsInstance(cold.source, review_items.ColdQuestionSource)
        self.assertFalse(cold.text or cold.log or cold.title)
        self.assertEqual(review_items.submission_origin(cold), origin)
        short = "submission/question/" + request.request_id
        scoped = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION, record.owner,
                                                cold.id.rpartition("/")[2], request.request_id)
        owner = fixture_member("producer", name="morty").id
        item = the_list.add(owner, "First", owner=record.owner, source="test", changes={})
        closed = replace(item, state=list_records.ItemState.CLOSED, reviews=(key,))
        for alias in (short, scoped):
            with self.subTest(alias=alias):
                opened = replace(item, number=item.number + 1, reviews=(alias,))
                links = review_page.saved_item_links([the_list.ListReviewRow(owner, row, "")
                                                      for row in (closed, opened)], (cold,))
                for name in (key, short, scoped):
                    self.assertEqual(links[name], page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(owner, opened.number))

    def test_linked_done_question_checks_its_copy_and_search_folders(self) -> None:
        _, _, key, current, archive = self.linked_question_copies()
        current.path.unlink()
        other = self.question('Can we change the other Question?')
        other_path = self.question_path(other)
        queue = review_items.QuestionQueueCache()
        snapshot = review_page.build_snapshot(self.root, prepared=review_page.prepare_review_questions(
            self.root, question_queue=queue))
        _ = other_path.write_bytes(other_path.read_bytes().replace(b'change the other', b'edit the other'))
        keys = frozenset((key,))
        cache = list_page.LinkedReviewCache(queue)
        with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
            done, = cache.read(self.root, snapshot.members, keys=keys)
        read.assert_not_called()
        self.assertEqual(review_items.source_path(done), archive)
        self.assertIs(done.state, review_items.ReviewState.DONE)

        update_registration.write_question_record(current)
        copies = cache.read(self.root, snapshot.members, keys=keys)
        opened = review_page.pick_list_review(copies, snapshot.members)
        assert opened is not None
        self.assertEqual(review_items.source_path(opened), current.path)
        self.assertIs(opened.state, review_items.ReviewState.OPEN)

    def test_unlinked_question_can_change_the_linked_duplicate_choice(self) -> None:
        _, _, key, current, archived = self.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        before = review_page.build_snapshot(self.root)
        self.assertEqual(review_items.source_path(before.list_detail_records[key]), archived)
        neighbor = self.question('An unlinked question follows the archived copy')
        other = update_registration.read_question_record(current.path.with_name(neighbor.rsplit('/', 1)[-1]))
        update_registration.write_question_record(replace(other, status='closed', item={
            **other.item, 'since': '2026-11-11T12:00', 'follows': 'Archived question copy'}))
        disk = {item.key: item for item in list_page.read_linked_reviews(self.root, members=staff.snapshot())}
        self.assertEqual(review_items.source_path(disk[key]), current.path)
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(snapshot.list_detail_records[key], disk[key])
        self.assertNotIn(neighbor, snapshot.list_detail_records)

    def test_two_open_question_copies_use_one_order_in_all_list_reads(self) -> None:
        keeper, identity, key, current, archive = self.linked_question_copies()
        update_registration.write_question_record(replace(
            update_registration.read_question_record(archive), status='open'))
        neighbor = self.question('An unlinked question follows the archived copy')
        other = update_registration.read_question_record(current.path.with_name(neighbor.rsplit('/', 1)[-1]))
        update_registration.write_question_record(replace(other, item={
            **other.item, 'since': '2026-11-11T12:00', 'follows': 'Archived question copy'}))
        item = the_list.link(keeper, identity, ('question/missing',), source='test')
        entry = list_page.ListRecord(keeper, item)
        snapshot = review_page.build_snapshot(self.root)
        winner = snapshot.list_detail_records[key]
        self.assertEqual(review_items.source_path(winner), archive)
        copy = f'list-copy={review_page.list_review_copy(winner)}'.encode()
        disk = list_page.LinkedReviewRead.FROM_DISK
        updates = list_page.render_review_updates(
            self.root, snapshot.members, disk, disk_cache=list_page.LinkedReviewCache())
        self.assertIn(copy, updates.encode())
        for records in (snapshot.records, disk):
            detail = list_page.render_item_detail(self.root, entry, status=self.status, review_records=records)
            self.assertIn(copy, detail)

    def test_full_list_item_uses_the_retained_question_copy(self) -> None:
        keeper, identity, key, current, archived = self.linked_question_copies()
        entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
        marker = b'<div data-list-review-links>'
        for source, summary in ((current.path, b'1 review for you'), (archived, b'Reviews done')):
            with self.subTest(source=source):
                if source == archived:
                    current.path.unlink()
                snapshot = review_page.build_snapshot(self.root)
                selected = snapshot.list_detail_records[key]
                self.assertEqual(review_items.source_path(selected), source)
                self.assertEqual(key in snapshot.records, source == current.path)
                with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
                    main = list_page.render(self.root, status=self.status, review_records=snapshot.records)
                    updates = list_page.render_review_updates(self.root, snapshot.members, snapshot.records).encode()
                    detail = list_page.render_item_detail(self.root, entry, status=self.status,
                                                          review_records=snapshot.records)
                read.assert_not_called()
                row = main.split(f'data-key="{entry.key}"'.encode(), 1)[1].split(b'</tbody>', 1)[0]
                links = detail.partition(marker)[2].partition(b'</div>')[0]
                copy = f'list-copy={review_page.list_review_copy(selected)}'.encode()
                for markup in (row, links):
                    self.assertIn(summary, markup)
                    self.assertIn(copy, markup)
                self.assertEqual(updates.partition(marker)[2].partition(b'</div>')[0], links)

    def test_saved_list_action_uses_the_retained_question_copy(self) -> None:
        keeper, identity, key, current, archived = self.linked_question_copies()
        for has_current in (True, False):
            with self.subTest(has_current=has_current):
                if not has_current:
                    current.path.unlink()
                snapshot = review_page.build_snapshot(self.root)
                source = current.path if has_current else archived
                self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), source)
                summary = '1 review for you' if has_current else 'Reviews done'
                entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
                request, token = list_page.signed_item_request(entry, list_page.form_secret(self.root))
                body = urlencode(dict(keeper=keeper, id=identity, request=request, token=token,
                                      action='read', words='', until=''))
                with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
                    _, saved = list_page.save_action(self.root, body, self.status, include_detail=True,
                                                     review_records=snapshot.records)
                    recovered = list_page.saved_action_state(keeper, identity, status=self.status, include_detail=True,
                                                             review_records=snapshot.records)
                    updates = list_page.render_review_updates(self.root, snapshot.members, snapshot.records)
                assert saved is not None
                self.assertIn(summary, saved.get('detail_html', ''))
                self.assertIn(summary, recovered.get('detail_html', ''))
                self.assertIn(summary, updates)
                read.assert_not_called()

    def test_list_refresh_replaces_a_removed_archived_copy(self) -> None:
        keeper, identity, key, current, archived = self.linked_question_copies()
        update_registration.write_question_record(replace(current, status='closed'))
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), archived)
        archived.unlink()
        item = the_list.link(keeper, identity, ('missing/C1',), source='test')
        before = list_page.linked_reviews(self.root, snapshot.members, snapshot.records, item)
        self.assertEqual(review_items.source_path(before[key]), archived)
        refreshed = review_page.build_snapshot(self.root)
        reviews = list_page.linked_reviews(self.root, refreshed.members, refreshed.records, item)
        self.assertEqual(review_items.source_path(reviews[key]), current.path)

    def test_publication_passes_both_question_copies_to_the_resolver(self) -> None:
        _, _, key, current, archive = self.linked_question_copies()
        resolve = review_page.resolve_list_reviews
        paths: list[Path] = []

        def track(records: list_page.ReviewRecords, request: review_page.ListReviewKeys,
                  *, read: Callable[[frozenset[str]], Iterable[review_items.ReviewItem]],
                  members: staff.StaffSnapshot, mode: review_page.ListReviewReadMode) -> Mapping[review_page.ListReviewKey, review_items.ReviewItem]:
            def candidates(keys: frozenset[str]) -> Iterator[review_items.ReviewItem]:
                for item in read(keys):
                    if item.key == key:
                        paths.append(review_items.source_path(item))
                    yield item

            return resolve(records, request, read=candidates, members=members, mode=mode)

        with patch.object(review_page, 'resolve_list_reviews', side_effect=track):
            snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(paths, [current.path, archive], 'Publication must pass both ordered copies to the resolver.')
        self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), current.path)

    def test_list_review_cache_checks_only_the_missing_links(self) -> None:
        keeper, identity, key, current, _ = self.linked_question_copies()
        current.path.unlink()
        item = the_list.link(keeper, identity, ('question/missing',), source='test')
        snapshot = review_page.build_snapshot(self.root)
        archived = snapshot.list_detail_records[key]
        cache = list_page.LinkedReviewCache()

        def read(_root: Path, _members: staff.StaffSnapshot, scope: record_store.HistoryScope,
                 _sources: review_items.ReviewSourceStamps | None, keys: frozenset[str] | None
                 ) -> tuple[tuple[review_items.ReviewItem, ...], dict[Path, record_store.FileStamp]]:
            return (() if scope is record_store.HistoryScope.CHECKOUT or key not in (keys or ()) else (archived,)), {}

        with patch.object(cache, '_read_disk', side_effect=read) as project:
            for _ in range(2):
                reviews = list_page.linked_reviews(self.root, snapshot.members, snapshot.records, item, disk_cache=cache)
                self.assertEqual(reviews, {key: archived})
        self.assertEqual([call.args[2] for call in project.call_args_list],
                         [record_store.HistoryScope.CHECKOUT, record_store.HistoryScope.ALL])
        self.assertEqual([call.args[4] for call in project.call_args_list], [frozenset({'question/missing'})] * 2)

    def test_an_item_detail_reads_the_question_history_only_for_a_missing_copy(self) -> None:
        keeper, identity, key, current, archive = self.linked_question_copies()

        def scopes(copy: Path) -> list[object]:
            with patch.object(review_items, 'question_items', wraps=review_items.question_items) as read:
                detail = list_page.render_item_detail(
                    self.root, list_page.ListRecord(keeper, list_records.load(keeper, identity)),
                    status=self.status, review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
            shown = next(item for item in list_page.read_linked_reviews(self.root, members=staff.snapshot())
                         if review_items.source_path(item) == copy)
            self.assertIn(f'list-copy={review_page.list_review_copy(shown)}', detail)
            return [call.kwargs['history_scope'] for call in read.call_args_list if key.rpartition('/')[2] in str(call.kwargs)]

        self.assertEqual(scopes(current.path), [record_store.HistoryScope.CHECKOUT])
        current.path.unlink()
        self.assertEqual(scopes(archive), [record_store.HistoryScope.CHECKOUT, record_store.HistoryScope.ALL])

    def test_deferred_list_updates_use_question_checkout_before_history(self) -> None:
        _, _, key, current, archive = self.linked_question_copies()
        snapshot = review_page.build_snapshot(self.root)
        card = snapshot.records[key]
        self.assertEqual(review_items.source_path(card), current.path)
        archived = next(item for item in list_page.read_linked_reviews(self.root, members=snapshot.members)
                        if review_items.source_path(item) == archive)
        cache = list_page.LinkedReviewCache()
        disk = list_page.LinkedReviewRead.FROM_DISK

        def read(_root: Path, *, members: staff.StaffSnapshot, sources: list[Path] | None = None,
                 history_scope: record_store.HistoryScope, keys: frozenset[str] | None = None
                 ) -> list[review_items.ReviewItem]:
            del members, sources
            self.assertEqual(keys, frozenset({key}))
            if history_scope is record_store.HistoryScope.ALL:
                return [archived]
            return [card] if current.path.exists() else []

        with patch.object(list_page, 'read_linked_reviews', side_effect=read) as project:
            updates = list_page.render_review_updates(self.root, snapshot.members, disk, disk_cache=cache)
            self.assertIn('1 review for you', updates)
            self.assertIn(f'list-copy={review_page.list_review_copy(card)}', updates)
            self.assertEqual([call.kwargs['history_scope'] for call in project.call_args_list],
                             [record_store.HistoryScope.CHECKOUT])
            current.path.unlink()
            cache = list_page.LinkedReviewCache()
            for _ in range(2):
                updates = list_page.render_review_updates(self.root, snapshot.members, disk, disk_cache=cache)
                self.assertIn('Reviews done', updates)
                self.assertIn(f'list-copy={review_page.list_review_copy(archived)}', updates)
        self.assertEqual([call.kwargs['history_scope'] for call in project.call_args_list],
                         [record_store.HistoryScope.CHECKOUT, record_store.HistoryScope.CHECKOUT,
                          record_store.HistoryScope.ALL])

    def test_saved_question_publication_keeps_the_copy_after_an_edit_and_close_with_a_missing_link(self) -> None:
        keeper, identity, key, current, archive = self.linked_question_copies()
        _ = the_list.link(keeper, identity, ('question/missing',), source='test')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.get()
        self.assertEqual(review_items.source_path(before.list_detail_records[key]), current.path)
        self.assertEqual(before.list_detail_records[key].state, review_items.ReviewState.OPEN)
        copy = review_page.list_review_copy(before.list_detail_records[key])
        current = replace(current, item={**current.item, 'text': 'Edited question copy'})
        update_registration.write_question_record(current)
        edited, _ = cache.publish_record(before, key)
        self.assertEqual(review_page.list_review_copy(edited.list_detail_records[key]), copy)
        self.assertEqual(edited.list_detail_records[key].title, 'Edited question copy')
        update_registration.write_question_record(replace(current, status='closed'))
        with patch.object(review_page, 'read_requested_list_reviews') as history:
            partial, _ = cache.publish_record(edited, key)
        history.assert_not_called()
        self.assertTrue(partial.partial)
        self.assertEqual(partial.list_detail_records[key].state, review_items.ReviewState.DONE)
        self.assertEqual(partial.saved_list_records[key], partial.list_detail_records[key])
        entry = list_page.ListRecord(keeper, list_records.load(keeper, identity))
        self.assertTrue(archive.is_file())
        request, token = list_page.signed_item_request(entry, list_page.form_secret(self.root))
        body = urlencode(dict(keeper=keeper, id=identity, request=request, token=token, action='read', words='', until=''))
        _, saved = list_page.save_action(self.root, body, self.status, include_detail=True,
                                         review_records=partial.records)
        detail = list_page.render_item_detail(self.root, entry, status=self.status, review_records=partial.records)
        assert saved is not None
        for markup in (saved.get('detail_html', ''), detail.decode()):
            self.assertIn(list_page.REVIEW_UNAVAILABLE, markup)
            self.assertIn(f'list-copy={copy}', markup)
            self.assertNotIn('1 review for you', markup)

    def test_deferred_list_updates_find_an_open_question_in_history(self) -> None:
        _, _, key, current, archive = self.linked_question_copies()
        document = self.fixture.production

        def git(*words: str) -> None:
            _ = subprocess.run(['git', '-C', str(document.parent), '-c', 'user.name=Fixture',
                                '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                                *words], check=True, capture_output=True, text=True)

        git('init', '-b', 'main')
        git('add', '--', document.name)
        git('commit', '-m', 'Add the production document')
        former = self.fixture.temporary / 'former-questions'
        former.mkdir()
        git('switch', '-c', 'former')
        _ = document.write_text(document.read_text() + f'- **Proposals:** `{former}`\n')
        git('commit', '-am', 'Declare the former Question store')
        git('switch', 'main')
        history = former / current.path.name
        update_registration.write_question_record(replace(current, path=history))
        update_registration.write_question_record(replace(current, status='closed'))
        archive.unlink()

        snapshot = review_page.build_snapshot(self.root)
        selected = snapshot.list_detail_records[key]
        self.assertEqual(review_items.source_path(selected), history)
        with patch.object(record_store, 'known_folders', wraps=record_store.known_folders) as folders:
            updates = list_page.render_review_updates(self.root, snapshot.members, list_page.LinkedReviewRead.FROM_DISK,
                                                     disk_cache=list_page.LinkedReviewCache())
        self.assertIn('1 review for you', updates)
        self.assertIn(f'list-copy={review_page.list_review_copy(selected)}', updates)
        checkout = [call.args[:2] for call in folders.call_args_list
                    if call.kwargs.get('history_scope') is record_store.HistoryScope.CHECKOUT]
        self.assertEqual(checkout, [(record_store.RecordKind.QUESTION, current.owner)])
        history_reads = [call.args[:2] for call in folders.call_args_list
                         if call.kwargs.get('history_scope') is record_store.HistoryScope.ALL]
        self.assertEqual(history_reads, [(record_store.RecordKind.QUESTION, current.owner)])

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        _ = cache.get()
        update_registration.write_question_record(current)
        fresh = review_page.build_snapshot(self.root)
        active = fresh.records[key]
        update_registration.write_question_record(replace(update_registration.read_question_record(
            review_items.source_path(active)), status='closed'))
        partial, _ = cache.publish_record(fresh, key)
        remaining = current.path if review_items.source_path(active) == history else history
        self.assertEqual(review_items.source_path(partial.list_detail_records[key]), remaining)
        self.assertEqual(partial.list_detail_records[key].state, review_items.ReviewState.OPEN)
        self.assertEqual(review_items.source_path(partial.records[key]), remaining)

    def test_a_new_list_link_uses_the_full_question_copy_order(self) -> None:
        keeper, identity, key, current, _ = self.linked_question_copies()
        _ = the_list.unlink(keeper, identity, (key,), source='test')
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(review_items.source_path(snapshot.records[key]), current.path)
        self.assertNotIn(key, snapshot.list_detail_records)
        item = the_list.link(keeper, identity, (key,), source='test')
        expected = list_page.linked_reviews(self.root, snapshot.members, list_page.LinkedReviewRead.FROM_DISK, item)
        self.assertEqual(review_items.source_path(expected[key]), current.path)
        actual = list_page.linked_reviews(self.root, snapshot.members, snapshot.records, item)
        self.assertEqual(actual[key], expected[key])

    def test_project_links_resolve_their_source_without_a_published_card(self) -> None:
        proposal, efficiency = self.decisions()
        snapshot = review_page.build_snapshot(self.root)
        unpublished = replace(snapshot, records={})
        for key in (proposal, efficiency):
            with self.subTest(key=key):
                item = snapshot.records[key]
                link = review_page.ListReviewLink(key, review_page.list_review_copy(item))
                selected = unpublished.resolve_list_link(self.root, link)
                self.assertEqual(review_items.source_path(selected), review_items.source_path(item))

    def test_linked_proposals_keep_their_status_in_each_read(self) -> None:
        proposal, _ = self.decisions()
        source = Path(proposal.removeprefix('proposal/'))
        text = source.read_text()
        author_left = re.sub(r'(?m)^proposed_by: .*$', f"proposed_by: {fixture_runtime_id('author-left')}", text)
        self.assertNotEqual(author_left, text)
        keys: dict[str, str] = {}
        for name, content in (('left', author_left), ('closed', author_left.replace('status: open', 'status: closed')),
                              ('damaged', text.replace('status: open', 'status: open\nreview_state: blocked')),
                              ('removed', None)):
            path = source.with_name(f'linked-{name}.md')
            if content is not None:
                _ = path.write_text(content)
            keys[name] = review_items.proposal_record_key(path)
        owner = fixture_member("producer", name="morty").id
        first = the_list.add(owner, "First", owner=list_records.UnassignedOwner.NATE, source="test", changes={})
        first = the_list.link(owner, first.id, (keys['left'], keys['closed'], keys['damaged']), source='test')
        second = the_list.add(owner, "Second", owner=list_records.UnassignedOwner.NATE, source="test", changes={})
        _ = the_list.link(owner, second.id, (keys['removed'],), source='test')
        snapshot = review_page.build_snapshot(self.root)
        disk = list_page.LinkedReviewRead.FROM_DISK
        with patch.object(review_items, 'log_source_failure'):
            linked = list_page.linked_reviews(self.root, snapshot.members, disk, first)
            updates = list_page.render_review_updates(self.root, snapshot.members, disk)
        states = {keys['left']: review_items.ReviewState.OPEN, keys['closed']: review_items.ReviewState.DONE}
        self.assertEqual({key: linked[key].state for key in linked}, states)
        self.assertIn('data-list-review-read-error', updates)
        done = updates.partition(f'data-list-review-key="{owner}/{second.id}"')[2].partition('</template>')[0]
        self.assertIn('Reviews done', done)
        self.assertNotIn('data-list-review-read-incomplete', done)
        unpublished = replace(snapshot, records={}, list_detail_records={})
        for key, state in states.items():
            with self.subTest(key=key):
                link = review_page.ListReviewLink(key, review_page.list_review_copy(linked[key]))
                self.assertIs(unpublished.resolve_list_link(self.root, link).state, state)
        for name in ('linked-notes.md', 'linked-notes.txt'):
            with self.subTest(name=name):
                other = source.with_name(name)
                _ = other.write_text('# Notes\nThis file is no Proposal.\n' if other.suffix == '.md' else author_left)
                for wrong in (review_items.proposal_record_key(other), f'proposal/backlog: {other}: A row that left'):
                    self.assertEqual(review_items.records_by_key(self.root, wrong, snapshot.members), [])
                    self.assertFalse(list_page.removed_proposal(wrong))

    def test_malformed_linked_question_keeps_the_full_read_notice_and_other_records(self) -> None:
        keeper, identity, report, _ = self.completed_list_investigation()
        key = self.question()
        path = self.question_path(key)
        _ = the_list.link(keeper, identity, (key,), source='test')
        text = path.read_text()
        closed = text.replace('status: open\n', 'status: closed\n', 1)
        self.assertNotEqual(text, closed)
        invalid = re.sub(r'(?m)^registration: .*$', 'registration: {bad', closed)
        self.assertNotEqual(invalid, closed)
        _ = path.write_text(invalid)
        sources = review_items.ReviewSourceStamps()
        with patch.object(review_items, 'log_source_failure'):
            disk = list_page.read_linked_reviews(self.root, members=staff.snapshot(), sources=sources)
            snapshot = review_page.build_snapshot(self.root)
        notice = f'Could not load {path}.'
        self.assertIn(notice, sources.notices.values())
        self.assertIn(notice, snapshot.notices)
        self.assertNotIn(key, {item.key for item in disk})
        self.assertNotIn(key, snapshot.list_detail_records)
        self.assertIn(report, snapshot.list_detail_records)

    def test_duplicate_linked_investigation_uses_the_full_read_order(self) -> None:
        _, _, key, current = self.completed_list_investigation()
        archived = current.parent / 'archive' / current.name
        archived.parent.mkdir()
        contents = current.read_text()
        filed = investigation.read_review_record(current).filed
        _ = archived.write_text(contents.replace(filed, '2025-01-01T12:00:00+00:00', 1)
                               .replace('Original cause', 'Archived cause'))
        sources = review_items.ReviewSourceStamps()
        disk = list_page.read_linked_reviews(self.root, members=staff.snapshot(), sources=sources)
        matches = [item for item in disk if item.key == key]
        self.assertEqual([review_items.source_path(item) for item in matches], [archived, current])
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(snapshot.list_detail_records[key], matches[-1])

    def test_open_investigation_copy_wins_over_a_later_completed_copy(self) -> None:
        owner = self.fixture.unit.id
        report = investigation.write_record(owner, 'Original cause', 'Why did it stop?',
                                            waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(owner, report.id, 'The cause is known.')
        current = investigation.review_record_path(owner, report.id)
        active = current.read_bytes()
        _ = investigation.mark_read(owner, report.id)
        archive = current.parent / 'archive' / 'earlier-copy.md'
        archive.parent.mkdir()
        self.assertFalse(report.submission_scope)
        _ = archive.write_bytes(current.read_bytes().replace(report.filed.encode(), b'2027-01-01T12:00:00+00:00', 1))
        _ = current.write_bytes(active)
        keeper = fixture_member('producer', name='morty').id
        key = review_items.investigation_record_key(report)
        item = the_list.add(keeper, 'Follow up on the investigation', owner=owner, source='test', changes={})
        before = review_page.build_snapshot(self.root)
        item = the_list.link(keeper, item.id, (key,), source='test')
        path = list_records.folder(keeper) / f'{item.id}.md'
        snapshot = review_page.build_snapshot(self.root)
        refreshed = review_page.refresh_list_handoffs(
            before, {path: review_page.source_stamp(path)}, review_root=self.root)
        disk = list_page.read_linked_reviews(self.root, members=snapshot.members)
        self.assertEqual([review_items.source_path(review) for review in disk if review.key == key], [current, archive])
        for records in (snapshot.records, refreshed.records, list_page.LinkedReviewRead.FROM_DISK):
            selected = list_page.linked_reviews(self.root, snapshot.members, records, item)[key]
            self.assertEqual(review_items.source_path(selected), current)
            self.assertEqual(selected.state, review_items.ReviewState.OPEN)

    def test_closing_one_of_two_open_investigations_keeps_the_other_copy(self) -> None:
        owner = self.fixture.unit.id
        report = self.legacy_investigation()
        current = investigation.review_record_path(owner, report.id)
        archive = current.parent / 'archive' / 'second-copy.md'
        archive.parent.mkdir()
        _ = archive.write_bytes(current.read_bytes().replace(report.title.encode(), b'Second copy', 1))
        keeper = fixture_member('producer', name='morty').id
        key = review_items.investigation_record_key(report)
        item = the_list.add(keeper, 'Follow up on the investigation', owner=owner, source='test', changes={})
        _ = the_list.link(keeper, item.id, (key,), source='test')
        address = f'{keeper}/{item.id}'

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.get()
        self.assertIs(before.list_handoffs, review_page.NoSnapshotListHandoffs.UNAVAILABLE)
        selected = before.list_detail_records[key]
        self.assertIs(selected.state, review_items.ReviewState.OPEN)
        source = selected.source
        assert isinstance(source, review_items.InvestigationSource)
        self.assertIn(source.path, (current, archive))
        remaining = archive if source.path == current else current
        copy = review_page.list_review_copy(selected)
        card = before.linked_card(self.root, key, view=review_page.ReviewBodyView.STUDIO_QUESTION,
                                 selection=copy, list_item=address)
        self.assertIn(b'value="read"', card)
        revision = re.search(rb'name="revision" value="([^"]+)"', card)
        assert revision is not None
        body = self.body(key, 'read') + '&' + urlencode({
            'revision': revision[1].decode(), 'list_copy': copy, 'list_item': address})

        with patch.object(review_page, 'read_requested_list_reviews',
                          side_effect=AssertionError('A close read the Review history.')):
            result = cache.save(body, self.status)
        self.assertEqual(result.answer, 'marked read')
        self.assertIs(investigation.read_review_record(source.path).state, investigation.InvestigationState.READ)
        saved = cache.get()
        for record in (saved.records[key], saved.list_detail_records[key]):
            self.assertEqual(review_items.source_path(record), remaining)
            self.assertIs(record.state, review_items.ReviewState.OPEN)

    def test_list_only_review_does_not_change_the_browser_version(self) -> None:
        keeper, identity, key = self.done_change_and_list_item()
        before = review_page.build_snapshot(self.root)
        _ = the_list.link(keeper, identity, (key,), source='test')
        after = review_page.build_snapshot(self.root)
        path = list_records.folder(keeper) / f'{identity}.md'
        refreshed = review_page.refresh_list_handoffs(
            before, {path: review_page.source_stamp(path)}, review_root=self.root)
        self.assertEqual(after.version, before.version)
        self.assertEqual(refreshed.version, before.version)

    def test_temporary_state_file_does_not_rebuild_the_snapshot(self) -> None:
        class FixtureCache(review_page.ReviewSnapshotCache):
            def saw_stamp(self, path: Path, stamp: record_store.FileStamp) -> bool:
                with self._condition:
                    return self._condition.wait_for(
                        lambda: self.get().source_stamps[path] == stamp, timeout=TEST_HANG_GUARD_SECS)

        keeper, identity, key = self.done_change_and_list_item()
        _ = the_list.link(keeper, identity, (key,), source='test')
        cache = FixtureCache(self.root, start_worker=False, interval=0.02)
        self.addCleanup(cache.close)
        root = record_store.state_root()
        path = root / 'temporary-fixture-file'
        previous = cache.get().source_stamps[root]
        path.touch()
        path.unlink()
        stamp = review_page.source_stamp(root)
        self.assertNotEqual(stamp, previous)
        with patch.object(review_page, 'build_snapshot', wraps=review_page.build_snapshot) as build:
            cache.start()
            self.assertTrue(cache.saw_stamp(root, stamp))
            cache.synchronize()
            build.assert_not_called()

    def test_snapshot_worker_updates_review_for_new_changed_and_removed_list_handoffs(self) -> None:
        keeper = self.prepare_list_handoff('C1', 'C2')
        reported = threading.Event()
        reports: list[str] = []
        writes = ScanAfterWrite()

        def report(line: str) -> None:
            reports.append(line)
            reported.set()

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, report=report)
        build = review_page.build_snapshot
        previous = cache.get()
        self.assertIn('page-owner/C1', previous.records)
        self.assertFalse(previous.entries)
        path = list_records.folder(keeper) / 'L2.md'

        def change_handoff() -> None:
            atomic_file.write_bytes_atomic(path, path.read_bytes().replace(b'page-owner/C1', b'page-owner/C2'))

        updates = (('new', lambda: self.file_list_handoff(keeper), {'page-owner/C1'}),
                   ('changed', change_handoff, {'page-owner/C2'}),
                   ('removed', path.unlink, set[str]()))
        with (patch.object(cache.readers.review, 'ready', writes),
              patch.object(review_page, 'build_snapshot', wraps=build) as full,
              ExitStack() as worker):
            _ = worker.callback(cache.close)
            cache.start()
            for operation, write, linked in updates:
                with self.subTest(operation=operation):
                    reported.clear()
                    _ = write()
                    # Finish the index write after a direct row edit or removal.
                    _ = the_list.handoff_list_records(())
                    writes.scan()
                    self.assertTrue(reported.wait(TEST_HANG_GUARD_SECS),
                                    f'The worker did not publish the {operation} List handoff.')
                    cache.synchronize()
                    current = cache.get()
                    full.assert_not_called()
                    self.assertIn(path, current.source_stamps)
                    self.assertEqual(current.source_stamps,
                                     {source: review_page.source_stamp(source) for source in current.source_stamps})
                    self.assertIn('(list handoffs:', reports[-1])
                    expected = build(self.root)
                    self.assertEqual(current.version, expected.version)
                    self.assertNotEqual(current.version, previous.version)
                    self.assertEqual(current.records, expected.records)
                    self.assertEqual(current.entries, expected.entries)
                    self.assertIs(current.assets, previous.assets)
                    self.assertEqual(current.assets, expected.assets)
                    self.assertIs(current.records['page-owner/C3'], previous.records['page-owner/C3'])
                    self.assertFalse(current.entries)
                    self.assertEqual({key for key, item in current.records.items() if review_items.on_list(item)}, linked)
                    self.assertEqual(json.loads(current.index_response())['index'],
                                     json.loads(expected.index_response())['index'])
                    previous = current

    def test_snapshot_worker_rebuilds_after_a_mixed_or_failed_list_read(self) -> None:
        keeper = self.prepare_list_handoff('C1')
        reported = threading.Event()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, interval=0.02,
                                                report=lambda _line: reported.set())
        self.addCleanup(cache.close)
        _ = cache.get()
        path = self.file_list_handoff(keeper)
        key = self.question('A second source changed?')
        with (patch.object(review_page, 'build_snapshot', wraps=review_page.build_snapshot) as full,
              patch.object(review_page, 'refresh_list_handoffs', side_effect=OSError('Fixture handoff read failed.')) as cheap):
            cache.start()
            self.assertTrue(reported.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
            cheap.assert_not_called()
            full.assert_called_once_with(self.root, prepared=ANY)
            self.assertIn(key, cache.get().records)
            self.assertNotIn('page-owner/C1', {entry['key'] for entry in cache.get().entries})

            full.reset_mock()
            reported.clear()
            path.unlink()
            self.assertTrue(reported.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
            cheap.assert_called()
            full.assert_called()
            restored = cache.get()
            self.assertNotIn('page-owner/C1', {entry['key'] for entry in restored.entries})
            self.assertFalse(review_items.on_list(restored.records['page-owner/C1']))

    def test_snapshot_worker_reports_an_unreadable_list_folder_after_index_rebuild(self) -> None:
        self.assert_list_scan_failure_rebuilds_snapshot(unreadable_folder=True)

    def test_snapshot_worker_reports_an_unreadable_list_row_after_index_rebuild(self) -> None:
        self.assert_list_scan_failure_rebuilds_snapshot(unreadable_folder=False)

    def test_snapshot_reports_an_unreadable_list_row_without_a_saved_index(self) -> None:
        keeper = fixture_member("producer", name="morty").id
        native = investigation.write_record(self.fixture.unit.id, "Check the menu", "The last entry clips.",
                                    waiting_why="The owner checks the menu.", kind=investigation.InvestigationKind.BUG)
        path = list_records.folder(keeper) / "L9.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("Invalid row.")
        self.assertFalse(the_list.handoff_index_path().exists())

        with self.assertLogs(review_items.__name__, level="WARNING") as log:
            snapshot = review_page.build_snapshot(self.root)
        self.assertIn(f"Could not load {path}.", snapshot.notices)
        self.assertIs(snapshot.list_handoffs, review_page.NoSnapshotListHandoffs.UNAVAILABLE)
        self.assertIn(review_items.investigation_record_key(native), snapshot.records)
        self.assertEqual(investigation.records(keeper), [])
        line, = log.output
        self.assertIn(f"Could not load {path}:", line)

    def test_snapshot_worker_keeps_the_snapshot_when_moved_sources_read_the_same(self) -> None:
        doc = self.fixture.production
        self.enterContext(patch.dict(os.environ, fixture_git_environment(doc.parent), clear=True))

        def git(*arguments: str) -> str:
            return subprocess.run(['git', '-C', str(doc.parent), '-c', 'user.name=Fixture',
                                   '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false', *arguments],
                                  check=True, capture_output=True, text=True,
                                  timeout=TEST_HANG_GUARD_SECS).stdout.strip()

        _ = git('add', doc.name)
        _ = git('commit', '-m', 'Set the current proposals folder.')
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        before = cache.get()
        # The worker reads the sources only after each group of writes ends.
        writes = ScanAfterWrite()
        _ = self.enterContext(patch.object(cache.readers.review, 'ready', writes))
        self.addCleanup(cache.close)
        cache.start()
        folder = doc.parent
        self.assertIn(folder, before.source_checks.entries)
        builds = Mock(wraps=review_page.build_snapshot)

        def changes_seen(paths: Sequence[Path]) -> None:
            writes.scan()
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while any(cache.get().source_stamps[path] != review_page.source_stamp(path) for path in paths):
                self.assertLess(time.monotonic(), deadline, 'The worker did not take the new stamps.')
                time.sleep(0.02)
            cache.synchronize()

        with patch.object(review_page, 'build_snapshot', builds):
            # A file made and removed leaves the folder entries the same.
            temporary = folder / 'probe.tmp'
            _ = temporary.write_text('{}\n')
            temporary.unlink()
            changes_seen([folder])
            # A new ref and a commit that does not change the document leave its history the same.
            heads = doc.parent / '.git/refs/heads'
            _ = git('branch', 'side')
            _ = git('switch', 'side')
            _ = git('commit', '--allow-empty', '-m', 'Change no file.')
            _ = git('switch', 'main')
            changes_seen([heads, doc.parent / '.git/HEAD'])
            builds.assert_not_called()
            self.assertEqual(cache.get().version, before.version)
            # A commit that changes the document needs a new snapshot.
            _ = git('switch', 'side')
            _ = doc.write_text(doc.read_text() + '\n')
            _ = git('commit', '-am', 'Change the document.')
            _ = git('switch', 'main')
            writes.scan()
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while not builds.called:
                self.assertLess(time.monotonic(), deadline, 'A history change did not rebuild the snapshot.')
                time.sleep(0.02)
            cache.synchronize()

    def test_snapshot_worker_keeps_the_last_snapshot_after_an_unexpected_error(self) -> None:
        cache = review_page.ReviewSnapshotCache(self.root, interval=0.02)
        self.addCleanup(cache.close)
        original = cache.get()
        called = threading.Event()
        def fail(_root: Path, **_kwargs: object) -> review_page.ReviewSnapshot:
            called.set()
            raise RuntimeError('The source read failed.')
        with patch.object(review_page, 'build_snapshot', side_effect=fail):
            cache.invalidate()
            self.assertTrue(called.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
            self.assertIs(cache.get(), original)
        key = self.question('Can the worker still publish?')
        cache.invalidate()
        cache.synchronize()
        self.assertIn(key, cache.get().records)

    def test_snapshot_worker_keeps_rows_when_a_shared_source_is_unreadable(self) -> None:
        _ = self.enterContext(patch.object(review_save_bug, "_send", return_value="sent to fixture"))
        cache = review_page.ReviewSnapshotCache(self.root)
        self.addCleanup(cache.close)
        original = cache.get()
        read_text = Path.read_text
        iterdir = Path.iterdir

        def read(path: Path, *args: str, **kwargs: str) -> str:
            if path == review_later.path():
                raise PermissionError('The shared Later file is unreadable.')
            return read_text(path, *args, **kwargs)

        def list_folder(path: Path) -> Iterator[Path]:
            if path == change_review.lists_directory():
                raise PermissionError('The shared Change folder is unreadable.')
            return iterdir(path)

        for method, failure, message in (
            ('read_text', read, 'The shared Later file is unreadable.'),
            ('iterdir', list_folder, 'The shared Change folder is unreadable.'),
        ):
            before = cache.get()
            with self.subTest(method=method), patch.object(Path, method, failure), self.assertLogs(level='WARNING') as notices:
                for _ in range(2):
                    cache.invalidate()
                    cache.synchronize()
                    fresh = cache.get()
                    assert isinstance(fresh, review_page.ReviewSnapshot)
                    if method == 'read_text':
                        # One unreadable file: every row stays and the page names the file beside Retry (L595).
                        self.assertLessEqual(set(original.records), set(fresh.records))
                        self.assertTrue(any(str(review_later.path()) in notice for notice in fresh.notices), fresh.notices)
                    else:
                        # An unreadable store folder keeps the last snapshot.
                        self.assertTrue(fresh is before, 'The snapshot changed.')
            self.assertEqual(len(notices.output), 1)
            self.assertIn(message, notices.output[0])

    def test_exact_efficiency_read_and_save_use_the_snapshot_owner(self) -> None:
        _, key = self.decisions()
        unrelated = self.fixture.temporary / 'unrelated-efficiency.md'
        _ = unrelated.write_text('- **Efficiency ledger:** /unused-ledger.md\n')
        other = fixture_member('showrunner', name='unrelated', doc=staff.LiveDoc(local_machine(), unrelated))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        snapshot = cache.get()
        members = replace(snapshot.members, rows=(other, *(
            member for member in snapshot.members.rows if member.id != other.id)))
        body = self.card_body(snapshot, key, 'feedback', 'Keep this check.')
        original_open = Path.open
        documents: list[Path] = []

        def open_document(path: Path, mode: str = 'r', buffering: int = -1, encoding: str | None = None,
                          errors: str | None = None, newline: str | None = None) -> TextIO | BinaryIO:
            if path in (unrelated, self.fixture.production):
                documents.append(path)
            return cast(TextIO | BinaryIO, original_open(path, mode, buffering, encoding, errors, newline))

        with patch.object(Path, 'open', open_document), patch.object(staff, 'snapshot', return_value=members):
            # Read the production document once to identify the fixture ledger.
            self.assertEqual(review_items.efficiency_ledger(self.fixture.production),
                             review_items.source_path(snapshot.records[key]))
            current = review_items.read_current(self.root, snapshot.records[key], members)
            saved = cache.save(body, self.status)
        self.assertEqual(current, snapshot.records[key])
        self.assertEqual(documents, [self.fixture.production])
        self.assertIsInstance(saved.delivery, change_page.MessageDelivery)
        assert isinstance(saved.delivery, change_page.MessageDelivery)
        self.assertEqual(saved.delivery.recipients, (snapshot.records[key].owner,))

    def test_snapshot_retains_the_time_zone_and_versions_zone_edits(self) -> None:
        proposal, _ = self.decisions()
        report = self.investigation()
        key = f'investigation/{report.owner}/{report.id}'
        proposal_path = Path(proposal.removeprefix('proposal/'))
        proposed_at = datetime(2026, 11, 1, tzinfo=ZoneInfo('UTC'))
        event, = review_events.rows((review_events.ReviewLog(proposed_at, 'nate', 'Proposal log event'),))
        _ = proposal_path.write_text(proposal_path.read_text().replace(
            'date_created: 2026-11-01', 'date_created: 2026-11-01\nreview_log:\n  - ' + json.dumps(event)))
        with patch.object(review_page, 'user_zone', return_value=ZoneInfo('UTC')):
            original = review_page.build_snapshot(self.root)
        filed = original.records[proposal].times.filed
        report_filed = original.records[key].times.filed
        assert isinstance(filed, datetime) and isinstance(report_filed, datetime)
        with patch.object(review_page, 'user_zone', side_effect=ValueError('Invalid live zone')):
            self.assertIn(filed.astimezone(ZoneInfo('UTC')).strftime('%b %d %H:%M').encode(), retained_body(original, proposal))
            self.assertIn(report_filed.astimezone(ZoneInfo('UTC')).strftime('%b %d %H:%M').encode(), retained_body(original, key))
        with patch.object(review_page, 'user_zone', return_value=ZoneInfo('Asia/Tokyo')):
            updated = review_page.build_snapshot(self.root)
        self.assertNotEqual(updated.version, original.version)
        self.assertIn(filed.astimezone(ZoneInfo('Asia/Tokyo')).strftime('%b %d %H:%M').encode(), retained_body(updated, proposal))
        self.assertIn(report_filed.astimezone(ZoneInfo('Asia/Tokyo')).strftime('%b %d %H:%M').encode(), retained_body(updated, key))
        updated_filed = updated.records[proposal].times.filed
        assert isinstance(updated_filed, datetime)
        self.assertEqual(updated_filed.replace(tzinfo=None), filed.replace(tzinfo=None))

    def test_snapshot_keeps_good_cards_and_opens_bad_cards_with_an_error(self) -> None:
        proposal, _ = self.decisions()
        good = self.question('Does the good card open?')
        bad = self.question('Does the bad card open?')
        path = Path(proposal.removeprefix('proposal/'))
        contents = path.read_text()
        good_path, bad_path = self.question_path(good), self.question_path(bad)
        good_text, bad_text = good_path.read_text(), bad_path.read_text()
        ranked = next(item for item in review_items.read(self.root) if item.key == good)
        for finding in ('F034', 'F036', 'F041', 'combined'):
            with self.subTest(finding=finding):
                words = json.dumps({'time':'2026-11-01T12:00:00', 'who':'nate', 'words':42})
                _ = path.write_text(contents.replace('date_created: 2026-11-01',
                    'date_created: 2026-11-01\nreview_log:\n  - '+words)
                    if finding in ('F036', 'combined') else contents)
                moved = finding in ('F034', 'combined')
                _ = good_path.write_text(good_text.replace('registration: {',
                    'registration: {"urgency": "user", "marked": "2026-11-01T12:00:00", ', 1)
                    if moved else good_text)
                if moved:
                    urgency.move_to_end(ranked.queue, ranked.queue_key, datetime.fromisoformat('2026-11-01T12:10:00+01:00'))
                _ = bad_path.write_text(bad_text.replace('"text": "Does the bad card open?"',
                    r'"text": "Invalid \ud800 title"') if finding in ('F041', 'combined') else bad_text)
                snapshot = review_page.build_snapshot(self.root)
                self.assertIn(b'Which layout gives each review card enough space', snapshot.body(good))
                if finding in ('F036', 'combined'):
                    self.assertIn(b'This card is not available', retained_body(snapshot, proposal))
                if finding in ('F041', 'combined'):
                    self.assertIn(b'This card is not available', snapshot.body(bad))

    def test_snapshot_keeps_valid_efficiency_marks_and_later_times(self) -> None:
        _, efficiency = self.decisions()
        key = self.question()
        item = next(candidate for candidate in review_items.read(self.root) if candidate.key == efficiency)
        self.assertIsInstance(item.source, review_items.EfficiencySource)
        assert isinstance(item.source, review_items.EfficiencySource)
        ledger = item.source.path
        _ = ledger.write_text(ledger.read_text()+'- 2026-11-02 tests: Faster builds — proposed\n')
        marks = efficiency_reviews.path(ledger)
        _ = marks.write_text(json.dumps({'E1':{'log':[], 'mark':'done'}, 'E2':{'log':[], 'mark':'bad'}}))
        later = review_later.path()
        later.parent.mkdir(parents=True, exist_ok=True)
        bad_key = 'page-owner/C3'
        _ = later.write_text(json.dumps({key:'2030-12-01T12:00:00', bad_key:'bad'}))
        snapshot = review_page.build_snapshot(self.root)
        with self.subTest(finding='F035'):
            self.assertNotIn(efficiency, snapshot.records)
            self.assertIn(str(marks).encode(), snapshot.page)
        with self.subTest(finding='F040 Later times'):
            until = snapshot.records[key].times.later
            assert isinstance(until, datetime)
            self.assertIsNotNone(until.tzinfo)
            self.assertEqual(until.replace(tzinfo=None), datetime(2030, 12, 1, 12))
            self.assertIn(str(later).encode(), snapshot.page)
            self.assertNotIn(bad_key, snapshot.records)


if __name__ == '__main__':
    _ = unittest.main()
