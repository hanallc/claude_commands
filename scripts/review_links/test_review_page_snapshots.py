"""Test review page snapshots."""
from __future__ import annotations
from scripts.review_links import list_page, review_save_bug
from scripts.production import (
    list_destination, list_records, list_settings, change_review, change_routing, investigation, record_store, staff,
    the_list, update_registration,
)
from scripts.lint.memory_test_support import write_config_fixture
import shutil
import io
import json
import re
import os
import time
import threading
import unittest
from collections.abc import Buffer, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler
from typing import BinaryIO, Callable, TextIO, cast, override
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import atomic_file, conf, urgency
from scripts.lib.user_zone import user_zone
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo
from scripts.production.investigation import InvestigationKind
from scripts.review_links import (
    change_browser, change_page, console, record_table, review_items, review_page, image_store,
    page_version, pasted_image, question_path, reply_proofs, serve, studio_cache, review_later,
)
from scripts.review_links.browser_test_support import UNDO_ACTION_SCRIPT, newer_script_reload_results, shared_firefox
from scripts.statusline import counts_row
from scripts.review_links.review_links_test_support import (
    unpack_index, NEXT_FRAME_SCRIPT, CONTROL_SAVE_TIMEOUT, EXPIRE_SAVE, WAIT_FOR_BROWSER_STATE, snapshot_probe_page,
    patch_snapshot_records, browser_markup, ReviewWatchFixtureCache, ReviewPageFixture,
)


class ReviewPageTests(ReviewPageFixture):
    def test_one_report_reads_only_its_list_item(self) -> None:
        from scripts.review_links.list_page_test_support import ListPageFixture

        keeper = self.prepare_list_handoff()
        list_settings.write_routes(list_records.folder(keeper), {list_settings.Family.INVESTIGATIONS: list_settings.Route.MOVED})
        report = self.investigation(False)
        _ = investigation.write_record(self.fixture.unit.id, "Other report", "Why?", waiting_why="Check the other report.")
        key = review_items.investigation_record_key(report)
        ListPageFixture.clear_list_memory()
        with patch.object(list_records, "read_item", wraps=list_records.read_item) as reads, list_records.held_list_items():
            item, = review_items.records_by_key(self.root, key, staff.snapshot())
        self.assertEqual(item.key, key)
        self.assertEqual([call.args[1] for call in reads.call_args_list], [report.id])

    def test_early_card_reads_a_completed_report_once(self) -> None:
        report = self.legacy_investigation()
        _ = investigation.mark_read(report.owner, report.id)
        key = review_items.investigation_record_key(report)
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, initialize_on_start=True)
        self.addCleanup(cache.close)
        with patch.object(investigation, "read_review_record", wraps=investigation.read_review_record) as reads:
            early = cache.for_card(key)
            body = early.studio_report(self.root, key, view=review_page.StudioReportView.LINKED_CARD)
        self.assertNotIn(review_page.CARD_ERROR, body)
        self.assertIn(report.title.encode(), body)
        self.assertEqual(reads.call_count, 1)

    def test_invalid_later_time_delays_only_its_own_question(self) -> None:
        key = self.question()
        invalid = self.question("Which font should the page use?")
        _ = review_later.path().write_text(json.dumps({invalid: "bad"}))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, initialize_on_start=True)
        self.addCleanup(cache.close)
        with self.assertRaises(review_page.SnapshotNotReady):
            _ = cache.for_card(invalid)
        early = cache.for_card(key)
        before = early.linked_card(self.root, key, view=review_page.ReviewBodyView.STUDIO_QUESTION)
        self.assertNotIn(review_page.CARD_ERROR, before)
        cache.start()
        published = cache.get()
        self.assertNotIn(invalid, published.records)
        self.assertEqual(before, published.linked_card(self.root, key, view=review_page.ReviewBodyView.STUDIO_QUESTION))

    def test_completed_report_keeps_its_destination_with_an_invalid_later_time(self) -> None:
        keeper = self.prepare_list_handoff()
        list_settings.write_routes(list_records.folder(keeper), {list_settings.Family.INVESTIGATIONS: list_settings.Route.MOVED})
        report = self.investigation(False)
        key = review_items.investigation_record_key(report)
        _ = the_list.close(keeper, report.id, "The investigation ended.", source="nate")
        _ = review_later.path().write_text(json.dumps({key: "bad"}))
        snapshot = review_page.build_snapshot(self.root)
        self.assertEqual(snapshot.records[key].state, review_items.ReviewState.DONE)
        self.assertEqual(snapshot.records[key].moved_report, report.list_destination)

    def test_early_change_uses_the_current_handoff_after_the_file_changes(self) -> None:
        keeper = self.prepare_list_handoff("C1", "C2")
        path = self.file_list_handoff(keeper)
        first = review_page.build_snapshot(self.root)
        key = "page-owner/C2"
        self.assertFalse(review_items.on_list(first.records[key]))
        atomic_file.write_bytes_atomic(path, path.read_bytes().replace(b"page-owner/C1", key.encode()))
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, initialize_on_start=True)
        self.addCleanup(cache.close)
        early = cache.for_card(key)
        self.assertTrue(review_items.on_list(early.records[key]))
        before = early.linked_card(self.root, key, view=review_page.ReviewBodyView.STUDIO_QUESTION)
        self.assertNotIn(review_page.CARD_ERROR, before)
        cache.start()
        after = cache.get().linked_card(self.root, key, view=review_page.ReviewBodyView.STUDIO_QUESTION)
        self.assertEqual(before, after)

    def test_snapshot_names_a_skipped_change_list(self) -> None:
        path = self.fixture.review_list
        listing = path.read_text()
        row = next(line for line in listing.splitlines() if line.startswith('| C1 |'))
        _ = path.write_text(listing.replace(row, '| C1 | too few cells |'))
        good = self.question()
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(good, snapshot.records)
        # One bad row hides only that row; the rest of its list stays (L592).
        self.assertNotIn('page-owner/C1', snapshot.records)
        self.assertIn('page-owner/C2', snapshot.records)
        self.assertEqual(snapshot.page.count(str(path).encode()), 1)

    def test_full_snapshot_keeps_a_failed_studio_read(self) -> None:
        _ = self.completed_list_investigation()
        path = self.root / 'studio.md'
        path.touch()

        def fail_read(*_args: object, sources: review_items.LinkedReviewSourceStamps,
                      **_kwargs: object) -> list[review_items.ReviewItem]:
            sources.skipped(path, '', PermissionError('unreadable'))
            return []

        with (patch.object(review_save_bug, '_send', return_value="sent to fixture") as send,
              patch.object(list_page, 'read_linked_reviews', side_effect=fail_read)):
            _ = list_page.render_review_updates(self.root, staff.snapshot(), list_page.LinkedReviewRead.FROM_DISK)
            self.assertEqual(review_save_bug.failed_sources(), {str(path)})
            _ = review_page.build_snapshot(self.root)
            self.assertEqual(review_save_bug.failed_sources(), {str(path)})
            send.assert_called_once()

    def test_full_snapshot_removes_a_failed_row_but_keeps_live_card_details(self) -> None:
        path = self.fixture.review_list
        listing = path.read_text()
        row = next(line for line in listing.splitlines(keepends=True) if line.startswith('| C1 |'))
        label = review_items.stage_label(path, 'C1', 'details')
        with patch.object(review_save_bug, '_send', return_value="sent to fixture") as send:
            initial = review_page.build_snapshot(self.root)
            with patch.object(review_page, 'details', side_effect=PermissionError('unreadable')):
                self.assertEqual(initial.body('page-owner/C1'), review_page.CARD_ERROR)
            _ = review_page.build_snapshot(self.root)
            self.assertEqual(review_save_bug.failed_sources(), {label})
            _ = path.write_text(listing.replace(row, ''))
            snapshot = review_page.build_snapshot(self.root)
        self.assertIn('page-owner/C2', snapshot.records)
        self.assertNotIn('page-owner/C1', snapshot.records)
        self.assertEqual(review_save_bug.failed_sources(), set())
        self.assertEqual(send.call_count, 2)
        self.assertIn('Review loads work again', cast(str, send.call_args.args[0]))

    def assert_shared_row_retires(self, *, snapshot_first: bool) -> None:
        path = self.fixture.review_list
        listing = path.read_text()
        row = next(line for line in listing.splitlines(keepends=True) if line.startswith('| C1 |'))
        _ = path.write_text(listing.replace(row, '| C1 | too few cells |\n'))
        other = review_items.ReviewSourceStamps(review_save_bug.file_source_failure, recover_failures=True)
        with (patch.object(review_save_bug, '_send', return_value='sent to fixture') as send,
              patch.object(review_save_bug, '_time', return_value='7:30 AM')):
            if snapshot_first:
                _ = review_page.build_snapshot(self.root)
            _ = review_items.read_change_list(path, other)
            if not snapshot_first:
                _ = review_page.build_snapshot(self.root)
            self.assertEqual(review_save_bug.failed_sources(), {f'{path} (C1)'})
            send.assert_called_once()
            _ = path.write_text(listing.replace(row, ''))
            snapshot = review_page.build_snapshot(self.root)
            self.assertIn('page-owner/C2', snapshot.records)
            self.assertEqual(review_save_bug.failed_sources(), set())
            self.assertEqual(send.call_count, 2)
            first_key = cast(str, send.call_args_list[0].args[1])
            self.assertRegex(first_key, r'^review-save-fault:load:[^:]+:0$')
            send.assert_called_with('Review loads work again since 7:30 AM.', first_key.removesuffix(':0') + ':1')

    def test_snapshot_retires_a_bad_row_after_a_second_reader_reports_it(self) -> None:
        self.assert_shared_row_retires(snapshot_first=True)

    def test_snapshot_retires_a_bad_row_that_another_reader_reported_first(self) -> None:
        self.assert_shared_row_retires(snapshot_first=False)

    def test_full_snapshot_keeps_completed_and_studio_body_failures(self) -> None:
        key = 'page-owner/C1'
        _ = review_page.submit(self.root, self.body(key, 'works'), self.status)
        snapshot = review_page.build_snapshot(self.root)
        self.assertNotIn(key, snapshot.records)
        studio = snapshot.records['page-owner/C2']
        with (patch.object(review_save_bug, '_send', return_value='sent to fixture') as send,
              patch.object(review_page, 'details', side_effect=PermissionError('unreadable'))):
            _ = snapshot.linked_card(self.root, key)
            self.assertEqual(snapshot.render_body(studio, snapshot.assets, view=review_page.ReviewBodyView.STUDIO_QUESTION),
                             review_page.CARD_ERROR)
            path = self.fixture.review_list
            expected = {f'history details: {path} (C1)', f'Studio details: {path} (C2)'}
            self.assertEqual(review_save_bug.failed_sources(), expected)
            _ = review_page.build_snapshot(self.root)
            self.assertEqual(review_save_bug.failed_sources(), expected)
            send.assert_called_once()

    def test_each_body_read_has_its_own_source_collector(self) -> None:
        snapshot = review_page.build_snapshot(self.root)
        self.assertIsNot(snapshot.body_sources, snapshot.body_sources)

    def test_snapshot_serves_the_shell_index_and_one_body_without_store_reads(self) -> None:
        key = self.question('A question with a private body?')
        _ = review_page.submit(self.root, self.body('page-owner/C1', 'works'), self.status)
        snapshot = review_page.build_snapshot(self.root)
        with patch.object(review_page, 'snapshot_review_records', side_effect=AssertionError('A request read a store.')), patch.object(
                staff, 'snapshot', side_effect=AssertionError('A request read staff.')):
            shell = snapshot.render(show='all').decode()
            card = snapshot.body(key).decode()
            with self.assertRaises(LookupError):
                _ = snapshot.body('page-owner/C1')
        shell_markup = re.sub(r'<script\b[^>]*>.*?</script>', '', shell, flags=re.DOTALL)
        self.assertNotRegex(shell_markup, r'<form[^>]*\bdata-review-form\b')
        self.assertNotIn('<dialog id="review-new-item"', shell_markup)
        self.assertNotRegex(shell_markup, r'<form\b')
        self.assertNotIn('<tbody data-list-item', shell_markup, 'The browser mounts summaries from the index.')
        self.assertIn('data-review-index', shell)
        self.assertIn('Which layout gives each review card enough space for its controls?', card)
        self.assertIn('data-review-form', card)
        revision = review_page.record_revision(snapshot.records[key], snapshot.assets)
        self.assertRegex(revision, r'^[0-9a-f]{16}$')
        self.assertIn(f'name="revision" value="{revision}"', card)
        with self.assertRaises(LookupError):
            _ = snapshot.body('missing/key')

    def test_snapshot_changes_outside_requests_and_retains_the_current_version(self) -> None:
        members = staff.snapshot()
        cache = review_page.ReviewSnapshotCache(self.root, staff_scope=partial(staff.supplied_snapshot, members))
        self.addCleanup(cache.close)
        previous = cache.get()
        self.assertIs(previous.members, members)
        entered, release, completed = threading.Event(), threading.Event(), threading.Event()
        original = review_page.prepare_review_questions

        def prepare(root: Path, *, question_queue: review_items.QuestionQueueCache) -> review_page.PreparedReviewQuestions:
            entered.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError('The test did not release the snapshot build.')
            fresh = original(root, question_queue=question_queue)
            completed.set()
            return fresh

        with patch.object(review_page, 'prepare_review_questions', side_effect=prepare):
            cache.invalidate()
            self.assertTrue(entered.wait(TEST_HANG_GUARD_SECS))
            try:
                with patch.object(review_page, 'snapshot_review_records', side_effect=AssertionError('A request read a store.')):
                    self.assertIs(cache.get(), previous, 'A request keeps the current snapshot during an update.')
                _ = self.question('A newly filed question?')
            finally:
                release.set()
            self.assertTrue(completed.wait(TEST_HANG_GUARD_SECS))
        cache.synchronize()
        fresh = cache.get()
        self.assertIs(fresh.members, members)
        self.assertNotEqual(fresh.version, previous.version)
        self.assertIn('A newly filed question?', fresh.render().decode())

    def test_snapshot_checks_missing_children_when_their_folder_appears(self) -> None:
        folder = self.fixture.temporary / 'missing'
        child = folder / 'question.md'
        second = folder / 'other.md'
        checked: list[Path] = []
        stamp = record_store.file_stamp
        failed = False

        def observe(path: Path) -> record_store.FileStamp:
            checked.append(path)
            if failed and path == folder:
                raise PermissionError('The ancestor cannot be stamped.')
            return stamp(path)

        base = review_page.build_snapshot(self.root)

        def build() -> review_page.ReviewSnapshot:
            return replace(base, source_stamps={path: stamp(path) for path in (child, folder, second)})

        with patch.object(ReviewWatchFixtureCache, '_build_from_stores', side_effect=build) as rebuild:
            cache = ReviewWatchFixtureCache(self.root, start_worker=False)
            first = cache.get()
            with patch.object(record_store, 'file_stamp', side_effect=observe):
                cache.check_once()
                self.assertEqual(checked, [folder])
                self.assertIs(cache.get(), first)
                checked.clear()
                failed = True
                cache.check_once()
                self.assertCountEqual(checked, (child, folder, second))
                self.assertIs(cache.get(), first)
                failed = False
                folder.mkdir()
                _ = child.write_text('A new source.\n')
                checked.clear()
                cache.check_once()
            self.assertCountEqual(checked, (child, folder, second))
            self.assertEqual(cache.get().source_stamps[child], stamp(child))
            self.assertEqual(rebuild.call_count, 2)

    def test_idle_review_builds_on_the_deadline_and_wakes_for_studio_or_invalidation(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "page_reader_minutes=5\npage_idle_build_minutes=15\n")
        key = 'page-owner/C1'
        path = self.fixture.review_list
        original = path.read_text()
        lines: list[str] = []
        now = 0.0
        with patch.object(time, 'monotonic', side_effect=lambda: now):
            cache = ReviewWatchFixtureCache(self.root, start_worker=False, report=lines.append)
            first = cache.retained()
            for now, builds in ((1, 0), (300, 0), (899, 0), (900, 1)):
                with self.subTest(second=now):
                    _ = path.write_text(original.replace(first.records[key].title, f'Layout {now}?', 1))
                    cache.check_once()
                    self.assertEqual(len(lines), builds)
            self.assertIn('no reader, 15 minutes', lines[-1])
            self.assertEqual(cache.retained().records[key].title, 'Layout 900?')
            now += 450
            cache.invalidate()
            cache.check_once()
            self.assertEqual(len(lines), 2)
            now += 900
            cache.check_once()
            self.assertEqual(len(lines), 2)
            cache.readers.read_studio()
            now += 299
            _ = path.write_text(original)
            cache.check_once()
            self.assertEqual(cache.retained().records[key].title, first.records[key].title)

    def test_snapshot_checks_a_change_list_and_settings_in_the_next_pass(self) -> None:
        cache = ReviewWatchFixtureCache(self.root, start_worker=False)
        first = cache.get()
        key = 'page-owner/C1'
        path = self.fixture.review_list
        title = 'Changed between watch passes'
        original = path.read_text()
        self.assertIn(first.records[key].title, original)
        _ = path.write_text(original.replace(first.records[key].title, title, 1))
        cache.check_once()
        self.assertEqual(cache.get().records[key].title, title)

        settings = conf.path('review_links')
        _ = write_config_fixture(settings, f'review_words_rows={first.words_rows + 1}\n')
        cache.check_once()
        self.assertEqual(cache.get().words_rows, first.words_rows + 1)

    def test_inotify_list_write_publishes_the_review_snapshot_within_one_second(self) -> None:
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest('inotify is unavailable.')
        self.addCleanup(reader.close)
        keeper = self.prepare_list_handoff('C1', 'C2')
        path = self.file_list_handoff(keeper)
        watch = reader.subscribe()
        waiting, published = threading.Event(), threading.Event()
        cache = review_page.ReviewSnapshotCache(
            self.root, start_worker=False, interval=30, watch=watch, on_review_publication=published.set)
        self.addCleanup(cache.close)
        first = cache.get()
        self.assertTrue(review_items.on_list(first.records['page-owner/C1']))
        self.assertFalse(review_items.on_list(first.records['page-owner/C2']))
        pause = watch.pause

        def wait_for_write(fallback: float) -> None:
            waiting.set()
            pause(fallback)

        with patch.object(watch, 'pause', side_effect=wait_for_write):
            cache.start()
            self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
            published.clear()
            atomic_file.write_bytes_atomic(path, path.read_bytes().replace(b'page-owner/C1', b'page-owner/C2'))
            # The temporary file of the atomic write can wake the worker before the rename.
            # That pass publishes the old List, so wait for the publication that holds the write.
            deadline = time.monotonic() + 1
            while review_items.on_list(cache.get().records['page-owner/C1']):
                remaining = deadline - time.monotonic()
                self.assertTrue(remaining > 0 and published.wait(remaining), 'The List write did not wake the Review worker.')
                published.clear()
        updated = cache.get().records
        self.assertFalse(review_items.on_list(updated['page-owner/C1']))
        self.assertTrue(review_items.on_list(updated['page-owner/C2']))

    def test_failed_first_build_keeps_its_error_until_publication(self) -> None:
        fresh = review_page.build_snapshot(self.root)
        retry, release, published = threading.Event(), threading.Event(), threading.Event()
        cache = review_page.ReviewSnapshotCache(self.root, initialize_on_start=True, start_worker=False,
                                                on_review_publication=published.set)
        self.addCleanup(cache.close)
        first = True

        def build() -> review_page.ReviewSnapshot:
            nonlocal first
            if first:
                first = False
                raise OSError("First build failed.")
            retry.set()
            self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
            return fresh

        with patch.object(cache, "_build_from_stores", side_effect=build):
            cache.start()
            try:
                with suppress(ValueError):
                    cache.await_first_build()
                self.assertTrue(retry.wait(TEST_HANG_GUARD_SECS), "A page read must start the next build.")
                with self.assertRaisesRegex(ValueError, "The Review snapshot is not available"):
                    cache.await_first_build()
            finally:
                release.set()
            self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
            cache.await_first_build()
            self.assertIs(cache.get(), fresh)

    def test_review_retries_one_failed_build_without_a_second_request(self) -> None:
        reader = studio_cache.SourceWatcher.open()
        if not isinstance(reader, studio_cache.SourceWatcher):
            self.skipTest('inotify is unavailable.')
        self.addCleanup(reader.close)
        watch = reader.subscribe()
        waiting, published = threading.Event(), threading.Event()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, watch=watch,
                                                on_review_publication=published.set)
        first = cache.get()
        fresh = replace(first, version='recovered')
        pause = watch.pause

        def wait_for_request(fallback: float, limit: float = studio_cache.SOURCE_SAFETY_SECONDS) -> None:
            waiting.set()
            pause(fallback, limit)

        _ = self.enterContext(patch.object(watch, 'pause', side_effect=wait_for_request))
        rebuild = self.enterContext(patch.object(cache, '_rebuild', side_effect=[OSError('Transient error.'), fresh]))
        self.addCleanup(cache.close)
        with self.assertLogs(review_page.__name__, level='WARNING') as warnings:
            cache.start()
            self.assertTrue(waiting.wait(TEST_HANG_GUARD_SECS))
            self.assertTrue(watch.armed.is_set())
            cache.invalidate()
            self.assertTrue(published.wait(2), 'Review did not retry on the half-second timer.')
        self.assertEqual(rebuild.call_count, 2)
        self.assertIn('Transient error.', warnings.output[0])
        self.assertIs(cache.get(), fresh)

    def test_failed_idle_handoff_uses_a_full_build_at_the_next_deadline(self) -> None:
        keeper = self.prepare_list_handoff('C1', 'C2')
        path = self.file_list_handoff(keeper)
        _ = write_config_fixture(conf.path("review_links"), "page_idle_build_minutes=15\n")
        now = 0.0
        builds: list[float] = []

        class IdleCache(review_page.ReviewSnapshotCache):
            def two_deadlines(self) -> None:
                def advance(delay: float) -> bool:
                    nonlocal now
                    if now >= 1800 or delay < 1:
                        self._stop.set()
                    now += delay
                    return False

                with patch.object(self.readers.review.ready, 'wait', side_effect=advance):
                    self._update()

        with patch.object(time, 'monotonic', side_effect=lambda: now):
            cache = IdleCache(self.root, start_worker=False, report=lambda _line: builds.append(now))
            atomic_file.write_bytes_atomic(path, path.read_bytes().replace(b'page-owner/C1', b'page-owner/C2'))
            with (patch.object(review_page, 'refresh_list_handoffs', side_effect=OSError('Unreadable List row.')) as short,
                  self.assertLogs(review_page.__name__, level='WARNING')):
                cache.two_deadlines()
            self.assertEqual(short.call_count, 1)
            self.assertEqual(builds, [1800])
            self.assertTrue(review_items.on_list(cache.retained().records['page-owner/C2']))

    def test_review_retries_a_requested_full_build_when_only_list_handoffs_change(self) -> None:
        keeper = self.prepare_list_handoff('C1', 'C2')
        path = self.file_list_handoff(keeper)
        published = threading.Event()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, interval=0.02,
                                                on_review_publication=published.set)
        first = cache.get()
        self.assertTrue(review_items.on_list(first.records['page-owner/C1']))
        self.assertFalse(review_items.on_list(first.records['page-owner/C2']))
        full_build = review_page.build_snapshot
        attempts = 0

        def fail_after_list_write(root: Path, *, prepared: review_page.PreparedReviewQuestions
                                  ) -> review_page.ReviewSnapshot:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                atomic_file.write_bytes_atomic(path, path.read_bytes().replace(b'page-owner/C1', b'page-owner/C2'))
                raise OSError('Transient full build error.')
            return full_build(root, prepared=prepared)

        full = self.enterContext(patch.object(review_page, 'build_snapshot', side_effect=fail_after_list_write))
        handoffs = self.enterContext(patch.object(review_page, 'refresh_list_handoffs',
                                                  wraps=review_page.refresh_list_handoffs))
        self.addCleanup(cache.close)
        with self.assertLogs(review_page.__name__, level='WARNING'):
            cache.start()
            cache.invalidate()
            self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(full.call_count, 2)
        handoffs.assert_not_called()
        updated = cache.get().records
        self.assertFalse(review_items.on_list(updated['page-owner/C1']))
        self.assertTrue(review_items.on_list(updated['page-owner/C2']))

    def test_snapshot_detects_a_store_change_without_a_request(self) -> None:
        shared_state = self.fixture.temporary / 'shared-state'
        shared_state.mkdir()
        self.enterContext(patch.dict(os.environ, {'SHOWRUNNER_STATE_DIR': str(shared_state / 'showrunner')}))
        # The first build writes its range index, so it makes the watched state folder after it stamps it.
        # Without this first build, the worker always builds again, and the check below fails when the worker is first.
        review_page.ReviewSnapshotCache(self.root, start_worker=False).close()
        cache = review_page.ReviewSnapshotCache(self.root, interval=0.02, start_worker=False)
        self.addCleanup(cache.close)
        previous = cache.get()
        self.assertEqual(previous.source_watch.moved(), {})
        checked = threading.Event()
        built = threading.Event()
        title = 'A question filed after the snapshot?'
        original = review_page.build_snapshot
        moved = review_page.ReviewSourceWatch.moved
        first_pass = True

        def observe(watch: review_page.ReviewSourceWatch) -> dict[Path, record_store.FileStamp]:
            nonlocal first_pass
            # The next scan starts only after the worker makes the first rebuild decision.
            if not first_pass:
                checked.set()
            first_pass = False
            return moved(watch)

        def rebuild(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            checked.set()
            fresh = original(root, prepared=prepared)
            if any(item.title == title for item in fresh.records.values()):
                built.set()
            return fresh

        for unrelated in (self.root / change_page.CONSOLE_FOLDER / console.SEEN_NAME,
                          shared_state / 'account-probe.json'):
            with self.subTest(unrelated=unrelated.name):
                self.assertFalse(unrelated.parent in previous.source_stamps, str(unrelated.parent))
                _ = unrelated.write_text('{}\n')
        with (patch.object(review_page, 'build_snapshot', side_effect=rebuild) as builds,
              patch.object(review_page.ReviewSourceWatch, 'moved', observe)):
            cache.start()
            self.assertTrue(checked.wait(TEST_HANG_GUARD_SECS))
            builds.assert_not_called()
            key = self.question(title)
            self.assertTrue(built.wait(TEST_HANG_GUARD_SECS), 'The background worker detects the changed store.')
            cache.synchronize()
        current = cache.get()
        self.assertNotEqual(current.version, previous.version)
        self.assertIn(key, current.records)

    def test_first_read_checks_a_save_during_the_first_publication(self) -> None:
        key = self.question()
        path = self.question_path(key)

        class StartupCache(review_page.ReviewSnapshotCache):
            @override
            def _build_from_stores(self) -> review_page.ReviewSnapshot:
                snapshot = super()._build_from_stores()
                if not self.readers.saves:
                    _ = path.write_text(path.read_text().replace(snapshot.records[key].title, 'Saved during startup?'))
                    self.readers.saves += 1
                return snapshot

            def first_read(self) -> review_page.ReviewSnapshot:
                with self._condition:
                    self.start()
                    return self.current()

        cache = StartupCache(self.root, initialize_on_start=True, start_worker=False)
        self.addCleanup(cache.close)
        self.assertEqual(cache.first_read().records[key].title, 'Saved during startup?')

    def test_slow_check_returns_the_kept_snapshot_with_time_for_the_response(self) -> None:
        limits: list[float] = []

        class SlowCache(review_page.ReviewSnapshotCache):
            def read_during_save(self) -> review_page.ReviewSnapshot:
                def expire(predicate: Callable[[], bool], timeout: float) -> bool:
                    limits.append(timeout)
                    return predicate()

                with self._save_lock, patch.object(self._condition, 'wait_for', side_effect=expire):
                    self.readers.saves += 1
                    return self.current()

        cache = SlowCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.retained()
        _ = self.question()
        cache.start()
        kept = cache.read_during_save()
        self.assertIs(kept, before)
        self.assertTrue(cache.check_pending(kept))
        self.assertEqual(limits, [5])

    def test_a_save_releases_its_lock_while_a_new_list_view_is_built(self) -> None:
        view = record_store.ListView()
        self.addCleanup(record_store.show_lists_from(lambda: view))
        key = self.question()
        saver, released = threading.current_thread(), threading.Event()
        views: list[record_store.ListView] = []

        class SlowBuildCache(review_page.ReviewSnapshotCache):
            @override
            def _build_from_stores(self) -> review_page.ReviewSnapshot:
                if view != record_store.ListView():
                    _ = released.wait(TEST_HANG_GUARD_SECS)
                    views.append(view)
                return super()._build_from_stores()

        class ChangingLock:
            """Change the List view when the save first gets the lock. Hold the build back until the save releases it."""

            def __init__(self) -> None:
                self.lock: threading.Lock = threading.Lock()

            def __enter__(self) -> None:
                nonlocal view
                _ = self.lock.acquire()
                if threading.current_thread() is saver and not released.is_set():
                    view = record_store.ListView(released=Path('/stop'))

            def __exit__(self, *_error: object) -> None:
                self.lock.release()
                if threading.current_thread() is saver:
                    released.set()

        cache = SlowBuildCache(self.root, start_worker=False, interval=30)
        self.addCleanup(cache.close)
        body = self.card_body(cache.get(), key, 'answer', 'Use the wide layout.')
        with patch.object(cache, '_save_lock', ChangingLock()):
            cache.start()
            saved = cache.save(body, self.status)
            cache.synchronize()
        self.assertTrue(saved.words_saved)
        self.assertEqual(views[0], view)
        self.assertEqual(cache.retained().list_view, view)

    def test_studio_reads_a_new_list_view_before_the_review_build(self) -> None:
        view = record_store.ListView()
        self.addCleanup(record_store.show_lists_from(lambda: view))
        new_view = record_store.ListView(released=Path('/stop'))
        end_step = review_page.end_build_step
        steps: list[str] = []

        def change_view(name: str) -> None:
            nonlocal view
            if name == "actions" and view != new_view:
                steps.append("old actions")
                view = new_view
            end_step(name)
            if name == "actions":
                steps.append("Review")

        stopped = record_store.ListView(backup=Path('/stop'))

        def read_studio() -> None:
            nonlocal view
            steps.append("Studio")
            if view == stopped:
                view = new_view

        for change, expected in (
            ("before the first Review read", ["Studio", "Review"]),
            ("during the first Review build", ["old actions", "Studio", "Review"]),
            ("during Review", ["old actions", "Studio", "Review"]),
            ("before Review", ["Studio", "Review"]),
            ("during Studio", ["Studio", "Studio", "Review"]),
        ):
            with self.subTest(change=change):
                view = record_store.ListView()
                published = threading.Event()
                first = change in ("before the first Review read", "during the first Review build")
                cache = review_page.ReviewSnapshotCache(
                    self.root, start_worker=False, interval=0.01, on_review_publication=published.set,
                    initialize_on_start=first, before_new_view=read_studio)
                if change == "before the first Review read":
                    view = new_view
                elif not first:
                    _ = cache.get()
                    if change == "during Review":
                        _ = self.question()
                    else:
                        view = stopped if change == "during Studio" else new_view
                        cache.invalidate()
                steps.clear()
                published.clear()
                with patch.object(review_page, "end_build_step", change_view), closing(cache):
                    cache.start()
                    self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(steps, expected)
                self.assertEqual(cache.retained().list_view, new_view)

    def test_close_stops_review_before_a_retry_or_publication(self) -> None:
        view = record_store.ListView()
        self.addCleanup(record_store.show_lists_from(lambda: view))
        end_step = review_page.end_build_step
        steps: list[str] = []
        closing_now = threading.Event()
        reader_waiting = threading.Event()

        class ReaderCondition(threading.Condition):
            @override
            def wait(self, timeout: float | None = None) -> bool:
                if cache.stopped():
                    raise AssertionError("The reader started another wait after the cache stopped.")
                reader_waiting.set()
                return super().wait(timeout)

        class ClosingCache(review_page.ReviewSnapshotCache):
            @override
            def __post_init__(self) -> None:
                self._condition: threading.Condition = ReaderCondition()
                super().__post_init__()

            def stopped(self) -> bool:
                return self._stop.is_set()

            def await_close(self) -> None:
                closing_now.set()
                _ = self._stop.wait(TEST_HANG_GUARD_SECS)

        def finish_step(name: str) -> None:
            nonlocal view
            if name == "actions":
                steps.append("Review")
                if not closing_now.is_set():
                    view = record_store.ListView(released=Path('/stop'))
                    cache.await_close()
            end_step(name)

        cache = ClosingCache(self.root, start_worker=False, before_new_view=lambda: steps.append("Studio"),
                             on_review_publication=lambda: steps.append("published"))
        _ = cache.get()
        steps.clear()
        cache.invalidate()
        with ThreadPoolExecutor(max_workers=1) as reader, self.assertNoLogs(review_page.__name__, level="WARNING"):
            with patch.object(review_page, "end_build_step", finish_step), closing(cache):
                cache.start()
                self.assertTrue(closing_now.wait(TEST_HANG_GUARD_SECS))
                result = reader.submit(cache.retained)
                self.assertTrue(reader_waiting.wait(TEST_HANG_GUARD_SECS))
            with self.assertRaises(review_page.SnapshotNotReady):
                _ = result.result()
        self.assertEqual(steps, ["Review"])

    def test_all_snapshot_waits_of_one_save_share_one_limit(self) -> None:
        view, now = record_store.ListView(), 0.0
        self.addCleanup(record_store.show_lists_from(lambda: view))
        key = self.question()
        limits: list[float] = []

        class SlowCache(review_page.ReviewSnapshotCache):
            def expire(self, _ready: Callable[[], bool], timeout: float) -> bool:
                """Publish the snapshot of the first wait only."""
                nonlocal now
                limits.append(timeout)
                now += 10
                if len(limits) == 1:
                    assert isinstance(self._snapshot, review_page.ReviewSnapshot)
                    self._snapshot: review_page.ReviewSnapshot | review_page.SnapshotUnavailable = replace(
                        self._snapshot, list_view=view)
                    return True
                return False

            def save_during_changes(self, body: str, status: change_page.DeliveryStatus) -> None:
                # The present thread is alive, so the save waits as it does for the worker.
                with (patch.object(self, '_thread', threading.current_thread()),
                      patch.object(self._condition, 'wait_for', side_effect=self.expire),
                      patch.object(time, 'monotonic', side_effect=lambda: now)):
                    _ = self.save(body, status)

        def change_view(body: str) -> dict[str, list[str]]:
            nonlocal view
            view = record_store.ListView(released=Path('/second'))
            return read_fields(body)

        cache = SlowCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        body = self.card_body(cache.get(), key, 'answer', 'Use the wide layout.')
        view, read_fields = record_store.ListView(released=Path('/first')), review_page.review_fields
        with (patch.object(review_page, 'review_fields', change_view), patch.object(review_page, 'submit_snapshot') as submit,
              self.assertRaises(review_page.SnapshotNotReady)):
            cache.save_during_changes(body, self.status)
        self.assertEqual(limits, [review_page.SNAPSHOT_WAIT_SECONDS, review_page.SNAPSHOT_WAIT_SECONDS - 10])
        submit.assert_not_called()

    def test_the_wait_after_the_list_filing_uses_the_limit_of_the_save(self) -> None:
        view, now = record_store.ListView(), 0.0
        self.addCleanup(record_store.show_lists_from(lambda: view))
        key = self.question()
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        self.addCleanup(cache.close)
        before = cache.get()
        body = self.card_body(before, key, 'answer', 'Use the wide layout.')
        limits: list[float] = []

        def file_answer() -> review_items.ReviewItem:
            nonlocal view, now
            now += 10
            view = record_store.ListView(released=Path('/stop'))
            return before.records[key]

        def expire(_ready: Callable[[], bool], timeout: float) -> bool:
            nonlocal now
            limits.append(timeout)
            now += timeout
            return False

        action = review_page.ReviewActionSave(change_page.NoMessageDelivery(), 'answer sent', words_saved=True,
                                              file_answer=file_answer)
        condition = cast(threading.Condition, vars(cache)['_condition'])
        # The present thread is alive, so the save waits as it does for the worker.
        with (patch.object(cache, '_thread', threading.current_thread()),
              patch.object(condition, 'wait_for', side_effect=expire),
              patch.object(time, 'monotonic', side_effect=lambda: now),
              patch.object(review_page, 'submit_snapshot', return_value=action),
              self.assertLogs(review_page.__name__, level='WARNING')):
            saved = cache.save(body, self.status)
        self.assertTrue(saved.words_saved)
        self.assertEqual(limits, [review_page.SNAPSHOT_WAIT_SECONDS - 10])

    def test_review_checks_sources_after_a_save_before_serving_the_next_read(self) -> None:
        # Establish the Question registry and List stores before the four saves.
        initial = self.question('Initial layout?')
        seed = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        _ = seed.save(self.card_body(seed.get(), initial, 'answer', 'Use the compact layout.'), self.status)
        seed.close()
        for change in ('unchanged', 'answer', 'another page', 'failed build'):
            with self.subTest(change=change):
                key = self.question(f'Layout for {change}?')
                lines: list[str] = []
                cache = serve.ConsoleReviewSnapshotCache(self.root, interval=30, start_worker=False, report=lines.append)
                self.addCleanup(cache.close)
                before = cache.get()
                if change == 'answer':
                    _ = cache.save(self.card_body(before, key, 'answer', 'Use the wide layout.'), self.status)
                elif change in ('another page', 'failed build'):
                    path = self.question_path(key)
                    _ = path.write_text(path.read_text().replace(before.records[key].title, 'New layout?'))
                cache.readers.saves += 1
                if change == 'failed build':
                    with (patch.object(cache, '_build_from_stores', side_effect=OSError('Cannot read the sources.')),
                          self.assertLogs(review_page.__name__, level='WARNING')):
                        started = time.monotonic()
                        cache.start()
                        for _ in range(2):
                            kept = cache.current()
                            self.assertIs(kept, before)
                            self.assertTrue(cache.check_pending(kept))
                        self.assertLess(time.monotonic() - started, 5)
                        self.assertIs(cache.linked_records(), list_page.LinkedReviewRead.FROM_DISK)
                        cache.close()
                    continue
                cache.start()
                current = cache.current()
                cache.close()
                self.assertFalse(cache.check_pending(current))
                if change == 'another page':
                    self.assertEqual(current.records[key].title, 'New layout?')
                else:
                    self.assertEqual(lines, [])
                    if change == 'answer':
                        self.assertNotIn(key, {entry['key'] for entry in current.entries})
                        self.assertTrue(current.saved_item_url(key))
                        self.assertIsNotNone(current.stored_question(key))
                    else:
                        self.assertEqual(current.version, before.version)

    def test_a_rebuild_cannot_restore_a_record_from_before_a_save(self) -> None:
        key = self.question()
        cache = review_page.ReviewSnapshotCache(self.root, interval=TEST_HANG_GUARD_SECS, start_worker=False)
        self.addCleanup(cache.close)
        previous = cache.get()
        read, release, retry = threading.Event(), threading.Event(), threading.Event()
        original = review_page.build_snapshot
        during_retry: list[review_page.ReviewSnapshot] = []

        def rebuild(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            if read.is_set():
                during_retry.append(cache.get())
                retry.set()
                return original(root, prepared=prepared)
            read.set()
            if not release.wait(TEST_HANG_GUARD_SECS):
                raise TimeoutError('The test did not release the old read.')
            return previous

        destination: list_destination.ListDestination
        with patch.object(review_page, 'build_snapshot', side_effect=rebuild):
            cache.start()
            cache.invalidate()
            try:
                self.assertTrue(read.wait(TEST_HANG_GUARD_SECS))
                saved = cache.save(self.card_body(previous, key, 'answer', 'Use the first layout.'), self.status)
                self.assertEqual(cache.get().version, saved.version)
                self.assertNotIn(key, {entry['key'] for entry in cache.get().entries})
                handoff = cache.get().records[key].exchange_handoff
                assert isinstance(handoff, review_items.FiledReviewExchange)
                self.assertTrue(handoff.hides_card)
                destination = handoff.destination
            finally:
                release.set()
            self.assertTrue(retry.wait(TEST_HANG_GUARD_SECS))
            cache.synchronize()
        retry_snapshot, = during_retry
        self.assertNotIn(key, {entry['key'] for entry in retry_snapshot.entries})
        self.assertEqual(retry_snapshot.records[key].exchange_handoff, handoff)
        current = cache.get()
        self.assertNotIn(key, {entry['key'] for entry in current.entries})
        self.assertNotIn(key, current.records)
        item = list_records.load(destination.keeper, f'L{destination.number}')
        self.assertIs(item.state, list_records.ItemState.WORKING)

    def test_snapshot_skips_a_malformed_question_at_startup_and_during_updates(self) -> None:
        key = self.question()
        other = self.question('A second question?')
        path, second = self.question_path(key), self.question_path(other)
        original, second_original = path.read_text(), second.read_text()
        registration = next(line for line in original.splitlines() if line.startswith('registration: '))
        _ = path.write_text(original.replace(registration, 'registration: {bad'))
        cache = review_page.ReviewSnapshotCache(self.root)
        self.addCleanup(cache.close)
        self.assertNotIn(key, cache.get().records)
        self.assertIn(other, cache.get().records)
        registration = next(line for line in second_original.splitlines() if line.startswith('registration: '))
        _ = second.write_text(second_original.replace(registration, 'registration: {bad'))
        cache.invalidate()
        cache.synchronize()
        self.assertNotIn(other, cache.get().records)
        _ = path.write_text(original)
        _ = second.write_text(second_original)
        cache.invalidate()
        cache.synchronize()
        self.assertTrue({key, other} <= cache.get().records.keys())

    def test_snapshot_skips_an_unclosed_header_in_the_shared_proposals_folder(self) -> None:
        proposal, _ = self.decisions()
        folder = Path(proposal.removeprefix('proposal/')).parent
        bad = folder / 'question-broken.md'
        _ = bad.write_text('---\nrecord_type: question\n')
        snapshot = review_page.build_snapshot(self.root)
        self.assertIn(proposal, snapshot.records, 'F016: a malformed neighbor does not hide a proposal.')
        self.assertIn(bad, snapshot.source_stamps)

    def test_snapshot_rebuild_reads_only_the_needed_parts_of_large_sources(self) -> None:
        key = self.question()
        question = self.question_path(key)
        proposal, _ = self.decisions()
        active = Path(proposal.removeprefix('proposal/'))
        closed = active.with_name('P2.md')
        padding = 'Unused body text. ' * 24_000
        _ = closed.write_text(active.read_text().replace('status: open', 'status: closed').replace('P1', 'P2') + padding)
        with question.open('a') as stream:
            _ = stream.write('\n' + padding)
        report = self.legacy_investigation()
        _ = investigation.mark_read(report.owner, report.id)
        completed = investigation.review_record_path(report.owner, report.id)
        with completed.open('a') as stream:
            _ = stream.write('\n' + padding)
        removed_report = self.legacy_investigation()
        removed_key = review_items.investigation_record_key(removed_report)
        removed = investigation.review_record_path(removed_report.owner, removed_report.id)
        with removed.open('a') as stream:
            _ = stream.write('\n' + padding)
        removed_text = removed.read_text()
        if 'review_presence: ' in removed_text:
            removed_text = re.sub(r'(?m)^review_presence: .*$', 'review_presence: "removed"', removed_text)
        else:
            removed_text = removed_text.replace('\n---\n\n', '\nreview_presence: "removed"\n---\n\n', 1)
        _ = removed.write_text(removed_text)
        hidden = investigation.read_review_record(removed)
        self.assertEqual(hidden.review_presence, investigation.InvestigationReviewPresence.REMOVED)
        self.assertEqual(hidden.state, investigation.InvestigationState.ANSWER_READY)
        ledger = self.fixture.temporary / 'decision-efficiency.md'
        with ledger.open('a') as stream:
            _ = stream.write(('- 2026-11-02 Old check — done ' + 'history ' * 300 + '\n') * 200)
            _ = stream.write('- 2026-11-03 Current check — proposed\n')
        original_keys = {key, proposal, 'page-owner/C1', f'efficiency/{ledger}/201'}

        listing = self.fixture.review_list
        index = change_review._reviewed_ranges_path(listing)  # pyright: ignore[reportPrivateUsage]
        index.unlink(missing_ok=True)
        content = listing.read_text()
        columns = next(line for line in content.split(change_review.REVIEWED, 1)[1].splitlines()
                       if line.startswith('| # |')).strip('|').split('|')
        rows: list[str] = []
        for number in range(1001, 1101):
            values = {'#': f'C{number}', 'Change': 'History ' * 600, 'Verdict': 'Works'}
            rows.append('| ' + ' | '.join(values.get(column.strip(), '') for column in columns) + ' |\n')
        large_list = content.rstrip() + '\n' + ''.join(rows)
        _ = listing.write_text(large_list)
        paths = (listing, question, closed, completed, removed, ledger)
        measured = dict.fromkeys(paths, 0)
        original_open = Path.open

        class CountRead(io.FileIO):
            def __init__(self, path: Path, measured: dict[Path, int]) -> None:
                super().__init__(path, 'r')
                self.path: Path = path
                self.measured: dict[Path, int] = measured

            @override
            def readall(self) -> bytes:
                data = super().readall()
                self.measured[self.path] += len(data)
                return data

            @override
            def read(self, size: int | None = -1, /) -> bytes:
                if size is None or size < 0:
                    return self.readall()
                data = super().read(size)
                self.measured[self.path] += len(data)
                return data

            @override
            def readinto(self, buffer: Buffer, /) -> int | None:
                count = super().readinto(buffer)
                self.measured[self.path] += count or 0
                return count

        def open_file(path: Path, mode: str = 'r', buffering: int = -1, encoding: str | None = None,
                      errors: str | None = None, newline: str | None = None) -> TextIO | BinaryIO:
            if path not in measured or mode not in ('r', 'rb'):
                return cast(TextIO | BinaryIO, original_open(path, mode, buffering, encoding, errors, newline))
            if mode == 'rb' and buffering == 0:
                return CountRead(path, measured)
            reader = io.BufferedReader(CountRead(path, measured))
            if mode == 'rb':
                return reader
            return io.TextIOWrapper(reader, encoding=encoding, errors=errors, newline=newline)

        prepare = review_page.prepare_review_questions
        build = review_page.build_snapshot
        assemble = review_page.assemble_snapshot
        prepared_reads: dict[Path, int] = {}
        replace_before_assembly = False

        def refresh_listing(path: Path, text: str) -> None:
            change_review._write_review_table(path, text)  # pyright: ignore[reportPrivateUsage]

        def measure_build(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            prepared_reads.update(measured)
            if replace_before_assembly:
                refresh_listing(listing, large_list.replace('History ', 'Earlier '))
                measured.update(prepared_reads)
            return build(root, prepared=prepared)

        with (patch.object(Path, 'open', open_file), patch.object(review_page, 'build_snapshot', measure_build)):
            cache = review_page.ReviewSnapshotCache(self.root, interval=TEST_HANG_GUARD_SECS, start_worker=False)
            try:
                cache.start()
                for revision in ('cold', 'warm', 'stale index', 'changed after preparation'):
                    with self.subTest(revision=revision):
                        if revision == 'stale index':
                            with listing.open('a') as stream:
                                _ = stream.write('\n')
                        if revision != 'cold':
                            replace_before_assembly = revision == 'changed after preparation'
                            measured.update(dict.fromkeys(paths, 0))
                            cache.invalidate()
                            cache.synchronize()
                        snapshot = cache.get()
                        self.assertTrue(original_keys <= snapshot.records.keys())
                        self.assertNotIn(removed_key, snapshot.records)
                        self.assertNotIn(f'proposal/{closed}', snapshot.records)
                        self.assertIn(b'data-review-form', snapshot.body('page-owner/C1'))
                        self.assertIn(key.encode(), snapshot.index_response())
                        self.assertEqual(snapshot.records[f'efficiency/{ledger}/201'].title, 'Current check')
                        self.assertEqual(snapshot.notices, ())
                        self.assertTrue(index.is_file())
                        if revision in ('cold', 'stale index'):
                            self.assertEqual(prepared_reads[listing], listing.stat().st_size)
                        if revision == 'cold':
                            self.assertGreaterEqual(prepared_reads[question], question.stat().st_size)
                        if revision == 'warm':
                            for path, count in measured.items():
                                with self.subTest(path=path.name):
                                    self.assertLess(count, path.stat().st_size // 2)
                        self.assertLess(measured[listing] - prepared_reads[listing], listing.stat().st_size // 2)
            finally:
                cache.close()
            before, heading, history = listing.read_text().partition(change_review.REVIEWED)
            pending_columns = next(line for line in before.splitlines() if line.startswith('| # |'))
            pending_fields = pending_columns.strip('|').split('|')
            unrelated = {'#': 'C2000', 'Change': padding}
            pending_row = '| ' + ' | '.join(unrelated.get(column.strip(), '') for column in pending_fields) + ' |'
            refresh_listing(listing, f'{before.rstrip()}\n{pending_row}\n\n{heading}{history}')
            measured[listing] = 0
            linked = review_page.read_linked_changes(self.root, {'page-owner/C1001'}, snapshot.members, zone=snapshot.zone)
            self.assertEqual(linked['page-owner/C1001'].state, review_items.ReviewState.DONE)
            self.assertTrue(linked['page-owner/C1001'].title.startswith('Earlier '))
            self.assertLess(measured[listing], len(pending_row.encode()) // 2)

        def replace_failed_source(root: Path, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            if listing.read_bytes() == b'\xff':
                refresh_listing(listing, content)
            return assemble(root, prepared)

        _ = listing.write_bytes(b'\xff')
        prepared = prepare(self.root)
        with patch.object(review_page, 'assemble_snapshot', replace_failed_source):
            snapshot = review_page.build_snapshot(self.root, prepared=prepared)
        self.assertIn('page-owner/C1', snapshot.records)
        self.assertEqual(snapshot.notices, ())

    def test_snapshot_keeps_the_unreadable_notice_for_a_damaged_question_body(self) -> None:
        key = self.question()
        path = self.question_path(key)
        self.assertIn(key, review_page.build_snapshot(self.root).records)
        with path.open('ab') as stream:
            _ = stream.write(b'\n' + b'Valid body text. ' * 6000 + b'\xff')
        snapshot = review_page.build_snapshot(self.root)
        self.assertNotIn(key, snapshot.records)
        self.assertIn(f'Could not load {path}.', snapshot.notices)

    def test_snapshot_stamps_each_input_without_a_record_stamp(self) -> None:
        change = next(item for item in review_items.read(self.root) if isinstance(item.source, review_items.ChangeSource))
        assert isinstance(change.source, review_items.ChangeSource)
        image = replace(change, source=replace(change.source, row={**change.source.row, 'Image': 'fixture-image'}))
        with patch_snapshot_records([image]), patch.object(
                change_review, 'image_path', return_value='/fixture-image.svg'):
            snapshot = review_page.build_snapshot(self.root)
        # With a stamp on each input, the worker needs no timed full check.
        for path in (conf.path('change_review'), conf.path('console'), conf.path('machines'), reply_proofs.folder(),
                     change_routing.review_root() / image_store.CHANGE_FOLDER / 'fixture-image'):
            with self.subTest(path=path.name):
                self.assertIn(path, snapshot.source_stamps)

    def test_snapshot_captures_the_change_list_stamp_before_the_read(self) -> None:
        target = self.fixture.review_list
        read = change_review.review_snapshot

        def read_then_edit(path: Path, *, include_reviewed: bool = False, collect_owners: bool = False,
                           skipped_row: Callable[[str, change_review.ChangeReviewError], None] | None = None,
                           selected_rows: frozenset[str] = change_review.ALL_REVIEW_ROWS
                           ) -> change_review.ReviewListSnapshot:
            listing = read(path, include_reviewed=include_reviewed, collect_owners=collect_owners,
                           skipped_row=skipped_row, selected_rows=selected_rows)
            if path == target and review_page.source_stamp(target) == before:
                with target.open('a') as stream:
                    _ = stream.write('\n')
            return listing

        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False, initialize_on_start=True)
        self.addCleanup(cache.close)
        for kind in ("proposal", "efficiency"):
            key = f"{kind}/page-owner/L1"
            with self.subTest(key=key), patch.object(review_items, "records_by_key", wraps=review_items.records_by_key) as reads:
                with self.assertRaises(review_page.SnapshotNotReady):
                    _ = cache.for_card(key)
                reads.assert_not_called()
        for early in (False, True):
            before = review_page.source_stamp(target)
            with self.subTest(early=early), patch.object(change_review, 'review_snapshot', side_effect=read_then_edit):
                snapshot = cache.for_card("page-owner/C1") if early else review_page.build_snapshot(self.root)
                self.assertNotEqual(review_page.source_stamp(target), before)
                self.assertEqual(snapshot.source_stamps[target], before, 'F018: the read keeps the old stamp.')

    def test_snapshot_version_includes_the_words_rows_setting(self) -> None:
        key = self.question()
        old = review_page.build_snapshot(self.root)
        settings = self.fixture.temporary/'config/review_links.conf'
        _ = settings.write_text(settings.read_text().replace(
            f'review_words_rows={old.words_rows}', f'review_words_rows={old.words_rows+1}'))
        new = review_page.build_snapshot(self.root)
        self.assertIn(f'rows="{old.words_rows+1}"'.encode(), new.body(key))
        self.assertNotEqual(new.version, old.version, 'F023: body settings change the version.')

    def test_snapshot_detects_a_change_during_startup(self) -> None:
        key = self.question()
        path = self.question_path(key)
        original = review_page.build_snapshot
        updated = threading.Event()

        def build(root: Path, *, prepared: review_page.PreparedReviewQuestions) -> review_page.ReviewSnapshot:
            snapshot = original(root, prepared=prepared)
            if snapshot.records[key].title == 'Which layout should the page use?':
                _ = path.write_text(path.read_text().replace('Which layout should the page use?', 'Which layout fits?'))
            else:
                updated.set()
            return snapshot

        with patch.object(review_page, 'build_snapshot', side_effect=build):
            cache = review_page.ReviewSnapshotCache(self.root, interval=0.02)
            try:
                _ = cache.get()
                self.assertTrue(updated.wait(2), 'The worker notices the write during startup.')
                cache.synchronize()
                self.assertEqual(cache.get().records[key].title, 'Which layout fits?')
            finally:
                cache.close()

    def test_review_reads_a_legacy_question_and_the_native_writer_allocates_its_id(self) -> None:
        key = self.question()
        path = self.question_path(key)
        legacy = path.read_bytes()
        modified = path.stat().st_mtime_ns
        sequence = self.question_sequence_path()
        self.assertNotIn(b'"review_id"', legacy)
        opened = next(item for item in review_items.read_open(self.root) if item.key == key)
        self.assertEqual(opened.id, 'page-owner/'+path.stem)
        self.assertEqual(path.read_bytes(), legacy)
        self.assertEqual(path.stat().st_mtime_ns, modified)
        self.assertFalse(sequence.exists())
        page = review_page.render(self.root).decode()
        index = page.split('<script type="application/json" data-review-index>', 1)[1].split('</script>', 1)[0]
        self.assertEqual(next(entry['id'] for entry in unpack_index(index) if entry['key']==key), 'page-owner/'+path.stem)
        self.assertEqual(path.read_bytes(), legacy)
        self.assertEqual(path.stat().st_mtime_ns, modified)
        record, = update_registration.selected_question_records([path], (), None)
        update_registration.write_question_record(record, assign_id=True)
        page = review_page.render(self.root).decode()
        index = page.split('<script type="application/json" data-review-index>', 1)[1].split('</script>', 1)[0]
        self.assertEqual(next(entry['id'] for entry in unpack_index(index) if entry['key']==key), 'page-owner/Q1')
        self.assertIn('"review_id": "Q1"', path.read_text())

        after = '2030-02-11T08:00'
        for zone, utc_hour in (('America/New_York', 13), ('Europe/Paris', 7)):
            with self.subTest(after=after, zone=zone), patch.dict(os.environ, {'USER_ZONE': zone}):
                record.item['after'] = after
                update_registration.write_question_record(record)
                with patch.object(question_path, 'read_later', wraps=question_path.read_later) as decode:
                    item = review_page.build_snapshot(self.root).records[key]
                self.assertEqual(item.times.later, datetime(2030, 2, 11, utc_hour, tzinfo=ZoneInfo('UTC')))
                self.assertEqual([call.args[0] for call in decode.call_args_list], [after])

        with patch.dict(os.environ, {'USER_ZONE': 'America/New_York'}):
            utc = ZoneInfo('UTC')
            now = datetime.now(utc)
            local_after = (now - timedelta(hours=2)).replace(tzinfo=None, second=0, microsecond=0)
            record.item['after'] = local_after.strftime('%Y-%m-%dT%H:%M')
            update_registration.write_question_record(record)
            snapshot = review_page.build_snapshot(self.root)
            item = snapshot.records[key]
            owner = next(member for member in snapshot.members.rows if member.id == record.owner)
            identities = update_registration.QuestionStaff.for_record(snapshot.members)
            self.assertIs(item.queue_at(now), question_path.Queue.LATER)
            self.assertEqual(counts_row.question_counts(owner, utc, identities, None),
                             (0, str(int(local_after.replace(tzinfo=ZoneInfo('America/New_York')).timestamp()))))
            _, entries = review_items.next_queue('question', self.fixture.production, False, snapshot.members)
            self.assertNotIn(item.queue_key, {entry.key for entry in entries})

    def test_script_version_hashes_the_fixed_shell_that_a_refresh_never_reads(self) -> None:
        page = review_page.render(self.root).decode()
        for part in review_page.SHELL_PARTS:
            self.assertIn(part, page)
        # A shell part that leaves the hash fails here, so a shell change always reloads an open page.
        self.assertEqual(review_page.SCRIPT_VERSION, page_version.script_version(
            change_page.DOCUMENT_ASSETS, record_table.STYLE, record_table.DATE_TIME_STYLE, review_page.STYLE,
            review_page.CARD_REQUEST_SCRIPT, *review_page.SHELL_PARTS, review_page.SCRIPT))

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_an_open_page_reloads_for_a_newer_script_after_a_visible_edit_or_save_ends(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'page-owner/C{number}', id=f'page-owner/C{number}',
                           state=review_items.ReviewState.OPEN) for number in range(1, 46)]
        with patch_snapshot_records(records):
            markup = browser_markup(self.root)
        self.assertEqual(markup.count(f'data-script-version="{review_page.SCRIPT_VERSION}"'), 1)
        # Review reads the snapshot version as JSON, so the newer script version comes in that answer.
        newer = r"""(url,options)=>{
 const query=new URL(url,location.href).searchParams;
 if(!query.has('version') || query.has('index') || query.has('body')) return undefined;
 return Promise.resolve(Response.json({version:document.querySelector('[data-review]').dataset.version,
  script:'newer-script',facts:pageRefreshFacts()}));
}"""
        # The rows are drawn in a window after load, so the scroll place must outlast that first draw.
        place = r"""scrollTo({top:1200,behavior:'instant'});await new Promise(resolve=>setTimeout(resolve,200));
  const row=[...document.querySelectorAll('[data-review] [data-list-item]')].find(row=>row.getBoundingClientRect().top>0);
  row.querySelector('.list-toggle').click();await readyReviewCard(row);"""
        words = "recordDetails(row).querySelector('[data-review-form]').elements.feedback"
        toggle = "row.querySelector('.list-toggle').click();"
        closed = "check(!recordIsOpen(row),'the item closes');"
        # The copy of a leaving row is not an item.
        opened = "!!document.querySelector('[data-review] [data-list-item] .list-toggle[aria-expanded=\"true\"]')"
        with self.subTest(hold='the words of an open item'):
            self.assertEqual(newer_script_reload_results(
                markup, newer=newer, place=place, placed=opened, start=f"type({words},'typed words');",
                end=f"type({words},'');"), [[]])
        with self.subTest(hold='none, for the words of a closed item'):
            self.assertEqual(newer_script_reload_results(
                markup, newer=newer, place=place, holds=False, start=f"type({words},'typed words');" + toggle + closed),
                [[]])
        with self.subTest(hold='an Ask save that never answers'):
            # Open and close another row so only the pending save blocks the reload.
            short = markup.replace('data-request-timeout-seconds="15"', 'data-request-timeout-seconds="5"', 1)
            self.assertNotEqual(short, markup)
            save = (f"type({words},'Which check passed?');const form={words}.form;"
                    + "form.requestSubmit(form.querySelector('[value=\"question\"]'));"
                    + "check(!row.isConnected,'Ask removes the row.');"
                    + "const other=document.querySelector('[data-review] [data-list-item] .list-toggle');"
                    + "other.click();other.click();check(!("+opened+"),'The other item closes.');")
            self.assertEqual(newer_script_reload_results(
                short, newer=newer, place=place, start=CONTROL_SAVE_TIMEOUT+save,
                saves=True, end=EXPIRE_SAVE), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_an_open_page_reloads_after_rollback_to_a_script_without_snapshot_order(self) -> None:
        self.use_legacy_change_index()
        markup = browser_markup(self.root).replace('<body>', '<body style="min-height:1800px">', 1)
        older = r"""(url,options)=>{
 const query=new URL(url,location.href).searchParams;
 if(!query.has('version') || query.has('index') || query.has('body')) return undefined;
 const {sequence,generation,...facts}=pageRefreshFacts();
 return Promise.resolve(Response.json({version:'older-rows',script:'older-script',facts}));
}"""
        self.assertEqual(newer_script_reload_results(markup, newer=older, holds=False, start='',
                                                     place="scrollTo({top:120,behavior:'instant'});"), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_ask_keeps_later_edits_and_ignores_a_response_after_reopen(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        validating = replace(change, state=review_items.ReviewState.VALIDATING, actions=('question',))
        rows = [replace(change, key=f'page-owner/C{number}', id=f'C{number}') for number in range(1, 61)]
        with patch_snapshot_records([replace(validating, key=row.key, id=row.id) for row in rows]):
            markup = browser_markup(self.root, show='all')
        with patch_snapshot_records(rows):
            open_markup = browser_markup(self.root)
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const fetchPage=window.fetch,content=document.querySelector('[data-review]');
 const row=()=>content.querySelector('[data-list-item][data-key="page-owner/C1"]');
 const toggle=()=>row().querySelector('.list-toggle');
 const close=()=>toggle().click();
 let finishPost;
 window.fetch=(url,options)=>{
  if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  if(url===reviewSaveFailurePath) return Promise.resolve(Response.json({outcome:'pending'}));
  if(options?.method==='POST') return new Promise(resolve=>{finishPost=resolve;});
  const query=new URL(url,location.href).searchParams;
  if(query.get('version')==='1') return Promise.resolve(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}));
  return fetchPage(url,options);
 };
 const edit=(field,words)=>{field.value=words;field.dispatchEvent(new Event('input'));};
 const ask=form=>form.requestSubmit(form.querySelector('[value="question"]'));
 const until=async(test,message)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(message);
   await nextFrame();
  }
 };
 const settled=form=>until(()=>!form.dataset.sending,'The save did not settle.');
 const returnPending=async()=>{
  check(!row(),'Ask removes the card before the reply.');
  scrollTo({top:document.documentElement.scrollHeight,behavior:'instant'});
  await until(()=>scrollY>=innerHeight,'The page did not scroll one viewport.');
  await until(()=>!content.querySelector('[data-record-motion]'),'The row did not finish leaving.');
  scrollTo({top:0,behavior:'instant'});
  await until(row,'The pending row did not return.');
 };
 try{
  if(VALIDATING) content.querySelector('#filter-show-all').click();
  toggle().click();const first=await readyReviewCard(row()),words=first.elements.feedback;
  edit(words,'Which check passed?');
  if(VALIDATING){
   ask(first);await returnPending();
   edit(words,'Which check ran?');edit(words,'Which check passed?');
   words.focus();words.setSelectionRange(3,7);
   finishPost(Response.json({answer:'question saved',words_saved:true}));await settled(first);
   check(words.value==='Which check passed?' && document.activeElement===words &&
    words.selectionStart===3 && words.selectionEnd===7,
    'A saved Ask preserves words edited during the save and keeps their selection.');
   ask(first);await returnPending();close();toggle().click();
   const reopened=await readyReviewCard(row());
   finishPost(Response.json({reason:'An earlier refusal.'},{status:400}));await settled(first);
   check(recordIsOpen(row()) && reopened.elements.feedback.value==='Which check passed?' &&
    reopened.querySelector('[data-send-status]').textContent==='An earlier refusal.',
    'The reopened item shows the refused words and the reason.');
  }
  const sent=await readyReviewCard(row());
  ask(sent);await returnPending();close();
  toggle().click();
  const reopened=await readyReviewCard(row());
  edit(reopened.elements.feedback,'Keep these later words.');
  finishPost(Response.json({answer:'question saved',words_saved:true}));await settled(sent);
  check(recordIsOpen(row()) && reopened.elements.feedback.value==='Keep these later words.' &&
   !reopened.querySelector('[data-send-status]').textContent.includes('Saved:'),
   'A response from before Close leaves the reopened item and its draft in place.');
  if(VALIDATING){
   ask(reopened);edit(reopened.elements.feedback,'Keep the words after Ask.');
   finishPost(new Response('Unreadable result'));await settled(reopened);
   check(reopened.querySelector('[data-send-status]').hidden && !reopened.querySelector('[data-send-status]').textContent &&
    reopened.elements.feedback.value==='Keep the words after Ask.',
    'An unreadable response keeps the draft without an error.');
   await until(()=>!content.querySelector('[data-record-motion]'),'The card did not finish returning.');
   ask(reopened);finishPost(Response.json({reason:'The save failed.'},{status:400}));await settled(reopened);
   check(reopened.querySelector('[data-send-status]').textContent==='The save failed.' &&
    reopened.elements.feedback.value==='Keep the words after Ask.',
    'A failed save reports a save error and keeps the draft.');
  }
 }catch(error){failures.push(String(error));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        for is_validating, source in ((True, markup), (False, open_markup)):
            with self.subTest(validating=is_validating):
                script = probe.replace('VALIDATING', json.dumps(is_validating))
                self.assertEqual(self.firefox_probe_results(source.replace('</body>', script + '</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_retries_an_unavailable_body_with_the_same_version(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        validating = replace(change, state=review_items.ReviewState.VALIDATING, actions=('question',))
        with patch_snapshot_records([validating]):
            markup = browser_markup(self.root, show='all')
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const fetchPage=window.fetch,content=document.querySelector('[data-review]');
 const open=()=>content.querySelector('[data-record-inline-view]');
 const detail=()=>open()?.querySelector('[data-record-inline-detail]');
 const error=()=>open()?.querySelector('[data-record-error]');
 const index=JSON.parse(content.querySelector('[data-review-index]').textContent);
 const firstLoad=FIRST_LOAD;
 let version=content.dataset.version,unavailable=firstLoad,recovered=false,bodyReads=0;
 let firstVersionSignal,checkedIndex=false;
 window.fetch=(url,options)=>{
  const query=new URL(url,location.href).searchParams;
  if(!firstLoad && version==='unavailable'){
   if(query.has('index')){
    check(options.signal!==firstVersionSignal,'The index reused the first timeout.');
    checkedIndex=true;
   }else if(query.has('version') && !firstVersionSignal){
    firstVersionSignal=options.signal;
    return Promise.resolve(Response.json({code:'starting'},{status:503}));
   }
  }
  if(options?.method==='POST') return Promise.resolve(Response.json({
   answer:'question saved',words_saved:true,version,detail_unavailable:true,delivery_pending:false}));
  if(query.has('body')){
   const saved=query.has('saved');
   if(!saved) bodyReads++;
   if(firstLoad && bodyReads===1) return Promise.resolve(Response.json({code:'starting'},{status:503}));
   const body=unavailable || saved ? CARD_ERROR : fixtureBodies[query.get('body')].replace(studioDetailEnd,
    (recovered ? '<p>The saved question is now available.</p>' : '')+studioDetailEnd);
   const answer=new Response(body,{headers:{'X-Review-Version':version}});
   // A late unavailable body keeps its read in flight past the refresh, as on a loaded machine.
   return unavailable ? new Promise(resolve=>setTimeout(()=>resolve(answer),200)) : Promise.resolve(answer);
  }
  return Promise.resolve(Response.json({version,index,facts:pageRefreshFacts()}));
 };
 const until=async(test,message)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(message);
   await nextFrame();
  }
 };
 const refresh=()=>{
  const refreshed=new Promise(resolve=>content.addEventListener('review-refreshed',resolve,{once:true}));
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  return refreshed;
 };
 try{
  content.querySelector('#filter-show-all').click();
  const row=content.querySelector('[data-list-item]');
  row.querySelector('.list-toggle').click();
  if(firstLoad){
   await until(()=>!error()?.hidden,'The first load did not report the unavailable body.');
   check(bodyReads===2,'The page must retry the first build before it reports an unavailable body.');
   check(error().textContent.includes('The item body is unavailable.') &&
    !detail()?.querySelector('[data-review-card-unavailable]') && !detail()?.querySelector('form'),
    'The first load reports the error without installing the HTTP 200 error body.');
  }else{
   const form=await readyReviewCard(row);
   form.elements.feedback.value='Which check passed?';
   form.elements.feedback.dispatchEvent(new Event('input'));
   form.requestSubmit(form.querySelector('[value="question"]'));
   await until(()=>!form.dataset.sending && !error()?.hidden,'The confirmed save did not report the display error.');
   unavailable=true;version='unavailable';
   await refresh();
   check(checkedIndex,'The new version needs a fresh index.');
   // The next refresh can retry once the page marks the failed read.
   await until(()=>bodyReads>=2 && content.querySelector('[data-list-item][data-body-loaded="failed"]'),
    'The refresh did not mark the unavailable body.');
   check(detail()?.querySelector('form')===form && !detail()?.querySelector('[data-review-card-unavailable]') &&
    error().textContent==='Saved; the item could not refresh.',
    'The HTTP 200 error body leaves the shown form and saved message in place.');
  }
  const reads=bodyReads;
  unavailable=false;recovered=true;
  await refresh();
  await until(()=>detail()?.textContent.includes('The saved question is now available.'),'The body did not recover.');
  check(bodyReads===reads+1 && error()?.hidden && detail().textContent.includes('The saved question is now available.'),
   'A refresh of the same version requests and displays the recovered body.');
 }catch(error){failures.push(String(error));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        probe = probe.replace('CARD_ERROR', json.dumps(review_page.CARD_ERROR.decode()).replace('</', '<\\/'))
        for first_load in (False, True):
            with self.subTest(first_load=first_load):
                script = probe.replace('FIRST_LOAD', json.dumps(first_load))
                self.assertEqual(self.firefox_probe_results(markup.replace('</body>', script + '</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_shows_saved_actions_and_refreshes_until_delivery_ends(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        validating = replace(change, state=review_items.ReviewState.VALIDATING, actions=('question',))
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const fetchPage=window.fetch,content=document.querySelector('[data-review]');
 const row=()=>content.querySelector('[data-list-item]');
 const detail=()=>recordDetails(row());
 const [key]=Object.keys(fixtureBodies);
 const body=(revision,words)=>{
  const copy=document.createElement('template');copy.innerHTML=fixtureBodies[key];
  copy.content.querySelector('[name="revision"]').value=revision;
  copy.content.querySelector('[data-review-body]').insertAdjacentHTML('afterbegin','<p>'+words+'</p>');
  return copy.innerHTML;
 };
 const action=ACTION,filter=FILTER;
 let bodyReads=0,pageVersion=content.dataset.version,pendingDelivery=true;
 window.fetch=async(url,options)=>{
  const query=new URL(url,location.href).searchParams;
  if(options?.method==='POST'){
   pageVersion='own';
   const reply={answer:'saved',words_saved:true,version:'own',delivery_pending:true,delivery:'fixture-delivery',detail_revision:'own-revision'};
   reply.state=action==='feedback' ? 'Waiting' : undefined;
   if(action==='feedback'){
    const saved=document.createElement('template');saved.innerHTML=body('own-revision','The saved words.');
    reply.detail_html=saved.innerHTML;
   }
   return Response.json(reply);
  }
  if(query.has('body') && ['own','during','settled','foreign'].includes(pageVersion)){
   const version=pageVersion;
   const words={own:'The saved words.',during:'Delivery in progress.',settled:'Delivery ended.',
    foreign:'A new owner update.'}[version];
   bodyReads++;
   return new Response(body(version+'-revision',words),{headers:{'X-Review-Version':version}});
  }
  if(!query.has('body') && (query.has('version') || query.has('index'))){
   const index=JSON.parse(content.querySelector('[data-review-index]').textContent);
   if(action==='feedback') index.r[0][6]=1;
   return Response.json({version:pageVersion,index,delivery_pending:pendingDelivery,facts:pageRefreshFacts()});
  }
  return fetchPage(url,options);
 };
 const until=async(test,message)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(message);
   await nextFrame();
  }
 };
 try{
  content.querySelector(filter).click();
  row().querySelector('.list-toggle').click();
  const form=await readyReviewCard(row());
  form.elements.feedback.value='Which check passed?';
  form.elements.feedback.dispatchEvent(new Event('input'));
  form.requestSubmit(form.querySelector('[value="'+action+'"]'));
  await until(()=>detail()?.textContent.includes('The saved words.'),'The saved body did not appear.');
  check(action!=='question' || bodyReads>0,'Ask requests the saved body.');
  const refresh=version=>{
   pageVersion=version;
   dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  };
  await until(()=>content.dataset.version==='own','The saved index did not refresh.');
  refresh('during');
  await until(()=>detail().textContent.includes('Delivery in progress.'),'The pending delivery did not refresh.');
  pendingDelivery=false;
  refresh('settled');
  await until(()=>detail().textContent.includes('Delivery ended.'),'The settled delivery did not refresh.');
  refresh('foreign');
  await until(()=>detail().textContent.includes('A new owner update.'),'The owner update did not refresh.');
 }catch(error){failures.push(String(error));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        for item, action, filter_id in ((validating, 'question', '#filter-show-all'),
                                        (change, 'feedback', '#filter-show-open')):
            with self.subTest(type=item.type, action=action):
                with patch_snapshot_records([item]):
                    markup = browser_markup(self.root)
                script = probe.replace('ACTION', json.dumps(action)).replace('FILTER', json.dumps(filter_id))
                self.assertEqual(self.firefox_probe_results(markup.replace('</body>', script + '</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_closing_action_closes_when_the_saved_detail_is_unavailable(self) -> None:
        self.use_legacy_change_index()
        markup = browser_markup(self.root)
        probe = r'''<script>
(async()=>{
 const failures=[],fetchPage=window.fetch,content=document.querySelector('[data-review]');
 const opened=()=>content.querySelector('[data-record-inline-view]');
 window.fetch=(url,options)=>{
  if(options?.method==='POST')
   return Promise.resolve(Response.json({answer:'parked',words_saved:false,detail_unavailable:true,delivery_pending:false}));
  const query=new URL(url,location.href).searchParams;
  if(query.get('version')==='1')
   return Promise.resolve(Response.json({version:content.dataset.version,facts:pageRefreshFacts()}));
  return fetchPage(url,options);
 };
 try{
  const row=content.querySelector('[data-list-item]');
  row.querySelector('.list-toggle').click();
  const form=await readyReviewCard(row);
  if(ACTION==='later'){
   form.querySelector('[data-later-toggle]').click();
   form.querySelector('[data-later-preset]').click();
  }else form.requestSubmit(form.querySelector('[value="'+ACTION+'"]'));
  const end=performance.now()+8000;
  while(opened() && performance.now()<end) await nextFrame();
  const error=content.querySelector('[data-hidden-action-status]');
  if(opened() || error.hidden || !error.textContent.includes('Saved; the item could not refresh.'))
   failures.push('The confirmed closing action collapses the row and reports the display failure.');
 }catch(error){failures.push(String(error));}
 await fetchPage('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        for action in ('later', 'works'):
            with self.subTest(action=action):
                script = probe.replace('ACTION', json.dumps(action))
                self.assertEqual(self.firefox_probe_results(markup.replace('</body>', script + '</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_history_opens_a_filtered_review_and_submits_only_its_own_form(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'page-owner/C{number}', id=f'page-owner/C{number}', title=title,
                           state=review_items.ReviewState.OPEN)
                   for number, title in ((1, 'Source task'), (2, 'Target task'))]
        with patch_snapshot_records(records):
            markup = browser_markup(self.root)
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const realFetch=window.fetch,source='page-owner/C1',target='page-owner/C2';
 const findForm=()=>document.querySelector('[data-record-inline-detail] [data-review-form]');
 const row=key=>document.querySelector('[data-list-item][data-key="'+key+'"]');
 const shown=()=>new URLSearchParams(location.hash.slice(1));
 const changed=()=>new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
 const requests=[];
 let releaseBody,bodyRequested;
 const delayedBody=new Promise(resolve=>{releaseBody=resolve;});
 const requested=new Promise(resolve=>{bodyRequested=resolve;});
 window.fetch=async(url,options)=>{
  if(options?.method==='POST'){
   requests.push(new URLSearchParams(options.body));
   return new Promise(()=>{});
  }
  if(new URL(url,location.href).searchParams.get('body')===target){
   bodyRequested();await delayedBody;
  }
  return realFetch(url,options);
 };
 const until=async condition=>{
  const end=performance.now()+8000;
  while(!condition()){
   if(performance.now()>end) throw new Error('The expected form did not load.');
   await nextFrame();
  }
 };
 const draft=(form,value)=>{
  form.elements.feedback.value=value;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 };
 const send=form=>form.dispatchEvent(new SubmitEvent('submit',{cancelable:true,submitter:form.querySelector('[value="works"]')}));
 try{
  row(source).querySelector('.list-toggle').click();
  const first=await readyReviewCard(row(source));
  draft(first,'Source draft.');
  const sourceURL=location.href,sourceState=history.state;
  history.replaceState({recordTable:{opened:[target],linkedItem:'',revealedLinkedItem:'',top:scrollY}},'',
   '#'+new URLSearchParams({show:'open',q:'Source task',item:target}));
  history.pushState(sourceState,'',sourceURL);
  const back=changed();history.back();await back;
  check(recordIsOpen(row(target)) && shown().get('q')==='Source task' &&
   document.querySelector('#list-search').value==='Source task' && !findForm(),
   'Back opens the filtered target with its filters and waits for its form.');
  send(first);
  check(requests.length===0,'The previous form cannot submit while the target body loads.');
  await until(()=>!findForm() && recordIsOpen(row(target)));
  await requested;releaseBody();
  await until(()=>findForm()?.elements.row.value===target);
  const second=findForm(),token=second.elements.token.value,revision=second.elements.revision.value;
  draft(second,'Target draft.');
  const forward=changed();history.forward();await forward;
  await until(()=>findForm()?.elements.row.value===source);
  check(findForm().elements.feedback.value==='Source draft.','Forward restores the source draft.');
  const backAgain=changed();history.back();await backAgain;
  await until(()=>findForm()?.elements.row.value===target);
  const form=findForm();
  check(form.elements.feedback.value==='Target draft.','Back restores the target draft.');
  form.elements.row.value=source;send(form);form.elements.row.value=target;
  check(requests.length===0,'The form must identify the active record before it can submit.');
  send(form);
  const post=requests[0];
  check(requests.length===1 && post.get('row')===target && post.get('token')===token &&
   post.get('revision')===revision && post.get('feedback')==='Target draft.',
   'The POST contains the signed target identity and its draft.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
        self.assertEqual(self.firefox_probe_results(markup.replace('</body>', probe + '</body>').encode()), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_windowed_rows_keep_open_cards_and_drafts_across_scroll_and_refresh(self) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(conf.path('review_links'), 'page_request_timeout_seconds=3\n')
        key = self.question()
        records = review_items.read(self.root)
        question = next(item for item in records if item.key == key)
        assert isinstance(question.source,review_items.QuestionSource)
        question.source.record.item['parts']=update_registration.QuestionParts(
            ask='Which layout?',context='Keep the draft.',items=[],recommend='',choices=['Compact','Wide'])
        change = next(item for item in records if item.type == review_items.ReviewType.CHANGE)
        records = [question]+[replace(change,key=f'page-owner/C{number}',id=f'page-owner/C{number}',
            title=f'Review change {number}', state=review_items.ReviewState.OPEN)
            for number in range(1,401)]
        with patch_snapshot_records(records):
            initial = review_page.build_snapshot(self.root)
        changed = [replace(item,times=replace(item.times,updated=item.times.updated+timedelta(seconds=1)))
                   for item in records if isinstance(item.times.updated, datetime)]
        self.assertEqual(len(changed), len(records))
        with patch_snapshot_records(changed):
            fresh = review_page.build_snapshot(self.root)
        fresh = replace(fresh,browser=change_page.ReviewBrowser('fresh-browser-token',''))
        expected_token = change_browser.row_token(fresh.browser,key)
        expected_revision = review_page.record_revision(fresh.records[key], fresh.assets)
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 WAIT_FOR_BROWSER_STATE
 const refresh=()=>{
  const review=document.querySelector('[data-review]');
  const refreshed=new Promise(resolve=>review.addEventListener('review-refreshed',resolve,{once:true}));
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  return refreshed;
 };
 const row=key=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
 const inline=()=>document.querySelector('[data-record-inline-view]');
 const close=()=>inline().closest('[data-list-item]').querySelector('.list-toggle').click();
 const form=key=>recordDetails(row(key))?.querySelector('[data-review-form]');
 const open=async key=>{
  if(!recordIsOpen(row(key))){
   if(row(key)) row(key).querySelector('.list-toggle').click();
   else location.hash=new URLSearchParams({item:key});
  }
  await until(()=>recordIsOpen(row(key)) && form(key),'the open card '+key);await nextFrame(2);
 };
 try{
  await until(()=>window.releaseColdBody,'the pending linked card');
  await nextFrame(2);await nextFrame(2);
  check(document.querySelectorAll('[data-list-item]').length>1,
    'F077: the table mounts while the linked body request is pending.');
  window.releaseColdBody();
  await until(()=>form('page-owner/C399'),'the cold Open card');
  check(window.coldBodyMounts===0,'The cold card request starts before the first summary mounts.');
  check(row('page-owner/C399').dataset.state==='Open' &&
   row('page-owner/C399').querySelector('.list-toggle').getAttribute('aria-expanded')==='true',
   'An Open item opens directly from its key.');
  check(document.querySelectorAll('[data-list-item]').length<=100,'The first window mounts at most 100 summaries.');
  const firstToggle=row('page-owner/C399').querySelector('.list-toggle');
  const secondToggle=row('page-owner/C381').querySelector('.list-toggle');
  secondToggle.click();
  check(firstToggle.getAttribute('aria-expanded')==='false' && secondToggle.getAttribute('aria-expanded')==='true',
   'Opening the second Review row closes the first row.');
  await open(DRAFT_KEY);
  const draft=form(DRAFT_KEY),choice=recordDetails(row(DRAFT_KEY)).querySelector('input[name=choice]');
  choice.checked=true;choice.dispatchEvent(new Event('change'));
  draft.elements.feedback.value='Keep these draft words.';draft.elements.feedback.dispatchEvent(new Event('input'));
  const choiceValue=choice.value,first=[...document.querySelectorAll('[data-list-item]')].map(node=>node.dataset.key);
  close();
  document.querySelector('#list-search').focus({preventScroll:true});
  scrollTo(0,document.documentElement.scrollHeight);await until(()=>!row(DRAFT_KEY),'the closed draft to leave the window');
  check(document.querySelectorAll('[data-list-item]').length<=100 &&
    [...document.querySelectorAll('[data-list-item]')].some(node=>!first.includes(node.dataset.key)),
    'Scrolling loads distant summaries and removes old summaries.');
  check(!row(DRAFT_KEY) && !inline(),'The closed card leaves the window during distant scrolling.');
  await open(DRAFT_KEY);
  check(form(DRAFT_KEY).elements.feedback.value==='Keep these draft words.' &&
   recordDetails(row(DRAFT_KEY)).querySelector('input[name=choice]:checked')?.value===choiceValue,
   'Feedback and choice survive removal and mounting by key.');
  const feedback=form(DRAFT_KEY).elements.feedback;
  feedback.focus();
  scrollTo(0,document.documentElement.scrollHeight);await nextFrame(2);await nextFrame(2);
  check(document.activeElement===feedback && feedback.isConnected,'F013: scrolling keeps the focused row mounted.');
  await open(DRAFT_KEY);
  form(DRAFT_KEY).elements.feedback.focus();
  await fetch('/advance');
  await refresh();
  await until(()=>form(DRAFT_KEY)?.elements.token.value===EXPECTED_TOKEN,'the refreshed form');
  check(!inline().querySelector('[data-show-record-updates]'),'The inline row has no update control.');
  check(document.activeElement===form(DRAFT_KEY).elements.feedback,'F007: refresh retains focus in the row.');
  check(form(DRAFT_KEY).elements.feedback.value==='Keep these draft words.' &&
   recordDetails(row(DRAFT_KEY)).querySelector('input[name=choice]:checked')?.value===choiceValue,
   'The open card and all editable values survive a new snapshot.');
  check(form(DRAFT_KEY).elements.token.value===EXPECTED_TOKEN,
   'The refreshed body supplies the current row token.');
  check(form(DRAFT_KEY).elements.revision.value===EXPECTED_REVISION,
   'F024: the refreshed body supplies the current record revision.');
  await fetch('/reset-counts');
  await refresh();
  const counts=await (await fetch('/counts')).json();
  check(counts.version===1 && counts.index===0,'An unchanged version does not fetch the index.');
  document.activeElement.blur();
  const originalFetch=window.fetch;
  let releaseBody,releaseSave,posts=0,conflict='',holdVersion=false,timeoutVersion=false,stalled=false;
  let releaseVersion;
  const delayedBody=new Promise(resolve=>{releaseBody=resolve;});
  const delayedSave=new Promise(resolve=>{releaseSave=resolve;});
  window.fetch=async(url,options)=>{
   if(options?.method==='POST' && url===location.pathname){
    if(conflict){
     await originalFetch(conflict);
     const reason=conflict==='/remove-conflict' ? 'This item is no longer on the list.' :
      conflict.startsWith('/revise-conflict') ? 'This item changed.' : 'This item is already Done.';
     return new Response(JSON.stringify({reason}),{status:409});
    }
    posts++;document.dispatchEvent(new Event('fixture-progress'));
    await delayedSave;return new Response(JSON.stringify({reason:'Retry the save.'}),{status:400});
   }
   if(new URL(url,location.href).searchParams.get('version')==='1'){
    if(holdVersion){
     holdVersion=false;
     await new Promise(resolve=>{
      releaseVersion=resolve;
      document.dispatchEvent(new Event('fixture-progress'));
     });
    }
    if(timeoutVersion){
     timeoutVersion=false;stalled=true;
     document.dispatchEvent(new Event('fixture-progress'));
     if(!options?.signal) throw new Error('The reload has no deadline.');
     return new Promise((_,reject)=>{
      options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
     });
    }
   }
   const response=await originalFetch(url,options);
   if(new URL(url,location.href).searchParams.get('body')==='page-owner/C2') await delayedBody;
   return response;
  };
  location.hash=new URLSearchParams({item:'page-owner/C2'});
  await until(()=>row('page-owner/C2')?.querySelector('.list-toggle').getAttribute('aria-expanded')==='true','the delayed card');
  const top=scrollY;
  scrollTo(0,document.documentElement.scrollHeight);await nextFrame(2);
  check(recordIsOpen(row('page-owner/C2')),'The delayed row stays open after background scroll.');
  scrollTo(0,top);releaseBody();
  const ready=async key=>{
   const end=performance.now()+1500;
   while(!form(key) && performance.now()<end) await nextFrame(2);
   return form(key);
  };
  check(await ready('page-owner/C2'),'F003: the delayed response fills the open row.');
  const pending=form('page-owner/C2');
  pending.elements.later.value='2030-12-02T18:30';
  pending.requestSubmit(pending.querySelector('button[value=later]'));
  await until(()=>posts===1,'the save request');
  pending.elements.feedback.value='Edit during save.';
  pending.elements.feedback.dispatchEvent(new Event('input'));
  pending.elements.later.value='2030-12-03T18:30';
  pending.elements.later.dispatchEvent(new Event('input'));
  pending.elements.later.blur();
  scrollTo(0,document.documentElement.scrollHeight);await nextFrame(2);
  check(new URLSearchParams(location.hash.slice(1)).get('item')==='page-owner/C2','The open row keeps its address during the save.');
  scrollTo(0,top);await until(()=>form('page-owner/C2'),'the pending form');
  const replacement=form('page-owner/C2');
  const laterButton=replacement.querySelector('button[value=later]');
  check(replacement.elements.later.value==='2030-12-03T18:30',
   'F019: the form mounts with the Later time edited during the save.');
  replacement.elements.later.value='2030-12-02T18:30';
  replacement.requestSubmit(laterButton);
  check(laterButton.disabled && posts===1,'F002: a remounted form cannot submit a second save.');
  releaseSave();
  await until(()=>!replacement.dataset.sending,'the failed save to finish',replacement);
  check(replacement.elements.feedback.value==='Edit during save.',
   'F019: a failed save keeps text edited before the form remounted.');
  const previousVersion=document.querySelector('[data-review]').dataset.version;
  await fetch('/advance-again');
  location.hash=new URLSearchParams({item:'page-owner/C4'});
  check(await ready('page-owner/C4'),'The newer card body loads.');
  await until(()=>document.querySelector('[data-review]').dataset.version!==previousVersion,
   'the index refresh after the body loads');
  check(row('page-owner/C4').dataset.title==='a newer summary','F004: the body version refreshes the summary.');
  const openAddress=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=new URLSearchParams({show:'open',item:'page-owner/C4'});
  await openAddress;
  await until(()=>document.querySelector('[data-review]').dataset.show==='open' && form('page-owner/C4'),'the Open form');
  conflict='/resolve-conflict';
  const stale=form('page-owner/C4');
  const conflictVersion=document.querySelector('[data-review]').dataset.version;
  stale.requestSubmit(stale.querySelector('button[value=works]'));
  await until(()=>!row('page-owner/C4') && !stale.dataset.sending &&
   document.querySelector('[data-review]').dataset.version!==conflictVersion,
   'the refreshed view without the completed row',stale);
  const conflictNotice=document.querySelector('[data-hidden-action-status]');
  check(document.querySelector('[data-review]').dataset.show==='open' &&
   !conflictNotice.hidden && conflictNotice.textContent.includes('This item is already Done.'),
   'F015: HTTP 409 keeps the reason when the completed item leaves Review.');
  await open(DRAFT_KEY);
  conflict='/revise-conflict';
  const oldQuestion=form(DRAFT_KEY),questionRevision=oldQuestion.elements.revision.value;
  check(recordDetails(row(DRAFT_KEY)).querySelector('input[name=choice]:checked')?.value===choiceValue,
   'The question has a selected choice before the save.');
  oldQuestion.requestSubmit(oldQuestion.querySelector('button[value=answer]'));
  await until(()=>form(DRAFT_KEY)?.elements.revision.value===REVISED_QUESTION &&
   !form(DRAFT_KEY).querySelector('button[value=answer]').disabled,'the revised question form');
  const newQuestion=form(DRAFT_KEY);
  check(newQuestion.elements.revision.value!==questionRevision,'Revision recovery loads a different revision.');
  check(newQuestion.elements.feedback.value==='Keep these draft words.','Revision recovery keeps the feedback.');
  check(recordDetails(row(DRAFT_KEY)).querySelector('input[name=choice]:checked')?.value===choiceValue,
   'Revision recovery keeps the selected choice.');
  check(newQuestion.querySelector('[data-send-status]').textContent.includes('This item changed.'),
   'Revision recovery shows the reason for refusal.');
  conflict='/revise-conflict-again';holdVersion=true;
  newQuestion.requestSubmit(newQuestion.querySelector('button[value=answer]'));
  await until(()=>releaseVersion,'the first recovery reload');
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await until(()=>form(DRAFT_KEY)?.elements.revision.value===REVISED_AGAIN,'the revision from the second refresh');
  const latestQuestion=form(DRAFT_KEY);
  check(!latestQuestion.querySelector('button[value=answer]').disabled,
   'A newer revision has usable actions while the first reload is pending.');
  latestQuestion.elements.feedback.value='Keep these newer words.';
  latestQuestion.elements.feedback.dispatchEvent(new Event('input'));
  releaseVersion();
  await nextFrame(2);await nextFrame(2);
  check(latestQuestion.elements.feedback.value==='Keep these newer words.',
   'The first recovery preserves words typed into the newer revision.');
  conflict='/stall-conflict';timeoutVersion=true;
  latestQuestion.requestSubmit(latestQuestion.querySelector('button[value=answer]'));
  await until(()=>stalled,'the stalled recovery request');
  check(form(DRAFT_KEY).querySelector('button[value=answer]').disabled,
   'The stale revision is locked during its reload.');
  await until(()=>!form(DRAFT_KEY).querySelector('button[value=answer]').disabled,'the reload deadline',undefined,8000);
  check(document.querySelector('[data-page-status]').dataset.state==='Failed' &&
   document.querySelector('[data-review]').dataset.requestTimeoutSeconds==='3',
   'The configured recovery deadline releases the stale revision.');
  check(form(DRAFT_KEY).elements.feedback.value==='Keep these newer words.',
   'A timed-out reload keeps the current words.');
  const remountDraft=async()=>{
   const previous=form(DRAFT_KEY);
   close();
   document.activeElement.blur();
   scrollTo(0,document.documentElement.scrollHeight);
   await until(()=>!row(DRAFT_KEY),'the closed question to leave the window');
   await open(DRAFT_KEY);
   check(form(DRAFT_KEY)!==previous,'Review mounts a replacement form.');
   return form(DRAFT_KEY);
  };
  for(const [route,revision,words] of [
   ['/revise-conflict',REVISED_QUESTION,''],
   ['/revise-conflict-again',REVISED_AGAIN,'Words typed into the replacement form.']
  ]){
   conflict=route;holdVersion=true;releaseVersion=null;
   const staleQuestion=form(DRAFT_KEY);
   staleQuestion.requestSubmit(staleQuestion.querySelector('button[value=answer]'));
   await until(()=>releaseVersion,'the held recovery reload');
   dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
    await until(()=>form(DRAFT_KEY)?.elements.revision.value===revision,'the newer question form');
   const edited=words ? await remountDraft() : form(DRAFT_KEY);
   edited.elements.feedback.focus();
   edited.elements.feedback.value=words;
   edited.elements.feedback.dispatchEvent(new Event('input'));
   const replacement=await remountDraft();
   check(replacement.elements.feedback.value===words,'The replacement starts with the current words.');
   const status=replacement.querySelector('[data-send-status]');
   status.textContent='';
   releaseVersion();
   await until(()=>status.textContent.includes('This item changed.'),'the first recovery to finish',status);
   check(replacement.elements.feedback.value===words,'The first recovery keeps the current words.');
   check((await remountDraft()).elements.feedback.value===words,'The stored draft keeps the current words.');
  }
  conflict='/remove-conflict';
  await open('page-owner/C6');
  const removed=form('page-owner/C6');
  removed.elements.later.value='2030-12-02T18:30';
  const removalVersion=document.querySelector('[data-review]').dataset.version;
  removed.requestSubmit(removed.querySelector('button[value=later]'));
  await until(()=>!row('page-owner/C6') && document.querySelector('[data-review]').dataset.version!==removalVersion,
   'the refreshed view without the removed row');
  const notice=document.querySelector('[data-hidden-action-status]');
  check(notice && !notice.hidden && notice.textContent.includes('This item is no longer on the list.'),
   'F029: the page retains the conflict reason when refresh removes the card.');
 }catch(error){failures.push(String(error), ...window.coldErrors);}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        results: list[list[str]] = []
        requested_bodies: list[str] = []
        complete = threading.Event()
        current = [(initial, initial.sequence)]
        with patch_snapshot_records([
                replace(item,title='A newer summary') if item.key=='page-owner/C4' else item
                for item in changed]):
            newer = review_page.build_snapshot(self.root)
        with patch_snapshot_records([
                item for item in newer.records.values() if item.key != 'page-owner/C4']):
            accepted = review_page.build_snapshot(self.root)
        with patch_snapshot_records([
                replace(item, title='Which layout fits the release?') if item.key == key else item
                for item in accepted.records.values()]):
            revised = review_page.build_snapshot(self.root)
        with patch_snapshot_records([
                replace(item, title='Which layout fits the next release?') if item.key == key else item
                for item in revised.records.values()]):
            revised_again = review_page.build_snapshot(self.root)
        with patch_snapshot_records([
                item for item in revised_again.records.values() if item.key != 'page-owner/C6']):
            deleted = review_page.build_snapshot(self.root)
        transitions = {
            '/advance': fresh,
            '/advance-again': newer,
            '/resolve-conflict': accepted,
            '/revise-conflict': revised,
            '/revise-conflict-again': revised_again,
            '/remove-conflict': deleted,
        }
        probe = (probe.replace('WAIT_FOR_BROWSER_STATE', WAIT_FOR_BROWSER_STATE)
                 .replace('DRAFT_KEY', json.dumps(key)).replace('EXPECTED_TOKEN', json.dumps(expected_token))
                 .replace('EXPECTED_REVISION', json.dumps(expected_revision))
                 .replace('REVISED_QUESTION', json.dumps(review_page.record_revision(revised.records[key], revised.assets)))
                 .replace('REVISED_AGAIN', json.dumps(review_page.record_revision(revised_again.records[key], revised_again.assets))))
        counts = {'version':0,'index':0}
        spy = """<script>window.coldErrors=[];
addEventListener('error',event=>window.coldErrors.push(event.message));
addEventListener('unhandledrejection',event=>window.coldErrors.push(String(event.reason)));
const measuredFetch=fetch;window.fetch=async(url,options)=>{
 const fields=new URL(url,location.href).searchParams;
 if(fields.has('index') && fields.has('for-you')) throw new Error('The Review index request must omit the for-you parameter.');
 if(fields.get('body')==='page-owner/C399' && window.coldBodyMounts===undefined){
  window.coldBodyMounts=document.querySelectorAll('[data-list-item]').length;
  const response=measuredFetch(url,options);
  await new Promise(resolve=>{
   window.releaseColdBody=resolve;
   document.dispatchEvent(new Event('fixture-progress'));
  });
  return response;
 }
 return measuredFetch(url,options);
};</script>"""
        page = initial.render(show='all').decode()
        page, replacements = re.subn(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        self.assertEqual(replacements, 1)
        markup = page.replace('<head>', '<head><script>'+NEXT_FRAME_SCRIPT+'</script>'+spy, 1)
        markup = markup.replace('</body>', probe+'</body>')

        class Probe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                route=urlsplit(self.path)
                fields=parse_qs(route.query)
                snapshot, sequence = current[0]
                content_type='text/html; charset=utf-8'
                if next_snapshot := transitions.get(route.path):
                    current[0] = (next_snapshot, sequence + 1)
                    body=b''
                elif route.path=='/stall-conflict':
                    body=b''
                elif route.path=='/reset-counts':
                    counts.update(version=0,index=0)
                    body=b''
                elif route.path=='/counts':
                    body=json.dumps(counts).encode()
                    content_type='application/json'
                elif 'body' in fields:
                    requested_bodies.append(fields['body'][0])
                    body=snapshot.body(fields['body'][0])
                elif 'index' in fields:
                    counts['index']+=1
                    payload = cast(dict[str, object], json.loads(snapshot.index_response()))
                    payload['facts'] = {**snapshot.facts(), 'sequence': sequence}
                    body=json.dumps(payload).encode()
                    content_type='application/json'
                elif 'version' in fields:
                    counts['version']+=1
                    facts = {**snapshot.facts(), 'sequence': sequence}
                    body=json.dumps({'version':snapshot.version,'facts':facts}).encode()
                    content_type='application/json'
                else:
                    body=markup.encode()
                self.send_response(200)
                self.send_header('Content-Type',content_type)
                if 'body' in fields:
                    self.send_header('X-Review-Version',snapshot.version)
                self.send_header('Content-Length',str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                results.append(cast(list[str],json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                complete.set()
                self.send_response(204)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        self.run_browser_probe(Probe, complete, route='/#item=page-owner%2FC399')
        self.assertEqual(results,[[]])
        self.assertEqual(
            set(requested_bodies),
            {'page-owner/C399', 'page-owner/C381', key, 'page-owner/C2', 'page-owner/C4', 'page-owner/C6'},
            'Only opened keys request a body.',
        )

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_studio_refresh_rejects_a_cut_review_card(self) -> None:
        self.studio_card_refresh_probe(r"""
 const notice=doc.querySelector('[data-review-card-notice]');
 const complete=await fresh().text();
 let reads=0;
 win.fetch=async()=>new win.Response(++reads===1 ? complete.slice(0,-1) : complete);
 field.value='Keep the unsent words.';
 field.dispatchEvent(new win.Event('input',{bubbles:true}));
 refresh();
 await until(()=>notice.textContent==='The card could not refresh. The card is unavailable.',
  'the card refresh error',doc.body);
 check(form()===original && field.value==='Keep the unsent words.' && reads===1,
  'A cut response keeps the original card and its draft.');
 refresh();
 await until(()=>revision()==='fresh-revision','the complete card',doc.body);
 check(form()!==original && form().elements.feedback.value==='Keep the unsent words.' && reads===2,
  'The next refresh uses the complete response and keeps the draft.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_bookmarked_review_card_rejects_a_cut_body(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        key = self.change_with_unread_answer()
        place = review_page.card_url(key)
        card = review_page.build_snapshot(self.root).body(key, view=review_page.ReviewBodyView.CARD)
        probe = br"""<iframe></iframe><script>
const frame=document.querySelector('iframe');
frame.addEventListener('load',()=>{
 const failures=[];
 const form=frame.contentDocument.querySelector('[data-review-form]');
 const notice=frame.contentDocument.querySelector('[data-review-card-notice]');
 if(CUT ? form || notice?.textContent!=='The card is unavailable.' || !notice.getClientRects().length
        : !form || notice?.textContent)
  failures.push('The bookmark shows a complete card or the existing failure notice.');
 void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
frame.src=PLACE;
</script>"""
        title = card.index(b'</title>') + len(b'</title>')
        for end in (title, len(card) - 1, len(card)):
            with self.subTest(end=end):
                script = probe.replace(b'CUT', json.dumps(end < len(card)).encode())
                script = script.replace(b'PLACE', json.dumps(place).encode())
                self.assertEqual(window_probe_results(
                    {review_page.PAGE_PATH: card[:end], '/probe': script}, '/probe', 'firefox'), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_standalone_card_leaves_before_the_reply_and_returns_with_the_draft(self) -> None:
        from scripts.review_links.test_page_frame import window_probe_results

        key = self.change_with_unread_answer()
        card = review_page.build_snapshot(self.root).body(key, view=review_page.ReviewBodyView.CARD)
        probe = r"""<iframe></iframe><script>
const frame=document.querySelector('iframe');
frame.addEventListener('load',async()=>{
 const failures=[];
 WAIT_FOR_BROWSER_STATE
 try{
  const win=frame.contentWindow,doc=frame.contentDocument;
  const form=doc.querySelector('[data-review-form]'),row=form.closest('[data-list-item]');
  let reply;
  win.fetch=url=>String(url).endsWith('/confirm') ? Promise.resolve(win.Response.json({})) :
   new Promise(resolve=>{reply=resolve;});
  form.elements.feedback.value='Keep the draft.';
  form.elements.feedback.dispatchEvent(new win.Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="works"]'));
  if(!reply || row.getClientRects().length) failures.push('The card must leave before the reply.');
  reply(win.Response.json({reason:'Try again.'},{status:400}));
  await until(()=>!form.dataset.sending,'the failed save',doc.body);
  if(!row.getClientRects().length || form.elements.feedback.value!=='Keep the draft.' ||
     doc.querySelector('[data-review-card-notice]').textContent!=='Try again.')
   failures.push('The card must return with its draft and the reason.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
},{once:true});
frame.src=PLACE;
</script>"""
        probe = probe.replace('WAIT_FOR_BROWSER_STATE', WAIT_FOR_BROWSER_STATE).replace('PLACE', json.dumps(review_page.card_url(key)))
        self.assertEqual(window_probe_results(
            {review_page.PAGE_PATH: card, '/probe': probe.encode()}, '/probe', 'firefox'), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_studio_refresh_keeps_the_pending_show_updates_action(self) -> None:
        self.studio_card_refresh_probe(r"""
 const url=win.location.href;
 let reads=0;
 win.fetch=(target,options)=>{
  if(options?.method==='POST') return Promise.resolve(win.Response.json({reason:'The item changed.'},{status:409}));
  if(target===url){reads++;return Promise.resolve(fresh());}
  throw new Error('Unexpected request '+target);
 };
 original.requestSubmit(original.querySelector('[value="works"]'));
 await until(()=>!show.hidden && !original.dataset.sending,'Show updates',doc.body);
 refresh();
 await frames();
 if(reads!==1 || form()!==original || show.hidden)
  throw new Error('The refresh replaced the form while Show updates was pending.');
 show.click();
 await until(()=>show.hidden,'the accepted revision',doc.body);
 check(revision()==='fresh-revision','Show updates applies the replacement.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_studio_waits_to_apply_a_refresh_while_the_user_types(self) -> None:
        self.studio_card_refresh_probe(r"""
 const reply=Promise.withResolvers();
 let reads=0;
 win.fetch=()=>{reads++;return reply.promise;};
 field.focus();
 refresh();
 field.value='Keep my words.';
 // The user types until the check. Under load a frame can come later than the typing delay.
 let typed=0,typing=true;
 const type=()=>{field.dispatchEvent(new win.InputEvent('input',{bubbles:true,data:'.',inputType:'insertText'}));
  typed=performance.now();};
 const keepTyping=()=>{if(typing){type();setTimeout(keepTyping,250);}};
 type();setTimeout(keepTyping,250);
 reply.resolve(fresh());
 await frames();
 typing=false;
 check(reads===1 && form()===original,'The response waits while the user types.');
 await until(()=>revision()==='fresh-revision' && !form().dataset.sending,'the fresh card',doc.body);
 check(performance.now()-typed>=1900,'The form waits for the typing delay.');
 check(form().elements.feedback.value==='Keep my words.','The new form keeps the draft.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_studio_keeps_an_upload_when_a_refresh_brings_a_new_card(self) -> None:
        self.studio_card_refresh_probe(r"""
 let uploadSignal,savePicture;
 // The test ends the upload with savePicture.
 win.fetch=(path,options)=>path!=='/console/pasted-image' ? Promise.resolve(fresh()) : new Promise(done=>{
  uploadSignal=options.signal;
  savePicture=()=>done({ok:true,json:async()=>({path:'/pictures/0123456789abcdef0123.png'})});
  doc.body.dataset.uploadStarted='';
 });
 const box=()=>form().elements.feedback,pending=()=>doc.querySelectorAll('[data-upload=pending]').length;
 const saw=()=>' The card shows '+JSON.stringify({uploadStopped:uploadSignal?.aborted,pendingPictures:pending(),words:box().value})+'.';
 field.focus();
 field.value='Keep the delivery note.';
 field.dispatchEvent(new win.Event('input',{bubbles:true}));
 const clipboard=new win.DataTransfer();
 clipboard.items.add(new win.File(['picture'],'screen.png',{type:'image/png'}));
 const paste=new win.ClipboardEvent('paste',{bubbles:true,cancelable:true});
 Object.defineProperty(paste,'clipboardData',{value:clipboard});
 field.dispatchEvent(paste);
 await until(()=>savePicture,'the upload',doc.body);
 check(pending()===1 && !uploadSignal.aborted,'The card does not show the upload.'+saw());
 refresh();
 await until(()=>revision()==='fresh-revision' && !form().dataset.sending,'the fresh card',doc.body);
 await frames();
 check(form()!==original,'The refresh kept the old card.');
 check(!uploadSignal.aborted && pending()===1,'The new card stopped the upload.'+saw());
 check(box().value==='Keep the delivery note.','The new card lost the words.'+saw());
 savePicture();
 await until(()=>!pending(),'the end of the upload',doc.body);
 await frames();
 check(box().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n','The card lost the picture or the words.'+saw());
 check(doc.querySelector('[data-paste-image-name="0123456789abcdef0123.png"]'),'The card does not show the saved picture.'+saw());
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_studio_defers_refresh_until_the_later_picker_closes(self) -> None:
        self.studio_card_refresh_probe(r"""
 const reply=Promise.withResolvers(),url=win.location.href,realFetch=win.fetch.bind(win);
 let reads=0;
 // Count only card reads. The page can send other requests while the replacement shows.
 win.fetch=(target,options)=>target!==url ? realFetch(target,options)
  : ++reads===1 ? reply.promise : Promise.resolve(fresh());
 refresh();
 const toggle=original.querySelector('[data-later-toggle]');
 toggle.click();
 const picker=original.querySelector('[data-later-menu]');
 picker.querySelector('[data-later-choose]').click();
 const time=picker.querySelector('[data-later-time]');
 time.value='14:';
 time.dispatchEvent(new win.Event('input',{bubbles:true}));
 // The first read must end while the picker is open. Under load the body read can take more than two frames.
 const first=fresh(),body=first.text.bind(first),bodyRead=Promise.withResolvers();
 first.text=async()=>{const text=await body();bodyRead.resolve();return text;};
 reply.resolve(first);
 await bodyRead.promise;
 await frames();
 if(form()!==original || picker.hidden || time.value!=='14:')
  throw new Error('The refresh replaced the open picker or changed its partial time.');
 win.matchMedia=()=>({matches:false});
 const oldCard=original.closest('article'),animate=oldCard.animate.bind(oldCard);
 let fades=0;
 oldCard.animate=(...args)=>{fades++;return animate(...args);};
 toggle.click();
 await until(()=>revision()==='fresh-revision','the refresh after the picker closes',doc.body);
 check(reads===2,'Closing the picker reads the current card.');
 check(fades===0,'Automatic replacement leaves no fade that can block typing.');
""")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_review_snapshot_sequence_accepts_a_clock_rollback(self) -> None:
        self.use_legacy_change_index()
        key = self.change_with_unread_answer()
        record = replace(next(item for item in review_items.read(self.root) if item.key == key), key='change-1')
        page, initial = self.browser_snapshot([record])
        with patch.object(time, 'time', return_value=time.time() - 60):
            _, fresh = self.browser_snapshot([])
        steps = r"""
 const content=document.querySelector('[data-review]');
 check(snapshots.fresh.facts.readAt<snapshots.initial.facts.readAt,'The server clock moves backward.');
 refresh();
 await until(()=>content.dataset.version===snapshots.fresh.version,'the new snapshot after clock rollback');
 check(!row(1),'The new snapshot removes the row.');
"""
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, steps)), [[]])
        cache = review_page.ReviewSnapshotCache(self.root, start_worker=False)
        first = cache.get()
        after = cache.publish_item(first, key, review_page.ReviewRecordNotPublished(), first.members)
        self.assertGreater(after.sequence, first.sequence)
        self.assertEqual(after.read_at, first.read_at)

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_ignores_a_snapshot_older_than_the_saved_review(self) -> None:
        self.use_legacy_change_index()
        key = self.change_with_unread_answer()
        record = next(item for item in review_items.read(self.root) if item.key == key)
        record = replace(record, key='change-1')
        page, initial = self.browser_snapshot([record])
        _, fresh = self.browser_snapshot([])
        steps = r"""
  const content=document.querySelector('[data-review]'),pageFetch=window.fetch;
  const olderReply=Promise.withResolvers();
  window.fetch=async(url,options={})=>{
   if(options.method==='POST')
    return Response.json({answer:'read',words_saved:true,state:'Done',detail_closed:true});
   const response=await pageFetch(url,options);
   if(shown==='initial' && new URL(url,location.href).searchParams.get('version')==='1') olderReply.resolve();
   return response;
  };
  row(1).querySelector('.list-toggle').click();
  const form=await readyReviewCard(row(1));
  check(row(1).dataset.unreadAnswer==='true','The row starts with an unread answer.');
  shown='fresh';
  form.querySelector('[value="read"]').click();
  await until(()=>content.dataset.version===snapshots.fresh.version,'the snapshot without the saved row');
  shown='initial';
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await olderReply.promise;
  await nextFrame(4);
  check(content.dataset.version===snapshots.fresh.version && !row(1),'The older snapshot cannot restore the unread answer.');
"""
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, steps)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_answer_survives_an_older_index(self) -> None:
        key = self.question()
        question = next(item for item in review_items.read(self.root) if item.key == key)
        question = replace(question, key='change-1')
        page, initial = self.browser_snapshot([question])
        updated = question.times.updated
        assert isinstance(updated, datetime)
        older = replace(question, times=replace(question.times, updated=updated + timedelta(seconds=1)))
        current = replace(question, times=replace(question.times, updated=updated + timedelta(seconds=2)))
        _, stale = self.browser_snapshot([older])
        _, card = self.browser_snapshot([current])
        _, fresh = self.browser_snapshot([])
        page = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        steps = r"""
 const content=document.querySelector('[data-review]'),fixtureFetch=window.fetch;
 const pendingIndex=Promise.withResolvers();
 let indexRequested=false;
 window.fetch=async(url,options={})=>{
  if(options.method==='POST'){
   shown='stale';
   return Response.json({answer:'Use the wide layout.',words_saved:true,state:'Done',detail_closed:true,
    version:snapshots.fresh.version});
  }
  const query=new URL(url,location.href).searchParams;
  if(query.has('body')) return new Response(snapshots.card.bodies[query.get('body')],
   {headers:{'X-Review-Version':snapshots.card.version}});
  if(query.has('index') && shown==='stale'){
   indexRequested=true;return pendingIndex.promise;
  }
  return fixtureFetch(url,options);
 };
 row(1).querySelector('.list-toggle').click();
 const form=await readyReviewCard(row(1));
 const updated=JSON.parse(snapshots.card.index).index.r[0][8];
 check(row(1).dataset.updated===updated,'The open card has the later question revision.');
 check(content.dataset.version===snapshots.initial.version,'The index still shows the initial snapshot.');
 form.elements.feedback.value='Use the wide layout.';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 form.requestSubmit(form.querySelector('[value="answer"]'));
 await until(()=>indexRequested && !row(1),'the refresh after the question leaves');
 pendingIndex.resolve(new Response(snapshots.stale.index));
 await until(()=>content.dataset.version===snapshots.stale.version,'the delayed index');
 check(!row(1),'The delayed index must keep the answered question out.');
 refresh();
 await until(()=>content.dataset.version===snapshots.fresh.version,'the index that confirms the answer');
 check(!row(1),'The confirmed index keeps the answered question out.');
"""
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'stale': stale, 'card': card, 'fresh': fresh}, steps)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_open_question_keeps_an_upload_when_a_refresh_brings_a_new_body(self) -> None:
        key = self.question()
        question = replace(next(item for item in review_items.read(self.root) if item.key == key), key='change-1')
        assert isinstance(question.source, review_items.QuestionSource)
        parts = update_registration.QuestionParts(ask='Which layout?', context='The first context.', items=[],
                                                  recommend='', choices=['Compact', 'Wide'])
        question.source.record.item['parts'] = parts
        page, initial = self.browser_snapshot([question])
        question.source.record.item['parts'] = update_registration.QuestionParts(
            ask=parts['ask'], context='Another session changed the context.', items=[], recommend='', choices=parts['choices'])
        updated = question.times.updated
        assert isinstance(updated, datetime)
        changed = replace(question, times=replace(question.times, updated=updated + timedelta(seconds=1)))
        _, fresh = self.browser_snapshot([changed])
        page = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        steps = r"""
 const original=window.fetch;
 let uploadSignal,savePicture;
 // The test ends the upload with savePicture.
 window.fetch=(path,options)=>path!=='/console/pasted-image' ? original(path,options) : new Promise(done=>{
  uploadSignal=options.signal;
  savePicture=()=>done({ok:true,json:async()=>({path:'/pictures/0123456789abcdef0123.png'})});
 });
 row(1).querySelector('.list-toggle').click();
 const field=(await readyReviewCard(row(1))).elements.feedback;
 const detail=()=>recordDetails(row(1)),box=()=>detail()?.querySelector('textarea[name=feedback]');
 const newBody=()=>Boolean(detail()?.textContent.includes('Another session changed the context.'));
 const caret=()=>document.activeElement===box() ? box().selectionStart : 'not in the box';
 const saw=()=>' The page shows '+JSON.stringify({open:recordIsOpen(row(1)),newBody:newBody(),
  uploadStopped:uploadSignal?.aborted,pendingPictures:detail()?.querySelectorAll('[data-upload=pending]').length,
  words:box()?.value,caret:caret()})+'.';
 const wait=async(predicate,message)=>{
  try{await until(predicate,'the page');}catch(_){throw new Error(message+saw());}
 };
 check(!newBody(),'The first body has the new context.'+saw());
 field.focus();
 field.value='Keep the delivery note.';
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const clipboard=new DataTransfer();
 clipboard.items.add(new File(['picture'],'screen.png',{type:'image/png'}));
 const paste=new ClipboardEvent('paste',{bubbles:true,cancelable:true});
 Object.defineProperty(paste,'clipboardData',{value:clipboard});
 field.dispatchEvent(paste);
 field.setSelectionRange(4,4);
 await wait(()=>savePicture,'The upload does not start.');
 check(detail().querySelector('[data-upload=pending]') && !uploadSignal.aborted,'The open question does not show the upload.'+saw());
 refresh();
 await wait(newBody,'The open question does not show the new body during the upload.');
 await nextFrame(2);
 check(recordIsOpen(row(1)),'The refresh closed the question.'+saw());
 check(!uploadSignal.aborted && detail().querySelectorAll('[data-upload=pending]').length===1,'The new body stopped the upload.'+saw());
 check(box()?.value==='Keep the delivery note.','The new body lost the words.'+saw());
 check(caret()===4,'The new body moved the caret.'+saw());
 savePicture();
 await wait(()=>detail().querySelector('[data-paste-image-name="0123456789abcdef0123.png"]'),'The open question lost the picture.');
 check(box().value==='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n','The box lost the picture or the words.'+saw());
 check(!detail().querySelector('[data-upload]'),'The saved picture still shows as an upload.'+saw());
 check(newBody(),'The save removed the new body.'+saw());
 check(caret()===4,'The save moved the caret.'+saw());
"""
        self.assertEqual(self.firefox_probe_results(pasted_image.with_assets(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, steps))), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_a_picture_saved_without_a_review_form_is_in_the_next_form(self) -> None:
        key = self.question()
        question = replace(next(item for item in review_items.read(self.root) if item.key == key), key='change-1')
        page, initial = self.browser_snapshot([question])
        updated = question.times.updated
        assert isinstance(updated, datetime)
        later = [replace(question, times=replace(question.times, updated=updated + timedelta(seconds=second)))
                 for second in (1, 2)]
        (_, fresh), (_, again) = (self.browser_snapshot([record]) for record in later)
        bodies = cast(dict[str, str], fresh['bodies'])
        bodies['change-1'], removed = re.subn(r'<form\b.*?</form>', '<p>No form.</p>', bodies['change-1'], flags=re.DOTALL)
        self.assertEqual(removed, 1)
        page = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        steps = r"""
 const errors=[];
 addEventListener('error',event=>errors.push(event.message));
 row(1).querySelector('.list-toggle').click();
 const old=(await readyReviewCard(row(1))).elements.feedback;
 const detail=()=>recordDetails(row(1)),box=()=>detail()?.querySelector('textarea[name=feedback]');
 old.focus();
 old.value='Keep the delivery note.';
 old.dispatchEvent(new Event('input',{bubbles:true}));
 refresh();
 await until(()=>!old.isConnected && detail()?.textContent.includes('No form.'),'the body without a form');
 const text='Keep the delivery note.\nImage: /pictures/0123456789abcdef0123.png\n';
 old.value=text;
 old.dispatchEvent(new Event('input',{bubbles:true}));
 check(!errors.length,'The old form threw: '+errors.join('; '));
 shown='again';
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(box,'the next form');
 await nextFrame(2);
 check(box().value===text,'The next form does not have the words and the picture. It has '+JSON.stringify(box().value)+'.');
 check(detail().querySelector('[data-paste-image-name="0123456789abcdef0123.png"]') && !detail().querySelector('[data-upload]'),
  'The next form does not show the saved picture.');
"""
        self.assertEqual(self.firefox_probe_results(pasted_image.with_assets(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh, 'again': again}, steps))), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_loads_the_new_card_before_or_after_the_index(self) -> None:
        self.use_legacy_change_index()
        _ = self.legacy_investigation(kind=InvestigationKind.BUG)
        items = review_items.read(self.root)
        # Use a Bug card to exercise Later on Review.
        first = next(item for item in items if item.type == review_items.ReviewType.BUG)
        change = next(item for item in items if item.type == review_items.ReviewType.CHANGE)
        records = [replace(first, key='change-1'),
                   *(replace(change, key=f'change-{number}', id=f'C{number}') for number in range(2, 5))]
        with patch.object(review_page, 'user_zone', return_value=ZoneInfo('America/New_York')):
            page, initial = self.browser_snapshot(records)
        snapshots = {'initial': initial}
        omitted = {'removed': {'C3'}, 'gone': {'C3', 'C4'}, 'closed': {'C2', 'C3', 'C4'}}
        with patch.object(review_page, 'user_zone', return_value=ZoneInfo('UTC')):
            for version in ('fresh', 'third', 'fourth', 'fifth', 'sixth', 'removed', 'gone', 'closed'):
                _, snapshots[version] = self.browser_snapshot([
                    replace(record, title=f'{version} {record.id}') for record in records
                    if record.id not in omitted.get(version, ())])
        page = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        steps = r"""
  const requests=[],content=document.querySelector('[data-review]'),fixtureFetch=window.fetch;
  const response=(key,name)=>key in snapshots[name].bodies ? new Response(
   snapshots[name].bodies[key].replace(studioDetailEnd,'<span data-fixture-body="'+name+'"></span>'+studioDetailEnd),
   {headers:{'X-Review-Version':snapshots[name].version}}) :
   new Response(null,{status:404,headers:{'X-Review-Version':snapshots[name].version}});
  let holdBody='',holdIndex=false,releaseBody,releaseIndex;
  window.fetch=async(url,options)=>{
   const query=new URL(url,location.href).searchParams,body=query.get('body');
   if(body){
    requests.push(body);
    if(holdBody===body) return new Promise(resolve=>{releaseBody=name=>resolve(response(body,name));});
    return response(body,shown);
   }
   if(query.has('index') && holdIndex)
    return new Promise(resolve=>{releaseIndex=name=>resolve(new Response(snapshots[name].index));});
   return fixtureFetch(url,options);
  };
  const form=number=>recordDetails(row(number))?.querySelector('[data-review-form]');
  const marker=number=>recordDetails(row(number))?.querySelector('[data-fixture-body]')?.dataset.fixtureBody;
  const reads=number=>requests.filter(key=>key==='change-'+number).length;
  const at=name=>content.dataset.version===snapshots[name].version;
  const reload=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  // A DOM change marks the card time. A frame wait would add the 1 s frame fallback when Firefox draws no frames.
  const click=async(number,ready)=>{
   let shownAt;
   const mark=()=>{if(shownAt===undefined && ready()) shownAt=performance.now();};
   const changes=new MutationObserver(mark);
   changes.observe(document.body,{childList:true,subtree:true,attributes:true,characterData:true});
   const start=performance.now();
   try{
    summary(number).querySelector('.list-toggle').click();
    mark();
    await until(()=>shownAt!==undefined,'card '+number);
   }finally{changes.disconnect();}
   check(shownAt-start<1000,'The card result shows in under one second.');
  };
  shown='fresh';holdIndex=true;
  await click(1,()=>marker(1)==='fresh');
  check(at('initial'),'The new body shows before the index arrives.');
  const draft=form(1),words=draft.elements.feedback;
  words.value='Keep these words.';words.dispatchEvent(new Event('input',{bubbles:true}));
  await until(()=>releaseIndex,'the guarded index request');
  const laterCases={
   initial:{zone:'America/New_York',firstTime:'10:15',disabled:false},
   fresh:{zone:'UTC',firstTime:'15:15',disabled:true},
  };
  const openLater=name=>{
   const {zone,firstTime,disabled}=laterCases[name],now=Date.now;
   Date.now=()=>Date.parse('2026-11-30T15:00:00Z');
   try{
    draft.elements.later.value='2026-11-30T16:00';
    draft.querySelector('[data-later-toggle]').click();
    draft.querySelector('[data-later-choose]').click();
    check(content.dataset.zone===zone && draft.querySelector('[data-later-times]').firstChild.textContent===firstTime,
     'The retained Later picker offers times in '+zone+'.');
    const time=draft.querySelector('[data-later-time]');
    time.value='12:00';time.dispatchEvent(new Event('input',{bubbles:true}));
    check(draft.querySelector('[value="later"]').disabled===disabled,
     'Later checks whether noon is in the future in '+zone+'.');
   }finally{Date.now=now;}
  };
  openLater('initial');
  check(dateTimePickerOpen(draft),'The date picker opens while the index request waits.');
  holdIndex=false;releaseIndex('fresh');releaseIndex=null;
  await nextFrame(2);
  check(at('initial') && form(1)===draft && dateTimePickerOpen(draft),
   'The pending index leaves the open date picker in place.');
  closeDateTimePicker(draft.querySelector('[data-later-menu]'),false);
  words.focus();words.setSelectionRange(2,6);
  reload();
  await until(()=>at('fresh') && marker(1)==='fresh','the matching index');
  check(reads(1)===1 && recordIsOpen(row(1)),'A matching index reuses the first body and keeps the card open.');
  check(form(1)===draft,'The matching index keeps the same form.');
  const restored=form(1).elements.feedback;
  check(restored.value===words.value && document.activeElement===restored &&
   restored.selectionStart===2 && restored.selectionEnd===6,'The refresh keeps the draft, focus, and selection.');
  openLater('fresh');
  closeDateTimePicker(draft.querySelector('[data-later-menu]'),false);

  shown='third';holdBody='change-2';
  summary(2).querySelector('.list-toggle').click();
  await until(()=>releaseBody,'the pending card request');
  reload();
  await until(()=>at('third'),'the index that arrives first');
  holdBody='';releaseBody('third');releaseBody=null;
  await until(()=>marker(2)==='third','the original card response');
  check(reads(2)===1,'An index that arrives first keeps the pending body request.');

  shown='fourth';holdIndex=true;
  await click(3,()=>marker(3)==='fourth');
  await until(()=>releaseIndex,'the index request after the fourth body');
  check(at('third'),'A third version can arrive after the card already shows.');
  shown='fifth';holdIndex=false;releaseIndex('fifth');releaseIndex=null;
  await until(()=>at('fifth') && marker(3)==='fifth','the card from the later index');
  check(reads(3)===2,'The later index requests its body once.');

  shown='sixth';holdBody='change-4';
  summary(4).querySelector('.list-toggle').click();
  await until(()=>releaseBody,'the held reply from a different snapshot');
  reload();
  await until(()=>at('sixth'),'the newer index');
  let staleDisplayed=false;
  const bodyChanges=new MutationObserver(()=>{if(marker(4)==='fourth') staleDisplayed=true;});
  bodyChanges.observe(content,{childList:true,subtree:true});
  holdBody='';releaseBody('fourth');releaseBody=null;
  await until(()=>marker(4)==='sixth','the body that matches the newer index');
  bodyChanges.disconnect();
  check(!staleDisplayed,'The old body never displays beside the newer index.');
  check(reads(4)===2,'The refresh replaces the older reply with one request for the current body.');

  holdBody='change-1';
  summary(1).querySelector('.list-toggle').click();
  await until(()=>releaseBody,'the body for the previous click');
  await click(2,()=>marker(2)==='sixth');
  const finishPrevious=releaseBody;releaseBody=null;holdBody='';
  finishPrevious('fourth');await nextFrame(2);
  check(recordIsOpen(row(2)) && marker(2)==='sixth' && !recordIsOpen(row(1)),
   'The response for the previous click leaves the current card open.');

  shown='removed';holdIndex=true;
  const notice=document.querySelector('[data-missing-item]');
  await click(3,()=>!notice.hidden);
  check(at('sixth') && !document.querySelector('[data-record-inline-view]'),
   'The missing card closes before the index arrives.');
  await until(()=>releaseIndex,'the index after the missing response');
  holdIndex=false;releaseIndex('removed');
  await until(()=>at('removed'),'the index without the item');
  check(!row(3) && !notice.hidden && notice.textContent==='This review is no longer on the Review page.',
   'The page keeps the missing item notice after the refresh.');

  shown='gone';holdBody='change-4';
  summary(4).querySelector('.list-toggle').click();
  await until(()=>releaseBody,'the pending request for the removed card');
  reload();
  await until(()=>at('gone'),'the index that removes the loading card');
  check(!notice.hidden && !document.querySelector('[data-record-inline-view]'),
   'An index that removes the loading card closes it and shows the notice.');
  holdBody='';releaseBody('gone');await nextFrame(2);
  check(reads(4)===3 && !notice.hidden,'The late missing response leaves the notice in place.');

  await click(2,()=>marker(2)==='gone');
  shown='closed';reload();
  await until(()=>at('closed'),'the index that removes the loaded card');
  check(!notice.hidden && !document.querySelector('[data-record-inline-view]'),
   'An index that removes a loaded card closes it and shows the notice.');
"""
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(page, snapshots, steps)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_loads_the_new_body_while_another_send_is_held(self) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'undo_seconds=30\n')
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        first = replace(change, key='change-1', id='C1')
        second = replace(change, key='change-2', id='C2')
        page, initial = self.browser_snapshot([first, second])
        _, fresh = self.browser_snapshot([replace(first, title='The updated Change'), second])
        page = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        steps = UNDO_ACTION_SCRIPT + r"""
  const undo=fixtureUndo();
  const fixtureFetch=window.fetch,content=document.querySelector('[data-review]');
  let indexReads=0;
  window.fetch=(url,options)=>{
   const query=new URL(url,location.href).searchParams;
   if(query.has('index')) indexReads++;
   return fixtureFetch(url,options);
  };
  summary(2).querySelector('.list-toggle').click();
  const form=await readyReviewCard(row(2));
  form.querySelector('[value="validate"]').click();
  const toast=()=>window.top.document.querySelector('[data-send-undo]');
  await until(()=>toast()?.querySelector('button'),'the held send');
  const held=toast();
  shown='fresh';
  summary(1).querySelector('.list-toggle').click();
  await readyReviewCard(row(1));await nextFrame(2);
  check(content.dataset.version===snapshots.initial.version && indexReads===0,
   'The held send blocks the index refresh.');
  check(toast()===held && undo.posts.length===1,'The new body leaves the other send held.');
  await undo.undo();
  await until(()=>content.dataset.version===snapshots.fresh.version,'the refresh after Undo');
  check(recordIsOpen(row(1)) && undo.posts.length===1,'Undo keeps the other card open and sends no second action.');
"""
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
            page, {'initial': initial, 'fresh': fresh}, steps)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_loads_a_saved_result_during_a_body_version_difference(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        first = replace(change, key='change-1', id='C1', state=review_items.ReviewState.OPEN)
        page, initial = self.browser_snapshot([first])
        page = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', page, count=1)
        steps = r"""
  const fixtureFetch=window.fetch,reads=[],content=document.querySelector('[data-review]');
  const validating=VALIDATING,action=validating ? 'question' : 'feedback';
  let reply;
  window.fetch=(url,options={})=>{
   const query=new URL(url,location.href).searchParams;
   if(options.method==='POST')
    return new Promise(resolve=>{reply=()=>resolve(Response.json({answer:'saved',words_saved:true,version:snapshots.fresh.version,
     state:validating ? 'Validating' : 'Waiting',detail_revision:'saved',delivery_pending:false}));});
   if(query.has('saved')){
    reads.push(query.get('saved'));
    const body=snapshots.fresh.bodies['change-1'].replace(studioDetailEnd,
     '<p data-saved-fixture>The saved result.</p>'+studioDetailEnd);
    return Promise.resolve(new Response(body,{headers:{'X-Review-Version':snapshots.fresh.version}}));
   }
   if(!query.has('body') && query.has('version')) return new Promise(()=>{});
   return fixtureFetch(url,options);
  };
  shown='fresh';
  summary(1).querySelector('.list-toggle').click();
  const form=await readyReviewCard(row(1));
  form.elements.feedback.value='The submitted draft.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  await until(()=>!document.querySelector('[data-record-motion]'),'the opening animation');
  const button=form.querySelector('[value="'+action+'"]');
  if(validating)
   check(content.dataset.version===snapshots.initial.version && row(1).dataset.state==='Validating' &&
    summary(1).querySelector('.list-state').textContent==='Validating' && !button.disabled,
    'The new body enables Ask with the Validating state before the index arrives.');
  form.requestSubmit(button);
  await until(()=>reply,'the submitted action');
  check(!row(1),'The card leaves before the save reply.');
  reply();
  await until(()=>recordDetails(row(1))?.querySelector('[data-saved-fixture]'),'the saved detail');
  check(reads.join()==='1' && content.dataset.version===snapshots.initial.version && recordIsOpen(row(1)),
   'The saved result uses its own body request while the index still has the earlier version.');
"""
        for state in (review_items.ReviewState.OPEN, review_items.ReviewState.VALIDATING):
            with self.subTest(state=state):
                validating = state == review_items.ReviewState.VALIDATING
                _, fresh = self.browser_snapshot([replace(first, title='The updated Change', state=state,
                    actions=('question',) if validating else first.actions)])
                self.assertEqual(self.firefox_probe_results(snapshot_probe_page(
                    page, {'initial': initial, 'fresh': fresh},
                    steps.replace('VALIDATING', json.dumps(validating)))), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_refresh_keeps_the_open_row_at_the_same_pixel(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        assert isinstance(change.source, review_items.ChangeSource)
        source = change.source

        def record(number: int, title: str, proof: str = 'The short proof.',
                   level: str = urgency.NORMAL) -> review_items.ReviewItem:
            return replace(change, key=f'change-{number}', id=f'C{number}', title=title, source_unit=change.owner,
                           state=review_items.ReviewState.OPEN, urgency=urgency.Urgency(level),
                           source=replace(source, row={**source.row, 'What you see': proof}))

        # The row above loses its urgency line; the open row takes a new title and a longer proof.
        initial_records = [record(number, f'Review change {number}') for number in range(1, 31)]
        initial_records[13] = record(14, 'The row above blocks work', level=urgency.BLOCKS)
        fresh_records = [*initial_records]
        fresh_records[13] = record(14, 'Short title')
        fresh_records[14] = record(15, 'The refreshed open title',
                                   'The refreshed proof. ' + 'The producer reports another completed check. ' * 20)

        (page, initial), (_, fresh) = self.browser_snapshot(initial_records), self.browser_snapshot(fresh_records)
        self.assertNotEqual(initial['version'], fresh['version'])
        steps = r"""
  frameElement.style.width='1100px';frameElement.style.height='700px';
  await nextFrame(2);
  row(15).querySelector('.list-toggle').click();
  const form=await readyReviewCard(row(15));
  const words=form.elements.feedback;
  words.value='Keep these words.';words.dispatchEvent(new Event('input',{bubbles:true}));
  words.focus({preventScroll:true});words.setSelectionRange(2,5);
  const currentTop=()=>summary(15).getBoundingClientRect().top;
  const nextWindowRedraw=()=>new Promise(resolve=>{
   const observer=new MutationObserver(()=>{observer.disconnect();resolve();});
   observer.observe(document.querySelector('[data-window-before]'),{childList:true});
  });
  const windowRedrawn=nextWindowRedraw();
  scrollBy({top:currentTop()-180,behavior:'instant'});
  await windowRedrawn;
  const top=currentTop(),scrolled=scrollY,heightAbove=summary(14).getBoundingClientRect().height;
  const heightOpen=row(15).getBoundingClientRect().height;
  check(scrolled>0 && summary(14).getBoundingClientRect().top<top && top>0 && top<innerHeight,
   'The open row is below the top and below the changed row.');
  // Delay the version response until the next virtual table redraw.
  const redrawBeforeVersion=nextWindowRedraw(),snapshotFetch=window.fetch;
  window.fetch=async(url,options)=>{
   if(new URL(url,location.href).searchParams.get('version')==='1'){
    window.fetch=snapshotFetch;
    await redrawBeforeVersion;
   }
   return snapshotFetch(url,options);
  };
  refresh();
  await until(()=>recordDetails(row(15))?.textContent.includes('The refreshed proof.'),'the refreshed open row');
  await nextFrame(2);
  check(summary(14).getBoundingClientRect().top<top,'The changed row stays above the open row.');
  // Firefox lays out in 1/60 px units, so a match is closer than 0.1 px.
  const checkTop=label=>check(recordIsOpen(row(15)) && Math.abs(currentTop()-top)<0.1,
   label+' Expected '+top+' px. Found '+currentTop()+' px.');
  checkTop('The open row keeps its position after the refresh.');
  for(let count=0;count<5;count++) await nextFrame(2);
  checkTop('The open row keeps its position after the window redraws.');
  check(summary(14).getBoundingClientRect().height<heightAbove && summary(14).textContent.includes('Short title'),
   'The row above shows its new title and is shorter. Before '+heightAbove+' px. After '+
   summary(14).getBoundingClientRect().height+' px.');
  check(row(15).getBoundingClientRect().height>heightOpen && summary(15).textContent.includes('The refreshed open title'),
   'The open row shows its new title and new proof and is taller.');
  const field=recordDetails(row(15)).querySelector('[data-review-form]')?.elements.feedback;
  check(field?.value==='Keep these words.' && document.activeElement===field &&
   field.selectionStart===2 && field.selectionEnd===5,'The draft, its focus and its selection stay.');
"""
        page_bytes = snapshot_probe_page(page, {'initial': initial, 'fresh': fresh}, steps)
        self.assertEqual(self.firefox_probe_results(page_bytes), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_review_log_scrolls_in_its_own_area(self) -> None:
        self.use_legacy_change_index()
        _ = write_config_fixture(self.fixture.temporary / 'config/review_links.conf', 'list_log_max_height_rem=9\n')
        page, initial = self.browser_snapshot(self.long_log_records())
        self.assertIn('style="--list-log-max-height:9rem"', page)
        steps = r"""
  frameElement.style.width='1440px';frameElement.style.height='900px';
  await nextFrame(2);
  row(2).querySelector('.list-toggle').click();
  await readyReviewCard(row(2));
  const rem=parseFloat(getComputedStyle(document.documentElement).fontSize);
  for(const width of [1440,600]){
   frameElement.style.width=width+'px';
   await nextFrame(2);
   const panel=recordDetails(row(2)).querySelector('.list-panel'),left=panel.firstElementChild.getBoundingClientRect();
   const log=panel.querySelector('.list-log-scroll'),box=log.getBoundingClientRect();
   check(getComputedStyle(log).overflowY==='auto' && log.scrollHeight>log.clientHeight,
    width+' px: The log scrolls in its own area.');
   if(width>960) check(box.left>=left.right && box.bottom<=left.bottom+1,
    width+' px: The log sits beside the details and ends with them. Log bottom '+box.bottom+' px. Details bottom '+
    left.bottom+' px.');
   else check(Math.abs(log.clientHeight-9*rem)<1,
    width+' px: The log is 9rem tall from the config. Found '+log.clientHeight+' px.');
  }
"""
        self.assertEqual(self.firefox_probe_results(snapshot_probe_page(page, {'initial': initial}, steps)), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_review_refresh_keeps_the_open_log_position(self) -> None:
        self.use_legacy_change_index()
        (page, initial), (_, fresh) = (self.browser_snapshot(self.long_log_records()),
                                       self.browser_snapshot(self.long_log_records(extra=1)))
        self.assertNotEqual(initial['version'], fresh['version'])
        for width in (1440, 600):
            with self.subTest(width=width):
                steps = r"""
  frameElement.style.width='WIDTHpx';frameElement.style.height='800px';
  await nextFrame(2);
  row(2).querySelector('.list-toggle').click();
  await readyReviewCard(row(2));
  const openLog=()=>recordDetails(row(2))?.querySelector('.list-log-scroll');
  const log=openLog(),entries=log.querySelectorAll('[data-log-index]').length;
  log.scrollTop=Math.round(log.scrollHeight/2);
  await nextFrame(2);
  const logTop=log.getBoundingClientRect().top;
  const first=[...log.querySelectorAll('[data-log-index]')].find(entry=>entry.getBoundingClientRect().bottom>logTop);
  const index=first.dataset.logIndex,offset=first.getBoundingClientRect().top-logTop;
  check(log.scrollTop>0,'The log scrolls before the refresh.');
  refresh();
  await until(()=>openLog()?.querySelectorAll('[data-log-index]').length>entries,'the new log entry');
  await nextFrame(2);
  const freshLog=openLog(),entry=freshLog.querySelector('[data-log-index="'+index+'"]');
  const found=entry.getBoundingClientRect().top-freshLog.getBoundingClientRect().top;
  check(freshLog.scrollTop>0 && Math.abs(found-offset)<1,
   'The log keeps its first visible entry at the same place. Expected '+offset+' px, found '+found+' px.');
""".replace('WIDTH', str(width))
                markup = snapshot_probe_page(page, {'initial': initial, 'fresh': fresh}, steps)
                self.assertEqual(self.firefox_probe_results(markup), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_review_save_keeps_the_open_log_position(self) -> None:
        self.assert_saved_detail_keeps_the_open_log_position("detail_html:snapshots.fresh.bodies['change-2']")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_review_detail_load_keeps_the_open_log_position(self) -> None:
        # The save response has no detail, so the page loads the saved detail.
        self.assert_saved_detail_keeps_the_open_log_position("detail_revision:'saved'")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_probe_posts_a_timeout_when_frames_stop(self) -> None:
        page = '<!doctype html><html><head></head><body></body></html>'
        steps = r"""
  window.requestAnimationFrame=()=>0;
  const cardReady=waitForReview(()=>false);
  async function waitForTimeout(){
   try{
    await until(()=>false,'a frame that never arrives');
   }finally{
    check(!await cardReady,'The card wait must time out.');
   }
  }
  const watchdog=new Promise((_,reject)=>setTimeout(
   ()=>reject(new Error('The probe deadline did not fire.')),15000));
  await Promise.race([waitForTimeout(),watchdog]);
"""
        markup = snapshot_probe_page(page, {}, steps)
        self.assertEqual(self.firefox_probe_results(markup), [['Error: Timed out waiting for a frame that never arrives.']])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_saved_change_feedback_shows_its_state_and_keeps_its_detail(self) -> None:
        # 120 rows let the window drop the rows near the top while row 15 stays open.
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'change-{number}', id=f'C{number}', title=f'Review change {number}',
                           state=review_items.ReviewState.OPEN) for number in range(1, 121)]
        # The feedback hands the change back, so the next server index shows it Waiting.
        waiting = [replace(record, state=review_items.ReviewState.WAITING) if record.key == 'change-15' else record
                   for record in records]
        (page, initial), (_, fresh) = self.browser_snapshot(records), self.browser_snapshot(waiting)
        steps = r"""
  frameElement.style.width='1100px';frameElement.style.height='700px';
  await nextFrame(2);
  const pageFetch=window.fetch;
  window.fetch=async(url,options={})=>{
   if(options.method!=='POST') return pageFetch(url,options);
   const saved=document.createElement('template');saved.innerHTML=snapshots.initial.bodies['change-15'];
   saved.content.querySelector('form').remove();
   saved.content.querySelector('[data-review-body]').insertAdjacentHTML('afterbegin','<p>The saved words.</p>');
   return Response.json({answer:'saved',words_saved:true,version:snapshots.fresh.version,delivery_pending:false,state:'Waiting',
    detail_html:saved.innerHTML});
  };
  row(15).querySelector('.list-toggle').click();
  const form=await readyReviewCard(row(15));
  form.elements.feedback.value='Check the header.';
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.requestSubmit(form.querySelector('[value="feedback"]'));
  const loaded=()=>Boolean(recordDetails(row(15))?.querySelector('[data-review-body]')) &&
   !recordDetails(row(15)).querySelector('[data-record-loading]:not([hidden])');
  const shows=()=>loaded() && recordDetails(row(15)).textContent.includes('The saved words.');
  await until(shows,'the saved detail');
  check(recordIsOpen(row(15)),'The row stays open through the save.');
  const content=document.querySelector('[data-review]');
  // A refresh waits for the save to end, so ask again until the new snapshot shows.
  await until(()=>{refresh();return content.dataset.version===snapshots.fresh.version;},'the refresh');
  await nextFrame(2);
  const state=()=>summary(15)?.querySelector('.list-state')?.textContent;
  check(recordIsOpen(row(15)) && loaded(),'The open row shows its detail after the refresh.');
  check(state()==='Waiting','The open row shows its saved state after the refresh. Found '+state()+'.');
  // Scroll to the page end farther from the open row; the saved row can sort to either end.
  const pageEnd=document.documentElement.scrollHeight;
  const far=row(15).getBoundingClientRect().top+scrollY>pageEnd/2 ? 0 : pageEnd;
  const mountedKeys=()=>[...document.querySelectorAll('[data-list-item]')].map(item=>item.dataset.key);
  const near=mountedKeys();
  scrollTo({top:far,behavior:'instant'});
  for(let count=0;count<3;count++) await nextFrame(2);
  // The window drops the rows near the open row, but the open row stays mounted, so its detail never reloads.
  const box=row(15)?.getBoundingClientRect();
  check(near.some(key=>!mountedKeys().includes(key)),'The window drops the rows near the open row when the page scrolls away.');
  check(box && (box.bottom<0 || box.top>innerHeight) && recordIsOpen(row(15)) && loaded(),
   'The open row stays mounted with its detail outside the viewport.');
  scrollTo({top:pageEnd-far,behavior:'instant'});
  for(let count=0;count<3;count++) await nextFrame(2);
  row(15).scrollIntoView({block:'center',behavior:'instant'});
  for(let count=0;count<3;count++) await nextFrame(2);
  check(recordIsOpen(row(15)) && loaded(),'The open row shows its detail after the page scrolls away and back.');
  check(state()==='Waiting','The open row keeps its saved state after the page scrolls away and back. Found '+state()+'.');
"""
        markup = snapshot_probe_page(page, {'initial': initial, 'fresh': fresh}, steps)
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_own_save_keeps_a_row_opened_by_an_item_link(self) -> None:
        self.assert_own_save_keeps_the_open_row("location.hash=new URLSearchParams({item:'change-15'});")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_own_save_keeps_a_row_opened_by_a_click(self) -> None:
        self.assert_own_save_keeps_the_open_row("row(15).querySelector('.list-toggle').click();")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_relink_after_closing_an_own_save_row_hides_the_handed_change(self) -> None:
        self.assert_relink_after_own_save_hides_the_row("row(15).querySelector('.list-toggle').click();")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_relink_after_following_another_item_hides_the_handed_change(self) -> None:
        self.assert_relink_after_own_save_hides_the_row("await follow('change-3');")

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_own_save_row_stays_open_through_a_stale_snapshot(self) -> None:
        steps = r"""
  finishSave();await saved;
  for(let count=0;count<10;count++) await nextFrame(2);
  check(open15(),'The own save keeps the linked row open.');
  const top=row(15).getBoundingClientRect().top;
  const content=document.querySelector('[data-review]');
  const shownMessage=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  const stays=label=>{
   check(open15(),'After '+label+', the own row is still open.');
   check(!row(15) || Math.abs(row(15).getBoundingClientRect().top-top)<1,'After '+label+', the own row stays at the same pixel.');
  };
  shown='stale';shownMessage();
  await until(()=>content.dataset.version===snapshots.stale.version,'the stale refresh');
  for(let count=0;count<10;count++) await nextFrame(2);
  stays('a snapshot that still shows the old change');
  shownMessage();
  for(let count=0;count<30;count++) await nextFrame(2);
  stays('a second refresh of the same snapshot');
  // The All chip keeps the Waiting row listed; a chip that hides the row closes it by the filter rule.
  document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
  for(let count=0;count<10;count++) await nextFrame(2);
  stays('a chip click');
"""
        markup = self.handed_change_page(stale=True).decode().replace('AFTER_SUBMIT', steps).encode()
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_own_save_row_stays_open_after_a_link_to_the_same_item(self) -> None:
        steps = r"""
  finishSave();await saved;
  for(let count=0;count<10;count++) await nextFrame(2);
  check(open15(),'The own save keeps the linked row open.');
  const top=row(15).getBoundingClientRect().top;
  const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=new URLSearchParams({item:'change-15',show:'all'});
  await changed;
  for(let count=0;count<10;count++) await nextFrame(2);
  check(open15(),'After a link to the same open item, the own row is still open.');
  check(!row(15) || Math.abs(row(15).getBoundingClientRect().top-top)<1,'After the same-item link, the own row stays at the same pixel.');
"""
        markup = self.handed_change_page().decode().replace('AFTER_SUBMIT', steps).encode()
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_browser_deferred_link_after_change_feedback_waits_for_the_snapshot(self) -> None:
        steps = r"""
  await follow('change-3');
  await follow('change-15');
  finishSave();await saved;
  for(let count=0;count<10;count++) await nextFrame(2);
  check(!row(15),'The deferred link keeps the handed change hidden until the next snapshot.');
  const content=document.querySelector('[data-review]');
  await until(()=>{refresh();return content.dataset.version===snapshots.fresh.version;},'the refresh');
  await until(()=>Boolean(row(15)),'the handed change after the snapshot');
  check(row(15).dataset.state==='Waiting','The snapshot shows the handed change as Waiting.');
"""
        markup = self.handed_change_page().decode().replace('AFTER_SUBMIT', steps).encode()
        self.assertEqual(self.firefox_probe_results(markup), [[]])

    @unittest.skipUnless(shutil.which('firefox'), 'Firefox is required for browser checks')
    def test_tab_reaches_adjacent_rows_after_a_distant_scroll(self) -> None:
        self.use_legacy_change_index()
        change = next(item for item in review_items.read(self.root) if item.type == review_items.ReviewType.CHANGE)
        records = [replace(change, key=f'page-owner/C{number}', id=f'page-owner/C{number}')
                   for number in range(1, 401)]
        with patch_snapshot_records(records):
            page = self.fixture.temporary / 'tab-review.html'
            _ = page.write_bytes(review_page.build_snapshot(self.root).render())
        browser = shared_firefox()
        with browser.page(page.as_uri(), 1600, 1100):
            command = browser.send
            browser.wait_for_load(page.as_uri())
            cross_window = command('WebDriver:ExecuteAsyncScript', args=[], script=r"""
const done=arguments[0];
const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
void (async()=>{
 scrollTo(0,17000);
 await frame();
 const toggle=document.querySelectorAll('[data-list-item] .list-toggle')[10];
 toggle.focus({preventScroll:true});
 scrollTo(0,0);
 await frame();
 const focusedAbove=document.activeElement===toggle;
 scrollTo(0,document.documentElement.scrollHeight);
 await frame();
 done([focusedAbove,document.activeElement===toggle]);
})();
""")
            self.assertEqual(cross_window, {'value': [True, True]},
                             'F087: focus stays on the same control across both scrollbar jumps.')
            for initial, expected, modifier in ((1, 3, ''), (4, 2, '\ue008')):
                with self.subTest(initial=initial, expected=expected):
                    _ = command('WebDriver:ExecuteAsyncScript', args=[initial], script=r"""
const [number, done] = arguments;
const row = id => document.querySelector('[data-key="page-owner/C'+id+'"]');
scrollTo(0,0);
function focusRow(){
 if(!row(number)){requestAnimationFrame(focusRow);return;}
 row(number).querySelector('.list-toggle').focus();
 scrollTo(0,document.documentElement.scrollHeight);
 requestAnimationFrame(waitForBottom);
}
function waitForBottom(){
 if(row(400)){
  window.resumeReviewFrames=window.requestAnimationFrame;
  window.requestAnimationFrame=()=>0;
  done();
 }
 else requestAnimationFrame(waitForBottom);
}
requestAnimationFrame(focusRow);
""")
                    keys = ([('keyDown', modifier)] if modifier else []) + [
                        ('keyDown', '\ue004'), ('keyUp', '\ue004')]*2 + ([('keyUp', modifier)] if modifier else [])
                    try:
                        _ = command('WebDriver:PerformActions', actions=[{'type':'key', 'id':'keyboard',
                            'actions':[{'type':kind, 'value':key} for kind,key in keys]}])
                    finally:
                        _ = command('WebDriver:ExecuteScript', args=[], script=
                                    'window.requestAnimationFrame=window.resumeReviewFrames;')
                    focused = command('WebDriver:ExecuteScript', args=[], script=
                        'return document.activeElement.closest("[data-list-item]")?.dataset.key;')
                    self.assertEqual(focused, {'value': f'page-owner/C{expected}'},
                                     'F088: two Tab presses before the next frame reach two adjacent rows.')

    def test_invalid_new_window_reply_discards_the_firefox_session(self) -> None:
        @contextmanager
        def start_firefox() -> Generator[Callable[..., object]]:
            try:
                yield send
            finally:
                stopped.append(True)

        def send(name: str, **_parameters: object) -> object:
            calls.append(name)
            if name == 'WebDriver:GetWindowHandle':
                return {'value': 'original'}
            return {}

        calls: list[str] = []
        stopped: list[bool] = []
        with patch.object(type(self), 'browser_session', None), patch.object(type(self), 'start_firefox', start_firefox):
            with self.assertRaisesRegex(AssertionError, 'invalid window handle'):
                with self.firefox_commands('about:blank'):
                    self.fail('An invalid tab must not open.')
            self.assertEqual(stopped, [True])
            self.assertIsNone(self.browser_session)
            self.assertEqual(calls, ['WebDriver:GetWindowHandle', 'WebDriver:NewWindow'])

    def test_reader_projects_states_without_copying_the_records(self) -> None:
        key = self.question()
        path = self.question_path(key)
        before = path.read_bytes()
        ready = self.investigation()
        waiting = self.investigation(False)
        items = review_items.read(self.root)
        self.assertEqual({item.type for item in items},{review_items.ReviewType.QUESTION,review_items.ReviewType.CHANGE,review_items.ReviewType.INVESTIGATION})
        question = next(item for item in items if item.key == key)
        self.assertEqual(question.id, f'page-owner/{path.stem}')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(question.state,review_items.ReviewState.OPEN)
        states = {item.key:item.state for item in items}
        self.assertEqual(states[f'investigation/{ready.owner}/{ready.id}'],review_items.ReviewState.OPEN)
        self.assertEqual(states[f'investigation/{waiting.owner}/{waiting.id}'],review_items.ReviewState.WAITING)
        _ = investigation.mark_read(ready.owner,ready.id)
        self.assertEqual(next(item.state for item in review_items.read(self.root) if item.key.endswith('/'+ready.id)),review_items.ReviewState.DONE)

    def test_an_owner_without_a_staff_row_shows_a_name_and_never_the_id(self) -> None:
        missing = staff.StaffId(str(uuid5(NAMESPACE_URL, "review-owner-without-row")))
        filed = investigation.write_record(missing, "Review save failed", "Review save failed",
                                   waiting_why="morty answers this", kind=investigation.InvestigationKind.BUG)
        item = next(item for item in review_items.read(self.root) if item.key == f"investigation/{missing}/{filed.id}")
        self.assertEqual(review_page.owner_name(item, staff.snapshot()), review_items.OWNER_UNAVAILABLE)
        self.assertEqual(item.id, f"{staff.NAME_UNAVAILABLE}/{filed.id}")
        self.assertIn(review_items.OWNER_UNAVAILABLE, review_page.render(self.root).decode())

    def test_reader_retains_questions_without_an_owner(self) -> None:
        key = self.question()
        members = staff.snapshot()
        question_owner = next(row.id for row in members.rows if row.name == 'page-owner')
        without_owner = staff.StaffSnapshot(tuple(row for row in members.rows if row.id != question_owner))
        with patch.object(staff, 'snapshot', return_value=without_owner):
            orphan = next((item for item in review_items.read(self.root) if item.key == key), None)
            self.assertIsNotNone(orphan, 'F015: retain a question without an owner or production document')
            assert orphan is not None
            self.assertTrue(orphan.for_you(review_items.moment('2026-11-17T12:00')))
            self.assertEqual(orphan.actions, ())
            self.assertIn('Owner unavailable', review_page.render(self.root).decode())
            self.assertTrue(any(item.startswith(key+'/') for item in review_page.waiting_items(console.NewsRequest(self.root))))
            until = datetime.now(user_zone()).replace(second=0, microsecond=0)+timedelta(days=1)
            body = self.body(key, 'later', 'Read the ownerless question tomorrow.')+'&'+urlencode({'later':until.isoformat()})
            _, result = review_page.submit(self.root, body, self.status)
            self.assertIn('later until', result)
            saved = next(item for item in review_items.read(self.root) if item.key == key)
            self.assertEqual(saved.state, orphan.state)
            self.assertFalse(saved.for_you(datetime.now(user_zone())))
            self.assertTrue(saved.for_you(until+timedelta(seconds=1)))
            self.assertEqual(review_later.times()[key], until)
            self.assertEqual([(entry.who, entry.words) for entry in saved.log if entry.words.startswith('Later until ')],
                             [('nate', 'Later until '+until.isoformat()+': Read the ownerless question tomorrow.')],
                             'F024: Later keeps the action and words on an ownerless question')

    def test_question_ids_remain_after_closure_and_later_registration(self) -> None:
        key = self.question('First question?')
        first, = update_registration.selected_question_records([self.question_path(key)], (), None)
        update_registration.write_question_record(first, assign_id=True)
        original = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertEqual(original.id, 'page-owner/Q1', 'F013: show the native ID on the first read')
        self.assertIsInstance(original.source,review_items.QuestionSource)
        assert isinstance(original.source,review_items.QuestionSource)
        record = original.source.record
        update_registration.write_question_record(replace(record,status='closed'))
        second = self.question('Second question?')
        registered, = update_registration.selected_question_records([self.question_path(second)], (), None)
        update_registration.write_question_record(registered, assign_id=True)
        items = review_items.read(self.root)
        self.assertEqual(next(item.id for item in items if item.key == key),original.id)
        self.assertEqual(len({item.id for item in items if item.type == review_items.ReviewType.QUESTION}),2)

    def test_signed_answers_use_the_existing_delivery_path(self) -> None:
        key = self.question()
        delivery, answer = review_page.submit(self.root,self.body(key,'answer','Use the first layout.'),self.status)
        self.assertIsInstance(delivery,change_page.MessageDelivery)
        self.assertEqual(answer,'Use the first layout.')
        question = next(item for item in review_items.read(self.root) if item.key == key)
        self.assertIn('Use the first layout.',question.log[-1].words)
        self.deliver_review_message(delivery,self.status)
        self.assertTrue(any('Use the first layout.' in message for _,_,message in self.fixture.messages))
        self.assertEqual(next(item.state for item in review_items.read(self.root) if item.key == key),review_items.ReviewState.DONE)
        ready = self.investigation()
        key = f'investigation/{ready.owner}/{ready.id}'
        _,answer = review_page.submit(self.root,self.body(key,'read'),self.status)
        self.assertEqual(answer,'marked read')
        self.assertEqual(investigation.load(ready.owner,ready.id).state,investigation.InvestigationState.READ)


if __name__ == '__main__':
    _ = unittest.main()
