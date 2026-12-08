"""Test The List page with private records and a real browser."""
from __future__ import annotations
import base64
import hashlib
import html
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from pathlib import Path
from typing import BinaryIO, cast, override
from unittest.mock import Mock, ThreadingMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from xml.etree import ElementTree
from zoneinfo import ZoneInfo
from scripts.agents.remote import local_machine
from scripts.herdr.place import HerdrPlace
from scripts.lib import build_folders, conf, file_lock, scratch
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.process_supervisor import launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send_result
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production import (change_review, change_routing, delivery_state, investigation, list_exchange, record_store, repeat_rule,
                                session_pane, session_staff, showrunners, staff, the_list, unrouted_alert, update_registration, waiting_why)
from scripts.production.staff_test_support import legacy_producer_fixture
from scripts.production.change_review_test_support import registered_fixture_image
from scripts.production.update_registration import QuestionStaff
from scripts.review_links import list_question_delivery, question_answers
from scripts.review_links import (console, go_ledger, image_store, list_draft, list_page, org_chart, page_frame,
                                  picture_links, serve, settings_page, staff_names, studio_page)
from scripts.review_links import answer_sources, change_browser, change_page, images, new_item_dialog, page_question, page_version, question_record
from scripts.review_links import review_actions, review_events, review_items, review_link, review_page, review_submissions
from scripts.review_links.browser_test_support import Chrome, assert_status_states, firefox_probe_results
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.setting_controls_test_support import assert_shared_switches
from scripts.review_links.test_staff_names import without_role_colors
from scripts.review_links.list_page_test_support import (ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW,
                                                         STATE_CHIPS, LAYOUT_PROOF_FONT, without_scripts,
                                                         AWAIT_STUDIO_FORM, closes_idle_firefox,
                                                         load_tests as load_tests)
from scripts.statusline import counts_row, rebuild_row
from scripts.worktree import worktree_records, worktrees


def sequence_section(markup: str) -> ElementTree.Element:
    body = markup.split('<section class="item-sequence"', 1)[1].split('</section>', 1)[0]
    return ElementTree.fromstring(re.sub(r' (data-[a-z-]+|hidden)(?=[ >])', r' \1=""', f'<section{body}</section>'))


def sequence_numbers(section: ElementTree.Element) -> list[list[int]]:
    return [[int(box.attrib["data-sequence-number"]) for box in column.findall("ol/li")] for column in section.findall("ol/li")]


class ListPageTests(ListPageFixture):
    def refusal_question_fixture(self) -> tuple[update_registration.QuestionRecord, the_list.ListItem]:
        folder = record_store.default_question_folder(MORTY.id)
        record = update_registration.QuestionRecord(folder / f"question-{DWIGHT.id}-refusal-{uuid4().hex}.md",
            MORTY.id, DWIGHT.id, update_registration.OutstandingItem(
                since=NOW.strftime("%Y-%m-%dT%H:%M"), text="The unit needs approval.", asked_by=DWIGHT.id,
                question="May the unit continue?", permission_refusals=["fixture"]), "open")
        update_registration.write_question_record(record)
        answer_sources.file_saved_question(record, staff.snapshot(), required=True)
        route = the_list.exchange_reservation(update_registration.staff_question_source_key(record))
        assert isinstance(route, the_list.ExchangeDestination)
        self.assertEqual(route.destination.keeper, MORTY.id)
        return record, the_list.load(MORTY.id, f"L{route.destination.number}")

    def test_studio_still_closes_a_refusal_after_mark_read(self) -> None:
        record, item = self.refusal_question_fixture()
        status = change_page.DeliveryStatus(self.root / "reviews")
        _ = the_list.mark_read_edit(MORTY.id, item.id, source=the_list.PAGE_SOURCE,
            update=the_list.ReadCurrentUpdate.CURRENT, page_request=the_list.NoPageRequest.ABSENT,
            prepare_reply_read=lambda _: the_list.PreparedReplyRead(NOW, True, False, lambda: None))
        self.assertEqual(update_registration.read_question_record(record.path, record.owner).status, "open")
        fresh = the_list.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_question_to_nate(fresh))
        form, fields = self.cut_question_form(fresh, status)
        self.assertIn('value="remove">Close item</button>', form)
        _, saved = list_page.save_action(status.root, urlencode({**fields, "action": "remove", "words": "", "until": ""}),
                                         status, include_detail=True)
        assert saved is not None
        self.assertEqual(saved["item_state"], "Closed")
        self.assertEqual(update_registration.read_question_record(record.path, record.owner).status, "closed")

    def test_studio_can_end_a_refusal_when_its_source_is_missing_or_moved(self) -> None:
        for action, missing in product(("close", "turn into"), (True, False)):
            with self.subTest(action=action, missing=missing):
                record, item = self.refusal_question_fixture()
                if missing:
                    record.path.unlink()
                moved = the_list.ExchangeDestination(investigation.ListDestination(DWIGHT.id, item.number), True)
                with patch.object(the_list, "exchange_reservation", return_value=moved):
                    if action == "close":
                        with patch.object(the_list, "now", return_value=NOW):
                            saved = the_list.close(MORTY.id, item.id, "Stopped in Studio.", source=the_list.PAGE_SOURCE)
                        self.assertIs(saved.state, the_list.ItemState.CLOSED)
                        if not missing:
                            closed = update_registration.read_question_record(record.path, record.owner)
                            self.assertEqual(closed.status, "closed")
                            self.assertEqual(closed.item.get("closed_by"), the_list.PAGE_SOURCE)
                            self.assertEqual(closed.item.get("question"), record.item.get("question"))
                            expected = record.item.copy()
                            events = review_events.decode(expected.get("review_log", ""))
                            event = review_events.ReviewLog(NOW, "nate", "Closed in Studio.")
                            expected["review_log"] = review_events.encode(review_events.append(events, event))
                            expected["closed_by"] = the_list.PAGE_SOURCE
                            self.assertEqual(closed, replace(record, status="closed", item=expected))
                            with patch.object(answer_sources, "file_saved_question") as file:
                                update_registration.file_open_refusal_in_studio(closed, staff.snapshot())
                            file.assert_not_called()
                    else:
                        saved = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG,
                                                        source=the_list.PAGE_SOURCE)
                        self.assertIs(the_list.item_type(saved), the_list.ItemType.BUG)
                self.assertNotIn(the_list.ItemMark.NEEDS_ME, saved.marks)
                if not missing and action == "turn into":
                    self.assertEqual(update_registration.read_question_record(record.path, record.owner), record)

    def test_refusal_does_not_offer_or_accept_until_delivered(self) -> None:
        _, item = self.refusal_question_fixture()
        status = change_page.DeliveryStatus(self.root / "reviews")
        members = staff.snapshot()
        form = list_page.feedback_form(list_page.ListRecord(MORTY.id, item), list_page.form_secret(status.root),
                                       members=members, parking_label="", schedule=the_list.NoSchedule.UNSET,
                                       today=NOW, routing=the_list.ListQuestionRouting(members), unread_answers=frozenset())
        self.assertIn('data-later-preset="soon"', form)
        self.assertNotIn("Until delivered", form)
        _, fields = self.cut_question_form(item, status)
        with self.assertRaisesRegex(the_list.ListError, "Choose a time for this question"):
            _ = list_page.save_action(status.root, urlencode({**fields, "action": "park", "words": "",
                                                             "until": "delivered"}), status)
        self.assertEqual(the_list.load(MORTY.id, item.id), item)

    def test_refusal_close_and_conversion_report_an_unreadable_source(self) -> None:
        for corruption in ("invalid registration", "second copy"):
            with self.subTest(corruption=corruption):
                record, item = self.refusal_question_fixture()
                duplicate = record.path.parent / "archive" / record.path.name
                if corruption == "invalid registration":
                    text = re.sub(r"(?m)^registration: .*", "registration: ?", record.path.read_text())
                    _ = record.path.write_text(text, encoding="utf-8")
                else:
                    duplicate.parent.mkdir(exist_ok=True)
                    _ = shutil.copyfile(record.path, duplicate)
                with self.assertRaisesRegex(the_list.ListError, "Cannot read the source question"):
                    _ = the_list.close(MORTY.id, item.id, "Stopped in Studio.", source=the_list.PAGE_SOURCE)
                with self.assertRaisesRegex(the_list.ListError, "Cannot read the source question"):
                    _ = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG, source=the_list.PAGE_SOURCE)
                with self.assertRaisesRegex(the_list.ListError, "Cannot read the source question"):
                    _ = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG, source="fixture")
                self.assertEqual(the_list.load(MORTY.id, item.id), item)
                before = record.path.read_bytes()
                status = change_page.DeliveryStatus(self.root / "reviews")
                _, fields = self.cut_question_form(item, status)
                body = urlencode({**fields, "action": "remove", "words": "Stopped in Studio.", "until": ""})
                with (self.studio_review_server() as origin,
                      closing(HTTPConnection(urlsplit(origin).netloc, timeout=TEST_HANG_GUARD_SECS)) as connection):
                    headers = {"Origin": origin, "Accept": "application/json",
                               "Content-Type": "application/x-www-form-urlencoded"}
                    for _ in range(2):
                        connection.request("POST", studio_page.PAGE_PATH, body, headers)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200, response.read())
                saved = the_list.load(MORTY.id, item.id)
                self.assertIs(saved.state, the_list.ItemState.CLOSED)
                self.assertEqual(saved.closing_words, "Stopped in Studio.")
                self.assertNotIn(the_list.ItemMark.NEEDS_ME, saved.marks)
                self.assertEqual(record.path.read_bytes(), before)
                if corruption == "invalid registration":
                    record.path.unlink()
                else:
                    self.assertEqual(duplicate.read_bytes(), before)

    def test_studio_close_reports_the_refusal_save_error(self) -> None:
        record, item = self.refusal_question_fixture()
        status = change_page.DeliveryStatus(self.root / "reviews")
        fields = list_page.signed_form_fields(list_page.ListRecord(MORTY.id, item), list_page.form_secret(status.root))
        signed = {match[1]: html.unescape(match[2]) for match in
                  re.finditer(r'name="(keeper|id|request|token)" value="([^"]*)"', fields)}
        body = urlencode({**signed, "action": "remove", "words": "", "until": ""})
        reason = "The source question changed."
        with (self.studio_review_server() as origin, patch.object(update_registration, "save_studio_refusal_end",
                side_effect=update_registration.RegistrationFailure("withdraw", reason)),
                closing(HTTPConnection(urlsplit(origin).netloc, timeout=TEST_HANG_GUARD_SECS)) as connection):
            connection.request("POST", studio_page.PAGE_PATH, body, {
                "Origin": origin, "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"})
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            self.assertIn(reason.encode(), response.read())
        self.assertEqual(the_list.load(MORTY.id, item.id), item)
        self.assertEqual(update_registration.read_question_record(record.path, record.owner), record)

    def test_a_reply_after_a_studio_refusal_close_gets_the_new_answer_mark(self) -> None:
        for action in ("close", "turn into"):
            with self.subTest(action=action):
                record, item = self.refusal_question_fixture()
                if action == "close":
                    saved = the_list.close(MORTY.id, item.id, "Stopped in Studio.", source=the_list.PAGE_SOURCE)
                else:
                    _ = the_list.make_work_item(MORTY.id, item.id, the_list.WorkItemKind.BUG, source=the_list.PAGE_SOURCE)
                    saved = the_list.update(MORTY.id, item.id, {
                        "marks": frozenset({the_list.ItemMark.NEEDS_ME}),
                        "needs_me_sentence": "Check the new result."}, source=DWIGHT.name)
                key = update_registration.staff_question_source_key(record)
                self.assertEqual(update_registration.read_question_record(record.path, record.owner).item.get("closed_by"),
                                 the_list.PAGE_SOURCE)
                reply = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
                    list_exchange.Direction.ANSWER_TO_NATE, "Did the check finish?", NOW,
                    list_exchange.Nate.USER, DWIGHT.id, list_exchange.ExchangeAnswer(
                        "The check passed.", NOW + timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
                prompt, = the_list.load(MORTY.id, item.id).filed_exchanges
                self.assertIs(prompt.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
                with the_list.lock_exchange_source(key) as source:
                    _ = the_list.file_exchanges(source, (prompt, reply), item.title,
                        linked=investigation.ListDestination(MORTY.id, item.number), owner=record.owner,
                        members=staff.snapshot())
                refreshed = the_list.load(MORTY.id, item.id)
                self.assertIs(refreshed.state, saved.state)
                self.assertIn(the_list.ReturnedAnswerId(key, reply.exchange_id), the_list.unread_answer_ids(refreshed))
                if action == "close":
                    self.assertIsInstance(refreshed.unread_at, datetime)
                    with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                        read = the_list.mark_read(MORTY.id, item.id, source=the_list.PAGE_SOURCE)
                    self.assertFalse(the_list.unread_answer_ids(read))
                else:
                    self.assertIn(the_list.ItemMark.NEW_ANSWER, refreshed.marks)
                    self.assertIn(the_list.ItemMark.NEEDS_ME, refreshed.marks)

    def register_picture_links(self, *titles: str) -> tuple[str, ...]:
        from scripts.review_links.test_review_submissions import PNG

        shot = self.root / "picture.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root / "reviews")
        return tuple(f"{images.PAGE_PATH}#image={image_store.register_file(shot, directory, title)['id']}"
                     for title in titles)

    def render_sequence_detail(self, item: the_list.ListItem) -> str:
        root = self.root / "reviews"
        return list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                           status=change_page.DeliveryStatus(root), review_records={}).decode()

    def test_replacing_a_stopped_chrome_closes_it(self) -> None:
        process = self.enterContext(launch(["sh", "-c", "exit 7"]))
        self.assertEqual(process.wait(5), 7)
        close = Mock(side_effect=process.close)
        browser = Mock(spec=Chrome, process=process, closed=False, close=close)
        replacement = Mock(spec=Chrome)
        with (patch.object(type(self), "_chrome", browser),
              patch(f"{ListPageFixture.__module__}.Chrome", return_value=replacement)):
            self.assertIs(self.chrome(), replacement)

        close.assert_called_once_with()

    def test_studio_question_card_closes_after_its_list_handoff_is_removed(self) -> None:
        file_question = answer_sources.file_saved_question

        def file_question_with_reference(record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> None:
            assert 'parts' in record.item
            parts = record.item['parts']
            parts['context'] += ' Compare item 2262.'
            record.item['question'] = update_registration.question_text(parts)
            update_registration.write_question_record(record)
            file_question(record, members)

        with patch.object(answer_sources, 'file_saved_question', new=file_question_with_reference):
            item = self.studio_team_question()
        source, = item.filed_exchanges
        query = urlencode({'body': source.source_key, 'view': 'studio-inline', 'item': f'{MORTY.id}/{item.id}'})
        root = self.root / 'reviews'
        with patch.object(record_store, 'list_keeper', return_value=DWIGHT):
            target = the_list.add(DWIGHT.id, 'Original layout result', owner=DWIGHT.id, number=2262,
                                  source='test', changes={})
        studio_key = f'{MORTY.id}/{item.id}'
        row_revision = re.compile(rb'<tbody data-list-item[^>]* data-key="' + re.escape(studio_key.encode())
                                  + rb'"[^>]* data-list-card-version="([^"]+)"')
        versions: list[bytes] = []
        for title in ('Original layout result', 'Renamed layout result'):
            with self.subTest(filed_question_target=title):
                if title != target.title:
                    _ = the_list.update(DWIGHT.id, target.id, {'title': title}, source='test')
                snapshot = review_page.build_snapshot(root)
                body = snapshot.body(source.source_key, view=review_page.ReviewBodyView.STUDIO_INLINE,
                                     studio_item=studio_key)
                self.assertIn(f'title="{title}">2262</a>'.encode(), body)
                page = list_page.render(root, include_counts=False, review_records=snapshot.records)
                revision = row_revision.search(page)
                assert revision is not None
                versions.append(revision[1])
        self.assertEqual(len(set(versions)), 2)
        published = threading.Event()

        def report(line: str) -> None:
            if '(list handoffs:' in line:
                published.set()

        with (patch.object(serve, 'loaded_module_stamps', return_value={}),
              patch.object(serve, 'tailscale_ip', return_value='127.0.0.1'),
              patch.object(change_page, 'recover_pending'), patch.object(list_page, 'recover_pending'),
              started_review_server(('127.0.0.1', 0), root, initialize_review=True) as server):
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            worker.start()
            try:
                server.review_cache.synchronize()
                with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=TEST_HANG_GUARD_SECS)) as connection:
                    row = f'data-key="{MORTY.id}/{item.id}"'.encode()
                    connection.request('GET', studio_page.PAGE_PATH)
                    reply = connection.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertIn(row, reply.read())
                    connection.request('GET', review_page.PAGE_PATH + '?' + query)
                    reply = connection.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertIn(b'Which layout should the Review page use?', reply.read())
                    with patch.object(server.review_cache, 'report', report):
                        (the_list.folder(MORTY.id) / f'{item.id}.md').unlink()
                        self.assertTrue(published.wait(TEST_HANG_GUARD_SECS))
                        server.review_cache.synchronize()
                    connection.request('GET', studio_page.PAGE_PATH)
                    reply = connection.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertNotIn(row, reply.read())
                    connection.request('GET', review_page.PAGE_PATH + '?' + query)
                    reply = connection.getresponse()
                    self.assertEqual(reply.status, 404)
                    self.assertIn(b'This question is no longer open.', reply.read())
            finally:
                server.shutdown()
                worker.join(TEST_HANG_GUARD_SECS)

    def test_review_links_use_the_card_body_for_every_state(self) -> None:
        source = review_items.ProposalLedgerSource(self.root / "proposals.md")
        ready = review_items.ReviewItem("proposal/sdlc/P10", "sdlc/P10", review_items.ReviewType.PROPOSAL,
            OWNER.id, OWNER.id, "Check this proposal", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(NOW, NOW), (), (), source)
        for state in review_items.ReviewState:
            with self.subTest(state=state):
                review = replace(ready, state=state)
                link = ElementTree.fromstring(list_page.review_card(review.key, {review.key: review}))
                place = urlsplit(link.attrib["href"])
                self.assertEqual(place.path, "/console/studio/card")
                self.assertEqual(parse_qs(place.query), {"body": [review.key]})
                self.assertFalse(place.fragment)
                self.assertNotIn("target", link.attrib)
                self.assertEqual(link.attrib["aria-haspopup"], "dialog")
                self.assertIn("data-list-review-card", link.attrib)
        item = replace(self.add("Linked work"), reviews=("proposal/sdlc/P10", "change/sdlc/C1830"))
        for state in review_items.ReviewState:
            with self.subTest(summary=state):
                reviews = {key: replace(ready, key=key, state=state) for key in item.reviews}
                self.assertNotIn("<a ", list_page.review_summary(item, reviews, NOW))

    def test_review_summary_reports_a_missing_link_as_unavailable(self) -> None:
        item = replace(self.add("Linked work"), reviews=("sdlc/C1", "sdlc/C2"))
        done = review_items.ReviewItem("sdlc/C1", "sdlc/C1", review_items.ReviewType.CHANGE,
            OWNER.id, OWNER.id, "Completed work", review_items.ReviewState.DONE,
            review_items.ReviewTimes(NOW, NOW), (), (), review_items.ProposalLedgerSource(self.root / "review.md"))
        for reviews in ({}, {done.key: done}):
            with self.subTest(reviews=tuple(reviews)):
                summary = list_page.review_summary(item, reviews, NOW)
                self.assertIn(list_page.REVIEW_UNAVAILABLE, summary)
                self.assertNotIn("Reviews done", summary)

    def test_list_ids_use_the_shared_no_wrap_cell(self) -> None:
        _ = self.add("Readable item number")
        body = self.render_card_fixture(self.root / "reviews").decode()
        self.assertIn('<td class="record-id" data-label="#">', body)
        self.assertIn('.list-table .record-id{white-space:nowrap;overflow-wrap:normal;width:1%}', body)
        self.assertIn('.list-toggle{white-space:nowrap}', body)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_shows_eta_with_full_text_and_overdue_style(self) -> None:
        past = NOW - timedelta(hours=1)
        future = NOW + timedelta(hours=1)
        text = 'Wait for "QA" & <release approval> before the producer sets a time. ' * 3
        for number, eta in enumerate((
            the_list.EtaRange(NOW + timedelta(days=1), NOW + timedelta(days=2)),
            past, future, the_list.EtaDescription(text.strip()),
            the_list.EtaRange(past, future), the_list.EtaRange(past - timedelta(hours=1), past),
            the_list.EtaDescription("After build " + "0123456789abcdef" * 10),
            datetime(2026, 11, 20, 8, 30, tzinfo=UTC), future,
            datetime(2026, 12, 3, 8, 30, tzinfo=UTC),
            date(2026, 11, 20), NOW.date(), NOW.date() - timedelta(days=1), the_list.EtaStatus.NO_ETA_YET,
        ), start=1):
            item = self.add(f"ETA example {number}", number=number, next_check=future if number == 3 else past)
            _ = the_list.update(MORTY.id, item.id, {"eta": eta}, source="morty")
            if number == 8:
                _ = the_list.park(MORTY.id, item.id, datetime(2026, 11, 20, 14, tzinfo=UTC), source="nate")
            if number == 9:
                _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({the_list.ItemMark.PAUSED})}, source="morty")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r'''<script>
const failures=[];
const check=(condition,message)=>{if(!condition) failures.push(message);};
const row=number=>document.querySelector('[data-number="'+number+'"]');
const eta=number=>row(number).querySelector('.list-eta');
const etaLine=number=>eta(number).querySelector('.list-eta-text');
const range='2026-11-17 13:00 EST – 2026-11-18 13:00 EST';
const desktop=innerWidth>960;
const longNumber=desktop ? 4 : 7;
const long=eta(longNumber),line=etaLine(longNumber);
const style=getComputedStyle(line);
check(etaLine(3).textContent==='Nov 16 14:00 EST','The cell shows the date for today.');
check(etaLine(8).textContent==='Nov 20 03:30 EST','The cell shows the time in the user zone.');
const checkLine=number=>row(number).querySelector('[data-list-check]');
check(checkLine(3).textContent==='Check Nov 16 14:00 EST','The next check uses the ETA date form.');
check(checkLine(2).textContent==='Check overdue Nov 16 12:00 EST' && checkLine(2).getClientRects().length>0,
 'An unparked item shows the overdue check in the same date form.');
check(row(8).querySelector('[data-parked-note]').textContent==='Parked until Nov 20 09:00 EST',
 'The parked time uses the ETA date form.');
check(!checkLine(8),'A date park omits the overdue check.');
check(etaLine(9).textContent==='—','A Paused item shows a dash even with a dated ETA.');
const pausedPills=[...row(9).querySelectorAll('[data-label="State"] .list-state')].filter(pill=>pill.getClientRects().length);
check(pausedPills.map(pill=>pill.textContent).join(',')==='Paused','Paused is the only state pill.');
const noEta=etaLine(14),noEtaRange=document.createRange();
noEtaRange.selectNodeContents(noEta);
check(noEta.textContent==='No ETA yet' && noEta.scrollWidth<=noEta.clientWidth &&
 noEtaRange.getClientRects().length===1,'No ETA yet fits on one line.');
check(etaLine(10).textContent==='Dec 3 03:30 EST','The cell omits the leading zero from the day.');
check(etaLine(11).textContent==='Nov 20' && eta(11).title==='2026-11-20',
 'The cell shows the date without a time or zone.');
check(etaLine(1).textContent==='Nov 17 13:00 EST – Nov 18 13:00 EST',
 'An old range shows both ends in the short format.');
if(desktop){
 const timestamp=etaLine(8);
 check(getComputedStyle(timestamp).whiteSpace==='nowrap','The short desktop timestamp does not wrap.');
 check(style.whiteSpace==='nowrap' && style.textOverflow==='ellipsis' && style.overflowX==='hidden',
  'The long desktop ETA ends with an ellipsis.');
}else{
 const cell=long.closest('td');
 check(getComputedStyle(cell,'::before').content.includes('ETA'),'The phone row keeps the ETA label.');
 check(long.closest('tbody').querySelector('[data-detail]').hidden && document.activeElement!==long
  && line.textContent===long.title,
  'The phone row shows the full ETA before focus or expansion.');
}
check(eta(1).title===range && eta(8).title==='2026-11-20 03:30 EST'
 && eta(4).title.includes('"QA" & <release approval>'),
 'The hover text preserves the full dates and the original text.');
for(const target of [long,eta(8)]){
 const full=target.querySelector('.list-eta-full');
 check(!full.getClientRects().length,'The full text starts hidden.');
 target.focus();
 check(document.activeElement===target && full.getClientRects().length && full.textContent===target.title,
  'Keyboard focus shows the full ETA.');
 target.blur();
 check(!full.getClientRects().length,'The full text hides when focus leaves.');
}
const warning=getComputedStyle(document.querySelector('[data-label="State"] .warning')).color;
for(const number of [2,6,13]){
 check(eta(number).classList.contains('warning') && getComputedStyle(eta(number)).color===warning,
  'Past ETA '+number+' uses the Check overdue color.');
}
for(const number of [1,3,4,5,8,11,12]) check(!eta(number).classList.contains('warning'),
 'ETA '+number+' stays in the normal color.');
const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>'''
        for width in (1440, 500):
            with self.subTest(width=width):
                self.browser_actions(markup, LAYOUT_PROOF_FONT, probe, window_size=(width, 900))

    def test_closed_item_omits_the_overdue_check(self) -> None:
        item = self.add("Publish the closed change", number=124, next_check=NOW - timedelta(hours=1))
        _ = the_list.close(MORTY.id, item.id, "The change is live.", source="nate")
        rows = list_page.render_closed_rows(self.root / "reviews").decode()
        row = rows.split('data-number="124"', 1)[1].split("</tbody>", 1)[0]
        self.assertIn("Publish the closed change", row)
        self.assertNotIn("<small data-list-check>", row)
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["check_html"], "")

    def test_an_open_closed_item_says_who_closed_it_and_when(self) -> None:
        # List 1149: a Closed item has no Close buttons, so its open item says why in their place.
        for number, source, name in ((125, the_list.PAGE_SOURCE, "nate"), (126, "morty", "morty")):
            with self.subTest(source=source):
                item = self.add("Show who closed the item", number=number)
                closed = the_list.close(MORTY.id, item.id, "The change is live.", source=source)
                assert isinstance(closed.closed, datetime)
                local = closed.closed.astimezone(user_zone())
                detail = str(list_page.saved_action_state(MORTY.id, item.id, include_detail=True).get("detail_html", ""))
                note = detail.split("<p data-closed-note>", 1)[1].split("</p>", 1)[0]
                self.assertIn("This item is closed. ", note)
                self.assertIn(name, note)
                self.assertTrue(note.endswith(f" closed it on {local:%b} {local.day} at {local:%H:%M %Z}."), note)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_exact_window_retry_returns_the_first_item_and_closes(self) -> None:
        self.check_live_window_send(lose_reply=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_new_item_refreshes_without_opening_a_row(self) -> None:
        root = self.root / "reviews"
        _ = self.add("An existing List item")
        initial = page_frame.with_owner(self.render_card_fixture(root, include_counts=False), "list", MORTY,
                                        staff.StaffSnapshot((MORTY,)), new_item_dialog.render).decode()
        item = self.add("A new List item")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        setup = r"""<script>
const created=__KEY__,owner=__OWNER__,fresh=__FRESH__,requests=[];
let finishRowSave,reads=0;
window.setInterval=()=>0;
window.fetch=async (path,options={})=>{
 if(options.method==='POST' && path===document.querySelector('[data-list]').dataset.listPath)
  return new Promise(resolve=>{finishRowSave=resolve;});
 if(path===location.pathname){
  reads++;
  return new Response(fresh);
 }
 const request=new URL(path,location.href);
 requests.push([request.pathname+request.search,options.body && JSON.parse(options.body)]);
 if(request.search==='?page=list') return Response.json({token:'fixture',page_owner:owner,recipients:[{id:owner,name:'morty'}]});
 if(options.body && JSON.parse(options.body).page_capture) return Response.json({});
 return Response.json({id:'Q1',key:'fixture-review-key'});
};
</script>""".replace("__KEY__", json.dumps(list_page.ListRecord(MORTY.id, item).key)).replace(
            "__OWNER__", json.dumps(MORTY.id)).replace("__FRESH__", json.dumps(fresh).replace("<", r"\u003c"))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const until=(target,test)=>new Promise(resolve=>{
  const observer=new MutationObserver(()=>{if(test()){observer.disconnect();resolve();}});
  observer.observe(target,{subtree:true,childList:true,attributes:true});
  if(test()){observer.disconnect();resolve();}
 });
 const buttons=document.querySelectorAll('.page-heading-actions button'),button=buttons[0];
 check(buttons.length===1 && button.hasAttribute('data-owner-new'),'The owner button is the only title action.');
 const dialog=document.querySelector('#review-new-item');
 check(document.querySelectorAll('#review-new-item').length===1,'The List mounts one shared dialog.');
 const existing=document.querySelector('[data-list-item]');
 existing.querySelector('.list-toggle').click();
 const tell=recordDetails(existing).querySelector('button[value="tell"]'),form=tell.form;
 form.elements.words.value='Check the existing item.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 form.requestSubmit(tell);
 check(typeof finishRowSave==='function','A row save is in progress.');
 const search=document.querySelector('#list-search');
 search.value='existing';
 search.dispatchEvent(new Event('input',{bubbles:true}));
 button.click();
 check(dialog.open,'The button opens the dialog.');
 const recipient=()=>dialog.querySelector('[name="recipient_id"]:checked');
 await until(dialog,recipient);
 check(recipient().value===owner && recipient().labels[0].textContent==='morty','To selects the List page owner.');
 check(requests[0][0]==='/console/review/new-item?page=list','The dialog requests List recipients.');
 dialog.querySelector('[name="include_page"]').click();
 const words=dialog.querySelector('textarea');
 words.value='A new List item';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 const createdEvent=new Promise(resolve=>document.addEventListener('review-item-created',resolve,{once:true}));
 dialog.querySelector('[type="submit"]').click();
 await createdEvent;
 check(reads===0,'The List waits for the row save before it refreshes.');
 const reply=__ROW_REPLY__;
 finishRowSave(Response.json(reply.body,{status:reply.status}));
 const row=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(created)+'"]');
 await until(document.body,row);
 check(row().hidden && !recordIsOpen(row()),'Send preserves the search and keeps the new row closed.');
 check(!new URLSearchParams(location.hash.slice(1)).has('jump'),'Send adds no jump to the address.');
 check(reads===1,'The New item save refreshes the List once after the row save ends.');
 check(!dialog.open,'Send closes the dialog.');
 const saved=requests.find(([,body])=>body?.words);
 check(saved?.[0]==='/console/review/new-item' && saved[1].recipient_id===owner && saved[1].page==='list',
       'Send uses the shared endpoint and the selected List owner.');
 const searchField=document.querySelector('#list-search');
 await new Promise(done=>{
  searchField.addEventListener('filterchange',done,{once:true});
  searchField.value='';searchField.dispatchEvent(new Event('input',{bubbles:true}));
 });
 row().querySelector('.list-toggle').click();
 check(recordIsOpen(row()),'A click opens the row.');
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
})();
</script>"""
        for status, body in ((200, {"item_state": "Working"}), (409, {"reason": "The row save failed."})):
            with self.subTest(status=status):
                self.browser_actions(initial, setup, probe.replace("__ROW_REPLY__", json.dumps({
                    "status": status, "body": body})))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_uses_the_saved_item_target_once(self) -> None:
        root = self.root / "reviews"
        _ = self.add("An existing List item", number=1)
        before = self.render_card_fixture(root, include_counts=False).decode()
        item = self.add("A saved List item", number=2)
        after = self.render_card_fixture(root, include_counts=False).decode()
        key = list_page.ListRecord(MORTY.id, item).key
        steps = r"""
 const key=TARGET_KEY;
 const target=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(key)+'"]');
 const refresh=async markup=>{
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 };
 window.consoleNavigate('#'+new URLSearchParams({item:key}));
 check(!target() && history.state.recordTable.linkedItem===key,'Studio keeps the requested target until it arrives.');
 await refresh(AFTER_PAGE);
 check(target() && recordIsOpen(target()),'The first refresh opens the requested item.');
 check(history.state.recordTable.linkedItem==='','Studio clears the pending target after opening the item.');
 await refresh(BEFORE_PAGE);
 await refresh(AFTER_PAGE);
 check(target() && !recordIsOpen(target()),'A later refresh does not open the item without a click.');
""".replace("TARGET_KEY", json.dumps(key))
        for marker, markup in (("BEFORE_PAGE", before), ("AFTER_PAGE", after)):
            steps = steps.replace(marker, json.dumps(markup).replace("</", r"<\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=before)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_new_item_question_keeps_the_filters_and_the_scroll(self) -> None:
        # List item 237: a question sent from the New item dialog cleared the filters and jumped to the end.
        root = self.root / "reviews"
        for number in range(1, 25):
            item = self.add(f"Delivered item {number}", number=number)
            _ = the_list.park(MORTY.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
            _ = the_list.update(MORTY.id, item.id, {"state": the_list.ItemState.DELIVERED}, source="morty")
        for number in range(25, 31):
            _ = self.add(f"Working item {number}", number=number)
        markup = self.render_card_fixture(root, include_counts=False)
        self.assertRegex(markup.decode(), r'data-filter-value="delivered"[^>]*data-filter-count="24"')
        initial = page_frame.with_owner(markup, "list", MORTY, staff.StaffSnapshot((MORTY,)),
                                        new_item_dialog.render).decode()
        _ = self.add("A Working item after the send", number=31)
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        setup = r"""<script>
const owner=__OWNER__,fresh=__FRESH__;
let reads=0;
window.setInterval=()=>0;
window.fetch=async (path,options={})=>{
 if(path===location.pathname){
  if(options.method==='POST') return Response.json({});
  reads++;
  return new Response(fresh);
 }
 const request=new URL(path,location.href);
 if(request.search==='?page=list') return Response.json({token:'fixture',page_owner:owner,recipients:[{id:owner,name:'morty'}]});
 if(options.body && JSON.parse(options.body).page_capture) return Response.json({});
 return Response.json({id:'Q1',key:'fixture-review-key'});
};
</script>""".replace("__OWNER__", json.dumps(MORTY.id)).replace(
            "__FRESH__", json.dumps(fresh).replace("<", r"\u003c"))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const until=(target,test)=>new Promise(resolve=>{
  const observer=new MutationObserver(()=>{if(test()){observer.disconnect();resolve();}});
  observer.observe(target,{subtree:true,childList:true,attributes:true});
  if(test()){observer.disconnect();resolve();}
 });
 const frames=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const delivered=()=>document.querySelector('[data-filter-value="delivered"]');
 delivered().click();
 const row=()=>document.querySelector('[data-list-item][data-number="18"]');
 row().querySelector('.list-toggle').click();
 const summaryTop=()=>row().querySelector('.list-row').getBoundingClientRect().top;
 scrollBy({top:summaryTop()-150,behavior:'instant'});
 await frames();
 const hash=location.hash,top=summaryTop(),scroll=scrollY;
 const params=new URLSearchParams(hash.slice(1));
 check(delivered().getAttribute('aria-pressed')==='true' && params.get('show')==='delivered' &&
  params.get('item')===row().dataset.key && recordIsOpen(row()) && scroll>0,
  'Delivered is on and the page is scrolled to the open row. Found '+hash+' at '+scroll+' px.');
 const dialog=document.querySelector('#review-new-item');
 document.querySelector('.page-heading-actions [data-owner-new]').click();
 const recipient=()=>dialog.querySelector('[name="recipient_id"]:checked');
 await until(dialog,recipient);
 dialog.querySelector('[name="kind"][value="question"]').click();
 dialog.querySelector('[name="include_page"]').click();
 const words=dialog.querySelector('textarea');
 words.value='Why did the check fail?';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 dialog.querySelector('[type="submit"]').click();
 await until(dialog,()=>!dialog.open);
 await until(document.body,()=>document.querySelector('[data-list-item][data-number="31"]'));
 await frames();
 check(reads===1,'The question refreshes the List once. Found '+reads+' reads.');
 check(delivered().getAttribute('aria-pressed')==='true','The Delivered chip stays on.');
 check(location.hash===hash,'The address keeps its filters. Expected '+hash+'. Found '+location.hash+'.');
 check(scrollY===scroll,'The page keeps its scroll. Expected '+scroll+' px. Found '+scrollY+' px.');
 check(recordIsOpen(row()) && summaryTop()===top,
  'The open row keeps its top. Expected '+top+' px. Found '+summaryTop()+' px.');
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
})();
</script>"""
        self.browser_actions(initial, setup, probe, reduced_motion=True, window_size=(1280, 720))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_new_item_retry_refreshes_without_revealing_the_saved_row(self) -> None:
        root = self.root / "reviews"
        for number in range(1, 25):
            _ = self.add(f"List item {number}", number=number)
        initial = page_frame.with_owner(self.render_card_fixture(root, include_counts=False), "list", MORTY,
                                        staff.StaffSnapshot((MORTY,)), new_item_dialog.render).decode()
        item = self.add("The first Send")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        setup = r"""<script>
const savedKey=__KEY__,savedNumber=__NUMBER__,owner=__OWNER__,fresh=__FRESH__,sends=[],captures=[];
window.setInterval=()=>0;
window.fetch=async (path,options={})=>{
 if(path===location.pathname) return new Response(fresh);
 if(new URL(path,location.href).search==='?page=list')
  return Response.json({token:'fixture',page_owner:owner,recipients:[{id:owner,name:'morty'}]});
 const payload=JSON.parse(options.body);
 if(payload.page_capture){
  captures.push(payload.capture_key);
  return new Promise(()=>{});
 }
 sends.push(payload);
 if(sends.length<=2) return Response.json({reason:'The save could not be confirmed.'},{status:503});
 return Response.json({id:'Q1',key:'fixture-review-key',version:'fixture',list_number:savedNumber});
};
</script>""".replace("__KEY__", json.dumps(list_page.ListRecord(MORTY.id, item).key)).replace(
            "__NUMBER__", str(item.number)).replace("__OWNER__", json.dumps(MORTY.id)).replace(
            "__FRESH__", json.dumps(fresh).replace("<", r"\u003c"))
        probe = r"""<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const until=(target,test,description)=>new Promise((resolve,reject)=>{
  const done=()=>{
   if(!test()) return;
   clearTimeout(deadline);observer.disconnect();resolve();
  };
  const observer=new MutationObserver(done);
  const deadline=setTimeout(()=>{
   observer.disconnect();reject(new Error('Timed out waiting for '+description+'.'));
  },10000);
  observer.observe(target,{subtree:true,childList:true,attributes:true});
  done();
 });
 const frame=()=>new Promise(resolve=>requestAnimationFrame(resolve));
 try{
  const launcher=document.querySelector('[data-owner-new]');
  const dialog=document.querySelector('#review-new-item');
  const words=dialog.querySelector('textarea'),send=dialog.querySelector('[type="submit"]');
  const cancel=dialog.querySelector('[data-cancel]');
  const type=value=>{
   words.value=value;
   words.dispatchEvent(new Event('input',{bubbles:true}));
  };
  scrollTo({top:480,behavior:'instant'});
  await frame();
  launcher.click();
  await until(dialog,()=>dialog.querySelector('[name="recipient_id"]:checked'),'the recipient');
  type('The first Send');
  check(!dialog.querySelector('[data-capture-slot]').hidden && !dialog.querySelector('[data-taking]').hidden &&
        !send.disabled,'Send is available while the screenshot is pending.');
  let address,top;
  for(let attempt=1;attempt<=2;attempt++){
   send.click();
   await until(dialog,()=>dialog.open && !dialog.querySelector('.new-item-error').hidden && !send.disabled,
               'Retry after send '+attempt);
   check(sends.length===attempt && send.textContent==='Retry' && !cancel.hidden && !cancel.disabled &&
         dialog.querySelector('[data-later-draft]').hidden && words.readOnly && words.value==='The first Send',
         'A failed send offers only Retry and Cancel and locks the words.');
   if(attempt===1){address=location.href;top=scrollY;}
   else check(location.href===address && scrollY===top,'A failed retry keeps the List address and scroll position.');
  }
  check(top>0,'The List has scrolled before the last retry.');
  send.click();
  const row=()=>document.querySelector('[data-list-item][data-key="'+CSS.escape(savedKey)+'"]');
  await until(document.body,()=>row() && !row().hidden,'the saved row');
  await frame();
  check(captures.length===1 && captures[0] && sends[0]?.capture_key===captures[0] &&
        sends.length===3 && sends.every(send=>JSON.stringify(send)===JSON.stringify(sends[0])),
        'Both retries use the original draft and capture key.');
  check(!dialog.open && !recordIsOpen(row()),'The save closes the dialog and keeps the row closed.');
  check(location.href===address && scrollY===top,'The refresh keeps the List address and scroll position.');
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
})();
</script>"""
        self.browser_actions(initial, setup, probe, window_size=(1440, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_row_controls_show_chevrons_and_accessible_labels(self) -> None:
        _ = self.add("First item", number=1)
        _ = self.add("Second item", number=2)
        self.browser_row_expansion('''
 check(!document.querySelector('[data-list-expansion], [aria-label="Expand all"], [aria-label="Collapse all"]'),
  'The List uses individual row controls.');
 for(const row of rows){
  const button=toggle(row),detail=row.querySelector('[data-detail]');
  check(button.tagName==='BUTTON' && button.getAttribute('aria-label')==='Show item '+row.dataset.number,
   'The button names its item.');
  check(button.getAttribute('aria-controls')===detail.id && !button.hasAttribute('aria-haspopup') && isExpanded(row,false),
   'The button points to the collapsed detail row.');
  check(button.querySelector('.list-chevron')?.getAttribute('aria-hidden')==='true',
   'The chevron is decorative.');
 }
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_opens_one_item_with_show_chips_and_words(self) -> None:
        for title in ("Deploy alpha", "Deploy beta", "Inspect logs"):
            _ = self.add(title, marks=frozenset({the_list.ItemMark.NEEDS_ME}))
        _ = self.add("Deploy gamma", marks=frozenset({the_list.ItemMark.NEEDS_ME}), owner=OTHER.id)
        _ = self.add("Deploy delta")
        self.browser_row_expansion(r'''
 chip('show','needs-me').click();
 selectOwner(OWNER);
 const words=document.querySelector('#list-search');
 const filtered=new Promise(resolve=>words.addEventListener('filterchange',resolve,{once:true}));
 words.value='deploy';words.dispatchEvent(new Event('input'));
 await filtered;
 const matches=rows.filter(row=>!row.hidden);
 check(matches.length===2,'Two items match all filters.');
 for(const selected of matches){
  toggle(selected).click();
  check(rows.every(row=>isExpanded(row,row===selected)),'Only the selected item opens.');
 }
'''.replace('OWNER', json.dumps(OWNER.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_closes_an_item_that_a_filter_hides(self) -> None:
        _ = self.add("Deploy alpha")
        _ = self.add("Deploy beta")
        _ = self.add("Deploy gamma", owner=OTHER.id)
        self.browser_row_expansion(r'''
 const other=rows.find(row=>row.dataset.owner!==OWNER);
 toggle(other).click();
 selectOwner(OWNER);
 const matches=rows.filter(row=>!row.hidden);
 check(matches.length===2 && other.hidden && isExpanded(other,false),'The filter closes the hidden item.');
 selectOwner('');
 check(!other.hidden && isExpanded(other,false),'Clearing the filter reveals the closed item.');
'''.replace('OWNER', json.dumps(OWNER.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_blocks_remove_clicks_in_hidden_details(self) -> None:
        hidden = self.add("Review the earlier change", number=406, evidence="Check this inside the change of item 512.")
        visible = self.add("Check a result", number=512)
        with (patch.object(serve.ReviewLinksHandler, "do_POST", autospec=True,
                           side_effect=serve.ReviewLinksHandler.do_POST) as post,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?q=512#sort=%23&dir=asc")
            self.studio_review_check(r"""
 const search=document.querySelector('#list-search');
 const filter=words=>{search.value=words;search.dispatchEvent(new Event('input',{bubbles:true}));};
 filter('406');
 await until(()=>!row(406).hidden);
 row(406).querySelector('.list-toggle').click();
 await until(()=>recordDetails(row(406)).querySelector('[data-feedback-form]'));
 row(406).querySelector('.list-toggle').click();
 filter('512');
 await until(()=>row(406).hidden && !row(512).hidden);
 const match=[...document.querySelectorAll('tbody tr')].find(row=>/512/.test(row.cells?.[0]?.innerText||''));
 check(match?.closest('[data-list-item]')===row(406) && row(406).hidden && match.hidden,
  'The text selector picks the hidden detail of item 406.');
 const checkRemove=detail=>{
  const button=detail.querySelector('[data-feedback-form] button');
  check(button.value==='remove','The first detail button is Remove.');
  let clicks=0,submits=0,cancelled=false;
  button.addEventListener('click',()=>clicks++);
  button.form.addEventListener('submit',event=>{
   submits++;cancelled=event.defaultPrevented;
  });
  button.click();
  check(clicks===0 && submits===0,'The hidden Remove click never reaches the button or submits.');
  button.form.requestSubmit(button);
  check(submits===1 && cancelled,'The closed form cancels submission.');
 };
 checkRemove(match);
 row(512).querySelector('.list-toggle').click();
 await until(()=>recordDetails(row(512)).querySelector('[data-feedback-form]'));
 row(512).querySelector('.list-toggle').click();
 const collapsed=row(512).querySelector('[data-detail]');
 check(!row(512).hidden && collapsed.hidden,'The matching item is visible with its detail closed.');
 checkRemove(collapsed);
 await paint();
""")
            post.assert_not_called()
        self.assertEqual(the_list.load(MORTY.id, hidden.id), hidden)
        self.assertEqual(the_list.load(MORTY.id, visible.id), visible)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_filter_chip_applies_words_before_the_search_timer_ends(self) -> None:
        _ = self.add("Deploy alpha", number=1)
        _ = self.add("Deploy beta", number=2)
        self.browser_row_expansion(r'''
 const alpha=rows.find(row=>row.dataset.number==='1'),beta=rows.find(row=>row.dataset.number==='2');
 const words=document.querySelector('#list-search');
 let changes=0;
 words.addEventListener('filterchange',()=>changes++);
 words.value='alpha';words.dispatchEvent(new Event('input'));
 chip('show','working').click();
 check(changes===0,'The Show chip applies the filter before the search timer fires.');
 check(!alpha.hidden && beta.hidden,'The new words filter the items.');
 toggle(alpha).click();
 check(isExpanded(alpha,true) && isExpanded(beta,false),'Only the selected match opens.');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_empty_results_name_the_filters_and_offer_their_actions(self) -> None:
        read = self.add("Deploy alpha")
        _ = the_list.mark_read(MORTY.id, read.id, source="nate")
        _ = self.add("Deploy beta", owner=OTHER.id)
        for search, filter_on, message, actions in (
            ("xa", False, 'No item contains "xa".', ["Clear search"]),
            ("", True, "No item matches Owner: sdlc and Show: Blocked.", ["Show all items"]),
            ("xa", True, 'No item contains "xa" and matches Owner: sdlc and Show: Blocked.',
             ["Clear search", "Show all items"]),
        ):
            with self.subTest(search=search, filter_on=filter_on):
                params = json.dumps({"search": search, "filterOn": filter_on, "message": message,
                                     "actions": actions, "owner": OWNER.id})
                self.browser_row_expansion("const example=" + params + ";\n" + r'''
const words=document.querySelector('#list-search');
const blocked=()=>chip('show','blocked').getAttribute('aria-pressed')==='true';
if(example.filterOn){selectOwner(example.owner);chip('show','blocked').click();}
if(example.search){
 const filtered=new Promise(resolve=>words.addEventListener('filterchange',resolve,{once:true}));
 words.value=example.search;words.dispatchEvent(new Event('input'));await filtered;
}
const empty=()=>document.querySelector('.list-table table > [data-empty-result]');
const message=()=>empty()?.querySelector('[role="status"]').textContent;
const clear=()=>empty()?.querySelector('[data-clear-empty-search]');
const reset=()=>empty()?.querySelector('[data-reset-empty-filters]');
check(message()===example.message,'The empty row names the active filters.');
check(JSON.stringify([...empty().querySelectorAll('button:not([hidden])')].map(button=>button.textContent))
 ===JSON.stringify(example.actions),'The empty row offers the correct actions.');
if(example.search){
 clear().click();
 check(!words.value && document.activeElement===words,'Clear search empties and focuses the search box.');
 check(blocked()===example.filterOn,'Clear search preserves the Show chip.');
 if(example.filterOn){
  check(chip('owner','staff:'+example.owner).getAttribute('aria-pressed')==='true'
   && message()==='No item matches Owner: sdlc and Show: Blocked.','Clear search preserves Owner and updates the message.');
  const filtered=new Promise(resolve=>words.addEventListener('filterchange',resolve,{once:true}));
  words.value=example.search;words.dispatchEvent(new Event('input'));await filtered;
 }else check(!empty() && rows.every(row=>!row.hidden),'Clear search shows the items.');
}
if(example.filterOn){
 const all=chip('owner','all'),owner=document.querySelector('#list-owner-type');
 const tag=document.querySelector('#list-tag-search');
 owner.value='builds';tag.value='keyboard';
 reset().click();
 check(!words.value && !blocked() && all.getAttribute('aria-pressed')==='true'
  && document.activeElement===owner,'Show all items resets the filters and focuses Owner.');
 check(!owner.value && !tag.value && !owner.nextElementSibling.matches(':popover-open'),
  'Show all items clears the filter text and keeps the Owner menu closed.');
 check(!empty() && rows.every(row=>!row.hidden),'Show all items reveals every row.');
}
''')

    def test_script_version_includes_the_schedule_templates(self) -> None:
        self.assertEqual(list_page.SCRIPT_VERSION, page_version.script_version(
            change_page.DOCUMENT_ASSETS, list_page.STYLE, studio_page.STYLE,
            list_page.DIALOGS, list_page.SCHEDULE_TEMPLATES, list_page.SCRIPT))

    def test_studio_shows_list_rows_and_one_set_of_producer_tabs(self) -> None:
        items = self.fixture_items()
        _ = self.studio_avatars(DWIGHT.id)
        studio = self.render_card_fixture(self.root / "reviews").decode()
        row = '<div class="record-filter-row" role="group" aria-label="Producer" data-filter-row="producer">'
        self.assertEqual(studio.count(row), 1)
        self.assertIn('<div data-page-top-controls><div class="studio-tabs">' + row, studio)
        controls = ('<div data-page-top-controls>', '<div class="studio-tabs">', '<div class="studio-side">',
                    '<div class="record-filter-words">', '<div data-list-count', '<div data-record-filters>',
                    '<div data-picker="owner">', ' data-filter-row="show">',
                    '<div class="list-top-bands">')
        positions = [studio.index(control) for control in controls]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('<h1 class="page-title">The Studio</h1>', studio)
        self.assertIn('<title>The Studio</title>', studio)
        self.assertEqual(studio.count('<tbody data-list-item'), len(items) - 1)
        tab = studio.split(f'data-filter-value="staff:{DWIGHT.id}"', 1)[1].split('</button>', 1)[0]
        self.assertIn(f'src="{studio_page.AVATAR_PATH}/{DWIGHT.id}/01-128.webp"', tab)
        self.assertIn('<span class="studio-name">dwight</span> <b>2</b>', tab)

    @unittest.skipUnless(shutil.which("google-chrome") or shutil.which("firefox"),
                         "Chrome or Firefox is required to check the Studio view.")
    def test_browser_studio_restores_and_switches_the_org_chart_view(self) -> None:
        item = self.add("Check the Studio view", number=41)
        _ = self.add("Check the queue", the_list.ItemState.NEW, number=42)
        root = self.root / "reviews"
        markup = self.render_card_fixture(root, include_counts=False).decode()
        org_markup = {person: org_chart.fragment(root, person) for person in ("", OWNER.id)}
        setup = '''<script>
localStorage.setItem('studio-view','org-chart');
localStorage.setItem('studio-org-person',OWNER_ID);
const studioTestFetch=window.fetch.bind(window);
window.fetch=async(path,options)=>{
 const query=new URL(path,location.href).searchParams;
 if(!query.has('org-chart')) return studioTestFetch(path,options);
 if([...query.keys()].some(key=>key!=='org-chart' && key!=='person')) return {ok:false,status:400};
 const person=query.get('person') || '';
 if(person===OTHER_ID) return {ok:false,status:503};
 return {ok:true,text:async()=>(ORG_MARKUP)[person]};
};
</script>'''.replace('ORG_MARKUP', json.dumps(org_markup).replace('<', r'\u003c')).replace(
            'OWNER_ID', json.dumps(OWNER.id)).replace('OTHER_ID', json.dumps(OTHER.id))
        probe = r'''<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const button=view=>document.querySelector('[data-studio-view-button="'+view+'"]');
 const chart=document.querySelector('[data-org-view]');
 const parts=[...document.querySelectorAll('[data-list]>:not(.page-top),[data-page-top-controls]')]
  .filter(node=>node.matches('[data-page-top-controls],[data-record-filters],.list-table'));
 const hidden=node=>getComputedStyle(node).display==='none';
 const shown=view=>button(view).getAttribute('aria-pressed')==='true';
 const read=()=>new Promise(resolve=>setTimeout(resolve,0));
 const person=id=>chart.querySelector('[data-org-person="'+id+'"]');
 const snapshot=()=>JSON.stringify({
  counts:[...chart.querySelectorAll('[data-org-person] .org-count')].map(node=>node.textContent),
  rows:[...chart.querySelectorAll('[data-org-row]')].map(node=>node.dataset.orgRow)
 });
 const checkActiveView=view=>check(document.body.dataset.studioActiveView===view,
  'The body names the active view '+view+'.');
 const checkSwitch=()=>{
  const group=document.querySelector('[data-studio-view]');
  const [list,org]=group.querySelectorAll('button');
  check(list.textContent==='List' && org.textContent==='Org','The buttons say List and Org.');
  const [listWidth,orgWidth]=[list,org].map(button=>button.getBoundingClientRect().width);
  const height=group.getBoundingClientRect().height;
  check(height>0 && getComputedStyle(group).visibility==='visible','The switch is visible.');
  check(listWidth>0 && orgWidth>0,'Each button has a positive width.');
  // Allow subpixel rounding of equal grid columns.
  check(Math.abs(listWidth-orgWidth)<0.05,'The buttons have equal widths: '+listWidth+' and '+orgWidth+'.');
  check(height<=32,'The switch is at most 32 px tall.');
 };
 try{
  check(parts.length===3 && parts.every(hidden) && !hidden(chart) && shown('org-chart') && !shown('list'),
   'The saved Org chart hides the List.');
  checkSwitch();
  await read();
  const original=chart.firstElementChild, unfiltered=snapshot();
  check(person(OWNER_ID)?.querySelector('.org-count').textContent==='2' &&
   chart.querySelectorAll('[data-org-row]').length===2,'The unfiltered chart shows both queue rows.');
  button('list').click();
  check(parts.every(node=>!hidden(node)) && hidden(chart) && shown('list') && !shown('org-chart'),
   'List restores the rows and controls.');
  checkActiveView('list');
  checkSwitch();
  document.querySelector('[data-filter-row="show"] [data-filter-value="working"]').click();
  check(document.querySelector('[data-number="42"]').hidden,'The Working filter hides the New List row.');
  button('org-chart').click();
  await read();
  check(parts.every(hidden) && !hidden(chart) && localStorage.getItem('studio-view')==='org-chart',
   'The Org button hides the rows and saves the view.');
  checkActiveView('org-chart');
  check(chart.firstElementChild!==original && snapshot()===unfiltered,
   'The filtered List keeps the same counts and queue rows in a fresh chart.');
  person(OTHER_ID).click();
  await read();
  check(!chart.querySelector('.org-queue') && person(OTHER_ID)?.getAttribute('aria-expanded')==='true' &&
   chart.querySelector('.org-failure[role="status"]')?.textContent.includes('The queue could not be read.'),
   'A queue read failure clears the previous rows and shows an error for the selected person.');
  person(OWNER_ID).click();
  await read();
  check(snapshot()===unfiltered && !chart.querySelector('.org-failure'),
   'A successful queue read clears the error.');
  chart.style.minHeight='200vh';
  window.scrollTo({top:300,behavior:'instant'});
  const header=document.querySelector(matchMedia('(max-width:640px)').matches ? '.page-title' : '.page-top');
  const top=header.getBoundingClientRect().top;
  check(window.scrollY===300 && Math.abs(top-parseFloat(getComputedStyle(header).top))<1,
   'The Studio header stays at the top when the Org chart scrolls.');
  window.scrollTo({top:0,behavior:'instant'});
  chart.querySelector('.org-num').click();
  check(parts.every(node=>!hidden(node)) && hidden(chart) && shown('list') &&
   localStorage.getItem('studio-view')==='list','An Org chart item link restores the List view.');
  checkActiveView('list');
  const row=document.querySelector('[data-list-item][data-key='+CSS.escape(ITEM_KEY)+']');
  for(let tries=0;tries<40 && !recordIsOpen(row);tries++) await new Promise(resolve=>setTimeout(resolve,25));
  check(recordIsOpen(row) && row.getClientRects().length>0,'The linked item is open and visible in the List.');
 }catch(error){failures.push(String(error));}
 if(location.protocol==='file:'){
  const result=parent.document.createElement('p');result.id='probe-results';
  result.textContent=JSON.stringify(failures);parent.document.body.append(result);
 }else await studioTestFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''.replace('ITEM_KEY', json.dumps(list_page.ListRecord(MORTY.id, item).key)).replace(
            'OWNER_ID', json.dumps(OWNER.id)).replace('OTHER_ID', json.dumps(OTHER.id))
        if shutil.which("google-chrome"):
            for width in (1366, 390):
                with self.subTest(browser="Chrome", width=width):
                    self.browser_actions(markup, setup, probe, window_size=(width, 900))
        if shutil.which("firefox"):
            with self.subTest(browser="Firefox"):
                page = markup.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>')
                self.assertEqual(firefox_probe_results(page.encode()), [[]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check refresh position.")
    def test_browser_studio_refresh_keeps_open_row_below_the_grown_header(self) -> None:
        root = self.root / "reviews"
        for number in range(1, 13):
            _ = self.add(f"Check Studio item {number}")
        initial = self.render_card_fixture(root, include_counts=False).decode()
        identities = [staff.StaffId(str(uuid4())) for _ in range(13)]
        producers = [staff.StaffRow(identity, "producer", f"Team {number}", staff.StaffRoot(), current_session=identity)
                     for number, identity in enumerate(identities, start=1)]
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            member.to_json() for member in (MORTY, DWIGHT, OWNER, OTHER, *producers)]}))
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        for offset in (2, -8):
            with self.subTest(offset=offset):
                self.assert_studio_refresh_row_position(initial, fresh, offset, r'''
 check(later.picturesHeight>earlier.picturesHeight,'The fresh picture tabs add a line.');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check refresh position.")
    def test_browser_studio_refresh_keeps_open_row_below_the_wrapped_status(self) -> None:
        for number in range(1, 13):
            _ = self.add(f"Check Studio item {number}")
        page = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        initial = page.replace("<head>", f"<head><script>Date.now=()=>{NOW.timestamp() * 1000};</script>", 1)
        reason = "The reader cannot confirm the data time. " * 14
        fresh = page.replace("data-page-facts ", f'data-page-facts data-read-error="{reason}" ', 1)
        self.assert_studio_refresh_row_position(initial, fresh, 2, r'''
 check(later.statusHeight>earlier.statusHeight && later.statusState==='Failed',
  'The fresh status shows the failure on more lines.');
 check(later.picturesHeight===earlier.picturesHeight,'The picture tabs keep their height.');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check typing during refresh.")
    def test_browser_coalesces_refreshes_until_typing_stops(self) -> None:
        self.browser_action_sequence(r'''
 const field=document.querySelector('#list-search');
 const initial=document.querySelector('[data-list]');
 const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 const refresh=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 const type=letter=>check(document.execCommand('insertText',false,letter),'The browser inserts '+letter+'.');
 field.focus();
 type('T');
 refreshMarkup=listSnapshot();
 refresh();refresh();
 await wait(1050);
 check(pageReads===0 && initial.isConnected,'Typing holds both refresh requests.');
 type('e');
 const lastLetter=performance.now();
 await wait(1100);
 check(pageReads===0 && initial.isConnected,'The second letter extends the quiet time.');
 for(let i=0;i<40 && initial.isConnected;i++) await wait(50);
 check(pageReads===1 && !initial.isConnected,'One refresh applies when typing stops.');
 check(performance.now()-lastLetter>=2000,'The refresh waits two seconds after the last letter.');
 const current=document.querySelector('#list-search');
 check(current.value==='Te' && document.activeElement===current,'The refresh keeps the words and focus.');
''', reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required to check typing during refresh.")
    def test_browser_holds_a_fetched_refresh_while_typing(self) -> None:
        self.browser_action_sequence(r'''
 const initial=document.querySelector('[data-list]');
 const field=document.createElement('div');
 field.contentEditable='true';
 document.body.append(field);
 const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 let release,reads=0,parses=0;
 const originalFetch=window.fetch,originalParse=DOMParser.prototype.parseFromString;
 DOMParser.prototype.parseFromString=function(text,type){
  if(text.includes('data-list data-list-path')) parses++;
  return originalParse.call(this,text,type);
 };
 window.fetch=(url,options)=>{
  if(String(url)!==location.pathname) return originalFetch(url,options);
  reads++;return new Promise(resolve=>{release=resolve;});
 };
 field.focus();
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 check(reads===1,'Focus alone starts the refresh at once.');
 check(document.execCommand('insertText',false,'a'),'The browser inserts a letter.');
 const lastLetter=performance.now();
 release({ok:true,text:async()=>listSnapshot()});
 await wait(150);
 check(parses===0 && initial.isConnected,'Typing holds the response before it parses or applies.');
 for(let i=0;i<60 && initial.isConnected;i++) await wait(50);
 check(reads===1 && parses===1 && !initial.isConnected,'The same response applies after typing stops.');
 check(performance.now()-lastLetter>=2000,'The response waits two seconds after the letter.');
 check(field.textContent==='a' && document.activeElement===field,'The refresh keeps the editable text and focus.');
''', reduced_motion=True)

    def test_studio_detail_lists_its_linked_items_with_titles(self) -> None:
        missing = self.add("Remove this fixture record", number=406)
        closed = self.add("Close this check", number=512, item_type=the_list.ItemType.ENHANCEMENT)
        _ = self.add("Check the notice", number=713, item_type=the_list.NoItemType.ABSENT)
        shown = self.add("Close works after a feedback button", number=716)
        shown = the_list.update(MORTY.id, shown.id, {"related_to": (512, 713, 406)}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        (the_list.folder(MORTY.id) / f"{missing.id}.md").unlink()
        parsed = sequence_section(self.render_sequence_detail(shown))
        self.assertEqual(sequence_numbers(parsed), [[406, 512, 713, 716]])
        missing_box, typed, untyped, _ = parsed.findall("ol/li/ol/li")
        self.assertEqual(missing_box.findtext("span/a"), "#406 not found")
        self.assertEqual(typed.findtext("span[@class='sequence-title']"), "Close this check")
        self.assertEqual(untyped.findtext("span[@class='sequence-title']"), "Check the notice")
        icon = typed.find("span/span[@class='list-type']")
        assert icon is not None
        self.assertEqual(icon.attrib["aria-description"], "Enhancement")
        self.assertEqual(icon.attrib["tabindex"], "0")
        self.assertEqual(icon.attrib["style"], "color:#efbd63")
        self.assertNotIn("title", icon.attrib)
        # The number follows the icon. The title has its own line in the box.
        self.assertIsNone(icon.tail)
        top = typed.find("span[@class='sequence-top']")
        assert top is not None
        self.assertIs(top[0], icon)
        self.assertEqual(top[1].text, "#512")
        self.assertIsNotNone(icon.find("{*}svg/{*}path"))
        self.assertIsNone(untyped.find("span/span[@class='list-type']"))
        self.assertEqual([box.findtext("div/span[@class='sequence-state']/span") for box in (missing_box, typed, untyped)],
                         [None, "Closed", "Working"])
        self.assertEqual([box.findtext("div/span[@class='sequence-eta']") for box in (missing_box, typed, untyped)],
                         [None, "ETA —", self.sequence_fixture_eta()])

    def sequence_fixture_eta(self) -> str:
        times = [list_page.short_list_time(NOW + timedelta(hours=hour), user_zone()) for hour in (1, 2)]
        return "ETA " + " – ".join(times)

    def test_open_item_follows_the_approved_studio_design(self) -> None:
        """Show tags below the item title, the Sequence, and the folded log."""
        _ = self.add("Ship the store", number=1)
        item = self.add("Follow the store", number=2)
        _ = the_list.update(MORTY.id, item.id, {"related_to": (1,)}, source="morty")
        _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag("speed"), source="morty")
        body = without_scripts(self.render_card_fixture(self.root / "reviews", include_counts=False).decode())
        head = body.split('<thead>', 1)[1].split('</thead>', 1)[0]
        self.assertNotIn('>Tags<', head)
        self.assertNotIn('>Update<', head)
        row = body.split('data-number="2"', 1)[1].split('</tr>', 1)[0]
        tags = row.split('<td data-label="Item">', 1)[1].split('</td>', 1)[0]
        self.assertIn('<span data-value-pill="speed"><span>#speed</span>', tags)
        self.assertIn('aria-label="Remove #speed"', tags)
        self.assertNotIn('<input', tags)
        panel = body.split('data-number="2"', 1)[1].split('</tbody>', 1)[0]
        self.assertNotIn('data-tag-editor', panel.split('</tr>', 1)[1])
        order = ['list-lead', 'data-linked-items', '<div class="list-composer"><textarea', 'data-log-toggle', 'class="list-log-fold"']
        places = [panel.index(marker) for marker in order]
        self.assertEqual(places, sorted(places))
        self.assertRegex(panel, r'<button type="button" class="list-log-toggle" data-log-toggle aria-expanded="false"'
                         + r' aria-controls="log-[^"]+-panel"><span class="list-chevron" aria-hidden="true">›</span>Log <b>\d+</b></button>')
        self.assertRegex(panel, r'<div class="list-log-fold" id="log-[^"]+-panel" hidden>')
        composer = panel.split('<div class="list-composer">', 1)[1]
        self.assertLess(composer.index('<div class="list-composer-bar"><div class="list-actions">'),
                        composer.index('<div class="list-tell">'))
        links = panel.split(' data-sequence ', 1)[1].split('</section>', 1)[0]
        self.assertIn('data-sequence-add="after"', links)
        self.assertIn('data-sequence-add="related"', links)
        self.assertIn('data-link-add hidden', links)
        unlink = links.split('data-unlink-item="1"', 1)[1].split('</button>', 1)[0]
        self.assertIn('<svg viewBox="0 0 24 24" aria-hidden="true">', unlink)

    def test_studio_lists_linked_items_with_states_and_missing_records(self) -> None:
        closed = self.add("Close this check", number=210)
        missing = self.add("Remove this fixture record", number=406)
        _ = self.add("Check <this> & that", number=413)
        _ = self.add("Check the dependency", the_list.ItemState.NEW, marks=frozenset({the_list.ItemMark.BLOCKED}),
                     number=414)
        _ = self.add("Ask for a decision", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=464)
        _ = self.add("Publish the result", the_list.ItemState.DELIVERED, number=467)
        umbrella = self.add("The workflow is consistent and simple", number=494)
        umbrella = the_list.update(MORTY.id, umbrella.id, {"related_to": (467, 413, 406, 210, 464, 414)}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        (the_list.folder(MORTY.id) / f"{missing.id}.md").unlink()
        with patch.object(list_page, "records", wraps=list_page.records) as read_records:
            snapshot = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        read_records.assert_called_once()
        self.assertIs(cast(object, read_records.call_args.kwargs["include_closed"]), True)
        markup = snapshot.split(f'data-number="{umbrella.number}"', 1)[1].split('</tbody>', 1)[0]
        self.assertEqual(markup.count(' data-linked-items '), 1)
        self.assertNotIn('class="link-table"', markup)
        parsed = sequence_section(markup)
        numbers = (210, 406, 413, 414, 464, 467, 494)
        self.assertEqual(sequence_numbers(parsed), [list(numbers)])
        boxes = parsed.findall("ol/li/ol/li")
        self.assertEqual([[badge.text for badge in box.findall("div/span[@class='sequence-state']/span")]
                          for box in boxes], [["Closed"], [], ["Working"], ["Blocked"],
                                              ["Working", "Needs me"], ["Delivered"], ["Working"]])
        self.assertEqual(boxes[2].findtext("span[@class='sequence-title']"), "Check <this> & that")
        self.assertEqual(boxes[2].findtext("div/span[@class='sequence-owner']"),
                         list_page.owner_name(staff.snapshot(), OWNER.id))
        eta = self.sequence_fixture_eta()
        self.assertEqual([box.findtext("div/span[@class='sequence-eta']") for box in boxes],
                         ["ETA —", None, eta, eta, eta, "ETA —", eta])
        self.assertEqual([button.attrib["aria-label"] for button in parsed.findall("ol/li/ol/li/span/button")],
                         [f"Unlink #{number}" for number in numbers])
        anchors = parsed.findall("ol/li/ol/li/span/a")
        self.assertEqual([anchor.attrib["href"] for anchor in anchors], [
            list_page.item_link(MORTY.id, number) + ("&reveal=1" if number == 210 else "") for number in numbers])
        self.assertTrue(all(anchor.attrib.get("aria-haspopup") == "dialog" for anchor in anchors[:-1]))

    def test_sequence_card_shows_only_its_own_link_into_a_related_web(self) -> None:
        hub = self.add("Connect the related items", number=1)
        source = self.add("Open this item", number=2)
        source = the_list.update(MORTY.id, source.id, {"related_to": (hub.number,)}, source="morty")
        for number in range(3, 35):
            item = self.add(f"Related item {number}", number=number)
            _ = the_list.update(MORTY.id, item.id, {"related_to": (hub.number,)}, source="morty")
        snapshot = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        markup = snapshot.split(f'data-number="{source.number}"', 1)[1].split('</tbody>', 1)[0]
        sequence = sequence_section(markup)
        self.assertEqual(sequence_numbers(sequence), [[hub.number, source.number]])
        self.assertEqual(json.loads(sequence.attrib["data-sequence-links"]),
                         [[source.number, hub.number, "related"]])
        hub_markup = snapshot.split(f'data-number="{hub.number}"', 1)[1].split('</tbody>', 1)[0]
        hub_sequence = sequence_section(hub_markup)
        self.assertEqual(sequence_numbers(hub_sequence), [[hub.number]])
        self.assertNotIn("data-linked-items", hub_sequence.attrib)

    def test_sequence_snapshot_reuses_the_group_layout_and_version(self) -> None:
        base = self.add("Check the first item")
        linked = self.add("Check the second item")
        self.add_after(linked, base.number)
        linked = the_list.load(MORTY.id, linked.id)
        path = the_list.list_folder_identity(MORTY.id)
        links = list_page.ListLinks.of_records([list_page.ListRecord(MORTY.id, item) for item in (base, linked)])[path]
        with (patch.object(links.sequence, "steps", wraps=links.sequence.steps) as steps,
              patch.object(hashlib, "sha256", wraps=hashlib.sha256) as version):
            first = links.group(base, NOW)
            self.assertEqual(first.version, links.group(linked, NOW).version)
            self.assertIs(first, links.group(linked, NOW))
        steps.assert_called_once_with(base.number)
        version.assert_called_once()

    def test_sequence_version_changes_when_a_check_becomes_overdue(self) -> None:
        before = self.add("Check the first item")
        check = NOW + timedelta(minutes=10)
        waiting = self.add("Check the second item", next_check=check, marks=frozenset({the_list.ItemMark.BLOCKED}))
        self.add_after(waiting, before.number)
        with patch.object(the_list, "now", return_value=check):
            due = sequence_section(self.render_sequence_detail(before))
        with patch.object(the_list, "now", return_value=check + timedelta(seconds=1)):
            overdue = sequence_section(self.render_sequence_detail(before))
        self.assertIsNotNone(due.find(".//small[@data-list-check]"))
        self.assertIsNone(due.find(".//small[@data-list-check]/span"))
        self.assertIn("Check overdue", overdue.findtext(".//small[@data-list-check]/span", ""))
        self.assertNotEqual(due.attrib["data-sequence-version"], overdue.attrib["data-sequence-version"])

    def test_sequence_closed_box_omits_the_start_delay(self) -> None:
        before = self.add("Do the first check")
        closing = self.add("Close the second check")
        self.add_after(closing, before.number)
        _ = the_list.update(MORTY.id, closing.id, {"start_delay_hours": 24}, source="morty")
        closed = the_list.close(MORTY.id, closing.id, "The check passed.", source="morty")
        self.assertEqual(closed.start_delay_hours, 24)
        for item in (before, closed):
            with self.subTest(item=item.number):
                sequence = sequence_section(self.render_sequence_detail(item))
                box = sequence.find(f"ol/li/ol/li[@data-sequence-number='{closed.number}']")
                assert box is not None
                self.assertEqual(box.findtext("div/span[@class='sequence-state']/span"), "Closed")
                self.assertIsNone(box.find("div[@class='sequence-start']"))

    def test_sequence_boxes_with_blocked_or_paused_keep_their_wait_and_check_lines(self) -> None:
        before = self.add("Check the first item")
        overdue = NOW - timedelta(hours=2)
        waiting = self.add("Check the second item", next_check=overdue)
        self.add_after(waiting, before.number)
        _ = the_list.update(MORTY.id, waiting.id, {"marks": frozenset({the_list.ItemMark.BLOCKED})}, source="morty")
        paused = self.add("Check the third item", next_check=overdue, marks=frozenset({the_list.ItemMark.PAUSED}))
        before = the_list.update(MORTY.id, before.id, {"related_to": (paused.number,)}, source="morty")
        new = self.add("Check the fourth item", the_list.ItemState.NEW, next_check=overdue)
        self.add_after(new, before.number)
        self.assertIs(the_list.load(MORTY.id, new.id).state, the_list.ItemState.NEW)
        sequence = sequence_section(self.render_sequence_detail(before))
        for item, mark in ((waiting, "Blocked"), (paused, "Paused"), (new, "Blocked")):
            with self.subTest(item=item.number, mark=mark):
                box = sequence.find(f"ol/li/ol/li[@data-sequence-number='{item.number}']")
                assert box is not None
                self.assertEqual([pill.text for pill in box.findall("div/span[@class='sequence-state']/span")], [mark])
                self.assertIn("Check overdue", box.findtext("small[@data-list-check]/span", ""))
                if mark == "Blocked":
                    self.assertEqual(box.findtext("div[@class='sequence-start']/small"), f"Waits for item {before.number}")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_resolves_saved_alias_keys_in_filters_and_across_refresh(self) -> None:
        first = self.add("Open the first item", number=1)
        filtered = self.add("Ask for a decision", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=2)
        closed = self.add("Close this check", number=3)
        link = self.add("Check the links", number=4)
        _ = the_list.update(MORTY.id, link.id, {"related_to": (1, 2, 3)}, source="morty")
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        original = the_list.folder(MORTY.id)
        alias = staff.StaffId("000-list-alias")
        distinct = staff.StaffId("001-separate-list")
        separate = the_list.folder(distinct)
        separate.mkdir(parents=True)
        _ = (separate / "L1.md").write_text((original / "L1.md").read_text().replace(first.title, "A separate item"))

        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        alias_folder = the_list.folder(alias)
        alias_folder.parent.mkdir(parents=True)
        alias_folder.symlink_to(original, target_is_directory=True)
        fresh = self.render_card_fixture(root, include_counts=False).decode()

        def selected_rows(keeper: staff.StaffId) -> list[tuple[str, bool]]:
            query = urlencode([("item", f"{keeper}/{filtered.id}"), ("key", f"{keeper}/{first.id}"),
                               ("show", "working"), ("reveal", "1")])
            markup = self.render_card_fixture(root, include_counts=False, query=query).decode()
            rows = r'<tbody data-list-item data-key="([^"]+)"([^>]+)>'
            return [(row[1], row[2].endswith(" hidden")) for row in re.finditer(rows, markup)]

        selected = selected_rows(alias)
        self.assertEqual(selected_rows(MORTY.id), selected)
        self.assertIn((f"{alias}/{filtered.id}", False), selected)
        self.assertIn((f"{distinct}/L1", True), selected)
        self.assertEqual(sum(key.endswith("/L1") for key, _ in selected), 2)
        closed_body = list_page.saved_action_state(alias, closed.id, include_detail=True)
        steps = r'''
 const [real,alias,distinct]=KEEPERS;
 const item=(keeper,number)=>document.querySelector('[data-key="'+keeper+'/L'+number+'"]');
 const target=number=>item(alias,number);
 const dialog=document.querySelector('[data-list-review-dialog]');
 const opened=()=>dialog.querySelector('[data-list-item]');
 const clickLink=(keeper,number)=>{
  const link=[...recordDetails(target(4)).querySelectorAll('[data-list-linked-card]')]
   .find(link=>link.textContent==='#'+number);
  link.href='#item='+encodeURIComponent(keeper+'/L'+number);
  link.click();
 };
 check(recordIsOpen(item(real,4)),'The item is open before the alias becomes the displayed key.');
 refreshMarkup=FRESH;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();await flush();
 check(recordIsOpen(target(4)),'Refresh keeps the open item when its displayed keeper changes.');
 clickLink(real,1);
 check(opened()?.dataset.key===target(1).dataset.key && !recordIsOpen(item(distinct,1)),
  'The saved alias opens only its physical row.');
 dialog.querySelector('[data-close]').click();
 show('working');
 check(target(2).hidden,'The Working filter hides the target.');
 for(const keeper of [real,alias]){
  clickLink(keeper,2);
  check(opened()?.dataset.key===target(2).dataset.key && target(2).hidden,'The alias opens the filtered target.');
  dialog.querySelector('[data-close]').click();
 }
 itemSnapshots.set(target(3).dataset.key,CLOSED);
 for(const keeper of [real,alias]){
  clickLink(keeper,3);
  await flush();
  check(opened()?.dataset.key===target(3).dataset.key && recordDetails(opened()).textContent.includes('The check passed.'),
   'The closed link opens through '+keeper+'.');
  dialog.querySelector('[data-close]').click();
 }
'''
        steps = (steps.replace("KEEPERS", json.dumps([MORTY.id, alias, distinct]))
                 .replace("FRESH", json.dumps(fresh).replace("</", "<\\/"))
                 .replace("CLOSED", json.dumps(closed_body).replace("</", "<\\/")))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial, open_number=4)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_reads_detail_on_open_and_retains_the_draft(self) -> None:
        source = self.add("Check the first card", number=1)
        target = self.add("Check the linked card", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (2,)}, source="morty")
        root = self.root / "reviews"
        markup = list_page.render(root, include_counts=False)
        self.assertEqual(re.findall(rb'<tr data-detail[^>]*><td[^>]*>(.*?)</td>', markup), [b"", b""])
        self.assertNotIn(b'<div class="list-panel', markup)
        script = r"""(async()=>{
 const errors=[],check=(ok,message)=>{if(!ok) errors.push(message);};
 const row=number=>document.querySelector('[data-number="'+number+'"]');
 const detail=()=>recordDetails(row(1));
 const toggle=()=>row(1).querySelector('.list-toggle').click();
 const wait=test=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(done);
  const timeout=setTimeout(()=>{observer.disconnect();reject(new Error('The card did not change.'));},6000);
  function done(){if(test()){clearTimeout(timeout);observer.disconnect();resolve();}}
  observer.observe(document.body,{subtree:true,childList:true,attributes:true});done();
 });
 let release,rejectFirst,reads=0,studioResponse;
 const fetchPage=window.fetch;
 window.fetch=(path,options)=>{
  if(path===location.pathname) return fetchPage(path,options).then(response=>{
   studioResponse=response.status;
   return response;
  });
  if(!new URL(path,location.href).searchParams.has('detail')) return fetchPage(path,options);
  reads++;
  if(reads===1) return new Promise(resolve=>{
   release=()=>resolve(fetchPage(path,options));
   rejectFirst=()=>resolve(new Response('',{status:503}));
  });
  return fetchPage(path,options);
 };
 check(!detail().children.length,'The closed row has an empty detail cell.');
 toggle();
 check(recordIsOpen(row(1)) && detail().querySelector('[role="status"]')?.textContent==='Loading the item…',
  'Open expands the row with a loading line.');
 toggle();toggle();
 await Promise.resolve();
 check(reads===1 && release,'Reopening shares the pending read.');
 rejectFirst();
 await wait(()=>detail().textContent.includes('try again'));
 toggle();toggle();
 await wait(()=>detail().querySelector('[data-feedback-form]'));
 check(reads===2 && detail().querySelector('.list-field-done_when') &&
  detail().querySelector('.list-log') && row(1).querySelector('.list-row [data-tag-editor]') &&
  !detail().querySelector('[data-tag-editor]'),
  'Retry shows fields, log and the form; the tag field stays in the row.');
 const draft=detail().querySelector('textarea[name="words"]');
 draft.focus();draft.value='My unsent draft.';draft.dispatchEvent(new Event('input',{bubbles:true}));
 const initial=document.querySelector('[data-list]');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await wait(()=>studioResponse===200 && !initial.isConnected);
 const words=detail().querySelector('textarea[name="words"]');
 check(words?.value==='My unsent draft.' && reads===2,
  'The first refresh keeps the draft without another detail read.');
 studioResponse=undefined;
 const original=detail().firstElementChild;
 const before=document.querySelector('[data-list]');
 const status=document.querySelector('[data-page-status]');
 await wait(()=>!status.querySelector('[data-status-trip]').hidden);
 const now=Date.now,late=now()+(JSON.parse(status.dataset.statusOptions).ageLimit+2)*1000;
 Date.now=()=>late;
 try{
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  check(status.dataset.state==='Late','The status shows that a new answer is due.');
  await wait(()=>studioResponse!==undefined && status.dataset.state==='Live');
 }finally{Date.now=now;}
 check(studioResponse===304 && before===document.querySelector('[data-list]'),
  'A 304 response keeps the list node.');
 check(detail().firstElementChild===original && words.value==='My unsent draft.' && reads===2,
  'An unchanged refresh keeps the detail node and its draft without a new read.');
 detail().querySelector('[data-sequence] [data-list-linked-card]').click();
 const dialog=document.querySelector('[data-list-review-dialog]');
 await wait(()=>dialog.querySelector('[data-feedback-form]'));
 check(dialog.open && dialog.querySelector('[data-number="2"]') && reads===3,
  'The overlay reads the linked item.');
 dialog.querySelector('[data-close]').click();
 location.hash='item='+encodeURIComponent(TARGET);
 await wait(()=>recordDetails(row(2)).querySelector('[data-feedback-form]'));
 check(recordIsOpen(row(2)) && reads===4,'The item fragment opens the linked row with its detail.');
 window.verifyChangedDetail=async()=>{
  const item=row(2),body=recordDetails(item);
  const field=body.querySelector('textarea[name="words"]');
  field.value='A second draft.';field.dispatchEvent(new Event('input',{bubbles:true}));
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await wait(()=>body.textContent.includes('The card has a new next step.'));
  return studioResponse===200 && item===row(2) && reads===5 &&
   body.querySelector('textarea[name="words"]').value==='A second draft.';
 };
 return errors;
})()""".replace("TARGET", json.dumps(f"{MORTY.id}/{target.id}"))
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(list_page, "recover_pending"),
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            browser = self.chrome()
            try:
                browser.navigate(f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}")
                result = browser.command("Runtime.evaluate", {"expression": script, "awaitPromise": True,
                                                               "returnByValue": True}, browser.session)
                self.assertNotIn("exceptionDetails", result, result)
                self.assertEqual(cast(dict[str, object], result["result"])["value"], [])
                _ = the_list.update(MORTY.id, target.id, {"next_step": "The card has a new next step."}, source="morty")
                changed = browser.command("Runtime.evaluate", {"expression": "verifyChangedDetail()",
                    "awaitPromise": True, "returnByValue": True}, browser.session)
                self.assertNotIn("exceptionDetails", changed, changed)
                self.assertIs(cast(dict[str, object], changed["result"])["value"], True)
            finally:
                browser.navigate("about:blank")
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_linked_items_open_and_refresh_with_the_page(self) -> None:
        closed = self.add("Close a linked item after the page shows the full title across several lines "
                          + "and keeps its state in the same column as every other linked item", number=210,
                          item_type=the_list.NoItemType.ABSENT)
        open_item = self.add("Keep a linked item open", number=413)
        waiting = self.add("Ask for a decision", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=464)
        umbrella = self.add("The workflow is consistent and simple", number=494)
        _ = the_list.update(MORTY.id, umbrella.id, {"related_to": (open_item.number, closed.number, waiting.number)},
                            source="morty")
        _ = the_list.make_top_priority(MORTY.id, umbrella.id)
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, closed.id, {'item_type': the_list.ItemType.BUG}, source='morty')
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const links=()=>recordDetails(item(494)).querySelector('[data-linked-items]');
 const states=()=>[...links().querySelectorAll('.list-state')].map(badge=>badge.textContent).join(',');
 const heading=()=>links().querySelector('.sequence-parallel').innerText;
 check(states()==='Working,Working,Working,Needs me,Working','The boxes show the states from the first page.');
 check(heading()==='STEP 1 · IN PARALLEL','The step shows the parallel heading.');
 const [longTitle,shortTitle]=links().querySelectorAll('.sequence-title');
 check(longTitle.offsetHeight>shortTitle.offsetHeight,'The long title wraps.');
 const longLink=longTitle.closest('li').querySelector('a');
 const titleStyle=getComputedStyle(longLink);
 const topStyle=getComputedStyle(document.querySelector('[data-top-band] .list-top-link'));
 // Item 941 gives each state pill its own color, so the accent comes from --accent.
 const accent=document.createElement('span');accent.style.color='var(--accent)';links().append(accent);
 const accentColor=getComputedStyle(accent).color;accent.remove();
 check(longLink!==document.activeElement && titleStyle.color===accentColor && titleStyle.color===topStyle.color &&
  titleStyle.fontWeight==='600','The unfocused link is a bold number in the accent color.');
 const typeIcon=number=>links().querySelector('[data-unlink-item="'+number+'"]').closest('li').querySelector('.list-type');
 check(!typeIcon(210),'The first linked item starts without an icon.');
 const focusedIcon=typeIcon(413);
 focusedIcon.focus({preventScroll:true});
 check(document.activeElement===focusedIcon,'The second linked item starts with focus on its icon.');
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 check(states()==='Closed,Working,Working,Needs me,Working' && pageReads===1,'One refresh updates the state badges.');
 check(heading()==='STEP 1 · IN PARALLEL','The Closed item stays in the same step after refresh.');
 check(typeIcon(210)?.dataset.itemType==='bug','The earlier item gains an icon.');
 check(!focusedIcon.isConnected && document.activeElement===typeIcon(413),
  'Focus stays on the same linked item after the refresh replaces its icon.');
 const sectionRight=links().getBoundingClientRect().right;
 const badges=[...links().querySelectorAll('.list-state')].map(badge=>badge.getBoundingClientRect());
 const stateBadges=[...links().querySelectorAll('.list-state:not([data-item-mark])')];
 check(stateBadges.every(badge=>badge.getBoundingClientRect().left===badges[0].left),
  'State badges start in the same column.');
 check(badges.every(badge=>sectionRight-badge.right>=8),'Each badge has at least 8 px to the section edge.');
 check(getComputedStyle(links().querySelector('.sequence-step')).borderLeftWidth==='2px','The step has a line.');
 const openLink=links().querySelectorAll('a')[1];
 openLink.click();
 const dialog=document.querySelector('[data-list-review-dialog]');
 check(dialog.open && dialog.querySelector('[data-list-item]').dataset.number==='413',
  'The refreshed link opens its item in the overlay.');
 check(recordIsOpen(item(494)) && !recordIsOpen(item(413)),'The original row remains open.');
'''
        steps = steps.replace('FRESH_PAGE', json.dumps(fresh).replace('</', '<\\/'))
        for width in (1440, 390):
            with self.subTest(width=width):
                self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial,
                                             open_number=494, window_size=(width, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_opens_an_item_number_in_the_description(self) -> None:
        target = self.add("The title of the linked item", number=2262)
        source = self.add("Compare the results", number=2268)
        _ = the_list.update(MORTY.id, source.id, {
            "description": "After 3 runs at 12:55, compare item 2262 with #2262, List 2262 and L2262.",
            "related_to": (target.number,),
        }, source="morty")
        self.browser_action_sequence(r'''
 const detail=recordDetails(row);
 const description=detail.querySelector('[data-description-text]');
 const links=[...description.querySelectorAll('a')];
 check(links.map(link=>link.textContent).join(',')==='2262,#2262,2262,L2262',
  'Only the four item references are links.');
 check(links.every(link=>link.title==='The title of the linked item'),'Each link has the item title.');
 const inlineStyle=getComputedStyle(links[0]);
 const linkedStyle=getComputedStyle(detail.querySelector('[data-linked-items] a'));
 check(inlineStyle.color===linkedStyle.color && inlineStyle.fontWeight===linkedStyle.fontWeight &&
  inlineStyle.textDecorationLine===linkedStyle.textDecorationLine,'The inline number uses the Linked items style.');
 links[0].click();
 const dialog=document.querySelector('[data-list-review-dialog]');
 check(dialog.open && dialog.querySelector('[data-list-item]').dataset.number==='2262',
  'The reference opens the item dialog.');
 check(recordIsOpen(row),'The source item remains open.');
''', reduced_motion=True, add_item=False, open_number=source.number)

        prose_source = self.add("Compare numbers in prose", number=2269)
        _ = the_list.update(MORTY.id, prose_source.id, {
            "description": "Compare item 2262 with item 2270.",
        }, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const description=(await openRow(row(2269))).querySelector('[data-description-text]');
 const links=description.querySelectorAll('a');
 check(links.length===1 && links[0].title==='The title of the linked item',
  'The card links only the existing item.');
 window.proseVersion=row(2269).dataset.listCardVersion;
""")
            edits = ("rename the target", "add the target")
            for edit in edits:
                with self.subTest(edit=edit):
                    if edit == "rename the target":
                        _ = the_list.update(MORTY.id, target.id, {"title": "Renamed target"}, source="morty")
                        expected = ["Renamed target"]
                        changed = 2262
                    else:
                        _ = self.add("New target", number=2270)
                        expected = ["Renamed target", "New target"]
                        changed = 2270
                    self.studio_review_check(r"""
 const expected=EXPECTED;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>row(CHANGED)?.querySelector('[data-label="Item"] strong')?.textContent===expected.at(-1));
 const source=row(2269);
 const links=recordDetails(source).querySelectorAll('[data-description-text] a');
 check(recordIsOpen(source) && source.dataset.listCardVersion!==window.proseVersion,
  'The source stays open with a new card version.');
 check(JSON.stringify([...links].map(link=>link.title))===JSON.stringify(expected),
  'The open card has the current links and hover titles.');
 window.proseVersion=source.dataset.listCardVersion;
""".replace("EXPECTED", json.dumps(expected)).replace("CHANGED", str(changed)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_description_edits_scrolls_and_the_folded_log_ends_the_item(self) -> None:
        long_words = "\n".join(f"Line {number} of the ask." for number in range(1, 21))
        item = self.add("Describe the ask", number=1)
        item = the_list.update(MORTY.id, item.id, {"description": long_words}, source="morty")
        with self.studio_title_browser() as browser:
            _ = self.title_eval(browser, "titleRow(1).querySelector('.list-toggle').click()")
            _ = self.title_eval(browser, "titleWait(()=>recordDetails(titleRow(1)).querySelector('[data-edit-description]'))")
            self.assertEqual(self.title_eval(browser, """
(() => {
 const detail=recordDetails(titleRow(1)),box=detail.querySelector('[data-description-text]');
 // Item 1084: the folded log is the last line of the one column.
 const last=detail.querySelector('.list-panel-column>div').lastElementChild;
 const log=last.matches('.list-log-fold') && last.hidden && last.previousElementSibling.matches('[data-log-toggle]');
 return [box.scrollHeight>box.clientHeight,getComputedStyle(box).overflowY,log];
})()
"""), [True, "auto", True])
            section = "recordDetails(titleRow(1)).querySelector('[data-description]')"
            _ = self.title_eval(browser, f"{section}.querySelector('[data-edit-description]').click()")
            self.assertEqual(self.title_eval(browser, f"""
(() => {{
 const form=recordDetails(titleRow(1)).querySelector('[data-description-editor]');
 return [form.hidden,document.activeElement===form.elements.description,form.elements.description.value];
}})()
"""), [False, True, long_words])
            self.title_key(browser, "Escape")
            self.assertIs(self.title_eval(browser, f"""
 recordIsOpen(titleRow(1)) && {section}.querySelector('[data-description-editor]').hidden &&
 document.activeElement==={section}.querySelector('[data-edit-description]')
"""), True)
            _ = self.title_eval(browser, f"""
 {section}.querySelector('[data-edit-description]').click();
 {section}.querySelector('textarea').select();
""")
            _ = browser.command("Input.insertText", {"text": "A short ask."}, browser.session)
            _ = self.title_eval(browser, f"{section}.querySelector('[data-description-editor] button[type=submit]').click()")
            _ = self.title_eval(browser, f"""
 titleWait(()=>{section}?.dataset.description==='A short ask.' &&
  {section}.querySelector('[data-description-editor]').hidden &&
  {section}.querySelector('[data-description-text]').textContent.trim()==='A short ask.')
""")
        self.assertEqual(the_list.load(MORTY.id, item.id).description, "A short ask.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_title_pencil_and_escape(self) -> None:
        item = self.add("Review the Studio title", number=1)
        closed = self.add("A closed title", number=2)
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="morty")
        item = the_list.update(MORTY.id, item.id, {"related_to": (closed.number,)}, source="morty")
        with self.studio_title_browser() as browser:
            self.assertIs(self.title_eval(browser, "!titleRow(1).querySelector('[data-edit-title]')"), True)
            _ = self.title_eval(browser, "titleRow(1).querySelector('.list-toggle').click()")
            _ = self.title_eval(browser, "titleWait(()=>recordDetails(titleRow(1)).querySelector('[data-list-linked-card]'))")
            self.assertEqual(self.title_eval(browser, """
(() => {
 const pencil=titleRow(1).querySelector('[data-edit-title]'),style=getComputedStyle(pencil);
 return [pencil.querySelector('svg').getBoundingClientRect().width,style.borderWidth,style.outlineStyle,
         style.backgroundColor];
})()
"""), [15, "0px", "none", "rgba(0, 0, 0, 0)"])
            _ = self.title_eval(browser, "titleRow(1).querySelector('[data-edit-title]').click()")
            _ = browser.command("Input.insertText", {"text": "Discard this edit"}, browser.session)
            self.title_key(browser, "Escape")
            self.assertIs(self.title_eval(browser, """
 recordIsOpen(titleRow(1)) && titleRow(1).querySelector('[data-title-editor]').hidden &&
 document.activeElement===titleRow(1).querySelector('[data-edit-title]')
"""), True)
            self.assertEqual(self.title_eval(browser, "titleText(1)"), item.title)
            _ = self.title_eval(browser, "titleRow(1).querySelector('[data-edit-title]').click()")
            _ = browser.command("Input.insertText", {"text": "Discard this edit with Cancel"}, browser.session)
            _ = self.title_eval(browser, "titleRow(1).querySelector('[data-cancel-title]').click()")
            self.assertIs(self.title_eval(browser, "titleRow(1).querySelector('[data-title-editor]').hidden"), True)
            self.assertEqual(self.title_eval(browser, "titleText(1)"), item.title)
            _ = self.title_eval(browser, "titleRow(1).querySelector('.list-toggle').click()")
            self.assertIs(self.title_eval(browser, """
 !titleRow(1).querySelector('[data-edit-title]') &&
 titleRow(1).querySelector('[data-label="Item"] > strong').textContent===titleText(1)
"""), True)
            _ = self.title_eval(browser, "titleRow(1).querySelector('.list-toggle').click()")
            _ = self.title_eval(browser, "titleWait(()=>recordDetails(titleRow(1)).querySelector('[data-list-linked-card]'))")
            _ = self.title_eval(browser, "titleRow(1).querySelector('[data-list-linked-card]').click()")
            _ = self.title_eval(browser, """
 titleWait(()=>document.querySelector('[data-list-linked-overlay] [data-number="2"] .list-panel'))
""")
            self.assertIs(self.title_eval(browser, """
 (() => {
  const row=document.querySelector('[data-list-linked-overlay] [data-number="2"]');
  return recordIsOpen(row) && !row.querySelector('[data-edit-title]');
 })()
"""), True)
        self.assertEqual(the_list.load(MORTY.id, item.id), item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_title_box_fills_the_space_to_its_left(self) -> None:
        _ = self.add("Review the Studio title box width", number=1)
        reach = """
(() => {
 const row=titleRow(1),cell=row.querySelector('[data-label="Item"]'),owner=row.querySelector('[data-label="#"]').nextElementSibling;
 const input=cell.querySelector('[data-title-editor] input').getBoundingClientRect(),box=cell.getBoundingClientRect();
 const pad=parseFloat(getComputedStyle(cell).paddingLeft),end=box.right-parseFloat(getComputedStyle(cell).paddingRight);
 return {fromOwner:Math.round(input.left-(owner.getBoundingClientRect().left+pad)),toEnd:Math.round(end-input.right),
         inCell:input.left>=box.left && input.right<=box.right};
})()
"""
        with self.studio_title_browser() as browser:
            _ = self.title_eval(browser, "titleRow(1).querySelector('.list-toggle').click()")
            _ = self.title_eval(browser, "titleRow(1).querySelector('[data-edit-title]').click()")
            wide = cast(dict[str, object], self.title_eval(browser, reach))
            self.assertEqual((wide["fromOwner"], wide["toEnd"], wide["inCell"]), (0, 0, False), wide)
            _ = browser.command("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True,
            }, browser.session)
            self.assertIs(self.title_eval(browser, """
new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))
"""), True)
            narrow = cast(dict[str, object], self.title_eval(browser, reach))
            self.assertIs(narrow["inCell"], True, narrow)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_title_drag_selects_part_and_keeps_the_item_open(self) -> None:
        item = self.add("Select this Studio title with a drag", number=1)
        # Points at the caret before "Studio", before "title", and outside the box on the State cell.
        points = """
(() => {
 const row=titleRow(1),field=row.querySelector('[data-title-editor] input'),input=field.getBoundingClientRect();
 const state=row.querySelector('[data-label="State"]').getBoundingClientRect();
 const ctx=document.createElement('canvas').getContext('2d');ctx.font=getComputedStyle(field).font;
 const x=text=>input.left+parseFloat(getComputedStyle(field).paddingLeft)+ctx.measureText(text).width+1,y=input.top+input.height/2;
 return {start:[x('Select this '),y],inside:[x('Select this Studio '),y],out:[state.left+state.width/2,y],
         row:[state.left+state.width/2,state.top+8]};
})()
"""
        selection = """
(() => {
 const field=titleRow(1).querySelector('[data-title-editor] input');
 return {open:recordIsOpen(titleRow(1)) && !titleRow(1).querySelector('[data-title-editor]').hidden,
         text:field ? field.value.slice(field.selectionStart,field.selectionEnd) : null};
})()
"""
        with self.studio_title_browser() as browser:
            _ = self.title_eval(browser, "titleRow(1).querySelector('.list-toggle').click()")
            _ = self.title_eval(browser, "titleRow(1).querySelector('[data-edit-title]').click()")
            at = cast(dict[str, list[float]], self.title_eval(browser, points))
            self.assertEqual(self.title_eval(browser, """
(() => {
 const field=titleRow(1).querySelector('[data-title-editor] input');
 return [document.activeElement===field,field.selectionStart,field.selectionEnd,field.value.length];
})()
"""), [True, 36, 36, 36])
            for end, selected in (("inside", "Studio "), ("out", "Studio title with a drag")):
                with self.subTest(end=end):
                    # The first drag follows the pencil at once; a later one starts with a click off the selection.
                    if end == "out":
                        self.title_mouse(browser, "mousePressed", at["start"])
                        self.title_mouse(browser, "mouseReleased", at["start"])
                    self.title_mouse(browser, "mousePressed", at["start"])
                    self.title_mouse(browser, "mouseMoved", at[end])
                    self.title_mouse(browser, "mouseReleased", at[end])
                    self.assertEqual(self.title_eval(browser, selection), {"open": True, "text": selected})
            self.title_mouse(browser, "mousePressed", at["row"])
            self.title_mouse(browser, "mouseReleased", at["row"])
            self.assertIs(self.title_eval(browser, "!recordIsOpen(titleRow(1))"), True)
        self.assertEqual(the_list.load(MORTY.id, item.id), item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_saves_title_and_undo_restores_it(self) -> None:
        _ = self.studio_avatars(MORTY.id)
        item = self.add("Review Studio labels", number=1)
        other = self.add("Review the second title", number=2)
        revised = "Save Studio labels"
        with self.studio_title_browser() as browser:
            _ = self.title_eval(browser, f"""
 document.querySelector('[data-filter-row="producer"] [data-filter-value="staff:{MORTY.id}"]').click();
 titleRow(1).querySelector('.list-toggle').click();
 titleRow(1).querySelector('[data-edit-title]').click();
 titleRow(1).querySelector('[name="title"]').value='';
""")
            _ = self.title_eval(browser, "titleWait(()=>recordDetails(titleRow(1)).querySelector('[data-feedback-form]'))")
            self.title_key(browser, "Enter")
            self.assertEqual(self.title_eval(browser,
                "titleRow(1).querySelector('[data-title-error]:not([hidden])')?.textContent"), "Enter a title.")
            self.assertEqual(the_list.load(MORTY.id, item.id), item)
            self.title_key(browser, "Escape")
            undo = "document.querySelector('[aria-label=\"Undo title change\"]')"
            for submit, action, label in (
                ("Enter", "top", "Clear top priority"),
                ("Save", "clear-top", "Make top priority"),
            ):
                with self.subTest(submit=submit, action=action):
                    self.assertEqual(self.title_eval(browser, f"""
(() => {{
 const row=titleRow(1),toggle=row.querySelector('.list-toggle');
 const button=row.querySelector('[data-feedback-form] button[value="{action}"]');
 window.priorityPage=document.querySelector('[data-list]');
 button.click();
 const band=priorityPage.querySelector('[data-top-band="staff:{MORTY.id}"] .list-top-link');
 const visibleBand=band ?? priorityPage.querySelector('[data-top-band="none"]');
 const preview=[Boolean(row.querySelector('.list-top-mark')),button.textContent,
  Boolean(visibleBand.getClientRects().length),band?.textContent ?? ''];
 toggle.click();
 preview.push(Boolean(row.querySelector('.list-top-mark')));
 toggle.click();
 return preview;
}})()
"""), [action == "top", label, True, f"#1 {item.title}" if action == "top" else "", action == "top"])
                    _ = self.title_eval(browser, """
 titleWait(()=>!priorityPage.isConnected && recordIsOpen(titleRow(1)) &&
               titleRow(1).querySelector('[data-edit-title]') &&
               recordDetails(titleRow(1)).querySelector('[data-feedback-form]'))
""")
                    _ = self.title_eval(browser, """
 titleRow(1).querySelector('[data-edit-title]').click();
 titleRow(1).querySelector('[name="title"]').select();
""")
                    _ = browser.command("Input.insertText", {"text": revised}, browser.session)
                    _ = self.title_eval(browser, """
(() => {
 const header=titleRow(1).querySelector('.list-row');
 window.savedTitleRow=null;
 const observer=new MutationObserver(()=>{
  const row=titleRow(1);
  if(row.querySelector('.list-row')===header) return;
  observer.disconnect();
  const detail=row.querySelector('[data-detail]');
  const transform=getComputedStyle(row.querySelector('.list-chevron')).transform;
  const caret=new DOMMatrixReadOnly(transform==='none' ? undefined : transform);
  window.savedTitleRow=[recordIsOpen(row),detail.getClientRects().length>0,caret.b];
 });
 observer.observe(document.body,{childList:true,subtree:true});
})()
""")
                    if submit == "Enter":
                        self.title_key(browser, "Enter")
                    else:
                        _ = self.title_eval(browser,
                            "titleRow(1).querySelector('[data-title-editor] button[type=submit]').click()")
                    _ = self.title_eval(browser, f"titleWait(()=>{undo} && savedTitleRow)")
                    self.assertEqual(self.title_eval(browser, "titleText(1)"), revised)
                    saved_row = self.title_eval(browser, "savedTitleRow")
                    if submit == "Enter":
                        self.assertEqual(self.title_eval(browser, """
(() => {
 const pencil=titleRow(1).querySelector('[data-edit-title]');
 const style=getComputedStyle(pencil);
 return [pencil.matches(':focus-visible'),style.outlineStyle,
         parseFloat(style.outlineWidth)+parseFloat(style.outlineOffset)];
})()
"""), [True, "solid", 0])
                    self.assertEqual(self.title_eval(browser, f"""
(() => {{
 const notice={undo}.parentElement;
 return [notice.parentElement.id,getComputedStyle(notice.parentElement).position,
         notice.classList.contains('list-action-notice'),notice.getAnimations()[0].effect.getKeyframes().at(-1).opacity];
}})()
"""), ["list-tag-notices", "fixed", True, "0"])
                    saved = the_list.load(MORTY.id, item.id)
                    self.assertEqual(saved.title, revised)
                    self.assertEqual(saved.log[-1].source, "nate")
                    self.assertEqual(saved.log[-1].what, the_list.FieldChange("Updated", {"title": revised}))
                    _ = self.title_eval(browser, f"{undo}.click()")
                    _ = self.title_eval(browser, """
 titleWait(()=>titleText(1)==='Review Studio labels' &&
               !document.querySelector('[aria-label="Undo title change"]'))
""")
                    self.assertEqual(saved_row, [True, True, 1])
            _ = self.title_eval(browser, """
 titleRow(2).querySelector('.list-toggle').click();
 titleRow(2).querySelector('[data-edit-title]').click();
 titleRow(2).querySelector('[name="title"]').select();
""")
            for action, control, expected in (
                ("cancel", "[data-cancel-title]", other.title),
                ("save", "[data-title-editor] [type=submit]", "Save the second title"),
            ):
                with self.subTest(row=other.number, action=action):
                    _ = self.title_eval(browser, "titleRow(2).querySelector('[name=title]').value='Save the second title'")
                    _ = self.title_eval(browser, f"""
 titleRow(2).querySelector('{control}').click();
 titleWait(()=>titleText(2)==={json.dumps(expected)} && titleRow(2).querySelector('[data-title-editor]').hidden);
""")
                    self.assertEqual(the_list.load(MORTY.id, other.id).title, expected)
                    self.assertEqual(the_list.load(MORTY.id, item.id).title, item.title)
                    if action == "cancel":
                        _ = self.title_eval(browser, "titleRow(2).querySelector('[data-edit-title]').click()")
        restored = the_list.load(MORTY.id, item.id)
        self.assertEqual(restored.title, item.title)
        self.assertEqual(restored.log[-1].source, "nate")
        self.assertEqual(restored.log[-1].what, the_list.FieldChange("Updated", {"title": item.title}))

    def test_studio_shows_the_sequence_the_order_and_the_items_each_item_waits_for(self) -> None:
        first = self.add("Ship the store", the_list.ItemState.DELIVERED, number=1)
        _ = self.add("Write the reader", number=2)
        middle = self.add("Show the sequence", the_list.ItemState.NEW, number=3)
        last = self.add("Check the phone layout", the_list.ItemState.NEW, number=4)
        _ = self.add("Keep a note", number=5)
        self.add_after(middle, 1, 2, related=(5,))
        self.add_after(last, 1, 2)
        middle = the_list.update(MORTY.id, middle.id, {"start_delay_hours": 1}, source="morty")
        _ = the_list.update(MORTY.id, last.id, {"start_delay_hours": 1}, source="morty")
        for entry, current in ((first, 1), (middle, 2)):
            with self.subTest(current=entry.number):
                sequence = sequence_section(self.render_sequence_detail(entry))
                self.assertEqual(sequence_numbers(sequence), [[1, 2], [3, 4] if current == 1 else [3, 4, 5]])
                heading = sequence.find("h3")
                assert heading is not None
                self.assertEqual("".join(heading.itertext()), f"Sequence · step {current} of 2")
                self.assertEqual(sequence.findtext("p"), list_page.SEQUENCE_NOTE)
                self.assertEqual([step.text for step in sequence.findall("ol/li/span/span[@data-step-number]")], ["1", "2"])
                self.assertEqual([item.get("data-sequence-number") for item in sequence.findall(
                    "ol/li/ol/li[@aria-current='true']")], [str(entry.number)])
                self.assertEqual([line.text for line in sequence.findall(
                    "ol/li/ol/li/div[@class='sequence-start']/small[@data-list-waits]")],
                    ["Starts 1 hour after item 2 is complete"] * (2 if current == 1 else 1))
                control = sequence.find("ol/li/ol/li/div[@data-start-delay]")
                if current == 2:
                    assert control is not None
                    self.assertEqual(control.findtext("span"), "Starts")
                    self.assertEqual(control.findall("span")[-1].text, "after item 2")
                    self.assertEqual(control.findtext("select/option[@selected]"), "1 hour later")
                    self.assertEqual([(option.get("value"), option.text, option.get("selected"))
                                      for option in control.findall("select/option")], [
                        ("0", "At once", None), ("1", "1 hour later", "selected"), ("24", "1 day later", None),
                        ("48", "2 days later", None), ("168", "1 week later", None), ("custom", "Custom", None)])
                    custom = control.find("span[@data-start-delay-custom]")
                    assert custom is not None
                    self.assertIn("hidden", custom.attrib)
                    self.assertIsNotNone(custom.find("input[@data-start-delay-count]"))
                    self.assertEqual([option.text for option in custom.findall("select/option")],
                                     ["hours", "days", "weeks"])
                else:
                    self.assertIsNone(control)

    def test_a_start_delay_shows_its_wait_before_and_after_the_clock_starts(self) -> None:
        """List 1126: the row names the wait while the item is Blocked, and where the start time comes from after."""
        before = self.add("Ship the store", number=1)
        waiting = self.add("Review the limits", number=2)
        self.add_after(waiting, 1)
        _ = the_list.update(MORTY.id, waiting.id, {"start_delay_hours": 72}, source="morty")
        root = self.root / "reviews"

        def panel() -> str:
            markup = self.render_card_fixture(root, include_counts=False).decode()
            return markup.split('data-number="2"', 1)[1].split('</tbody>', 1)[0]

        blocked = panel()
        self.assertIn('<small data-list-waits>Starts 3 days after item 1 is complete</small>',
                      blocked.split('</tr>', 1)[0])
        self.assertIn('<option value="custom" selected="selected">Custom</option>', blocked)
        self.assertIn('<span class="start-delay-custom" data-start-delay-custom=""><input type="number" min="1" step="1"'
                      + ' inputmode="numeric" value="3"', blocked)
        self.assertIn('<option value="24" selected="selected">days</option>', blocked)
        _ = the_list.update(MORTY.id, before.id, {"state": the_list.ItemState.DELIVERED}, source="morty")
        self.assertIs(the_list.load(MORTY.id, waiting.id).state, the_list.ItemState.SCHEDULED)
        row = panel().split('</tr>', 1)[0]
        self.assertNotIn('data-list-waits', row)
        self.assertIn('<small data-scheduled-note>Starts ', row)
        self.assertIn('<small data-start-delay-note>3 days after item 1</small>', row)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_sequence_start_delay_writes_from_this_item(self) -> None:
        _ = self.add("Write the reader", number=2)
        source = self.add("Show the sequence", number=3, evidence="")
        self.add_after(source, 2)
        self.check_list_browser_actions(r'''
 const detail=()=>recordDetails(row());
 const stateBox=()=>row().querySelector('.list-row [data-label="State"]');
 const pills=()=>[...stateBox().querySelectorAll('.list-state')].map(pill=>pill.textContent).join();
 check(row().dataset.state==='Working' && pills()==='Blocked','The State box shows only Blocked.');
 check(detail().querySelector('[data-sequence-number="2"] .list-state')?.textContent==='Working',
  'The Sequence shows Working for the linked blocker.');
 check(stateBox().querySelector('[data-list-waits]')?.textContent==='Waits for item 2','The row names the blocker.');
 const choice=()=>detail().querySelector('[data-start-delay-choice]');
 check(choice().closest('[aria-current="true"]') && choice().value==='0','This item has the delay control.');
 choice().value='1';choice().dispatchEvent(new Event('change',{bubbles:true}));
 await wait(()=>detail().querySelector('[data-start-delay="1"]') && choice().value==='1');
 check(detail().querySelector('[data-start-delay="1"]').textContent.endsWith('after item 2'),
       'The saved wait names the same item.');
''', open_number=source.number)
        saved = the_list.load(MORTY.id, source.id)
        self.assertEqual((saved.state, saved.marks, saved.related_to, saved.start_delay_hours),
                         (source.state, {the_list.ItemMark.BLOCKED}, (), 1))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_snapshot_removes_the_last_link_after_an_action(self) -> None:
        target = self.add("Check the linked item", number=1)
        source = self.add("Check the links", number=2)
        source = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        source = the_list.update(MORTY.id, source.id, {"related_to": ()}, source="morty")
        _, action = list_page.save_action(root, urlencode(self.fields(source, "read")),
                                          include_detail=True, top_priority=list_page.TopPriority.SHOWN)
        assert action is not None
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r'''
 const linked=()=>recordDetails(row).querySelector('[data-linked-items]');
 check(linked()?.querySelector('[data-sequence-number="1"] .sequence-title')?.textContent==='Check the linked item',
  'The first snapshot shows the link.');
 row.closest('[data-list]').dataset.undoEnabled='false';
 const fetchAction=window.fetch;
 let releasePage,requestPage;
 const requested=new Promise(resolve=>{requestPage=resolve;});
 window.fetch=(path,options)=>options.method==='POST' ? fetchAction(path,options) : new Promise(resolve=>{
  releasePage=()=>resolve(new Response(FRESH_PAGE));requestPage();
 });
 submit('read');finishPost(ACTION_RESULT);
 await requested;
 check(row.dataset.unread==='false' && linked(),'The action keeps the previous link until the full snapshot.');
 const before=row.closest('[data-list]');
 const refreshed=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{if(!before.isConnected){observer.disconnect();resolve();}});
  observer.observe(before.parentElement,{childList:true});
 });
 releasePage();await refreshed;
 check(recordIsOpen(row) && !linked(),'The full snapshot removes the last related link.');
'''.replace('FRESH_PAGE', json.dumps(fresh).replace('</', '<\\/'))
        self.browser_action_sequence(steps.replace('ACTION_RESULT', json.dumps(action).replace('</', '<\\/')),
                                     reduced_motion=True, add_item=False, markup=initial, open_number=2)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_deep_links_open_in_view(self) -> None:
        for number in range(1, 41):
            _ = self.add(f"Open item {number}", number=number)
        closed = self.add("Closed item", number=41)
        _ = the_list.close(MORTY.id, closed.id, "The check passed.", source="nate")
        with (patch.object(settings_page, "studio_shows_closed", return_value=False),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 check(row(40).getBoundingClientRect().top>=innerHeight,'The target starts below the viewport.');
 check(!recordIsOpen(row(40)) && !row(41),'The home page leaves both target cards closed.');
""")
            for number, reveal in ((40, ""), (41, "&reveal=1")):
                place = studio_page.PAGE_PATH + list_page.item_link(MORTY.id, number) + reveal
                for address in (place, "/console/?" + urlencode({"page": "studio", "at.studio": place})):
                    with self.subTest(address=address):
                        self.chrome().navigate("about:blank")
                        self.chrome().navigate(origin + address)
                        self.studio_review_check(r"""
 const frame=document.querySelector('iframe[data-console-page="studio"]');
 const view=frame?.contentWindow ?? window;
 const target=()=>view.document.querySelector('[data-list-item][data-number="TARGET_NUMBER"]');
 const isOpen=()=>target()?.querySelector('.list-toggle').getAttribute('aria-expanded')==='true' &&
  target().querySelector('.list-panel');
 const deadline=performance.now()+4000;
 while(!isOpen() && performance.now()<deadline) await paint();
 await paint();
 const bounds=target()?.querySelector('.list-row').getBoundingClientRect();
 const header=target()?.closest('table')?.tHead?.getBoundingClientRect();
 check(isOpen(),'The target card opens.');
 check(bounds?.height>0 && bounds.top>=Math.max(0,header?.bottom ?? 0) && bounds.bottom<=view.innerHeight,
  'The target row is in view. Scroll '+view.scrollY+', row '+bounds?.top+'.');
 const key='TARGET_KEY';
 const item=place=>new URLSearchParams(new URL(place,location.href).hash.slice(1)).get('item');
 check(item(view.location.href)===key,'The Studio place contains the target.');
 if(frame){
  const saved=new URL(location.href).searchParams.get('at.studio');
  check(saved && item(saved)===key,'The Console records the Studio place.');
 }
""".replace("TARGET_NUMBER", str(number)).replace("TARGET_KEY", f"{MORTY.id}/L{number}"))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_closed_link_opens_its_closed_target_on_demand(self) -> None:
        leaf = self.add("Check the last result", number=1)
        middle = self.add("Check the middle result", number=2)
        source = self.add("Check the first result", number=3)
        _ = the_list.update(MORTY.id, middle.id, {"related_to": (leaf.number,)}, source="morty")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (middle.number,)}, source="morty")
        _ = the_list.close(MORTY.id, leaf.id, "The leaf log is complete.", source="morty")
        _ = the_list.close(MORTY.id, middle.id, "The middle log is complete.", source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const closedReads=[];
 const fetchPage=window.fetch;
 window.fetch=(path,options)=>{
  const query=new URL(path,location.href).searchParams;
  if(query.get('detail')==='1') closedReads.push(query.get('item').split('/')[1]);
  return fetchPage(path,options);
 };
 const [leaf,middle,source]=[row(1),row(2),row(3)];
 check(!closedReads.length && !recordDetails(middle).querySelector('.list-log') &&
  !recordDetails(leaf).querySelector('.list-log'),'The snapshot keeps the Closed summaries without either log.');
 source.querySelector('.list-toggle').click();
 const middleLink=()=>recordDetails(source).querySelector('[data-sequence-number="2"] [data-list-linked-card]');
 await until(middleLink);
 closedReads.length=0;
 middleLink().click();
 const opened=()=>dialog.querySelector('[data-list-item]');
 await until(()=>recordDetails(opened())?.querySelector('.list-log'));
 const middleDetail=recordDetails(opened()),link=middleDetail.querySelector('[data-sequence-number="1"] [data-list-linked-card]');
 check(closedReads.join()==='L2' && middleDetail.textContent.includes('The middle log is complete.') &&
  !middleDetail.querySelector('[data-feedback-form]'),'Opening the middle item reads only its read-only detail.');
 check(link?.textContent==='#1' && link.closest('li')?.querySelector('.sequence-title')?.textContent==='Check the last result' &&
  link.closest('li')?.querySelector('.list-state')?.textContent==='Closed','The middle item shows the Closed target and its title.');
 const linkStyle=getComputedStyle(link),sourceLinkStyle=getComputedStyle(recordDetails(source).querySelector('[data-list-linked-card]'));
 check(link!==document.activeElement && linkStyle.color===sourceLinkStyle.color &&
  linkStyle.textDecorationLine===sourceLinkStyle.textDecorationLine,
  'The unfocused overlay link keeps the link color and decoration of the original box.');
 link.click();await until(()=>recordDetails(opened())?.querySelector('.list-log'));
 check(opened().dataset.number==='1' && recordDetails(opened()).textContent.includes('The leaf log is complete.') &&
  !recordDetails(opened()).querySelector('[data-feedback-form]') && closedReads.join()==='L2,L1','The target replaces the overlay item.');
 check(recordIsOpen(source) && !recordIsOpen(leaf) && !recordIsOpen(middle),'The Studio keeps the original row open.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_switch_off_hides_closed_items_and_a_link_still_opens_one(self) -> None:
        middle = self.add("Check the middle result", number=1)
        source = self.add("Check the first result", number=2)
        prose_target = self.add("Check the prose result", number=3)
        _ = the_list.update(MORTY.id, source.id, {
            "related_to": (middle.number,), "description": "Compare item 3.",
        }, source="morty")
        _ = the_list.close(MORTY.id, middle.id, "The middle log is complete.", source="morty")
        _ = the_list.close(MORTY.id, prose_target.id, "The prose log is complete.", source="morty")
        # Item 1009: the Settings switch is off by default.
        with (patch.object(settings_page, "studio_shows_closed", return_value=False),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const [middle,source]=[row(1),row(2)];
 check(!document.querySelector('#filter-show-closed'),'The switch off removes the Closed chip.');
 check(middle.hidden && !source.hidden &&
  document.querySelector('[data-list-count]').textContent.startsWith('1 of 1 items shown'),
  'The switch off hides the closed item and does not count it.');
 source.querySelector('.list-toggle').click();
 await until(()=>recordDetails(source).querySelector('[data-sequence] [data-list-linked-card]'));
 recordDetails(source).querySelector('[data-sequence] [data-list-linked-card]').click();
 const opened=()=>dialog.querySelector('[data-list-item]');
 await until(()=>recordDetails(opened())?.querySelector('.list-log'));
 check(opened().dataset.number==='1' && recordDetails(opened()).textContent.includes('The middle log is complete.'),
  'A link in an open item still opens the closed item.');
 close();
 check(!row(3),'The page has not loaded the closed item named only in prose.');
 recordDetails(row(2)).querySelector('[data-description-text] a').click();
 const overlay=dialog.querySelector('[data-list-linked-overlay]');
 await until(()=>opened()?.dataset.number==='3' || overlay.querySelector('[role=status]')?.textContent!=='Loading the item…');
 check(opened()?.dataset.number==='3','The prose link opens the closed item in the dialog.');
 if(opened()){
  const detail=await readyDetail(opened());
  check(detail.textContent.includes('The prose log is complete.'),'The dialog shows the closed item details.');
 }
 check(recordIsOpen(row(2)) && !document.querySelector('[data-list] [data-number="3"]'),
  'The source stays open and the closed row stays hidden.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_overlay_replaces_the_item_and_escape_restores_focus(self) -> None:
        source = self.linked_overlay_fixture()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#" + urlencode({"show": "working", "q": "Studio result", "item": source.key}))
            self.studio_review_check(r"""
 const original=row(18),search=document.querySelector('#list-search');
 await readyDetail(original);
 const link=recordDetails(original).querySelector('[data-sequence-number="2"] [data-list-linked-card]');
 link.scrollIntoView({block:'center',behavior:'instant'});
 await paint();
 const place=location.href,top=scrollY,historySize=history.length,searchWords=search.value;
 const show=document.querySelector('[data-filter-row="show"] [aria-pressed="true"]');
 const openingForm=recordDetails(original).querySelector('[data-feedback-form]');
 const fetchPage=window.fetch;
 const detailReads=[];
 let snapshotReads=0;
 window.fetch=(path,options)=>{
  const query=new URL(path,location.href).searchParams;
  if(query.get('detail')==='1') detailReads.push(query.get('item').split('/')[1]);
  else if(!query.size) snapshotReads++;
  return fetchPage(path,options);
 };
 link.focus({preventScroll:true});link.click();
 const opened=()=>dialog.querySelector('[data-list-item]');
 check(dialog.open && opened()?.dataset.number==='2','The link opens the item in the shared window.');
 check(row(2).hidden && !recordIsOpen(row(2)),'The overlay can open a row outside the filter.');
 await readyDetail(opened());
 check(recordDetails(opened()).querySelector('[data-feedback-form]').elements.id.value==='L2',
  'The overlay has the same action form as the row.');
 recordDetails(opened()).querySelector('[data-list-linked-card]').click();
 check(document.querySelectorAll('dialog[open]').length===1 && opened()?.dataset.number==='1',
  'The second link replaces the item in the same window.');
 await readyDetail(opened());
 check(snapshotReads===0 && detailReads.join()==='L2,L1','Each open reads only its own detail.');
 dialog.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 check(!dialog.open && !opened(),'Escape closes the window without a back step.');
 check(document.activeElement===link && recordIsOpen(original),'Escape returns focus to the first link.');
 check(location.href===place && history.length===historySize,'The URL and history stay the same.');
 check(top>0 && scrollY===top && search.value===searchWords && searchWords==='Studio result' &&
  show.getAttribute('aria-pressed')==='true','Scroll and filters stay the same.');
 check(openingForm.isConnected,'The original form stays in place.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_overlay_clear_refreshes_the_form_and_keeps_the_draft(self) -> None:
        source = self.linked_overlay_fixture()
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(2))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#" + urlencode({"item": source.key}))
            self.studio_review_check(r"""
 const original=row(18),words='Keep the draft while Clear saves.';
 await readyDetail(original);
 recordDetails(original).querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const opened=()=>dialog.querySelector('[data-list-item]');
 const form=()=>recordDetails(opened()).querySelector('[data-feedback-form]');
 await until(form);
 const initial=form();
 initial.elements.words.value=words;
 initial.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 initial.querySelector('[value="clear-top"]').click();
 await until(()=>form().querySelector('[value="top"]:enabled'));
 check(dialog.open && opened().dataset.number==='2','Clear keeps the linked item open.');
 check(form().elements.words.value===words,'The new form keeps the draft.');
 check(!opened().querySelector('.list-top-mark') && !row(2).querySelector('.list-top-mark'),
  'Clear removes both priority flags.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_overlay_close_handles_missing_item_and_returns_focus(self) -> None:
        _ = self.linked_overlay_fixture()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(18));
 const link=detail.querySelector('[data-sequence-number="2"] [data-list-linked-card]');
 link.click();
 await until(()=>dialog.querySelector('[data-list-linked-card]'));
 dialog.querySelector('[data-list-linked-card]:last-of-type[href$="L99"]').click();
 check(dialog.open && dialog.querySelector('[data-list-linked-overlay] [role="status"]')?.textContent===
  'Item #99 is not on the List','An unavailable item shows the normal notice.');
 close();
 check(!dialog.open && document.activeElement===link && recordIsOpen(row(18)),
  'Close restores the original link and leaves its row open.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_overlay_submits_the_target_form(self) -> None:
        target = self.add("Check the linked result", number=1)
        source = self.add("Read the first result", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        self.browser_action_sequence(r"""
 const original=recordDetails(row).querySelector('[data-feedback-form]');
 recordDetails(row).querySelector('[data-list-linked-card]').click();
 const dialog=document.querySelector('[data-list-review-dialog]');
 const item=dialog.querySelector('[data-list-item]');
 const target=recordDetails(item).querySelector('[data-feedback-form]');
 target.elements.words.value='The linked result is ready.';
 target.elements.words.dispatchEvent(new Event('input'));
 target.querySelector('[value="tell"]').click();
 const request=requests.at(-1);
 check(request?.get('id')==='L1' && request?.get('words')==='The linked result is ready.',
  'The overlay sends the linked item and its words.');
 finishPost({item_state:'Working',unread:'false'});
 await flush();
 check(dialog.open && recordIsOpen(row) && original.elements.words.value==='',
  'Saving the linked item keeps the original form and row in place.');
""", add_item=False, reduced_motion=True, open_number=2)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_overlay_receives_deferred_review_content(self) -> None:
        target = self.add("Check the linked result", number=1)
        target = the_list.link(MORTY.id, target.id, ("sdlc/C1",), source="morty")
        source = self.add("Read the first result", number=2)
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        key = list_page.ListRecord(MORTY.id, target).key
        counts = (f'<template data-list-review-key="{key}" data-list-review-version="{list_page.review_version(target)}">'
                  '<span data-list-review-summary>1 change for you</span>'
                  '<div data-list-review-links><a href="/console/?page=review">sdlc/C1</a></div></template>')
        markup = self.render_card_fixture(self.root / "reviews", defer_counts=True,
                                  review_records=list_page.LinkedReviewRead.AFTER_RENDER).decode()
        setup = """<script>
let sendCounts;
window.fetch=()=>new Promise(resolve=>{
 sendCounts=()=>resolve({ok:true,text:async()=>COUNTS});
});
</script>""".replace("COUNTS", json.dumps(counts))
        self.browser_actions(markup, setup, r"""
<script>
(async()=>{
 const failures=[],check=(value,message)=>{if(!value) failures.push(message);};
 try{
  const row=number=>document.querySelector('[data-list-item][data-number="'+number+'"]');
  row(2).querySelector('.list-toggle').click();
  recordDetails(row(2)).querySelector('[data-list-linked-card]').click();
  const overlay=document.querySelector('[data-list-linked-overlay] [data-list-item]');
  const words=recordDetails(overlay).querySelector('[data-feedback-form] textarea');
  words.value='Keep these words.';words.dispatchEvent(new Event('input'));
  check(overlay.dataset.listReviewVersion===row(1).dataset.listReviewVersion,'The overlay starts with the same revision.');
  sendCounts();
  await new Promise(resolve=>setTimeout(resolve,0));
  for(const item of [row(1),overlay]){
   check(item.querySelector('[data-list-review-summary]').textContent==='1 change for you','The summary updates.');
   check(recordDetails(item).querySelector('[data-list-review-links] a')?.textContent==='sdlc/C1','The Review link updates.');
  }
  check(recordDetails(overlay).querySelector('[data-feedback-form] textarea')===words && words.value==='Keep these words.',
   'The overlay keeps the draft.');
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');result.id='probe-results';
 result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_tab_filters_the_rows_to_its_producer(self) -> None:
        _ = self.fixture_items()
        _ = self.studio_avatars(DWIGHT.id)
        self.browser_row_expansion(r'''
 const tab=chip('producer','staff:'+DWIGHT);
 check(tab.closest('.studio-tabs') && tab.querySelector('img[data-keep-src]'),'The producer filter is a picture tab.');
 const others=rows.filter(row=>!row.hidden && row.dataset.producer!==DWIGHT);
 tab.click();
 const shown=rows.filter(row=>!row.hidden);
 check(shown.length && shown.every(row=>row.dataset.producer===DWIGHT),'The tab shows only its producer rows.');
 check(new URLSearchParams(location.hash.slice(1)).get('producer')===DWIGHT,'The fragment names the producer.');
 chip('producer','all').click();
 check(others.length && others.every(row=>!row.hidden),'All shows the other producer rows again.');
 const initial=chip('producer','staff:'+MORTY);
 check(initial.querySelector('.studio-initial[aria-hidden="true"]'),'A producer without a picture shows the initial.');
 initial.click();
 check(JSON.stringify(activeChipLabels(document,'[data-filter-row="producer"] [aria-pressed="true"]'))
  ==='["Producer: morty"]','The filter label omits the initial.');
'''.replace('DWIGHT', json.dumps(DWIGHT.id)).replace('MORTY', json.dumps(MORTY.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_studio_refresh_keeps_the_pictures_and_updates_the_tab_counts(self) -> None:
        _ = self.add("Test List item retries", number=1)
        avatars = self.studio_avatars(DWIGHT.id)
        for folder in ("all", DWIGHT.id):
            for size in studio_page.SIZES:
                _ = (avatars / folder / f"02-{size}.webp").write_bytes(b"RIFF")

        def page(render_seconds: str) -> str:
            return re.sub(r'data-render-seconds="[^"]+"', f'data-render-seconds="{render_seconds}"',
                          self.render_card_fixture(self.root / "reviews", include_counts=False).decode(), count=1)

        with patch.object(studio_page, "choice", side_effect=min):
            initial = page("0.20").replace("<head>", f"<head><script>Date.now=()=>{NOW.timestamp() * 1000};</script>", 1)
            initial = initial.replace("data-page-facts ", 'data-page-facts data-studio-etag="W/&quot;first&quot;" ', 1)
        added = self.add("A new item for dwight", number=2)
        _ = the_list.update(MORTY.id, added.id, {"producer": DWIGHT.id}, source="morty")
        with patch.object(studio_page, "choice", side_effect=max):
            fresh = page("0.76").replace("data-page-facts ", 'data-page-facts data-studio-etag="W/&quot;next&quot;" ', 1)
        self.assertIn(f'src="{studio_page.AVATAR_PATH}/{DWIGHT.id}/02-128.webp"', fresh)
        steps = r'''
 const tab=value=>document.querySelector('[data-filter-row="producer"] [data-filter-value="'+value+'"]');
 const values=['all','staff:'+DWIGHT];
 const pictures=()=>JSON.stringify(values.map(value=>{
  const picture=tab(value).querySelector('img');
  return [picture.getAttribute('src'),picture.getAttribute('srcset')];
 }));
 const shown=pictures();
 const frozen=document.querySelector('.page-top');
 const status=frozen.querySelector('[data-page-status]');
 const renderTime=status.querySelector('[data-status-render]');
 check(!renderTime.hidden && renderTime.textContent==='render 0.20 s','The first status shows its render time.');
 check(shown.includes('/01-128.webp') && !shown.includes('/02-'),'The first render shows picture 01.');
 check(tab('staff:'+DWIGHT).dataset.filterCount==='0' && tab('all').dataset.filterCount==='1',
  'The first render counts one item.');
 const fetchPage=window.fetch;
 const requestedVersions=[];
 let unchanged=false;
 window.fetch=(path,options)=>{
  if(path===location.pathname){
   const tag=new Headers(options.headers).get('If-None-Match');
   requestedVersions.push(tag);
   if(unchanged) return Promise.resolve(new Response(null,{status:304,headers:{ETag:tag}}));
  }
  return fetchPage(path,options);
 };
 const refreshPage=async()=>{
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
 };
 refreshMarkup=INITIAL_PAGE;
 await refreshPage();
 check(requestedVersions[0]===null,'The first refresh requests a full page.');
 const originalTable=document.querySelector('[data-list]'),originalRow=originalTable.querySelector('[data-number="1"]');
 Date.now=()=>Number(status.dataset.readAt)*1000+65000;
 unchanged=true;
 await refreshPage();
 check(requestedVersions[1]==='W/"first"','The next refresh sends the version of the full response.');
 check(originalTable===document.querySelector('[data-list]') && document.querySelector('[data-number="1"]')===originalRow,
  'An unchanged refresh keeps the displayed rows.');
 check(status.dataset.state==='Live' && status.querySelector('[data-status-age]').textContent==='1 min ago' &&
  renderTime.textContent==='render 0.20 s','The successful read keeps the original data time and the status live.');
 unchanged=false;
 const search=document.querySelector('#list-search');
 search.focus();search.value='item';search.dispatchEvent(new Event('input'));
 search.setSelectionRange(1,3);
 refreshMarkup=FRESH_PAGE;
 await refreshPage();
 check(document.querySelector('[data-number="2"]'),'The refresh shows the new row.');
 check(frozen===document.querySelector('.page-top') && frozen.contains(status) && !renderTime.hidden &&
  renderTime.textContent==='render 0.76 s','The retained status displays the fresh render time.');
 check(pictures()===shown,'The refresh keeps each picture src and srcset on screen.');
 const refreshedSearch=document.querySelector('#list-search');
 check(document.activeElement===refreshedSearch && refreshedSearch.value==='item' &&
  refreshedSearch.selectionStart===1 && refreshedSearch.selectionEnd===3,
  'The refresh keeps the Search words, focus and selection.');
 check(tab('staff:'+DWIGHT).dataset.filterCount==='1' && tab('staff:'+DWIGHT).querySelector('b').textContent==='1'
  && tab('all').dataset.filterCount==='2','The refresh updates the tab counts.');
 unchanged=true;
 await refreshPage();
 check(requestedVersions.at(-1)==='W/"next"','The next refresh sends the version of the new rows.');
'''.replace('DWIGHT', json.dumps(DWIGHT.id)).replace('INITIAL_PAGE', json.dumps(initial).replace('</', '<\\/')).replace(
            'FRESH_PAGE', json.dumps(fresh).replace('</', '<\\/'))
        self.browser_action_sequence(steps, add_item=False, markup=initial)
        with (self.subTest(response="delta"), tempfile.TemporaryDirectory(dir=self.root) as folder,
              patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": folder})):
            self.check_studio_delta_refresh("chrome")

    def test_studio_marks_the_open_top_item_of_each_producer(self) -> None:
        items = self.fixture_items()
        _ = self.studio_avatars(DWIGHT.id)
        status, latest, removed = items[1], items[2], items[5]
        _ = staff.set_producer_top_item(DWIGHT.id, staff.TopItem(status.number))
        # A Closed item reads as no top item.
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(removed.number))
        studio = self.render_card_fixture(self.root / "reviews").decode()
        rows: dict[int, str] = {}
        for part in studio.split('<tbody data-list-item')[1:]:
            row = part.split('</tbody>', 1)[0]
            number = re.search(r'data-number="(\d+)"', row)
            assert number is not None
            rows[int(number[1])] = row
        self.assertEqual([number for number, row in rows.items() if 'class="list-top-mark"' in row], [status.number])
        self.assertIn('<span class="list-top-mark" role="img" aria-label="Top priority" title="Top priority"><svg',
                      rows[status.number])
        self.assertNotIn('value="top"', rows[status.number])
        self.assertIn('<button name="action" value="top">Make top priority</button><div class="list-parking-actions">',
                      rows[latest.number])
        self.assertLess(studio.index('<div class="studio-tabs">'), studio.index('<div class="list-top-bands">'))
        bands = studio.split('<div class="list-top-bands">', 1)[1].split('<div data-record-filters>', 1)[0]
        dwight = bands.split(f'<section class="list-top-band" data-top-band="staff:{DWIGHT.id}" aria-label="Top priority">',
                             1)[1].split('</section>', 1)[0]
        top_link = html.escape(list_page.item_link(MORTY.id, status.number))
        self.assertIn(f'<a class="list-top-link" data-record-jump href="{top_link}">#{status.number} {status.title}</a>',
                      dwight)
        self.assertIn("Read the result and check the page.", dwight)
        self.assertIn('<span class="list-state state-working">Working</span><small>ETA ', dwight)
        self.assertNotIn(f'<section class="list-top-band" data-top-band="staff:{MORTY.id}"', bands)
        self.assertIn('<section class="list-top-band" data-top-band="none" aria-label="Top priority">', bands)
        self.assertIn('<b>No top priority item</b><div class="list-top-next">Open an item and click "Make top priority".',
                      bands)
        rules = bands.split('<style>', 1)[1].split('</style>', 1)[0]
        self.assertIn('[data-list][data-selected-producer]:not([data-selected-producer="all"]) '
                      + '>.list-top-bands>[data-top-band="none"]{display:flex}', rules)
        selected = f'[data-list][data-selected-producer="staff:{DWIGHT.id}"]'
        band = f'{selected}>.list-top-bands>[data-top-band="staff:{DWIGHT.id}"]'
        self.assertIn(f'{band}{{display:flex}}', rules)
        self.assertIn(f'{band}~[data-top-band="none"]{{display:none}}', rules)
        self.assertNotIn(':has(', rules)
        # A retired producer has no top item.
        _ = legacy_producer_fixture(DWIGHT.id, "claude:sonnet:high")
        retired = self.render_card_fixture(self.root / "reviews").decode()
        self.assertNotRegex(retired, r'<tr class="list-row">[^\n]*?class="list-top-mark"')

    def test_studio_waiting_item_has_the_make_top_priority_button(self) -> None:
        _ = self.studio_avatars(MORTY.id)
        item = self.add("Wait for an answer", number=1)
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(root, urlencode(
                self.fields(item, "question", words="Which check passed?")), status))

        def waiting_row() -> str:
            studio = self.render_card_fixture(root, include_counts=False, status=status).decode()
            return studio.split(f'data-number="{item.number}"', 1)[1].split('</tbody>', 1)[0]

        waiting = waiting_row()
        self.assertIn('<form method="post" data-feedback-form onsubmit="return false">', waiting)
        self.assertIn('data-send-receiver="morty" name="action" value="tell" disabled>Tell morty</button>', waiting)
        self.assertIn('<button name="action" value="top">Make top priority</button>'
                      + '<div class="list-parking-actions">', waiting)
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        top = waiting_row()
        self.assertIn('class="list-top-mark"', top)
        self.assertNotIn('value="top"', top)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_studio_band_follows_the_tab_and_make_top_priority_moves_the_flag(self) -> None:
        _ = self.studio_avatars(MORTY.id, DWIGHT.id)
        first = self.add("First item", number=1)
        second = self.add("Second item", number=2)

        def page() -> str:
            return self.render_card_fixture(self.root / "reviews", include_counts=False).decode()

        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(second.number))
        initial = page()
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(first.number))
        fresh = page()
        steps = r'''
 const flagged=()=>JSON.stringify([...document.querySelectorAll('[data-list-item]')]
  .filter(item=>item.querySelector('.list-top-mark')).map(item=>item.dataset.number));
 const shown=()=>[...document.querySelectorAll('[data-top-band]')].filter(band=>getComputedStyle(band).display!=='none');
 const bands=()=>JSON.stringify(shown().map(band=>band.dataset.topBand));
 const tab=value=>document.querySelector('[data-filter-row="producer"] [data-filter-value="'+value+'"]');
 check(flagged()==='["2"]' && bands()==='[]','The flag marks item 2 on the All tab, and All shows no band.');
 check(form.querySelector('[value="top"]')?.textContent==='Make top priority','Item 1 has the Make top priority button.');
 const listFetch=window.fetch;
 window.fetch=(path,options={})=>{
  if(options.method==='POST') check(path===STUDIO_PATH,'Studio posts to its own path.');
  return listFetch(path,options);
 };
 refreshMarkup=FRESH_PAGE;
 submit('top');
 check(requests.at(-1).get('action')==='top','The button posts the top action.');
 finishPost({state:'saved',unread:'false'});
 for(let tries=0;tries<200 && flagged()!=='["1"]';tries++) await new Promise(resolve=>setTimeout(resolve,10));
 check(flagged()==='["1"]','The refresh moves the flag to item 1.');
 tab('staff:'+MORTY).click();
 check(bands()===JSON.stringify(['staff:'+MORTY]) && shown()[0].textContent.includes('#1 First item'),
  'The producer tab shows its top item band.');
 const topLink=()=>shown()[0]?.querySelector('.list-top-link');
 const refreshTop=async markup=>{
  const old=document.querySelector('[data-list]');
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  for(let tries=0;tries<200 && old.isConnected;tries++) await flush();
  check(!old.isConnected,'Studio applied the refreshed band.');
 };
 const focused=topLink();
 focused.focus();
 await refreshTop(FRESH_PAGE);
 check(focused!==topLink() && document.activeElement===topLink(),'Refresh restores focus to the same top item.');
 await refreshTop(INITIAL_PAGE);
 check(document.activeElement.id==='list-search','A different top item sends focus to Search.');
 tab('staff:'+DWIGHT).click();
 check(bands()==='["none"]' && shown()[0].textContent.includes('No top priority item'),
  'A producer without a top item shows the empty band.');
 tab('all').click();
 check(bands()==='[]','The All tab hides the band.');
'''.replace('MORTY', json.dumps(MORTY.id)).replace('DWIGHT', json.dumps(DWIGHT.id))
        steps = steps.replace('STUDIO_PATH', json.dumps(studio_page.PAGE_PATH))
        steps = steps.replace('FRESH_PAGE', json.dumps(fresh).replace('</', '<\\/'))
        steps = steps.replace('INITIAL_PAGE', json.dumps(initial).replace('</', '<\\/'))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_studio_producer_selection_sets_the_band_attribute(self) -> None:
        _ = self.studio_avatars(MORTY.id, DWIGHT.id)
        item = self.add("First item", number=1)
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        self.browser_action_sequence(r'''
 const list=document.querySelector('[data-list]');
 const producer='staff:'+MORTY;
 const tab=value=>list.querySelector('[data-filter-row="producer"] [data-filter-value="'+value+'"]');
 const shown=()=>[...list.querySelectorAll('[data-top-band]')].filter(band=>getComputedStyle(band).display==='flex');
 check(list.dataset.selectedProducer==='all' && shown().length===0,'All starts without a band');
 tab(producer).click();
 check(list.dataset.selectedProducer===producer && shown().length===1 && shown()[0].dataset.topBand===producer,
  'The selected producer sets the root attribute and shows its band');
 tab('all').click();
 check(list.dataset.selectedProducer==='all' && shown().length===0,'All clears the producer band');
'''.replace('MORTY', json.dumps(MORTY.id)), reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_previews_make_and_clear_and_restores_priority_on_refusal(self) -> None:
        _ = self.studio_avatars(MORTY.id)
        first = self.add("First item", number=1)
        second = self.add("Second item", number=2)
        _ = the_list.update(MORTY.id, first.id, {"related_to": (second.number,)}, source="morty")
        for action, original, preview in (("top", 0, first.number),
                                          ("top", second.number, first.number),
                                          ("clear-top", first.number, 0)):
            with self.subTest(action=action, original=original):
                if original:
                    _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(original))
                markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
                if not original:
                    self.assertNotIn('class="list-top-link"', markup)
                    self.assertNotIn('class="list-top-mark"', markup)
                steps = r'''
 const producer=row.dataset.producer,studio=document.querySelector('[data-list]');
 studio.querySelector('[data-filter-row="producer"] [data-filter-value="staff:'+producer+'"]').click();
 const band=()=>studio.querySelector('[data-top-band="staff:'+producer+'"] .list-top-link');
 const number=()=>Number(band()?.textContent.match(/^#(\d+)/)?.[1] ?? 0);
 const flags=()=>[...studio.querySelectorAll('[data-list-item]')].filter(item=>item.querySelector('.list-top-mark'))
  .map(item=>Number(item.dataset.number)).join(',');
 const button=form.querySelector('[value="'+ACTION+'"]');
 const originalLabel=button.textContent;
 const other=recordDetails(studio.querySelector('[data-number="2"]'));
 const otherButton=other.querySelector('button:is([value="top"],[value="clear-top"])');
 const otherLabel=otherButton.textContent;
 submit(ACTION);
 check(number()===PREVIEW && flags()===(PREVIEW ? String(PREVIEW) : ''),
  'The band and both row flags change before the reply.');
 const shown=[...studio.querySelectorAll('[data-top-band]')].filter(band=>band.getClientRects().length);
 check(shown.length===1 && shown[0].dataset.topBand===(PREVIEW ? 'staff:'+producer : 'none'),
  'The correct band is visible before the reply.');
 check(button.textContent===(ACTION==='top' ? 'Clear top priority' : 'Make top priority') && button.disabled,
  'The open button changes before the reply and stays disabled during the save.');
 check(otherButton.textContent==='Make top priority','The other row offers Make top priority.');
 check(pageReads===0 && studio.isConnected,'The preview uses the current page.');
 finishPost({reason:'The priority save was refused.'});
 for(let tries=0;tries<200 && number()!==ORIGINAL;tries++) await flush();
 check(number()===ORIGINAL && flags()===(ORIGINAL ? String(ORIGINAL) : ''),
  'Refusal restores the band and both row flags.');
 check(button.textContent===originalLabel && otherButton.textContent===otherLabel,'Refusal restores both buttons.');
 check(studio.textContent.includes('The priority save was refused.'),'The refusal shows the save error.');
'''.replace("ACTION", json.dumps(action)).replace("ORIGINAL", str(original)).replace("PREVIEW", str(preview))
                self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_priority_refusal_keeps_remove_buttons_disabled(self) -> None:
        self.browser_action_sequence(r'''
 form.elements.words.value='Send these words.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('tell');
 const finishTell=finishPost,top=form.querySelector('[value=top]');
 submit('top');
 const finishTop=finishPost,remove=form.querySelector('[value=remove]');
 finishTell({state:'sent'});
 for(let tries=0;tries<200 && remove.disabled;tries++) await flush();
 submit('remove');
 check([...form.querySelectorAll('button')].every(button=>button.disabled),'Remove disables every button.');
 finishTop({reason:'The priority save was refused.'});
 await flush();
 check(top.disabled,'The priority refusal keeps Make top priority disabled during Remove.');
 finishPost({reason:'The Remove was refused.'});
 for(let tries=0;tries<200 && top.disabled;tries++) await flush();
 check(!top.disabled,'The Remove refusal restores Make top priority.');
''', reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_studio_top_priority_link_opens_the_item(self) -> None:
        item = self.add("Check the top item", number=264)
        _ = self.add("Check the other item", owner=OTHER.id, number=265)
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(item.number))
        page = self.root / "studio.html"
        _ = page.write_bytes(self.render_card_fixture(self.root / "reviews", include_counts=False))
        browser = self.chrome()
        session = browser.session
        _ = browser.command("Emulation.setEmulatedMedia",
                            {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}, session)
        browser.navigate(page.as_uri())

        def evaluate(expression: str) -> object:
            response = browser.command("Runtime.evaluate",
                                       {"expression": expression, "awaitPromise": True, "returnByValue": True}, session)
            self.assertNotIn("exceptionDetails", response, response)
            return cast(dict[str, object], response["result"]).get("value")

        link = "document.querySelector('.list-top-link')"
        row = f"document.querySelector('[data-number=\"{item.number}\"]')"
        opened = f"recordIsOpen({row}) && !{row}.hidden"
        tab = f'[data-filter-row="producer"] [data-filter-value="staff:{MORTY.id}"]'
        _ = evaluate(f"document.querySelector({json.dumps(tab)}).click()")
        _ = evaluate(f"""(() => {{
 window.addEventListener('click',event=>{{
  window.followed=event.defaultPrevented;
  event.preventDefault();
 }},{{once:true}});
 {link}.dispatchEvent(new MouseEvent('click',{{bubbles:true,cancelable:true,ctrlKey:true}}));
}})()""")
        self.assertIs(evaluate("window.followed"), False)
        self.assertIs(evaluate(opened), False)
        _ = evaluate(f"{link}.click()")
        self.assertIs(evaluate(opened), True)
        back = "new Promise(resolve=>{addEventListener('popstate',resolve,{once:true});history.back();})"
        _ = evaluate(back)
        self.assertIs(evaluate(opened), False)
        last_show = "[...document.querySelectorAll('[data-filter-row=\"show\"] button:not([hidden])')].at(-1)"
        _ = evaluate(f"{last_show}.focus()")
        for key, code in (("Tab", 9), ("Enter", 13)):
            if key == "Enter":
                self.assertIs(evaluate(f"document.activeElement==={link}"), True)
            fields = {"key": key, "code": key, "windowsVirtualKeyCode": code}
            _ = browser.command("Input.dispatchKeyEvent", {**fields, "type": "rawKeyDown"}, session)
            _ = browser.command("Input.dispatchKeyEvent", {**fields, "type": "keyUp"}, session)
        self.assertIs(evaluate(opened), True)
        _ = evaluate(back)
        owner = f'[data-filter-row="owner"] [data-filter-value="staff:{OTHER.id}"]'
        _ = evaluate(f"document.querySelector({json.dumps(owner)}).click()")
        self.assertIs(evaluate(f"{row}.hidden"), True)
        _ = evaluate(f"{link}.click()")
        self.assertIs(evaluate(opened), True)
        self.assertEqual(evaluate("document.getElementById('filter-owner-all').getAttribute('aria-pressed')"), "true")
        self.assertEqual(evaluate("new URLSearchParams(location.hash.slice(1)).get('item')"), f"{MORTY.id}/{item.id}")
        place = cast(str, evaluate("location.href"))
        browser.navigate("about:blank")
        browser.navigate(place)
        self.assertIs(evaluate(opened), True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_tag_chips_have_counts_and_match_every_selected_tag(self) -> None:
        for number, tags in enumerate((("review flow", "keyboard"), ("review flow",), ("keyboard",), ("efficiency",),
                                       ("review flow",), ()), 1):
            item = self.add(f"Item {number}", number=number)
            for name in tags:
                _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(name), source="morty")
        self.browser_row_expansion(r"""
 const picker=document.querySelector('[data-picker="tag"]');
 const input=picker.querySelector('input'),menu=picker.querySelector('[role=listbox]');
 const options=()=>[...menu.querySelectorAll('[data-value-option]')];
 const option=name=>options().find(choice=>choice.dataset.valueOption===name);
 const pill=name=>picker.querySelector('[data-value-pill="'+name+'"]');
 const visible=()=>rows.filter(row=>!row.hidden).map(row=>row.dataset.number).sort().join(',');
 const type=text=>{input.value=text;input.dispatchEvent(new Event('input',{bubbles:true}));};
 const press=key=>input.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const first=rows.find(row=>row.dataset.number==='1'),title=first.querySelector('[data-label="Item"]');
 const tags=title.querySelector('[data-tag-editor]');
 check(title.querySelector('strong').textContent==='Item 1' && title.querySelector('.list-type') &&
       tags.querySelector('[data-value-pill="review flow"] button') && !tags.querySelector('input'),
       'Tags follow the title and each tag has a remove button.');
 input.focus();
 check(menu.matches(':popover-open') && options().map(choice=>choice.dataset.valueOption).join()===
       'review flow,keyboard,efficiency','The menu starts with the most used tag.');
 check(option('review flow').querySelector('b').textContent==='3' &&
       option('keyboard').querySelector('b').textContent==='2','The suggestions show the item counts.');
 type('rvw');
 check(options().length===1 && [...option('review flow').querySelectorAll('mark')].map(mark=>mark.textContent).join('')==='rvw',
       'A fuzzy query marks the matching letters.');
 option('review flow').click();
 check(visible()==='1,2,5' && pill('review flow') && !recordIsOpen(first),
       'A click filters the rows and adds a tag pill.');
 check(option('keyboard').querySelector('b').textContent==='1','The count includes the selected tag filter.');
 type('kybd');
 press('Enter');
 check(visible()==='1' && pill('review flow') && pill('keyboard') && menu.matches(':popover-open') &&
       input.value==='' && document.activeElement===input,'Enter adds the second tag and keeps the menu ready.');
 pill('review flow').querySelector('button').click();
 check(visible()==='1,3' && !pill('review flow'),'Removing a filter pill clears that tag.');
 press('Backspace');
 check(visible()==='1,2,3,4,5,6' && !pill('keyboard'),'Backspace clears the last filter pill.');
 press('Escape');
 check(!menu.matches(':popover-open') && input.getAttribute('aria-expanded')==='false','Escape closes the menu.');
 input.click();
 document.querySelector('table').dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}));
 check(!menu.matches(':popover-open'),'A pointer press outside closes the menu.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_owner_pill_selects_or_types_an_owner(self) -> None:
        for number, owner in ((1, OWNER.id), (2, OWNER.id), (3, OTHER.id)):
            item = self.add(f"Item {number}", number=number, owner=owner)
            if number == 1:
                _ = the_list.update(MORTY.id, item.id, {"unit": "quietmarker"}, source="morty")
        page = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        line = page.partition('class="record-filter-row list-filter-line"')[2].partition('data-filter-row="type"')[0]
        self.assertIn('data-picker="owner"', line)
        self.assertIn('data-picker="tag"', line)
        self.assertLess(line.index('data-picker="owner"'), line.index('data-picker="tag"'))
        self.assertEqual(page.count('data-filter-row="owner"'), 1)
        self.assertIn('data-filter-row="owner"', line)
        self.browser_row_expansion(r"""
 const picker=document.querySelector('[data-picker="owner"]');
 const input=picker.querySelector('input'),menu=picker.querySelector('[role=listbox]');
 const options=()=>[...menu.querySelectorAll('[data-value-option]')];
 const label=option=>option.querySelector('span').textContent;
 const count=option=>option.querySelector('b').textContent;
 const firstOwner=()=>options().find(choice=>label(choice)!==other);
 const pill=()=>picker.querySelector('[data-value-pill]');
 const visible=()=>rows.filter(row=>!row.hidden).map(row=>row.dataset.number).sort().join(',');
 const other=NAME;
 check(!pill() && input.placeholder==='All','The empty Owner filter shows All.');
 input.focus();
 check(menu.matches(':popover-open') && options().length===2 && !options().some(choice=>label(choice)==='All'),
       'The menu offers each owner.');
 check(count(firstOwner())==='2','The Owner count includes the item with a stored unit.');
 input.value='bld';input.dispatchEvent(new Event('input',{bubbles:true}));
 check(options().length===1 && label(options()[0])===other &&
       [...options()[0].querySelectorAll('mark')].map(mark=>mark.textContent).join('')==='bld' &&
       options()[0].querySelector('b').textContent==='1','The menu shows the fuzzy match and its count.');
 input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 check(visible()==='3' && !menu.matches(':popover-open') && pill().firstElementChild.textContent===other,
       'Enter selects one owner and closes the menu.');
 input.click();
 check(options().length===1,'The menu omits the selected owner.');
 options()[0].click();
 check(visible()==='1,2' && picker.querySelectorAll('[data-value-pill]').length===1,
       'A click replaces the selected owner.');
 pill().querySelector('button').click();
 check(visible()==='1,2,3' && !pill() && input.placeholder==='All','The X restores All.');
 const search=document.querySelector('#list-search');
 const searchFor=async words=>{
  const changed=new Promise(resolve=>search.addEventListener('filterchange',resolve,{once:true}));
  search.value=words;search.dispatchEvent(new Event('input'));
  await changed;
 };
 await searchFor('quietmarker');
 check(!visible() && options().every(choice=>count(choice)==='0'),'Search omits the unit from the results and Owner counts.');
 await searchFor('#1');
 check(visible()==='1' && count(firstOwner())==='1',
       'Search can still find the item and count it under its owner.');
""".replace("NAME", json.dumps(OTHER.name)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_tab_clears_unselected_owner_text(self) -> None:
        _ = self.add("Builds item", owner=OTHER.id)
        _ = self.add("SDLC item", owner=OWNER.id)
        page = self.root / "studio.html"
        _ = page.write_bytes(self.render_card_fixture(self.root / "reviews", include_counts=False))
        browser = self.chrome()
        browser.navigate(page.as_uri())
        self.assertIs(self.title_eval(browser, r"""
(()=>{
 const owner=document.querySelector('#list-owner-type');
 owner.focus();
 owner.value='builds';owner.dispatchEvent(new Event('input',{bubbles:true}));
 return owner.nextElementSibling.matches(':popover-open') && pageHoldsInput();
})()
"""), True)
        fields = {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9}
        _ = browser.command("Input.dispatchKeyEvent", {**fields, "type": "rawKeyDown"}, browser.session)
        _ = browser.command("Input.dispatchKeyEvent", {**fields, "type": "keyUp"}, browser.session)
        self.assertIs(self.title_eval(browser, r"""
(()=>{
 const owner=document.querySelector('#list-owner-type');
 return document.activeElement!==owner && owner.value==='' && !owner.nextElementSibling.matches(':popover-open') &&
        !owner.previousElementSibling.querySelector('[data-value-pill]') && !pageHoldsInput() &&
        document.querySelectorAll('[data-list-item]:not([hidden])').length===2;
})()
"""), True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_preserves_focused_filter_menu_state(self) -> None:
        for number, owner, tags in (
                (1, OTHER.id, ("alpha", "beta", "gamma")), (2, OWNER.id, ()),
                (3, OTHER.id, ("balsa", "band", "basil")), (4, OTHER.id, ("cabin", "camel", "carpet")),
                (5, OTHER.id, ("zebra",))):
            item = self.add(f"Item {number}", owner=owner, number=number)
            for tag in tags:
                _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(tag), source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        pages: list[str] = []
        for title in ("New owner row title", "New tag row title"):
            _ = the_list.update(MORTY.id, "L1", {"title": title}, source="morty")
            pages.append(self.render_card_fixture(root, include_counts=False).decode())
        added = self.add("Atlas item", owner=OTHER.id, number=6)
        for tag in ("atlas", "avalanche"):
            _ = the_list.add_tag(MORTY.id, added.id, the_list.Tag(tag), source="morty")
        pages.append(self.render_card_fixture(root, include_counts=False).decode())
        steps = r"""
 const [ownerPage,tagPage,newChoicePage]=FRESH_PAGES;
 const owner=()=>document.querySelector('#list-owner-type');
 const tag=()=>document.querySelector('#list-tag-search');
 const open=input=>input.nextElementSibling.matches(':popover-open');
 const highlighted=input=>document.getElementById(input.getAttribute('aria-activedescendant'));
 const press=(input,key)=>input.dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const refreshPicker=async(markup,picker)=>{
  const previous=picker();
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  const current=picker();
  check(current!==previous && document.activeElement===current,'The refresh restores focus to the new filter.');
  return current;
 };
 owner().focus();
 owner().nextElementSibling.querySelector('[data-value-option="staff:BUILDS_ID"]').click();
 const newOwner=await refreshPicker(ownerPage,owner);
 check(!open(newOwner) && newOwner.previousElementSibling.querySelector('[data-value-pill]'),
       'The refresh keeps the Owner pill and the closed menu.');
 tag().focus();
 tag().value='a';tag().dispatchEvent(new Event('input',{bubbles:true}));
 tag().setSelectionRange(0,1);
 press(tag(),'Escape');
 const newTag=await refreshPicker(tagPage,tag);
 check(!open(newTag) && newTag.value==='a' && newTag.selectionStart===0 && newTag.selectionEnd===1,
       'The refresh keeps the Tag menu closed and restores the typed text and selection.');
 for(let step=0;step<9;step++) press(newTag,'ArrowDown');
 const before=highlighted(newTag);
 const oldMenu=newTag.nextElementSibling,oldScroll=oldMenu.scrollTop;
 check(before?.dataset.valueOption==='gamma' && oldScroll>0,'The arrow keys highlight gamma in the scrolled menu.');
 const index=choice=>[...choice.parentElement.children].indexOf(choice);
 const withNewChoice=await refreshPicker(newChoicePage,tag);
 const after=highlighted(withNewChoice);
 check(open(withNewChoice) && after?.dataset.valueOption==='gamma' && index(after)===index(before)+2,
       'The refresh keeps gamma highlighted after two choices enter above it.');
 const menu=withNewChoice.nextElementSibling,box=menu.getBoundingClientRect();
 const choice=after.getBoundingClientRect();
 check(menu.scrollTop>oldScroll && choice.top>=box.top && choice.bottom<=box.bottom+1,
       'The refresh scrolls the highlighted choice into view.');
 press(withNewChoice,'Enter');
 check(withNewChoice.previousElementSibling.querySelector('[data-value-pill="gamma"]') &&
       [...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).join()==='1',
       'Enter selects the choice highlighted before the refresh.');
"""
        steps = steps.replace("BUILDS_ID", str(OTHER.id)).replace("FRESH_PAGES", json.dumps(pages).replace("</", "<\\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial, open_number=0)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_preserves_open_item_tag_menu_state(self) -> None:
        item = self.add("Edit the tags", number=1)
        tagged = self.add("Offer three tags", number=2)
        for tag in ("alpha", "beta", "gamma"):
            _ = the_list.add_tag(MORTY.id, tagged.id, the_list.Tag(tag), source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        pages: list[str] = []
        for title in ("Refresh the closed menu", "Refresh the open menu"):
            _ = the_list.update(MORTY.id, item.id, {"title": title}, source="morty")
            pages.append(self.render_card_fixture(root, include_counts=False).decode())
        _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag("gamma"), source="morty")
        pages.append(self.render_card_fixture(root, include_counts=False).decode())
        steps = r"""
 const [closedPage,openPage,savedPage]=FRESH_PAGES;
 const input=()=>row.querySelector('[data-open-tag-editor] input');
 const menu=()=>input().nextElementSibling;
 const open=()=>menu().matches(':popover-open');
 const press=key=>input().dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const highlighted=()=>document.getElementById(input().getAttribute('aria-activedescendant'));
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const refresh=async markup=>{
  const previous=input();
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();await frame();
  check(input()!==previous && document.activeElement===input(),'The refresh restores focus to the tag field.');
 };
 input().focus();
 press('Escape');
 await refresh(closedPage);
 check(!open(),'The refresh keeps the tag menu closed.');
 press('Enter');
 await flush();
 check(!requests.length,'Enter with the closed menu and empty field sends no tag edit.');
 input().click();
 press('ArrowDown');press('ArrowDown');
 check(highlighted()===menu().children[2] && highlighted()?.dataset.valueOption==='gamma',
       'The arrow keys highlight the third tag.');
 await refresh(openPage);
 const choice=highlighted(),box=menu().getBoundingClientRect();
 const bounds=choice?.getBoundingClientRect();
 check(open() && choice?.dataset.valueOption==='gamma' && bounds.top>=box.top && bounds.bottom<=box.bottom+1,
       'The refresh keeps the third tag highlighted and visible.');
 press('Enter');
 await flush();
 check(requests.length===1 && requests[0].get('action')==='add-tag' && requests[0].get('words')==='gamma',
       'Enter adds only the highlighted tag.');
 refreshMarkup=savedPage;
 finishPost({tags:['gamma']});
 await flush();await frame();
 check(row.dataset.tags==='["gamma"]','The item has only the saved tag.');
"""
        steps = steps.replace("FRESH_PAGES", json.dumps(pages).replace("</", "<\\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_clears_a_removed_picker_choice(self) -> None:
        _ = self.add("Edit the tags", number=1)
        tagged = self.add("Offer three tags", number=2)
        for tag in ("alpha", "beta", "gamma"):
            _ = the_list.add_tag(MORTY.id, tagged.id, the_list.Tag(tag), source="morty")
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.remove_tag(MORTY.id, tagged.id, the_list.Tag("gamma"), source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const query=TAG_QUERY;
 const input=()=>row.querySelector('[data-open-tag-editor] input');
 const menu=()=>input().nextElementSibling;
 const press=key=>input().dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const highlighted=()=>menu().querySelector('[aria-selected="true"]');
 input().focus();
 if(query){
  input().value=query;input().dispatchEvent(new Event('input',{bubbles:true}));
 }else{
  press('ArrowDown');press('ArrowDown');
 }
 check(highlighted()?.dataset.valueOption==='gamma','The editor highlights the existing gamma tag.');
 const previous=input();
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 check(input()!==previous && document.activeElement===input(),'The refresh restores the editor focus.');
 check(menu().matches(':popover-open') && menu().children.length && !highlighted() &&
       !input().hasAttribute('aria-activedescendant'),'The refresh leaves the menu open with no highlight.');
 press('Enter');
 await flush();
 check(!requests.length,'Enter sends no edit after the highlighted choice disappears.');
 press('ArrowDown');
 const next=query || 'alpha';
 check(highlighted()?.dataset.valueOption===next,'The arrow key highlights an available choice.');
 press('Enter');
 await flush();
 check(requests.length===1 && requests[0].get('action')==='add-tag' && requests[0].get('words')===next,
       'Enter adds the newly highlighted choice.');
 finishPost({tags:[next]});
"""
        steps = steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        for query in ("", "gamma"):
            with self.subTest(query=query):
                self.browser_action_sequence(steps.replace("TAG_QUERY", json.dumps(query)),
                                             reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_tag_counts_follow_the_other_filters(self) -> None:
        for number, owner, marks, tags in (
                (1, OWNER.id, the_list.NO_ITEM_MARKS, ("review flow", "keyboard")),
                (2, OWNER.id, frozenset({the_list.ItemMark.BLOCKED}), ("blocked tag",)),
                (3, OTHER.id, the_list.NO_ITEM_MARKS, ("other tag",))):
            item = self.add(f"Item {number}", marks=marks, number=number, owner=owner)
            for tag in tags:
                _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag(tag), source="morty")
        probe = r"""
 const picker=document.querySelector('[data-picker="tag"]');
 const input=picker.querySelector('input');
 const tag=label=>picker.querySelector('[data-value-option="'+label+'"]');
 const count=label=>tag(label).querySelector('b').textContent;
 selectOwner(OWNER);
 input.focus();
 check(count('other tag')==='0' && count('blocked tag')==='1','Owner limits the tag counts.');
 chip('show','working').click();
 input.click();
 check(count('blocked tag')==='0' && count('review flow')==='1','Show also limits the tag counts.');
"""
        self.browser_row_expansion(probe.replace("OWNER", json.dumps(OWNER.id)))

    def test_type_row_shows_no_type_only_while_an_item_has_no_type(self) -> None:
        _ = self.add("Working task", number=1)
        page = self.render_card_fixture(self.root / "reviews", include_counts=False, query="type=no-type").decode()
        self.assertNotIn('id="filter-type-no-type"', page)
        self.assertRegex(page, r'id="filter-type-all" data-filter-value="all" aria-pressed="true"')
        _ = self.add("Older item", number=2, item_type=the_list.NoItemType.ABSENT)
        page = self.render_card_fixture(self.root / "reviews", include_counts=False, query="type=no-type").decode()
        self.assertRegex(page, r'id="filter-type-no-type" data-filter-value="no-type" aria-pressed="true" data-filter-count="1"')

    def test_two_studio_rows_share_one_type_icon(self) -> None:
        for title in ("Fix the menu", "Fix the footer"):
            _ = self.add(title, item_type=the_list.ItemType.BUG)
        page = list_page.render(self.root / "reviews", include_counts=False).decode()
        symbol, = re.finditer(r'<symbol id="item-type-bug"[^>]*>(.*?)</symbol>', page, re.DOTALL)
        paths = [path[0] for path in re.finditer(r'<path d="[^"]+"', symbol[1])]
        self.assertTrue(paths)
        for path in paths:
            self.assertEqual(page.count(path), 1)
        icons = list(re.finditer(r'<span class="list-type"[^>]+aria-label="Bug"[^>]*>(.*?)</span>', page, re.DOTALL))
        self.assertEqual(len(icons), 2)
        for icon in icons:
            self.assertRegex(icon[1], r'^<svg[^>]*><use href="#item-type-bug"/></svg>$')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_type_row_combines_with_show_and_counts(self) -> None:
        _ = self.add("Working task", number=1)
        _ = self.add("Blocked task", marks=frozenset({the_list.ItemMark.BLOCKED}), number=2)
        for kind, key, words in ((the_list.ReportKind.BUG, "L998", "The gate failed."),
                                 (the_list.ReportKind.ENHANCEMENT, "L999", "Show the region.")):
            _ = the_list.file_report(MORTY.id, the_list.ListReport(kind, key, words), words, owner=OWNER.id,
                                     producer=DWIGHT.id, unit="", source="nate", state=the_list.ItemState.WORKING)
        # Item 941: an item from before the type field shows no icon and counts under No type.
        _ = self.add("Older item", number=5, item_type=the_list.NoItemType.ABSENT)
        page = self.render_card_fixture(self.root / "reviews", include_counts=False, query="type=bug").decode()
        hidden = {match[1]: match[2].endswith(" hidden")
                  for match in re.finditer(r'<tbody data-list-item data-key="[^"]+/L(\d+)"([^>]*)>', page)}
        self.assertEqual(hidden, {"1": True, "2": True, "3": False, "4": True, "5": True})
        self.assertRegex(page, r'id="filter-type-bug" data-filter-value="bug" aria-pressed="true" data-filter-count="1"')
        self.assertRegex(page, r'id="filter-type-all" data-filter-value="all" aria-pressed="false" data-filter-count="5"')
        self.assertLess(page.index('<div data-picker="owner">'), page.index(' data-filter-row="type">'))
        self.assertLess(page.index(' data-filter-row="type">'), page.index(' data-filter-row="show">'))
        self.browser_row_expansion(r"""
 const counts=group=>Object.fromEntries([...document.querySelectorAll('[data-filter-row="'+group+'"] [data-filter-value]')]
  .map(button=>[button.dataset.filterValue,button.querySelector('b').textContent]));
 const shown=()=>rows.filter(row=>!row.hidden).map(row=>row.dataset.number).sort().join();
 const types=counts('type');
 check(types.all==='5' && types.task==='2' && types.bug==='1' && types.enhancement==='1' && types.question==='0'
       && types['no-type']==='1' && Object.keys(types).at(-1)==='no-type',
       'The Type row counts each type: '+JSON.stringify(types));
 check(document.querySelector('#filter-type-bug .list-type-chip svg'),'Each type chip shows its icon.');
 check(document.querySelector('#filter-type-no-type').textContent.startsWith('No type') &&
       !document.querySelector('#filter-type-no-type svg'),'The last chip is No type, with no icon.');
 const older=rows.find(row=>row.dataset.number==='5');
 check(!older.querySelector('.list-type') && older.dataset.itemType==='no-type','An item with no type shows no icon.');
 chip('type','no-type').click();
 check(shown()==='5','No type shows only the item with no type: '+shown());
 chip('type','bug').click();
 check(shown()==='3','Bug shows only the Bug report: '+shown());
 check(new URLSearchParams(location.hash.slice(1)).get('type')==='bug','The place keeps the type.');
 chip('type','task').click();
 chip('show','blocked').click();
 check(shown()==='2','Type and state combine: '+shown());
 const both=counts('type');
 check(both.task==='1' && both.bug==='0' && counts('show').blocked==='1',
       'Each row counts with the other filter: '+JSON.stringify(both));
 chip('type','all').click();
 check(shown()==='2' && !new URLSearchParams(location.hash.slice(1)).has('type'),'All clears the type.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_tag_menu_stays_inside_the_card_at_390_pixels(self) -> None:
        item = self.add("Mobile tag editor", number=1)
        other = self.add("Long tag", number=2)
        _ = the_list.add_tag(MORTY.id, item.id, the_list.Tag("existing tag first"), source="morty")
        _ = the_list.add_tag(MORTY.id, other.id,
            the_list.Tag("suggest a tag name long enough to need the full width"), source="morty")
        self.browser_row_expansion(r"""
 const row=rows.find(row=>row.dataset.number==='1');
 toggle(row).click();
 const editor=row.querySelector('.list-row [data-open-tag-editor]');
 const field=editor.querySelector('input'),menu=editor.querySelector('[data-value-choices]');
 check(innerWidth===390,'The viewport is 390 pixels wide.');
 field.focus();
 for(const theme of ['dark','light']){
  document.documentElement.dataset.theme=theme;
  field.value='suggest';field.dispatchEvent(new Event('input',{bubbles:true}));
  const bounds=row.getBoundingClientRect(),box=menu.getBoundingClientRect();
  check(menu.matches(':popover-open') && menu.querySelector('[data-value-option]') && box.width>0 &&
        box.left>=bounds.left && box.right<=bounds.right && box.top>=bounds.top,
        'The '+theme+' menu fits within the width of the row card: '+
        JSON.stringify({bounds,box,open:menu.matches(':popover-open'),options:menu.childElementCount}));
 }
""", window_size=(390, 980))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_row_pills_and_picker_suggestions_treat_tags_as_text(self) -> None:
        first = self.add("One template", number=1)
        _ = self.add("Keep this item closed", number=2)
        tag = the_list.Tag('<em data-example="tag">tag text</em>')
        _ = the_list.add_tag(MORTY.id, first.id, tag, source="morty")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        self.assertEqual(markup.count(' data-tag-editor>'), 2)
        self.assertNotIn("data-tag-token=", markup)
        probe = r"""
 const label=TAG;
 const row=rows.find(row=>row.dataset.number==='1'),other=rows.find(row=>row.dataset.number==='2');
 const cell=item=>item.querySelector('.list-row [data-label="Item"] [data-tag-editor]');
 const pill=cell(row).querySelector('[data-value-pill]');
 check(pill.dataset.valuePill===label && pill.firstElementChild.textContent==='#'+label &&
       !pill.querySelector('em') && pill.lastElementChild.getAttribute('aria-label')==='Remove #'+label,
       'The row tag is text and has a remove button.');
 check(!cell(other).querySelector('input') && !recordDetails(other).querySelector('[data-tag-editor]'),
       'The collapsed row has no tag entry field.');
 const field=document.querySelector('#list-tag-search');
 field.focus();
 field.value='<em';field.dispatchEvent(new Event('input',{bubbles:true}));
 const option=field.nextElementSibling.querySelector('[data-value-option]');
 check(option.dataset.valueOption===label && option.firstElementChild.textContent===label &&
       !option.querySelector('em'),'The suggestion shows the tag as text.');
 check(!recordIsOpen(other),'Using the filter leaves the row closed.');
"""
        self.browser_row_expansion(probe.replace("TAG", json.dumps(tag.text)))
        for name in ("layout", "efficiency"):
            _ = the_list.add_tag(MORTY.id, first.id, the_list.Tag(name), source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const editor=()=>row(2).querySelector('[data-open-tag-editor]');
 const input=()=>editor().querySelector('input');
 const menu=()=>editor().querySelector('[data-value-choices]');
 const options=()=>[...menu().querySelectorAll('[role=option]')];
 const text=words=>{
  input().value=words;
  input().dispatchEvent(new Event('input',{bubbles:true}));
 };
 const press=key=>input().dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
 const pills=()=>[...editor().querySelectorAll('[data-value-pill]')].map(pill=>pill.dataset.valuePill);
 const settled=()=>!row(2).querySelector('[data-open-tag-editor] [data-tag-pending]:not([hidden])');
 await openRow(row(2));
 const fetchPage=window.fetch.bind(window),attempts=[];
 let refuseLayout;
 const layoutRefusal=new Promise(resolve=>{refuseLayout=resolve;});
 window.fetch=(url,settings)=>{
  if(settings?.body?.get?.('action')!=='add-tag') return fetchPage(url,settings);
  attempts.push(settings.body.get('words'));
  if(attempts.length===1) return layoutRefusal.then(()=>new Response(JSON.stringify({reason:'Try again.'}),{status:400}));
  return fetchPage(url,settings);
 };
 input().focus();
 check(menu().matches(':popover-open'),'Focusing the open item editor opens suggestions.');
 text('lyu');
 const layout=options().find(option=>option.dataset.valueOption==='layout');
 check([...layout.querySelectorAll('mark')].map(mark=>mark.textContent).join('')==='lyu',
  'The fuzzy match marks the matching letters.');
 layout.click();
 check(pills().join()==='layout' && document.activeElement===input() && !input().value,
  'Click adds the pill, clears the query, and keeps focus in the field.');
 press('Enter');
 check(pills().join()==='layout','Enter during the save adds no other tag.');
 refuseLayout();
 await until(settled);
 const retry=document.getElementById(input().getAttribute('aria-activedescendant'));
 check(input().value==='lyu' && menu().matches(':popover-open') && retry?.dataset.valueOption==='layout',
  'A refusal restores the query and highlights the fuzzy match.');
 press('Enter');
 await until(settled);
 check(pills().join()==='layout' && attempts.join()==='layout,layout' && !input().value,
  'Enter retries the same tag and saves no tag from the query.');
 let releaseRemove;
 const holdRemove=new Promise(resolve=>{releaseRemove=resolve;});
 window.fetch=(url,settings)=>settings?.body?.get?.('action')==='remove-tag'
  ? holdRemove.then(()=>fetchPage(url,settings)) : fetchPage(url,settings);
 const previous=input().getBoundingClientRect().left;
 editor().querySelector('[data-value-pill] button').click();
 const cursor=input().getBoundingClientRect(),list=menu().getBoundingClientRect();
 check(!pills().length && document.activeElement===input() && menu().matches(':popover-open'),
  'The remove button removes the pill before the server reply.');
 check(cursor.left<previous && Math.abs(list.left-cursor.left)<=4 && list.top>=cursor.bottom,
  'The suggestions move under the cursor when a pill leaves: '+[previous,cursor.left,list.left,list.top,cursor.bottom]);
 releaseRemove();
 await until(settled);
 window.fetch=fetchPage;
 input().focus();
 text('eff');
 check(options()[0].dataset.valueOption==='efficiency' && options()[1].dataset.valueOption==='eff',
  'The matching tag appears before Create.');
 press('ArrowDown');
 check(document.getElementById(input().getAttribute('aria-activedescendant'))===options()[1],
  'ArrowDown moves the highlight and leaves focus in the field.');
 press('ArrowUp');
 press('Enter');
 check(pills().join()==='efficiency' && document.activeElement===input(),
  'Enter adds the highlighted tag and keeps focus.');
 await until(settled);
 press('Backspace');
 check(!pills().length && document.activeElement===input(),'Backspace removes the last pill in the empty field.');
 await until(settled);
 text('eff');
 press('Enter');
 await until(settled);

 await openRow(row(1));
 const fullEditor=()=>row(1).querySelector('[data-open-tag-editor]');
 const fullInput=()=>fullEditor().querySelector('input');
 const typeFull=words=>{
  fullInput().value=words;
  fullInput().dispatchEvent(new Event('input',{bubbles:true}));
 };
 const tryFull=()=>fullInput().dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 const refused=()=>!fullEditor().querySelector('[data-tag-error]').hidden &&
  fullEditor().querySelector('[data-tag-pending]').hidden;
 let releaseAdd;
 const holdAdd=new Promise(resolve=>{releaseAdd=resolve;});
 window.fetch=(url,settings)=>settings?.body?.get?.('action')==='add-tag'
  ? holdAdd.then(()=>fetchPage(url,settings)) : fetchPage(url,settings);
 fullInput().focus();
 typeFull('fourth tag');
 tryFull();
 check(!fullInput().value,'The query clears while the save is pending.');
 releaseAdd();
 await until(refused);
 check(fullEditor().querySelector('[data-tag-error]').textContent.includes('at most 3 tags') &&
  fullEditor().querySelectorAll('[data-value-pill]').length===3 && fullInput().value==='fourth tag',
  'The tag limit restores the saved pills and preserves the draft.');

 window.fetch=fetchPage;
 typeFull('another tag');
 tryFull();
 typeFull('new draft');
 await until(refused);
 check(fullInput().value==='new draft','A refused add preserves newer text.');
 fullEditor().querySelector('[data-value-pill] span').click();
 check(recordIsOpen(row(1)),'A click on a pill label keeps the item open.');
""")
        self.assertEqual([value.text for value in the_list.load(MORTY.id, "L2").tags], ["efficiency"])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_works_ends_showrunner_check(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        delivered = threading.Event()
        with self.studio_linked_changes_fixture(delivery_finished=delivered) as (_, page, status, _deliveries):
            shot = self.root / 'change.png'
            _ = shot.write_bytes(base64.b64decode(PNG))
            image = image_store.register_change(shot)
            listing = page.review_list
            source = listing.read_text().replace(' | Item |\n| --- | --- | --- | --- | --- |',
                                                 ' | Item | Image | Notes |\n| --- | --- | --- | --- | --- | --- | --- |')
            lines = [line.rstrip('\n') + (f' {image} | Keep this note. |\n' if line.startswith('| C1 |') else ' | |\n')
                     if re.match(r'\| C[1-5] \|', line) else line for line in source.splitlines(keepends=True)]
            _ = listing.write_text(''.join(lines))
            original = next(row for row in change_review.pending(listing) if row['#'] == 'C1')
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 press(1,'validate','Please check the window.');
 await ready(()=>!!change(1).querySelector('.change-check-pending'),'the pending check');
""")
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS))
            validation = status.slots(page, 'C1').validation
            assert isinstance(validation, change_page.ValidationRequested)
            result = change_review.save_verdict(page.review_list, 'C1', 'works: The check passed.', page.production,
                                                validation_id=validation.attempt)
            self.assertIsInstance(result, change_review.VerdictSaved)
            folder = status.root / image_store.CHANGE_FOLDER / image
            if folder.is_dir():
                expired = (NOW - timedelta(days=20)).timestamp()
                os.utime(folder, (expired, expired))
            _ = serve.sweep_change_images(status.root, NOW.timestamp())
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>thumb(1,'works').getAttribute('aria-pressed')==='true','Works');
 check(!change(1).querySelector('.change-check-pending'),'Works removes the blue check icon.');
 thumb(1,'not works').click();
 await ready(()=>thumb(1,'not works').getAttribute('aria-pressed')==='true','Does not work after the check');
""")
            self.assertFalse(status.slots(page, 'C1').validation_requested)
            reopened = next(row for row in change_review.pending(listing) if row['#'] == 'C1')
            self.assertEqual({field: reopened.get(field) for field in original}, original)
            self.assertTrue(image_store.change_image(status.root, image))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_shows_completed_feedback_reply(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            snapshot = review_page.build_snapshot(status.root)
            key = 'sdlc/C1'
            revision = re.search(rb'name="revision" value="([^"]+)"', snapshot.body(key))
            assert revision is not None
            fields = {'row': key, 'token': change_browser.row_token(snapshot.browser, key),
                      'revision': revision[1].decode(), 'outcome': 'feedback', 'feedback': 'Keep the filter visible.'}
            action = review_page.submit(status.root, urlencode(fields), status, snapshot=snapshot)
            assert isinstance(action.delivery, change_page.MessageDelivery)
            change_page.deliver(action.delivery, status)
            request = status.slots(page, 'C1').question
            assert isinstance(request, change_page.OpenQuestion)
            output = io.StringIO()
            with redirect_stdout(output), patch.object(review_link, 'review_root', return_value=status.root):
                self.assertEqual(change_page.main(['answer-question', '--item', key, '--question', request.question_id,
                                                   '--text', 'The filter now stays visible.']), 0)
            self.assertEqual(output.getvalue(), 'Answered sdlc/C1\n')
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 const exchange=change(1).querySelector('[data-change-exchange]');
 check(exchange?.querySelector('p')?.textContent==='Keep the filter visible.',
       'The exchange shows the feedback.');
 check(exchange?.querySelectorAll('p')[1]?.textContent==='The filter now stays visible.',
       'The exchange shows the reply to the feedback.');
""")

    def test_studio_reads_staff_change_commands_without_the_review_route(self) -> None:
        item, page, status = self.linked_change_records()
        listing = page.review_list
        repo = self.root / "source"
        repo.mkdir()
        production = repo / "production.md"
        _ = production.write_text(f"# Production\n- **Change review:** `{listing}`\n")
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text(json.dumps({"schema": 1, "rows": [member.to_json() for member in
            (MORTY, DWIGHT, replace(OWNER, doc=staff.LiveDoc(local_machine(), production)), OTHER)]}))
        notifier = self.root / "notifier"
        timer = notifier / f"showrunner-{OWNER.id}" / "conf"
        timer.parent.mkdir(parents=True)
        _ = timer.write_text(f"TARGET=session:{OWNER.id}\n")
        image = registered_fixture_image(status.root)
        proof = self.root / "check.png"
        pixels = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a23sAAAAASUVORK5CYII=")
        _ = proof.write_bytes(pixels)
        environment = {**fixture_git_environment(self.root), "SCRATCH_ROOT": str(self.root / "scratch"),
                       "SCRATCH_COPIES_ROOT": str(self.root / "scratch-copies"),
                       "SCRATCH_HOLDS": str(self.root / "holds.json"),
                       "WORKTREES_STATE_DIR": str(self.root / "worktrees"),
                       "CODEX_THREAD_ID": str(OWNER.current_session)}
        scratch_config = Path(__file__).resolve().parents[2] / "config" / "scratch.conf"
        _ = shutil.copyfile(scratch_config, conf.path("scratch"))

        def git(*arguments: str) -> str:
            return subprocess.run(["git", "-C", str(repo), *arguments], env=environment, text=True,
                                  check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

        _ = git("init", "-q", "-b", "main")
        base = commit_repository(repo, "Start the private production", env=environment)
        _ = git("checkout", "-qb", "filters")
        _ = (repo / "filters.py").write_text("filters = ()\n")
        _ = commit_repository(repo, "checkpoint(filters): keep the filters\n\n"
            + f"Change-Review: Keep filters after reload | Reload Studio. | The filters stay. | image {image}\n"
            + f"Change-Review: Release the filters | Check Studio. | Filters are ready. | after restart | image {image}",
            env=environment)
        _ = git("checkout", "-q", "main")
        _ = git("merge", "--no-ff", "filters", "-m", "Merge filters into main")
        merged = git("rev-parse", "HEAD")
        remote = self.root / "origin.git"
        _ = git("init", "--bare", str(remote))
        _ = git("remote", "add", "origin", str(remote))
        _ = git("push", "-q", "origin", "main")
        _ = git("update-ref", "refs/remotes/origin/before", base)
        _ = git("checkout", "-qb", "check-filters", base)
        _ = (repo / "check_filters.py").write_text("check_filter = 'owner'\n")
        checkpoint = commit_repository(repo, "checkpoint(check-filters): show the owner filter\n\n"
            + f"Change-Review: Show the owner filter | Open Studio. | The owner filter appears. | image {image}",
            env=environment)
        _ = git("checkout", "-q", "main")

        removed_producer = "ac463c0e-9d75-499f-b9c7-bf07ff6007c0"
        original = listing.read_text().replace("| Item |", "| Item | Image | Producer |")
        original = original.replace("| --- | --- | --- | --- | --- |", "| --- | --- | --- | --- | --- | --- | --- |", 1)
        original = original.replace(f"| {item.id} |\n", f"| {item.id} | {image} | |\n")
        original = re.sub(r'(^\| C5 .*\|) \|$', r'\1 ' + removed_producer + ' |', original, flags=re.M)
        original = re.sub(r'(^\| C4 .*?\| [0-9-]+)( \|)', r'\1 · ' + merged[:10] + r'\2', original, flags=re.M)
        _ = listing.write_text(original)
        peer = change_review.list_file(OTHER.name)
        _ = peer.write_text(change_review.BODY
            .replace("| # | Change | Merged | How to check |", "| # | Change | Merged | How to check | Item |")
            .replace("| --- | --- | --- | --- |", "| --- | --- | --- | --- | --- |", 1)
            .replace("\n\n## Reviewed",
                "\n| C90 | Backfill the filter report | 2026-11-10 | Open the saved filter. |  |\n"
                + f"| C91 | Keep the filter link after join | 2026-11-10 | Open the moved change. | {item.id} |\n"
                + "\n## Reviewed"))
        _ = the_list.link(MORTY.id, item.id, (f"{OTHER.name}/C91",), source="test")
        batch = self.root / "batch.json"
        _ = batch.write_text(json.dumps([{"op": "edit", "production": OWNER.name, "list": str(listing),
            "row": "C3", "change": "Explain the new filter", "check": "Open the filter menu.", "see": "Read the label."}]))
        held = self.root / "check-folder"
        held.mkdir()
        note = held / "notes.txt"
        _ = note.write_text("Manual filter check\n")

        class StudioOnly(serve.ReviewLinksHandler):
            @override
            def send_head(self) -> BinaryIO | None:
                if urlsplit(self.path).path == review_page.PAGE_PATH:
                    self.send_error(404)
                    return None
                return super().send_head()

            @override
            def do_POST(self) -> None:
                if urlsplit(self.path).path == review_page.PAGE_PATH:
                    self.send_error(404)
                    return
                super().do_POST()

        def cli(*args: str) -> str:
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                result = change_review.main(list(args))
            self.assertEqual(result, 0, output.getvalue() + error.getvalue())
            return output.getvalue()

        def target(row: str) -> tuple[str, ...]:
            return (*production_args, "--list", str(listing), "--row", row)

        def saved(row: str, path: Path = listing) -> dict[str, str]:
            return next(entry for entry in change_review.review_rows(path) if entry["#"] == row)

        def request(path: str, code: int = 200, method: str = "GET") -> bytes:
            assert address.hostname is not None
            with closing(HTTPConnection(address.hostname, address.port, timeout=TEST_HANG_GUARD_SECS)) as connection:
                connection.request(method, path)
                reply = connection.getresponse()
                body = reply.read()
                self.assertEqual(reply.status, code, (path, body[:500]))
                return body

        def detail(identity: str) -> bytes:
            return request(studio_page.PAGE_PATH + "?" + urlencode({"item": f"{MORTY.id}/{identity}", "detail": "1"}))

        def card(row: str, identity: str = item.id) -> bytes:
            return request(studio_page.PAGE_PATH + "?" + urlencode(
                {"item": f"{MORTY.id}/{identity}", "change-card": f"{OWNER.name}/{row}"}))

        def linked(row: str, title: str) -> None:
            native = saved(row)
            self.assertEqual(native["Change"], title)
            identity = native["Item"]
            key = f"{OWNER.name}/{row}"
            entry = the_list.load(MORTY.id, identity)
            self.assertIn(key, entry.reviews)
            response = detail(identity)
            self.assertIn(f'data-studio-change="{key}"'.encode(), response)
            self.assertIn(title.encode(), response)

        def withdrawal(words: str, author: str) -> None:
            record = saved("C1")
            self.assertEqual(record["Verdict"], "withdrawn")
            event = review_events.decode(record["Review log"])[-1]
            self.assertEqual((event.words, event.who), ("Withdrawn: " + words, author))
            content = card("C1")
            self.assertIn(words.encode(), content)
            self.assertIn(author.encode(), content)

        def reopened() -> None:
            pending = next(entry for entry in change_review.pending(listing) if entry["#"] == "C1")
            self.assertEqual(review_events.decode(pending["Review log"])[-1].words, "Reopened: Check the restored filter.")
            self.assertIn(b"Check the restored filter.", card("C1"))

        def edited() -> None:
            record = saved("C2")
            self.assertEqual(record["Change"], "Show the selected owner")
            self.assertIn("Select the owner.", record["How to check"])
            asset = image_store.change_image(status.root, record["Image"])
            self.assertIn(f'<img src="{asset}"'.encode(), card("C2"))
            self.assertIn(b"Select the owner.", card("C2"))
            self.assertEqual(request(asset), pixels)

        def previewed_image(output: str) -> None:
            identity, instruction = output.splitlines()
            self.assertEqual(instruction, f"Put `| image {identity}` at the end of the Change-Review line.")
            asset = image_store.change_image(status.root, identity)
            self.assertTrue(asset.startswith(f"/{image_store.CHANGE_FOLDER}/{identity}/"), asset)
            self.assertEqual((status.root / asset.lstrip("/")).read_bytes(), pixels)
            self.assertEqual(request(asset), pixels)

        def no_write(args: tuple[str, ...], expected: str) -> None:
            before = listing.read_bytes()
            head = git("rev-parse", "HEAD")
            self.assertEqual(cli(*args), expected)
            self.assertEqual(listing.read_bytes(), before)
            self.assertEqual(git("rev-parse", "HEAD"), head)

        def backfill_production() -> None:
            self.assertFalse(saved("C4").get("Production"))
            output = cli("backfill-production", "--list", str(listing), "--write")
            self.assertIn(f"C4: {OWNER.id}\n", output)
            self.assertEqual(saved("C4")["Production"], OWNER.id)
            self.assertRegex(card("C4"), rb'<p class="review-source">Owner: <span[^>]*>sdlc</span>')

        def backfill_items() -> None:
            args = ("backfill-items", "--list", str(peer), "--repo", str(repo))
            trial = self.root / "trial"
            self.assertIn("in 1 slices", cli(*args, "--trial", str(trial), "--slices", "1"))
            self.assertIn("Backfill the filter report", (trial / "trial.tsv").read_text())
            plan, backup = self.root / "approved.tsv", self.root / "backup"
            inputs = ("--owner", f"{OTHER.name}={OTHER.name}")
            preview = cli(*args, "--dry-run", *inputs)
            key = f"{OTHER.name}/C90"
            self.assertIn(f"{key}\tnew item\t", preview)
            _ = plan.write_text(preview)
            approved = ("--plan", str(plan), "--backup", str(backup))
            self.assertEqual(cli(*args, *approved, *inputs), preview)
            before = peer.read_bytes()
            self.assertIn(key, cli(*args, *approved, "--write"))
            identity = saved("C90", peer)["Item"]
            self.assertIn(key, the_list.load(MORTY.id, identity).reviews)
            self.assertIn(f'data-studio-change="{key}"'.encode(), detail(identity))
            self.assertIn("Removed 1 new items.", cli(*args, "--restore", str(backup)))
            self.assertEqual(peer.read_bytes(), before)
            self.assertNotIn(identity, {entry.id for entry in the_list.records(MORTY.id)})

        def move_producer() -> None:
            output = cli("producer-move", "--from", removed_producer, "--to", OTHER.name, "--write")
            self.assertIn(f"{removed_producer} -> {OTHER.id}\n", output)
            self.assertEqual(saved("C5")["Producer"], OTHER.id)
            self.assertRegex(card("C5"), r' · Source: <span[^>]*>builds</span>'.encode())

        def joined(output: str) -> None:
            match = re.search(rf"\b{OTHER.name}/C91 -> ({OWNER.name}/C\d+)", output)
            assert match is not None, output
            key = match[1]
            self.assertFalse(peer.exists())
            row = key.split("/")[1]
            self.assertEqual(saved(row)["Item"], item.id)
            self.assertEqual(saved(row)["Change"], "Keep the filter link after join")
            self.assertIn(key, the_list.load(MORTY.id, item.id).reviews)
            self.assertIn(f'data-studio-change="{key}"'.encode(), detail(item.id))
            self.assertIn(b"Open the moved change.", card(row))

        def end_hold() -> None:
            title = "Check the filter in a kept folder"
            output = cli("add", *publish, "--change", title, "--check", "Read the notes.",
                         "--see", "The filter is visible.", "--image", image, "--hold", str(held))
            row, confirmation = output.splitlines()
            task = f"row:{OWNER.name}-{row}"
            self.assertEqual(confirmation, f"held {held} for {task}")
            self.assertEqual(scratch.holds()[str(held.resolve())]["task"], task)
            self.assertEqual(scratch.holds()[str(held.resolve())]["ended"], 0)
            linked(row, title)
            short_name = f"try-{row}"
            branch = f"{OWNER.name}-{short_name}"
            folder = self.root / short_name
            _ = git("worktree", "add", "-q", "-b", branch, str(folder), merged)
            _ = (folder / "notes.txt").write_text("Keep the unsaved notes.\n")
            layout = worktree_records.RecordedWorktreeOutput(OWNER.name, short_name, self.root / "build" / short_name)
            worktrees.write_record(worktree_records.WorktreeRecord(
                1, str(folder), branch, str(repo), merged, "main", OWNER.name, NOW.isoformat(), layout))
            output = cli("verdict", *target(row), "--verdict", "works")
            self.assertIn(f"{OWNER.name}/{row} landed\n", output)
            self.assertIn(f"{folder} kept: dirty worktree: ?? notes.txt.", output)
            self.assertEqual(saved(row)["Verdict"], "works")
            self.assertGreater(scratch.holds()[str(held.resolve())]["ended"], 0)
            self.assertEqual(note.read_text(), "Manual filter check\n")
            self.assertEqual((folder / "notes.txt").read_text(), "Keep the unsaved notes.\n")
            self.assertEqual(git("rev-parse", branch), merged)
            self.assertIn(b'aria-label="Works"', detail(saved(row)["Item"]))

        def command(check: Callable[[], None], expected: str, *args: str) -> Callable[[], None]:
            def run() -> None:
                self.assertIn(expected, cli(*args))
                check()
            return run

        production_args = ("--production", OWNER.name)
        publish = (*production_args, "--list", str(listing), "--repo", str(repo))
        ready = (*publish, "--merge-branch", "main")
        cases = (
            ("C15 withdraw", command(lambda: withdrawal("Use the new filter.", OWNER.name), "sdlc/C1 withdrawn\n",
                "withdraw", *target("C1"), "--reason", "Use the new filter.")),
            ("C17 correct-withdraw-who", command(lambda: withdrawal("Use the new filter.", "morty"),
                "sdlc/C1 withdrawal author set to morty\n",
                "correct-withdraw-who", *target("C1"), "--at", NOW.isoformat(), "--who", "morty")),
            ("C16 reopen", command(reopened, "sdlc/C1 reopened\n",
                "reopen", *target("C1"), "--reason", "Check the restored filter.")),
            ("C18 edit", command(edited, "Show the selected owner",
                "edit", *target("C2"), "--change", "Show the selected owner", "--check", "Select the owner.",
                "--see", "The owner stays selected.", "--image", str(proof))),
            ("C19 add", command(lambda: linked("C6", "Keep the owner filter"), "C6\n",
                "add", *publish, "--change", "Keep the owner filter", "--check", "Reload Studio.",
                "--see", "The owner filter stays.", "--image", image)),
            ("C20 list-ready", command(lambda: linked("C7", "Keep filters after reload"), "Keep filters after reload",
                "list-ready", *ready)),
            ("C21 live", command(lambda: linked("C8", "Release the filters"), "Release the filters",
                "live", *ready, "--merged", merged, "--step", "restart")),
            ("C22 image", lambda: previewed_image(cli("image", "--image", str(proof)))),
            ("C23 batch", command(lambda: linked("C3", "Explain the new filter"), "Explain the new filter",
                "batch", "--file", str(batch))),
            ("C24 check", lambda: no_write(("check", "--repo", str(repo), "--checkpoint", checkpoint,
                "--previous", base, "--merge-branch", "before"), "1 commit(s) carry their Change-Review lines\n")),
            ("C25 list-path", lambda: no_write(("list-path", *production_args), f"{listing}\n")),
            ("C26 showrunner", lambda: no_write(("showrunner", *production_args), f"{OWNER.name}\n")),
            ("C27 set-kind", command(lambda: self.assertEqual(saved("C2")["Kind"], "Read only"), "Read only",
                "set-kind", *target("C2"), "--kind", "Read only")),
            ("C28 backfill-production", backfill_production),
            ("C29 backfill-items", backfill_items),
            ("C31 producer-move", move_producer),
            ("C30 join-lists", lambda: joined(cli("join-lists", "--from", OTHER.name, "--to", OWNER.name))),
            ("C32 scratch", end_hold),
        )
        with (patch.dict(os.environ, environment), patch.object(change_review, "now", return_value=NOW),
              patch.object(showrunners, "NOTIFIER_STATE_DIR", notifier),
              patch.object(change_routing, "unrouted_alert_policy", change_routing.UnroutedAlertPolicy.LOG_ONLY),
              build_folders.use_build_root(self.root / "build"),
              patch.object(serve, "ReviewLinksHandler", StudioOnly), self.studio_review_server() as origin):
            address = urlsplit(origin)
            _ = request(review_page.PAGE_PATH, 404)
            _ = request(review_page.PAGE_PATH, 404, method="POST")
            for label, check in cases:
                with self.subTest(command=label):
                    check()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_legacy_feedback_reply_has_no_new_answer_mark(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            page = replace(page, rows=('C1',))
            words = 'Keep the filter visible.'
            reply = 'The filter now stays visible.'
            change_review.record_review_log(page.review_list, 'C1', 'feedback: ' + words, page.production,
                                            event_time=NOW)
            request = status.ask(page, 'C1', words, kind='feedback')
            assert isinstance(request, change_page.QuestionDelivery)
            answered = status.save_question_answer(page, 'C1', request.question_id, reply, author=OWNER.id)
            assert isinstance(answered, datetime)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: ' + reply, page.production, OWNER.id,
                                            event_time=answered)
            self.check_studio_linked_changes(r"""
 turn();
 await openRow(row(1));
 await openChange(1);
 const exchange=change(1).querySelector('[data-change-exchange]');
 check(exchange?.textContent.includes('Feedback from nate'),'The exchange shows feedback.');
 check(exchange?.textContent.includes('The filter now stays visible.'),'The exchange shows the reply.');
 check(!change(1).querySelector('[data-new-answer]'),'The change has no New answer mark.');
 check(!row(1).querySelector('[data-new-answer]'),'The item has no New answer mark.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_question_reply_files_on_the_removed_item(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            report = the_list.ListReport(the_list.ReportKind.VALIDATION, 'sdlc/C1', 'Check the window.')
            destination = investigation.ListDestination(MORTY.id, item.number)
            self.assertEqual(the_list.file_report(MORTY.id, report, item.title, owner=OWNER.id,
                                 producer=item.producer, unit=item.unit, source='nate', reservation=destination),
                             destination)
            change_review.record_review_log(page.review_list, 'C1', f'moved to List item {item.number}', page.production)
            self.ask_first_linked_change_question()
            _ = the_list.close(MORTY.id, item.id, 'Removed.', source=the_list.PAGE_SOURCE)

            reply = 'The window stays open.'
            self.answer_linked_change(page, status, 'C1', reply)

            saved = the_list.load(MORTY.id, item.id)
            self.assertIs(saved.state, the_list.ItemState.CLOSED)
            self.assertEqual([entry.what.words for entry in saved.log if isinstance(entry.what, the_list.ReturnedAnswer)],
                             [reply])

    def test_linked_change_reply_files_on_the_item_with_a_separate_validation_report(self) -> None:
        item, page, status = self.linked_change_records()
        reply = 'The window stays open.'
        with patch.object(change_review, '_commit'):
            for row in ('C1', 'C2'):
                self.save_linked_change_request(item, status, row, 'validate', 'Check the window.')
                validation = status.slots(page, row).validation
                assert isinstance(validation, change_page.ValidationRequested)
                result = change_review.save_verdict(page.review_list, row, 'not works: The window closes.',
                                                    page.production, validation_id=validation.attempt)
                self.assertIsInstance(result, change_review.VerdictSaved)
            original, report = the_list.records(MORTY.id)
            self.assertEqual(original.id, item.id)
            self.assertIn('sdlc/C2', original.reviews)
            self.assertEqual(report.reviews, ())
            assert isinstance(report.report, the_list.ListReport)
            self.assertEqual(report.report.evidence_key, 'sdlc/C2')

            self.save_linked_change_request(item, status, 'C2', 'question', 'Does the window stay open?')
            request = status.slots(page, 'C2').question
            assert isinstance(request, change_page.OpenQuestion)
            _ = list_page.submit(status.root, urlencode(self.fields(original, 'remove')), status)
            self.answer_linked_change(page, status, 'C2', reply)
            self.assertFalse(change_page.answer_item('sdlc/C2', reply, request.question_id, status))

        saved = the_list.load(MORTY.id, item.id)
        self.assertIs(saved.state, the_list.ItemState.CLOSED)
        self.assertEqual([entry.what.words for entry in saved.log if isinstance(entry.what, the_list.ReturnedAnswer)],
                         [reply])
        self.assertFalse(the_list.load(MORTY.id, report.id).filed_exchanges)

    def test_removed_item_keeps_a_change_reply_that_nate_already_read(self) -> None:
        item, page, status = self.linked_change_records()
        reply = 'The window stays open.'
        with patch.object(change_review, '_commit'):
            self.save_linked_change_request(item, status, 'C1', 'validate', 'Check the window.')
            validation = status.slots(page, 'C1').validation
            assert isinstance(validation, change_page.ValidationRequested)
            result = change_review.save_verdict(page.review_list, 'C1', 'not works: The window closes.',
                                                page.production, validation_id=validation.attempt)
            self.assertIsInstance(result, change_review.VerdictSaved)
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', reply)
            saved = the_list.load(MORTY.id, item.id)
            _ = list_page.submit(status.root, urlencode(self.rendered_list_read(saved, status)), status)
            saved = the_list.load(MORTY.id, item.id)
            _ = list_page.submit(status.root, urlencode(self.fields(saved, 'remove')), status)

        closed = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
        self.assertTrue(closed.get('detail_closed'))
        self.assertIn(reply, closed.get('detail_html', ''))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual([entry.what.words for entry in saved.log if isinstance(entry.what, the_list.ReturnedAnswer)],
                         [reply])
        self.assertFalse(the_list.unread_answer_ids(saved))

    def test_mark_read_locks_images_before_the_list(self) -> None:
        item, page, status = self.linked_change_records()
        image_lock = change_routing.review_root() / '.change-image-references.lock'
        keeper_lock = the_list.folder(MORTY.id) / '.lock'
        probes: list[file_lock.LockAvailability] = []

        @contextmanager
        def list_lock(path: Path) -> Generator[file_lock.LockResult]:
            if path == keeper_lock:
                probes.append(file_lock.probe_existing_exclusive(image_lock))
            with file_lock.exclusive(path) as result:
                yield result

        with patch.object(change_review, '_commit'):
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            saved = the_list.load(MORTY.id, item.id)
            fields = self.rendered_list_read(saved, status)
            with patch.object(record_store, 'exclusive', side_effect=list_lock):
                _ = list_page.submit(status.root, urlencode(fields), status)

        self.assertEqual(probes, [file_lock.LockAvailability.HELD])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_old_feedback_reply_does_not_mark_a_new_question_unread(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            page = replace(page, rows=('C1',))
            feedback = 'Keep the filter visible.'
            reply = 'The filter now stays visible.'
            change_review.record_review_log(page.review_list, 'C1', 'feedback: ' + feedback, page.production,
                                            event_time=NOW)
            request = status.ask(page, 'C1', feedback, kind='feedback')
            assert isinstance(request, change_page.QuestionDelivery)
            answered = status.save_question_answer(page, 'C1', request.question_id, reply, author=OWNER.id)
            assert isinstance(answered, datetime)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: ' + reply, page.production, OWNER.id,
                                            event_time=answered)
            pages = (console.ConsolePage('studio', 'Studio', 'clapperboard', 'Studio',
                                        console.AvailablePage(studio_page.PAGE_PATH), list_page.waiting_updates),)
            self.assertEqual(console.news(status.root, pages, 'studio'), ())
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 press(1,'question','Can I clear the filter?');
 await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Can I clear the filter?'),
             'the new question');
 check(!change(1).querySelector('[data-new-answer]'),'The change has no New answer mark.');
 check(!row(1).querySelector('[data-new-answer]'),'The item has no New answer mark.');
""")
            self.assertEqual(console.news(status.root, pages, 'review'), ())
            self.answer_linked_change(page, status, 'C1', reply)
            self.assertEqual(console.news(status.root, pages, 'review'), ('studio',))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_quick_fault_undo_names_the_recipients(self) -> None:
        with self.studio_linked_changes_fixture():
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 const read=window.fetch;
 const hold='/send-hold/'+'a'.repeat(24);
 window.fetch=(url,options={})=>{
  if(options.method==='POST' && new Headers(options.headers).get('X-Undo-Hold')==='1')
   return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  if(url===hold+'/undo') return Response.json({outcome:'undone'});
  return read(url,options);
 };
 thumb(1,'not works').click();
 const toast=()=>document.querySelector('[data-send-undo]');
 await ready(toast,'the Undo toast');
 check(toast().querySelector('span').textContent==='Sent to builds and morty.',
       'The Undo toast names the owner and producer.');
 check(!change(1).querySelector('details').open,'The change stays collapsed.');
 toast().querySelector('button').click();
 await ready(()=>!toast(),'the Undo toast closes');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_second_question_keeps_the_previous_answer_unread(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(1).querySelector('.question-unread'),'the unread answer');
 press(1,'question','Does this also work on Images?');
 await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Does this also work on Images?'),
             'the second question');
 check(change(1).querySelector('summary [data-new-answer]'),'The change keeps its New answer mark.');
 check(row(1).querySelector('.list-row [data-new-answer]'),'The item keeps its New answer mark.');
 check(answerChip().dataset.filterCount==='1','The item stays in Answers.');
 const exchange=change(1).querySelector('[data-change-exchange]').textContent;
 const first=exchange.indexOf('Does the window stay open?');
 const answer=exchange.indexOf('The window stays open.');
 const second=exchange.indexOf('Does this also work on Images?');
 check(first>=0 && first<answer && answer<second,'The first answer appears between the two questions.');
""")
            self.answer_linked_change(page, status, 'C1', 'It also works on Images.')
            self.check_studio_linked_changes(r"""
 turn();
 const exchange=()=>change(1).querySelector('[data-change-exchange]')?.textContent;
 await ready(()=>exchange()?.includes('It also works on Images.'),'the second answer');
 const parts=['Does the window stay open?','The window stays open.',
              'Does this also work on Images?','It also works on Images.'];
 const positions=parts.map(words=>exchange().indexOf(words));
 check(positions.every((position,index)=>position>(positions[index-1] ?? -1)),
       'Both answers appear under their questions.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_follow_up_keeps_a_question_saved_only_in_its_slot(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            legacy_id = 'legacy-question'
            stamp = NOW - timedelta(minutes=2)
            with status.locked():
                slots = status.slots(page, 'C1')
                answer = change_page.AnsweredQuestion(legacy_id, 'Which layout fits?', 'The wide layout fits.')
                status.write_slots(page, 'C1', replace(slots, question=answer), answered_at=stamp, answered_by=OWNER.id)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: The wide layout fits.', page.production,
                OWNER.id, feedback_request_id=legacy_id, event_time=stamp)
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 check(change(1).querySelector('[data-change-exchange]').textContent.includes('Which layout fits?'),
       'The card shows the question from the delivery record.');
 press(1,'question','Which view uses it?');
 await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Which view uses it?'),
             'the follow-up');
""")
            saved_log = change_page.answer_row(replace(page, rows=('C1',)), 'C1')['Review log']
            self.assertIn('question: Which layout fits?', saved_log)
            self.answer_linked_change(page, status, 'C1', 'The Images view uses it.')
            self.check_studio_linked_changes(r"""
 turn();
 const exchange=()=>change(1).querySelector('[data-change-exchange]');
 await ready(()=>exchange()?.textContent.includes('The Images view uses it.'),'the follow-up answer');
 const words=[...exchange().querySelectorAll('p')].map(p=>p.textContent);
 check(words.join('|')==='Which layout fits?|The wide layout fits.|Which view uses it?|The Images view uses it.',
       'The exchange keeps both questions and answers in order. Found: '+words.join('|'));
 check(exchange().querySelectorAll('.question-unread').length===2,'Both answers stay unread.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_follow_up_keeps_a_read_legacy_reply(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            stamp = NOW - timedelta(minutes=2)
            question = change_page.AnsweredQuestion('old-question', 'Which layout fits?', 'Use the wide layout.\n')
            with status.locked():
                slots = status.slots(page, 'C1')
                status.write_slots(page, 'C1', replace(slots, question=question))
            change_review.record_review_log(page.review_list, 'C1', 'Answer: Use the wide layout.',
                                            page.production, OWNER.id, event_time=stamp)
            change_review.record_review_log(page.review_list, 'C1', 'Marked read', page.production, event_time=NOW)
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 check(answerChip().dataset.filterCount==='0','The item starts outside Answers.');
 press(1,'question','Which view uses it?');
 await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Which view uses it?'),
             'the follow-up');
 check(answerChip().dataset.filterCount==='0','The follow-up keeps the item outside Answers.');
 const exchange=change(1).querySelector('[data-change-exchange]');
 check(!exchange.querySelector('.question-unread'),'The original answer stays read.');
 check([...exchange.querySelectorAll('p')].map(p=>p.textContent).join('|')===
       'Which layout fits?|Use the wide layout.|Which view uses it?','The exchange shows the original answer once.');
""")
            saved = change_page.answer_row(replace(page, rows=('C1',)), 'C1')
            log = cast(list[dict[str, str]], json.loads(saved['Review log']))
            answers = [event for event in log if event['words'].startswith('Answer: ')]
            self.assertEqual(answers, [{'time': stamp.isoformat(), 'who': OWNER.id, 'words': 'Answer: Use the wide layout.'}])
            self.assertEqual(the_list.load(MORTY.id, item.id).state, item.state)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_verdicts_work_during_a_question_or_check(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, deliveries):
            self.ask_first_linked_change_question()
            self.check_studio_linked_changes(r"""
 check(!thumb(1,'works').disabled && !thumb(1,'not works').disabled,
       'Both thumbs stay available during a question.');
 thumb(1,'not works').click();
 await ready(()=>thumb(1,'not works').getAttribute('aria-pressed')==='true','Does not work during a question');
""")
            self.assertIsInstance(status.slots(page, 'C1').question, change_page.OpenQuestion)
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 await openChange(2);
 press(2,'validate','Please check the recipient hint.');
 await ready(()=>change(2).querySelector('.change-check-pending'),'the pending check');
 check(!thumb(2,'works').disabled && !thumb(2,'not works').disabled,
       'Both thumbs stay available during a check.');
 await ready(()=>button(2,'question'),'Ask question during the check');
 press(2,'question','Does it work on phones?');
 await ready(()=>change(2).querySelector('[data-change-exchange]')?.textContent.includes('Does it work on phones?'),
             'the question during the check');
 change(2).querySelector('summary').click();
 thumb(2,'works').click();
 await ready(()=>thumb(2,'works').getAttribute('aria-pressed')==='true','Works during a check');
 check(!change(2).querySelector('.change-check-pending'),'The verdict ends the check.');
 check(!change(2).querySelector('details').open,'The change stays collapsed.');
""")
            self.assertIsInstance(status.slots(page, 'C2').question, change_page.OpenQuestion)
            self.answer_linked_change(page, status, 'C2', 'It works on phones.')
            self.assertFalse(status.slots(page, 'C2').validation_requested)
            self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.WORKING)
            check = next(delivery for delivery in deliveries if delivery.row == 'C2')
            stale = change_review.save_verdict(page.review_list, 'C2', 'works', page.production,
                                               validation_id=check.attempt)
            self.assertIsInstance(stale, change_review.VerdictRefused)
            self.check_studio_linked_changes(r"""
 turn();
 await openChange(2);
 await ready(()=>change(2).querySelector('.question-unread'),'the answer after Works');
 check(change(2).querySelector('[data-change-exchange]').textContent.includes('It works on phones.'),
       'The closed change shows the reply.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_showrunner_verdict_preserves_the_linked_change_question(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            attempt = status.begin(page, 'C1', 'validation', 'Check the recipient hint.', recipients=(OWNER.id,))
            with status.locked():
                slots = status.slots(page, 'C1')
                _ = status.ask_locked(page, 'C1', slots, 'Does it work on phones?', (OWNER.id,),
                                      'question', question_id='list-phone', during_validation=True)
            saved = change_review.save_verdict(page.review_list, 'C1', 'works', page.production, validation_id=attempt)
            self.assertIsInstance(saved, change_review.VerdictSaved)
            self.assertFalse(status.slots(page, 'C1').validation_requested)
            self.answer_linked_change(page, status, 'C1', 'It works on phones.')
            retry = change_review.save_verdict(page.review_list, 'C1', 'works', page.production, validation_id=attempt)
            assert isinstance(retry, change_review.VerdictSaved)
            self.assertIn('already has this verdict', retry.lines[0])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_answered_question_marks_its_linked_change_answer_read(self) -> None:
        item = self.answered_list_question()
        with self.studio_linked_changes_fixture(item) as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 turn();
 await ready(()=>change(1)?.querySelector('.question-unread'),'the unread change answer');
 itemRead().click();
 await ready(()=>row(1)?.dataset.state==='Closed','the closed Question item');
""")
        saved = the_list.load(MORTY.id, item.id)
        self.assertFalse(the_list.unread_answer_ids(saved))
        change = review_page.read_linked_changes(status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())['sdlc/C1']
        self.assertIsNone(review_page.linked_change_answer(change))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_answered_question_refuses_read_when_a_linked_answer_arrives(self) -> None:
        item = self.answered_list_question()
        with self.studio_linked_changes_fixture(item) as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            item = the_list.load(MORTY.id, item.id)
            stale = self.rendered_list_read(item, status)
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            with self.assertRaisesRegex(the_list.ListError, 'A new answer arrived'):
                _ = list_page.submit(status.root, urlencode(stale), status)
            stale = self.rendered_list_read(item, status)
            cutoff = datetime.fromisoformat(stale['change_read'].split(',', 1)[0])
            change_review.record_review_log(page.review_list, 'C2', 'Answer: The labels fit.',
                                            page.production, OWNER.id, event_time=cutoff + timedelta(minutes=1))
            with self.assertRaisesRegex(the_list.ListError, 'A new answer arrived'):
                _ = list_page.submit(status.root, urlencode(stale), status)
            self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.ANSWERED)
            keys = {'sdlc/C1', 'sdlc/C2'}
            changes = review_page.read_linked_changes(status.root, keys, staff.snapshot(), zone=user_zone())
            self.assertEqual(set(changes), keys)
            self.assertTrue(all(review_page.linked_change_answer(change) is not None for change in changes.values()))
            self.check_studio_linked_changes(r"""
 itemRead().click();
 const detail=()=>recordDetails(row(1));
 await ready(()=>detail().querySelector('[data-send-status]')?.textContent.includes('A new answer arrived'),
             'the stale read message');
 check(state()==='Answered','The stale read keeps the Question open.');
""")
            fresh = self.rendered_list_read(item, status)
            _ = list_page.submit(status.root, urlencode(fresh), status)
            self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_waiting_question_marks_all_shown_answers_read(self) -> None:
        item = self.studio_team_question()
        with self.studio_linked_changes_fixture(item) as (_, page, status, _deliveries):
            for native, row in ((False, 'C1'), (True, 'C2')):
                with self.subTest(native=native):
                    stamp = NOW + timedelta(minutes=1 if native else 0)
                    change_review.record_review_log(page.review_list, row, 'Answer: The window stays open.',
                                                    page.production, OWNER.id, event_time=stamp)
                    if native:
                        key = 'submission/question/waiting-with-answer'
                        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, 'followup:1',
                            list_exchange.Direction.ANSWER_TO_NATE, 'Which layout fits?', stamp, list_exchange.Nate.USER,
                            OTHER.id, list_exchange.ExchangeAnswer('Use the wide layout.', stamp, list_exchange.AnswerRead.UNREAD))
                        with the_list.lock_exchange_source(key) as source:
                            _ = the_list.file_exchanges(source, (exchange,), exchange.question,
                                linked=investigation.ListDestination(MORTY.id, item.number), owner=OTHER.id, members=staff.snapshot())
                    item = the_list.load(MORTY.id, item.id)
                    self.assertEqual((item.state, item.marks), (the_list.ItemState.NEW, {the_list.ItemMark.NEEDS_ME}))
                    _ = list_page.submit(status.root, urlencode(self.rendered_list_read(item, status)), status)
                    self.assertFalse(the_list.unread_answer_ids(the_list.load(MORTY.id, item.id)))
                    change = review_page.read_linked_changes(
                        status.root, {'sdlc/'+row}, staff.snapshot(), zone=user_zone())['sdlc/'+row]
                    self.assertIsNone(review_page.linked_change_answer(change))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_binds_a_copied_change_form(self) -> None:
        target = self.add("Check the change form")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 row(1).querySelector('.list-toggle').click();
 await openRow(row(2));
 const link=recordDetails(row(2)).querySelector('[data-list-linked-card]');
 link.click();
 const card=()=>dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const form=()=>card().querySelector('[data-review-form]');
 check(dialog.open && !!form(),'The dialog copies the loaded form.');
 close();link.click();
 check(!!form(),'The dialog copies the loaded form again.');
 const post=window.fetch.bind(window),requests=[];
 window.fetch=(url,options)=>{
  if(options?.method==='POST' && new URL(url,location.href).pathname==='/console/studio/card')
   requests.push(new URLSearchParams(options.body).get('outcome'));
  return post(url,options);
 };
 const send=(action,words)=>{
  form().elements.feedback.value=words;
  form().elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form().querySelector('[value="'+action+'"]').click();
 };
 send('feedback','Keep the window open.');
 await ready(()=>form()?.closest('.studio-change-card').textContent.includes('Keep the window open.'),
             'feedback from the copied form');
 send('question','Which window stays open?');
 await ready(()=>card().querySelector('[data-change-exchange]')?.textContent.includes('Which window stays open?'),
             'the question from the copied form');
 check(requests.join()==='feedback,question','Each button sends one request.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_after_a_refused_title_edit(self) -> None:
        target = self.add('Check the original title')
        source = self.add('Check the linked item')
        _ = the_list.update(MORTY.id, source.id, {'related_to': (target.number,)}, source='morty')
        with self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const item=dialog.querySelector('[data-list-item]');
 item.querySelector('[data-edit-title]').click();
 item.querySelector('[data-title-editor]').elements.title.value='Keep my title draft';
""")
            _ = the_list.update(MORTY.id, target.id, {'title': 'Read the new title'}, source='morty')
            self.check_studio_linked_changes(r"""
 const item=dialog.querySelector('[data-list-item]');
 const title=()=>item.querySelector('[data-label="Item"] strong').textContent;
 const form=item.querySelector('[data-title-editor]');
 let reads=0;
 const fetchItem=window.fetch.bind(window);
 window.fetch=(url,options)=>{
  if(new URL(url,location.href).searchParams.has('item-state')) reads++;
  return fetchItem(url,options);
 };
 const save=()=>form.querySelector('button[type="submit"]').click();
 const notice=item.querySelector('[data-title-error]');
 save();
 await ready(()=>!notice.hidden && !form.elements.title.disabled,'the refused title save');
 check(notice.textContent.includes('The title changed.'),'The editor shows the refusal.');
 check(dialog.open && !form.hidden,'The dialog and editor stay open.');
 check(reads===1 && title()==='Read the new title' && dialog.querySelector('h2').textContent.endsWith(title()),
       'One refresh applies the current title to the row and dialog.');
 check(form.elements.title.value==='Keep my title draft','The title editor keeps the draft.');
 check(document.activeElement===form.elements.title,'Focus returns to the title editor.');
 save();
 await ready(()=>form.hidden && title()==='Keep my title draft','the saved title');
""")
        self.assertEqual(the_list.load(MORTY.id, target.id).title, 'Keep my title draft')

        with self.subTest(title="a newer title names a different picture"):
            first, second = self.register_picture_links("First picture", "Second picture")
            item = self.add(f"Check {first}")
            fields = self.fields(item, "edit-title", words=json.dumps([item.title, "Keep my draft"]))
            current = the_list.update(MORTY.id, item.id, {"title": f"Check {second}"}, source="morty")
            with self.assertRaisesRegex(the_list.ListError, "The title changed"):
                _ = list_page.save_action(self.root / "reviews", urlencode(fields))
            self.assertEqual(the_list.load(MORTY.id, item.id), current)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_after_a_refused_mark_read(self) -> None:
        target = self.answered_list_question()
        source = self.add("Check the linked Question")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            self.check_studio_linked_changes(r"""
 row(1).querySelector('.list-toggle').click();
 await openRow(row(2));
 await openLinked(2);
 const card=dialog.querySelector('[data-studio-change="sdlc/C1"]');
 if(!card.querySelector('details').open) card.querySelector('summary').click();
 await ready(()=>card.querySelector('[data-change-exchange]'),'the question in the dialog');
""")
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const overlay=()=>dialog.querySelector('[data-list-item]');
 const read=()=>overlay()?.querySelector('[data-feedback-form] [value="read"]');
 const notice=()=>overlay()?.querySelector('[data-feedback-form] [data-send-status]');
 read().focus();read().click();
 await ready(()=>notice()?.textContent.includes('A new answer arrived'),'the stale read refusal');
 check(dialog.open && overlay().dataset.state==='Answered','The first press leaves the Question open.');
 await ready(()=>overlay()?.querySelector('[data-change-exchange]')?.textContent.includes('The window stays open.'),
             'the new answer in the same dialog');
 check(notice().textContent.includes('A new answer arrived'),
       'The refreshed dialog keeps the refusal message.');
 check(document.activeElement===read(),'Focus returns to Mark read.');
 read().click();
 await ready(()=>!dialog.open,'the closed Question');
""")
            self.assertIs(the_list.load(MORTY.id, target.id).state, the_list.ItemState.CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_after_a_refused_verdict(self) -> None:
        target = self.add("Check the change form")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            self.check_studio_linked_changes(r"""
 row(1).querySelector('.list-toggle').click();
 await openRow(row(2));
 await openLinked(2);
 const card=dialog.querySelector('[data-studio-change="sdlc/C1"]');
 if(!card.querySelector('details').open) card.querySelector('summary').click();
 await ready(()=>card.querySelector('[data-change-exchange]'),'the question in the dialog');
""")
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const card=()=>dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const works=()=>card().querySelector('[data-change-verdict="works"]');
 const form=()=>card().querySelector('[data-review-form]');
 form().elements.feedback.value='The desktop layout fits.';
 form().elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 works().focus();works().click();
 await ready(()=>card().querySelector('[data-change-notice]').textContent.includes('This change changed'),
             'the refusal');
 await ready(()=>card().querySelector('[data-change-exchange]')?.textContent.includes('The window stays open.'),
             'the refreshed answer');
 check(dialog.open && card().querySelector('details').open,'The dialog and change stay open.');
 check(form().elements.feedback.value==='The desktop layout fits.','The draft stays in Your words.');
 check(card().querySelector('[data-change-notice]').textContent.includes('This change changed'),
       'The refreshed change keeps the refusal message.');
 check(document.activeElement===works(),'Focus returns to Works.');
 works().click();
 await ready(()=>works().getAttribute('aria-pressed')==='true','the saved verdict');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_after_a_refused_question_or_feedback(self) -> None:
        target = self.add("Check the change form")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const card=number=>dialog.querySelector('[data-studio-change="sdlc/C'+number+'"]');
 const form=number=>card(number).querySelector('[data-review-form]');
 const post=window.fetch.bind(window), refused=new Set();
 window.fetch=(url,options)=>{
  if(options?.method==='POST' && new URL(url,location.href).pathname==='/console/studio/card'){
   const action=new URLSearchParams(options.body).get('outcome');
   if(['question','feedback'].includes(action) && !refused.has(action)){
    refused.add(action);
    return Promise.resolve(new Response(JSON.stringify({reason:'The change changed.'}),{status:400}));
   }
  }
  return post(url,options);
 };
 for(const [number,action,words] of [[1,'question','Does the window stay open?'],[2,'feedback','Keep the label visible.']]){
  card(number).querySelector('summary').click();
  await ready(()=>form(number),'the change form');
  const original=form(number);
  original.elements.feedback.value=words;
  original.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  original.querySelector('[value="'+action+'"]').click();
  await ready(()=>form(number) && form(number)!==original,'the refreshed '+action+' form');
  check(dialog.open && card(number).querySelector('details').open,'The dialog and change stay open.');
  check(form(number).elements.feedback.value===words,'The refreshed form keeps the draft.');
  check(card(number).querySelector('[data-change-notice]').textContent==='The change changed.',
       'The refreshed form keeps the refusal message.');
  form(number).querySelector('[value="'+action+'"]').click();
  await ready(()=>card(number).querySelector('.studio-change-card')?.textContent.includes(words),'the saved '+action);
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_updates_row_and_detail_after_a_fault(self) -> None:
        target = self.add("Check the saved state", the_list.ItemState.DELIVERED, owner=OTHER.id)
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const overlay=()=>dialog.querySelector('[data-list-item]');
 const down=()=>overlay().querySelector('[data-change-verdict="not works"]');
 down().click();
 await ready(()=>down().getAttribute('aria-pressed')==='true','the saved fault');
 check(overlay().querySelector('.list-row .list-state').textContent==='Working' && overlay().dataset.state==='Working',
       'The row shows Working.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_keeps_legacy_questions_with_their_answers(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            for index, (words, identity) in enumerate((
                ('Question: Which layout fits?', ''),
                ('Answer: The wide layout fits.', ''),
                ('Question: Which view uses it?', ''),
                ('Answer: The Images view uses it.', ''),
                ('Marked read', ''),
                ('question: Does it work on phones?', 'list-third'),
                ('Answer: It works on phones.', 'answer:list-third'),
            )):
                change_review.record_review_log(page.review_list, 'C1', words, page.production, OWNER.id,
                    feedback_request_id=identity, event_time=NOW + timedelta(minutes=index))
            self.assertIsNotNone(review_page.linked_change_answer(review_page.read_linked_changes(
                status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())['sdlc/C1']))
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 const exchange=change(1).querySelector('[data-change-exchange]')?.textContent ?? '';
 const parts=['Which layout fits?','The wide layout fits.','Which view uses it?',
              'The Images view uses it.','Does it work on phones?','It works on phones.'];
 const positions=parts.map(words=>exchange.indexOf(words));
 check(positions.every((position,index)=>position>(positions[index-1] ?? -1)),
       'The exchange keeps all three questions with their answers.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_updates_its_thumb_and_count_after_save(self) -> None:
        target = self.add("Keep the New item window usable")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const overlay=()=>dialog.querySelector('[data-list-item]');
 const up=()=>overlay().querySelector('[data-change-verdict="works"]');
 const closed=()=>overlay().querySelector('.list-changes>h3').textContent;
 check(dialog.open && closed()==='Changes · 0 of 5 closed','The dialog shows the open changes.');
 up().click();
 await ready(()=>up().getAttribute('aria-pressed')==='true' && closed()==='Changes · 1 of 5 closed',
             'the verdict and count in the dialog');
 check(dialog.open && overlay().dataset.number==='1','The linked item dialog remains open.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_the_unread_mark_and_read_request(self) -> None:
        target = self.add("Check the change answers")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            self.check_studio_linked_changes(r"""
 itemRead().click();
 await ready(()=>!itemRead(),'the item read before any change reply');
 await openRow(row(2));
 await openLinked(2);
 const overlay=dialog.querySelector('[data-list-item]');
 const card=overlay.querySelector('[data-studio-change="sdlc/C1"]');
 if(!card.querySelector('details').open) card.querySelector('summary').click();
 await ready(()=>card.querySelector('[data-change-exchange]'),'the question in the dialog');
 check(!overlay.querySelector('[data-feedback-form] [value="read"]'),'Mark read starts absent.');
""")
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const overlay=dialog.querySelector('[data-list-item]');
 turn();
 await ready(()=>overlay.querySelector('[data-change-exchange]')?.textContent.includes('The window stays open.'),
             'the first change answer');
 check(overlay.querySelector('[data-label="State"] [data-new-answer]'),'The item row shows New answer.');
 check(overlay.querySelector('[data-feedback-form] [value="read"]'),'The dialog shows Mark read.');
""")
            change_review.record_review_log(page.review_list, 'C2', 'Answer: The labels fit.',
                                            page.production, OWNER.id, event_time=NOW)
            self.check_studio_linked_changes(r"""
 const overlay=dialog.querySelector('[data-list-item]');
 const read=()=>overlay.querySelector('[data-feedback-form] [value="read"]');
 read().focus();
 turn();
 await ready(()=>overlay.querySelector('[data-studio-change="sdlc/C2"] [data-new-answer]'),'the second change answer');
 check(document.activeElement===read(),'The refresh keeps focus on Mark read.');
 read().click();
 await ready(()=>!overlay.querySelector('[data-label="State"] [data-new-answer]'),'both answers marked read');
 check(dialog.open && overlay.dataset.state==='Working','Mark read keeps the item open in its original state.');
 check(!read(),'Mark read disappears after both answers are read.');
""")
            keys = {'sdlc/C1', 'sdlc/C2'}
            changes = review_page.read_linked_changes(status.root, keys, staff.snapshot(), zone=user_zone())
            self.assertEqual(set(changes), keys)
            self.assertTrue(all(review_page.linked_change_answer(change) is None for change in changes.values()))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_defers_the_answer_refresh_until_park_closes(self) -> None:
        target = self.add("Check the change answers")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const overlay=dialog.querySelector('[data-list-item]');
 overlay.querySelector('[data-later-toggle]').click();
 overlay.querySelector('[data-later-choose]').click();
 check(dateTimePickerOpen(overlay),'The Park picker opens.');
""")
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const overlay=dialog.querySelector('[data-list-item]');
 const changeAnswer=()=>overlay.querySelector('[data-studio-change="sdlc/C1"] [data-new-answer]');
 const rowAnswer=()=>overlay.querySelector('.list-row [data-new-answer]');
 const read=()=>overlay.querySelector('[data-feedback-form] [value="read"]');
 const readRequest=()=>overlay.querySelector('[data-feedback-form] [name="change_read"]');
 const before=[rowAnswer(),read(),readRequest()];
 await refreshList();
 check(!changeAnswer(),'The change keeps its previous snapshot.');
 check(rowAnswer()===before[0] && read()===before[1] && readRequest()===before[2],
       'The item keeps its previous snapshot.');
 overlay.querySelector('[data-later-toggle]').click();
 await ready(()=>changeAnswer() && rowAnswer() && read() && readRequest(),'the answer and Mark read after Park closes');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_keeps_the_custom_park_time_during_an_answer_refresh(self) -> None:
        target = self.add("Check the change answers")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const overlay=dialog.querySelector('[data-list-item]');
 const card=overlay.querySelector('[data-studio-change="sdlc/C1"]');
 if(!card.querySelector('details').open) card.querySelector('summary').click();
 await ready(()=>card.querySelector('[data-change-exchange]'),'the question in the dialog');
 const form=overlay.querySelector('[data-feedback-form]');
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-choose]').click();
 const time=form.querySelector('[data-later-time]');
 time.value='1930';
 time.dispatchEvent(new Event('input',{bubbles:true}));
 time.focus();
 window.parkDraft={form,time,until:form.elements.until.value};
 check(Boolean(parkDraft.until),'The picker has a custom date and time.');
""")
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const overlay=dialog.querySelector('[data-list-item]');
 await refreshList();
 const {form,time,until:chosenTime}=parkDraft;
 check(form.isConnected && !form.querySelector('[data-later-custom]').hidden,'The Park picker stays open.');
 check(form.elements.until.value===chosenTime && time.value==='1930','The picker keeps the date and time.');
 check(document.activeElement===time,'The picker keeps focus on Time.');
 form.querySelector('[data-later-toggle]').click();
 await ready(()=>overlay.querySelector('[data-feedback-form] [name="change_read"]'),
             'the updated Mark read request');
 check(overlay.querySelector('[data-change-exchange]')?.textContent.includes('The window stays open.'),
       'The exchange shows the answer after Park closes.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_both_states_when_an_answer_arrives(self) -> None:
        target = self.add("Check the change answers", the_list.ItemState.NEW)
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes(r"""
 const rowsReady=()=>row(1) && row(2);
 if(!rowsReady()) turn();
 await ready(rowsReady,'both List rows');
 await openRow(row(2));
 const overlay=await openLinked(2);
 check(overlay.isConnected && overlay.querySelector('.list-row .list-state').textContent==='New',
       'The open dialog header starts at New.');
""")
            _ = the_list.update(MORTY.id, target.id, {'state': the_list.ItemState.WORKING}, source='morty')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const overlay=await readyLinkedItem();
 turn();
 await ready(()=>overlay.querySelector('[data-studio-change="sdlc/C1"] [data-new-answer]'),'the change answer');
 check(overlay.isConnected && overlay.querySelector('.list-row .list-state').textContent==='Working' &&
       overlay.dataset.state==='Working',
       'The header shows Working.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_a_showrunner_verdict_and_keeps_the_draft(self) -> None:
        target = self.add('Keep the New item window usable')
        source = self.add('Check the linked item')
        _ = the_list.update(MORTY.id, source.id, {'related_to': (target.number,)}, source='morty')
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 await openLinked(2);
 const card=()=>dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const form=()=>card().querySelector('[data-review-form]');
 card().querySelector('summary').click();
 await ready(()=>form(),'the change form');
 form().querySelector('[value="validate"]').click();
 await ready(()=>card().querySelector('.change-check-pending') && form(),'the pending check');
 const words=form().elements.feedback;
 words.focus();
 words.value='Keep the window draft.';
 words.setSelectionRange(5,15);
 words.dispatchEvent(new Event('input',{bubbles:true}));
""")
            validation = status.slots(page, 'C1').validation
            assert isinstance(validation, change_page.ValidationRequested)
            result = change_review.save_verdict(page.review_list, 'C1', 'works: The window stays open.', page.production,
                                                validation_id=validation.attempt)
            self.assertIsInstance(result, change_review.VerdictSaved)
            _ = the_list.update(MORTY.id, target.id, {'title': 'The current item title'}, source='morty')
            self.check_studio_linked_changes(r"""
 const card=()=>dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const count=()=>dialog.querySelector('.list-changes>h3').textContent;
 check(count()==='Changes · 0 of 5 closed','The dialog starts with no closed changes.');
 const read=window.fetch.bind(window);
 window.fetch=async (url,options)=>{
  const response=await read(url,options);
  if(new URL(url,location.href).searchParams.get('change-card')==='sdlc/C1'){
   const words=card().querySelector('[data-review-form]').elements.feedback;
   check(document.activeElement===words,'The draft stays editable during the read.');
   words.setRangeText('current ',9,9,'preserve');
   words.setSelectionRange(5,15);
   words.dispatchEvent(new Event('input',{bubbles:true}));
  }
  return response;
 };
 turn();
 await ready(()=>count()==='Changes · 1 of 5 closed' && card().querySelector('[data-review-form]'),
             'the fresh verdict and closed count');
 check(dialog.open && card().querySelector('details').open,'The item dialog and change stay open.');
 check(!card().querySelector('.change-check-pending'),'Works removes the pending check icon.');
 check(card().querySelector('[data-change-verdict="works"]').getAttribute('aria-pressed')==='true',
       'The change shows the Works verdict.');
 const words=card().querySelector('[data-review-form]').elements.feedback;
 check(words.value==='Keep the current window draft.','The refresh keeps the latest draft.');
 check(document.activeElement===words && words.selectionStart===5 && words.selectionEnd===15,
       'The refresh keeps focus and the selection.');
 check(dialog.querySelector('[data-label="Item"] strong').textContent==='Keep the New item window usable',
       'The dialog keeps the item title during a Changes refresh.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_fault_records_the_verdict_words_in_the_list_log(self) -> None:
        with self.studio_linked_changes_fixture() as (item, _page, status, _deliveries):
            key = 'sdlc/C1'
            browser = list_page.change_card_browser(status.root)
            assert browser is not None
            change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
            target = review_actions.read_linked_change_target(f'{MORTY.id}/{item.id}', change)
            words = 'The window closes too soon.\nThe filters reset.'
            card = review_page.linked_change_fields(change, target, browser)
            fields = {name: [value] for name, value in {**card, 'outcome': 'not works', 'feedback': words}.items()}
            with patch.object(the_list, 'apply_linked_change_fault'):
                result = review_page.submit_linked_change(status.root, browser, fields, status)
            delivery = result.delivery
            assert isinstance(delivery, change_page.MessageDelivery)
            cleanup = delivery.scratch_cleanup
            assert isinstance(cleanup, change_review.PendingVerdictCleanup)
            recovered = change_review.PendingVerdictCleanup.load(cleanup.intent)
            change_page.apply_saved_linked_verdict(recovered, status)
            change_page.apply_saved_linked_verdict(recovered, status)

            saved = the_list.load(MORTY.id, item.id)
            self.assertIs(saved.state, the_list.ItemState.WORKING)
            self.assertEqual([(event.evidence_key, event.words) for entry in saved.log
                              if isinstance(event := entry.what, the_list.ChangeVerdict)], [(key, words)])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_repeated_fault_words_save_a_new_verdict_once(self) -> None:
        with self.studio_linked_changes_fixture() as (item, _page, status, deliveries):
            key = 'sdlc/C1'
            browser = list_page.change_card_browser(status.root)
            assert browser is not None

            def form() -> dict[str, list[str]]:
                change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
                target = review_actions.read_linked_change_target(f'{MORTY.id}/{item.id}', change)
                fields = review_page.linked_change_fields(change, target, browser)
                return {name: [value] for name, value in
                        {**fields, 'outcome': 'not works', 'feedback': 'The window closes too soon.'}.items()}

            for index in range(2):
                if index:
                    _ = the_list.update(MORTY.id, item.id, {'state': the_list.ItemState.DELIVERED}, source=OTHER.name)
                fields = form()
                result = review_page.submit_linked_change(status.root, browser, fields, status)
                delivery = result.delivery
                assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
                _ = change_page.deliver_with_outcome(change_page.finish_verdict_cleanup(delivery, status), status)
                self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.WORKING)
                with self.assertRaises(review_items.ReviewRecordChanged):
                    _ = review_page.submit_linked_change(status.root, browser, fields, status)
            self.assertEqual(len(deliveries), 2)
            self.assertNotEqual(deliveries[0].attempt, deliveries[1].attempt)
            for delivery in deliveries:
                self.assertEqual(delivery.recipients, (OTHER.id, MORTY.id))
                self.assertIn('The window closes too soon.', delivery.message)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_refresh_renders_only_expanded_cards(self) -> None:
        with self.studio_linked_changes_fixture() as fixture:
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await paint();
 check(!document.querySelector('.studio-change-card'),'No card renders before a change opens.');
 await openChange(1);
""")
            item = fixture[0]
            _ = the_list.update(MORTY.id, item.id, {"title": "Keep only the expanded change open"}, source="morty")
            self.check_studio_linked_changes(r"""
 const before=document.querySelector('[data-list]');
 turn();
 await ready(()=>document.querySelector('[data-list]')!==before &&
                 change(1).querySelector('.studio-change-card'),'the refresh');
 check(document.querySelectorAll('.studio-change-card').length===1,'Only the expanded change renders its card.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_shows_age_open_badge_and_closed_title(self) -> None:
        with self.studio_linked_changes_fixture():
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 thumb(1,'works').click();
 await ready(()=>thumb(1,'works').getAttribute('aria-pressed')==='true','Works');
 await openChange(2);
 const meta=change(2).querySelector('.review-box-meta');
 const badge=meta.querySelector('.list-state');
 const title=change(1).querySelector('summary .change-closed');
 check(meta.querySelector('time')?.textContent==='6 d','The change shows its age.');
 check(badge.textContent==='Open' && getComputedStyle(badge).color===getComputedStyle(badge).borderTopColor &&
       badge.matches('.change-open'),'Open uses the amber badge.');
 check(title && getComputedStyle(title).color!==getComputedStyle(change(2).querySelector('summary')).color,
       'The Works title is muted.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_shows_the_result_of_a_check_requested_from_changes(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            key = 'sdlc/C1'
            browser = list_page.change_card_browser(status.root)
            assert browser is not None
            change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
            target = review_actions.read_linked_change_target(f'{MORTY.id}/{item.id}', change)
            card = review_page.linked_change_fields(change, target, browser)
            fields = {name: [value] for name, value in
                      {**card, 'outcome': 'validate', 'feedback': 'Check the filters.'}.items()}
            action = review_page.submit_linked_change(status.root, browser, fields, status)
            assert isinstance(action.delivery, change_page.MessageDelivery)
            change_page.deliver(action.delivery, status)
            validation = status.slots(page, 'C1').validation
            assert isinstance(validation, change_page.ValidationRequested)
            result = change_review.save_verdict(page.review_list, 'C1', 'not works: The filters reset.',
                                                page.production, validation_id=validation.attempt)
            self.assertIsInstance(result, change_review.VerdictSaved)
            detail = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True).get('detail_html', '')
            self.assertIn('<h3>Validation result</h3><p>not works: The filters reset.</p>', detail)
            report = the_list.load(MORTY.id, item.id).report
            assert isinstance(report, the_list.ListReport)
            self.assertIs(report.kind, the_list.ReportKind.VALIDATION)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_check_shows_result_with_a_change_report(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            key = 'sdlc/C1'
            _ = the_list.file_change_verdict_report(item.id, key, 'The filters reset.', title=item.title)
            browser = list_page.change_card_browser(status.root)
            assert browser is not None

            def detail() -> str:
                return list_page.saved_action_state(MORTY.id, item.id, status=status,
                                                    include_detail=True).get('detail_html', '')

            cases = (('The owner filter resets.', False), ('The tag filter resets.', False),
                     ('The search resets.', True))
            for problem, command in cases:
                with self.subTest(problem=problem, command=command):
                    change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
                    target = review_actions.read_linked_change_target(f'{MORTY.id}/{item.id}', change)
                    card = review_page.linked_change_fields(change, target, browser)
                    fields = {name: [value] for name, value in
                              {**card, 'outcome': 'validate', 'feedback': 'Check the filters.'}.items()}
                    action = review_page.submit_linked_change(status.root, browser, fields, status)
                    assert isinstance(action.delivery, change_page.MessageDelivery)
                    change_page.deliver(action.delivery, status)
                    self.assertNotIn('<h3>Validation result</h3>', detail())
                    validation = status.slots(page, 'C1').validation
                    assert isinstance(validation, change_page.ValidationRequested)
                    if command:
                        output = io.StringIO()
                        target = ['--row', 'C1', '--list', str(page.review_list)]
                        with redirect_stdout(output):
                            self.assertEqual(change_review.main(['show', *target]), 0)
                        self.assertIn(f'Item: {item.id}', output.getvalue())
                        output = io.StringIO()
                        with (redirect_stdout(output),
                              patch.object(change_review, 'production_doc', return_value=page.production)):
                            self.assertEqual(change_review.main(['verdict', *target, '--verdict', 'not works: ' + problem,
                                                                 '--validation', validation.attempt]), 0)
                        self.assertIn('The change returned to Open.', output.getvalue())
                    else:
                        result = change_review.save_verdict(page.review_list, 'C1', 'not works: ' + problem,
                                                            page.production, validation_id=validation.attempt)
                        self.assertIsInstance(result, change_review.VerdictSaved)
                    result_html = re.findall(r'<h3>Validation result</h3><p>(.*?)</p>', detail())
                    self.assertEqual(result_html, ['not works: ' + problem])

            report = the_list.load(MORTY.id, item.id).report
            self.assertEqual(report, the_list.ListReport(the_list.ReportKind.CHANGE, key, 'The filters reset.'))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_shows_the_validation_result_for_a_change_in_changes(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            key = 'sdlc/C1'
            snapshot = review_page.build_snapshot(status.root)
            revision = re.search(rb'name="revision" value="([^"]+)"', snapshot.body(key))
            assert revision is not None
            fields = {'row': key, 'token': change_browser.row_token(snapshot.browser, key),
                      'revision': revision[1].decode(), 'outcome': 'validate', 'feedback': 'Check the filters.'}
            action = review_page.submit(status.root, urlencode(fields), status, snapshot=snapshot)
            assert isinstance(action.delivery, change_page.MessageDelivery)
            change_page.deliver(action.delivery, status)
            validation = status.slots(page, 'C1').validation
            assert isinstance(validation, change_page.ValidationRequested)
            result = change_review.save_verdict(page.review_list, 'C1', 'not works: The filters reset.',
                                                page.production, validation_id=validation.attempt)
            self.assertIsInstance(result, change_review.VerdictSaved)
            detail = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True).get('detail_html', '')
            self.assertIn('data-studio-change="sdlc/C1"', detail)
            self.assertTrue('<h3>Validation result</h3><p>not works: The filters reset.</p>' in detail,
                            'The List details must show the validator’s words.')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_stays_open_after_a_standalone_review_fault(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            key = 'sdlc/C1'
            snapshot = review_page.build_snapshot(status.root)
            revision = re.search(rb'name="revision" value="([^"]+)"', snapshot.body(key))
            assert revision is not None
            fields = {'row': key, 'token': change_browser.row_token(snapshot.browser, key),
                      'revision': revision[1].decode(), 'outcome': 'not works', 'feedback': 'The filters reset.'}
            action = review_page.submit(status.root, urlencode(fields), status, snapshot=snapshot)
            assert isinstance(action.delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
            change_page.deliver(change_page.finish_verdict_cleanup(action.delivery, status), status)
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 turn();
 await ready(()=>thumb(1,'not works').getAttribute('aria-pressed')==='true','the standalone verdict');
 await openChange(1);
 check(heading()==='Changes · 0 of 5 closed','The heading counts the change as open.');
 check(change(1).querySelector('.review-box-meta .change-open')?.textContent==='Open','The card shows Open.');
 check(!!button(1,'question') && !!button(1,'validate'),'The card offers a question and a check.');
 if(button(1,'question')){
  press(1,'question','Which filters reset?');
  await ready(()=>change(1).querySelector('[data-change-exchange]')?.textContent.includes('Which filters reset?'),
              'the saved question');
  check(thumb(1,'not works').getAttribute('aria-pressed')==='true','The question keeps the failed verdict selected.');
 }
""")
            self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.WORKING)
            self.answer_linked_change(page, status, 'C1', 'The owner filter resets.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(1).querySelector('.question-unread'),'the answer');
 press(1,'validate','Check that the filter stays set.');
 await ready(()=>change(1).querySelector('.change-check-pending'),'the saved check');
""")
            validation = status.slots(page, 'C1').validation
            assert isinstance(validation, (change_page.ValidationRequested, change_page.DeliveryIntent))
            saved = change_review.save_verdict(page.review_list, 'C1', 'works', page.production,
                                               validation_id=validation.attempt)
            self.assertIsInstance(saved, change_review.VerdictSaved)
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>heading()==='Changes · 1 of 5 closed','the Works count');
 await openChange(1);
 check(change(1).querySelector('.review-box-meta .list-state')?.textContent==='Done','Works closes the card.');
""")

    def test_unread_linked_change_answer_joins_answered_in_render_and_poll(self) -> None:
        item = self.add('Check the window')
        _ = the_list.mark_read(MORTY.id, item.id, source='nate')
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'):
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
        item = the_list.load(MORTY.id, item.id)
        answer, = the_list.unread_answer_ids(item)
        assert isinstance(answer, the_list.ReturnedAnswerId)
        self.assertEqual(answer.source_key, 'sdlc/C1')

        markup = without_scripts(list_page.render(status.root, include_counts=False, status=status,
                                                  query='show=answered&q=Working').decode())
        row = re.search(rf'<tbody data-list-item[^>]+data-number="{item.number}"[^>]*>', markup)
        assert row is not None
        self.assertNotIn(' hidden', row[0])
        self.assertIn('data-unread-answer="false"', row[0])
        self.assertIn('data-unread-change="true"', row[0])
        self.assertIn('data-reply-chip="answered"', row[0])
        self.assertIn('data-reply-pill=""', row[0])
        sort = re.search(r'data-sort-values="([^"]+)"', row[0])
        assert sort is not None
        self.assertEqual(json.loads(html.unescape(sort[1]))[5], 'working')
        self.assertIn('<span class="list-state state-working">Working</span>', markup)
        self.assertRegex(markup, r'data-filter-value="answered"[^>]*data-filter-count="1"')
        self.assertEqual(markup.count('<small data-new-answer>New answer</small>'), 1)
        stamp = re.search(r'data-change-answer-time="([^"]+)"', row[0])
        assert stamp is not None

        action = list_page.action_state(MORTY.id, item, status=status)
        poll = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
        for reply in (action, poll):
            self.assertEqual(reply['unread_answer'], 'false')
            self.assertEqual(reply['reply_chip'], 'answered')
            self.assertEqual(reply['reply_pill'], '')
            self.assertEqual(reply.get('change_answer_time'), float(stamp[1]))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_item_with_an_open_agent_question_counts_only_in_answered(self) -> None:
        item = self.add('Check the window')
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f'question/{OWNER.id}/window.md',
            'initial', list_exchange.Direction.QUESTION_TO_NATE, 'Which width?', NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (prompt,), prompt.question,
                linked=investigation.ListDestination(MORTY.id, item.number), owner=OWNER.id, members=staff.snapshot())
        _, page, status = self.linked_change_records(item)
        with (patch.object(change_review, '_commit'),
              patch.object(settings_page, 'studio_shows_closed', return_value=False),
              self.studio_review_server() as origin):
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            closed = the_list.close(MORTY.id, item.id, 'The check is complete.', source='morty')
            self.assertTrue(the_list.has_open_question_to_nate(closed))
            markup = without_scripts(list_page.render(status.root, include_counts=False, status=status,
                                                      query='show=question').decode())
            self.assertRegex(markup, r'data-filter-value="question"[^>]*data-filter-count="0"')
            self.assertRegex(markup, r'data-filter-value="answered"[^>]*data-filter-count="1"')
            self.open_studio_review_fixture(origin, '?show=answered')
            self.studio_review_check(r"""
 const item=row(1),question=document.querySelector('#filter-show-question');
 check(item.dataset.agentQuestion==='true' && item.dataset.state==='Closed','The agent question is still open.');
 check(!item.hidden && item.querySelector('[data-new-answer]'),'Answered shows the closed item and the mark.');
 check(question.dataset.filterCount==='0','Question counts zero closed items.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_work_item_shows_each_returned_reply_before_mark_read(self) -> None:
        item = self.add('Check the layout')
        closed = the_list.close(MORTY.id, item.id, 'The check is complete.', source='morty')
        closed_update = closed.updated
        assert isinstance(closed_update, datetime), 'Closing the item must set its update time.'
        destination = investigation.ListDestination(MORTY.id, item.number)
        for index, words in enumerate(('Use the wide layout.', 'Keep the height.'), start=1):
            reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, f'submission/question/closed-{index}',
                'followup:1', list_exchange.Direction.ANSWER_TO_NATE, f'Question {index}', NOW,
                list_exchange.Nate.USER, OWNER.id, list_exchange.ExchangeAnswer(
                    words, closed_update + timedelta(minutes=index), list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(reply.source_key) as source:
                _ = the_list.file_exchanges(source, (reply,), reply.question, linked=destination,
                                            owner=OWNER.id, members=staff.snapshot())
        saved = the_list.load(MORTY.id, item.id)
        self.assertIs(saved.state, the_list.ItemState.CLOSED)
        self.assertEqual(len(the_list.unread_answer_ids(saved)), 2)

        with (patch.object(settings_page, 'studio_shows_closed', return_value=False),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, '?show=answered')
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1),detail=await openRow(item),log=detail.querySelector('.list-log-fold');
 const replies=[...detail.querySelectorAll('[data-filed-answer]')]
  .filter(card=>card.getClientRects().length && card.querySelector('.question-unread'))
  .map(card=>card.querySelector('p:last-of-type').textContent).sort();
 check(log.hidden,'The Log stays folded.');
 check(replies.join('|')==='Keep the height.|Use the wide layout.','The detail shows both unread replies.');
 detail.querySelector('[value="read"]').click();
 await until(()=>document.querySelector('#filter-show-answered').dataset.filterCount==='0');
""")
        self.assertFalse(the_list.unread_answer_ids(the_list.load(MORTY.id, item.id)))

    def test_closed_question_keeps_mark_read_for_a_linked_change_answer(self) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f'question/{OWNER.id}/checked.md',
            'initial', list_exchange.Direction.QUESTION_TO_NATE, 'Which width?', NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer('Use 800 pixels.', NOW, list_exchange.AnswerRead.NOT_TRACKED))
        with the_list.lock_exchange_source(prompt.source_key) as source:
            row = the_list.file_exchanges(source, (prompt,), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        item = the_list.load(row.keeper, f'L{row.number}')
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'):
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            closed = the_list.close(row.keeper, item.id, 'The width works.', source=OWNER.name,
                                    assigned_to=the_list.ListCloseCaller(OWNER, False))
            answer, = the_list.unread_answer_ids(closed)
            assert isinstance(answer, the_list.ReturnedAnswerId)
            self.assertEqual(answer.source_key, 'sdlc/C1')

            entry = list_page.ListRecord(row.keeper, closed)
            detail = list_page.render_item_detail(status.root, entry, status=status, review_records={}).decode()
            self.assertIn('value="read">Mark read</button>', detail)
            fields = self.rendered_list_read(closed, status)
            self.assertIn('change_read', fields)
            _, saved = list_page.save_action(status.root, urlencode(fields), status, include_detail=True)

        read = the_list.load(row.keeper, item.id)
        self.assertEqual(read.state, the_list.ItemState.CLOSED)
        self.assertFalse(the_list.unread_answer_ids(read))
        assert saved is not None
        self.assertEqual(saved.get('change_answer_time'), 0)
        self.assertEqual(saved['reply_chip'], 'closed')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_question_type_shows_each_linked_change_answer_before_mark_read(self) -> None:
        item = self.add('Check the layout', item_type=the_list.ItemType.QUESTION)
        _, page, status = self.linked_change_records(item)
        with (patch.object(change_review, '_commit'),
              patch.object(review_actions, 'file_linked_change_reply'),
              patch.object(settings_page, 'studio_shows_closed', return_value=False),
              self.studio_review_server() as origin):
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the dialog stay open?')
            self.answer_linked_change(page, status, 'C1', 'The dialog stays open.')
            self.save_linked_change_request(item, status, 'C2', 'question', 'Do the labels fit?')
            self.answer_linked_change(page, status, 'C2', 'The labels fit.')
            closed = the_list.close(MORTY.id, item.id, 'The width works.', source='morty')
            self.assertIs(closed.question_kind, the_list.NoQuestionItem.ORDINARY)
            self.assertFalse(the_list.unread_answer_ids(closed))
            self.assertFalse(closed.filed_exchanges)
            polled = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            assert 'detail_html' in polled, 'The poll response must include detail_html.'
            for words in ('The window stays open.', 'The dialog stays open.', 'The labels fit.'):
                self.assertIn(f'<p>{words}</p>', polled['detail_html'])
            self.open_studio_review_fixture(origin, '#show=answered')
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1),answered=document.querySelector('#filter-show-answered');
 check(!item.hidden && item.dataset.state==='Closed' && answered.dataset.filterCount==='1',
  'Answered counts the closed Question once.');
 const detail=await openRow(item);
 const replies=key=>[...detail.querySelectorAll(`[data-change-replies="sdlc/${key}"] p`)]
  .filter(p=>p.getClientRects().length).map(p=>p.textContent);
 check(replies('C1').length===2 && replies('C1').includes('The window stays open.') &&
  replies('C1').includes('The dialog stays open.') && replies('C2').join('')==='The labels fit.',
  'The detail shows each unread Change reply before Mark read.');
 const read=detail.querySelector('[value="read"]');
 check(read && !read.disabled,'Mark read is available.');
 read.click();
 await until(()=>answered.dataset.filterCount==='0');
 check(item.hidden || !item.isConnected,'The closed Question leaves Answered after Mark read.');
""")
            saved = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            self.assertEqual((saved['item_state'], saved['reply_chip'], saved['change_answer_time']), ('Closed', 'closed', 0))
            assert 'detail_html' in saved, 'The poll response must include detail_html.'
            self.assertNotIn('value="read"', saved['detail_html'])

    def test_mark_read_of_a_linked_change_answer_keeps_a_waiting_item(self) -> None:
        item = self.add('Read the change answer', marks=frozenset({the_list.ItemMark.NEEDS_ME}))
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            before = the_list.load(MORTY.id, item.id)
            answer, = the_list.unread_answer_ids(before)
            assert isinstance(answer, the_list.ReturnedAnswerId)
            self.assertEqual(answer.source_key, 'sdlc/C1')
            fields = self.rendered_list_read(before, status)
            self.assertIn('change_read', fields)

            delivery, state = list_page.save_action(status.root, urlencode(fields), status, include_detail=True)

            saved = the_list.load(MORTY.id, item.id)
            self.assertEqual((saved.state, saved.marks), (item.state, {the_list.ItemMark.NEEDS_ME}))
            self.assertFalse(the_list.unread_answer_ids(saved))
            self.assertIsInstance(delivery, change_page.NoMessageDelivery)
            self.assertEqual(the_list.feedback_requests(saved), the_list.feedback_requests(before))
            assert state is not None
            self.assertEqual(state.get('change_answer_time'), 0)
            change = review_page.read_linked_changes(status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())['sdlc/C1']
            self.assertIsNone(review_page.linked_change_answer(change))

    def test_mark_read_clears_replies_through_the_detail_cutoff(self) -> None:
        item = self.add('Check the layout')
        _, page, status = self.linked_change_records(item)
        destination = investigation.ListDestination(MORTY.id, item.number)

        def file_reply(number: int, words: str, stamp: datetime) -> the_list.ReturnedAnswerId:
            key = f'submission/question/layout-{number}'
            exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, 'followup:1',
                list_exchange.Direction.ANSWER_TO_NATE, 'Which layout fits?', NOW, list_exchange.Nate.USER,
                OWNER.id, list_exchange.ExchangeAnswer(words, stamp, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                _ = the_list.file_exchanges(source, (exchange,), exchange.question, linked=destination,
                                            owner=OWNER.id, members=staff.snapshot())
            return the_list.ReturnedAnswerId(key, exchange.exchange_id)

        with patch.object(change_review, '_commit'):
            _ = file_reply(1, 'Keep the width.', NOW)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: The window stays open.',
                                            page.production, OWNER.id, event_time=NOW)
            before = the_list.load(MORTY.id, item.id)
            fields = self.rendered_list_read(before, status)
            self.assertEqual(datetime.fromisoformat(fields['change_read'].split(',', 1)[0]), NOW)
            later_time = NOW + timedelta(minutes=1)
            later = file_reply(2, 'Keep the height.', later_time)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: The labels fit.',
                                            page.production, OWNER.id, event_time=later_time)
            _, saved = list_page.save_action(status.root, urlencode(fields), status, include_detail=True)

        current = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.unread_answer_ids(current), {later})
        receipt, = (entry for entry in current.log if isinstance(entry.what, the_list.MarkedRead))
        self.assertEqual(receipt.time, NOW)
        changes = review_page.read_linked_changes(status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())
        change = changes['sdlc/C1']
        source = change.source
        assert isinstance(source, review_items.ChangeSource)
        events = review_events.decode(source.row['Review log'])
        change_receipt, = (event for event in events if event.words == 'Marked read')
        self.assertEqual((change_receipt.time, change_receipt.feedback_request_id), (NOW, ''))
        self.assertEqual([answer.words for answer in review_page.unread_linked_change_answers(change)],
                         ['Answer: The labels fit.'])
        assert saved is not None
        self.assertEqual(saved['reply_chip'], 'answered')
        assert 'detail_html' in saved, 'The Mark read response must include detail_html.'
        block = saved['detail_html'].split('data-unread-replies>', 1)[1].split('</div>', 1)[0]
        self.assertIn('The labels fit.', block)
        self.assertIn('Keep the height.', block)
        self.assertNotIn('The window stays open.', block)
        self.assertNotIn('Keep the width.', block)

    def test_picture_answer_keeps_unrelated_list_replies_under_answered(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        item = self.add('Check the layout')
        root = self.root / 'reviews'
        status = change_page.DeliveryStatus(root)
        stamp = NOW - timedelta(minutes=1)
        key = 'submission/question/layout'
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, 'followup:1',
            list_exchange.Direction.ANSWER_TO_NATE, 'Which layout fits?', stamp, list_exchange.Nate.USER,
            OWNER.id, list_exchange.ExchangeAnswer('Keep the width.', stamp, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (reply,), reply.question,
                linked=investigation.ListDestination(MORTY.id, item.number), owner=OWNER.id, members=staff.snapshot())
        identity = the_list.ReturnedAnswerId(key, reply.exchange_id)
        before = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.unread_reply_times(before), {identity: stamp})
        shown_read = self.rendered_list_read(before, status)

        shot = self.root / 'layout.png'
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(root)
        pictures = [image_store.register_file(shot, directory, title, owner=OWNER.id,
                    list_item=item.id, list_keeper=MORTY.id) for title in ('Check the width', 'Check the height')]
        question = question_record.Question('Q1', stamp.isoformat(), 'Does the picture fit?',
                                            question_record.Answer('It fits.', stamp.isoformat()))
        for picture in pictures:
            picture['questions'] = [question_record.stored(question)]
            image_store.write_record(directory / picture['id'], picture)
        selected, other = (picture['id'] for picture in pictures)
        with (patch.dict(os.environ, {'REVIEW_LINKS_HOST': '127.0.0.1'}),
              patch.object(change_page, 'send_with_retries', return_value=[])):
            result = images.submit(root, urlencode({'image': selected, 'action': 'approved',
                'token': images.request_token(images.console_token(root), selected),
                'feedback_round': images.feedback_round({'Q1'})}), status)
        self.assertIsInstance(result, images.ImageAnswerSent)
        self.assertIn('feedback_at', image_store.read_record(directory / selected))
        self.assertNotIn('feedback_at', image_store.read_record(directory / other))

        after = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.unread_reply_times(after), {identity: stamp})
        poll = list_page.saved_action_state(MORTY.id, item.id, status=status)
        self.assertEqual((poll.get('reply_chip'), poll.get('unread_answer')), ('answered', 'true'))
        _, _ = list_page.save_action(root, urlencode(shown_read), status)
        read = the_list.load(MORTY.id, item.id)
        self.assertFalse(the_list.unread_reply_times(read))
        receipt, = (entry for entry in read.log if isinstance(entry.what, the_list.MarkedRead))
        # The read logs its own time and keeps the last reply time that the page showed.
        self.assertEqual((receipt.time, receipt.what), (NOW, the_list.MarkedRead(stamp)))

    def test_mark_read_refuses_an_unseen_reply_from_a_new_link(self) -> None:
        item = self.add('Check the layout')
        _, page, status = self.linked_change_records(item)
        _ = the_list.unlink(MORTY.id, item.id, ('sdlc/C2',), source='test')
        with patch.object(change_review, '_commit'):
            for row, words, stamp in (
                ('C1', 'The window stays open.', NOW),
                ('C2', 'The labels fit.', NOW - timedelta(minutes=1)),
            ):
                change_review.record_review_log(page.review_list, row, 'Answer: ' + words,
                                                page.production, OWNER.id, event_time=stamp)
            before = the_list.load(MORTY.id, item.id)
            fields = self.rendered_list_read(before, status)
            linked = the_list.link(MORTY.id, item.id, ('sdlc/C2',), source='test')

            with self.assertRaisesRegex(list_page.LinkedAnswerChanged, 'A new answer arrived'):
                _ = list_page.save_action(status.root, urlencode(fields), status)

            self.assertEqual(the_list.load(MORTY.id, item.id), linked)
            saved = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            assert 'detail_html' in saved, 'The poll response must include detail_html.'
            block = saved['detail_html'].split('data-unread-replies>', 1)[1].split('</div>', 1)[0]
            self.assertIn('The window stays open.', block)
            self.assertIn('The labels fit.', block)
            _, read = list_page.save_action(status.root, urlencode(self.rendered_list_read(linked, status)), status,
                                            include_detail=True)
            assert read is not None
            self.assertEqual(read['change_answer_time'], 0)

    def test_mark_read_retry_shows_the_list_copy_after_the_change_receipt_saves(self) -> None:
        item = self.answered_list_question()
        _, page, status = self.linked_change_records(item)
        words = 'The window stays open.'
        with patch.object(change_review, '_commit'):
            self.save_linked_change_request(item, status, 'C1', 'question', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', words)
            before = the_list.load(MORTY.id, item.id)
            self.assertTrue(any(isinstance(reply, the_list.ReturnedAnswerId) and reply.source_key == 'sdlc/C1'
                                for reply in the_list.unread_answer_ids(before)))
            fields = self.rendered_list_read(before, status)
            with (patch.object(the_list, '_save_page_request', side_effect=OSError('The List write failed.')),
                  self.assertRaisesRegex(OSError, 'The List write failed.')):
                _ = list_page.save_action(status.root, urlencode(fields), status)

            saved = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            self.assertEqual(saved['reply_chip'], 'answered')
            self.assertEqual(saved['change_answer_time'], 0)
            assert 'detail_html' in saved, 'The poll response must include detail_html.'
            reply_block = saved['detail_html'].split('data-unread-replies>', 1)[1].split('</div>', 1)[0]
            self.assertIn(words, reply_block)
            self.assertIn('data-filed-answer=', reply_block)
            retry = self.rendered_list_read(the_list.load(MORTY.id, item.id), status)
            _ = list_page.save_action(status.root, urlencode(retry), status)

        read = the_list.load(MORTY.id, item.id)
        self.assertIs(read.state, the_list.ItemState.CLOSED)
        self.assertFalse(the_list.unread_answer_ids(read))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_open_item_shows_linked_replies_before_expansion(self) -> None:
        item = self.add('Check the layout')
        _, page, _status = self.linked_change_records(item)
        with (patch.object(change_review, '_commit'), self.studio_review_server() as origin):
            for words in ('The window stays open.', 'The labels fit.'):
                change_review.record_review_log(page.review_list, 'C1', 'Answer: ' + words,
                                                page.production, OWNER.id, event_time=NOW)
            self.open_studio_review_fixture(origin, '?show=answered')
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1),detail=await openRow(item);
 const change=detail.querySelector('[data-studio-change="sdlc/C1"] details');
 const block=detail.querySelector('[data-unread-replies] [data-change-replies="sdlc/C1"]');
 const replies=[...block.querySelectorAll('p')].filter(p=>p.getClientRects().length).map(p=>p.textContent);
 check(!change.open && detail.querySelector('.list-log-fold').hidden,'The Change and Log stay folded.');
 check(replies.join('|')==='The window stays open.|The labels fit.','The detail shows both replies.');
 detail.querySelector('[value="read"]').click();
 await until(()=>document.querySelector('#filter-show-answered').dataset.filterCount==='0');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_answer_uses_the_item_mark_read(self) -> None:
        with self.studio_linked_changes_fixture() as (_, page, status, _deliveries):
            self.ask_first_linked_change_question()
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(1).querySelector('.question-unread'),'the unread answer');
 check(!button(1,'read'),'The change has no Mark read button.');
 check(!!itemRead(),'The List item has Mark read.');
 const read=itemRead();
 if(read){
  read.click();
  await ready(()=>!change(1).querySelector('summary [data-new-answer]'),'the item Mark read');
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_change_answer_sets_the_studio_tab_badge(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, _deliveries):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.ask_first_linked_change_question()
            pages = (console.ConsolePage('studio', 'Studio', 'clapperboard', 'Studio',
                                        console.AvailablePage(studio_page.PAGE_PATH), list_page.waiting_updates),)
            self.assertEqual(console.news(status.root, pages, 'studio'), ())
            self.assertEqual(console.news(status.root, pages, 'review'), ())

            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.assertEqual(console.news(status.root, pages, 'review'), ('studio',))

            fields = self.rendered_list_read(the_list.load(MORTY.id, item.id), status)
            _ = list_page.save_action(status.root, urlencode(fields), status)
            self.assertEqual(console.news(status.root, pages, 'review'), ())

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_change_row_has_three_verdict_icons_with_tooltips(self) -> None:
        with self.studio_linked_changes_fixture():
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await ready(()=>change(1),'the change row');
 const buttons=[...change(1).querySelectorAll('.change-verdicts button')];
 const labels=['Works','Does not work','Showrunner checks'];
 check(buttons.length===labels.length,'The Verdict column has three buttons.');
 check(!change(1).querySelector('[data-change-open="feedback"],[data-change-open="question"]'),
       'The change row has no feedback or question button.');
 const colors=new Set(buttons.map(button=>getComputedStyle(button).color));
 check(colors.size===1,'All unselected icons have the same color.');
 for(const [index,button] of buttons.entries()){
  const label=labels[index],tip=button.nextElementSibling;
  check(button.getAttribute('aria-label')===label && button.getAttribute('aria-pressed')==='false' &&
        button.querySelector('svg[aria-hidden="true"]'),'The button has an icon, label and unselected state.');
  check(tip && tip.textContent===label && getComputedStyle(tip).display==='none','The tooltip starts hidden.');
  button.focus();
  check(tip && getComputedStyle(tip).display!=='none','Focus shows the tooltip.');
 }
 const itemForm=recordDetails(row(1)).querySelector('[data-feedback-form]');
 check(itemForm.querySelector('[value="tell"]') && itemForm.querySelector('[value="question"]'),
       'Tell and Ask question stay on the item.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_change_thumb_down_saves_and_clears_item_words(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, _status, deliveries):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 const itemWords=()=>recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 itemWords().value='The window closes too soon.';
 itemWords().dispatchEvent(new Event('input',{bubbles:true}));
 thumb(1,'not works').click();
 await ready(()=>thumb(1,'not works').getAttribute('aria-pressed')==='true','the verdict');
 check(itemWords().value==='','The confirmed verdict clears the item box.');
 await openChange(2);
 const changeWords=button(2,'not works').form.elements.feedback;
 changeWords.value='This draft belongs to the review card.';
 changeWords.dispatchEvent(new Event('input',{bubbles:true}));
 thumb(2,'not works').click();
 await ready(()=>thumb(2,'not works').getAttribute('aria-pressed')==='true','the verdict with no item words');
 await openChange(2);
 check(itemWords().value==='','An empty item box stays empty.');
 check(button(2,'not works').form.elements.feedback.value==='This draft belongs to the review card.',
       'The review card keeps its draft.');
 const edit=(field,words)=>{
  field.value=words;
  field.dispatchEvent(new Event('input',{bubbles:true}));
 };
 const fetchPage=window.fetch.bind(window);
 for(const [number,sent,newer] of [[3,'The first label overlaps.',''],
                                  [4,'The second label overlaps.','The zoom also matters.']]){
  await openChange(number);
  const changeDraft=()=>button(number,'not works').form.elements.feedback;
  const previousDraft=changeDraft();
  edit(changeDraft(),'Keep the words in the change card.');
  edit(itemWords(),sent);
  let releaseReceipt,receiveReceipt;
  const delayReceipt=new Promise(resolve=>{releaseReceipt=resolve;});
  const receiptReady=new Promise(resolve=>{receiveReceipt=resolve;});
  window.fetch=async(url,options)=>{
   const response=await fetchPage(url,options);
   if(url===reviewSaveFailurePath && options.body.get('row')==='sdlc/C'+number){
    // Under load the first check can reach the server before the save is recorded; the page checks again.
    const receipt=await response.clone().json();
    if(['saved','refused','missing','undone'].includes(receipt?.outcome)){
     receiveReceipt(receipt);
     await delayReceipt;
    }
   }else if((url===reviewPagePath || url.startsWith(SEND_HOLD_PATH+'/')) && response.ok &&
            (await response.clone().json()).words_saved===true){
    return Response.json(null);
   }
   return response;
  };
  try{
   thumb(number,'not works').click();
   await ready(()=>change(number).querySelector('[data-change-notice]').textContent.includes('not known'),
               'the unconfirmed verdict');
   check(itemWords().value===sent,'Keep the item words until the receipt arrives.');
   if(newer) edit(itemWords(),newer);
   const receipt=await receiptReady;
   check(receipt?.outcome==='saved' && receipt.words_saved,'The server saved the submitted words.');
  }finally{
   releaseReceipt();
   window.fetch=fetchPage;
  }
  await paint();
  await refreshList();
  await ready(()=>thumb(number,'not works').getAttribute('aria-pressed')==='true','the saved verdict');
  await openChange(number);
  check(changeDraft()!==previousDraft,'The saved verdict refreshes the change card.');
  check(itemWords().value===newer,'The late receipt clears only the sent item words for C'+number+'.');
  check(changeDraft().value==='Keep the words in the change card.','The late receipt preserves the change draft for C'+number+'.');
 }
""")
            self.assertEqual([change_review.linked_verdict(change_page.answer_row(replace(page, rows=(row,)), row))
                              for row in ('C1', 'C2')], ['not works: The window closes too soon.', 'not works'])
            fault, = [delivery for delivery in deliveries if 'The window closes too soon.' in delivery.message]
            self.assertEqual(fault.recipients, (OTHER.id, MORTY.id))
            self.assertEqual([change_review.linked_verdict(change_page.answer_row(replace(page, rows=(row,)), row))
                              for row in ('C3', 'C4')],
                             ['not works: The first label overlaps.', 'not works: The second label overlaps.'])
            self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.WORKING)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_change_icons_save_works_and_showrunner_check(self) -> None:
        with self.studio_linked_changes_fixture() as (_item, page, status, deliveries):
            self.assertTrue(change_review.withdraw_row(page.review_list, 'C3', 'The change is obsolete.', NOW,
                                                       page.production))
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 const icon=(number,label)=>change(number).querySelector('button[aria-label="'+label+'"]');
 check(icon(1,'Works') && icon(2,'Showrunner checks'),'Both actions have an icon button.');
 if(!icon(1,'Works') || !icon(2,'Showrunner checks')) return failures;
 icon(1,'Works').click();
 await ready(()=>icon(1,'Works').getAttribute('aria-pressed')==='true','the Works verdict');
 check(!change(1).querySelector('details').open,'Works keeps the row collapsed.');
 icon(2,'Showrunner checks').click();
 await ready(()=>button(2,'validate'),'the check form');
 await paint();
 check(button(2,'validate').form.elements.feedback===document.activeElement,'The check form receives focus.');
 press(2,'validate','Check the recipient hint.');
 await ready(()=>icon(2,'Showrunner checks').getAttribute('aria-pressed')==='true','the showrunner check');
 check(heading()==='Changes · 1 of 5 closed','Only Works counts as closed.');
 const details=change(2).querySelector('details');
 if(details.open) details.querySelector('summary').click();
 const fetchPage=window.fetch.bind(window),posts=[];
 window.fetch=(url,options)=>{
  if(url===reviewPagePath && options?.method==='POST') posts.push(options.body.get('outcome'));
  return fetchPage(url,options);
 };
 try{
  for(const [number,label] of [[2,'Showrunner checks'],[3,'Works'],[3,'Does not work']]){
   const control=icon(number,label);
   check(control.getAttribute('aria-disabled')==='true',label+' announces that it is unavailable.');
   control.focus();
   check(document.activeElement===control && getComputedStyle(control.nextElementSibling).display!=='none',
         'Keyboard focus shows the '+label+' tooltip.');
   control.click();
  }
  await paint();
  check(!details.open && !posts.length,'Unavailable icons open no card and send no verdict.');
 }finally{window.fetch=fetchPage;}
""")
            self.assertTrue(status.slots(page, 'C2').validation_requested)
            check, = [delivery for delivery in deliveries if 'Check the recipient hint.' in delivery.message]
            self.assertEqual(check.recipients, (OWNER.id,))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_linked_changes_use_review_actions(self) -> None:
        with self.studio_linked_changes_fixture() as (item, page, status, deliveries):
            browser = self.chrome()
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await ready(()=>change(5)?.getClientRects().length,'the Changes section');
 check(heading()==='Changes · 0 of 5 closed','No change starts closed.');
 check(!document.querySelector('.studio-change-card'),'Closed change rows do not render a card.');
 turn();await paint();
 check(!document.querySelector('.studio-change-card'),'Refreshing closed change rows does not render a card.');
 check([...change(4).querySelectorAll('[aria-pressed]')].every(button=>button.getAttribute('aria-pressed')==='false'),
       'A change without a verdict has unselected icons.');
 thumb(1,'works').click();
 await ready(()=>heading()==='Changes · 1 of 5 closed','the Works verdict');
 check(thumb(1,'works').getAttribute('aria-pressed')==='true' && !change(1).querySelector('details').open,
       'The thumbs-up sets Works and keeps the change collapsed.');
 check(state()==='Delivered','Works keeps the item in its current state.');
 check(change(1).querySelector('summary .change-closed'),'The Works title is muted.');
 await openChange(2);
 check(change(2).querySelector('.review-box-meta .change-open')?.textContent==='Open',
       'The change has the amber Open badge.');
 check(change(2).querySelector('.review-box-meta time')?.textContent==='6 d','The change shows its age.');
 check(change(2).textContent.includes('Your verdict') && !button(2,'later'),'The card has Your verdict and no Later.');
 const words=recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 words.value='The recipient picker still closes.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 thumb(2,'not works').click();
 await ready(()=>state()==='Working' && thumb(2,'not works').getAttribute('aria-pressed')==='true',
             'Does not work and Working');
 check(heading()==='Changes · 1 of 5 closed','Does not work keeps the change open.');
 change(2).querySelector('summary').click();
 await openChange(3);
 press(3,'validate','Please check the recipient hint.');
 await ready(()=>change(3).querySelector('.change-check-pending'),'the pending check icon');
 change(3).querySelector('summary').click();
 await openChange(5);
 press(5,'feedback','Make the window label clearer.');
 await ready(()=>change(5).querySelector('.studio-change-card')?.textContent.includes('Make the window label clearer.'),
             'the saved feedback');
 check(state()==='Working' && heading()==='Changes · 1 of 5 closed' && !!button(5,'question'),
       'Feedback keeps the change and item states.');
 press(5,'question','Does New item also work from the Images page?');
 await ready(()=>change(5).querySelector('[data-change-exchange]'),'the saved question');
""")
            self.answer_linked_change(page, status, 'C5', 'Yes. The Images page keeps New item above the dialog.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(5).querySelector('.question-unread'),'the unread answer');
 const exchange=change(5).querySelector('[data-change-exchange]');
 const log=change(5).querySelector('.list-log-panel');
 check(exchange.textContent.includes('Question from nate') && exchange.textContent.includes('Answer from sdlc'),
       'The change shows the question and its answer.');
 check(log.querySelector('.list-log-scroll').getBoundingClientRect().bottom<=exchange.getBoundingClientRect().top,
       'The change log and the question do not overlap.');
 check(exchange.nextElementSibling.matches('[data-review-form]'),'The exchange is above Your words.');
 check(!button(5,'read') && !!itemRead(),'Only the List item offers Mark read.');
 check(change(5).querySelector('summary [data-new-answer]') && row(1).querySelector('.list-row [data-new-answer]'),
       'The change row and the item row show New answer.');
 document.getElementById('filter-show-answered').click();await paint();
 check(!row(1).hidden && document.getElementById('filter-show-answered').dataset.filterCount==='1','Answers includes the item.');
 await openChange(5);
""")
            if proof := os.environ.get('CHANGES753_PROOF'):
                frame = browser.command('Runtime.evaluate', {'expression': '''(() => {
 const item=document.querySelector('[data-list-item]');
 const box=item.getBoundingClientRect();
 return {x:0,y:Math.max(0,box.top+scrollY),width:1440,height:Math.ceil(box.height),scale:1};
})()''', 'returnByValue': True}, browser.session)
                clip = cast(dict[str, object], frame['result'])['value']
                screenshot = cast(dict[str, str], browser.command('Page.captureScreenshot',
                    {'format': 'png', 'clip': clip, 'captureBeyondViewport': True}, browser.session))
                _ = Path(proof).write_bytes(base64.b64decode(screenshot['data']))
            validation_page = replace(page, rows=('C3',))
            validation = status.slots(validation_page, 'C3').validation
            assert isinstance(validation, change_page.ValidationRequested)
            checked = change_review.save_verdict(page.review_list, 'C3', 'works: The hint is clear.', page.production,
                                                validation_id=validation.attempt)
            self.assertIsInstance(checked, change_review.VerdictSaved)
            self.assertFalse(status.slots(validation_page, 'C3').validation_requested)
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>heading()==='Changes · 2 of 5 closed','the showrunner result');
 check(!change(3).querySelector('.change-check-pending'),'Works ends the check.');
 thumb(3,'not works').click();
 await ready(()=>thumb(3,'not works').getAttribute('aria-pressed')==='true','a verdict after the check');
 await openChange(5);
 press(5,'question','Does the button remain at the top?');
 await ready(()=>change(5).querySelector('[data-change-exchange]')?.textContent.includes('Does the button remain at the top?'),
             'the second question');
 check(!!change(5).querySelector('summary [data-new-answer]'),'A second question keeps the first answer unread.');
 check(change(5).querySelector('[data-change-exchange]').textContent.includes('The Images page keeps New item'),
       'The first unread answer stays visible.');
 check(document.getElementById('filter-show-answered').dataset.filterCount==='1' && !row(1).hidden,'The item stays under Answers.');
 itemRead().click();
 await ready(()=>row(1).hidden && !change(5).querySelector('summary [data-new-answer]'),'the item Mark read');
 document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();await paint();
 await openRow(row(1));
 await ready(()=>change(1).getClientRects().length,'the open item');
 thumb(1,'not works').click();
 await ready(()=>heading()==='Changes · 0 of 5 closed','changing a Works verdict');
 check(thumb(1,'not works').getAttribute('aria-pressed')==='true','A second verdict changes the selected thumb.');
""")
        fault, = [delivery for delivery in deliveries if 'The recipient picker still closes.' in delivery.message]
        self.assertEqual(fault.recipients, (OTHER.id, MORTY.id))
        self.assertEqual(the_list.load(MORTY.id, item.id).state, the_list.ItemState.WORKING)
        self.assertEqual({row['#'] for row in change_review.review_snapshot(page.review_list).pending},
                         {f'C{number}' for number in range(1, 6)})

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_review_window_clears_frozen_controls(self) -> None:
        review = investigation.file(OWNER.id, "Check the result", "Read the review.", waiting_why="Work continues.")
        key = review_items.investigation_record_key(review)
        for number in range(1, 19):
            item = self.add(f"Item {number}", number=number)
            if number == 10:
                _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const header=document.querySelector('.page-top');
 const controls=header.querySelector('[data-page-top-controls]');
 const summary=row(10).querySelector('.list-row');
 const link=()=>summary.querySelector('a[data-list-review-card]');
 const bottom=()=>header.getBoundingClientRect().bottom;
 const windowTop=()=>dialog.getBoundingClientRect().top;
 await until(link);
 scrollBy({top:summary.getBoundingClientRect().top-bottom()-64,behavior:'instant'});
 await paint();
 check(scrollY>0 && controls.getBoundingClientRect().bottom>0,'The picture tabs stay visible after scrolling.');
 await open(link());
 await paint();
 const first=windowTop();
 check(Math.abs(first-bottom()-16)<1,'The review window clears the frozen top.');
 controls.style.paddingBottom='24px';
 await paint();
 check(windowTop()>first && Math.abs(windowTop()-bottom()-16)<1,
  'The open window moves when the frozen top grows.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_question_chips_and_mark_read_confirmation(self) -> None:
        members = staff.snapshot()
        incoming = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, "question/incoming", "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which layout?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        outgoing = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/outgoing", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        answered = replace(outgoing, source_key="submission/question/answered",
            answer=list_exchange.ExchangeAnswer("Use 800 pixels.", NOW, list_exchange.AnswerRead.UNREAD))
        for exchange in (incoming, outgoing, answered):
            with the_list.lock_exchange_source(exchange.source_key) as source:
                _ = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                            owner=OWNER.id, members=members)
        _ = the_list.update(MORTY.id, the_list.load(MORTY.id, 'L3').id, {'related_to': (1,)}, source='morty')
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const show=value=>document.querySelector('[data-filter-row="show"] button[data-filter-value="'+value+'"]');
 // List 1037: a question item shows under Question, Answering or Answered.
 for(const [chip,numbers] of [['question',[1]],['answered',[3]],['answering',[2]]]){
  show(chip).click();await paint();
  check([1,2,3].filter(index=>!row(index).hidden).join()===numbers.join(),'Only the matching items appear under '+chip+'.');
 }
 for(const [number,label] of [[1,'Question'],[2,'Answering'],[3,'Answered']]){
  const pills=Array.from(row(number).querySelectorAll('[data-label="State"] .list-state'),pill=>pill.textContent);
  check(pills.join()===label,'Row '+number+' shows one '+label+' pill.');
 }
 show('answered').click();await paint();
 const item=row(3);
 check(item.dataset.unreadAnswer==='true','The answer is unread.');
 check(item.querySelector('.list-row [data-new-answer]'),'The State box shows New answer.');
 const detail=await openRow(item);
 const form=detail.querySelector('[data-question-read]'),words=form.elements.words;
 check(words.labels[0]?.textContent==='Your words','The words field has a visible label.');
 const submit=form.querySelector('[value="read"]');
 const ask=form.querySelector('[value="question"]');
 check(submit.getAttribute('aria-description')==='Mark read closes this question.','Mark read explains when it closes a question.');
 const linkedIcon=detail.querySelector('[data-linked-items] .list-type');
 for(const [target,description] of [[submit,'Mark read closes this question.'],[linkedIcon,'Question']]){
  check(Boolean(target),'The tooltip has a control.');
  if(!target) continue;
  target.focus();
  check(getComputedStyle(target,'::after').content===JSON.stringify(description),'Focus shows '+description);
 }
 const header=document.querySelector('.page-top'), savedScroll=scrollY, savedPadding=document.body.style.paddingBottom;
 const hitTest=document.createElement('style');
 hitTest.textContent='[data-linked-items] .list-type::after{pointer-events:auto!important}';
 document.head.append(hitTest);
 document.body.style.paddingBottom='100vh';
 try{
  scrollBy({top:linkedIcon.getBoundingClientRect().top-header.getBoundingClientRect().bottom-8,behavior:'instant'});
  await paint();
  const bounds=linkedIcon.getBoundingClientRect(), gap=bounds.top-header.getBoundingClientRect().bottom;
  check(gap>=6 && gap<=10,'The icon sits just below the sticky header.');
  const tip=getComputedStyle(linkedIcon,'::after');
  const pixels=names=>names.reduce((sum,name)=>sum+(parseFloat(tip[name])||0),0);
  const height=pixels(['height','paddingTop','paddingBottom','borderTopWidth','borderBottomWidth']);
  const width=pixels(['width','paddingLeft','paddingRight','borderLeftWidth','borderRightWidth']);
  const x=bounds.left+pixels(['left']);
  const y=tip.bottom==='auto' ? bounds.top+pixels(['top']) : bounds.bottom-pixels(['bottom'])-height;
  check([x+5,x+width-5].every(left=>[y+5,y+height-5].every(top=>document.elementFromPoint(left,top)===linkedIcon)),
   'The full tooltip is visible beside the sticky header.');
 }finally{
  hitTest.remove();
  document.body.style.paddingBottom=savedPadding;
  scrollTo({top:savedScroll,behavior:'instant'});
 }
 check(ask.disabled && !submit.disabled,'Mark read can save without words.');
 check(ask.textContent==='Ask a follow-up' && sendReceiver(ask)==='morty','Ask a follow-up names the keeper.');
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const originalFetch=window.fetch.bind(window);
 let posts=0;
 window.fetch=(url,options)=>{
  if(url===reviewSaveFailurePath) return Promise.resolve(Response.json({outcome:'missing'}));
  if(url!==location.pathname || options?.method!=='POST') return originalFetch(url,options);
  check(options.body.get('words')==='I will use that width.','Mark read sends the words beside it.');
  if(++posts===1) return Promise.resolve(Response.json({state:'read'}));
  return Promise.resolve(Response.json({words_saved:true,item_state:'Closed',unread:'false',detail_closed:true,
   reply_chip:'closed',reply_pill:'closed'}));
 };
 words.value='I will use that width.';words.dispatchEvent(new Event('input',{bubbles:true}));
 check(!ask.disabled,'Words enable Ask a follow-up.');
 submit.click();
 await until(()=>form.querySelector('[data-send-status]').textContent.startsWith('Not saved'));
 check(words.value==='I will use that width.','An unconfirmed save keeps the draft.');
 submit.click();
 await until(()=>item.dataset.state==='Closed');
 check(words.value==='' && posts===2,'A confirmed save clears the submitted words.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_need_you_total_counts_the_question_chips(self) -> None:
        _ = self.studio_team_question()
        self.file_answered_studio_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const count=name=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+name+'"]').dataset.filterCount;
 const total=document.querySelector('[data-list-count]');
 check(count('question')==='1' && count('answered')==='1','Question holds the question and Answered holds the answer.');
 check(total.textContent.endsWith(' · 2 need you'),'The total adds the Question and Answered counts.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_overlapping_mark_reads_keep_the_latest_report_between_table_and_dialog(self) -> None:
        self.check_overlapping_mark_reads(r"""
 const older=await send(await linked(),'Dialog words.');
 close();
 unknown(await send(await table(),'Table words.'));
 await checkReports(1);
 saved(older);
 await paint();
 const inDialog=await linked();
 check(status(inDialog).textContent===reviewSaveUnknown,'Keep the newer report when it moves to the dialog.');
 missing(reports[0].reply);
 await paint();
 check(status(inDialog).querySelector('a')?.textContent==='Bug 42','Show the newer Bug in the dialog.');
 check(inDialog.elements.words.value==='Table words.','Keep the newer draft in the dialog.');
 const oldFailure=await send(inDialog,'Another dialog attempt.');
 close();
 const final=await table();
 saved(await send(final,'Latest table words.'));
 await paint();
 check(status(final).hidden && final.elements.words.value==='','The newer request saves its own words.');
 unknown(oldFailure);
 await checkReports(2);
 missing(reports[1].reply);
 await paint();
 check(status(final).hidden && final.elements.words.value==='','The older failure can file a Bug without replacing the saved result.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_mark_read_with_an_unconfirmed_reply_files_one_bug(self) -> None:
        self.file_answered_studio_question()
        with (self.studio_review_server() as origin,
              patch.object(change_page, "send_to_staff", return_value="sent")):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const item=row(1);
 const form=(await openRow(item)).querySelector('[data-question-read]');
 const words=form.elements.words,status=form.querySelector('[data-send-status]');
 const realFetch=window.fetch.bind(window);
 let report,sendToServer=false;
 window.fetch=(url,options)=>{
  if(url===reviewSaveFailurePath) report=new URLSearchParams(options.body);
  if(url===location.pathname && options?.method==='POST' && options.body.get('action')==='read'){
   const incomplete=()=>Response.json({state:'read'});
   return sendToServer ? realFetch(url,options).then(incomplete) : Promise.resolve(incomplete());
  }
  return realFetch(url,options);
 };
 words.value='I will use that width.';words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="read"]').click();
 const bug=()=>status.querySelector('[data-review-bug-link]');
 await until(bug);
 check(status.textContent==='Not saved. '+bug().textContent+' is filed.','Use the 495 line and Bug link.');
 check(words.value==='I will use that width.','Keep the draft when the save is absent.');
 check(item.dataset.state==='Answered','Keep the question Answered.');
 const repeated=await realFetch(reviewSaveFailurePath,{method:'POST',body:report});
 check((await repeated.json()).bug?.href===bug().getAttribute('href'),'The same report returns the same Bug.');
 sendToServer=true;
 form.querySelector('[value="read"]').click();
 // Item 941: All keeps the closed row, and the refresh marks it as a Closed row.
 await until(()=>!row(1) || row(1).dataset.state==='Closed' || row(1).hasAttribute('data-closed-row'));
 check(words.value==='','The saved receipt clears the submitted words.');
""")
        question, bug = sorted(the_list.records(MORTY.id, include_closed=True), key=lambda item: item.number)
        self.assertEqual(question.state, the_list.ItemState.CLOSED)
        self.assertEqual(bug.title, review_submissions.REVIEW_SAVE_BUG_TITLE)
        record, = investigation.records(MORTY.id, include_read=True)
        self.assertIn("Page: " + studio_page.PAGE_PATH, record.question)
        self.assertIn("I will use that width.", record.question)

    def test_question_read_form_takes_priority_over_a_second_waiting_question(self) -> None:
        key = "submission/question/waiting-and-answered"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        identity = f"L{row.number}"
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            for request, words in (("ask-one", "Which width fits?"), ("ask-two", "Which height fits?")):
                delivery = list_question_delivery.ask_question(row.keeper, identity, the_list.PageRequest(request, "question", words),
                                                 status)
                change_page.deliver(delivery, status)
        waiting = list_page.saved_action_state(row.keeper, identity, status=status)
        self.assertEqual(waiting["waiting_for_answer"], "true")
        with patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", identity, "--question", "Q1", "--text", "Use 800 pixels."]), 0)
        saved = list_page.saved_action_state(row.keeper, identity, status=status, include_detail=True)
        self.assertEqual((saved["item_state"], saved["open_question"], saved["waiting_for_answer"]),
                         ("Answered", "true", "false"))
        detail = saved.get("detail_html", "")
        self.assertIn('data-question="Q2"', detail)
        self.assertIn('>Your words</label>', detail)
        self.assertIn('value="read">Mark read</button>', detail)
        self.assertNotIn('data-waiting-actions', detail)

    def cut_question_form(self, item: the_list.ListItem, status: change_page.DeliveryStatus) -> tuple[str, dict[str, str]]:
        detail = list_page.render_item_detail(status.root, list_page.ListRecord(MORTY.id, item),
                                             status=status, review_records={}).decode()
        form = detail.split("data-feedback-form", 1)[1].split("</form>", 1)[0]
        signed = {match[1]: html.unescape(match[2]) for match in
                  re.finditer(r'name="(keeper|id|request|token|change_read)" value="([^"]*)"', form)}
        return form, signed

    def test_question_words_and_followup_share_the_owner_or_keeper(self) -> None:
        item = self.answered_team_question()
        status = change_page.DeliveryStatus(self.root / "reviews")
        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True),
              patch.object(change_page, "send_question", return_value=question_outcome()) as send):
            form, fields = self.cut_question_form(item, status)
            self.assertEqual(form.count(f'data-send-receiver="{OWNER.name}"'), 2)
            list_page.deliver(list_page.submit(status.root, urlencode({
                **{name: value for name, value in fields.items() if name != "change_read"}, "action": "question", "words": "Does the layout fit?", "until": "",
            }), status))
        self.assertEqual(send.call_args.args[0], OWNER.id)
        item = the_list.load(MORTY.id, item.id)
        self.assertIs(item.state, the_list.ItemState.WORKING)
        with (patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id, "--question", "Q1",
                                           "--text", "Yes, the layout fits."]), 0)
        item = the_list.load(MORTY.id, item.id)
        self.assertIs(item.state, the_list.ItemState.ANSWERED)

        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=False),
              patch.object(change_page, "send_question", return_value=question_outcome()) as send):
            form, fields = self.cut_question_form(item, status)
            self.assertEqual(form.count(f'data-send-receiver="{MORTY.name}"'), 2)
            _ = list_page.submit(status.root, urlencode({
                **fields, "action": "read", "words": "Use that layout.", "until": "",
            }), status)
            item = the_list.load(MORTY.id, item.id)
            _, fields = self.cut_question_form(item, status)
            _ = list_page.submit(status.root, urlencode({
                **{name: value for name, value in fields.items() if name != "change_read"}, "action": "tell", "words": "Keep the spacing.", "until": "",
            }), status)
            item = the_list.load(MORTY.id, item.id)
            _, fields = self.cut_question_form(item, status)
            list_page.deliver(list_page.submit(status.root, urlencode({
                **{name: value for name, value in fields.items() if name != "change_read"}, "action": "question", "words": "Does the menu fit too?", "until": "",
            }), status))
        item = the_list.load(MORTY.id, item.id)
        notices = {notice.action: notice.recipient_id(MORTY.id)
                   for notice in the_list.feedback_requests(item).values() if notice.words in (
                       "Use that layout.", "Keep the spacing.")}
        self.assertEqual(notices, {"read": MORTY.id, "tell": MORTY.id})
        self.assertEqual(send.call_args.args[0], MORTY.id)
        self.assertIs(item.state, the_list.ItemState.WORKING)

    def test_question_and_reply_times_appear_once_in_the_list(self) -> None:
        item = self.answered_team_question()
        status = change_page.DeliveryStatus(self.root / "reviews")
        detail = list_page.render_item_detail(status.root, list_page.ListRecord(MORTY.id, item),
                                             status=status, review_records={}).decode()
        for duration in (9, 5):
            stamp = (NOW - timedelta(minutes=duration)).isoformat()
            self.assertEqual(detail.count(f'<time datetime="{stamp}"'), 1)
        self.assertEqual(detail.count("Will the controls fit?"), 1)
        self.assertEqual(detail.count("Yes, with the new spacing."), 1)

    def test_question_from_nate_shows_each_reply_and_time_once(self) -> None:
        key = "submission/question/two-exchanges"
        words, reply = "Will the first screen fit?", "The first screen fits."
        prompt = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, words, NOW - timedelta(minutes=9), list_exchange.Nate.USER,
            OWNER.id, list_exchange.ExchangeAnswer(reply, NOW - timedelta(minutes=5), list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (prompt,), "Check the screens", linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        item = the_list.load(row.keeper, f"L{row.number}")
        status = change_page.DeliveryStatus(self.root / "reviews")
        _, fields = self.cut_question_form(item, status)
        _ = fields.pop("change_read", None)
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            list_page.deliver(list_page.submit(status.root, urlencode({
                **fields, "action": "question", "words": "Will the next screen fit?", "until": "",
            }), status))
        with patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The next screen fits."]), 0)
        item = the_list.load(row.keeper, item.id)
        question, = item.questions
        assert question.answer is not None
        detail = list_page.render_item_detail(status.root, list_page.ListRecord(row.keeper, item),
                                             status=status, review_records={}).decode()
        for value in (words, reply, question.words, question.answer.text):
            with self.subTest(text=value):
                self.assertEqual(detail.count(value), 1)
        for stamp in (NOW - timedelta(minutes=9), NOW - timedelta(minutes=5),
                      datetime.fromisoformat(question.asked_at), datetime.fromisoformat(question.answer.answered_at)):
            with self.subTest(time=stamp):
                self.assertEqual(detail.count(f'<time datetime="{stamp.isoformat()}"'), 1)

    def test_followup_keeps_nates_heading_and_time_after_answer(self) -> None:
        item = self.answered_team_question()
        status = change_page.DeliveryStatus(self.root / "reviews")
        words = "Does the layout fit?"
        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True),
              patch.object(change_page, "send_question", return_value=question_outcome())):
            _, fields = self.cut_question_form(item, status)
            _ = fields.pop("change_read", None)
            list_page.deliver(list_page.submit(status.root, urlencode({
                **fields, "action": "question", "words": words, "until": "",
            }), status))
        item = the_list.load(MORTY.id, item.id)
        question, = item.questions
        time = datetime.fromisoformat(question.asked_at).isoformat()
        for answered in (False, True):
            with self.subTest(answered=answered):
                if answered:
                    with patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO()):
                        self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id, "--question",
                                                       question.question_id, "--text", "Yes, it fits."]), 0)
                current = the_list.load(MORTY.id, item.id)
                detail = list_page.render_item_detail(status.root, list_page.ListRecord(MORTY.id, current),
                                                     status=status, review_records={}).decode()
                card = detail.split(f'data-question="{question.question_id}">', 1)[1].split("</section>", 1)[0]
                self.assertIn(f'<h3>Question from nate · <time datetime="{time}">', card)
                self.assertEqual(detail.count(f'<time datetime="{time}">'), 1)

    def test_followup_button_stays_in_the_row_until_mark_read_closes(self) -> None:
        item = self.answered_team_question()
        status = change_page.DeliveryStatus(self.root / "reviews")
        form, _ = self.cut_question_form(item, status)
        row = form.split('class="list-composer-bar"', 1)[1]
        self.assertIn("Ask a follow-up", row)
        self.assertIn('value="question"', row)
        self.assertEqual(form.count('name="words"'), 1)
        # List 2495: Mark read with no words on the last answer closes the question.
        read = the_list.mark_read(MORTY.id, item.id, source=the_list.PAGE_SOURCE)
        self.assertIs(read.state, the_list.ItemState.CLOSED)

    def test_open_followup_on_a_question_to_nate_shows_only_under_answering(self) -> None:
        item = self.studio_team_question()
        prompt, = the_list.question_item_exchanges(item)
        answer = list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (replace(prompt, answer=answer),), item.title,
                                        linked=investigation.ListDestination(MORTY.id, item.number),
                                        owner=DWIGHT.id, members=staff.snapshot())
        answered = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertIn("Answered by", answered.get("detail_html", ""))
        status = change_page.DeliveryStatus(self.root / "reviews")
        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              redirect_stdout(io.StringIO())):
            request = the_list.PageRequest("followup", "question", "Will it fit a phone?")
            change_page.deliver(list_question_delivery.ask_question(MORTY.id, item.id, request, status), status)
        pending = the_list.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_followup(pending))
        self.assertEqual(the_list.unread_answer_ids(pending), frozenset())
        saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertEqual(saved["reply_chip"], "answering")
        self.assertNotIn('value="read">Mark read</button>', saved.get("detail_html", ""))
        self.assertNotIn("Answered by", saved.get("detail_html", ""))

    def test_mark_read_keeps_a_question_to_nate_working_while_a_followup_waits(self) -> None:
        item = self.studio_team_question()
        prompt, = the_list.question_item_exchanges(item)
        answer = list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ)
        answered_prompt = replace(prompt, answer=answer)
        answered = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, prompt.source_key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Will it fit a phone?", NOW, list_exchange.Nate.USER, DWIGHT.id,
            list_exchange.ExchangeAnswer("Yes.", NOW, list_exchange.AnswerRead.UNREAD))
        waiting = replace(answered, exchange_id="followup:2", question="Will it fit a tablet?",
                          answer=list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (answered_prompt, answered, waiting), item.title,
                                        linked=investigation.ListDestination(MORTY.id, item.number),
                                        owner=DWIGHT.id, members=staff.snapshot())
        path = the_list.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(re.sub(r'^state: ".+"$', 'state: "Answered"', path.read_text(), count=1,
                                   flags=re.MULTILINE))
        self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.ANSWERED)
        # List 2495: a follow-up of nate that waits for its answer keeps the item open.
        self.assertIs(the_list.mark_read(MORTY.id, item.id, source=the_list.PAGE_SOURCE).state,
                      the_list.ItemState.WORKING)

    def test_mark_read_of_the_last_answer_to_nate_closes_without_a_tooltip(self) -> None:
        item = self.studio_team_question()
        prompt, = the_list.question_item_exchanges(item)
        answer = list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ)
        answered_prompt = replace(prompt, answer=answer)
        destination = investigation.ListDestination(MORTY.id, item.number)
        members = staff.snapshot()
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (answered_prompt,), item.title, linked=destination, owner=DWIGHT.id,
                                        members=members)
        followup = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, prompt.source_key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Will it fit a phone?", NOW, list_exchange.Nate.USER, DWIGHT.id,
            list_exchange.ExchangeAnswer("Yes.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (answered_prompt, followup), item.title, linked=destination,
                                        owner=DWIGHT.id, members=members)
        saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertEqual(saved["item_state"], "Answered")
        caller = the_list.ListCloseCaller(DWIGHT, True)
        store = list_draft.list_records(MORTY.id, the_list.ListError)
        fields, body = store.read(item.id)
        for marks in (fields.get("marks", "[]"), '["Needs me"]'):
            with self.subTest(marks=marks):
                store.write(item.id, {**fields, "marks": marks}, body)
                with self.assertRaisesRegex(the_list.ListError, r"Close a question only from New or Working state\."):
                    _ = the_list.close(MORTY.id, item.id, "Close the question.", source=DWIGHT.name, assigned_to=caller)
        store.write(item.id, fields, body)
        detail = saved.get("detail_html", "")
        self.assertIn('value="read">Mark read</button>', detail)
        self.assertNotIn('aria-description="Mark read closes this question."', detail)
        # List 2495: nothing stays open, so Mark read closes the question.
        self.assertIs(the_list.mark_read(MORTY.id, item.id, source=the_list.PAGE_SOURCE).state,
                      the_list.ItemState.CLOSED)

        key = "question/read-field-updates"
        exchange = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which layout fits?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=members)
        identity = f"L{row.number}"
        path = the_list.folder(row.keeper) / f"{identity}.md"
        working = re.sub(r'^eta: .+$', 'eta: "Waiting for nate"', path.read_text(), count=1, flags=re.MULTILINE)
        _ = conf.path("the_list").write_text("# whole: 1..\nmax_chars.latest_status=200\n")
        status = change_page.DeliveryStatus(self.root / "reviews")
        news = console.NewsRequest(status.root)
        updates = (
            (OWNER, "--latest-status", "The layout fits.", ()),
            (MORTY, "--latest-status", "The labels fit.", ("--source", "morty")),
            (MORTY, "--owner", OTHER.id, ("--source", "morty")),
        )
        for state in (the_list.ItemState.WORKING, the_list.ItemState.ANSWERED):
            stored = working.replace('state: "Working"\n', f'state: "{state.value}"\n', 1)
            for caller, option, value, source_options in updates:
                with self.subTest(state=state.value, caller=caller.name, option=option):
                    _ = path.write_text(stored)
                    with patch.object(staff, "caller_identity", return_value=caller.current_session):
                        self.assertEqual(the_list.main(["update", "--id", identity, option, value, *source_options]), 0)
                    saved = list_page.saved_action_state(row.keeper, identity, status=status, include_detail=True)
                    self.assertEqual((saved["item_state"], saved["unread"], saved.get("unread_answer")),
                                     (state.value, "false", "false"))
                    self.assertFalse(list_page.waiting_updates(news))
                    detail = saved.get("detail_html", "")
                    self.assertIn(exchange.question, detail)
                    if state is the_list.ItemState.WORKING:
                        self.assertNotIn('value="read">Mark read</button>', detail)
                    else:
                        current = the_list.load(row.keeper, identity)
                        _ = list_page.submit(status.root, urlencode(self.rendered_list_read(current, status)), status)
                        # List 2495: Mark read on the last read answer closes the question.
                        self.assertIs(the_list.load(row.keeper, identity).state, the_list.ItemState.CLOSED)
        _ = path.write_text(working)

        with self.subTest(question="from nate"):
            key = "submission/question/read-field-updates"
            reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, OWNER.id,
                list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ))
            pending = replace(reply, exchange_id="followup:2", question="Will it fit a phone?",
                              answer=list_exchange.QuestionWithoutAnswer.OPEN)
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (reply, pending), reply.question,
                                              linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
            identity = f"L{row.number}"
            path = the_list.folder(row.keeper) / f"{identity}.md"
            _ = path.write_text(path.read_text().replace('state: "Working"\n', 'state: "Answered"\n', 1))
            current = the_list.load(row.keeper, identity)
            self.assertIs(current.state, the_list.ItemState.ANSWERED)
            self.assertFalse(list_page.waiting_updates(news))
            _ = list_page.submit(status.root, urlencode(self.rendered_list_read(current, status)), status)
            self.assertIs(the_list.load(row.keeper, identity).state, the_list.ItemState.CLOSED)

        unread_moves = (
            ("approval ask", "question/approval", list_exchange.Source.STAFF_QUESTION,
             list_exchange.Direction.QUESTION_TO_NATE, OWNER.id, list_exchange.Nate.USER, "initial", "New"),
            ("parking", "submission/question/parking", list_exchange.Source.SCOPED_REPLY,
             list_exchange.Direction.ANSWER_TO_NATE, list_exchange.Nate.USER, OWNER.id, "followup:1", "Working"),
        )
        for move, key, exchange_source, direction, asker, recipient, exchange_id, state in unread_moves:
            with self.subTest(unread_move=move):
                exchange = list_exchange.Exchange(exchange_source, key, exchange_id, direction, "Which labels fit?",
                                                  NOW, asker, recipient, list_exchange.QuestionWithoutAnswer.OPEN)
                with the_list.lock_exchange_source(key) as source:
                    row = the_list.file_exchanges(source, (exchange,), exchange.question,
                                                  linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
                identity = f"L{row.number}"
                if move == "approval ask":
                    _ = the_list.add_ask(row.keeper, identity, kind=the_list.AskKind.APPROVAL, target=OWNER.id,
                                         what="Approve the labels.", why="The labels changed.", config=False,
                                         requester=row.keeper, source="morty")
                else:
                    _ = the_list.park(row.keeper, identity, NOW + timedelta(days=1), source=the_list.PAGE_SOURCE)
                current = the_list.load(row.keeper, identity)
                saved = list_page.saved_action_state(row.keeper, identity, status=status, include_detail=True)
                self.assertEqual((saved["item_state"], saved["unread"], saved.get("unread_answer")),
                                 (state, "true", "false"))
                self.assertNotIn('value="read">Mark read</button>', saved.get("detail_html", ""))
                with self.assertRaises(the_list.ListError):
                    _ = list_page.submit(status.root, urlencode(self.fields(current, "read")), status)
                self.assertEqual(the_list.load(row.keeper, identity), current)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_answers_chip_includes_a_parked_question_with_a_new_reply(self) -> None:
        key = "submission/question/parked-and-answered"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        members = staff.snapshot()
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=members)
        _ = the_list.park(row.keeper, f"L{row.number}", NOW + timedelta(days=1), source="nate")
        reply = replace(exchange, answer=list_exchange.ExchangeAnswer(
            "Use 800 pixels.", NOW + timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            self.assertEqual(the_list.file_exchanges(source, (reply,), reply.question, linked=row,
                                                      owner=OWNER.id, members=members), row)
        page = without_scripts(self.render_card_fixture(self.root / "reviews", include_counts=False, query="show=answered").decode())
        summary = re.search(r'<tbody data-list-item[^>]+data-number="1"[^>]*>', page)
        assert summary is not None
        self.assertNotIn(" hidden", summary[0])
        self.assertIn('data-parked="true"', summary[0])
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const answers=document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]');
 answers.click();await paint();
 check(!row(1).hidden && row(1).dataset.parked==='true','Answered includes the parked question.');
 check(row(1).querySelector('.list-state').textContent==='Answered','The parked question shows Answered.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_make_it_a_work_item_menu_sets_the_kind(self) -> None:
        self.file_answered_studio_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1);
 const menu=(await openRow(item)).querySelector('[data-work-item-menu]');
 const toggle=menu.querySelector('[data-work-item-toggle]'),choices=menu.querySelector('[role=menu]');
 check(choices.hidden && toggle.textContent==='Make it a work item ▾','The menu starts closed.');
 toggle.click();await paint();
 check(!choices.hidden && toggle.getAttribute('aria-expanded')==='true','The button opens the menu.');
 check([...choices.querySelectorAll('[role=menuitem] b')].map(kind=>kind.textContent).join()===
  'Bug,Enhancement,Investigation,Proposal,Efficiency','The menu lists the five kinds.');
 check(choices.querySelector('p').textContent==='Item 1 keeps its number and your words.','The menu names the item.');
 toggle.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));await paint();
 check(choices.hidden && toggle.getAttribute('aria-expanded')==='false' && !recordDetails(item).hidden,
  'Escape closes the menu and keeps the card open.');
 toggle.click();await paint();
 menu.closest('form').elements.words.click();await paint();
 check(choices.hidden,'A click outside closes the menu.');
 toggle.click();await paint();
 choices.querySelector('[value="work-item-investigation"]').click();
 await until(()=>item.dataset.state==='Working');
 check(!recordDetails(item).querySelector('[data-work-item-menu]'),'A work item has no menu.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_shows_an_open_question_update_on_request(self) -> None:
        with self.subTest(reply="List follow-up"):
            self.browser_studio_question_updates("refresh")
        with self.subTest(reply="first filed answer"):
            self.browser_studio_filed_reply("first answer")
        with self.subTest(reply="next filed answer"):
            self.browser_studio_filed_reply("new mark")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_keeps_one_toast_for_two_question_updates(self) -> None:
        self.browser_studio_question_updates("second update")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_keeps_one_toast_for_two_incoming_answers(self) -> None:
        self.browser_studio_question_updates("two answers")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_offers_updates_after_a_stale_mark_read(self) -> None:
        with self.subTest(reply="List follow-up"):
            self.browser_studio_question_updates("stale read")
        with self.subTest(reply="filed answer"):
            self.browser_studio_filed_reply("stale read")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_shows_the_update_before_asking_a_followup(self) -> None:
        item = self.studio_question_with_followup()
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        self.answer_studio_followup(item)
        updated = self.render_card_fixture(root, include_counts=False).decode()
        with self.subTest(reply="fresh draft"):
            self.browser_studio_asks_after_update(initial, updated)
        with self.subTest(reply="lost reply"):
            self.browser_studio_retries_followup_after_answer(item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_keeps_a_followup_draft_if_the_updated_form_has_no_ask(self) -> None:
        item = self.studio_question_with_followup()
        root = self.root / "reviews"
        initial = self.render_card_fixture(root, include_counts=False).decode()
        self.answer_studio_followup(item)
        updated = self.render_card_fixture(root, include_counts=False).decode()
        self.browser_studio_asks_after_update(initial, updated, ask_available=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_ask_followup_names_the_owner(self) -> None:
        self.file_answered_studio_question()
        _ = the_list.update(MORTY.id, "L1", {"producer": DWIGHT.id}, source="fixture")
        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const item=row(1);
 const ask=(await openRow(item)).querySelector('[data-question-read] [value="question"]');
 check(sendReceiver(ask)==='sdlc','Ask a follow-up names the item owner.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_saved_followup_reads_the_reply_and_leaves_answered(self) -> None:
        self.file_answered_studio_question()
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const show=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const count=value=>show(value).dataset.filterCount;
 const item=row(1);
 check(count('answered')==='1' && count('answering')==='0','Start with one answer.');
 const form=(await openRow(item)).querySelector('[data-question-read]');
 const fetchPage=window.fetch.bind(window);
 window.fetch=(url,options)=>{
  if((options?.method ?? 'GET')==='GET' && String(url).split('?')[0]===location.pathname)
   return Promise.reject(new Error('Use the action response for this test.'));
  return fetchPage(url,options);
 };
 const words=form.elements.words;
 words.value='What fits on a phone?';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="question"]').click();
 await until(()=>item.dataset.openFollowup==='true');
 await paint();
 check(count('answered')==='0','The follow-up reads the reply, so the row leaves Answered.');
 check(count('answering')==='1','The open follow-up puts the row in Answering.');
 check(item.querySelector('[data-open-question-note]')?.textContent==='morty answering',
  'Show the saved recipient after the follow-up.');
 show('answering').click();
 await paint();
 check(!item.hidden && !item.querySelector('[data-new-answer]'),'Answering shows the row with no New answer mark.');
 show('answered').click();
 await paint();
 check(item.hidden,'Answered does not show the row.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_followup_with_an_open_approval_shows_only_under_answering(self) -> None:
        self.file_answered_studio_question()
        item, = the_list.records(MORTY.id)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            status = change_page.DeliveryStatus(self.root / "reviews")
            request = the_list.PageRequest("followup", "question", "What fits on a phone?")
            change_page.deliver(list_question_delivery.ask_question(MORTY.id, item.id, request, status), status)
            _ = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.APPROVAL, target=OWNER.id,
                                 what="Publish.", why="The layout is ready.", config=False,
                                 requester=MORTY.id, source="morty")
            self.open_studio_review_fixture(origin, "?show=answering")
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1);
 const answering=document.querySelector('#filter-show-answering');
 const answered=document.querySelector('#filter-show-answered');
 check(!item.hidden && answering.dataset.filterCount==='1' && answered.dataset.filterCount==='0',
  'The open follow-up counts only under Answering.');
 check(!item.querySelector('.list-row [data-new-answer]'),'The follow-up read the reply, so no New answer mark shows.');
 const detail=await openRow(item);
 check(!detail.querySelector('[value="read"]'),'The read reply has no Mark read button.');
""")
            saved = the_list.load(MORTY.id, item.id)
            self.assertTrue(the_list.has_open_followup(saved))
            self.assertEqual(len(the_list.open_asks(saved)), 1)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_only_answered_questions_show_ask_a_follow_up(self) -> None:
        _ = self.studio_team_question()
        self.file_answered_studio_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const answer=row(2);
 const followUp=(await openRow(answer)).querySelector('[data-question-read] [value="question"]');
 check(followUp.textContent==='Ask a follow-up' && followUp.getAttribute('aria-label')==='Ask a follow-up, morty',
  'The answered row names the follow-up button.');
 const question=row(1);
 question.querySelector('.list-toggle').click();
 const ask=()=>recordDetails(question).querySelector('[data-studio-question-card] [value="question"]');
 await until(ask);
 check(ask().textContent==='Ask question','The unanswered row keeps Ask question.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_answers_the_team_question_in_its_open_row(self) -> None:
        item = self.studio_team_question()
        self.file_answered_studio_question()
        with (patch.object(serve.ReviewLinksHandler, "deliver_review", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const show=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const answered=row(2);
 const answeredLabel=(await openRow(answered)).querySelector('[data-question-read]').elements.words.labels[0];
 const labelStyle=label=>{
  const style=getComputedStyle(label);
  return [style.color,style.fontSize,style.fontWeight,style.display,style.marginBottom].join('|');
 };
 const answeredStyle=labelStyle(answeredLabel);
 const item=row(1);
 check(!item.hidden && !recordIsOpen(item),'The Needs me chip shows the closed row.');
 item.querySelector('.list-toggle').click();
 await until(()=>recordDetails(item).querySelector('[data-studio-question-card] [data-review-form]'));
 const card=recordDetails(item).querySelector('[data-studio-question-card]');
 const form=card.querySelector('[data-review-form]');
 const openLabel=form.elements.feedback.labels[0];
 check(answeredLabel.textContent==='Your words' && openLabel.textContent==='Your words' && labelStyle(openLabel)===answeredStyle,
  'The answered row and the open question use the same label style.');
 check(!dialog.open && !card.querySelector('iframe'),'The question opens in the row.');
 check(card.textContent.includes('Both layouts fit the list.') &&
       card.textContent.includes('so readers can see the controls.'),'The card shows the reason and recommendation.');
 const choices=card.querySelectorAll('input[name=choice]');
 check(choices.length===2,'The card shows both choices.');
 check(form.querySelector('[value="question"]').disabled,'Ask question needs words.');
 choices[1].click();
 check(form.elements.feedback.value==='Use the wide layout.','The choice fills Your words.');
 check(!form.querySelector('[value="question"]').disabled,'Words enable Ask question.');
 check(form.querySelector('[data-later-toggle]').textContent.trim().startsWith('Later'),'The card has Later.');
 form.elements.feedback.value='';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 choices[1].click();
 check(choices[1].checked && form.elements.feedback.value==='','The checked choice leaves Your words blank.');
 show('question').click();await paint();
 form.querySelector('[value="answer"]').click();
 await until(()=>row(1)?.hidden);
 check(!dialog.open,'Answer leaves Questions without opening a window.');
""")
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved.state, the_list.ItemState.WORKING)
        exchange, = saved.filed_exchanges
        assert isinstance(exchange.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(exchange.answer.text, "Use the wide layout.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refused_held_answer_keeps_the_question_notice_and_draft(self) -> None:
        item = self.studio_team_question()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        with (patch.object(review_page.ReviewSnapshotCache, "save",
                           side_effect=ValueError("The fixture refuses Answer.")) as save,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(r"""
 const item=row(1);
 await openRow(item);
 const card=()=>recordDetails(row(1)).querySelector('[data-studio-question-card]');
 const form=()=>card()?.querySelector('[data-review-form]');
 const choice=()=>card().querySelectorAll('input[name=choice]')[1];
 const notice=()=>card()?.querySelector('[data-send-status]');
 const undo=()=>document.querySelector('[data-send-undo]:has(button)');
 const words='Use the wide layout for the first page.';
 const failure='Not saved: The fixture refuses Answer.';
 await until(form);
 const original=form();
 choice().click();
 original.elements.feedback.value=words;
 original.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 original.querySelector('[value="answer"]').click();
 await until(undo);
 check(undo().querySelector('span').textContent==='Saving.','The hold shows Saving.');
 await until(()=>row(1)?.hidden);
 await until(()=>!row(1)?.hidden && notice()?.textContent===failure && !form()?.dataset.sending);
 check(!notice().hidden,'The returned card shows the refusal.');
 check(![...document.querySelectorAll('[data-send-undo] span')].some(text=>text.textContent==='Saved.'),
  'The toast has no Saved message after refusal.');
 check(form().elements.feedback.value===words && choice().checked,'The returned form keeps the words and choice.');
 window.returnedQuestionForm=form();
 document.activeElement.blur();
""")
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "The layout check is ready."}, source="fixture")
            self.studio_review_check(r"""
 const card=()=>recordDetails(row(1)).querySelector('[data-studio-question-card]');
 const form=()=>card()?.querySelector('[data-review-form]');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>form() && form()!==window.returnedQuestionForm);
 const notice=card().querySelector('[data-send-status]');
 check(notice.textContent==='Not saved: The fixture refuses Answer.' && !notice.hidden,
  'The rebound form shows the refusal.');
 check(form().elements.feedback.value==='Use the wide layout for the first page.' &&
  card().querySelectorAll('input[name=choice]')[1].checked,'The rebound form keeps the words and choice.');
""")
        save.assert_called_once()
        call = save.call_args
        assert call is not None
        self.assertEqual(parse_qs(cast(str, call.args[0]))["feedback"], ["Use the wide layout for the first page."])
        exchange, = the_list.load(MORTY.id, item.id).filed_exchanges
        self.assertIs(exchange.answer, list_exchange.QuestionWithoutAnswer.OPEN)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_question_refusals_stay_on_their_own_cards(self) -> None:
        item = self.studio_team_question()
        first, = the_list.question_item_exchanges(item)
        assert isinstance(first.asked_at, datetime)
        asked_at = first.asked_at + timedelta(minutes=1)
        parts = update_registration.QuestionParts(ask="Which label fits?", context="The card has room for one label.",
                                                   items=[], choices=[], recommend="")
        words = update_registration.question_text(parts)
        question = update_registration.OutstandingItem(since=asked_at.astimezone(user_zone()).strftime("%Y-%m-%dT%H:%M"),
                                                       text=parts["ask"], question=words, asked_by=OTHER.id, parts=parts)
        path = record_store.default_question_folder(MORTY.id) / f"question-{OTHER.id}-label.md"
        record = update_registration.QuestionRecord(path, MORTY.id, OTHER.id, question, "open")
        update_registration.write_question_record(record)
        key = review_items.question_record_key(record)
        exchange = replace(first, source_key=key, question=words, asked_at=asked_at, asker=OTHER.id)
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (exchange,), exchange.question,
                linked=investigation.ListDestination(MORTY.id, item.number), owner=OTHER.id, members=staff.snapshot())

        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        with (patch.object(review_page.ReviewSnapshotCache, "save",
                           side_effect=[ValueError("Keep the second answer."), ValueError("Keep the first answer.")]) as save,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(r"""
 const item=row(1);
 const cards=()=>[...recordDetails(item).querySelectorAll('[data-studio-question-card]')];
 const forms=()=>cards().map(card=>card.querySelector('[data-review-form]'));
 const notice=index=>cards()[index]?.querySelector('[data-send-status]');
 await openRow(item);
 check(cards().length===2,'The item has two Question cards.');
 await until(()=>forms().length===2 && forms().every(Boolean));
 const send=(index,words)=>{
  const form=forms()[index];
  form.elements.feedback.value=words;
  form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
  form.querySelector('[value="answer"]').click();
 };
 const second='Not saved: Keep the second answer.';
 send(1,'Use the short label.');
 await until(()=>notice(1)?.textContent===second && !forms()[1]?.dataset.sending);
 check(notice(0).hidden && !notice(1).hidden,'The refusal appears only on the second card.');
 send(0,'Use the wide layout.');
 await until(()=>notice(0)?.textContent==='Not saved: Keep the first answer.' && !forms()[0]?.dataset.sending);
 check(notice(1).textContent===second && !notice(1).hidden,'An action on the first card keeps the second refusal.');
 window.previousQuestionForms=forms();
 document.activeElement.blur();
""")
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "The labels are ready."}, source="fixture")
            self.studio_review_check(r"""
 const cards=()=>[...recordDetails(row(1)).querySelectorAll('[data-studio-question-card]')];
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>cards().length===2 && cards().every((card,index)=>{
  const form=card.querySelector('[data-review-form]');
  return form && form!==window.previousQuestionForms[index];
 }));
 const messages=cards().map(card=>card.querySelector('[data-send-status]').textContent);
 check(messages.join('|')==='Not saved: Keep the first answer.|Not saved: Keep the second answer.',
  'The refreshed cards show their own refusal.');
""")
        self.assertEqual(save.call_count, 2)

    def test_open_item_shows_the_newest_question_and_each_waiting_question(self) -> None:
        """Item 1087: the log holds each older question that waits for nobody."""
        times = [NOW + timedelta(hours=hours) for hours in range(4)]
        cards = [list_page.QuestionCard("old", times[0], False, ((times[0], "old row"),)),
                 list_page.QuestionCard("waits", times[1], True, ((times[1], "waits row"),)),
                 list_page.QuestionCard("newest", times[3], False, ((times[3], "newest row"),)),
                 list_page.QuestionCard("answered", times[2], False, ((times[2], "answered row"),))]
        shown, logged = list_page.shown_question_cards(cards)
        self.assertEqual([card.markup for card in shown], ["waits", "newest"])
        self.assertEqual(logged, [(times[0], "old row"), (times[2], "answered row")])
        self.assertEqual(list_page.shown_question_cards([]), ([], []))

    def test_studio_question_and_answer_use_the_short_time_form(self) -> None:
        item = self.studio_team_question()
        exchange, = item.filed_exchanges
        answer_time = NOW + timedelta(days=11, hours=4, minutes=19)
        answered = replace(exchange, answer=list_exchange.ExchangeAnswer(
            "Use the wide layout.", answer_time, list_exchange.AnswerRead.READ))
        cards = list_page.filed_exchange_cards(replace(item, filed_exchanges=(answered,)),
            NOW.astimezone(user_zone()), staff_names.StaffNames(staff.snapshot()), frozenset())
        shown = "".join(card.markup for card in cards)
        self.assertEqual(re.findall(r"<time[^>]*>([^<]+)</time>", shown),
                         ["Nov 16 18:00 EST", "Nov 27 17:19 EST"])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_later_reuses_short_preset_after_lost_responses(self) -> None:
        item = self.studio_team_question()
        delivered = ThreadingMock(wraps=list_page.deliver_with_outcome)
        with (patch.object(change_page, "send_to_staff", return_value=None) as send,
              patch.object(list_page, "deliver_with_outcome", new=delivered),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const item=row(1);
 item.querySelector('.list-toggle').click();
 const readForm=()=>recordDetails(item).querySelector('[data-studio-question-card] [data-review-form]');
 await until(readForm);
 const form=readForm(),notice=form.querySelector('[data-send-status]');
 const toggle=form.querySelector('[data-later-toggle]'),soon=form.querySelector('[data-later-preset="soon"]');
 const post=window.fetch.bind(window),requests=[];
 let now=Date.now();Date.now=()=>now;
 window.fetch=async (url,init)=>{
  if(init?.method!=='POST' || new URL(url,location.href).pathname!=='/console/studio/card') return post(url,init);
  const drop=requests.length<2;
  requests.push(String(init.body));
  const response=await post(url,init);
  if(!response.ok) throw new Error('The request failed with HTTP '+response.status+'.');
  if(drop) throw new Error('The fixture lost the response.');
  return response;
 };
 form.elements.feedback.value='Wait for the desktop check.';
 toggle.click();soon.click();
 await until(()=>!form.dataset.sending && !notice.hidden);
 check(requests.length===2 && requests[0]===requests[1],'The browser retries the first POST once.');
 now+=1000;
 toggle.click();soon.click();
 await until(()=>!recordIsOpen(item) || !form.dataset.sending && !notice.hidden);
 check(requests.length===3 && requests[2]===requests[0],'Later sends the original deadline and request ID.');
 check(!recordIsOpen(item),'The confirmed reply closes the row.');
""")
            delivered.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        send.assert_called_once()
        notice, = the_list.feedback_requests(the_list.load(MORTY.id, item.id)).values()
        self.assertEqual((notice.state, notice.form_words), ("sent", "Wait for the desktop check."))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_later_uses_a_new_request_after_an_expired_deadline_refusal(self) -> None:
        item = self.studio_team_question()
        delivered = ThreadingMock(wraps=list_page.deliver_with_outcome)
        with (patch.object(change_page, "send_to_staff", return_value=None) as send,
              patch.object(list_page, "deliver_with_outcome", new=delivered),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const item=row(1);
 item.querySelector('.list-toggle').click();
 const readForm=()=>recordDetails(item).querySelector('[data-studio-question-card] [data-review-form]');
 await until(readForm);
 const form=readForm(),notice=form.querySelector('[data-send-status]');
 const toggle=form.querySelector('[data-later-toggle]'),soon=form.querySelector('[data-later-preset="soon"]');
 const post=window.fetch.bind(window),requests=[];
 const present=Date.parse(FIXTURE_NOW);let now=present-604800000;Date.now=()=>now;
 window.fetch=async (url,init)=>{
  if(init?.method==='POST' && new URL(url,location.href).pathname==='/console/studio/card'){
   requests.push(new URLSearchParams(init.body));
  }
  return post(url,init);
 };
 form.elements.feedback.value='Wait for the desktop check.';
 toggle.click();soon.click();
 await until(()=>!form.dataset.sending && !notice.hidden);
 check(notice.textContent.includes('Choose a future parking date.'),'The server refuses the expired deadline.');
 check(requests.length===1,'The confirmed refusal ends the request.');
 now=present;
 toggle.click();soon.click();
 await until(()=>!recordIsOpen(item) || !form.dataset.sending && !notice.hidden);
 check(requests.length===2,'Later sends a second request.');
 check(requests[0].get('request')!==requests[1].get('request'),'The second request has a new ID.');
 check(Date.parse(requests[1].get('later'))>present,'The second request has a future deadline.');
 check(!recordIsOpen(item),'The second request saves the item.');
""".replace("FIXTURE_NOW", json.dumps(NOW.isoformat())))
            delivered.wait_until_called(timeout=TEST_HANG_GUARD_SECS)
        send.assert_called_once()
        notice, = the_list.feedback_requests(the_list.load(MORTY.id, item.id)).values()
        self.assertEqual((notice.state, notice.form_words), ("sent", "Wait for the desktop check."))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_reply_shows_mark_read_and_park_without_schedule_fields(self) -> None:
        key = "submission/question/primary"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        members = staff.snapshot()
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=members)
        reply_key = "submission/question/linked"
        reply = replace(exchange, source_key=reply_key, question="Which height?", answer=list_exchange.ExchangeAnswer(
            "Use 800 pixels.", NOW + timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(reply_key) as source:
            self.assertEqual(the_list.file_exchanges(source, (reply,), reply.question, linked=row,
                                                      owner=OWNER.id, members=members), row)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]').click();
 await paint();
 const item=row(1);
 check(!item.hidden && item.dataset.state==='Working','Answered shows the Working item.');
 const form=(await openRow(item)).querySelector('[data-feedback-form]');
 check(form.querySelector('[value="read"]'),'The linked reply has a Mark read button.');
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-choose]').click();
 await paint();
 check(!form.querySelector('[data-later-custom]').hidden,'Park opens the date and time controls.');
 check(!form.querySelector('[data-schedule-template],[data-schedule-words]'),'Park omits the schedule fields.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_reads_linked_replies_under_answered_with_show_closed_off(self) -> None:
        members = staff.snapshot()
        next_number = the_list.NextNumber.AVAILABLE

        def file(exchange: list_exchange.Exchange, linked: investigation.ListDestination | the_list.NextNumber
                 ) -> investigation.ListDestination:
            with the_list.lock_exchange_source(exchange.source_key) as source:
                return the_list.file_exchanges(source, (exchange,), exchange.question, linked=linked,
                                               owner=OWNER.id, members=members)

        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/waiting.md",
            "initial", list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        answer = list_exchange.ExchangeAnswer("Use 800 pixels.", NOW + timedelta(minutes=2),
                                             list_exchange.AnswerRead.NOT_TRACKED)
        closed_prompt = replace(prompt, source_key=f"question/{OWNER.id}/closed.md", answer=answer)
        waiting = file(prompt, next_number)
        closing = file(closed_prompt, next_number)
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which height?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use 600 pixels.", NOW + timedelta(minutes=1), list_exchange.AnswerRead.UNREAD))
        _ = file(replace(reply, source_key="submission/question/reply-while-waiting"), waiting)
        parked = the_list.park(waiting.keeper, f"L{waiting.number}", NOW + timedelta(days=1), source="nate")
        self.assertEqual(len(the_list.unread_answer_ids(parked)), 1)
        _ = file(replace(reply, source_key="submission/question/reply-before-close"), closing)
        closed = the_list.close(closing.keeper, f"L{closing.number}", "The width works.", source=OWNER.name,
                                assigned_to=the_list.ListCloseCaller(OWNER, False))
        self.assertEqual(len(the_list.unread_answer_ids(closed)), 1)
        _ = file(replace(reply, source_key="submission/question/reply-after-close"), closing)

        with (patch.object(settings_page, 'studio_shows_closed', return_value=False),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('[data-filter-row="show"] [data-filter-value="answered"]').click();
 await paint();
 const item=row(1);
 check(!item.hidden && item.dataset.state==='New','Answered shows the waiting item with its New state.');
 const detail=await openRow(item);
 check(detail.querySelector('[value="read"]'),'The Waiting item has Mark read.');
""")
            _ = file(replace(prompt, answer=answer), waiting)
            updated = the_list.load(waiting.keeper, f"L{waiting.number}")
            self.assertIs(updated.state, the_list.ItemState.WORKING)
            self.assertEqual(len(the_list.unread_answer_ids(updated)), 1)
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const chip=name=>document.querySelector('#filter-show-'+name);
 check(chip('answered').dataset.filterCount==='2' && !chip('closed'),
  'Answered counts both items with Show Closed off.');
 chip('answered').click();await paint();
 for(const [number,state] of [[1,'Working'],[2,'Closed']]){
  const item=row(number);
  check(!item.hidden && item.dataset.state===state,'Answered shows the '+state+' item.');
  check(item.dataset.unreadAnswer==='true','The '+state+' item has an unread reply.');
  item.querySelector('.list-toggle').click();
  const read=()=>recordDetails(item).querySelector('[value="read"]');
  await until(read);
  read().click();
  await until(()=>item.dataset.unreadAnswer==='false');
  check(item.hidden || !item.isConnected,'Mark read removes the item from Answered.');
  check(item.dataset.state===state,'Mark read keeps the '+state+' state.');
 }
 check(chip('answered').dataset.filterCount==='0','Answered counts no items after Mark read.');
""")
        for destination in (waiting, closing):
            item = the_list.load(destination.keeper, f"L{destination.number}")
            self.assertFalse(the_list.unread_answer_ids(item))

    def test_studio_news_counts_a_closed_question_with_an_unread_linked_reply(self) -> None:
        members = staff.snapshot()
        key = f"question/{OWNER.id}/closed.md"
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use 800 pixels.", NOW, list_exchange.AnswerRead.NOT_TRACKED))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (prompt,), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=members)
        identity = f"L{row.number}"
        _ = the_list.close(row.keeper, identity, "The width works.", source=OWNER.name,
                           assigned_to=the_list.ListCloseCaller(OWNER, False))
        request = console.NewsRequest(self.root)
        self.assertFalse(list_page.waiting_updates(request))

        key = "submission/question/closed-item-reply"
        replied_at = NOW + timedelta(minutes=1)
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which height?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use 600 pixels.", replied_at, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (reply,), reply.question, linked=row, owner=OWNER.id, members=members)
        closed = the_list.load(row.keeper, identity)
        self.assertIs(closed.state, the_list.ItemState.CLOSED)
        self.assertEqual(list_page.waiting_updates(request),
                         {f"{list_page.ListRecord(row.keeper, closed).key}/{replied_at.isoformat()}"})
        for show_closed in (False, True):
            with (self.subTest(show_closed=show_closed),
                  patch.object(settings_page, "studio_shows_closed", return_value=show_closed)):
                page = without_scripts(self.render_card_fixture(self.root / "reviews", include_counts=False).decode())
                chips = page.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
                self.assertRegex(chips, r'data-filter-value="all"[^>]*data-filter-count="1"')
                self.assertRegex(chips, r'data-filter-value="answered"[^>]*data-filter-count="1"')
                self.assertEqual('data-filter-value="closed"' in chips, show_closed)
                summary = re.search(r'<tbody data-list-item[^>]+data-number="1"[^>]*>', page)
                assert summary is not None
                self.assertNotIn(" hidden", summary[0])
                self.assertIn('data-reply-chip="answered"', summary[0])
                self.assertEqual(list_page.saved_action_state(row.keeper, identity)['reply_chip'], 'answered')
        _ = the_list.mark_read(row.keeper, identity, source=the_list.PAGE_SOURCE)
        self.assertFalse(list_page.waiting_updates(request))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_evidence_opens_only_reviews_linked_to_the_item(self) -> None:
        review = investigation.file(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        key = review_items.investigation_record_key(review)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(waiting_why.main(['--root', str(self.root / 'reviews'), 'set', '--item', key,
                                               '--text', 'The owner must check the log.']), 0)
        self.assertEqual(output.getvalue(), '')
        with self.studio_review_server() as origin:
            linked = review_page.PAGE_PATH + "?show=all#show=open&" + urlencode({"jump": key})
            wrapped = "/console/" + console.place_query("review", linked)
            unrelated = review_page.PAGE_PATH + "?" + urlencode({"item": "unrelated/I1"})
            foreign = "https://example.invalid" + linked
            item = self.add("Check the evidence", number=1, evidence="\n".join(
                (origin + linked, origin + wrapped, origin + unrelated, foreign)))
            _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
            path = the_list.folder(MORTY.id) / f"{item.id}.md"
            _ = path.write_text(path.read_text().replace("## Log\n\n",
                f"## Log\n\n- 2020-01-01 12:00:00+00:00 {origin + linked} — morty\n", 1))

            source = self.add("Open the item with evidence", number=2)
            _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 check(detail.querySelector('[data-list-review-links] .review-waiting-why')?.textContent===
  'Waiting reason: The owner must check the log.','Studio labels the saved Waiting reason.');
 const evidence=[...detail.querySelectorAll('.item-links a')];
 check(evidence.length===4,'The item shows four Evidence links.');
 const note=evidence[0].closest('li');
 check(note.querySelector('.item-link-field').textContent==='Note',
  'The older Note supplies the link shared with Evidence.');
 const saved=note.querySelector('.item-link-address').textContent;
 const reviewPlace=link=>{
  const address=new URL(link.href);
  if(address.pathname!=='/console/' || address.searchParams.get('page')!=='studio') return null;
  const place=address.searchParams.get('at.studio');
  return place && new URL(place,address);
 };
 const log=[...detail.querySelectorAll('.list-log a.item-url')].filter(link=>link.textContent===saved);
 check(log.length===2 && log.every(link=>link.href===evidence[0].href &&
  reviewPlace(link)?.pathname==='/console/studio/card' && link.target==='_blank'),
  'The Note and Evidence links in the Log open the Studio card in a new tab.');
 for(const [index,link] of evidence.slice(0,2).entries()){
  const address=reviewPlace(link);
  check(address?.pathname==='/console/studio/card' && address.searchParams.get('body')===KEY,
   'Evidence row '+index+' has a Studio href for a new tab.');
  const card=await open(link);
  check(card.querySelector('.review-box')?.dataset.key===KEY,'Evidence opens the linked review card.');
  check(dialog.querySelector('h2').textContent==='Item 1 · Check the evidence','The window names the source item.');
  close();
  check(document.activeElement===link,'Close returns focus to the Evidence link.');
 }
 for(const link of evidence.slice(2)){
  window.addEventListener('click',event=>{
   check(!event.defaultPrevented && !dialog.open && link.target==='_blank','The unrelated URL stays direct.');
   event.preventDefault();
  },{once:true});
  link.click();
 }
 const source=await openRow(row(2));
 const studioLink=source.querySelector('[data-list-linked-card]');
 studioLink.focus();studioLink.click();
 const detailInDialog=await readyDetail(dialog.querySelector('[data-list-item]'));
 const reviewLink=detailInDialog.querySelector('.item-links a');
 const card=await open(reviewLink);
 check(card.querySelector('.review-box')?.dataset.key===KEY,'The item dialog opens its linked Review card.');
 close();
 check(!dialog.open && document.activeElement===studioLink,'Close returns focus to the original Studio link.');
""".replace("KEY", json.dumps(key)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_review_close_restores_the_source_row_after_refresh(self) -> None:
        review = investigation.file(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        key = review_items.investigation_record_key(review)
        for number in range(1, 19):
            item = self.add(f"Item {number}", number=number)
            if number == 10:
                _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#" + urlencode({"sort": "#", "dir": "desc"}))
            self.studio_review_check(r"""
 const item=row(10),summary=item.querySelector('.list-row');
 await until(()=>summary.querySelector('a[data-list-review-card]'));
 // The row starts below the frozen top, so Close keeps it in place without a reveal scroll.
 scrollBy({top:summary.getBoundingClientRect().top-document.querySelector('.page-top').getBoundingClientRect().bottom-40,behavior:'instant'});
 const card=await open(summary.querySelector('a[data-list-review-card]'));
 check(!!card.querySelector('.review-box'),'The linked card is open.');
 window.reviewClosePosition={top:summary.getBoundingClientRect().top,scroll:scrollY};
""")
            for number in range(19, 27):
                _ = self.add(f"New item {number}", number=number)
            self.studio_review_check(r"""
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>row(26) && row(10).querySelector('a[data-list-review-card]'));
 await paint();
 check(dialog.open,'The refresh keeps the review window open.');
 const item=row(10),summary=item.querySelector('.list-row'),link=summary.querySelector('a[data-list-review-card]');
 const {top,scroll}=window.reviewClosePosition;
 check(row(26).getBoundingClientRect().top<summary.getBoundingClientRect().top,'The new rows are above the item.');
 close();
 await paint();
 const bounds=link.getBoundingClientRect();
 check(!dialog.open && recordIsOpen(item) && document.activeElement===link,'Close focuses the source link.');
 check(Math.abs(summary.getBoundingClientRect().top-top)<2 && scrollY>scroll,
  'Close restores the row position in the updated table.');
 check(bounds.top>=0 && bounds.bottom<=innerHeight,'The source link is visible.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_refresh_reads_the_current_linked_review(self) -> None:
        review = investigation.file(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        item = self.add("Open the linked Review", number=1)
        key = review_items.investigation_record_key(review)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        with patch.object(answer_sources, "file_saved_investigation"):
            _ = investigation.answer(review.owner, review.id, "The timeout was too short.")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const link=()=>row(1)?.querySelector('[data-list-review-summary] a[data-list-review-card]');
 await until(link);
 const doc=await open(link());
 check(!!doc.querySelector('[data-review-form] button[value="read"]'),'The linked answer starts unread.');
""")
            _ = investigation.mark_read(review.owner, review.id)
            self.studio_review_check(r"""
 const doc=dialog.querySelector('iframe').contentDocument;
 const unread=()=>doc.querySelector('[data-review-form] button[value="read"]');
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await new Promise((resolve,reject)=>{
  const observer=new MutationObserver(check);
  const timeout=setTimeout(()=>{
   observer.disconnect();reject(new Error('The linked card still offers Mark read.'));
  },5000);
  function check(){
   if(!unread()){clearTimeout(timeout);observer.disconnect();resolve();}
  }
  observer.observe(doc.body,{subtree:true,childList:true,attributes:true});check();
 });
 check(dialog.open,'The linked card stays open after its update.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_review_mark_read_updates_the_item_behind_the_window(self) -> None:
        review = investigation.file(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        key = review_items.investigation_record_key(review)
        item = self.add("Read the linked answer", number=1)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        with patch("scripts.review_links.answer_sources.file_saved_investigation"):
            _ = investigation.answer(review.owner, review.id, "The timeout was too short.")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const summary=()=>row(1).querySelector('.list-row [data-list-review-summary]');
 await until(()=>summary()?.querySelector('a'));
 check(summary().textContent==='1 review for you','The linked answer starts unread.');
 const card=await open(summary().querySelector('a'));
 const button=card.querySelector('[data-review-form] button[value="read"]');
 button.form.requestSubmit(button);
 await until(()=>!dialog.open && summary()?.textContent.includes('Reviews done'));
 check(recordIsOpen(row(1)),'The item stays open after Mark read.');
 check(summary().textContent==='Reviews done — decide: close, keep or park','The item shows the completed review.');
""")
        self.assertIs(investigation.load(review.owner, review.id).state, investigation.InvestigationState.READ)

    def test_staff_owner_and_producer_names_have_role_colors_but_nate_stays_plain(self) -> None:
        _ = self.add("Staff names")
        _ = self.add("User name", owner=the_list.UnassignedOwner.NATE)
        body = self.render_card_fixture(self.root / "reviews").decode()
        self.assertRegex(body, r'data-color-text="role.showrunner"[^>]*>sdlc</span>')
        self.assertRegex(body, r'data-color-text="role.producer"[^>]*>morty</span>')
        self.assertIn('<td data-label="Owner"><span class="list-owner-name"><span>nate</span></span></td>', body)

    def test_list_item_title_omits_the_stored_unit(self) -> None:
        item = self.add("Legacy unit")
        _ = the_list.update(MORTY.id, item.id, {"unit": "old-unit"}, source="test")
        path = the_list.folder(MORTY.id) / f"{item.id}.md"
        stored = path.read_text().replace('unit: "old-unit"\n', f'unit: "{OWNER.id}"\n', 1)
        _ = path.write_text(stored)
        self.assertEqual(the_list.load(MORTY.id, item.id).unit, OWNER.id)
        body = self.render_card_fixture(self.root / "reviews").decode()
        title_cell = body.split('<td data-label="Item">', 1)[1].split('</td>', 1)[0]
        self.assertIn('<strong>Legacy unit</strong><div data-tag-editor>', title_cell)
        self.assertEqual(path.read_text(), stored)

        names = staff_names.StaffNames(staff.StaffSnapshot((), retired_producers=(DWIGHT,)))
        self.assertEqual(list_page.field_html("unit", DWIGHT.id, NOW, names), DWIGHT.name)
        self.assertEqual(list_page.field_html("unit", "old-unit", NOW, names), "old-unit")

    def test_added_log_shows_staff_colors_local_eta_and_field_labels(self) -> None:
        item = self.add("Log labels")
        _ = the_list.update(MORTY.id, item.id, {"unit": "fixture-unit"}, source="morty")
        body = self.render_card_fixture(self.root / "reviews").decode()
        log = body.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
        self.assertRegex(log, r'Owner</dt><dd><span[^>]*data-color-text="role.showrunner"[^>]*>sdlc</span>')
        self.assertRegex(log, r'<dt><span[^>]*data-color-text="role.producer" style="color:#90fe42">Producer</span></dt>'
                         + r'<dd><span[^>]*data-color-text="role.producer"[^>]*>morty</span>')
        self.assertRegex(log, r'<dt><span[^>]*data-color-text="role.unit-director" style="color:#ffaf02">Unit</span></dt>')
        self.assertIn("ETA</dt><dd>14:00 EST – 15:00 EST</dd>", log)
        self.assertIn("State</dt><dd>Working</dd>", log)
        self.assertIn("Next step</dt><dd>", log)
        self.assertIn("Latest status</dt><dd>", log)
        shown = re.sub(r"<[^>]+>", "", log)
        for text in (OWNER.id, MORTY.id, "EtaRange(", "next_step", "latest_status"):
            self.assertNotIn(text, shown)

    def test_item_text_links_http_urls_and_escapes_other_text(self) -> None:
        source = 'See <proof> (https://console.test/path?x=1&y=2), http://console.test/end.:<next>"'
        first = ('<a class="item-url" href="https://console.test/path?x=1&amp;y=2" target="_blank" '
                 'rel="noopener">https://console.test/path?x=1&amp;y=2</a>')
        second = ('<a class="item-url" href="http://console.test/end" target="_blank" '
                  'rel="noopener">http://console.test/end</a>')
        self.assertEqual(list_page.item_text_html(source), f'See &lt;proof&gt; ({first}), {second}.:&lt;next&gt;&quot;')
        self.assertEqual(list_page.item_text_html('http://console.test/end>"'), second + '&gt;&quot;')
        self.assertEqual(list_page.item_text_html('http://console.test/end"caption'), second + '&quot;caption')
        self.assertEqual(list_page.item_text_html('javascript:alert(1) ftp://console.test/path'),
                         'javascript:alert(1) ftp://console.test/path')
        self.assertEqual(list_page.item_text_html('javascript:http://console.test/end', paragraphs=True),
                         f'<p>javascript:{second}</p>')
        self.assertEqual(list_page.item_text_html('See **proof** http://console.test/end.', paragraphs=True),
                         f'<p>See <strong>proof</strong> {second}.</p>')

    def test_item_text_splits_adjacent_urls_and_keeps_bold(self) -> None:
        first, second = "https://one.test/a,b", "https://two.test/b"
        markup = list_page.item_text_html(f"{first},{second}")
        anchors = ElementTree.fromstring(f"<p>{markup}</p>").findall("a")
        self.assertEqual([anchor.get("href") for anchor in anchors], [first, second])
        self.assertEqual(anchors[0].tail, ",")
        markup = list_page.item_text_html(f"{first},ftp://two.test/b")
        anchors = ElementTree.fromstring(f"<p>{markup}</p>").findall("a")
        self.assertEqual([anchor.get("href") for anchor in anchors], [first])
        self.assertEqual(anchors[0].tail, ",ftp://two.test/b")
        markup = list_page.item_text_html(f"**{second}**", paragraphs=True)
        bold = ElementTree.fromstring(markup).findall("strong/a")
        self.assertEqual([(anchor.get("href"), anchor.text) for anchor in bold], [(second, second)])

    def test_item_text_uses_the_url_end_rule(self) -> None:
        example = "https://example.test/a"
        wildcard = "https://example.test/build/*/linux"
        apostrophe = "https://example.test/it's/x"
        first, second = "https://one.test/a", "https://two.test/b"
        short_first, short_second = "https://a.test/x", "https://b.test/y"
        cases = (
            (f"See '{first}','{second}'.", (first, second)),
            (f"**{example}**", (example,)),
            (wildcard, (wildcard,)),
            (apostrophe, (apostrophe,)),
            (f"({example}).", (example,)),
            (f"{short_first},{short_second}", (short_first, short_second)),
            (f"https://a.test/{short_second}", ("https://a.test/", short_second)),
            (f"{short_first}{short_second}", ("https://a.test/",)),
            (f"{short_first},ftp://b.test/y", (short_first,)),
            (f"{short_first},ftp://b.test/https://c.test/z", (short_first, "https://c.test/z")),
            (f"{short_first},Git+ssh-2.0://b.test/y,{short_second}", (short_first, short_second)),
            (f"https://a.test/12ftp://b.test/y", ("https://a.test/12",)),
            (f'"{example}"', (example,)),
            (f"Did you read {example}?", (example,)),
        )
        for source, urls in cases:
            with self.subTest(source=source):
                markup = ElementTree.fromstring(f"<p>{list_page.item_text_html(source)}</p>")
                self.assertEqual("".join(markup.itertext()), source)
                self.assertEqual([(anchor.get("href"), anchor.text) for anchor in markup.findall("a")],
                                 [(url, url) for url in urls])

    def test_item_links_exclude_trailing_punctuation_and_list_one_destination(self) -> None:
        url = "https://example.test/check"
        marks = ("!", "?", ";", "]", "'", ".", ",", ")", ":", "?!;].")
        for mark in marks:
            with self.subTest(mark=mark):
                markup = list_page.item_text_html(f"Read {url}{mark}", paragraphs=True)
                anchor = ElementTree.fromstring(markup).find("a")
                assert anchor is not None
                self.assertEqual((anchor.get("href"), anchor.text, anchor.tail), (url, url, mark))
        ipv6 = "https://[2001:db8::1]"
        anchors = ElementTree.fromstring(list_page.item_text_html(f"Read {ipv6}]!", paragraphs=True)).findall("a")
        self.assertEqual([(anchor.get("href"), anchor.tail) for anchor in anchors], [(ipv6, "]!")])

        status = " ".join([*(f"{url}{mark}" for mark in marks), url])
        item = the_list.add(MORTY.id, "Read the check", owner=OWNER.id, source="nate",
                            changes={"latest_status": status})
        panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, item), "", NOW, staff_names.read(), frozenset())
        section = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        anchors = ElementTree.fromstring(f"<section>{section}</section>").findall("ul/li/a")
        self.assertEqual([anchor.get("href") for anchor in anchors], [url])

    def test_item_links_show_picture_thumbnails_and_omit_removed_pictures(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        root = self.root / "reviews"
        shot = self.root / "picture.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(root)
        single = image_store.register_file(shot, directory, "Overview")
        pair = image_store.register_file(shot, directory, "Details", before=shot)
        removed = image_store.register_file(shot, directory, "Old picture")
        origin = "http://console.test:8765"
        single_link = f"{images.PAGE_PATH}#image={single['id']}"
        pair_link = picture_links.console_link(origin, pair["id"])
        removed_link = f"{origin}{images.PAGE_PATH}#image={removed['id']}"
        ordinary = "https://example.test/layout"
        item = self.add("Check the picture", evidence=f"{single_link} {pair_link} {removed_link} {ordinary}")
        images.delete(root, removed["id"])
        with patch.dict(os.environ, {"REVIEW_LINKS_HOST": "console.test"}):
            detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                                 status=change_page.DeliveryStatus(root),
                                                 review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        links = detail.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        self.assertEqual(links.count('<li data-list-picture='), 2)
        self.assertNotIn(removed_link, links)
        self.assertNotIn('(picture deleted)', links)
        self.assertIn(removed_link, detail)
        self.assertIn(f'href="{single_link}"', links)
        for record, files in ((single, ('image.png',)), (pair, ('before.png', 'after.png'))):
            with self.subTest(files=files):
                row = links.split(f'data-list-picture="{record["id"]}"', 1)[1].split('</li>', 1)[0]
                self.assertEqual(row.count('data-delete-picture'), 1)
                self.assertIn('class="lucide lucide-trash"', row)
                self.assertIn('aria-description="Delete picture"', row)
                self.assertLess(row.index('item-link-field'), row.index('data-delete-picture'))
                self.assertLess(row.index('data-delete-picture'), row.index('item-link-address'))
                self.assertLess(row.index('item-link-address'), row.index('item-picture-thumbnails'))
                self.assertEqual(row.count('data-image-zoom class="change-image"'), len(files))
                self.assertEqual('data-image-zoom-group' in row, len(files) > 1)
                self.assertEqual(re.findall(r'<img src="([^"]+)"', row),
                                 [images.image_path(record, file) for file in files])
        self.assertIn(list_page.item_url_html(ordinary, "example.test/layout", "item-link-label")
                      + '<span class="item-link-field">Evidence</span>'
                      + f'<span class="item-link-address">{ordinary}</span></li>', links)

    def test_foreign_picture_links_stay_plain_and_cannot_authorize_delete(self) -> None:
        root = self.root / "reviews"
        relative, = self.register_picture_links("Local picture")
        picture = relative.rsplit("=", 1)[1]
        for address in (f"http://foreign.test:8765{relative}", f"http://console.test:9999{relative}"):
            with self.subTest(address=address), patch.dict(os.environ, {"REVIEW_LINKS_HOST": "console.test"}):
                entry = list_page.ListRecord(MORTY.id, self.add("Check the link", evidence=address))
                detail = list_page.render_item_detail(root, entry, status=change_page.DeliveryStatus(root),
                                                     review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
                links = detail.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
                self.assertIn(f'href="{address}"', links)
                self.assertNotIn('data-list-picture', links)
                with self.assertRaisesRegex(question_record.AnswerRefused, "no longer in this item's Links box"):
                    list_page.delete_list_picture(root, entry, picture)
                self.assertFalse(image_store.is_removed(images.images_root(root) / picture))

    def test_picture_delete_uses_the_same_log_selection_as_the_links_box(self) -> None:
        root = self.root / "reviews"
        hidden, visible = self.register_picture_links("Hidden in the log", "Shown in Links")
        item = the_list.add(MORTY.id, "Check the log", owner=OWNER.id, source="nate",
                            changes={"description": hidden, "evidence": visible})
        hidden_event = the_list.ItemChange(NOW, the_list.FieldChange("Updated", {"description": hidden}), "nate")
        question = the_list.NativeQuestionItem(the_list.QuestionItemKind.TO_NATE, "")
        item = replace(item, native_question=question, item_type=the_list.ItemType.QUESTION, log=(hidden_event,))
        self.assertIn(hidden, list_page.asked_words(item))
        entry = list_page.ListRecord(MORTY.id, item)
        detail = list_page.render_item_detail(root, entry, status=change_page.DeliveryStatus(root),
                                             review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        links = detail.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        self.assertNotIn(hidden, links)
        self.assertIn(visible, links)
        with self.assertRaisesRegex(question_record.AnswerRefused, "no longer in this item's Links box"):
            list_page.delete_list_picture(root, entry, hidden.rsplit("=", 1)[1])
        picture = visible.rsplit("=", 1)[1]
        list_page.delete_list_picture(root, entry, picture)
        self.assertTrue(image_store.is_removed(images.images_root(root) / picture))

    def test_links_box_matches_the_console_host_without_case(self) -> None:
        root = self.root / "reviews"
        relative, = self.register_picture_links("One picture")
        picture = relative.rsplit("=", 1)[1]
        url = f"http://CoNsOlE.TeSt:8765{relative}"
        entry = list_page.ListRecord(MORTY.id, self.add("Check the console host", evidence=url))
        with patch.dict(os.environ, {"REVIEW_LINKS_HOST": "console.test"}):
            detail = list_page.render_item_detail(root, entry, status=change_page.DeliveryStatus(root),
                                                 review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
            self.assertIn(f'data-list-picture="{picture}"', detail)
            list_page.delete_list_picture(root, entry, picture)
        self.assertTrue(image_store.is_removed(images.images_root(root) / picture))

    def test_studio_reads_the_console_host_once_for_all_picture_links(self) -> None:
        first, second, third = self.register_picture_links("First picture", "Second picture", "Third picture")
        origin = "http://console.test:8765"
        _ = self.add("Two pictures", evidence=f"{origin}{first} {origin}{second}")
        closed = self.add("A closed item with one picture", evidence=origin + third)
        _ = the_list.close(MORTY.id, closed.id, "Checked.", source="nate")
        with patch.object(review_link, "link_host", return_value="console.test") as console_host:
            _ = list_page.render(self.root / "reviews", include_counts=False)
        console_host.assert_called_once_with()

    def test_unavailable_console_authority_has_its_own_state(self) -> None:
        relative = f"{images.PAGE_PATH}#image=22950000a001"
        url = f"http://console.test:8765{relative}"
        matcher = picture_links.ConsolePictureLinks()
        with patch.object(review_link, "link_host", side_effect=OSError("The console address is unavailable.")):
            self.assertIs(matcher.authority, picture_links.ConsoleAuthorityUnavailable.UNAVAILABLE)
            self.assertIs(matcher.picture_id(url, urlsplit(url)), picture_links.NoPictureLink.ABSENT)
            self.assertEqual(matcher.picture_id(relative, urlsplit(relative)), "22950000a001")

    def test_links_box_keeps_the_first_url_for_one_picture(self) -> None:
        root = self.root / "reviews"
        relative, = self.register_picture_links("One picture")
        picture = relative.rsplit("=", 1)[1]
        first = picture_links.console_link("", picture)
        second = f"http://console.test:8765{relative}"
        entry = list_page.ListRecord(MORTY.id, self.add("Check the picture", evidence=f"{first} {second}"))
        with patch.dict(os.environ, {"REVIEW_LINKS_HOST": "console.test"}):
            detail = list_page.render_item_detail(root, entry, status=change_page.DeliveryStatus(root),
                                                 review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        links = detail.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        self.assertEqual(links.count(f'data-list-picture="{picture}"'), 1)
        self.assertEqual(links.count('data-delete-picture'), 1)
        self.assertIn(f'href="{html.escape(first)}"', links)
        self.assertNotIn(second, links)

    def test_links_include_the_scheduled_next_step(self) -> None:
        urls = ["https://one.test/check", "https://two.test/check"]
        run = the_list.ScheduledRun(NOW + timedelta(days=1), ",".join(urls))
        item = the_list.add(MORTY.id, "Check the schedule", owner=OWNER.id, source="nate",
                            changes={"state": the_list.ItemState.SCHEDULED, "schedule": run})
        names = staff_names.read()
        for record in (item, replace(item, log=())):
            with self.subTest(has_log=bool(record.log)):
                panel = self.render_item_links_panel(
                    list_page.ListRecord(MORTY.id, record), "", NOW, names, frozenset(),
                    schedule=list_page.schedule_display(record))
                self.assertIn('<section class="item-links">', panel)
                section = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
                rows = ElementTree.fromstring(f"<section>{section}</section>").findall("ul/li")
                self.assertEqual([(row[0].get("href"), row[1].text) for row in rows],
                                 [(url, "Next step") for url in urls])

    def test_schedule_log_splits_adjacent_urls(self) -> None:
        urls = ["https://one.test/check", "https://two.test/check"]
        first = the_list.ScheduledRun(NOW + timedelta(days=1), ",".join(urls))
        second_urls = ["https://three.test/check", "https://four.test/check"]
        second = the_list.ScheduledRun(first.start + timedelta(days=1), ",".join(second_urls))
        series = the_list.ScheduledSeries(
            first, repeat_rule.parse("FREQ=DAILY;COUNT=2"), the_list.series_run_limit(),
            exceptions=(the_list.RunException(2, second),))
        item = the_list.add(MORTY.id, "Check the schedule log", owner=OWNER.id, source="nate",
                            changes={"state": the_list.ItemState.SCHEDULED, "schedule": series})
        log = list_page.item_log(list_page.ListRecord(MORTY.id, item), NOW, staff_names.read(), frozenset())
        anchors = ElementTree.fromstring(f"<ol>{log.markup}</ol>").findall(".//a")
        self.assertEqual([(anchor.get("href"), anchor.tail) for anchor in anchors],
                         [(urls[0], ","), (urls[1], None), (second_urls[0], ","), (second_urls[1], None)])

    def test_blocking_condition_links_keep_asterisks_and_apostrophes_inside_paths(self) -> None:
        _ = self.add("Blocking item", number=210)
        wildcard = "https://example.test/build/*/linux"
        apostrophe = "https://example.test/build/o'brien"
        item = the_list.add(MORTY.id, "Inspect the links", owner=OWNER.id, source="nate", changes={
            "blocked_by": (the_list.ItemDependency(210, f"See {wildcard},{apostrophe}'*?!."),),
        })
        panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, item), "", NOW, staff_names.read(), frozenset())
        section = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        parsed = ElementTree.fromstring('<section>' + section.replace(' data-record-jump ', ' data-record-jump="" ')
                                        + '</section>')
        inline = parsed.findall("ul/li/a[@class='item-url']")
        self.assertEqual([(anchor.get("href"), anchor.text, anchor.tail) for anchor in inline], [
            (wildcard, wildcard, ","),
            (apostrophe, apostrophe, "'*?!."),
        ])
        labels = parsed.findall("ul/li/a[@class='item-link-label']")
        self.assertEqual([anchor.get("href") for anchor in labels], [wildcard, apostrophe])

    def test_item_url_labels_follow_generated_console_destinations(self) -> None:
        output = io.StringIO()
        with (patch.object(images, "register", return_value={"id": "sample", "file": "image.png"}),
              patch.object(review_link, "link_host", return_value="console.test"), redirect_stdout(output)):
            self.assertEqual(images.main(["register", "--image", "image.png", "--title", "A fixture image",
                                         "--owner", OWNER.id, "--phase", "itemlinks"]), 0)
        image_link = output.getvalue().splitlines()[1].removeprefix("Image link: ")
        origin = "http://console.test:8765"
        self.assertEqual(urlsplit(image_link).netloc, "console.test:8765")
        relative_image = image_link.removeprefix(origin)
        list_place = studio_page.PAGE_PATH + list_page.item_link(MORTY.id, 210)
        review_place = review_page.PAGE_PATH + "#key=sdlc%2FC1"
        for path, expected in (
            (relative_image, "Mockups page"),
            (images.PAGE_PATH + "#image=sample", "Mockups page"),
            ("/console/" + console.place_query("studio", list_place), "List item 210"),
            (list_place, "List item 210"),
            (list_page.PAGE_PATH + list_page.item_link(MORTY.id, 210), "List item 210"),
            ("/console/" + console.place_query("list", list_page.PAGE_PATH + list_page.item_link(MORTY.id, 210)),
             "List item 210"),
            ("/console/" + console.place_query("review", review_place), "Review item"),
            (review_page.card_url("sdlc/C1"), "Review item"),
        ):
            for prefix in ("", "/tenant/desk"):
                with self.subTest(path=path, prefix=prefix):
                    self.assertEqual(list_page.item_url_label(urlsplit(origin + prefix + path)), expected)

    def test_item_links_lists_oldest_sources_once(self) -> None:
        images = "http://console.test:8765/console/images#image=sample"
        related = "http://console.test:8765/console/list.html#item=keeper%2FL210"
        review = "http://console.test:8765/console/review.html#key=owner%2FC1"
        external = "https://example.test/check?x=1&y=2"
        item = the_list.add(MORTY.id, "Review the links", owner=OWNER.id,
                            source="nate", changes={"latest_status": f"See {images}."})
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=2)):
            item = the_list.update(MORTY.id, item.id,
                                   {"evidence": f"{related}\n{images}"}, source="morty")
        note = the_list.ItemChange(NOW + timedelta(hours=3), f"Also read {external}.", "morty")
        answer = question_record.Answer(f"Check {review}.", (NOW + timedelta(hours=1)).isoformat())
        question = question_record.Question("Q1", NOW.isoformat(), "Where is the review?", answer=answer)
        item = replace(item, log=(*item.log, note), questions=(question,))
        names = staff_names.read()
        entry = list_page.ListRecord(MORTY.id, item)
        panel = self.render_item_links_panel(entry, '<form></form>', NOW.astimezone(user_zone()), names, frozenset({"Q1"}))
        links = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        rows = ElementTree.fromstring(f"<section>{links}</section>").findall("ul/li")
        self.assertEqual([(row[0].text, row[1].text, row[2].text) for row in rows], [
            ("Mockups page", "Latest status", images),
            ("Review item", "Answer", review),
            ("List item 210", "Evidence", related),
            ("example.test/check", "Note", external),
        ])
        self.assertEqual([row[0].get("href") for row in rows], [images, review, related, external])
        self.assertLess(panel.index('class="list-item-fields"'), panel.index('class="item-links"'))
        self.assertLess(panel.index('class="item-links"'), panel.index('<form>'))
        self.assertIn(f'<a class="item-url" href="{html.escape(external)}"', panel)
        questions = list_page.panel_questions(entry, NOW, frozenset({"Q1"}), names)
        self.assertIn(f'<a class="item-url" href="{review}" target="_blank" rel="noopener">', questions)
        empty = the_list.add(MORTY.id, "No addresses", owner=OWNER.id, source="nate", changes={})
        empty_panel = self.render_item_links_panel(
            list_page.ListRecord(MORTY.id, empty), "", NOW, names, frozenset())
        self.assertNotIn('<h3>Links</h3>', empty_panel)

    def test_later_blocking_condition_keeps_the_oldest_url_source_and_order(self) -> None:
        _ = self.add("Blocking item", number=210)
        shared = "https://console.test/console/images#image=sample"
        next_step = "https://example.test/next"
        condition = "https://example.test/condition"
        item = the_list.add(MORTY.id, "Inspect the links", owner=OWNER.id, source="nate",
                            changes={"latest_status": f"See {shared}."})
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=1)):
            item = the_list.update(MORTY.id, item.id, {"next_step": f"Read {next_step}."}, source="morty")
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=2)):
            item = the_list.update(MORTY.id, item.id, {
                "blocked_by": (the_list.ItemDependency(210, f"Check {shared} and {condition}."),),
            }, source="morty")
        panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, item), "", NOW, staff_names.read(), frozenset())
        section = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        parsed = ElementTree.fromstring(f"<section>{section.replace(' data-record-jump ', ' data-record-jump="" ')}</section>")
        anchors = parsed.findall("ul/li/a[@class='item-link-label']")
        self.assertEqual([(anchor.get("href"), anchor.text) for anchor in anchors], [
            (shared, "Mockups page"),
            (next_step, "example.test/next"),
            (condition, "example.test/condition"),
        ])
        self.assertEqual([field.text for field in parsed.findall("ul/li/span[@class='item-link-field']")],
                         ["Latest status", "Next step", "Blocked by"])

    def test_closed_question_keeps_its_original_link_source_and_order(self) -> None:
        shared = "https://example.test/check"
        question_url = "https://example.test/question"
        status_url = "https://example.test/status"
        item = the_list.add(MORTY.id, "Inspect the links", owner=OWNER.id, source="nate", changes={})
        asked_at = NOW + timedelta(hours=1)
        question_clock = Mock(wraps=datetime)
        question_clock.configure_mock(**{"now.return_value": asked_at})
        with patch.object(page_question, "datetime", question_clock):
            fields = self.fields(item, "question", words=f"Did you read {shared} and {question_url}?")
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=2)):
            _ = the_list.update(MORTY.id, item.id, {"latest_status": f"Read {shared} and {status_url}."},
                                source="morty")
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=3)):
            _ = the_list.close(MORTY.id, item.id, "The check is complete.", source="nate")
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=4)):
            item = the_list.reopen(MORTY.id, item.id, source="nate")
        self.assertEqual(item.questions, ())
        panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, item), "", NOW, staff_names.read(), frozenset())
        section = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        rows = ElementTree.fromstring(f"<section>{section}</section>").findall("ul/li")
        self.assertEqual([(row[0].get("href"), row[1].text) for row in rows], [
            (shared, "Question"),
            (question_url, "Question"),
            (status_url, "Latest status"),
        ])

    def test_collapsed_list_row_keeps_item_urls_plain(self) -> None:
        url = "https://console.test/check"
        _ = the_list.add(MORTY.id, f"See {url}", owner=OWNER.id, source="nate", changes={
            "next_step": f"Read **this** {url}.",
            "next_check": the_list.CheckCondition(url),
            "eta": the_list.EtaDescription(url),
        })
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = body.split('<tr class="list-row">', 1)[1].split("</tr>", 1)[0]
        self.assertIn(f"<strong>See {url}</strong>", row)
        self.assertIn(f"<p>Read <strong>this</strong> {url}.</p>", row)
        self.assertNotIn("<a ", row)
        detail = body.split('<div class="list-panel list-panel-column">', 1)[1].split('<script', 1)[0]
        self.assertIn(f'href="{url}" target="_blank" rel="noopener"', detail)

    def test_linked_items_lists_a_closed_relation_once_and_keeps_blockers_and_urls(self) -> None:
        related = self.add("Related item", number=210)
        _ = self.add("Blocking item", number=211)
        url = "https://console.test/check"
        item = the_list.add(MORTY.id, "Inspect the links", owner=OWNER.id, source="nate", changes={
            "latest_status": f"See {url}.", "related_to": (210,),
            "blocked_by": (the_list.ItemDependency(211, "The check passes."),),
        })
        _ = the_list.close(MORTY.id, related.id, "The check is complete.", source="morty")
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = body.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split("</tbody>", 1)[0]
        self.assertEqual(row.count("<h3>Links</h3>"), 1)
        self.assertEqual(sequence_numbers(sequence_section(row)), [[210, item.number]])
        link = html.escape(list_page.item_link(MORTY.id, related.number), quote=True)
        self.assertEqual(row.count(f'href="{link}&amp;reveal=1"'), 1)
        # The log names the relation by its item number, as a link to the item.
        self.assertEqual(row.count(f'href="{link}"'), 1)
        self.assertIn(f'<dt>Related to</dt><dd><a data-list-linked-card aria-haspopup="dialog" href="{link}">#210</a></dd>', row)
        section = row.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        parsed = ElementTree.fromstring(f"<section>{section.replace(' data-record-jump ', ' data-record-jump="" ')}</section>")
        anchors = parsed.findall("ul/li/a")
        self.assertEqual([(anchor.text, anchor.get("href"), anchor.get("target")) for anchor in anchors], [
            ("#211", list_page.item_link(MORTY.id, 211), None),
            ("console.test/check", url, "_blank"),
        ])
        self.assertIn("data-record-jump", anchors[0].attrib)
        self.assertEqual(anchors[-1].get("rel"), "noopener")

    def test_blocking_condition_links_the_url_once_in_the_links_section(self) -> None:
        _ = self.add("First blocking item", number=210)
        _ = self.add("Second blocking item", number=211)
        url = "https://example.test/check"
        item = the_list.add(MORTY.id, "Inspect the check", owner=OWNER.id, source="nate", changes={
            "latest_status": f"Read {url}.",
            "blocked_by": (the_list.ItemDependency(210, f"Check <proof> at {url}!"),
                           the_list.ItemDependency(211, f"Confirm {url}.")),
        })
        panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, item), "", NOW, staff_names.read(), frozenset())
        section = panel.split('<section class="item-links">', 1)[1].split("</section>", 1)[0]
        parsed = ElementTree.fromstring(f"<section>{section.replace(' data-record-jump ', ' data-record-jump=\"\" ')}</section>")
        rows = parsed.findall("ul/li")
        self.assertEqual([row[0].text for row in rows], ["#210", "#211", "example.test/check"])
        self.assertEqual(rows[0][0].tail, " — Check <proof> at ")
        self.assertEqual(rows[1][0].tail, " — Confirm ")
        links = parsed.findall("ul/li/a[@class='item-url']")
        self.assertEqual([anchor.get("href") for anchor in links], [url, url])
        self.assertEqual([(anchor.text, anchor.get("target"), anchor.get("rel"), anchor.tail) for anchor in links],
                         [(url, "_blank", "noopener", "!"), (url, "_blank", "noopener", ".")])
        self.assertIs(links[0], rows[0][1])
        self.assertIs(links[1], rows[1][1])
        self.assertEqual([anchor.get("href") for anchor in parsed.findall("ul/li/a[@class='item-link-label']")], [url])

    def test_links_scan_skips_url_free_history_and_keeps_current_evidence(self) -> None:
        item = the_list.add(MORTY.id, "History without URLs", owner=OWNER.id, source="nate", changes={})
        history = tuple(the_list.ItemChange(NOW, f"Note {index}.", "morty") for index in range(32))
        item = replace(item, log=(*item.log, *history))
        names = staff_names.read()
        with patch.object(list_page, "item_url_matches", wraps=list_page.item_url_matches) as matches:
            panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, item), "", NOW, names, frozenset())
        matches.assert_not_called()
        self.assertNotIn('<h3>Links</h3>', panel)
        url = "https://console.test/current"
        legacy = replace(item, evidence=f"See {url}.")
        panel = self.render_item_links_panel(list_page.ListRecord(MORTY.id, legacy), "", NOW, names, frozenset())
        self.assertIn(f'href="{url}" target="_blank" rel="noopener">console.test/current</a>', panel)

    def test_browser_latest_status_links_open_a_new_tab_and_wrap(self) -> None:
        url = "https://console.test:8765/check/" + "proof" * 90
        _ = the_list.add(MORTY.id, "Check the result", owner=OWNER.id, source="nate",
                         changes={"latest_status": f"See {url}."})
        self.browser_action_sequence(r"""
 const panel=recordDetails(row).querySelector('.list-panel');
 const link=panel.querySelector('.list-field-latest_status a');
 const section=panel.querySelector('.item-links');
 check(link?.target==='_blank' && link.relList.contains('noopener'),'Latest status opens a new tab.');
 check(link?.href==='https://console.test:8765/check/'+'proof'.repeat(90),'The link keeps the whole URL.');
 check(link?.getClientRects().length>1,'The inline link wraps at phone width.');
 check(section.clientWidth===section.scrollWidth,'The Links section fits at phone width.');
""", add_item=False, reduced_motion=True, window_size=(390, 1000))

    def test_studio_producer_tabs_and_both_tables_label_the_producer(self) -> None:
        _ = self.add("Producer labels")
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        label = '<span class="staff-name" data-color-text="role.producer" style="color:#90fe42">Producer</span>'
        self.assertIn('aria-label="Producer" data-filter-row="producer"><span aria-hidden="true">Producer</span>', body)
        self.assertIn('<th scope="col" aria-sort="none" data-list-producer>'
                      + '<button type="button" id="list-sort-2" data-sort="2">Producer', body)
        self.assertIn('th[data-list-producer] button{color:var(--producer-label-color,inherit)}', body)
        self.assertIn(f'<th scope="col">{label}</th>', body.split('<section data-linked-item', 1)[1])
        self.assertIn('--producer-label-color:#90fe42', body)
        self.assertIn('td[data-label="Producer"]::before{color:var(--producer-label-color,var(--ink-3))}', body)
        self.assertIn('<td data-label="Producer">', body)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_eta_column_follows_producer_and_sorts_by_eta(self) -> None:
        for number, title, hours in ((1, "Alpha", 2), (2, "Zulu", 1)):
            item = self.add(title, number=number)
            _ = the_list.update(MORTY.id, item.id, {"eta": NOW + timedelta(hours=hours)}, source="morty")
        self.browser_row_expansion(r"""
 const table=document.querySelector('table[aria-label="The List"]');
 const linked=document.querySelector('[data-linked-item] table');
 const expected='#,Owner,Producer,ETA,Item,State,Next step';
 const headers=table=>[...table.querySelectorAll('thead th')].map(header=>header.textContent).join(',');
 check(headers(table)===expected && headers(linked)===expected,'ETA follows Producer in both table headers.');
 check(rows.every(row=>[...row.querySelectorAll('.list-row td')].map(cell=>cell.dataset.label).join(',')===expected),
       'The row cells use the header order.');
 check(table.querySelector('colgroup').children[3].classList.contains('list-eta-column'),'The ETA column keeps its width.');
 const sort=table.querySelector('thead [data-sort="3"]');
 const textCenter=node=>{
  const range=document.createRange();range.selectNodeContents(node);
  const bounds=range.getBoundingClientRect();
  return (bounds.left+bounds.right)/2;
 };
 check(Math.abs(textCenter(sort)-textCenter(rows[0].querySelector('.list-eta-text b')))<1,
       'The ETA heading centers over the ETA values.');
 check(getComputedStyle(linked.querySelector('th[data-list-eta]')).textAlign==='center',
       'The linked table also centers its ETA heading.');
 const order=()=>[...table.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).join(',');
 sort.click();
 check(order()==='2,1','The ETA button sorts by time.');
 sort.click();
 check(order()==='1,2','A second click reverses the ETA sort.');
""", window_size=(1440, 900))

    def test_updated_log_shows_full_eta_and_shares_the_next_step_renderer(self) -> None:
        item = self.add("Log an update")
        _ = the_list.update(MORTY.id, item.id, {
            "eta": NOW + timedelta(hours=3), "next_step": "Read the **new** result <first>."}, source="morty")
        body = self.render_card_fixture(self.root / "reviews").decode()
        log = body.split('<ol class="list-log">', 1)[1].split("</li>", 1)[0]
        self.assertIn("Updated", log)
        eta = body.split('<span class="list-eta-text">', 1)[1].split("</span>", 1)[0]
        self.assertEqual(eta, "<b>Nov 16</b> <small>16:00 EST</small>")
        self.assertIn("ETA</dt><dd>16:00 EST</dd>", log)
        next_step = body.split('<td data-label="Next step">', 1)[1].split("</td>", 1)[0]
        self.assertIn("Read the <strong>new</strong> result &lt;first&gt;.", next_step)
        self.assertIn(f"Next step</dt><dd>{next_step}</dd>", log)

    def test_updated_log_omits_values_that_match_the_previous_update(self) -> None:
        item = self.add("Show changed fields")
        initial_step = item.next_step
        _ = the_list.update(MORTY.id, item.id, {"next_step": "Read the new result."}, source="morty")
        _ = the_list.update(MORTY.id, item.id, {"next_step": "Read the new result.",
                                                "latest_status": "The result is ready."}, source="morty")
        _ = the_list.update(MORTY.id, item.id, {"next_step": initial_step, "latest_status": "The result is ready."},
                            source="morty")
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        log = body.split('<ol class="list-log">', 1)[1]
        first, second, third = (log.split(f'<li data-log-index="{index}">', 1)[1].split('</li>', 1)[0]
                                for index in (1, 2, 3))
        self.assertIn('<dt>Next step</dt>', first)
        self.assertIn('<dt>Latest status</dt>', second)
        self.assertNotIn('<dt>Next step</dt>', second)
        self.assertIn(f'<dt>Next step</dt><dd><p>{initial_step}</p></dd>', third)
        self.assertNotIn('<dt>Latest status</dt>', third)
        self.assertIn(f'<time datetime="{NOW.isoformat()}">Nov 16 13:00 EST</time>', second)
        self.assertIn('morty</small>', without_role_colors(second))

    def test_updated_log_keeps_the_time_and_source_when_no_fields_change(self) -> None:
        log = self.legacy_log(
            '- 2026-11-16 18:00:00+00:00 Added; state: "Working" — nate',
            '- 2026-11-16 18:10:00+00:00 Updated state: "Working" — morty')
        update = log.split('<li data-log-index="1">', 1)[1].split('</li>', 1)[0]
        self.assertIn('<time datetime="2026-11-16T18:10:00+00:00">Nov 16 13:10 EST</time>', update)
        self.assertIn('<strong>Updated <small>— morty</small></strong>', without_role_colors(update))
        self.assertNotIn('<dl>', update)

    def test_log_keeps_added_evidence_and_shows_only_new_evidence_in_closed_details(self) -> None:
        item = self.add("Show the Evidence history")
        added = item.evidence
        appended = "\nThe <check> passed."
        replacement = "A different result."
        _ = the_list.update(MORTY.id, item.id, {"evidence": added + appended}, source="morty")
        _ = the_list.update(MORTY.id, item.id, {"evidence": replacement}, source="morty")
        _ = the_list.update(MORTY.id, item.id, {"evidence": replacement, "next_step": "Read the result."}, source="morty")
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        log = body.split('<ol class="list-log">', 1)[1]
        added_html = ('Read <a class="item-url" href="https://example.invalid/proof?x=1&amp;y=2" '
                      'target="_blank" rel="noopener">https://example.invalid/proof?x=1&amp;y=2</a>.')
        for index, expected in enumerate((added_html, "The &lt;check&gt; passed.", replacement)):
            with self.subTest(index=index):
                row = log.split(f'<li data-log-index="{index}">', 1)[1].split('</li>', 1)[0]
                self.assertIn('<dt>Evidence</dt><dd><details class="log-evidence">'
                              + f'<summary id="list-evidence-{MORTY.id}-{item.id}-{index}">Details</summary>'
                              + f'<div>{expected}</div></details></dd>', row)
        unchanged = log.split('<li data-log-index="3">', 1)[1].split('</li>', 1)[0]
        self.assertNotIn('<dt>Evidence</dt>', unchanged)

    def test_log_shows_when_an_update_clears_evidence(self) -> None:
        item = self.add("Clear the Evidence")
        _ = the_list.update(MORTY.id, item.id, {"evidence": ""}, source="morty")
        _ = the_list.update(MORTY.id, item.id, {"evidence": "", "next_step": "Check the log."}, source="morty")
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        log = body.split('<ol class="list-log">', 1)[1]
        cleared = log.split('<li data-log-index="1">', 1)[1].split('</li>', 1)[0]
        unchanged = log.split('<li data-log-index="2">', 1)[1].split('</li>', 1)[0]
        self.assertIn('<dt>Evidence</dt><dd><details class="log-evidence">', cleared)
        self.assertIn('<div>Not recorded</div></details>', cleared)
        self.assertNotIn('<dt>Evidence</dt>', unchanged)

    def test_late_mark_shows_after_the_owner_and_producer_orders(self) -> None:
        """List 2495: nate's approved Late mark shows after the producer order, until the question has an answer."""
        item = self.add("Answer the question")
        question = question_record.Question("Q1", NOW.isoformat(), "Why did the run stop?")
        item = replace(item, questions=(question,))
        late = '<span class="list-state state-blocked" data-question-late>Late</span>'
        self.assertFalse(the_list.question_late(item, MORTY.id))
        self.assertNotIn(late, list_page.item_state_badges(item))
        receipts = the_list.folder(MORTY.id) / ".question-reminders"
        receipts.mkdir()
        _ = (receipts / f"{item.id}-Q1-owner").write_text(NOW.isoformat())
        self.assertFalse(the_list.question_late(item, MORTY.id))
        _ = (receipts / f"{item.id}-Q1-producer").write_text(NOW.isoformat())
        self.assertTrue(the_list.question_late(item, MORTY.id))
        self.assertIn(late, list_page.item_state_badges(item, question_late=True))
        answered = replace(question, answer=question_record.Answer("It ran out of disk.", NOW.isoformat()))
        self.assertFalse(the_list.question_late(replace(item, questions=(answered,)), MORTY.id))

    def test_answer_state_names_the_newest_answer_and_its_time(self) -> None:
        """List 2495 (List 2397): the status names who gave the newest answer."""
        item = self.add("Show the newest answer")
        answered_at = NOW + timedelta(days=2)
        question = question_record.Question("Q1", NOW.isoformat(), "Did it arrive?",
                                            question_record.Answer("It arrived.", answered_at.isoformat()))
        item = replace(item, questions=(question,),
                       log=(*item.log, the_list.ItemChange(answered_at, the_list.QuestionAnswered("Q1"), MORTY.id)))
        self.assertEqual(list_page.answer_state_text(item, staff_names.read(), MORTY.id),
                         "Answered by morty.")
        self.assertEqual(list_page.answer_state_text(replace(item, questions=()), staff_names.read(), MORTY.id), "")

    def test_log_marks_historical_question_events_with_bold_labels_and_the_question_class(self) -> None:
        item = self.add("Show historical questions")
        question = question_record.Question("Q2", NOW.isoformat(), "Which check failed?")
        item = replace(item, log=(*item.log,
            the_list.ItemChange(NOW, the_list.QuestionAnswered("Q1"), "morty"),
            the_list.ItemChange(NOW, the_list.QuestionClosed(question), "nate")))
        log = list_page.item_log(list_page.ListRecord(MORTY.id, item), NOW.astimezone(user_zone()),
                                 staff_names.read(), frozenset()).markup
        self.assertIn('<li class="question" data-log-index="1">', log)
        self.assertIn('<div><strong>Answer from morty</strong>',
                      re.sub(r'<span class="staff-name"[^>]*>(.*?)</span>', r'\1', log))
        self.assertIn('<li class="question" data-log-index="2">', log)
        self.assertIn('<div><strong>Question</strong> closed with the item', log)
        self.assertNotIn('Q1', log)
        self.assertNotIn('Q2', log)

    def test_list_and_review_emit_the_question_color_rule(self) -> None:
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        rule = '.question{--type-color:#b99aff}'
        self.assertIn(rule, review_page.STYLE)
        self.assertIn(rule, body)
        self.assertIn('.list-log>li.question{border-inline-start:3px solid var(--type-color);', body)

    def test_latest_status_shows_the_update_time_in_the_user_zone(self) -> None:
        item = self.add("Status time")
        updated = NOW + timedelta(minutes=20)
        with patch.object(the_list, "now", return_value=updated):
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "The report is ready."}, source="morty")
        expected = "Nov 16 13:20 EST"
        for read_at in (updated, updated + timedelta(days=1)):
            with self.subTest(read_at=read_at), patch.object(time, "time", return_value=read_at.timestamp()):
                body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
                self.assertIn(f'<h3>Latest status · <time datetime="{updated.isoformat()}">{expected}</time></h3>', body)

        read_at = NOW + timedelta(hours=11, minutes=5)
        with (patch.object(the_list, "now", return_value=read_at),
              patch.object(time, "time", return_value=read_at.timestamp())):
            read = the_list.mark_read(MORTY.id, item.id, source="nate")
            self.assertEqual(read.updated, read_at)
            body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
            self.assertIn(f'<h3>Latest status · <time datetime="{updated.isoformat()}">{expected}</time></h3>', body)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_item_shows_its_created_time_in_the_detail_and_tooltip(self) -> None:
        opened = datetime(2026, 11, 16, 2, 12, tzinfo=UTC)
        with patch.object(the_list, "now", return_value=opened):
            item = self.add("Check the creation time", number=1)
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "The report is ready."}, source="morty")

        self.browser_action_sequence(r'''
 const expected='Created Nov 15, 21:12 EST';
 const number=row.querySelector('.list-toggle');
 const line=recordDetails(row).querySelector('.list-status-heading .list-created');
 check(line?.textContent===expected && line.getClientRects().length>0,
  'The open item shows its creation time beside Latest status in the user zone.');
 check(number.getAttribute('aria-description')===expected,'The item number has the same description.');
 number.focus({focusVisible:true});
 check(getComputedStyle(number,'::after').content===JSON.stringify(expected),
  'Keyboard focus shows the creation time in the tooltip.');
''', add_item=False)

    def test_item_shows_its_created_time_without_latest_status(self) -> None:
        item = self.add("Check the creation time without a status")
        item = the_list.update(MORTY.id, item.id, {"latest_status": ""}, source="morty")
        root = self.root / "reviews"
        detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                              status=change_page.DeliveryStatus(root), review_records={}).decode()
        panel = detail.split('<div class="list-panel list-panel-column"><div>', 1)[1]
        self.assertTrue(panel.startswith('<span class="list-created">Created Nov 16, 13:00 EST</span>'))
        self.assertNotIn('class="list-status-heading"', panel)

    def test_report_hides_latest_status_only_when_it_repeats_the_report_words(self) -> None:
        item = self.file_repaired_report("Fix the menu")
        assert isinstance(item.report, the_list.ListReport)
        report_words = item.report.words
        for status, shows_status in ((report_words, False), ("The cause is known.", True), (report_words, False)):
            with self.subTest(status=status):
                _ = the_list.update(MORTY.id, item.id, {"latest_status": status}, source="dwight")
                saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
                left = saved.get("detail_html", "").split('<section class="list-log-panel">', 1)[0]
                self.assertEqual(left.count(f"<p>{report_words}</p>"), 1)
                self.assertEqual('<section class="list-field-latest_status' in left, shows_status)
                if shows_status:
                    self.assertIn(f"<p>{status}</p>", left)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_report_shows_the_screenshot_without_page_details_or_data(self) -> None:
        from scripts.review_links.test_review_submissions import PNG

        words = "The menu hides choices."
        viewport = new_item_dialog.PageViewport(1440, 900, True)
        state = new_item_dialog.BugPageState(
            "http://127.0.0.1/console/list.html", viewport,
            0.25, ("One menu option is missing.",), (), "Show All", True, "The List")
        request = new_item_dialog.NewItemRequest(
            f"r1-{uuid4().hex}-bug-{MORTY.id}", new_item_dialog.SubmissionKind.BUG, MORTY.id,
            words, new_item_dialog.PageDataEvidence("The List", (("A saved menu choice",),)), page_state=state)
        saved = review_submissions.submit(
            request, screenshot=new_item_dialog.PageScreenshot(base64.b64decode(PNG), viewport))
        native = saved.record
        assert isinstance(native, investigation.Investigation)
        report = the_list.ListReport(the_list.ReportKind.BUG, review_items.investigation_record_key(native), words,
                                     saved.key)
        _ = the_list.file_report(MORTY.id, report, native.title, owner=OWNER.id, producer=DWIGHT.id,
                                 unit="", source="nate")
        self.browser_action_sequence(r"""
 const box=recordDetails(row).querySelector('[data-submission-page-state]');
 const detail=recordDetails(row),thumbnail=box.querySelector('figure img');
 const headings=[...detail.querySelectorAll('h3, summary')].map(heading=>heading.textContent);
 check(!headings.includes('Page details') && !headings.includes('Page data') &&
  !detail.textContent.includes('A saved menu choice'),
  'The report hides the saved page details and data.');
 check(box.innerText.includes('Screenshot of The List') && thumbnail.getClientRects().length,
  'The report shows the screenshot.');
 const style=getComputedStyle(box);
 check(style.paddingBlockStart==='12px' && style.paddingInlineStart==='14px' && style.marginBlockStart==='12px',
  'The report card has padding and space above it.');
 thumbnail.click();
 const zoom=document.querySelector('[data-image-zoom-dialog]');
 check(zoom.open && zoom.querySelector('img').src===thumbnail.src,
  'The picture opens the shared zoom with the original attachment.');
""", add_item=False, window_size=(1440, 1000))

    def test_log_shows_the_recorded_clock_time_once(self) -> None:
        log = self.legacy_log('- 2026-11-16 18:20:00+00:00 Updated state: "Working" — morty, 09:00 CST')
        self.assertIn('<time datetime="2026-11-16T18:20:00+00:00">Nov 16 13:20 EST</time>', log)
        self.assertIn("morty</small>", without_role_colors(log))
        self.assertEqual(log.count("13:20 EST"), 1)
        self.assertNotIn("09:00 CST", log)

    def test_question_item_shows_only_item_numbers(self) -> None:
        item = self.add("Ask about the review", item_type=the_list.ItemType.QUESTION)
        _ = self.add("First related item", number=750)
        _ = self.add("Second related item", number=916)
        _ = the_list.link(MORTY.id, item.id, ("question/morty/Q748",), source="morty")
        _ = the_list.update(MORTY.id, item.id, {"related_to": (916, 750)}, source="morty")
        saved = the_list.load(MORTY.id, item.id)
        question = replace(saved, native_question=the_list.NativeQuestionItem(
            the_list.QuestionItemKind.FROM_NATE, "submission/question/item-numbers"))
        self.assertEqual(list_page.linked_review_keys(question), ())
        self.assertEqual(list_page.review_summary(question, {}, NOW), "")
        self.assertEqual(list_page.review_links(question, {}, NOW), "<div data-list-review-links></div>")
        log = list_page.item_log(list_page.ListRecord(MORTY.id, question), NOW, staff_names.read(), frozenset()).markup
        self.assertNotIn("Linked reviews", log)
        self.assertNotIn("morty/Q748", log)
        links = [html.escape(list_page.item_link(MORTY.id, number), quote=True) for number in (916, 750)]
        self.assertIn("Related to</dt><dd>" + ", ".join(
            f'<a data-list-linked-card aria-haspopup="dialog" href="{href}">#{number}</a>'
            for href, number in zip(links, (916, 750), strict=True)) + "</dd>", log)
        ordinary = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW, staff_names.read(), frozenset()).markup
        self.assertIn("Linked reviews: question/morty/Q748", ordinary)
        self.assertEqual(list_page.linked_review_keys(saved), ("question/morty/Q748",))

    def test_question_item_log_shows_no_field_that_repeats_the_question(self) -> None:
        """List 1029: the log of a question item does not repeat the words of the question."""
        words = "Why is the memory chart empty for the active build?"
        item = self.add("Why is the memory chart empty", item_type=the_list.ItemType.QUESTION)
        item = the_list.update(MORTY.id, item.id, {"description": words, "next_step": "Read the chart."}, source="morty")
        question = replace(item, native_question=the_list.NativeQuestionItem(
            the_list.QuestionItemKind.FROM_NATE, "submission/question/repeat"))
        self.assertEqual(list_page.asked_words(question), frozenset((words,)))
        self.assertTrue(list_page.repeats_question("Why is the memory chart…", list_page.asked_words(question)))
        self.assertFalse(list_page.repeats_question("Read the chart.", list_page.asked_words(question)))
        log = list_page.item_log(list_page.ListRecord(MORTY.id, question), NOW, staff_names.read(), frozenset()).markup
        self.assertNotIn("Why is the memory chart", log)
        self.assertIn("Read the chart.", log)
        ordinary = list_page.item_log(list_page.ListRecord(MORTY.id, item), NOW, staff_names.read(), frozenset()).markup
        self.assertIn(words, ordinary)

    def test_open_item_body_shows_no_state_section(self) -> None:
        """List 1030 and 1087: the row shows the state and the ETA; the open item body repeats neither."""
        root = self.root / "reviews"
        marks = frozenset({the_list.ItemMark.PAUSED})
        item = self.add("Show the state once", the_list.ItemState.WORKING, marks=marks)
        entry = list_page.ListRecord(MORTY.id, item)
        status = change_page.DeliveryStatus(root)
        detail = list_page.render_item_detail(root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertNotIn('class="list-field-state"', detail)
        self.assertNotIn('class="list-field-eta"', detail)
        page = list_page.render(root, include_counts=False, status=status, review_records={}).decode()
        row = page.split(f'data-key="{entry.key}"', 1)[1].split('</tr>', 1)[0]
        state = row.split('data-label="State">', 1)[1].split('</td>', 1)[0]
        self.assertEqual(re.findall(r'<span class="list-state [^"]+">([^<]+)</span>', state), ["Paused"])
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.marks), (the_list.ItemState.WORKING, marks))

    def test_legacy_log_text_renders_with_a_new_field_change(self) -> None:
        item = self.add("Keep the original log")
        path = the_list.folder(MORTY.id) / f"{item.id}.md"
        base, _, _ = path.read_text().partition("## Log\n\n")
        _ = path.write_text(base + "## Log\n\n- 2026-11-16 17:30:00+00:00 Recorded <old words> — nate\n"
            + '- {"time": "2026-11-16T17:35:00+00:00", "source": "the List", '
            + '"action": "Unparked", "delivered_change": "sdlc/C1"}\n')
        original = the_list.load(MORTY.id, item.id)
        _ = the_list.update(MORTY.id, item.id, {"eta": NOW + timedelta(hours=3),
            "evidence": 'Source checkins.json item:\n\n{"owner": "sdlc"}\n'}, source="morty")
        _ = the_list.clean_evidence(MORTY.id, source="morty")
        _ = the_list.link(MORTY.id, item.id, ("review<key>",), source="morty")
        _ = the_list.unlink(MORTY.id, item.id, ("review<key>",), source="morty")
        _ = the_list.close(MORTY.id, item.id, "Keep this record.", source="morty")
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        self.assertEqual(the_list.load(MORTY.id, item.id).log[0], original.log[0])
        body = self.render_card_fixture(self.root / "reviews").decode()
        log = body.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
        self.assertIn("Recorded &lt;old words&gt;", log)
        self.assertIn("Unparked because a linked change is ready.", log)
        self.assertIn("ETA</dt><dd>16:00 EST</dd>", log)
        self.assertIn("Linked reviews: review&lt;key&gt;", log)
        self.assertIn("Unlinked reviews: review&lt;key&gt;", log)
        self.assertIn("Reopened <small>", log)
        self.assertIn("Removed the migration copy of checkins.json from Evidence", log)

    def test_old_added_log_uses_the_field_renderer(self) -> None:
        fields = {"title": "Keep the original log", "owner": OWNER.id, "producer": MORTY.id,
                  "state": "Working", "eta": repr(the_list.EtaRange(NOW + timedelta(hours=1), NOW + timedelta(hours=2))),
                  "next_step": 'Read "the result"; then check the page.\nKeep the note.'}
        note = "; ".join(f"{key}: {json.dumps(value)}" for key, value in fields.items())
        log = self.legacy_log("- 2026-11-16 18:00:00+00:00 Added; " + note + " — nate")
        self.assertRegex(log, r'Owner</dt><dd><span[^>]*data-color-text="role.showrunner"[^>]*>sdlc</span>')
        self.assertRegex(log, r'data-color-text="role.producer"[^>]*>Producer</span></dt>'
                         + r'<dd><span[^>]*data-color-text="role.producer"[^>]*>morty</span>')
        self.assertIn("State</dt><dd>Working</dd>", log)
        self.assertIn("ETA</dt><dd>14:00 EST – 15:00 EST</dd>", log)
        self.assertIn("Next step</dt><dd>", log)
        self.assertIn('Read &quot;the result&quot;; then check the page.', log)
        self.assertNotIn("EtaRange", log)

    def test_old_updated_log_reads_descriptions_and_datetimes(self) -> None:
        log = self.legacy_log(
            "- 2026-11-16 18:10:00+00:00 Updated eta: "
            + json.dumps("EtaDescription(text='Pending (check 16:45 EST)')")
            + '; next_step: "Wait for the check." — morty',
            '- 2026-11-16 18:20:00+00:00 Updated eta: "2026-11-16 21:00:00+00:00" — morty',
            '- 2026-11-17 16:54:58.780107+00:00 Updated next_check: "2026-11-17 16:00:00-05:00" — morty, 11:54 EST',
            '- 2026-11-17 03:12:17.088559+00:00 Updated state: "Working" — builds, 22:12 EST')
        self.assertIn("ETA</dt><dd>Pending (check 16:45 EST)</dd>", log)
        self.assertIn("ETA</dt><dd>16:00 EST</dd>", log)
        self.assertIn("Next check</dt><dd>Nov 17 16:00 EST</dd>", log)
        self.assertIn("State</dt><dd>Working</dd>", log)
        self.assertNotIn("EtaDescription", log)

    def test_old_feedback_log_uses_the_feedback_renderer(self) -> None:
        rows = [
            json.dumps({"request": "feedback", "words": "Read the **result** <today>.",
                        "state": state, "alerted_to": alerted_to})
            for state, alerted_to in (("pending", ""), ("sent", ""), ("alerted", "sdlc"))
        ]
        log = self.legacy_log(*(
            "- 2026-11-16 18:10:00+00:00 Feedback to morty: " + row + " — nate via List" for row in rows))
        for label in ("Feedback for morty", "Feedback sent to morty", "Feedback could not reach morty"):
            self.assertIn(label, without_role_colors(log))
        self.assertEqual(log.count("Read the <strong>result</strong> &lt;today&gt;."), 3)
        self.assertNotIn("&quot;request&quot;", log)

    def test_old_park_log_uses_the_local_date_renderer(self) -> None:
        log = self.legacy_log(
            "- 2026-11-16 18:10:00+00:00 Parked until 2026-11-17T05:00:00+00:00 — nate",
            "- 2026-11-16 18:20:00+00:00 Parked until not parked — nate")
        self.assertIn("Parked until</dt><dd>Nov 17 00:00 EST</dd>", log)
        self.assertIn("Parked until</dt><dd>Not parked</dd>", log)
        self.assertNotIn("2026-11-17T05:00:00+00:00", log)

    def test_park_date_matches_the_response_and_table(self) -> None:
        root = self.root / "reviews"
        item = self.add("Park this item")
        _ = the_list.park(MORTY.id, item.id, the_list.time_value("2026-11-18T02:00:00+00:00"), source="nate")
        with self.subTest(view="table"):
            body = self.render_card_fixture(root).decode()
            self.assertIn("Parked until Nov 17 21:00 EST</small>", body)
            self.assertIn("Parked until</dt><dd>Nov 17 21:00 EST</dd>", body)
        with self.subTest(view="response"):
            self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["parked_until"], "Nov 17 21:00 EST")

    def test_old_closed_log_uses_the_closing_words_renderer(self) -> None:
        asker_close = {"time": NOW.isoformat(), "source": "nate", "action": "Closed",
                       "fields": {"closing_words": "The **check** passed.", "closer_name": OWNER.name}}
        for line in ("- 2026-11-16 18:10:00+00:00 Closed: The **check** passed. — nate",
                     "- " + json.dumps(asker_close)):
            with self.subTest(line=line):
                item = self.add("Keep the original log")
                path = the_list.folder(MORTY.id) / f"{item.id}.md"
                body, marker, _ = path.read_text().partition("## Log\n\n")
                _ = path.write_text(body + marker + line + "\n")
                page = self.render_card_fixture(self.root / "reviews").decode()
                row = page.split(f'<tbody data-list-item data-key="{MORTY.id}/{item.id}"', 1)[1].split("</tbody>", 1)[0]
                log = row.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
                self.assertIn("Closing words</dt><dd>", log)
                self.assertIn("The <strong>check</strong> passed.", log)
                self.assertNotIn(OWNER.name, log)

    def test_old_log_keeps_unparseable_notes_as_text(self) -> None:
        log = self.legacy_log(
            "- 2026-11-16 18:00:00+00:00 Added on sdlc's request <old words> — nate",
            '- 2026-11-16 18:10:00+00:00 Updated state: "Working"; next_step: invalid — nate',
            '- 2026-11-16 18:20:00+00:00 Updated state: "Done" — nate',
            '- 2026-11-16 18:30:00+00:00 Updated title: "" — nate',
            r'- 2026-11-16 18:40:00+00:00 Updated unit: "first\nsecond" — nate')
        self.assertIn("Added on sdlc&#x27;s request &lt;old words&gt;", log)
        self.assertIn("Updated title: &quot;&quot;", log)
        self.assertIn(r"Updated unit: &quot;first\nsecond&quot;", log)
        self.assertIn("next_step: invalid", log)
        self.assertEqual(log.count("<dl>"), 1)
        self.assertIn("State</dt><dd>Closed</dd>", log)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_log_scrolls_in_its_own_area(self) -> None:
        _ = self.long_log_item()
        self.set_log_max_height(9)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        self.assertRegex(markup, r'\bstyle="(?:[^"]*;)?--list-log-max-height:9rem[;"]')
        probe = r'''<script>
document.querySelector('.list-toggle').click();
const panel=document.querySelector('.list-panel'),toggle=panel.querySelector('[data-log-toggle]');
toggle.click();
const log=panel.querySelector('.list-log-fold .list-log-scroll');
const logStyle=getComputedStyle(log),box=log.getBoundingClientRect(),bounds=panel.getBoundingClientRect();
const rem=parseFloat(getComputedStyle(document.documentElement).fontSize);
const failures=[];
if(logStyle.overflowY!=='auto' || log.scrollHeight<=log.clientHeight)
 failures.push('The log scrolls in its own area.');
const sample=document.createElement('span');sample.style.color='var(--ink-3)';log.append(sample);
const ink=getComputedStyle(sample).color;sample.remove();
if(logStyle.scrollbarColor!==ink+' rgba(0, 0, 0, 0)')
 failures.push('The log uses the theme for the thumb and shows the panel color through the track.');
// Item 1084: the open log is under its button, inside the one column of the item.
if(!(box.top>toggle.getBoundingClientRect().bottom && box.left>=bounds.left && box.right<=bounds.right))
 failures.push('The open log is under its button and inside the item.');
if(Math.abs(log.clientHeight-9*rem)>1)
 failures.push('The log is 9rem tall from the config. Found '+log.clientHeight+' px.');
const result=document.createElement('p');result.id='probe-results';
result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>'''
        for width in (1440, 500):
            with self.subTest(width=width):
                self.browser_actions(markup, "", probe, window_size=(width, 600))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_refresh_keeps_the_open_row_and_its_log_position(self) -> None:
        item = self.long_log_item()
        _ = self.add("Another row", number=2)
        with patch.object(list_page, "counts_strip", return_value=""):
            initial = self.render_card_fixture(self.root / "reviews").decode()
            _ = the_list.update(MORTY.id, item.id, {"next_step": "The newest step."}, source="morty")
            fresh = self.render_card_fixture(self.root / "reviews").decode()
        steps = r"""
 recordDetails(row).querySelector('[data-log-toggle]').click();
 const log=recordDetails(row).querySelector('.list-log-scroll');
 row.scrollIntoView({block:'start',behavior:'instant'});
 scrollBy({top:-40,behavior:'instant'});
 log.scrollTop=Math.round(log.scrollHeight/2);
 const top=row.getBoundingClientRect().top,logTop=log.getBoundingClientRect().top;
 const first=[...log.querySelectorAll('[data-log-index]')].find(entry=>entry.getBoundingClientRect().bottom>logTop);
 const index=first.dataset.logIndex,offset=first.getBoundingClientRect().top-logTop;
 const entries=log.querySelectorAll('[data-log-index]').length;
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const freshLog=recordDetails(row).querySelector('.list-log-scroll');
 check(freshLog.querySelectorAll('[data-log-index]').length>entries,'The refresh adds the new log entry.');
 check(recordDetails(row).querySelector('[data-log-toggle]').getAttribute('aria-expanded')==='true' &&
  !freshLog.closest('.list-log-fold').hidden,'The refresh keeps the log open.');
 check(row.getBoundingClientRect().top===top,
  'The open row keeps its place. Expected '+top+' px, found '+row.getBoundingClientRect().top+' px.');
 const entry=freshLog.querySelector('[data-log-index="'+index+'"]');
 const freshOffset=entry.getBoundingClientRect().top-freshLog.getBoundingClientRect().top;
 check(freshLog.scrollTop>0 && Math.abs(freshOffset-offset)<1,
  'The log keeps its first visible entry at the same place. Expected '+offset+' px, found '+freshOffset+' px.');
"""
        steps = steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        for width in (1440, 500):
            with self.subTest(width=width):
                self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial,
                                             window_size=(width, 700))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_sort_and_save_keep_the_open_log_position(self) -> None:
        item = self.long_log_item()
        _ = self.add("Another row", number=2)
        with patch.object(list_page, "counts_strip", return_value=""):
            initial = self.render_card_fixture(self.root / "reviews").decode()
            _ = the_list.update(MORTY.id, item.id, {"next_step": "The newest step."}, source="morty")
            saved = self.render_card_fixture(self.root / "reviews").decode()
        setup = r"""
 const scrolledLog=()=>{
  recordDetails(row).querySelector('[data-log-toggle]').click();
  const log=recordDetails(row).querySelector('.list-log-scroll');
  log.scrollTop=Math.round(log.scrollHeight/2);
  const top=log.getBoundingClientRect().top;
  const first=[...log.querySelectorAll('[data-log-index]')].find(entry=>entry.getBoundingClientRect().bottom>top);
  return {index:first.dataset.logIndex,offset:first.getBoundingClientRect().top-top};
 };
 const checkLog=(position,name)=>{
  const log=recordDetails(row).querySelector('.list-log-scroll');
  const entry=log.querySelector('[data-log-index="'+position.index+'"]');
  const offset=entry.getBoundingClientRect().top-log.getBoundingClientRect().top;
  check(log.scrollTop>0 && Math.abs(offset-position.offset)<1,
   name+' Expected '+position.offset+' px, found '+offset+' px.');
 };
"""
        sort = setup + r"""
 const position=scrolledLog();
 const place=()=>[...document.querySelectorAll('[data-list-item]')].indexOf(row);
 const before=place(),sort=document.querySelector('[data-sort="0"]');
 sort.click();sort.click();
 await flush();
 check(place()!==before,'The sort moves the open row.');
 checkLog(position,'A sort that moves the open row keeps its log position.');
"""
        save = setup + r"""
 const position=scrolledLog();
 const savedRow=new DOMParser().parseFromString(SAVED_PAGE,'text/html').querySelector('[data-number="1"]');
 submit('read');
 finishPost({item_state:'Working',unread:'false',unread_sort:0,detail_html:recordDetails(savedRow).innerHTML,
  detail_revision:savedRow.dataset.detailRevision});
 await flush();await flush();
 check(recordDetails(row).querySelector('.list-log').children.length===savedRow.querySelectorAll('[data-log-index]').length,
  'The save result installs the new detail.');
 checkLog(position,'A save result keeps the log position.');
""".replace("SAVED_PAGE", json.dumps(saved).replace("</", "<\\/"))
        for name, steps in (("sort", sort), ("save", save)):
            for width in (1440, 500):
                with self.subTest(case=name, width=width):
                    self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial,
                                                 window_size=(width, 700))

    def test_log_entries_share_one_label_column(self) -> None:
        self.assertIn(".list-log dl{display:grid;grid-template-columns:min(7rem,42%) minmax(0,1fr)", list_page.STYLE)

    def test_row_state_notes_and_eta_follow_the_item_model(self) -> None:
        working = self.add("Working with a time", number=1)
        _ = self.add("Waits for one item", the_list.ItemState.NEW, number=2)
        blocked = self.add("Waits for two items", marks=frozenset({the_list.ItemMark.BLOCKED}), number=3,
                           next_check=NOW - timedelta(hours=1))
        _ = the_list.update(MORTY.id, blocked.id, {"blocked_by": (
            the_list.ItemDependency(1, "Item 1 is delivered."),
            the_list.ItemDependency(2, "Item 2 is delivered."))}, source="morty")
        closed = self.add("Closed with a next step", number=4)
        _ = the_list.close(MORTY.id, closed.id, "The work is complete.", source="morty")
        needs_me = self.add("Waits for nate", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=5)
        _ = the_list.update(MORTY.id, needs_me.id, {"needs_me_sentence": "Name the tags <you> want"}, source="morty")
        for number, state, mark in ((6, the_list.ItemState.NEW, the_list.ItemMark.BLOCKED),
                                    (7, the_list.ItemState.QUEUED, the_list.ItemMark.PAUSED)):
            _ = self.add(f"Waits in {state.value}", state, marks=frozenset({mark}), number=number)
        page = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        closed_rows = list_page.render_closed_rows(self.root / "reviews").decode()

        def row(markup: str, number: int) -> str:
            return markup.split(f'data-number="{number}"', 1)[1].split('<tr data-detail', 1)[0]

        def cell(markup: str, label: str) -> str:
            return markup.split(f'data-label="{label}">', 1)[1].split('</td>', 1)[0]

        self.assertIn('<span class="list-eta-text">', cell(row(page, working.number), "ETA"))
        self.assertNotIn('>—</span>', cell(row(page, working.number), "ETA"))
        self.assertIn('<span class="list-eta-text">—</span>', cell(row(page, 2), "ETA"))
        for eta, paused, expected in (
            (the_list.EtaStatus.NOT_ASKED, False, "No ETA yet"),
            (the_list.EtaStatus.PENDING, False, "No ETA yet"),
            (the_list.EtaStatus.DELIVERED, False, "No ETA yet"),
            (NOW + timedelta(days=1), True, "—"),
        ):
            with self.subTest(eta=eta, paused=paused):
                marks = frozenset({the_list.ItemMark.PAUSED}) if paused else the_list.NO_ITEM_MARKS
                item = the_list.update(MORTY.id, working.id, {"eta": eta, "marks": marks}, source="morty")
                markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
                self.assertIn(f'<span class="list-eta-text">{expected}</span>', cell(row(markup, item.number), "ETA"))
                band = list_page.top_item_band(list_page.ListRecord(MORTY.id, item), NOW,
                                               staff_names.StaffNames(staff.snapshot()))
                self.assertIn(f'<small>ETA {expected}</small>', band)
                if paused:
                    self.assertIn('>Paused</span>', band)
                    self.assertNotIn('>Working</span>', band)
        note = '<small class="list-state-note state-blocked" data-state-note="Blocked">Waits for items 1 and 2</small>'
        blocked_state = cell(row(page, 3), "State")
        self.assertIn('data-item-mark>Blocked</span>', blocked_state)
        self.assertNotIn('state-working', blocked_state)
        self.assertIn(note, blocked_state)
        self.assertIn('<small data-list-check><span class="warning">Check overdue ', blocked_state)
        for number, state, mark in ((6, "New", "Blocked"), (7, "Queued", "Paused")):
            with self.subTest(state=state):
                markup = row(page, number)
                self.assertIn(f'data-state="{state}"', markup)
                self.assertEqual(re.findall(r'<span class="list-state [^"]+"[^>]*>([^<]+)</span>',
                                            cell(markup, "State")), [mark])
        self.assertNotIn('data-state-note', cell(row(page, 2), "State"))
        self.assertIn('<small class="list-state-note state-needs-me" data-state-note="Needs me">'
                      + 'You: Name the tags &lt;you&gt; want</small>', cell(row(page, 5), "State"))

        def detail(item: the_list.ListItem) -> str:
            return str(list_page.saved_action_state(MORTY.id, item.id, include_detail=True).get("detail_html", ""))

        self.assertIn('<div class="list-panel list-panel-column"><div><section class="list-needs-me" data-needs-me>'
                      + '<p><strong>You:</strong> Name the tags &lt;you&gt; want</p></section>', detail(needs_me))
        self.assertNotIn('data-needs-me', detail(blocked))
        self.assertEqual(cell(row(closed_rows, 4), "Next step"), "—")
        self.assertEqual(cell(row(closed_rows, 4), "ETA").count(">—<"), 2)

    def test_text_search_skips_pasted_file_paths(self) -> None:
        request = ('Enhancement: "/Users/n/Library/Application Support/CleanShot/media/media_0H5d749vtV/Shot 23.59.png"'
                   " and ~/scratch/run749/log.txt - show the region in the tooltip; use /new_item for each\n"
                   "/Users/n/Library/Application Support/CleanShot/media/media_AcLB/CleanShot 2026-11-24 at 10.34.06@2x.png"
                   " the list page loads slowly\n"
                   "/Users/n/Desktop/Phone shots/IMG 8812.HEIC is the phone view")
        item = the_list.add(MORTY.id, "Region in the tooltip", owner=OWNER.id, number=7, source="nate",
                            changes={"state": the_list.ItemState.WORKING, "latest_status": request})
        root = self.root / "reviews"

        def shown(words: str) -> bool:
            markup = list_page.render(root, include_counts=False, query=urlencode({"q": words})).decode()
            row = re.search(rf'<tbody data-list-item data-key="[^"]+/{item.id}"([^>]+)>', markup)
            assert row is not None
            return not row[1].endswith(" hidden")

        searches = ("749", "cleanshot", "scratch", "2026", "10.34", "support", "8812", "show the region", "/new_item",
                    "loads slowly", "phone view")
        self.assertEqual({words: shown(words) for words in searches},
                         {"749": False, "cleanshot": False, "scratch": False, "2026": False, "10.34": False, "support": False,
                          "8812": False, "show the region": True, "/new_item": True, "loads slowly": True, "phone view": True})

    def test_text_search_allows_a_typing_error(self) -> None:
        # List 817: the Studio filter uses fuzzy search, with the same rule as the page script.
        item = self.add("Bug: a new camera shows no cable", number=523)
        root = self.root / "reviews"

        def shown(words: str) -> bool:
            markup = list_page.render(root, include_counts=False, query=urlencode({"q": words})).decode()
            row = re.search(rf'<tbody data-list-item data-key="[^"]+/{item.id}"([^>]+)>', markup)
            assert row is not None
            return not row[1].endswith(" hidden")

        self.assertEqual({words: shown(words) for words in ("camra", "cabel camera", "#523", "524", "zebra")},
                         {"camra": True, "cabel camera": True, "#523": True, "524": False, "zebra": False})

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_paused_item_search_uses_the_displayed_state(self) -> None:
        item = self.add("Check the cable", number=1, marks=frozenset({the_list.ItemMark.PAUSED}),
                        item_type=the_list.ItemType.QUESTION)
        _ = self.add("Compare the colors", number=2)
        root = self.root / "reviews"
        for search, hidden in (("Working", True), ("Answering", True), ("Paused", False)):
            with self.subTest(search=search):
                markup = self.render_card_fixture(root, include_counts=False, query=urlencode({"q": search})).decode()
                row = re.search(rf'<tbody data-list-item data-key="{MORTY.id}/{item.id}"([^>]+)>', markup)
                assert row is not None
                self.assertEqual(row[1].endswith(" hidden"), hidden)
        self.browser_row_expansion(r'''
const paused=rows.find(row=>row.dataset.number==='1'),working=rows.find(row=>row.dataset.number==='2');
check(paused.dataset.replyChip==='answering' && JSON.parse(paused.dataset.sortValues)[5]==='paused',
 'The paused question sorts by Paused and uses the Answering filter.');
const input=document.querySelector('#list-search');
const search=async value=>{
 const changed=new Promise(resolve=>input.addEventListener('filterchange',resolve,{once:true}));
 input.value=value;input.dispatchEvent(new Event('input'));
 await changed;
};
await search('Working');
check(paused.hidden && !working.hidden,'Working matches only the Working item.');
await search('Answering');
check(paused.hidden,'Answering does not match the paused question.');
await search('Paused');
check(!paused.hidden && working.hidden,'Paused matches only the paused question.');
chip('show','answering').click();
check(!paused.hidden && working.hidden,'Answering shows the paused question.');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_state_sort_uses_paused_before_and_after_a_save(self) -> None:
        _ = self.add("Compare the colors", number=1)
        _ = self.add("Check the cable", number=2, marks=frozenset({the_list.ItemMark.PAUSED}))
        _ = self.add("Read the page", the_list.ItemState.NEW, number=3)
        self.browser_action_sequence(r'''
const order=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).join();
const sortKey=()=>JSON.parse(row.dataset.sortValues)[5];
const pills=()=>[...row.querySelectorAll('.list-row [data-label="State"] .list-state')].map(pill=>pill.textContent).join();
document.querySelector('[data-sort="5"]').click();
check(order()==='3,2,1','The State sort puts New, Paused and Working in order.');
submit('read');
finishPost({item_state:'Working',item_marks:'[]',unread:'true'});
await flush();
check(sortKey()==='working','Clearing the mark gives the Working sort key.');
check(pills()==='Working','Clearing Paused restores the Working pill.');
submit('read');
finishPost({item_state:'Working',item_marks:'["Paused"]',open_followup:'true',unread:'true'});
await flush();
check(sortKey()==='paused' && order()==='3,2,1','Restoring Paused gives the Paused sort key.');
check(row.dataset.state==='Working' && pills()==='Paused',
 'The updated pill shows Paused and the saved state stays Working.');
show('paused');
check(order()==='2','Paused shows the item with a follow-up.');
show('answering');
check(order()==='2','Answering also shows the item with a follow-up.');
submit('read');
finishPost({item_state:'Working',item_marks:'["Paused"]',open_question:'true',
 reply_chip:'answering',reply_pill:'answering',unread:'false'});
await flush();
check(sortKey()==='paused' && pills()==='Paused' && order()==='2',
 'The reply keeps the Paused pill and sort key in Answering.');
''', add_item=False, open_number=2, reduced_motion=True)

    def test_list_publishes_the_first_active_timed_park_deadline(self) -> None:
        earlier = NOW + timedelta(minutes=2)
        later = NOW + timedelta(minutes=3)
        for title, deadline in (("Earlier park", earlier), ("Later park", later)):
            item = self.add(title)
            _ = the_list.park(MORTY.id, item.id, deadline, source="nate")
        closed = self.add("Closed park")
        _ = the_list.park(MORTY.id, closed.id, NOW + timedelta(minutes=1), source="nate")
        _ = the_list.close(MORTY.id, closed.id, "The work is closed.", source="nate")
        delivery = self.add("Park until delivery")
        _ = the_list.park(MORTY.id, delivery.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")

        root = self.root / "reviews"
        for moment, deadline in ((NOW, earlier), (earlier, later), (later, None)):
            with self.subTest(moment=moment), patch.object(time, "time", return_value=moment.timestamp()):
                markup = self.render_card_fixture(root, include_counts=False, query="show=working").decode()
                page = re.search(r'<div data-list [^>]*>', markup)
                assert page is not None
                if deadline is None:
                    self.assertNotIn("data-park-deadline", page[0])
                else:
                    self.assertIn(f'data-park-deadline="{deadline.timestamp()}"', page[0])

    def test_records_share_cli_order_and_each_render_reads_current_fields(self) -> None:
        items = self.fixture_items()
        _ = the_list.update(MORTY.id, items[0].id, {"related_to": (106,),
            "blocked_by": (the_list.ItemDependency(105, "The status page reaches main"),)}, source="morty")
        markup = self.render_card_fixture(self.root / "reviews")
        assert_shared_switches(self, markup, has_switches=False)
        body = without_role_colors(markup.decode())
        self.assertEqual(body.count(page_frame.BUTTON_STATES), 1)
        self.assertEqual(body.count('<tbody data-list-item'), 5)
        for label in list_page.HEADERS:
            self.assertIn(label + '<span data-sort-mark', body)
        self.assertNotIn('<th scope="col">Tags</th>', body)
        controls = body.split('data-record-filters>', 1)[1].split('<p data-hidden-action-status', 1)[0]
        self.assertNotIn('<select', controls)
        self.assertEqual(body.count('type="search"'), 1)
        self.assertEqual([part.split('"', 1)[0] for part in controls.split('data-filter-row="')[1:]],
                         ['owner', 'type', 'show'])
        shows = controls.split('data-filter-row="show"', 1)[1].split('</div>', 1)[0]
        self.assertEqual(re.findall(r'data-filter-value="([^"]+)"[^>]*>([^<]+) <b>', shows),
                         [("all", "All"), ("new", "New"), ("working", "Working"), ("needs-me", "Needs me"), ("question", "Question"),
                          ("answering", "Answering"), ("answered", "Answered"), ("blocked", "Blocked"), ("paused", "Paused"), ("delivered", "Delivered"),
                          ("closed", "Closed"), ("parked", "Parked")])
        self.assertNotIn('list-unread', body)
        self.assertNotIn('Unread only', body)
        owners = controls.split('data-filter-row="owner"', 1)[1].split('</div>', 1)[0]
        producers = body.split('data-filter-row="producer"', 1)[1].split('</div>', 1)[0]
        chip = r'data-filter-value="([^"]+)"[^>]*>([^<]+) <b>(\d+)</b>'
        self.assertEqual(re.findall(chip, owners),
                         [('all', 'All', '6'), (f'staff:{OTHER.id}', 'builds', '1'), (f'staff:{OWNER.id}', 'sdlc', '5')])
        tab = r'data-filter-value="([^"]+)"[^>]*>.*?<span class="studio-name">([^<]+)</span> <b>(\d+)</b>'
        self.assertEqual(re.findall(tab, producers),
                         [('all', 'All', '6'), (f'staff:{DWIGHT.id}', 'dwight', '2'), (f'staff:{MORTY.id}', 'morty', '4')])
        self.assertEqual(body.count('<td data-label="Producer">dwight</td>'), 2)
        self.assertEqual(body.count('<td data-label="Producer">morty</td>'), 3)
        self.assertIn(f'data-producer="{DWIGHT.id}"', body)
        for text in ('Latest status', 'Done when', 'Log · newest first', 'Links',
                     'Check overdue', '14:00 EST', '15:00 EST'):
            self.assertIn(text, body)
        self.assertNotIn('<h3>Evidence</h3>', body)
        self.assertEqual(the_list.load(MORTY.id, items[0].id).evidence, items[0].evidence)
        self.assertEqual(body.count('<form method="post" data-feedback-form'), 5)
        self.assertEqual(body.count('value="read">Mark read</button>'), 5)
        self.assertEqual([entry.item.number for entry in list_page.records()],
                         [item.number for item in sorted(the_list.records(MORTY.id), key=the_list.order)])
        parked = self.add("Check the delivery", marks=frozenset({the_list.ItemMark.NEEDS_ME}))
        _ = the_list.park(MORTY.id, parked.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
        parked_markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertEqual(re.findall(r'<tbody data-list-item [^>]*data-number="(\d+)"', parked_markup),
                         ["58", "105", "106", "63", "107", "41"])
        self.assertNotIn(f'data-key="{MORTY.id}/L54"', body)
        self.assertNotIn('<h3>Closing words</h3>', body)
        _ = the_list.reopen(MORTY.id, "L54", source="nate")
        with patch.dict(list_page.FIELD_LABELS, {"closing_words": "Recorded closing words"}):
            renamed = self.render_card_fixture(self.root / "reviews").decode()
        self.assertIn("<dt>Recorded closing words</dt>", renamed)
        _ = the_list.update(MORTY.id, "L106", {"title": "New title <script>", "latest_status": "New status"}, source="morty")
        changed = self.render_card_fixture(self.root / "reviews").decode()
        self.assertIn('New title &lt;script&gt;', changed)
        self.assertNotIn('<script>New title', changed)
        self.assertIn('New status', changed)

    def test_date_eta_renders_and_sorts_after_a_time_on_the_same_day(self) -> None:
        day = date(2026, 11, 20)
        midnight = datetime(2026, 11, 20, tzinfo=user_zone())
        timed_eta = midnight.replace(hour=15)
        working = the_list.ItemState.WORKING
        dated = the_list.add(MORTY.id, "Date ETA", owner=OWNER.id, source="nate", changes={"eta": midnight, "state": working})
        timed = the_list.add(MORTY.id, "Time ETA", owner=OWNER.id, source="nate", changes={"eta": timed_eta, "state": working})
        path = the_list.folder(MORTY.id) / f"{dated.id}.md"
        _ = path.write_text(path.read_text().replace(midnight.isoformat(), day.isoformat()))
        page = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        dated_row, timed_row = (
            page.split(f'data-number="{item.number}"', 1)[1].split("</tbody>", 1)[0] for item in (dated, timed)
        )

        def eta_sort_key(row: str) -> list[float]:
            encoded = row.split('data-sort-values="', 1)[1].split('"', 1)[0]
            values = cast(list[object], json.loads(html.unescape(encoded)))
            return cast(list[float], values[3])

        with self.subTest(check="display"):
            self.assertIn('<span class="list-eta-text">Nov 20</span>', dated_row)
            self.assertIn('title="2026-11-20"', dated_row)
        with self.subTest(check="sort"):
            timed_key, dated_key = eta_sort_key(timed_row), eta_sort_key(dated_row)
            self.assertEqual((timed_key[0], dated_key[0]), (0, 0))
            self.assertLess(timed_key, dated_key)

    def test_list_detail_uses_a_published_done_review(self) -> None:
        root = self.root / 'reviews'
        report = investigation.file(OWNER.id, 'Find the cause', 'Why did it stop?',
                                    waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(OWNER.id, report.id, 'The cause is known.')
        _ = investigation.mark_read(OWNER.id, report.id)
        key = f'investigation/{OWNER.id}/{report.id}'
        item = self.add('Follow up on the investigation')
        item = the_list.link(MORTY.id, item.id, (key,), source='morty')
        entry = list_page.ListRecord(MORTY.id, item)
        status = change_page.DeliveryStatus(root)
        snapshot = review_page.build_snapshot(root)
        with patch('secrets.token_hex', return_value='a' * 32):
            expected = list_page.render_item_detail(root, entry, status=status,
                                                    review_records=list_page.LinkedReviewRead.FROM_DISK)
            with patch.object(list_page, 'read_linked_reviews', wraps=list_page.read_linked_reviews) as read:
                actual = list_page.render_item_detail(root, entry, status=status, review_records=snapshot.records.copy())
        self.assertIn(b'Reviews done', expected)
        self.assertEqual(actual, expected)
        read.assert_not_called()

    def test_linked_reviews_share_one_current_read_and_link_to_the_review_cards(self) -> None:
        reviews: list[review_items.ReviewItem] = []

        def change(identity: str, state: review_items.ReviewState = review_items.ReviewState.OPEN,
                   *, later: bool = False) -> str:
            source = review_items.ChangeSource(self.root / "changes.md", {"#": identity},
                change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(OWNER.id, OWNER.name), self.root / "sdlc.md"),
                delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery()))
            times = review_items.ReviewTimes(NOW, NOW, NOW + timedelta(days=1)) if later else review_items.ReviewTimes(NOW, NOW)
            key = "sdlc/" + identity
            reviews.append(review_items.ReviewItem(key, identity, review_items.ReviewType.CHANGE,
                OWNER.id, OWNER.id, "Check " + identity, state, times, (), (), source))
            return key

        question = investigation.file(OWNER.id, "Find the cause", "Why did it stop?", waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(OWNER.id, question.id, "The cause is known.")
        answer = review_items.investigation_items(staff.snapshot())[0]
        waiting, done = review_items.ReviewState.WAITING, review_items.ReviewState.DONE
        cases = (
            ((change("C1"), change("C2")), "2 changes for you"),
            ((change("C3"), answer.key), "2 reviews for you"),
            ((change("C4", waiting), change("C5", done), "missing/C9"), "1 review waiting on others"),
            ((change("C6", waiting), change("C7", later=True)), "2 reviews waiting on others"),
            ((answer.key,), "1 review for you"),
            ((change("C8", done),), "Reviews done — decide: close, keep or park"),
            (("missing/C10",), list_page.REVIEW_UNAVAILABLE),
            ((), ""),
            ((change("C9", later=True),), "1 review waiting on others"),
            ((change("C10"), change("C11", waiting), change("C12", done)), "1 change for you"),
        )
        reviews.append(answer)
        items: list[the_list.ListItem] = []
        for index, (identities, _) in enumerate(cases):
            item = self.add(f"Review group {index}")
            items.append(the_list.link(MORTY.id, item.id, identities, source="morty"))
        paths = [the_list.folder(MORTY.id) / f"{item.id}.md" for item in items]
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        root = self.root / "reviews"
        with patch.object(list_page, "read_linked_reviews", return_value=reviews) as read, patch.object(list_page, "counts_strip", return_value=""):
            body = self.render_card_fixture(root).decode()
        read.assert_called_once()
        self.assertEqual(read.call_args.args, (root,))
        called = cast(dict[str, object], read.call_args.kwargs)
        self.assertEqual(called["members"], staff.snapshot())
        # The page passes its source stamps, so one unreadable record shows as a notice.
        self.assertIsInstance(called["sources"], review_items.ReviewSourceStamps)
        for item, (identities, expected) in zip(items, cases):
            with self.subTest(item=item.id):
                row = body.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split('</tbody>', 1)[0]
                state = row.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
                if not identities:
                    self.assertNotIn(review_page.PAGE_PATH, row)
                    self.assertNotIn(list_page.STUDIO_CARD_PATH, row)
                    continue
                self.assertIn(expected, state)
                self.assertEqual(row.count(expected), 2)
                found = [key for key in identities if any(review.key == key for review in reviews)]
                if len(found) != 1:
                    self.assertNotIn('<a ', state)
                else:
                    href = html.escape("/console/studio/card?" + urlencode({"body": found[0]}), quote=True)
                    self.assertIn(f'href="{href}" data-list-review-card="" aria-haspopup="dialog">{expected}</a>', state)
                detail = row.split('<div class="list-panel list-panel-column"><div>', 1)[1]
                self.assertLess(detail.index(expected), detail.index('<form method="post" data-feedback-form'))
                positions: list[int] = []
                for identity in identities:
                    matching = [review for review in reviews if review.key == identity]
                    href = html.escape("/console/studio/card?" + urlencode({"body": identity}), quote=True)
                    anchor = f'<a href="{href}" data-list-review-card="" aria-haspopup="dialog">'
                    if matching:
                        card = f'{anchor}{html.escape(matching[0].id)}</a>'
                    else:
                        card = html.escape(identity)
                        self.assertNotIn(f'{anchor}{card}</a>', detail)
                    self.assertIn(card, detail)
                    positions.append(detail.index(card))
                self.assertEqual(positions, sorted(positions))
        with patch.object(review_items, "read", return_value=[
                replace(review, state=review_items.ReviewState.DONE) for review in reviews]) as read:
            refreshed = self.render_card_fixture(root).decode()
        read.assert_called_once()
        first = refreshed.split(f'data-key="{MORTY.id}/{items[0].id}"', 1)[1].split('</tbody>', 1)[0]
        self.assertIn("Reviews done — decide: close, keep or park", first)
        self.assertNotIn("2 changes for you", first)
        with (patch.object(list_page, "read_linked_reviews", return_value=reviews) as read,
              patch.object(list_page, "counts_strip", return_value="")):
            partial = self.render_card_fixture(root, review_records={}).decode()
        read.assert_called_once()
        self.assertEqual(read.call_args.args, (root,))
        called = cast(dict[str, object], read.call_args.kwargs)
        self.assertEqual(called["members"], staff.snapshot())
        self.assertIsInstance(called["sources"], review_items.ReviewSourceStamps)
        first = partial.split(f'data-key="{MORTY.id}/{items[0].id}"', 1)[1].split('</tbody>', 1)[0]
        self.assertIn("2 changes for you", first)
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)

    def test_list_readers_leave_a_ready_park_and_a_fresh_root_unchanged(self) -> None:
        root = self.root / "fresh"
        item = self.add("Keep the park until the owner releases it")
        source = review_items.ChangeSource(self.root / "changes.md", {"#": "C1"},
            change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(OWNER.id, OWNER.name), self.root / "sdlc.md"),
            delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery()))
        ready = review_items.ReviewItem("sdlc/C1", "C1", review_items.ReviewType.CHANGE,
            OWNER.id, OWNER.id, "Read the change", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(NOW, NOW), (), (), source)
        _ = the_list.link(MORTY.id, item.id, (ready.key,), source="morty")
        parked = the_list.park(MORTY.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source="nate")
        with (patch.object(review_items, "read", return_value=[ready]) as read,
              patch.object(the_list, "_save", side_effect=OSError("The store is read-only.")) as save):
            before = self.render_card_fixture(root, include_counts=False).decode()
            self.assertIn("Parked until delivered", before)
            self.assertFalse(root.exists())
            self.assertEqual(list_page.waiting_updates(console.NewsRequest(root)), frozenset())
            read.assert_called_once()
            save.assert_not_called()
        self.assertEqual(the_list.load(MORTY.id, item.id), parked)

    def test_unlinked_rows_do_not_read_the_review_stores(self) -> None:
        _ = self.add("Work without reviews")
        with patch.object(review_items, "read", side_effect=AssertionError("No review read is needed")) as read:
            body = self.render_card_fixture(self.root / "reviews").decode()
        read.assert_not_called()
        self.assertIn('<strong>Work without reviews</strong>', body)
        self.assertNotIn("Reviews done — decide", body)

    def test_review_keys_keep_duplicate_ids_distinct_and_link_only_supported_cards(self) -> None:
        source = review_items.ChangeSource(self.root / "changes.md", {"#": "C1"},
            change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(OWNER.id, OWNER.name), self.root / "sdlc.md"),
            delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery()))
        ready = review_items.ReviewItem("change/sdlc/C1", "C1", review_items.ReviewType.CHANGE,
            OWNER.id, OWNER.id, "Check C1", review_items.ReviewState.OPEN, review_items.ReviewTimes(NOW, NOW), (), (), source)
        done = replace(ready, key="change/builds/C1", state=review_items.ReviewState.DONE)
        proposal = replace(ready, key="proposal/sdlc/P1", id="P1", type=review_items.ReviewType.PROPOSAL,
                           source=review_items.ProposalLedgerSource(self.root / "proposals.md"))
        efficiency = replace(proposal, key="efficiency/sdlc/E1", id="sdlc/E1", type=review_items.ReviewType.EFFICIENCY,
                             source=review_items.EfficiencySource(self.root / "efficiencies.md", "Result"))
        for review, expected in ((ready, "1 change for you"), (done, "Reviews done — decide: close, keep or park"),
                                 (proposal, "1 review for you"), (efficiency, "1 review for you")):
            with self.subTest(key=review.key):
                item = self.add("Review " + review.key)
                _ = the_list.link(MORTY.id, item.id, (review.key,), source="morty")
                with patch.object(review_items, "read", return_value=[ready, done, proposal, efficiency]) as read, patch.object(
                        list_page, "counts_strip", return_value=""):
                    body = self.render_card_fixture(self.root / "reviews").decode()
                read.assert_called_once()
                row = body.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split('</tbody>', 1)[0]
                self.assertIn(expected, row)
                card = "/console/studio/card?" + urlencode({"body": review.key})
                if review.type in review_page.TYPES:
                    self.assertIn(f'<a href="{html.escape(card, quote=True)}" data-list-review-card="" '
                                  + f'aria-haspopup="dialog">{review.id}</a>', row)
                else:
                    self.assertNotIn(card, row)
                    self.assertIn('<p>' + review.id + '</p>', row)

    def test_unknown_owners_and_unassigned_owners_keep_their_labels(self) -> None:
        missing = staff.StaffId("owner-without-row")
        for owner in (missing, the_list.UnassignedOwner.NATE, the_list.UnassignedOwner.NOT_RECORDED):
            _ = self.add("Work for " + owner, owner=owner)
        body = self.render_card_fixture(self.root / "reviews").decode()
        owners = body.split('data-filter-row="owner"', 1)[1].split('</div>', 1)[0]
        for label in (str(missing), "nate", "Not recorded"):
            self.assertIn('>' + label + ' <b>1</b></button>', owners)
        _ = (self.root / "staff.json").write_text('{"schema":1,"rows":[]}')
        self.assertEqual(len(list_page.records()), 3)

    def test_feedback_button_belongs_to_the_words_box_and_starts_disabled(self) -> None:
        item = self.add("Explain this item")
        members = staff.snapshot()
        form = list_page.feedback_form(list_page.ListRecord(MORTY.id, item), "fixture-secret", members=members,
                                       parking_label="", schedule=the_list.NoSchedule.UNSET, today=NOW,
                                       routing=the_list.ListQuestionRouting(members), unread_answers=frozenset())
        # List 1088: the words box and every button are one box; Ask question and Tell end its bottom bar.
        words = form.split('<div class="list-composer">', 1)[1]
        actions = words.split('<div class="list-actions">', 1)[1].split('<div class="list-tell">', 1)[0]
        self.assertNotIn('value="tell"', actions)
        self.assertNotIn('<label for="words-', form)
        self.assertIn('placeholder="Your words for morty about this item"', words)
        self.assertIn('aria-label="Your words for morty about this item"', words)
        self.assertIn('</textarea><div class="list-composer-bar"><div class="list-actions">', words)
        self.assertIn('<div class="list-tell"><span role="status" data-send-status hidden></span>'
                      + '<button data-send-receiver="morty" aria-label="Ask question, morty"'
                      + ' name="action" value="question" disabled>Ask question</button>'
                      + '<button data-send-receiver="morty" name="action" value="tell" disabled>'
                      + 'Tell morty</button></div></div></div>', words)
        self.assertIn("!words.value.trim()", list_page.SCRIPT)
        self.assertIn("draftStamp=Math.max(draftStamp,drafts.get(key)?.stamp ?? 0)+1;", list_page.SCRIPT)
        self.assertIn("words.addEventListener('input',edit)", list_page.SCRIPT)
        self.assertIn("(controls.querySelector('[data-feedback-form]') ?? form).syncRepair?.();", list_page.SCRIPT)
        self.assertIn('rows="4"', words)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_bug_and_enhancement_button_rows_match_list_1235(self) -> None:
        states, kinds = the_list.ItemState, the_list.ItemType
        bug_actions = ("Works", "Not fixed", "Mark read", "Make top priority", "Park ▾")
        other_actions = ("Close item", "Mark read", "Make top priority", "Park ▾")
        cases = (
            (self.add("Delivered bug", states.DELIVERED, item_type=kinds.BUG), bug_actions, "Works", "Tell morty", ()),
            (self.add("Working bug", states.WORKING, item_type=kinds.BUG), bug_actions, "Mark read", "Tell morty", ()),
            (self.add("Bug: The old menu hides choices", item_type=the_list.NoItemType.ABSENT),
             bug_actions, "Mark read", "Tell morty", ()),
            (self.add("Delivered enhancement", states.DELIVERED, item_type=kinds.ENHANCEMENT),
             other_actions, "Mark read", "Tell morty", ()),
            (self.file_repaired_report("Enhancement with a report", kind=the_list.ReportKind.ENHANCEMENT),
             other_actions, "Works", "Tell dwight", ("Works", "Not fixed")),
        )
        members = staff.snapshot()
        forms = [
            list_page.feedback_form(
                list_page.ListRecord(MORTY.id, item), "fixture-secret", members=members, parking_label="",
                schedule=the_list.NoSchedule.UNSET, today=NOW, routing=the_list.ListQuestionRouting(members),
                unread_answers=frozenset(), mark=list_page.TopPriorityMark.MAKE_TOP)
            for item, *_ in cases
        ]
        expected = [(item.title, actions, suggested, tell, repair) for item, actions, suggested, tell, repair in cases]
        probe = """<script>
const failures=[];
const labels=buttons=>[...buttons].filter(button=>!button.closest('[hidden]'))
 .map(button=>button.textContent.trim());
const cases=CASES;
const forms=[...document.querySelectorAll('[data-feedback-form]')];
const check=(actual,expected,label)=>{
 if(JSON.stringify(actual)!==JSON.stringify(expected))
  failures.push(label+' has '+JSON.stringify(actual)+'. Expected '+JSON.stringify(expected)+'.');
};
for(const [index,[title,actions,suggested,tell,repair]] of cases.entries()){
 const form=forms[index];
 check(labels(form.querySelectorAll('.list-composer-bar .list-actions button')),actions,title+' main row');
 check(labels(form.querySelectorAll('.list-tell button')),['Ask question',tell],title+' send row');
 check(labels(form.querySelectorAll('button[data-suggested]')),[suggested],title+' suggested button');
 check(labels(form.querySelectorAll('.list-repair-actions button')),repair,title+' repair row');
 const verdicts=labels(form.querySelectorAll('button')).filter(label=>label==='Works'||label==='Not fixed');
 check(verdicts,actions[0]==='Works' ? ['Works','Not fixed'] : repair,title+' verdict buttons');
}
const result=document.createElement('p');
result.id='probe-results';
result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>""".replace("CASES", json.dumps(expected))
        self.browser_actions("<!doctype html><html><head></head><body>" + "".join(forms) + "</body></html>", "", probe)

    def test_suggested_action_prefers_works_then_mark_read(self) -> None:
        state = the_list.ItemState
        action = list_page.SuggestedAction
        for item_state, works_shown, unread, expected in (
            (state.DELIVERED, True, False, action.WORKS),
            (state.DELIVERED, True, True, action.WORKS),
            (state.DELIVERED, False, False, action.NONE),
            (state.DELIVERED, False, True, action.MARK_READ),
            (state.WORKING, True, True, action.MARK_READ),
            (state.WORKING, True, False, action.NONE),
            (state.WORKING, False, True, action.MARK_READ),
            (state.ANSWERED, False, True, action.MARK_READ),
            (state.WORKING, False, False, action.NONE),
            (state.ANSWERED, False, False, action.NONE),
            (state.NEW, False, False, action.NONE),
        ):
            with self.subTest(state=item_state, works_shown=works_shown, unread=unread):
                self.assertIs(list_page.suggested_action(item_state, works_shown=works_shown, unread=unread), expected)

    def test_record_fields_share_the_markdown_formatter(self) -> None:
        item = self.add("Formatted record")
        names = (("latest_status", "Status"), ("done_when", "Completion"), ("next_step", "Next"))

        def text(heading: str) -> str:
            return f"## {heading}\n\n**{heading} field:** Ready.\n- One\n- Two\n\n1. First\n2. Second"

        _ = the_list.update(MORTY.id, item.id, {"latest_status": text("Status"), "done_when": text("Completion"),
            "evidence": text("Evidence"), "next_step": text("Next")}, source="morty")
        body = self.render_card_fixture(self.root / "reviews").decode()
        next_step = body.split('<td data-label="Next step">', 1)[1].split('</td>', 1)[0]
        details = body.split('<div class="list-panel list-panel-column"><div>', 1)[1].split('<section class="list-log-panel"><h3>Log · newest first', 1)[0]
        self.assertNotIn('<h3>Evidence</h3>', details)
        self.assertNotIn('<h2>Evidence</h2>', details)
        self.assertEqual(the_list.load(MORTY.id, item.id).evidence, text("Evidence"))
        for _, heading in names:
            rendered = next_step if heading == "Next" else details
            self.assertIn(f'<h2>{heading}</h2>', rendered)
            self.assertIn(f'<strong>{heading} field:</strong>', rendered)
            self.assertNotIn('**', rendered)
            self.assertNotIn('## ', rendered)
        self.assertIn('<ul><li>One</li><li>Two</li></ul>', details)
        self.assertIn('<ol><li>First</li><li>Second</li></ol>', details)

    def test_next_step_renders_one_labeled_command(self) -> None:
        command = "  printf '%s\\n' '<tag> & value'  "
        for source in (command, f"`{command}`", f"```sh\n{command}\n```"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, f"Check the result.\n\nRun this command:\n\n{source}", "", True)
                markup = progress.next_step_html(link_urls=True)
                self.assertTrue(markup.startswith('<p>Check the result.</p><p>Run this command:</p>'))
                self.assertIn('<pre><code>' + html.escape(command) + '</code></pre>', markup)
                self.assertIn(page_frame.COPY_BUTTON, markup)
        for source in ("Check the result.\n\nOpen https://example.org/preview.", "Run this command:",
                       "Run this command:\n\n ", "Run this command:\n\nprintf x\n\nRead the result.",
                       "Run this command:\n\nprintf x\n\nRun this command:\n\nprintf y"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "", True)
                self.assertEqual(progress.next_step_html(link_urls=True),
                                 list_page.item_text_html(source, paragraphs=True, link_urls=True))

    def test_next_step_finds_command_labels_and_paragraphs_outside_fences(self) -> None:
        example = "```text\nExample\n\nRun this command:\n\nprintf x\n```"
        command = "printf x\n\nprintf y"
        label = "Run this command:\n\n"
        for source in (example, example.removesuffix("\n```"),
                       label + "```sh\nprintf x\n```\n```sh\nprintf y\n```",
                       label + "```sh\n```\n\n```sh\nprintf x\n```"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "", True)
                self.assertEqual(progress.next_step_html(),
                                 list_page.item_text_html(source, paragraphs=True, link_urls=False))
        for source in (f"{label}```sh\n{command}\n```", f"{example}\n\n{label}~~~sh\n{command}\n~~~"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "", True)
                block = '<div class="list-command">' + page_frame.copy_code_block(command) + '</div>'
                self.assertTrue(progress.next_step_html().endswith(block))

    def test_next_step_normalizes_carriage_returns_in_a_command(self) -> None:
        label = "Run this command:"
        for source in (label + "\r\n\r\nprintf x\rprintf y", label + "\r\r```sh\r\nprintf x\rprintf y\n```"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "", True)
                block = '<div class="list-command">' + page_frame.copy_code_block("printf x\nprintf y") + '</div>'
                self.assertEqual(progress.next_step_html(), f'<p>{label}</p>' + block)

    def test_next_step_keeps_original_prose_line_endings(self) -> None:
        prose = "Check the result.\rRead the log."
        expected = "<p>Check the result.</p><p>Read the log.</p>"
        for source, markup in ((prose, expected),
                               (prose + "\rRun this command:", expected + "<p>Run this command:</p>")):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "", True)
                self.assertEqual(progress.next_step_html(), markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_studio_copies_the_next_step_command_once_after_refresh(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the command", number=1)
        command = "printf '%s\\n' '<tag> & \"value\"' '" + "x" * 180 + "'"
        updated = command.replace("<tag>", "<new tag>")

        def page(words: str) -> str:
            _ = the_list.update(MORTY.id, item.id, {"next_step": "Run this command:\n\n" + words}, source="morty")
            return self.render_card_fixture(root, include_counts=False).decode()

        initial, fresh = page(command), page(updated)
        steps = r'''
 const copied=[];
 Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async text=>{copied.push(text);}}});
 const summary=()=>row.querySelector('[data-label="Next step"]');
 const detail=()=>recordDetails(row).querySelector('.list-field-next_step');
 const copy=field=>field.querySelector('[data-copy-code]');
 const oldCopy=copy(detail());
 const code=detail().querySelector('pre code');
 check(innerWidth===VIEWPORT_WIDTH && document.documentElement.scrollWidth<=innerWidth,
  'The Studio fits the requested viewport.');
 code.scrollLeft=code.scrollWidth;
 check(code.scrollLeft>0,'The long command scrolls inside its block.');
 check(code.getBoundingClientRect().right<=oldCopy.getBoundingClientRect().left,
  'The scroll area leaves room for the copy button.');
 oldCopy.focus();
 check(oldCopy.matches(':focus-visible') && getComputedStyle(oldCopy).opacity==='1',
  'Keyboard focus shows the copy button.');
 copy(summary()).click();await flush();
 check(recordIsOpen(row),'A click on the summary copy button keeps the item open.');
 oldCopy.click();await flush();
 check(copied.length===2 && copied.every(text=>text===ORIGINAL_COMMAND),
  'Each click copies the exact original command once.');
 const focusField=FOCUS_DETAIL ? detail : summary;
 const focusedCopy=copy(focusField());
 focusedCopy.focus();
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const newCopy=copy(detail());
 check(pageReads===1 && recordIsOpen(row) && newCopy!==oldCopy,'The refresh replaces the open command block.');
 const renewedCopy=copy(focusField());
 check(renewedCopy!==focusedCopy && document.activeElement===renewedCopy,
  'The replacement copy button has focus in the same field.');
 newCopy.click();await flush();
 check(copied.length===3 && copied[2]===UPDATED_COMMAND,'A click after the refresh copies the new command once.');
'''
        steps = (steps.replace("ORIGINAL_COMMAND", json.dumps(command)).replace("UPDATED_COMMAND", json.dumps(updated))
                 .replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")))
        for width, focus_detail in ((1440, False), (390, True)):
            with self.subTest(width=width, focus_detail=focus_detail):
                probe = steps.replace("VIEWPORT_WIDTH", str(width)).replace("FOCUS_DETAIL", json.dumps(focus_detail))
                self.browser_action_sequence(probe, markup=initial,
                                             add_item=False, reduced_motion=True, window_size=(width, 900))

    def test_bad_records_leave_valid_rows_and_nav_news(self) -> None:
        good = self.add("Valid item")
        bad = self.add("Invalid item")
        path = the_list.folder(MORTY.id) / f"{bad.id}.md"
        _ = path.write_text(path.read_text().replace('state: "Working"', 'state: "bad"'))
        errors = io.StringIO()
        with redirect_stderr(errors):
            body = self.render_card_fixture(self.root / "reviews").decode()
            news = list_page.waiting_updates(console.NewsRequest(self.root))
        self.assertIn('<strong>Valid item</strong>', body)
        self.assertNotIn('<strong>Invalid item</strong>', body)
        self.assertEqual(news, frozenset({f"{MORTY.id}/{good.id}/{NOW.isoformat()}"}))
        self.assertEqual(len(errors.getvalue().splitlines()), 2)

    def test_nav_marks_new_update_times_and_keeps_read_operations_out_of_the_page(self) -> None:
        pages = tuple(page for page in console.read_pages() if page.identity == "studio")
        root = self.root / "reviews"
        self.assertEqual(studio_page.page_url(), '/console/studio.html')
        self.assertEqual(console.news(root, pages, "changes"), ())
        item = self.add("Unread item")
        self.assertEqual(console.news(root, pages, "changes"), ("studio",))
        self.assertEqual(console.news(root, pages, "studio"), ())
        self.assertEqual(console.news(root, pages, "changes"), ())
        with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "A new result arrived."}, source="morty")
        self.assertEqual(console.news(root, pages, "changes"), ("studio",))
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        self.assertEqual(console.news(root, pages, "changes"), ())

    def test_studio_news_keeps_the_seen_list_updates(self) -> None:
        root = self.root / "reviews"
        studio, = (page for page in console.read_pages() if page.identity == "studio")
        old = replace(studio, identity="list", destination=console.AvailablePage(list_page.PAGE_PATH))
        seen = self.add("Update seen on the List")
        self.assertEqual(console.news(root, (old,), "list"), ())
        unread = self.add("Update added after the last List visit")
        self.assertEqual(console.news(root, (studio,), "review"), ("studio",))
        saved = change_page.console_folder(root) / console.SEEN_NAME
        self.assertEqual(json.loads(saved.read_text()), {"studio": [f"{MORTY.id}/{seen.id}/{NOW.isoformat()}"]})
        self.assertEqual(console.news(root, (studio,), "studio"), ())
        self.assertIn(unread.id, saved.read_text())
        self.assertEqual(console.news(root, (studio,), "review"), ())

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unread_excludes_legacy_closed_records(self) -> None:
        open_item = self.add("Open with an unread update", number=1)
        closed = self.add("Closed with a stored unread time", number=2)
        _ = the_list.close(MORTY.id, closed.id, "The report is retired.", source="nate")
        _ = the_list.mark_read(MORTY.id, closed.id, source="nate")
        path = the_list.folder(MORTY.id) / f"{closed.id}.md"
        field = f'unread_since: {json.dumps(NOW.isoformat())}\n'
        stored = path.read_text().replace('unread_since: ""\n', field, 1)
        self.assertIn(field, stored)
        _ = path.write_text(stored)
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        probe = '''<script>
const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
const chip=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')];
check(chip('all').querySelector('b').textContent==='2' && chip('closed').querySelector('b').textContent==='1',
 'All and Closed count the closed item.');
check(chip('needs-me').querySelector('b').textContent==='0','The stored unread time does not count under Needs me.');
check(visible().map(row=>row.dataset.number).join() === '1','The first paint shows only the open row.');
check(document.querySelector('[data-list-count]').textContent.endsWith(' need you'),'the page total has no unread count');
const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>'''
        self.browser_actions(markup, "", probe)
        self.assertEqual(list_page.waiting_updates(console.NewsRequest(self.root)),
                         frozenset({f"{MORTY.id}/{open_item.id}/{NOW.isoformat()}"}))
        self.assertEqual(list_page.saved_action_state(MORTY.id, closed.id)["unread"], "false")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_status_counts_partition_all_items(self) -> None:
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state")}))
        # Numbers 6 and 14 held the Done state before item 941 folded it into Closed.
        states, marks = the_list.ItemState, the_list.ItemMark
        cases = ((1, states.NEW, the_list.NO_ITEM_MARKS), (2, states.WORKING, the_list.NO_ITEM_MARKS),
                 (3, states.WORKING, frozenset({marks.BLOCKED})),
                 (4, states.WORKING, frozenset({marks.NEEDS_ME})), (5, states.DELIVERED, the_list.NO_ITEM_MARKS),
                 (7, states.WORKING, frozenset({marks.PAUSED})), (8, states.CLOSED, the_list.NO_ITEM_MARKS))
        for offset in (0, 8):
            for base, state, item_marks in cases:
                number = base + offset
                closed = state is states.CLOSED
                item = self.add(f"Check {state.value}", states.WORKING if closed else state,
                                marks=item_marks, number=number)
                if offset:
                    _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="nate")
                if closed:
                    _ = the_list.close(MORTY.id, item.id, "The work is complete.", source="nate")
                elif number in (2, 5, 7, 10, 12, 14):
                    _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        bob = replace(DWIGHT, name="bob", id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())))
        moved = replace(DWIGHT, current_session=staff.StaffId(str(uuid4())))
        for number, state in ((17, the_list.ItemState.DELIVERED), (18, the_list.ItemState.WORKING),
                              (19, the_list.ItemState.WORKING), (20, the_list.ItemState.WORKING)):
            item = self.add("Check the question result", state, number=number,
                            marks=frozenset({marks.BLOCKED}) if number == 20 else the_list.NO_ITEM_MARKS)
            if number == 17:
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
            if number == 18:
                item = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="nate")
            outcome = question_outcome("refused", "Producer offline") if number == 19 else question_outcome()
            with patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")) as place:
                delivery = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check passed?")), status)
            if number == 17:
                place.assert_called_once_with(DWIGHT.current_session)
                _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
                    row.to_json() for row in (MORTY, moved, bob, OWNER, OTHER)]}))
                _ = the_list.update(MORTY.id, item.id, {"producer": bob.id}, source="morty")
                _ = the_list.mark_read(MORTY.id, item.id, source="nate")
            else:
                place.assert_not_called()
            with (patch.object(unrouted_alert, "message_outcome", return_value=outcome) as send,
                  patch.object(change_page, "send_to_staff", return_value=None)):
                list_page.deliver(delivery)
            if number == 17:
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], f"session:{moved.current_session}")
                self.assertEqual(the_list.load(MORTY.id, item.id).questions[0].recipient, DWIGHT.id)
            if number in (18, 19):
                _ = the_list.update(MORTY.id, item.id, {"latest_status": "A new check passed."}, source="morty")
            if number == 20:
                with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1",
                                                    "--text", "The gate passed."]), 0)
        parked_answer = self.add("Park the answered item", number=21)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            list_page.deliver(list_page.submit(root, urlencode(self.fields(parked_answer, "question", words="Did it pass?"))))
            self.assertEqual(the_list.main(["answer", parked_answer.id, "--question", "Q1", "--text", "It passed."]), 0)
        answered = the_list.load(MORTY.id, parked_answer.id)
        _ = list_page.submit(root, urlencode(self.fields(answered, "park", until=(NOW + timedelta(days=1)).isoformat())))
        for number in (22, 23):
            _ = the_list.add(MORTY.id, f"Check scheduled item {number}", owner=OWNER.id, source="nate",
                             number=number, changes={
                                 "state": the_list.ItemState.SCHEDULED,
                                 "schedule": the_list.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
                             })
        _ = the_list.mark_read(MORTY.id, "L23", source="nate")
        markup = self.render_card_fixture(root, status=status, include_counts=False).decode()
        controls = markup.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
        # A park at or after the answer reads the answer and puts item 21 in Parked.
        self.assertEqual(re.findall(r'data-filter-count="(\d+)"', controls), ["21", "3", "1", "1", "0", "3", "1", "1", "1", "1", "2", "7"])
        probe = '''<script>
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
// List 1037: the Question and Answering chips hide while they hold no item.
const chips=[...document.querySelectorAll('[data-filter-row="show"] button:not([hidden])')];
const chip=name=>chips.find(button=>button.dataset.filterValue===name);
const total=document.querySelector('[data-list-count]');
// The static page cannot read the Closed rows, so All and Closed count items 8 and 16 and show no row for them.
const entries=[
 ['all',[1,2,3,4,5,7,9,10,11,12,13,15,17,18,19,20,21,22,23],21],
 ['new',[1,22,23],3],['working',[2],1],['needs-me',[4],1],['answering',[17,18,19],3],['answered',[20],1],
 ['blocked',[3],1],['paused',[7],1],['delivered',[5],1],['closed',[],2],['parked',[9,10,11,12,13,15,21],7],
];
const count=button=>Number(button.dataset.filterCount);
const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')]
 .map(row=>Number(row.dataset.number)).sort((a,b)=>a-b);
check(count(chips[0])===chips.slice(1).reduce((sum,button)=>sum+count(button),0),
 'The status counts sum to All.');
check(total.textContent.endsWith(' · '+(count(chip('needs-me'))+count(chip('answered')))+' need you'),
 'The total adds the Needs me and Answered counts and has no unread count.');
entries.forEach(([name,shown,counted],index)=>{
 const button=chips[index];
 button.click();
 check(button.dataset.filterValue===name && count(button)===counted && visible().join()===shown.join(),
  name+' counts and shows its items.');
});
const row=number=>document.querySelector('[data-number="'+number+'"]');
const pills=number=>[...row(number).querySelectorAll('.list-row [data-label="State"] .list-state')]
 .map(pill=>pill.textContent).join();
chip('all').click();
check(row(3).dataset.state==='Working' && pills(3)==='Blocked',
 'The row shows Blocked and keeps its saved state.');
check(pills(4)==='Working,Needs me','Needs me shows beside the Working state.');
const answerMarks=[...row(20).querySelectorAll('.list-row [data-label="State"] [data-new-answer]')];
check(row(20).dataset.state==='Working' && pills(20)==='Blocked' &&
 answerMarks.length===1 && answerMarks[0].textContent==='New answer',
 'The Answered item shows Blocked and one New answer mark. Its saved state stays Working.');
const expand=number=>row(number).querySelector('.list-toggle').click();
const detail=number=>(recordIsOpen(row(number)) ? recordDetails(row(number)) : null);
const paused=row(7);
check(paused.dataset.state==='Working' && pills(7)==='Paused','The paused row shows one Paused pill.');
chip('paused').click();
expand(7);
check(!paused.hidden && detail(7) && pills(7)==='Paused','The open item shows one Paused pill.');
chip('answering').click();
expand(17);
check(!row(17).hidden && detail(17)?.querySelector('[data-waiting-note]')?.textContent==='dwight will answer.',
 'Answering shows the saved recipient in the waiting note.');
const producerChips=document.querySelector('[data-filter-row="producer"]');
producerChips.querySelector('[data-filter-value="staff:'+row(17).dataset.producer+'"]').click();
check(count(chip('answering'))===1 && visible().join()==='17','Answering counts the selected producer’s items.');
producerChips.querySelector('[data-filter-value="all"]').click();
chip('answering').click();
expand(19);
check(!row(19).hidden && detail(19)?.textContent.includes('Which check passed?') &&
 !detail(19).querySelector('[data-question-delivery-failed]'),
 'Answering shows the question with no delivery warning.');
expand(18);
const waitingPanel=detail(18);
check(!row(18).hidden && waitingPanel?.querySelector('[data-waiting-note]') &&
 waitingPanel.querySelector('[data-parked-detail]').getClientRects().length &&
 waitingPanel.querySelector('[value="unpark"]').getClientRects().length &&
 !row(18).querySelector('[data-parked-note]').getClientRects().length,
 'The parked item shows one parking note, the waiting note, and Unpark in its panel.');
chip('answered').click();
expand(20);
const answer=detail(20)?.querySelector('.list-panel [data-question="Q1"]');
check(!row(20).hidden && row(20).dataset.unread==='true' &&
 answer?.textContent.includes('The gate passed.') && answer.querySelector('.question-unread') &&
 !detail(20).querySelector('[data-log-index="Q1-answered"]'),
 'Answered shows the work item with its unread answer in the panel.');
const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>'''
        self.browser_actions(markup, "", probe)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_unread_answers_take_priority_over_both_park_kinds(self) -> None:
        root = self.root / "reviews"
        parking = (NOW + timedelta(days=7), the_list.ParkUntilDelivered.DELIVERED)
        items = [the_list.park(MORTY.id, self.add("Check the parked item", number=number).id, until, source="nate")
                 for number, until in enumerate(parking, start=1)]
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            for item in items:
                list_page.deliver(list_page.submit(root, urlencode(self.fields(item, "question", words="Did it pass?"))))
            initial = self.render_card_fixture(root, include_counts=False).decode()
            for item in items:
                self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "It passed."]), 0)

        def check_counts(page: str, answered: int, answering: int, parked: int) -> None:
            controls = page.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
            self.assertEqual(re.findall(r'data-filter-count="(\d+)"', controls),
                             ["2", "0", "0", "0", "0", str(answering), str(answered), "0", "0", "0", "0", str(parked)])

        check_counts(initial, 0, 2, 0)
        answered = self.render_card_fixture(root, include_counts=False).decode()
        check_counts(answered, 2, 0, 0)
        self.assertEqual(without_scripts(answered).count('<small data-new-answer>New answer</small>'), 2)
        news = list_page.waiting_updates(console.NewsRequest(root))
        self.assertEqual({key.rsplit('/', 1)[0] for key in news}, {f'{MORTY.id}/{item.id}' for item in items})
        read_responses: list[list_page.SavedActionState] = []
        for item, until in zip(items, parking, strict=True):
            current = the_list.load(MORTY.id, item.id)
            self.assertEqual(current.parked_until, until)
            _, state = list_page.save_action(root, urlencode(self.fields(current, "read")), include_detail=True)
            assert state is not None
            read_responses.append(state)
            self.assertEqual((state.get("unread_answer"), state["parked"]), ("false", "true"))
            self.assertEqual(the_list.load(MORTY.id, item.id).parked_until, until)
        self.assertFalse(list_page.waiting_updates(console.NewsRequest(root)))
        check_counts(self.render_card_fixture(root, include_counts=False).decode(), 0, 0, 2)

        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const count=chip=>document.getElementById('filter-show-'+chip).dataset.filterCount;
 const receipts=READ_RESPONSES;
 const parkNote=number=>item(number).querySelector('[data-parked-note]').textContent;
 const parks=[parkNote(1),parkNote(2)];
 check(count('answering')==='2' && count('parked')==='0','Both questions start in Answering.');
 refreshMarkup=ANSWERED_PAGE;
 document.dispatchEvent(new Event('visibilitychange'));
 await flush();
 show('answered');
 check(!item(1).hidden && !item(2).hidden && count('answered')==='2' && count('parked')==='0',
  'Answered shows both unread answers.');
 refreshMarkup=undefined;
 for(const number of [1,2]){
  if(!recordIsOpen(item(number))) item(number).querySelector('.list-toggle').click();
  const detail=recordDetails(item(number));
  check(detail.querySelector('.question-unread')?.textContent==='Unread','The answer is unread.');
  check(item(number).querySelector('[data-new-answer]')?.textContent==='New answer','The row marks the new answer.');
  submit('read',detail.querySelector('[data-feedback-form]'));
  finishPost(receipts[number-1]);
  await flush();
  check(item(number).hidden && count('answered')===String(2-number) && count('parked')===String(number),
   'Mark read returns the item to the Parked count.');
  check(parkNote(number)===parks[number-1],'Mark read keeps the original parking condition.');
  check(!item(number).querySelector('[data-new-answer]'),'Mark read removes the mark from the row.');
 }
 show('parked');
 check(!item(1).hidden && !item(2).hidden,'Both items appear in Parked after Mark read.');
'''.replace('READ_RESPONSES', json.dumps(read_responses).replace('<', r'\u003c')).replace(
            'ANSWERED_PAGE', json.dumps(answered).replace('<', r'\u003c'))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_parking_clears_existing_answers_and_keeps_newer_answers(self) -> None:
        root = self.root / "reviews"
        items = [self.add("Check the answer") for _ in range(2)]
        choices = ("delivered", "2026-12-03")

        def answer(question: str) -> None:
            for item in items:
                current = the_list.load(MORTY.id, item.id)
                list_page.deliver(list_page.submit(root, urlencode(self.fields(current, "question", words="Is it ready?"))))
                self.assertEqual(the_list.main(["answer", item.id, "--question", question, "--text", "Yes."]), 0)

        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            answer("Q1")
            initial = self.render_card_fixture(root, include_counts=False).decode()
            requests = [urlencode(self.fields(the_list.load(MORTY.id, item.id), "park", until=choice))
                        for item, choice in zip(items, choices, strict=True)]
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
                states = [list_page.save_action(root, fields, include_detail=True)[1] for fields in requests]
            for state in states:
                assert state is not None
                self.assertEqual((state["parked"], state.get("unread_answer")), ("true", "false"))
            parked = without_scripts(self.render_card_fixture(root, include_counts=False).decode())
            controls = parked.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
            self.assertEqual(re.findall(r'data-filter-count="(\d+)"', controls), ["2", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "2"])
            self.assertNotIn('<small data-new-answer>New answer</small>', parked)
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                answer("Q2")
            answered = self.render_card_fixture(root, include_counts=False).decode()

        for item, fields, choice in zip(items, requests, choices, strict=True):
            _ = list_page.submit(root, fields)
            saved = the_list.load(MORTY.id, item.id)
            self.assertEqual(the_list.unread_answer_ids(saved), {"Q2"})
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=3)):
                _ = list_page.submit(root, urlencode(self.fields(saved, "park", until=choice)))
            parked_again = the_list.load(MORTY.id, item.id)
            self.assertEqual(parked_again.parked_until, saved.parked_until)
            self.assertEqual(the_list.unread_answer_ids(parked_again), set())

        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const count=chip=>document.getElementById('filter-show-'+chip).dataset.filterCount;
 const states=PARK_STATES,choices=PARK_CHOICES;
 show('answered');
 for(const number of [1,2]){
  const row=item(number);
  check(!row.hidden && row.querySelector('[data-new-answer]'),'Answered shows the first answer.');
  if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
  const form=recordDetails(row).querySelector('[data-feedback-form]');
  if(number===1) submit('park-until-delivered',form);
  else {form.elements.until.value=choices[number-1];submit('park',form);}
  check(requests.at(-1).get('until')===choices[number-1],'The form posts the selected park.');
  finishPost(states[number-1]);await flush();
  check(row.hidden && !row.querySelector('[data-new-answer]'),'Park removes the answer mark and hides the row.');
  check(count('answered')===String(2-number) && count('parked')===String(number),'Park updates both chip counts.');
 }
 show('parked');
 check(!item(1).hidden && !item(2).hidden,'Both parked items appear in Parked.');
 refreshMarkup=ANSWERED_PAGE;
 document.dispatchEvent(new Event('visibilitychange'));await flush();
 show('answered');
 check([1,2].every(number=>!item(number).hidden && item(number).querySelector('[data-new-answer]')),
  'Newer answers return both items to Answered.');
 check(count('answered')==='2' && count('parked')==='0','Newer answers update both chip counts.');
'''.replace('PARK_STATES', json.dumps(states).replace('<', r'\u003c')).replace(
            'PARK_CHOICES', json.dumps(choices)).replace('ANSWERED_PAGE', json.dumps(answered).replace('<', r'\u003c'))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_loads_deferred_counts_after_the_list(self) -> None:
        item = self.add("Show this row first")
        item = the_list.link(MORTY.id, item.id, ("sdlc/C1",), source="morty")
        entry = f"{MORTY.id}/{item.id}"
        template = (f'<template data-list-review-key="{entry}" data-list-review-version="{list_page.review_version(item)}">'
                    '<span data-list-review-summary>1 change for you</span>'
                    '<div data-list-review-links><a href="/console/?page=review">sdlc/C1</a></div></template>')
        counts = '<aside class="list-counts"><a href="/console/?page=changes">2 changes</a></aside>'
        change = review_items.ReviewItem("sdlc/C1", "sdlc/C1", review_items.ReviewType.CHANGE,
            OWNER.id, OWNER.id, "Check the change", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(NOW, NOW), (), (), review_items.ProposalLedgerSource(self.root / "review.md"))
        published: list_page.ReviewRecords = {change.key: change}
        partial: list_page.ReviewRecords = {}
        for lookup, query, response, expected in (
            (published, list_page.COUNTS_QUERY, counts, ""),
            (partial, list_page.COUNTS_AND_LINKS_QUERY, counts + template, "1 change for you"),
            (list_page.LinkedReviewRead.AFTER_RENDER, list_page.COUNTS_AND_LINKS_QUERY,
             counts + '<template data-list-review-read-error></template>', list_page.REVIEW_UNAVAILABLE),
        ):
            with self.subTest(query=query, expected=expected), patch.object(list_page, "counts_strip",
                    side_effect=AssertionError("The List read the counts.")):
                markup = self.render_card_fixture(self.root / "reviews", defer_counts=True, review_records=lookup).decode()
                self.assertIn("Show this row first", markup)
                self.assertEqual("Checking linked reviews…" in markup, bool(expected))
                setup = """<script>
let countRequests=[],sendCounts;
window.fetch=async (url,options)=>{
 countRequests.push([url,options.cache]);
 return new Promise(resolve=>{sendCounts=()=>resolve({headers:new Headers(),ok:true,text:async()=>MARKUP});});
};
</script>""".replace("MARKUP", json.dumps(response))
                probe = """
<script>
(async()=>{
 const footer=document.querySelector('[data-list-counts-url]');
 const failures=[];
 const open=EXPECTED==='1 change for you';
 const row=document.querySelector('[data-list-item]');
 if(open) row.querySelector('.list-toggle').click();
 const detail=recordDetails(row);
 const words=detail.querySelector('[data-feedback-form] textarea');
 if(open){words.value='Keep these words.';words.dispatchEvent(new Event('input'));}
 sendCounts();
 if(!footer.firstChild) await new Promise(resolve=>{
  const observer=new MutationObserver(()=>{observer.disconnect();resolve();});
  observer.observe(footer,{childList:true});
 });
 if(countRequests.length!==1 || countRequests[0].join()!==REQUEST)
  failures.push('The footer uses one independent request.');
 if(!document.querySelector('[data-list-item]') || footer.querySelector('a')?.textContent!=='2 changes')
  failures.push('The counts appear without replacing the List rows.');
 if(open && (document.querySelector('[data-list-review-summary]')?.textContent!=='1 change for you' ||
  detail.querySelector('[data-list-review-links] a')?.textContent!=='sdlc/C1' ||
  detail.querySelector('[data-feedback-form] textarea')!==words || words.value!=='Keep these words.'))
  failures.push('The response fills the linked summary and details and keeps the draft.');
 const result=document.createElement('p');
 result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>""".replace("REQUEST", json.dumps(f"{studio_page.PAGE_PATH}?{query},no-store")).replace(
                    "EXPECTED", json.dumps(expected))
                self.browser_actions(markup, setup, probe)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_updates_other_page_counts_with_a_row_open(self) -> None:
        _ = self.add("Keep this row open")
        markup = self.render_card_fixture(self.root / "reviews", defer_counts=True, review_records={}).decode()
        markup = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', markup, count=1)
        setup = r'''<script>
const snapshot=SNAPSHOT;
let countRequests=0,countMarkup='<aside class="list-counts">2 changes</aside>',countStatus=200;
window.fetch=async url=>{
 if(new URL(url,location.href).searchParams.has('counts')){
  countRequests++;
  return {ok:countStatus===200,text:async()=>countMarkup};
 }
 return {ok:true,text:async()=>snapshot};
};
</script>'''.replace('SNAPSHOT', json.dumps(markup).replace('<', r'\u003c'))
        probe = '''<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const flush=()=>new Promise(resolve=>setTimeout(resolve,0));
 const refresh=async()=>{document.dispatchEvent(new Event('visibilitychange'));await flush();};
 const row=()=>document.querySelector('[data-list-item]');
 const counts=()=>document.querySelector('[data-list-counts-url]').textContent;
 try{
  await flush();
  check(counts()==='2 changes' && countRequests===1,'The initial counts load.');
  row().querySelector('.list-toggle').click();
  countMarkup='<aside class="list-counts">3 changes</aside>';
  await refresh();
  check(countRequests===2 && counts()==='3 changes' && recordIsOpen(row()),
   'The refresh applies the new counts and keeps the row open.');
  await refresh();
  check(countRequests===3 && counts()==='3 changes','The next refresh also requests counts.');
  countStatus=503;
  await refresh();
  check(countRequests===4 && counts()==='3 changes','A failed read keeps the last counts.');
  countStatus=200;
  countMarkup='';
  await refresh();
  check(countRequests===5 && counts()==='' && recordIsOpen(row()),'An empty successful read clears the open row footer.');
  row().querySelector('.list-toggle').click();
  await flush();
  check(!recordIsOpen(row()) && counts()==='' && countRequests===5,'Collapsing the row keeps the footer clear.');
  countMarkup='<aside class="list-counts">1 change</aside>';
  await refresh();
  check(counts()==='1 change' && countRequests===6,'A closed row shows fresh counts immediately.');
  countMarkup='';
  await refresh();
  check(counts()==='' && countRequests===7,'A successful empty response clears the footer when the row is closed.');
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
})();
</script>'''
        self.browser_actions(markup, setup, probe, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_keeps_the_follow_up_request_and_retries_after_timeout(self) -> None:
        settings = conf.path("review_links")
        _ = settings.write_text(settings.read_text().replace(
            "page_request_timeout_seconds=15\n", "page_request_timeout_seconds=4\n"))
        root = self.root / "reviews"
        changed = self.add("Keep the changed row usable")
        counts_only = self.render_card_fixture(root, defer_counts=True, review_records={}).decode()
        stable = self.add("Keep the unchanged row usable")
        changed = the_list.link(MORTY.id, changed.id, ("sdlc/C1",), source="morty")
        stable = the_list.link(MORTY.id, stable.id, ("sdlc/C2",), source="morty")
        markup = self.render_card_fixture(root, defer_counts=True,
                                  review_records=list_page.LinkedReviewRead.AFTER_RENDER).decode()
        renewed = the_list.update(MORTY.id, changed.id, {"title": "Show the new title"}, source="morty")
        refreshed = self.render_card_fixture(root, defer_counts=True,
                                     review_records=list_page.LinkedReviewRead.AFTER_RENDER).decode()

        def update(item: the_list.ListItem, label: str) -> str:
            return (f'<template data-list-review-key="{MORTY.id}/{item.id}"'
                    + f' data-list-review-version="{list_page.review_version(item)}">'
                    + f'<span data-list-review-summary>{label}</span></template>')

        first_updates = update(changed, "Old review status") + update(stable, "Unchanged review status")
        current_updates = update(renewed, "Current review status") + update(stable, "Unchanged review status")
        setup = """<script>
const requests=[],deadlines=new Map();
let page=INITIAL_PAGE;
AbortSignal.timeout=milliseconds=>{
 const timer=new AbortController();
 deadlines.set(timer.signal,{milliseconds,timer});
 return timer.signal;
};
window.fetch=(url,options)=>{
 if(!String(url).includes('?counts=')) return Promise.resolve(new Response(page));
 return new Promise((resolve,reject)=>{
  const request={url,signal:options.signal,finish:markup=>resolve({headers:new Headers(),ok:true,text:()=>Promise.resolve(markup)})};
  requests.push(request);
  request.signal.addEventListener('abort',()=>reject(request.signal.reason));
 });
};
</script>""".replace("INITIAL_PAGE", json.dumps(markup).replace("</", "<\\/"))
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const summary=number=>document.querySelector('[data-number="'+number+'"] [data-list-review-summary]');
 const footer=()=>document.querySelector('[data-list-counts-url]');
 const refresh=()=>{
  const list=document.querySelector('[data-list]');
  const replaced=changed(list.parentElement);
  document.dispatchEvent(new Event('visibilitychange'));
  return replaced;
 };
 const changed=node=>new Promise(resolve=>{
  const observer=new MutationObserver(()=>{observer.disconnect();resolve();});
  observer.observe(node,{childList:true});
 });
 const first=requests[0];
 await refresh();
 page=UPDATED_PAGE;
 await refresh();
 check(requests.length===1 && !first.signal.aborted,'Refreshes keep the active request until it completes.');
 first.finish('<aside>First counts</aside>'+FIRST_UPDATES);
 await new Promise(resolve=>setTimeout(resolve,0));
 check(footer().textContent==='' && summary(2).textContent==='Checking linked reviews…',
  'The old response changes neither the footer nor an unchanged linked row.');
 check(summary(1).textContent==='Checking linked reviews…',
  'The old response also skips the changed row.');
 check(requests.length===2,'The latest snapshot starts one follow-up without another refresh.');
 deadlines.get(requests[1].signal).timer.abort();
 for(let turn=0;turn<10;turn++) await new Promise(resolve=>setTimeout(resolve,0));
 check(summary(1).textContent==='Checking linked reviews…' && document.querySelector('.list-toggle').matches(':enabled'),
  'A timeout leaves the row usable and keeps it on Checking for the next read.');
 check(requests.length===2,'A timeout does not repeat the same request.');
 await refresh();
 const loaded=changed(footer());
 requests[2].finish('<aside>New counts</aside>'+CURRENT_UPDATES);
 await loaded;
 check(footer().textContent==='New counts' && summary(1).textContent==='Current review status',
  'The next refresh loads counts and status after a timeout.');
 page=COUNTS_ONLY_PAGE;
 await refresh();
 const counts=requests[3];
 check(counts.url.endsWith('?counts=1') && !summary(2),'The counts-only request starts before the new row appears.');
 await refresh();
 check(requests.length===4 && !counts.signal.aborted,'A refresh with the same rows keeps the active request.');
 counts.finish('<aside>Counts from the old snapshot</aside>');
 await new Promise(resolve=>setTimeout(resolve,0));
 check(footer().textContent==='New counts','The newer snapshot skips the old counts when the rows did not change.');
 check(requests.length===5 && requests[4].url.endsWith('?counts=1'),
  'The newer snapshot requests its own counts when the rows did not change.');
 page=UPDATED_PAGE;
 await refresh();
 check(summary(2).textContent==='Checking linked reviews…','The new linked row waits for current status.');
 requests[4].finish('<aside>Counts before linked status</aside>');
 await new Promise(resolve=>setTimeout(resolve,0));
 check(footer().textContent==='New counts' && requests.length===6 &&
  requests[5].url.endsWith('?counts=1&linked-reviews=1'),'The latest snapshot requests counts and linked status.');
 const links=requests[5];
 if(links){
  const statusLoaded=changed(summary(2));
  links.finish('<aside>Final counts</aside>'+CURRENT_UPDATES);
  await statusLoaded;
  check(summary(2).textContent==='Unchanged review status' && footer().textContent==='Final counts',
   'The follow-up fills the new row and the footer.');
 }
 check(requests.length===6 && [...deadlines.values()].every(deadline=>deadline.milliseconds===4000),
  'Each request uses the configured time limit.');
 const result=document.createElement('p');
 result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>""".replace("UPDATED_PAGE", json.dumps(refreshed).replace("</", "<\\/")).replace(
            "COUNTS_ONLY_PAGE", json.dumps(counts_only).replace("</", "<\\/")).replace(
            "FIRST_UPDATES", json.dumps(first_updates).replace("</", "<\\/")).replace(
            "CURRENT_UPDATES", json.dumps(current_updates).replace("</", "<\\/"))
        self.browser_actions(markup, setup, probe)

    def test_counts_show_only_rebuilds(self) -> None:
        """List 1096 (nate, 2026-12-01): the line under the List keeps only the rebuild notices."""
        _ = self.add("A valid List row")
        for machines, expected in (((), ""), (("mac",), "<b>1</b> rebuild"), (("mac", "natedev"), "<b>2</b> rebuilds")):
            with (self.subTest(machines=machines),
                  patch.object(rebuild_row, "read", return_value=rebuild_row.RebuildAnswer(machines, False)) as rebuilds):
                body = list_page.counts_strip()
                rebuilds.assert_called_once_with(conf.path("statusline"))
                if not expected:
                    self.assertEqual(body, "")
                    continue
                self.assertIn(expected + "</a>", body)
                link = '/console/' + console.place_query("rebuilds", "/console/rebuilds.html")
                self.assertIn(f'href="{html.escape(link, quote=True)}" target="_top"', body)
                page = self.render_card_fixture(self.root / "reviews").decode()
                self.assertIn('<strong>A valid List row</strong>', page)
                self.assertIn(expected + "</a>", page)
                for removed in ("change", "question", "proposal", "efficiency", "unrouted"):
                    self.assertNotIn(f"</b> {removed}", page)
        with patch.object(rebuild_row, "read", side_effect=OSError("Unavailable")):
            self.assertEqual(list_page.counts_strip(), "")
            self.assertIn('<strong>A valid List row</strong>', self.render_card_fixture(self.root / "reviews").decode())

    def test_studio_question_counts_match_a_cold_read_of_each_owner(self) -> None:
        folder = self.root / "shared-questions"
        folder.mkdir()
        owners: list[staff.StaffRow] = []
        for owner in (OWNER, OTHER):
            path = self.root / (owner.name + ".md")
            _ = path.write_text(f"# Production\n- **Proposals:** `{folder}`\n")
            owners.append(replace(owner, doc=staff.LiveDoc(local_machine(), path)))
        members = staff.StaffSnapshot(tuple(owners))
        identities = QuestionStaff(members, session_staff.MemberSources(()))

        def write(name: str, owner: staff.StaffId, *, status: str = "open") -> None:
            item = update_registration.OutstandingItem(since="2026-11-12T12:00", text=f"Check {name}",
                                                       question="Which check passed?", asked_by=MORTY.id)
            update_registration.write_question_record(
                update_registration.QuestionRecord(folder / f"{name}.md", owner, MORTY.id, item, status))

        def check(expected: dict[staff.StaffId, int]) -> None:
            with (patch.object(record_store, "read_header", wraps=record_store.read_header) as read,
                  patch.object(review_items, "apply_list_handoffs", wraps=review_items.apply_list_handoffs) as handoffs):
                self.assertEqual(review_items.question_counts_by_owner(tuple(owners), members), expected)
                paths = [path for call in read.call_args_list if (path := cast(Path, call.args[0])).parent == folder]
                self.assertCountEqual(paths, list(folder.glob("*.md")))
                handoffs.assert_called_once()
            self.assertEqual({owner.id: counts_row.question_counts(owner, user_zone(), identities, None)[0]
                              for owner in owners}, expected)

        write("legacy", staff.StaffId(""))
        write("owned", OWNER.id)
        check({OWNER.id: 2, OTHER.id: 1})
        write("owned", OWNER.id, status="closed")
        check({OWNER.id: 1, OTHER.id: 1})

    def test_unpark_retry_uses_the_saved_list_page_notice(self) -> None:
        root = self.root / "reviews"
        item = self.add("Unpark this item", number=106)
        parked = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        fields = self.fields(parked, "unpark")
        message = "List page: nate unparked item 106."
        notice = the_list.PageItemNotice(fields["request"], message, "unpark")
        _ = the_list.unpark(MORTY.id, item.id, source=the_list.PAGE_SOURCE, notice=notice)
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
            self.assertEqual(send.call_args.args[2], message)

    def test_studio_unpause_resets_the_eta_and_sends_one_producer_notice(self) -> None:
        root = self.root / "reviews"
        for unread in (True, False):
            with self.subTest(unread=unread):
                item = self.add("Resume the work")
                paused = the_list.update(MORTY.id, item.id, {"eta": NOW + timedelta(days=1),
                                         "marks": frozenset({the_list.ItemMark.PAUSED})}, source="morty")
                if not unread:
                    paused = the_list.mark_read(MORTY.id, item.id, source="nate")
                self.assertEqual(isinstance(paused.unread_since, datetime), unread)
                body = self.render_card_fixture(root, include_counts=False).decode()
                self.assertIn('<button name="action" value="unpause">Unpause</button>', body)
                request = urlencode(self.fields(paused, "unpause"))
                with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
                    submission, state = list_page.save_action(root, request, include_detail=True,
                                                              review_records={})
                self.assertIsInstance(submission, review_actions.StudioNoticeDelivery)
                assert state is not None
                self.assertEqual(state.get("eta_short"), "No ETA yet")
                self.assertEqual(state["item_state"], "Working")
                self.assertEqual(state.get("item_marks"), "[]")
                self.assertNotIn('value="unpause"', state.get("detail_html", ""))
                self.assertEqual(list_page.submit(root, request), submission)
                with patch.object(change_page, "send_with_retries", return_value=[]) as send:
                    list_page.deliver(submission)
                    list_page.deliver(list_page.submit(root, request))
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1], (item.producer,))
                saved = the_list.load(MORTY.id, item.id)
                [notice] = the_list.feedback_requests(saved).values()
                self.assertEqual(notice.state, "sent")
                self.assertEqual((saved.eta, saved.marks), (the_list.EtaStatus.NO_ETA_YET, set()))
                self.assertNotIsInstance(saved.unread_since, datetime)
                self.assertEqual(sum(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log)
                                 - sum(isinstance(entry.what, the_list.MarkedRead) for entry in paused.log), int(unread))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_unpause_sends_the_box_words_to_the_producer(self) -> None:
        item = self.add("Resume the work", number=1, marks=frozenset({the_list.ItemMark.PAUSED}))
        _ = staff.set_producer_top_item(item.producer, staff.TopItem(item.number))
        with (patch.object(change_page, "send_with_retries", return_value=[]) as send,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const item=row(1), detail=await openRow(item);
 const form=detail.querySelector('[data-feedback-form]');
 form.elements.words.value='Check the new layout.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="unpause"]').click();
 await until(()=>item.dataset.marks==='[]' && item.querySelector('.list-eta-text').textContent==='No ETA yet');
 const band=document.querySelector('[data-top-band^="staff:"] .list-top-meta');
 check(band.querySelector('.list-state').textContent==='Working','The top band shows the current state.');
 check(band.querySelector('small').textContent==='ETA No ETA yet','The top band shows the current ETA.');
""")
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], (item.producer,))
        self.assertIn("Nate's words:\nCheck the new layout.", cast(str, send.call_args.args[2]))
        saved = the_list.load(MORTY.id, item.id)
        [notice] = the_list.feedback_requests(saved).values()
        self.assertEqual((notice.form_words, notice.state), ("Check the new layout.", "sent"))

    def test_mark_read_notice_goes_to_its_saved_producer_after_a_producer_move(self) -> None:
        root = self.root / "reviews"
        item, fields = self.waiting_dwight_item()
        _ = list_page.submit(root, urlencode(fields))
        moved = the_list.move_open_producer(MORTY.id, item.id, DWIGHT.id, MORTY.id, source="morty")
        self.assertEqual(moved.producer, MORTY.id)
        log = self.render_card_fixture(root, include_counts=False).decode().split('<ol class="list-log">', 1)[1]
        self.assertIn("Feedback for dwight", without_role_colors(log.split("</ol>", 1)[0]))
        with patch.object(change_page, "send_to_staff") as send:
            list_page.recover_pending(self.root / "reviews")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], DWIGHT.id)

    def test_mark_read_alert_leaves_out_the_producer_and_keeps_morty(self) -> None:
        item, fields = self.waiting_dwight_item()
        delivery = list_page.submit(self.root / "reviews", urlencode(fields))
        with (patch.object(change_page, "send_with_retries",
                           return_value=[change_page.DeliveryFailure(DWIGHT.id, "offline")]),
              patch.object(change_page, "staff_showrunner", return_value=(DWIGHT, MORTY)),
              patch.object(change_page, "send_to_staff", return_value=None) as alert):
            list_page.deliver(delivery)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], MORTY.id)
        feedback = the_list.feedback_requests(the_list.load(MORTY.id, item.id))[fields["request"]]
        self.assertEqual((feedback.state, feedback.alerted_to), ("alerted", "morty"))
        markup = without_role_colors(self.render_card_fixture(self.root / "reviews", include_counts=False).decode())
        self.assertIn("Feedback could not reach dwight", markup)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            list_page.recover_pending(self.root / "reviews")
            list_page.recover_pending(self.root / "reviews")
        send.assert_not_called()
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]], feedback)

    def test_unassigned_studio_notice_alerts_the_saved_recipients_team(self) -> None:
        item = self.add("Read the unassigned item", owner=the_list.UnassignedOwner.NATE)
        request = uuid4().hex
        _ = the_list.save_feedback(MORTY.id, item.id, the_list.PageFeedback(
            request, "Keep this result.", action="read", recipient=DWIGHT.id))
        status = change_page.DeliveryStatus(self.root / "reviews")
        notice = review_actions.StudioNoticeDelivery(MORTY.id, item.id, request, status)
        members = staff.StaffSnapshot((MORTY, OWNER, replace(DWIGHT, parent=staff.ReportsTo(OWNER.id))))
        _ = write_config_fixture(conf.path("review_links"), "delivery_tries=1\ndelivery_pause_seconds=0\n")
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(change_page, "send_to_staff", side_effect=[RuntimeError("Offline"), None]) as send):
            list_page.deliver(notice)
        failed, alert = send.call_args_list
        self.assertEqual(failed.args[0], DWIGHT.id)
        self.assertEqual(alert.args[0], OWNER.id)
        self.assertIn("Keep this result.", cast(str, alert.args[2]))
        saved = the_list.feedback_requests(the_list.load(MORTY.id, item.id))[request]
        self.assertEqual((saved.state, saved.alerted_to), ("alerted", OWNER.name))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_mark_read_moves_a_waiting_row_out_of_needs_me_in_place(self) -> None:
        root = self.root / "reviews"
        items = [self.add(f"Waiting result {number}", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=number)
                 for number in (1, 2)]
        initial = self.render_card_fixture(root, include_counts=False).decode()
        with patch.object(change_page, "send_to_staff"):
            _, state = list_page.save_action(root, urlencode(self.fields(items[0], "read")), include_detail=True)
        assert state is not None
        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const count=chip=>document.getElementById('filter-show-'+chip).dataset.filterCount;
 const pressed=chip=>document.getElementById('filter-show-'+chip).getAttribute('aria-pressed');
 show('needs-me');
 await finishRowMotion();
 check(!item(1).hidden && !item(2).hidden && count('needs-me')==='2','Both waiting rows start in Needs me.');
 if(!recordIsOpen(item(1))) item(1).querySelector('.list-toggle').click();
 const address=location.href,top=scrollY,otherTop=item(2).getBoundingClientRect().top;
 submit('read',recordDetails(item(1)).querySelector('[data-feedback-form]'));
 finishPost(READ_RESPONSE);
 await flush();
 await finishRowMotion();
 check(item(1).hidden && item(1).dataset.state==='Working','The read row leaves Needs me as Working.');
 check(count('needs-me')==='1' && count('working')==='1','The counts move the row from Needs me to Working.');
 check(pressed('needs-me')==='true' && !item(2).hidden,'Needs me stays selected with the other row.');
 check(scrollY===top,'The page keeps its scroll position.');
 check(location.href===address.replace(/&item=[^&]*/,''),'The address keeps its filters and releases only the item.');
 check(item(2).getBoundingClientRect().top<=otherTop,'The other row keeps its place or moves up.');
 show('working');
 await finishRowMotion();
 check(!item(1).hidden && item(1).querySelector('.list-state').textContent==='Working',
  'Working shows the read row with its new state.');
'''.replace('READ_RESPONSE', json.dumps(state).replace('<', r'<'))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True)

    def test_remove_retry_uses_the_saved_list_page_notice(self) -> None:
        root = self.root / "reviews"
        directory = images.images_root(root)

        def sweep() -> None:
            with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}), redirect_stdout(io.StringIO()):
                self.assertEqual(images.main(["clean-links", "--write"]), 0)

        item = self.add("Remove the duplicate")
        fields = self.fields(item, "remove", words="Keep the original.")
        message = f"List page: nate removed item {item.number}."
        notice = the_list.PageItemNotice(fields["request"], message, "remove", fields["words"])
        closed = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                 source=the_list.PAGE_SOURCE, notice=notice)
        with patch.object(change_page, "send_to_staff") as send:
            delivery = list_page.submit(root, urlencode(fields))
            self.assertEqual(the_list.load(MORTY.id, item.id), closed)
            list_page.deliver(delivery)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[2], message)

        with self.subTest(retry="legacy trimmed words after picture cleanup"):
            live, = self.register_picture_links("Keep this picture for the cleanup")
            item = self.add("Remove the picture report", evidence=f"See {live}.")
            words = "Check /console/images.html#image=abcdef123456"
            fields = self.fields(item, "remove", words=f"  {words}  ")
            notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
            _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                               source=the_list.PAGE_SOURCE, notice=notice)
            sweep()
            saved = the_list.load(MORTY.id, item.id)
            _ = list_page.submit(root, urlencode(fields))
            self.assertEqual(the_list.load(MORTY.id, item.id), saved)
            with self.assertRaisesRegex(the_list.ListError, "this request already has a different action or words"):
                _ = list_page.submit(root, urlencode({**fields, "words": "Check a different report."}))

            empty = images.images_root(root) / words.split("=")[-1]
            empty.mkdir()
            try:
                with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}),
                      self.assertRaisesRegex(picture_links.PictureWordsUnavailable, "Cannot check the picture links")):
                    _ = list_page.submit(root, urlencode(fields))
                self.assertEqual(the_list.load(MORTY.id, item.id), saved)
            finally:
                empty.rmdir()

        with self.subTest(retry="literal picture words and a live picture link"):
            link, = self.register_picture_links("Keep this picture")
            item = self.add("Remove the picture report")
            fields = self.fields(item, "remove", words=f"  Check {link}  ")
            notice = the_list.PageItemNotice(fields["request"], "Removed.", "remove", "Check (picture link)")
            closed = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                    source=the_list.PAGE_SOURCE, notice=notice)
            with self.assertRaisesRegex(the_list.ListError, "this request already has a different action or words"):
                _ = list_page.submit(root, urlencode(fields))
            self.assertEqual(the_list.load(MORTY.id, item.id), closed)

        for separator in (" and ", ""):
            with self.subTest(retry="delete only the second picture", separator=separator):
                first, second = self.register_picture_links("First picture", "Second picture")
                first_id, second_id = (link.split("=")[-1] for link in (first, second))
                if not separator:
                    second = "https://example.invalid" + second
                item = self.add("Remove the picture report")
                words = f"Check {first}{separator}{second}"
                fields = self.fields(item, "remove", words=f"  {words}  ")
                notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
                _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                   source=the_list.PAGE_SOURCE, notice=notice)
                shutil.rmtree(directory / second_id)
                sweep()
                if separator:
                    shutil.rmtree(directory / first_id)
                saved = the_list.load(MORTY.id, item.id)
                receipt = the_list.remove_receipt(saved, fields["request"])
                assert isinstance(receipt, the_list.PageFeedback)
                self.assertEqual(receipt.form_words, f"Check {first}{separator}(picture deleted)")
                _ = list_page.submit(root, urlencode(fields))
                self.assertEqual(the_list.load(MORTY.id, item.id), saved)

        with self.subTest(retry="the saved link names an intermediate replacement"):
            original, intermediate = self.register_picture_links("Picture", "Picture")
            intermediate_id = intermediate.split("=")[-1]
            item = self.add("Remove the replaced picture report")
            words = f"Check {original}"
            fields = self.fields(item, "remove", words=f"  {words}  ")
            notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
            _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                               source=the_list.PAGE_SOURCE, notice=notice)
            record = image_store.read_record(directory / intermediate_id)
            self.assertEqual(images.replace_older_copies(root, record), (original.split("=")[-1],))
            sweep()
            newest, = self.register_picture_links("Picture")
            # Record the next replacement after the sweep.
            answers = image_store.new_answers(record)
            answers["replaced_by"] = newest.split("=")[-1]
            image_store.write_answers(directory, answers)
            shutil.rmtree(directory / intermediate_id)
            saved = the_list.load(MORTY.id, item.id)
            receipt = the_list.remove_receipt(saved, fields["request"])
            assert isinstance(receipt, the_list.PageFeedback)
            self.assertEqual(receipt.form_words, f"Check {intermediate}")
            _ = list_page.submit(root, urlencode(fields))
            self.assertEqual(the_list.load(MORTY.id, item.id), saved)

        for layout in ("nested array", "object keys"):
            with self.subTest(retry="JSON words after picture cleanup", layout=layout):
                first, second = self.register_picture_links("First JSON picture", "Second JSON picture")
                words = (json.dumps(["Check", [first, [second]]]) if layout == "nested array"
                         else json.dumps([{first: "First region", second: "Second region"}]))
                item = self.add("Remove the JSON picture report")
                fields = self.fields(item, "remove", words=words)
                notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
                _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                   source=the_list.PAGE_SOURCE, notice=notice)
                for link in (first, second):
                    shutil.rmtree(directory / link.split("=")[-1])
                sweep()
                saved = the_list.load(MORTY.id, item.id)
                receipt = the_list.remove_receipt(saved, fields["request"])
                assert isinstance(receipt, the_list.PageFeedback)
                self.assertEqual(receipt.form_words, words.replace(first, "(picture deleted)").replace(
                    second, "(picture deleted)"))
                _ = list_page.submit(root, urlencode(fields))
                if layout == "object keys":
                    changed = words.replace("First region", "Different region")
                    with self.assertRaisesRegex(the_list.ListError, "this request already has a different action or words"):
                        _ = list_page.submit(root, urlencode({**fields, "words": changed}))
                self.assertEqual(the_list.load(MORTY.id, item.id), saved)

        for chain in ("invalid chain", "live replacement with unreadable answers"):
            with self.subTest(retry=chain):
                original, replacement = self.register_picture_links(chain, chain)
                old_id, new_id = (link.split("=")[-1] for link in (original, replacement))
                item = self.add("Remove the picture report")
                words = f"Check {original}"
                fields = self.fields(item, "remove", words=words)
                notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
                _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                   source=the_list.PAGE_SOURCE, notice=notice)
                if chain == "invalid chain":
                    answers = image_store.new_answers(image_store.read_record(directory / old_id))
                    answers["replaced_by"] = "invalid"
                    image_store.write_answers(directory, answers)
                    shutil.rmtree(directory / old_id)
                    sweep()
                    expected = "Check (picture deleted)"
                else:
                    newer = image_store.read_record(directory / new_id)
                    self.assertEqual(images.replace_older_copies(root, newer), (old_id,))
                    sweep()
                    image_store.write_answers(directory, image_store.new_answers(newer))
                    answer_file, = directory.glob(f"*{new_id}.json")
                    answer_file.unlink()
                    answer_file.mkdir()
                    expected = f"Check {replacement}"
                saved = the_list.load(MORTY.id, item.id)
                receipt = the_list.remove_receipt(saved, fields["request"])
                assert isinstance(receipt, the_list.PageFeedback)
                self.assertEqual(receipt.form_words, expected)
                _ = list_page.submit(root, urlencode(fields))
                self.assertEqual(the_list.load(MORTY.id, item.id), saved)

        for mismatch in ('form words', 'later JSON token'):
            with self.subTest(retry='different text with unreadable picture answers', mismatch=mismatch):
                link, = self.register_picture_links('Picture to delete')
                identity = link.split('=')[-1]
                item = self.add('Remove the picture report')
                fields = self.fields(item, 'remove')
                words = json.dumps([f'Check {link}', 'Keep the first report.'])
                notice = the_list.PageItemNotice(fields['request'], words, 'remove', 'Keep the first report.')
                closing_words = 'Removed by nate on the List page.'
                _ = the_list.close(MORTY.id, item.id, closing_words, source=the_list.PAGE_SOURCE, notice=notice)
                picture_folder = directory / identity
                record = image_store.read_record(picture_folder)
                image_store.write_answers(directory, image_store.new_answers(record))
                shutil.rmtree(picture_folder)
                sweep()
                saved = the_list.load(MORTY.id, item.id)
                answers, = directory.glob(f'*{identity}.json')
                answers.unlink()
                answers.mkdir()
                changed = (replace(notice, form_words='Keep a different report.') if mismatch == 'form words'
                           else replace(notice, words=words.replace('first report', 'different report')))
                with self.assertRaisesRegex(the_list.ListError, 'this request already has a different action or words'):
                    _ = the_list.close(MORTY.id, item.id, closing_words, source=the_list.PAGE_SOURCE, notice=changed)
                self.assertEqual(the_list.load(MORTY.id, item.id), saved)

    def test_list_adds_the_next_number_after_a_page_remove(self) -> None:
        first = self.add("Keep the first item", number=206)
        removed = self.add("Remove the highest item", number=207)
        root = self.root / "reviews"
        _ = list_page.submit(root, urlencode(self.fields(removed, "remove")))
        saved = the_list.load(MORTY.id, removed.id)
        self.assertEqual(saved.state, the_list.ItemState.CLOSED)
        self.assertEqual(saved.log[:-2], removed.log)
        self.assertEqual([entry.item.id for entry in list_page.records()], [first.id])
        self.assertEqual(the_list.load(MORTY.id, removed.id), saved)
        # The counter keeps the removed number used even when its file is gone.
        (the_list.folder(MORTY.id) / f"{removed.id}.md").unlink()
        self.assertEqual([self.add(f"Add item {number}").number for number in (208, 209)], [208, 209])

    def test_refused_remove_and_notice_write_failure_keep_the_item(self) -> None:
        item = self.add("Keep this item when Remove fails")
        root = self.root / "reviews"
        with patch.object(the_list, "close", side_effect=the_list.ListError("The fixture refuses this close.")):
            with self.assertRaisesRegex(the_list.ListError, "refuses this close"):
                _ = list_page.submit(root, urlencode(self.fields(item, "remove")))
        self.assertEqual(the_list.load(MORTY.id, item.id), item)
        with patch.object(the_list, "_save", side_effect=OSError("The fixture refuses this write.")):
            with self.assertRaises(OSError):
                _ = list_page.submit(root, urlencode(self.fields(item, "remove")))
        self.assertEqual(the_list.load(MORTY.id, item.id), item)

    def test_read_rejects_a_saved_park_request_and_its_retry_preserves_newer_updates(self) -> None:
        item = self.add("Keep each request with its action")
        root = self.root / "reviews"
        park = self.fields(item, "park", until="2026-12-03")
        _ = list_page.submit(root, urlencode(park))
        parked = the_list.load(MORTY.id, item.id)
        with self.assertRaisesRegex(the_list.ListError, "different action or words"):
            _ = list_page.submit(root, urlencode({**park, "action": "read"}))
        self.assertEqual(the_list.load(MORTY.id, item.id), parked)

        read = self.fields(parked, "read")
        _ = list_page.submit(root, urlencode(read))
        self.assertIs(the_list.load(MORTY.id, item.id).unread_since, the_list.NoTimestamp.UNSET)
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "Keep this newer update unread."}, source="morty")
        _ = list_page.submit(root, urlencode(read))
        self.assertEqual(the_list.load(MORTY.id, item.id), newer)
        for changed in ({"action": "remove"}, {"words": "Different words."}):
            with self.subTest(changed=changed), self.assertRaisesRegex(the_list.ListError, "different action or words"):
                _ = list_page.submit(root, urlencode({**read, **changed}))
        self.assertEqual(the_list.load(MORTY.id, item.id), newer)

    def test_park_retry_succeeds_after_the_date_arrives(self) -> None:
        item = self.add("Retry this Park after midnight")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-03")
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            saved = the_list.load(MORTY.id, item.id)
            with patch.object(the_list, "now", return_value=datetime(2026, 12, 3, 5, tzinfo=UTC)):
                list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
        self.assertEqual(the_list.load(MORTY.id, item.id), saved)

    def test_park_saves_the_picked_instant_in_the_user_zone(self) -> None:
        item = self.add("Park until a time")
        root = self.root / "reviews"
        until = "2026-12-04T00:30:00.000Z"
        _ = list_page.submit(root, urlencode(self.fields(item, "park", until=until)))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved.parked_until, datetime(2026, 12, 4, 0, 30, tzinfo=UTC))
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["parked_until"], "Dec 3 19:30 EST")
        body = self.render_card_fixture(root).decode()
        self.assertIn("Parked until Dec 3 19:30 EST</small>", body)
        self.assertIn("Parked until</dt><dd>Dec 3 19:30 EST</dd>", body)

    def test_park_retry_compares_the_saved_instant_to_the_second(self) -> None:
        item = self.add("Retry the exact parking time")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-04T00:30:05Z")
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            saved = the_list.load(MORTY.id, item.id)
            with self.assertRaisesRegex(the_list.ListError, "different parking time"):
                _ = list_page.submit(root, urlencode({**fields, "until": "2026-12-04T00:30:55Z"}))
            same_time = {**fields, "until": "2026-12-03T19:30:05-05:00"}
            list_page.deliver(list_page.submit(root, urlencode(same_time)))
            send.assert_called_once()
        self.assertEqual(the_list.load(MORTY.id, item.id), saved)

    def test_park_retry_accepts_a_legacy_date_only_record(self) -> None:
        item = self.add("Retry a Park saved by the old page")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-03")
        request_fields = the_list.request_fields

        def legacy_fields(request: the_list.PageRequest) -> dict[str, str]:
            return {key: value for key, value in request_fields(request).items() if key != "parked_until"}

        with (patch.object(the_list, "request_fields", side_effect=legacy_fields),
              patch.object(change_page, "send_to_staff") as send):
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            later = datetime(2026, 12, 6, 5, tzinfo=UTC)
            saved = the_list.park(MORTY.id, item.id, later, source="morty")
            with patch.object(the_list, "now", return_value=datetime(2026, 12, 3, 5, tzinfo=UTC)):
                list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
        self.assertEqual(the_list.load(MORTY.id, item.id), saved)

    def test_park_retry_refuses_an_earlier_park_when_its_own_event_is_missing(self) -> None:
        item = self.add("Retry a Park with missing evidence")
        root = self.root / "reviews"
        earlier = self.fields(item, "park", until="2026-12-03")
        original = {**earlier, "request": earlier["request"] + "." + "a" * 32, "until": "2026-12-04"}
        request_fields = the_list.request_fields

        def legacy_fields(request: the_list.PageRequest) -> dict[str, str]:
            return {key: value for key, value in request_fields(request).items() if key != "parked_until"}

        with patch.object(the_list, "request_fields", side_effect=legacy_fields):
            _ = list_page.submit(root, urlencode(earlier))
            _ = list_page.submit(root, urlencode(original))
        path = the_list.folder(MORTY.id) / f"{item.id}.md"
        body, marker, log = path.read_text().partition("## Log\n\n")
        lines = log.splitlines()
        self.assertIn('"action": "Parked"', lines[-2])
        del lines[-2]
        _ = path.write_text(body + marker + "\n".join(lines) + "\n")
        saved = the_list.load(MORTY.id, item.id)
        with self.assertRaisesRegex(the_list.ListError, "different parking time"):
            _ = list_page.submit(root, urlencode({**original, "until": earlier["until"]}))
        self.assertEqual(the_list.load(MORTY.id, item.id), saved)

    def test_new_park_checks_the_date_at_the_locked_write(self) -> None:
        item = self.add("Refuse a Park that reaches the writer at midnight")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-03")
        midnight = datetime(2026, 12, 3, 5, tzinfo=UTC)
        with self.list_clock_after_lock(midnight):
            with self.assertRaisesRegex(ValueError, "Choose a future parking date"):
                _ = list_page.submit(root, urlencode(fields))
        self.assertEqual(the_list.load(MORTY.id, item.id), item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_item_actions_unread_sync_and_words_fields(self) -> None:
        _ = self.fixture_items()
        request = the_list.add(MORTY.id, "Report the result", owner=OWNER.id, number=107, source="nate",
                               changes={"marks": frozenset({the_list.ItemMark.BLOCKED}),
                                        "latest_status": 'Please Tell Morty & confirm the "release result".'})
        _ = the_list.update(MORTY.id, request.id, {"latest_status": "The result is ready."}, source="morty")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        setup = '''<script>
const requests=[];let finishPost;
window.fetch=async(_path,options={})=>{
 if(options.method!=='POST') throw new Error('Fixture refresh refused');
 requests.push(new URLSearchParams(options.body));
 return new Promise(resolve=>finishPost=result=>resolve({headers:new Headers(),ok:result.ok!==false,status:result.ok===false ? 400 : 200,
  json:async()=>({unread:'false',...result})}));
};
</script>'''
        probe = '''<script>
(async()=>{
 const failures=[],check=(ok,name)=>{if(!ok) failures.push(name);};
 const flush=()=>new Promise(resolve=>setTimeout(resolve,0));
 const row=number=>document.querySelector('[data-number="'+number+'"]');
 const visible=()=>[...document.querySelectorAll('[data-list-item]')].filter(item=>!item.hidden).map(item=>item.dataset.number).sort().join(',');
 const choose=(show,query)=>new Promise(done=>{
  document.querySelector('[data-filter-row="show"] [data-filter-value="'+show+'"]').click();
  const field=document.getElementById('list-search');
  field.addEventListener('filterchange',done,{once:true});field.value=query;field.dispatchEvent(new Event('input'));
 });
 const submit=(number,action)=>{const form=recordDetails(row(number)).querySelector('[data-feedback-form]');form.requestSubmit(form.querySelector('[value="'+action+'"]'));return form;};
 try{
  for(const [query,expected] of [['105','105'],['L105','105'],['#105','105'],['BUILDS','105'],
    ['Straße','106'],['WORKING','105,106,58'],['Paused','41'],['Needs me','58'],['Parked','41'],['Closed',''],
    ['tELL mORTY','107'],['& confirm the "release result"','107'],['missing request phrase','']]){
   await choose('all',query);check(visible()===expected,'Search '+query+' shows '+visible()+'. Expected '+expected+'.');
  }
  await choose('working','106');row('106').querySelector('.list-toggle').click();
  const removed=submit('106','remove');
  check(row('106').hidden,'Remove hides the row before the response');
  check(row('106').dataset.unread==='false' && row('106').dataset.unread!=='true' &&
   !removed.querySelector('[value="read"]'),'Remove clears the unread controls before the response');
  check([...removed.querySelectorAll('button')].every(button=>button.disabled),'Remove disables the form buttons');
  submit('106','remove');check(requests.length===1,'a second Remove press sends nothing');
  finishPost({item_state:'Closed',parked:'false'});await flush();await flush();
  check(row('106').hidden,'Remove stays outside Working after success');
  await choose('all','106');check(visible()==='106','Remove keeps the item in All as Closed');
  check(row('106').querySelector('.list-state').textContent==='Closed','Remove updates the state text');
  await choose('working','105');row('105').querySelector('.list-toggle').click();
  const refused=submit('105','remove');check(row('105').hidden,'a refused Remove hides the row while pending');
  finishPost({headers:new Headers(),ok:false,reason:'The fixture refuses this close.'});await flush();await flush();
  check(!row('105').hidden && row('105').dataset.state==='Working','a refused Remove restores the row');
  check(row('105').dataset.unread==='true' && row('105').dataset.unread==='true' &&
   refused.querySelector('[value="read"]'),'a refused Remove restores the unread controls');
  check(refused.querySelector('[data-send-status]').textContent==='Not saved: The fixture refuses this close.','a refused Remove shows its reason');
  const restore=document.querySelector('[data-record-motion]')?.getAnimations({subtree:true}) ?? [];
  for(const animation of restore) animation.finish();
  await Promise.allSettled(restore.map(animation=>animation.finished));
  check(!refused.querySelector('[value="remove"]').disabled,'a refused Remove enables another attempt');
  refused.elements.until.value='2026-12-03';const parked=submit('105','park');
  check(parked.querySelector('[value=top]:enabled'),'Park keeps Make top priority enabled');
  check(row('105').hidden,'Park hides the row before the response');
  check(document.querySelector('[data-record-motion]')?.getAnimations({subtree:true}).length,
   'Park animates the row when it leaves Working');
  submit('105','park');check(requests.length===3,'a second Park press sends nothing');
  finishPost({item_state:'Working',parked:'true'});await flush();await flush();
  check(row('105').hidden,'Park stays outside Working after success');
  await choose('parked','105');check(visible()==='105','Park updates the Parked view');
  check(!document.querySelector('[data-record-inline-view]') && !parked.querySelector('[data-send-status]').textContent,
   'Park closes the dialog without repeating the saved state.');
  await choose('all','58');row('58').querySelector('.list-toggle').click();
  const form=recordDetails(row('58')).querySelector('[data-feedback-form]');
  check(row('58').dataset.unread==='false' && !form.querySelector('[value="read"]'),'the unread sync case starts read');
  check(!form.querySelector('[data-suggested]'),'The read form has no suggested action.');
  form.elements.words.value='Keep this result.';form.elements.words.dispatchEvent(new Event('input'));
  const sample=document.createElement('span');document.body.append(sample);
  const color=value=>{sample.style.color=value;return getComputedStyle(sample).color;};
  const filledAccent=theme=>color(theme==='light' ? 'var(--filled-accent)' : 'var(--accent)');
  const pixel=document.createElement('canvas').getContext('2d');
  const luminance=color=>{
   pixel.clearRect(0,0,1,1);
   pixel.fillStyle=color;
   pixel.fillRect(0,0,1,1);
   const channels=[...pixel.getImageData(0,0,1,1).data].slice(0,3).map(value=>value/255);
   const [red,green,blue]=channels.map(value=>value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
   return 0.2126*red+0.7152*green+0.0722*blue;
  };
  const checkContrast=(style,label)=>{
   const ink=luminance(style.color),fill=luminance(style.backgroundColor);
   const ratio=(Math.max(ink,fill)+0.05)/(Math.min(ink,fill)+0.05);
   check(ratio>=4.5,label+' has '+ratio.toFixed(3)+':1 contrast in light mode. Expected at least 4.5:1.');
  };
  const root=document.documentElement,originalTheme=root.getAttribute('data-theme');
  const inThemes=measure=>{
   for(const theme of ['dark','light','contrast']){
    root.dataset.theme=theme;measure(theme);
   }
   if(originalTheme===null) root.removeAttribute('data-theme');
   else root.dataset.theme=originalTheme;
  };
  inThemes(theme=>{
   for(const selector of ['[value="remove"]','[value="top"]','[data-later-toggle]']){
    const style=getComputedStyle(form.querySelector(selector));
    check(style.color===color('var(--ink)') && style.fontWeight==='600' &&
     style.borderTopColor===color('var(--ink-3)') &&
     style.backgroundColor===color('color-mix(in srgb,var(--ink) 14%,transparent)'),
     theme+' uses the action style for '+selector+'.');
   }
   const ask=getComputedStyle(form.querySelector('[value="question"]:enabled'));
   check(ask.color===color('var(--ink)') && ask.backgroundColor===color('var(--hover)') &&
    ask.borderTopColor===color('#55534d') && ask.fontWeight==='500',theme+' keeps the Ask question style.');
   const tell=getComputedStyle(form.querySelector('[value="tell"]:enabled'));
   check(tell.color===color(theme==='contrast' ? 'var(--bg)' : '#fff') &&
    tell.backgroundColor===filledAccent(theme) && tell.borderTopColor===filledAccent(theme) &&
    tell.fontWeight==='600',theme+' uses the filled accent style for Tell.');
   if(theme==='light') checkContrast(tell,'Tell');
  });
  submit('58','tell');finishPost({item_state:'Working',parked:'false',unread:'true'});await flush();await flush();
  check(row('58').dataset.unread==='true' && row('58').dataset.unread==='true','an unread response restores the dot');
  const read=form.querySelector('[value="read"]');
  check(Boolean(read),'an unread response restores Mark read');
  if(read){
   const suggested=[...form.querySelectorAll('[data-suggested]')];
   check(suggested.length===1 && suggested[0]===read,'The rebuilt form suggests Mark read.');
   inThemes(theme=>{
    const style=getComputedStyle(read);
    check(style.backgroundColor===filledAccent(theme) && style.borderTopColor===filledAccent(theme) &&
     style.color===color(theme==='contrast' ? 'var(--bg)' : '#fff') && style.fontWeight==='600',
     theme+' uses the accent style for Mark read.');
    if(theme==='light') checkContrast(style,'Mark read');
   });
   submit('58','read');finishPost({item_state:'Working',parked:'false',unread:'false'});await flush();await flush();
   check(row('58').dataset.unread!=='true' && !form.querySelector('[value="read"]'),'the restored Mark read button works');
   check(!form.querySelector('[data-suggested]'),'The form clears the suggestion after Mark read.');
   check(!row('58').hidden,'Mark read keeps the row in All');
  }
  sample.remove();
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>'''
        self.browser_actions(markup, setup, probe)

    def test_schedule_saves_the_instruction_and_applies_repeat_scopes(self) -> None:
        root = self.root / "reviews"
        first = datetime(2026, 11, 30, 14, tzinfo=UTC)
        item = self.add("Check the account predictions")
        create = self.fields(item, "schedule", until=first.isoformat(),
                             schedule_words="Compare the predictions.", repeat="FREQ=WEEKLY;BYDAY=MO;COUNT=5")
        _ = list_page.submit(root, urlencode(create))
        saved = the_list.load(MORTY.id, item.id)
        self.assertIs(saved.state, the_list.ItemState.SCHEDULED)
        self.assertIs(saved.parked_until, the_list.NoTimestamp.UNSET)
        schedule = saved.schedule
        assert isinstance(schedule, the_list.ScheduledSeries)
        self.assertEqual((schedule.first.start, schedule.first.words), (first, create["schedule_words"]))
        _ = list_page.submit(root, urlencode(create))
        self.assertEqual(the_list.load(MORTY.id, item.id), saved)
        self.assertTrue(list_page.saved_action_state(MORTY.id, item.id, park_request=create["request"]).get("park_request_saved"))

        second = first + timedelta(days=7)
        saved = self.finish_next_scheduled_run(item.id)
        with patch.object(the_list, "now", return_value=first + timedelta(days=1)):
            revision = the_list.schedule_revision(saved.schedule)
            for action, scope, run, reason in (
                ("park", "this", "2", "to park a repeated item"),
                ("schedule", "this", "1", "The next run changed"),
            ):
                with self.subTest(action=action, run=run):
                    fields = self.fields(saved, action, scope=scope, run=run, until=second.isoformat(),
                                         schedule_words="Check the second run.", schedule_revision=revision)
                    with self.assertRaisesRegex(ValueError, reason):
                        _ = list_page.submit(root, urlencode(fields))
                    self.assertEqual(the_list.load(MORTY.id, item.id), saved)
            change = self.fields(saved, "schedule", scope="this", run="2", schedule_words="Check the second run.")
            _ = list_page.submit(root, urlencode(change))
            next_run = the_list.load(MORTY.id, item.id).schedule
            assert isinstance(next_run, the_list.ScheduledSeries)
            self.assertEqual(next_run.exceptions[0].run, the_list.ScheduledRun(second, change["schedule_words"]))
            self.assertEqual(next_run.first.words, create["schedule_words"])
            current = the_list.load(MORTY.id, item.id)
            for action, scope in (("schedule", "all"), ("unschedule", "all"), ("remove", "this"), ("park", "following")):
                with self.subTest(action=action, scope=scope):
                    until = second.isoformat() if action == "park" else ""
                    fields = self.fields(saved, action, scope=scope, run="2", schedule_words="Use the old schedule.",
                                         schedule_revision=revision, until=until)
                    with self.assertRaisesRegex(the_list.ScheduleSelectionChanged, "The schedule changed"):
                        _ = list_page.submit(root, urlencode(fields))
                    self.assertEqual(the_list.load(MORTY.id, item.id), current)
            change = self.fields(saved, "schedule", scope="following", run="2",
                                 schedule_words="Check the remaining runs.")
            _ = list_page.submit(root, urlencode(change))
            remaining = the_list.load(MORTY.id, item.id).schedule
            assert isinstance(remaining, the_list.ScheduledSeries)
            self.assertEqual((remaining.first.start, remaining.first.words, remaining.rule.rrule),
                             (second, change["schedule_words"], "FREQ=WEEKLY;BYDAY=MO;COUNT=4"))
            remove = self.fields(saved, "remove", scope="this", run="2",
                                 schedule_revision=the_list.schedule_revision(remaining))
            _ = list_page.submit(root, urlencode(remove))
            _ = list_page.submit(root, urlencode(remove))
            skipped = the_list.load(MORTY.id, item.id).schedule
            assert isinstance(skipped, the_list.ScheduledSeries)
            self.assertEqual(skipped.exceptions, (the_list.RunException(
                2, the_list.SkippedRun("Closed by nate on the Studio.")),))
            other = self.fields(saved, "remove", scope="this", run="3")["request"]
            for request, expected in ((remove["request"], True), (create["request"], False), (other, False)):
                with self.subTest(request=request):
                    state = list_page.saved_action_state(MORTY.id, item.id, park_request=request)
                    self.assertEqual(state.get("remove_request_saved"), expected)
            _ = list_page.submit(root, urlencode(self.fields(saved, "remove", scope="all", run="3")))
        self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.CLOSED)

        exhausted = the_list.add(
            MORTY.id, "Review a finished series", owner=OWNER.id, source="nate",
            changes={"state": the_list.ItemState.SCHEDULED, "schedule": the_list.ScheduledSeries(
                the_list.ScheduledRun(first, "Review the result."), repeat_rule.parse("FREQ=DAILY;COUNT=1"),
                the_list.series_run_limit())},
        )
        for today, short_eta, note in (
            (NOW, "Nov 30 09:00 EST", " · next Nov 30 09:00 EST"),
            (first + timedelta(days=1), "—", " · No next run"),
        ):
            with self.subTest(today=today), patch.object(the_list, "now", return_value=today):
                if today > first:
                    _ = self.finish_next_scheduled_run(exhausted.id)
                state = list_page.saved_action_state(MORTY.id, exhausted.id, include_detail=True)
                self.assertEqual(state.get("eta_short"), short_eta)
                self.assertTrue(state.get("scheduled_note", "").endswith(note))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_schedule_picker_stays_in_view_on_scroll(self) -> None:
        self.browser_action_sequence(r"""
 document.body.style.paddingTop='600px';
 document.body.style.paddingBottom='1200px';
 const toggle=form.querySelector('[data-later-toggle]');
 toggle.focus({preventScroll:true});
 toggle.click();
 const picker=form.querySelector('[data-later-menu]');
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 await paint();
 const initial=picker.getBoundingClientRect();
 check(!picker.hidden && initial.top>=0 && initial.bottom<=innerHeight,'The open picker fits before scrolling.');
 const focus=document.activeElement,scrollBefore=scrollY;
 scrollBy({top:initial.top+80,behavior:'instant'});
 await paint();
 const box=picker.getBoundingClientRect();
 check(scrollY>scrollBefore && document.activeElement===focus,'The page scrolls with the same focus.');
 check(!picker.hidden && box.top>=0 && box.bottom<=innerHeight,'The open picker fits after scrolling.');
""", reduced_motion=True, window_size=(1024, 1024))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_schedule_picker_stays_in_view_on_resize(self) -> None:
        _ = self.add("Check the schedule picker")
        page = self.root / "studio.html"
        _ = page.write_bytes(self.render_card_fixture(self.root / "reviews", include_counts=False))
        browser = self.chrome()
        session = browser.session

        def set_height(height: int) -> None:
            _ = browser.command("Emulation.setDeviceMetricsOverride",
                {"width": 1024, "height": height, "deviceScaleFactor": 1, "mobile": False}, session)

        def evaluate(expression: str) -> dict[str, float]:
            response = browser.command("Runtime.evaluate",
                {"expression": expression, "awaitPromise": True, "returnByValue": True}, session)
            self.assertNotIn("exceptionDetails", response, response)
            return cast(dict[str, dict[str, float]], response["result"])["value"]

        set_height(1024)
        _ = browser.command("Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}, session)
        browser.navigate(page.as_uri())
        before = evaluate(r"""
(() => {
 document.querySelector('.list-toggle').click();
 const detail=document.querySelector('[data-record-inline-detail]');
 const picker=detail.querySelector('[data-later-menu]');
 document.body.style.paddingBottom='1200px';
 document.body.style.paddingTop=(950-picker.parentElement.getBoundingClientRect().top)+'px';
 detail.querySelector('[data-later-toggle]').click();
 window.pickerLayout=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>{
  const {top,bottom,height}=picker.getBoundingClientRect();
  resolve({top,bottom,height,scrollY,innerHeight});
 })));
 return pickerLayout();
})()
""")
        self.assertGreater(before["bottom"], 800)
        self.assertLessEqual(before["bottom"], before["innerHeight"])
        set_height(800)
        after = evaluate("pickerLayout()")
        self.assertEqual(after["innerHeight"], 800)
        self.assertEqual((after["scrollY"], after["height"]), (before["scrollY"], before["height"]))
        self.assertGreaterEqual(after["top"], 0)
        self.assertLessEqual(after["bottom"], 800)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    @closes_idle_firefox
    def test_browser_schedule_filters_repeat_menu_and_scopes(self) -> None:
        # Close idle Firefox before this Chrome test uses several renderers.
        if self._firefox is not None:
            self._firefox.close()
        root = self.root / "reviews"
        start = the_list.ScheduledRun(datetime(2026, 11, 30, 14, tzinfo=UTC), "Compare the account predictions.")
        one_time = the_list.ScheduledRun(datetime(2026, 11, 27, 21, tzinfo=UTC), "Set the time zone to Eastern time.")
        limit = the_list.series_run_limit()
        sequence = the_list.ScheduledSeries(start, repeat_rule.parse("FREQ=WEEKLY;BYDAY=MO"), limit,
                                             run_number_offset=1, runs_used=1, finished_runs=frozenset({1}))
        _ = the_list.add(MORTY.id, "Check the account predictions", owner=OWNER.id, source="nate",
                         changes={"state": the_list.ItemState.SCHEDULED, "schedule": sequence})
        _ = the_list.add(MORTY.id, "Set the time zone to Eastern time", owner=OTHER.id, source="nate",
                         changes={"state": the_list.ItemState.SCHEDULED, "schedule": one_time})
        first = the_list.ScheduledSeries(start, repeat_rule.parse("FREQ=DAILY"), limit)
        _ = the_list.add(MORTY.id, "Check the first run", owner=OWNER.id, source="nate",
                         changes={"state": the_list.ItemState.SCHEDULED, "schedule": first})
        _ = self.add("Give the result", marks=frozenset({the_list.ItemMark.NEEDS_ME}))
        for title in ("Park this item", "Start once", "Repeat daily", "Repeat weekly", "Repeat monthly",
                      "Repeat annually", "Repeat on weekdays", "Repeat with custom settings",
                      "Repeat on Thursday"):
            _ = self.add(title)

        finish_next_run = self.finish_next_scheduled_run
        advanced = False

        render_card_fixture = self.render_card_fixture

        class FixtureList(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlsplit(self.path)
                if url.path != studio_page.PAGE_PATH:
                    self.send_error(404)
                    return
                query = parse_qs(url.query)
                if "item-state" in query:
                    state = list_page.saved_action_state(query["keeper"][0], query["item-state"][0],
                                                         park_request=query["park-request"][0], include_detail=True)
                    mime, content = "application/json", json.dumps(state).encode()
                else:
                    mime, content = "text/html; charset=utf-8", render_card_fixture(root, include_counts=False)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.end_headers()
                _ = self.wfile.write(content)

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                nonlocal advanced
                if self.headers.get("X-Test-Advance-Run") and not advanced:
                    _ = finish_next_run("L1")
                    advanced = True
                try:
                    _, state = list_page.save_action(root, body, include_detail=True)
                    code, result = 200, state
                except ValueError as error:
                    code, result = 400, {"reason": str(error)}
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                _ = self.wfile.write(json.dumps(result).encode())

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        browser = self.chrome()
        with ThreadingHTTPServer(("127.0.0.1", 0), FixtureList) as server:
            server.daemon_threads = False
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                session = browser.session
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                                    {"width": 1440, "height": 1024, "deviceScaleFactor": 1, "mobile": False}, session)
                _ = browser.command("Emulation.setEmulatedMedia", {"features": [
                    {"name": "prefers-color-scheme", "value": "dark"},
                    {"name": "prefers-reduced-motion", "value": "reduce"}]}, session)
                browser.navigate(f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}")
                proof = os.environ.get("LIST_SCHEDULE_PROOF")

                def evaluate(expression: str) -> None:
                    answer = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                             "returnByValue": True}, session)
                    self.assertNotIn("exceptionDetails", answer, answer)

                def capture_proof(selector: str, path: Path) -> None:
                    clip = browser.command("Runtime.evaluate", {"returnByValue": True, "expression": """
(() => {
 const box=document.querySelector(""" + json.dumps(selector) + """).getBoundingClientRect();
 return {x:box.left+scrollX,y:box.top+scrollY,width:box.width,height:box.height,scale:1};
})()
"""}, session)
                    rect = cast(dict[str, object], clip["result"])["value"]
                    result = cast(dict[str, str], browser.command(
                        "Page.captureScreenshot", {"format": "png", "clip": rect}, session))
                    _ = path.write_bytes(base64.b64decode(result["data"]))

                evaluate(r"""
(() => {
 Date.now=()=>Date.parse('2026-11-16T18:00:00Z');
 window.check=(ok,message)=>{if(!ok) throw new Error(message);};
 window.row=number=>document.querySelector('[data-number="'+number+'"]');
 window.show=value=>document.getElementById('filter-show-'+value).click();
 window.openItem=number=>{
  row(number).querySelector('.list-toggle').click();
  return recordDetails(row(number)).querySelector('[data-feedback-form]');
 };
 window.showParkScope=number=>{
  const form=recordIsOpen(row(number)) ? recordDetails(row(number)).querySelector('[data-feedback-form]') : openItem(number);
  const picker=form.querySelector('[data-later-menu]');
  if(picker.hidden) form.querySelector('[data-later-toggle]').click();
  const words=picker.querySelector('[data-schedule-words]');
  words.value='';
  words.dispatchEvent(new Event('input',{bubbles:true}));
  picker.querySelector('[value=park]').click();
  const dialog=document.querySelector('.list-schedule-dialog[open]');
  return {dialog,closePicker:()=>form.querySelector('[data-later-toggle]').click(),cancel:async()=>{
   const closed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
   dialog.querySelector('[data-cancel]').click();
   await closed;
   words.value=words.defaultValue;
   words.dispatchEvent(new Event('input',{bubbles:true}));
  }};
 };
 show('needs-me');
 check(row(1).hidden && row(2).hidden && row(3).hidden && !row(4).hidden,'Needs me hides scheduled items.');
 show('new');
 check(!row(1).hidden && !row(2).hidden && !row(3).hidden && row(4).hidden,'New lists the scheduled items before their start.');
 check(document.getElementById('filter-show-new').dataset.filterCount===
  String(document.querySelectorAll('[data-list-item]:not([hidden])').length),'The New chip counts its rows.');
 check(row(2).compareDocumentPosition(row(1)) & Node.DOCUMENT_POSITION_FOLLOWING,'The earliest start is first.');
 check(row(2).querySelector('.list-state').textContent==='Scheduled','The row has a Scheduled state mark.');
 check(row(2).querySelector('[data-scheduled-note]').textContent==='Starts Nov 27 16:00 EST','The one-time row shows its start.');
 check(row(1).querySelector('[data-scheduled-note]').textContent==='Weekly on Monday · next Nov 30 09:00 EST',
  'The repeated row shows the rule and next start.');
})();
""")
                evaluate(r"""
(() => {
 const form=openItem(1);
 form.querySelector('[data-later-toggle]').click();
 const select=form.querySelector('[data-repeat]');
 check(select.value==='weekly','The saved weekly rule selects the weekly preset.');
 select.value='custom';select.dispatchEvent(new Event('change'));
 const dialog=document.querySelector('.list-schedule-dialog[open]');
 check(dialog?.getAttribute('aria-label')==='Custom recurrence','Custom opens the editor.');
 dialog.querySelector('[data-repeat-interval]').value='2';
 dialog.querySelector('[data-weekday="TH"]').click();
})();
""")
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                                    {"width": 1024, "height": 1024, "deviceScaleFactor": 1, "mobile": False}, session)
                evaluate(r"""
(async () => {
 const dialog=document.querySelector('.list-schedule-dialog[open]');
 const closed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
 dialog.querySelector('[data-cancel]').click();
 await closed;
 await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const picker=recordDetails(row(1)).querySelector('[data-later-menu]');
 window.checkPicker=picker=>{
  const box=picker.getBoundingClientRect();
  check(box.left>=0 && box.right<=innerWidth && box.top>=0 && box.bottom<=innerHeight,
   'The schedule picker stays inside the viewport.');
  const instruction=picker.querySelector('[data-schedule-words]');
  const calendar=picker.querySelector('[data-later-grid]');
  const save=picker.querySelector('[value=park]');
  check(calendar.getBoundingClientRect().bottom<instruction.getBoundingClientRect().top,
   'The picker stacks the fields at this width.');
  check(instruction.getBoundingClientRect().bottom<save.getBoundingClientRect().top &&
   picker.querySelector('[data-repeat]').getBoundingClientRect().bottom<save.getBoundingClientRect().top,
   'Save is below the instruction and Repeat.');
 };
 checkPicker(picker);
})();
""")
                if proof:
                    capture_proof("[data-later-menu]:not([hidden])", Path(proof) / "scheduled-picker-dark.png")
                scope_proof = os.environ.get("LIST_PARK_SCOPE_PROOF")
                if scope_proof:
                    evaluate("window.parkScopeProof=showParkScope(1);")
                    capture_proof(".list-schedule-dialog[open]", Path(scope_proof))
                    evaluate("parkScopeProof.cancel();")
                evaluate(r"""
(() => {
 const select=recordDetails(row(1)).querySelector('[data-repeat]');
 select.value='custom';select.dispatchEvent(new Event('change'));
})();
""")
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                                    {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True}, session)
                _ = browser.command("Emulation.setEmulatedMedia", {"features": [
                    {"name": "prefers-color-scheme", "value": "light"},
                    {"name": "prefers-reduced-motion", "value": "reduce"}]}, session)
                evaluate(r"""
(async () => {
 let dialog=document.querySelector('.list-schedule-dialog[open]');
 const box=dialog.getBoundingClientRect();
 check(box.left>=0 && box.right<=innerWidth && box.top>=0 && box.bottom<=innerHeight,
  'The Custom dialog stays inside a phone viewport.');
 const closed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
 dialog.querySelector('[data-cancel]').click();
 await closed;
 await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const form=recordDetails(row(1)).querySelector('[data-feedback-form]');
 const picker=form.querySelector('[data-later-menu]');
 const pickerBox=picker.getBoundingClientRect();
 check(pickerBox.left>=0 && pickerBox.right<=innerWidth && pickerBox.top>=0 && pickerBox.bottom<=innerHeight,
  'The schedule picker stays inside a phone viewport.');
 checkPicker(picker);
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[value=remove]').click();
 dialog=document.querySelector('.list-schedule-dialog[open]');
 check([...dialog.querySelectorAll('label:not([hidden])')].map(label=>label.textContent.trim()).join(',')===
  'This run,This and following runs,All runs','A later run offers all three scopes.');
 const cancelled=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
 dialog.querySelector('[data-cancel]').click();
 await cancelled;
 openItem(3).querySelector('[value=remove]').click();
 dialog=document.querySelector('.list-schedule-dialog[open]');
 check(dialog.querySelector('[data-scope-following]').hidden,'The first run omits the following scope.');
 const firstRunClosed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
 dialog.querySelector('[data-cancel]').click();
 await firstRunClosed;
 for(const [number,scope] of [[1,'following'],[3,'all']]){
  const park=showParkScope(number);
  const reason=park.dialog.querySelector('[data-scope-park]');
  check(park.dialog.querySelector('[value=this]').disabled &&
   park.dialog.querySelector('[name=scope-choice]:checked').value===scope &&
   !reason.hidden && reason.textContent==='Parking applies to the item.',
   'Park explains why This run is unavailable and selects the first allowed scope.');
  await park.cancel();
  park.closePicker();
 }
})();
""")
                for control, expected in (("data-schedule-words", "Read the result.\n"), ("data-repeat", None)):
                    with self.subTest(control=control):
                        evaluate(r"""
(() => {
 const form=openItem(1);
 form.querySelector('[data-later-toggle]').click();
 const field=form.querySelector('['+""" + json.dumps(control) + r"""+']');
 window.keySubmissions=0;
 window.parkKeySubmit=event=>{event.preventDefault();event.stopImmediatePropagation();keySubmissions++;};
 form.addEventListener('submit',parkKeySubmit,{capture:true});
 if(field.matches('textarea')){
  field.value='Read the result.';
  field.focus();
  check(document.activeElement===field,'The instruction field has focus.');
  field.setSelectionRange(field.value.length,field.value.length);
 }else{
  field.focus();
  const enter=new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true});
  field.dispatchEvent(enter);
  check(!enter.defaultPrevented,'Repeat receives Enter.');
 }
})();
""")
                        if expected is not None:
                            key = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}
                            _ = browser.command("Input.dispatchKeyEvent", {**key, "type": "keyDown", "text": "\r"}, session)
                            _ = browser.command("Input.dispatchKeyEvent", {**key, "type": "keyUp"}, session)
                        evaluate(r"""
(() => {
 const form=recordDetails(row(1)).querySelector('[data-feedback-form]');
 const instruction=form.querySelector('[data-schedule-words]');
 const expected=""" + json.dumps(expected) + r""";
 check(keySubmissions===0,'Enter in the schedule fields does not submit.');
 if(expected!==null){
  check(instruction.value===expected,'Enter inserts a newline in the instruction.');
  instruction.value=instruction.defaultValue;
  instruction.dispatchEvent(new Event('input',{bubbles:true}));
 }
 form.removeEventListener('submit',parkKeySubmit,{capture:true});
 form.querySelector('[data-later-toggle]').click();
 row(1).querySelector('.list-toggle').click();
})();
""")
                for number in (14, 15):
                    _ = the_list.add(MORTY.id, f"Review the schedule draft for item {number}", owner=OWNER.id, source="nate",
                                     changes={"state": the_list.ItemState.SCHEDULED, "schedule": one_time})
                tokyo = the_list.ScheduledRun(datetime(2026, 12, 1, 0, 30, tzinfo=ZoneInfo("Asia/Tokyo")),
                                              "Review the weekly figures.")
                tokyo_item = the_list.add(MORTY.id, "Review the Tokyo schedule", owner=OWNER.id, source="nate",
                                          changes={"state": the_list.ItemState.SCHEDULED, "schedule": tokyo})
                tokyo_series = replace(sequence, first=tokyo, rule=repeat_rule.parse("FREQ=WEEKLY;BYDAY=TU"))
                for number in range(17, 21):
                    _ = the_list.add(MORTY.id, f"Edit the Tokyo series for item {number}", owner=OWNER.id, source="nate",
                                     changes={"state": the_list.ItemState.SCHEDULED, "schedule": tokyo_series})
                for number, rule in (
                    (21, "FREQ=WEEKLY;BYDAY=MO"),
                    (22, "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"),
                    (23, "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"),
                    (24, "FREQ=MONTHLY;BYDAY=-1MO"),
                    (25, "FREQ=YEARLY"),
                    (26, "FREQ=MONTHLY;BYMONTHDAY=30"),
                    (27, "FREQ=DAILY;UNTIL=20261130T140000Z"),
                ):
                    series = replace(sequence, rule=repeat_rule.parse(rule))
                    _ = the_list.add(MORTY.id, f"Move the series for item {number}", owner=OWNER.id, source="nate",
                                     changes={"state": the_list.ItemState.SCHEDULED, "schedule": series})
                evaluate(r"""
(async () => {
 window.refreshSchedules=()=>new Promise(resolve=>{
  const list=document.querySelector('[data-list]');
  const observer=new MutationObserver(()=>{
   if(!list.isConnected){observer.disconnect();resolve();}
  });
  observer.observe(list.parentElement,{childList:true});
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 });
 await refreshSchedules();
 show('all');
 const cases=[
  [5,'','none'],[6,'Start once','none'],[7,'Run daily','daily'],[8,'Run weekly','weekly'],
  [9,'Run monthly','monthly'],[10,'Run annually','yearly'],[11,'Run each weekday','weekdays'],
  [12,'Run a custom rule','custom'],[13,'Run every other Thursday','custom','2026-12-03'],
 ];
 const words=form=>form.querySelector('[data-schedule-words]');
 const edit=control=>control.dispatchEvent(new Event('input',{bubbles:true}));
 const pickDate=(form,date)=>{
  form.querySelector('[data-later-month-step="1"]').click();
  form.querySelector('[data-date="'+date+'"]').click();
 };
 const waitForSave=async(form,save,scope,{lost=false,date,instruction,rule,repeatZone,refusal,
                                        advanceRun=false,reason,laterWords}={})=>{
  let posted;
  let sentPost=false;
  let readback;
  const send=window.fetch;
  const response=new Promise(resolve=>{
   window.fetch=async(...args)=>{
    if(args[1]?.method==='POST'){
     sentPost=true;
     if(advanceRun) args[1].headers={'X-Test-Advance-Run':'1'};
     if(laterWords){form.elements.words.value=laterWords;edit(form.elements.words);}
    }
    const reply=await send(...args);
    if(args[1]?.method==='POST'){
     posted=new URLSearchParams(args[1].body);
     resolve(await reply.clone().json());
     if(lost) throw new Error('Response lost.');
    }
    if(new URL(args[0],location.href).searchParams.has('item-state')) readback=await reply.clone().json();
    return reply;
   };
  });
  save.click();
  if(scope){
   const dialog=document.querySelector('.list-schedule-dialog[open]');
   const selected=dialog.querySelector('[value='+scope+']');
   check(!selected.disabled,'The requested scope is available.');
   selected.click();
   const status=form.querySelector('[data-schedule-status]');
   const closed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
   dialog.querySelector('[data-done]').click();
   await closed;
   if(refusal){
    window.fetch=send;
    check(status.textContent===refusal && !sentPost && !form.querySelector('[data-later-menu]').hidden,
     'The picker shows the refusal without sending the edit.');
    return;
   }
   if(rule || date) check(!status.textContent,status.textContent);
  }
  const result=await response;
  if(!advanceRun) check(!result.reason,result.reason);
  if(scope) check(posted.get('scope')===scope,'The selected scope is sent.');
  if(reason) check(posted.get('words')===reason,'Remove sends the submitted reason.');
  if(date) check(posted.get('until')===date,'The edit sends the selected instant.');
  if(date && !rule) check(!posted.has('repeat'),'The move keeps the saved repeat rule.');
  if(instruction) check(posted.get('schedule_words')===instruction && !posted.get('until') && !posted.has('repeat'),
   'The edit sends only the instruction for the selected scope.');
  if(rule) check(posted.get('repeat')===rule && (date || !posted.get('until')),
   'The edit sends the new repeat rule and only the selected date.');
  if(repeatZone){
   const detail=new DOMParser().parseFromString(result.detail_html,'text/html');
   const fields=detail.querySelector('[data-schedule-template]').content.firstElementChild;
   check(fields.dataset.repeatZone===repeatZone,'The saved rule uses the expected time zone.');
  }
  await new Promise(resolve=>{
   const sent=()=>!form.dataset.sending;
   const observer=new MutationObserver(()=>{if(sent()){observer.disconnect();resolve();}});
   observer.observe(form,{attributes:true});
   if(sent()){observer.disconnect();resolve();}
  });
  window.fetch=send;
  if(advanceRun){
   const reason='The next run changed. Open the item again.';
   check(result.reason===reason && recordIsOpen(row(1)) &&
    form.querySelector('[data-send-status]').textContent.includes(reason),'The page shows why the stale action was refused.');
  }
  if(lost) check(readback?.remove_request_saved && readback.item_state==='Scheduled' &&
   !recordIsOpen(row(1)),'The removal receipt confirms the save and closes the detail.');
 };
 for(const [number,task,repeat,newStart] of cases){
  const form=openItem(number);
  form.querySelector('[data-later-toggle]').click();
  if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
  form.elements.until.value='2026-11-30T09:00';edit(form.elements.until);
  words(form).value=task;edit(words(form));
  if(task){
   const select=form.querySelector('[data-repeat]');
   check([...select.options].map(option=>option.textContent).join('|')===
    'Does not repeat|Daily|Weekly on Monday|Monthly on the last Monday|Annually on November 30|Every weekday (Monday to Friday)|Custom…',
    'The repeat options follow the picked date.');
   select.value=repeat;select.dispatchEvent(new Event('change'));
   if(repeat==='custom'){
    const dialog=document.querySelector('.list-schedule-dialog[open]');
    const closed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
    dialog.querySelector('[data-repeat-interval]').value='2';
    dialog.querySelector('[data-weekday="TH"]').click();
    dialog.querySelector('[value=count]').click();
    dialog.querySelector('[data-repeat-count]').value='5';
    if(newStart){
     dialog.querySelector('[data-weekday="MO"]').click();
     check(dialog.querySelector('[data-done]').disabled &&
      dialog.querySelector('[data-repeat-start-status]').textContent.includes('selected repeat day'),
      'Custom explains why the selected days require a new start.');
     dialog.querySelector('[data-change-start]').click();
     await closed;
     check(document.activeElement.matches('[data-later-grid] [tabindex="0"]'),
      'Change start date returns focus to the calendar.');
     pickDate(form,newStart);
    }else{
     dialog.querySelector('[data-done]').click();
     await closed;
    }
   }
  }
  await waitForSave(form,form.querySelector('[value=park]'));
 }
 for(const [number,action,scope,options] of [
  [1,'park','this',{date:'2026-12-01T14:00:00.000Z'}],
  [1,'park','all',{instruction:'Compare the revised predictions.'}],
  [1,'park','following',{instruction:'Compare the remaining predictions.'}],
  [1,'park','following',{repeat:'custom',rule:'FREQ=WEEKLY;BYDAY=TU',note:'Weekly on Tuesday · next Dec 1 09:00 EST'}],
  [16,'park',null,{repeat:'weekly',rule:'FREQ=WEEKLY;BYDAY=MO',note:'Weekly on Monday · next Nov 30 10:30 EST'}],
  [17,'park','following',{instruction:'Use the updated figures.',repeatZone:'Asia/Tokyo',
   savedLabel:'Weekly on Tuesday',label:'Weekly on Tuesday',
   note:'Weekly on Tuesday · next Nov 30 10:30 EST'}],
  [18,'park','following',{wall:'2026-11-30T11:00',date:'2026-11-30T16:00:00.000Z',repeatZone:'Asia/Tokyo',
   savedLabel:'Weekly on Tuesday',label:'Weekly on Tuesday',
   note:'Weekly on Tuesday · next Nov 30 11:00 EST'}],
  [19,'park','following',{repeat:'weekly',rule:'FREQ=WEEKLY;BYDAY=MO',repeatZone:'America/New_York',
   note:'Weekly on Monday · next Nov 30 10:30 EST'}],
  [20,'park','following',{wall:'2026-11-30T11:00',date:'2026-11-30T16:00:00.000Z',
   repeat:'weekly',rule:'FREQ=WEEKLY;BYDAY=MO',repeatZone:'America/New_York',
   note:'Weekly on Monday · next Nov 30 11:00 EST'}],
  [21,'park','following',{date:'2026-12-01T14:00:00.000Z',savedLabel:'Weekly on Monday',
   label:'Weekly on Tuesday',rule:'FREQ=WEEKLY;BYDAY=TU',repeatZone:'America/New_York',
   note:'Weekly on Tuesday · next Dec 1 09:00 EST'}],
  [22,'park','following',{wall:'2026-12-07T09:00',date:'2026-12-07T14:00:00.000Z',
   savedLabel:'Custom · Every 2 weeks on Monday',label:'Custom · Every 2 weeks on Monday',
   note:'Every 2 weeks on Monday · next Dec 7 09:00 EST'}],
  [23,'park','following',{date:'2026-12-01T14:00:00.000Z',
   savedLabel:'Custom · Every 2 weeks on Monday',label:'Custom · Every 2 weeks on Monday',
   refusal:'The start date must fall on a selected repeat day.',
   note:'Every 2 weeks on Monday · next Nov 30 09:00 EST'}],
  [24,'park','following',{date:'2026-12-01T14:00:00.000Z',savedLabel:'Monthly on the last Monday',
   label:'Monthly on the first Tuesday',rule:'FREQ=MONTHLY;BYDAY=1TU',repeatZone:'America/New_York',
   note:'Monthly on the first Tuesday · next Dec 1 09:00 EST'}],
  [25,'park','following',{date:'2026-12-01T14:00:00.000Z',savedLabel:'Annually on November 30',
   label:'Annually on December 1',rule:'FREQ=YEARLY',repeatZone:'America/New_York',
   note:'Annually on December 1 · next Dec 1 09:00 EST'}],
  [26,'park','following',{date:'2026-12-01T14:00:00.000Z',
   savedLabel:'Custom · Monthly on day 30',label:'Custom · Monthly on day 30',
   refusal:'The start date must match the monthly repeat day.',
   note:'Monthly on day 30 · next Nov 30 09:00 EST'}],
  [27,'park','following',{date:'2026-12-01T14:00:00.000Z',
   refusal:'Choose an end date on or after the start.',
   note:'Daily until 2026-11-30 14:00:00 UTC · next Nov 30 09:00 EST'}],
  [2,'unpark',null,{}],
  [1,'remove','this',{lost:true,reason:'Skip this run.'}],
  [1,'remove','this',{reason:'Skip another run.',laterWords:'Keep this new draft.'}],
  [1,'park','all',{repeat:'daily',rule:'FREQ=DAILY',advanceRun:true}],
  [1,'park','following',{advanceRun:true}],
  [1,'remove','this',{advanceRun:true,reason:'Keep the refused reason.'}],
  [3,'remove','all',{}],
  [1,'remove','following',{refresh:true}],
 ]){
  if(options.refresh) await refreshSchedules();
  const form=recordIsOpen(row(number)) ? recordDetails(row(number)).querySelector('[data-feedback-form]') : openItem(number);
  if(options.date || options.instruction || options.repeat || (action==='park' && options.advanceRun)){
   form.querySelector('[data-later-toggle]').click();
   const select=form.querySelector('[data-repeat]');
   if(options.savedLabel)
    check(select.selectedOptions[0].textContent===options.savedLabel,'Repeat shows the saved rule.');
   if(options.wall){form.elements.until.value=options.wall;edit(form.elements.until);}
   else if(options.date) pickDate(form,'2026-12-01');
   if(options.label)
    check(select.selectedOptions[0].textContent===options.label,'Repeat shows the rule for the selected start.');
   if(options.refusal)
    check(form.querySelector('[data-schedule-status]').textContent===options.refusal,
     'The picker explains the invalid start before Save.');
   if(options.instruction){words(form).value=options.instruction;edit(words(form));}
   if(options.repeat){
    select.value=options.repeat;select.dispatchEvent(new Event('change'));
    if(options.repeat==='custom'){
     const dialog=document.querySelector('.list-schedule-dialog[open]');
     const closed=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
     dialog.querySelector('[data-done]').click();
     await closed;
    }
   }else if(options.advanceRun){
    words(form).value='';edit(words(form));
    form.elements.until.value='2026-12-23T09:00';edit(form.elements.until);
   }
  }
  if(options.reason){form.elements.words.value=options.reason;edit(form.elements.words);}
  try{await waitForSave(form,form.querySelector('[value='+action+']'),scope,options);}
  catch(error){throw new Error('Item '+number+', '+action+', '+scope+': '+error.message);}
  if(options.reason){
   const current=recordIsOpen(row(number)) ? recordDetails(row(number)).querySelector('[data-feedback-form]') : openItem(number);
   const expected=options.advanceRun ? options.reason : options.laterWords ?? '';
   check(current.elements.words.value===expected,'Remove clears only its confirmed reason.');
  }
  if(number===1 && options.instruction && scope==='following')
   check(row(number).querySelector('[data-scheduled-note]').textContent.endsWith('Dec 1 09:00 EST'),
    'The instruction edit keeps the moved start.');
  if(options.note)
   check(row(number).querySelector('[data-scheduled-note]').textContent===options.note,
    'The changed rule keeps the displayed start.');
  if(action==='unpark'){
   const current=openItem(number);
   current.querySelector('[data-later-toggle]').click();
   current.querySelector('[data-later-choose]').click();
   check(words(current).value==='','Unpark clears the saved instruction from the next editor.');
   current.querySelector('[data-later-toggle]').click();
  }
 }
})();
""")
                evaluate(r"""
(async () => {
 for(const [number,edited] of [[14,false],[15,true]]){
  const form=openItem(number);
  form.querySelector('[data-later-toggle]').click();
  check(form.elements.until.value==='2026-11-27T16:00','The editor opens at the saved start.');
  if(edited){
   const words=form.querySelector('[data-schedule-words]');
   words.value='Use this draft.';
   words.dispatchEvent(new Event('input',{bubbles:true}));
   form.querySelector('[data-date="2026-11-28"]').click();
  }
  form.querySelector('[data-later-toggle]').click();
 }
})();
""")
                _ = the_list.update(MORTY.id, "L15", {"latest_status": "The schedule did not change."}, source="nate")
                evaluate(r"""
(async () => {
 await refreshSchedules();
 const form=recordDetails(row(15)).querySelector('[data-feedback-form]');
 form.querySelector('[data-later-toggle]').click();
 check(form.elements.until.value==='2026-11-28T16:00' &&
  form.querySelector('[data-schedule-words]').value==='Use this draft.',
  'Refresh preserves edits against the same schedule revision.');
 form.querySelector('[data-later-toggle]').click();
})();
""")
                for number in (14, 15):
                    changed = the_list.ScheduledRun(one_time.start + timedelta(days=3), "Use the current schedule.")
                    _ = the_list.update(MORTY.id, f"L{number}", {"schedule": changed}, source="nate")
                evaluate(r"""
(async () => {
 await refreshSchedules();
 for(const number of [15,14]){
  const form=recordIsOpen(row(number)) ? recordDetails(row(number)).querySelector('[data-feedback-form]') : openItem(number);
  form.querySelector('[data-later-toggle]').click();
  check(form.elements.until.value==='2026-11-30T16:00' &&
   form.querySelector('[data-schedule-words]').value==='Use the current schedule.',
   'Refresh uses the new start and instruction for item '+number+'.');
  form.querySelector('[data-later-toggle]').click();
 }
})();
""")
            finally:
                try:
                    browser.navigate("about:blank")
                finally:
                    server.shutdown()
                    thread.join()

        parked, single = (the_list.load(MORTY.id, f"L{number}") for number in (5, 6))
        self.assertEqual(parked.parked_until, start.start)
        self.assertIs(parked.state, the_list.ItemState.WORKING)
        self.assertEqual(single.schedule, the_list.ScheduledRun(start.start, "Start once"))
        saved_tokyo = the_list.load(MORTY.id, tokyo_item.id).schedule
        assert isinstance(saved_tokyo, the_list.ScheduledSeries)
        self.assertEqual(saved_tokyo.first.start, tokyo.start)
        self.assertEqual(saved_tokyo.first.start.tzinfo, ZoneInfo("America/New_York"))
        for number, rule in enumerate(("FREQ=DAILY", "FREQ=WEEKLY;BYDAY=MO", "FREQ=MONTHLY;BYDAY=-1MO",
                                       "FREQ=YEARLY", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
                                       "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH;COUNT=5",
                                       "FREQ=WEEKLY;INTERVAL=2;BYDAY=TH;COUNT=5"), 7):
            with self.subTest(number=number):
                schedule = the_list.load(MORTY.id, f"L{number}").schedule
                assert isinstance(schedule, the_list.ScheduledSeries)
                self.assertEqual(schedule.rule.rrule, rule)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_width_follows_the_content_on_desktop_and_phone(self) -> None:
        _ = self.add("Check the Park window", number=1)
        for width in (1440, 390):
            with self.subTest(width=width):
                self.browser_action_sequence(r"""
 const toggle=form.querySelector('[data-later-toggle]');
 const menu=form.querySelector('[data-later-menu]');
 const preset=menu.querySelector('[data-later-preset="week"]');
 const paint=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 function checkBounds(){
  const box=menu.getBoundingClientRect();
  check(box.left>=15 && box.right<=document.documentElement.clientWidth-15,
   'Park fits inside the viewport: '+JSON.stringify(box));
  check(menu.scrollWidth===menu.clientWidth,'Park has no horizontal overflow.');
 }
 toggle.click();
 await paint();
 const initial=menu.offsetWidth;
 preset.querySelector('small').textContent='Wednesday at 09:00';
 await paint();
 check(menu.offsetWidth>initial,'A longer preset makes Park wider: '+initial+' -> '+menu.offsetWidth);
 checkBounds();
 menu.querySelector('[data-later-choose]').click();
 await paint();
 checkBounds();
 const custom=menu.querySelector('[data-later-custom]');
 check(custom.getBoundingClientRect().width<=menu.clientWidth,'The date and schedule controls fit.');
 const calendar=custom.querySelector('[data-later-grid]').getBoundingClientRect();
 const schedule=custom.querySelector('[data-schedule-fields]').getBoundingClientRect();
 check(innerWidth>1100 ? schedule.left>=calendar.right : schedule.top>=calendar.bottom,
  'The schedule stays beside the calendar on desktop and below it on the phone.');
""", add_item=False, reduced_motion=True, window_size=(width, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_opens_the_shared_picker_and_submits_the_chosen_time(self) -> None:
        self.browser_action_sequence(r"""
 Date.now=()=>Date.parse('2026-12-02T13:00:00Z');
 form.elements.words.value='Check both rows.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 const toggle=form.querySelector('[data-later-toggle]');
 check(!form.querySelector('input[type=date]'),'Park has no native date input');
 toggle.click();
 form.querySelector('[data-later-choose]').click();
 const sheet=form.querySelector('[data-later-custom]');
 check(!sheet.hidden && !sheet.closest('[data-later-menu]').hidden,'Pick a date opens the shared sheet');
 check(document.activeElement.dataset.date==='2026-12-03','Focus starts on the selected date');
 sheet.querySelector('[data-date="2026-12-03"]').click();
 const field=sheet.querySelector('[data-later-time]');
 field.value='1930';field.dispatchEvent(new Event('input',{bubbles:true}));
 const summary=sheet.querySelector('[data-later-summary]').textContent;
 check(summary==='Parks until Dec 3 19:30 EST','The Park picker shows the short time in the user zone');
 check(!requests.length,'Changing the selection does not submit the form');
 field.focus();
 field.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 check(sheet.hidden && requests.length===1,'Enter in Time closes the picker and submits once');
 check(requests[0]?.get('action')==='park' && requests[0].get('until')==='2026-12-04T00:30:00.000Z',
  'Save sends the selected instant');
 check(requests[0]?.get('words')==='Check both rows.','Save sends the words in the box.');
 finishPost({item_state:'Working',parked:'true',parked_until:'Dec 3 19:30 EST'});
 await flush();
 check(row.querySelector('[data-parked-note]').textContent===summary.replace('Parks until','Parked until'),
  'The row shows the same time as the picker');
 check(form.querySelector('[data-parked-detail]').textContent==='Parked until Dec 3 19:30 EST',
  'The expanded form uses the same saved time.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_reuses_the_pending_words_request_after_reopening(self) -> None:
        self.browser_action_sequence(r"""
 show('all');
 const current=()=>recordDetails(row).querySelector('[data-feedback-form]');
 form.elements.words.value='Keep this result.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 submit('park-until-delivered');
 const first=requests[0];
 finishPost({item_state:'Working',parked:'true',parked_until:'delivered',words_receipt:true,delivery:'check-1'});
 await flush();await finishRowMotion();
 check(wordsStatusRequests[0]?.get('words-status')==='1','Park checks the saved words separately.');
 check(wordsStatusRequests[0]?.get('request')===first.get('request') && wordsStatusRequests[0].get('delivery')==='check-1',
  'The status checks the original delivery.');
 finishWordsStatus?.({words_receipt:true,send_failure:'The showrunner was alerted.'});
 await flush();
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
 await finishRowMotion();
 check(current().elements.words.value==='Keep this result.','Reopening keeps the words.');
 current().elements.words.value='Keep these newer words.';
 current().elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 const retry=current().querySelector('[data-action-words-retries] button');
 check(retry?.textContent==='Retry words','The item offers a words retry.');
 retry?.click();
 check(requests[1]?.get('action')==='retry-words' && requests[1].get('request')===first.get('request'),
  'Retry addresses the original delivery without pressing Park.');
 if(requests[1]) finishPost({words_receipt:true});
 await flush();
 check(current().elements.words.value==='Keep these newer words.','Retry keeps the newer draft.');
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_menu_supports_keyboard_navigation(self) -> None:
        self.browser_action_sequence(r"""
 const errors=[];
 addEventListener('error',event=>errors.push(event.message));
 const toggle=form.querySelector('[data-later-toggle]');
 toggle.click();
 const choices=[...form.querySelectorAll('[role=menuitem]')];
 check(document.activeElement===choices[0],'Park focuses the first choice');
 for(const [key,index] of [['ArrowUp',4],['ArrowDown',0],['End',4],['Home',0]]){
  const event=new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true});
  document.activeElement.dispatchEvent(event);
  check(event.defaultPrevented && document.activeElement===choices[index],'The menu handles '+key);
 }
 const words=form.elements.words;
 words.focus();
 check(form.querySelector('[data-later-menu]').hidden && toggle.getAttribute('aria-expanded')==='false' &&
  document.activeElement===words,'Focus outside Park closes the menu');
 check(!dateTimePickerOpen(form),'Park no longer holds refresh');
 check(errors.length===0,'The keys cause no JavaScript errors');
 check(requests.length===0,'Navigation sends no POST');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_menu_sets_and_clears_overflow_state(self) -> None:
        self.browser_action_sequence(r'''
 const toggle=form.querySelector('[data-later-toggle]'),menu=form.querySelector('[data-later-menu]');
 const wrapper=menu.closest('.list-table'),group=menu.closest('tbody');
 const marked=element=>element.hasAttribute('data-park-overflow');
 const state=open=>[wrapper,group].every(element=>marked(element)===open);
 check(state(false),'The table starts without a picker or ETA');
 toggle.click();
 await flush();
 check(state(true) && [wrapper,group].every(element=>getComputedStyle(element).overflow==='visible'),
  'Opening Later sets the table and row group overflow');
 document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 await flush();
 check(menu.hidden && state(false),'Escape closes Later and clears the overflow state');
 const eta=row.querySelector('.list-eta');
 eta.focus();
 await flush();
 check(eta.matches(':focus-visible') && state(true),'Keyboard focus on ETA sets the overflow state');
 form.elements.words.focus();
 await flush();
 check(state(false),'Moving focus from ETA clears the overflow state');
 toggle.click();
 await flush();
 group.remove();
 await flush();
 check(state(false),'Removing the open row clears the overflow state');
 check(requests.length===0,'The controls send no POST');
''', reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_uses_the_click_time_after_midnight(self) -> None:
        self.browser_action_sequence(r"""
 let now=Date.parse('2026-11-23T04:59:00Z');
 Date.now=()=>now;
 const toggle=form.querySelector('[data-later-toggle]'),menu=form.querySelector('[data-later-menu]');
 const preset=name=>menu.querySelector('[data-later-preset="'+name+'"]');
 const list=document.querySelector('[data-list]'),settings=list.dataset.parking;
 for(const [minutes,label] of [[1,'1 minute'],[90,'90 minutes'],[60,'1 hour'],[120,'2 hours']]){
  list.dataset.parking=JSON.stringify({...JSON.parse(settings),soon:minutes});
  toggle.click();
  check(preset('soon').querySelector('span').textContent===label,'The delay label follows the setting');
  toggle.click();
 }
 list.dataset.parking=JSON.stringify({...JSON.parse(settings),weekDay:3,weekTime:635});
 toggle.click();
 check(preset('week').querySelector('small').textContent==='Wed 10:35',
  'Next week shows the configured weekday and time');
 toggle.click();
 list.dataset.parking=settings;
 toggle.click();
 const labels=[...menu.querySelectorAll('[role=menuitem] span')].map(label=>label.textContent);
 check(labels.join('|')==='Until delivered|1 hour|Tomorrow|Next week|Pick a date…','Park shows five choices');
 check(preset('soon').querySelector('small').textContent==='' &&
  preset('morning').querySelector('small').textContent==='09:00' &&
  preset('week').querySelector('small').textContent==='Mon 09:00','The menu shows relative choices');
 check(!preset('week').hasAttribute('data-at'),'Opening the menu does not resolve a deadline');
 now=Date.parse('2026-11-23T05:01:00Z');
 preset('week').click();
 check(menu.hidden && requests.length===1,'One click after midnight submits the preset');
 check(requests[0]?.get('action')==='park' && requests[0].get('until')==='2026-11-30T14:00:00.000Z',
  'Next week uses the day of the click');
 if(requests.length) {finishPost({parked:'true',parked_until:'Nov 30 09:00 EST'});await flush();}
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_attaches_suggestions_to_the_editable_time(self) -> None:
        self.browser_action_sequence(r"""
 Date.now=()=>Date.parse('2026-11-23T04:53:00Z');
 const toggle=form.querySelector('[data-later-toggle]'),choose=form.querySelector('[data-later-choose]');
 toggle.click();choose.click();
 const menu=form.querySelector('[data-later-menu]'),time=menu.querySelector('[data-later-time]');
 const times=menu.querySelector('[data-later-times]');
 const key=name=>time.dispatchEvent(new KeyboardEvent('keydown',{key:name,bubbles:true,cancelable:true}));
 check(time.getAttribute('aria-controls')===times.id && times.hidden && !time.closest('.later-time').querySelector('select') && !time.form,
  'The editable Time field controls the list and has no implicit form action');
 check([...times.children].slice(0,3).map(option=>option.textContent).join()==='00:00,00:15,00:30',
  'The suggestions start at the next quarter hour across midnight');
 time.focus();time.value='1937';time.dispatchEvent(new Event('input',{bubbles:true}));
 check(document.activeElement===time && form.elements.until.value==='2026-11-23T19:37',
  'The Time field accepts a value between suggestions');
 menu.querySelector('[data-later-time-choices]').click();
 check(!times.hidden && document.activeElement===time,'The suggestion button opens the list and keeps Time focused');
 for(const name of ['ArrowLeft','ArrowRight','Home','End','Tab']){
  check(key(name),'The page leaves '+name+' to the browser');
 }
 key('Escape');
 check(times.hidden && !menu.hidden && time.value==='1937','Escape closes the list and keeps the typed draft');
 key('ArrowDown');key('ArrowDown');
 check(times.querySelector('[aria-selected="true"]')===times.children[1],'ArrowDown marks the second suggestion');
 key('ArrowUp');
 check(times.querySelector('[aria-selected="true"]')===times.children[0],'ArrowUp marks the first suggestion');
 key('ArrowDown');
 key('Enter');
 check(times.hidden && !menu.hidden && form.elements.until.value==='2026-11-23T00:15',
  'Enter in the list updates the draft and closes the list');
 check(requests.length===0,'Accepting a suggestion sends no request');
 form.elements.words.focus();
 check(time.value==='00:15' && menu.hidden,'Focus outside the date picker keeps the time and closes it');
 toggle.click();choose.click();time.focus();key('Escape');
 check(menu.hidden && document.activeElement===toggle && requests.length===0,
  'Escape in Time closes the picker and returns focus to Park');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_preset_retries_once_and_uses_a_fresh_request_for_a_new_click(self) -> None:
        self.browser_action_sequence(r"""
 let now=Date.parse('2026-11-23T04:59:00Z');
 Date.now=()=>now;
 show('all');
 const toggle=form.querySelector('[data-later-toggle]'),week=form.querySelector('[data-later-preset="week"]');
 const words=form.elements.words,notice=form.querySelector('[data-send-status]');
 words.value='Original words';
 toggle.click();week.click();
 const first=requests[0];
 check(first?.get('until')==='2026-11-23T14:00:00.000Z','The first click sends the deadline');
 now=Date.parse('2026-11-30T14:01:00Z');
 words.value='Edited words';words.dispatchEvent(new Event('input',{bubbles:true}));
 await loseParkPost();
 const replay=requests[1];
 check(notice.hidden && !form.querySelector('[value="retry-park"]'),
  'The pending retry shows no failure line or Retry Park button');
 check(replay?.toString()===first.toString() && replay.get('words')==='Original words' && words.value==='Edited words',
  'The automatic retry sends the original request and keeps the edited draft');
 losePost();await flush();await finishRowMotion();
 const above=document.querySelector('[data-hidden-action-status]');
 check(requests.length===2 && !notice.hidden &&
  notice.textContent==='Save not confirmed: Fixture lost response' && above.hidden,
  'The final failure shows one notice');
 toggle.click();
 check(week.querySelector('small').textContent==='Mon 09:00','Next week stays available as a relative choice');
 week.click();
 const second=requests[2];
 check(requests.length===3 && second.get('request')!==first.get('request') &&
  second.get('until')==='2026-12-07T14:00:00.000Z' && second.get('words')==='Edited words',
  'A new preset click sends a fresh request with a new deadline');
 if(second){finishPost({parked:'true',parked_until:'Dec 7 09:00 EST'});await flush();}
 check(notice.hidden && requests.length===3,'A confirmed save leaves no failure or retry');
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_one_hour_starts_at_the_click(self) -> None:
        self.browser_action_sequence(r"""
 let now=Date.parse('2026-11-23T04:59:59.500Z');
 Date.now=()=>now;
 form.querySelector('[data-later-toggle]').click();
 now+=1000;
 form.querySelector('[data-later-preset="soon"]').click();
 check(requests.length===1 && requests[0].get('until')==='2026-11-23T06:00:00.500Z',
  'One click parks for one hour from the click across a minute boundary');
 if(requests.length){finishPost({parked:'true',parked_until:'Nov 23 01:00 EST'});await flush();}
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_focus_moves_to_the_calendar_when_previous_month_disables(self) -> None:
        self.browser_action_sequence(r"""
 Date.now=()=>Date.parse('2026-11-30T15:00:00Z');
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-choose]').click();
 const previous=form.querySelector('[data-later-month-step="-1"]');
 const grid=form.querySelector('[data-later-grid]');
 previous.focus();
 check(document.activeElement===previous,'Previous month has focus in December');
 previous.click();
 const day=grid.querySelector('button:not(:disabled)[tabindex="0"]');
 check(previous.disabled && day?.dataset.date==='2026-11-30','November has an enabled day');
 check(document.activeElement===day,'Focus moves from Previous month to the enabled day');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_retries_the_same_parking_time_automatically_after_it_passes(self) -> None:
        self.browser_action_sequence(r"""
 let now=Date.parse('2026-12-02T13:00:00Z');
 Date.now=()=>now;
 show('all');
 const toggle=form.querySelector('[data-later-toggle]');
 toggle.click();
 form.querySelector('[data-later-choose]').click();
 const time=form.querySelector('[data-later-time]'),save=form.querySelector('[value="park"]');
 time.value='1930';time.dispatchEvent(new Event('input',{bubbles:true}));
 save.click();
 const first=requests[0];
 check(first?.get('until')==='2026-12-04T00:30:00.000Z','The first save sends the chosen instant');
 now=Date.parse('2026-12-05T13:00:00Z');
 finishPost({status:503,reason:'The park reply is unavailable.'});
 await flush();await flush();
 check(requests.length===2 && requests[1].toString()===first.toString(),
  'The automatic retry after a service error uses the same ID and instant');
 if(requests.length===2){finishPost({parked:'false',parked_until:''});await flush();}
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reopening_an_expired_park_retries_the_original_request(self) -> None:
        self.browser_action_sequence(r"""
 let now=Date.parse('2026-12-02T13:00:00Z');
 Date.now=()=>now;
 show('all');
 const toggle=form.querySelector('[data-later-toggle]'),choose=form.querySelector('[data-later-choose]');
 const time=form.querySelector('[data-later-time]'),save=form.querySelector('[value="park"]');
 toggle.click();choose.click();
 time.value='19:30';time.dispatchEvent(new Event('input',{bubbles:true}));
 const draft=form.elements.until.value;
 save.click();
 const first=requests[0];
 check(first?.get('until')==='2026-12-04T00:30:00.000Z','The first save uses the selected time');
 await loseParkPost();
 losePost();await flush();await finishRowMotion();
 now=Date.parse('2026-12-05T13:00:00Z');
 toggle.click();choose.click();
 check(form.elements.until.value===draft && time.value==='19:30','The picker keeps the unconfirmed draft');
 check(!save.disabled,'Save remains enabled for the unconfirmed Park');
 save.click();
 check(requests.length===3 && requests[2]?.toString()===first?.toString(),
  'Save sends the original request after the deadline');
 if(requests.length===3){finishPost({parked:'false',parked_until:''});await flush();}
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_refusal_restores_focus(self) -> None:
        self.browser_action_sequence(r"""
 Date.now=()=>Date.parse('2026-12-02T13:00:00Z');
 const toggle=form.querySelector('[data-later-toggle]');
 toggle.click();
 form.querySelector('[data-later-choose]').click();
 const save=form.querySelector('[value="park"]');
 show('working');
 save.focus();save.click();
 check(requests.length===1 && row.hidden,'Save submits Park and hides the row from Working');
 finishPost({reason:'The fixture refuses Park'});
 await flush();
 for(const animation of document.getAnimations()) animation.finish();
 await flush();
 check(!row.hidden && !toggle.disabled && document.activeElement===toggle,
  'The restored row returns focus to Park');
 check(requests.length===1,'The browser does not retry a refusal');
""")
        key = "question/expired-park"
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which layout fits?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ))
        reply = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Will it fit a phone?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Yes.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (prompt, reply), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        item = the_list.load(row.keeper, f"L{row.number}")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const item=row(ITEM_NUMBER);
 const detail=await openRow(item);
 const form=detail.querySelector('[data-feedback-form]');
 const read=()=>recordDetails(item).querySelector('[value="read"]');
 check(read(),'The Question has an unread reply.');
 form.elements.until.value='2026-11-15';
 form.requestSubmit(form.querySelector('[value="park"]'));
 await until(()=>recordDetails(item).querySelector('[data-send-status]')?.textContent.includes('Choose a future parking date.'));
 check(item.dataset.unread==='true' && read(),'The refused Park keeps Mark read.');
""".replace("ITEM_NUMBER", str(item.number)))
        self.assertEqual(the_list.load(row.keeper, item.id), item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_expired_park_draft_keeps_the_calendar_in_the_tab_order(self) -> None:
        self.browser_action_sequence(r"""
 let now=Date.parse('2026-12-02T13:00:00Z');
 Date.now=()=>now;
 show('all');
 const toggle=form.querySelector('[data-later-toggle]'),grid=form.querySelector('[data-later-grid]');
 const save=form.querySelector('[value="park"]');
 toggle.click();
 form.querySelector('[data-later-choose]').click();
 save.click();
 const first=requests[0];
 await loseParkPost();
 losePost();await flush();
 for(const animation of document.getAnimations()) animation.finish();
 await flush();
 now=Date.parse('2026-12-15T13:00:00Z');
 toggle.click();
 form.querySelector('[data-later-choose]').click();
 const entry=grid.querySelector('button:not(:disabled)[tabindex="0"]');
 check(entry?.dataset.date==='2026-12-15','The calendar makes today reachable after the draft expires');
 check(grid.querySelector('[aria-selected="true"]')?.dataset.date==='2026-12-03',
  'The calendar keeps the unconfirmed date selected');
 check(entry===document.activeElement && !save.disabled,'The calendar focuses the date and enables Save');
 document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
 now=Date.parse('2027-01-02T13:00:00Z');
 toggle.click();
 form.querySelector('[data-later-choose]').click();
 const nextMonth=grid.querySelector('button:not(:disabled)[tabindex="0"]');
 check(nextMonth?.dataset.date==='2027-01-02','The calendar opens on today in the new month');
 if(nextMonth){
  nextMonth.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true,cancelable:true}));
  check(document.activeElement.dataset.date==='2027-01-03','ArrowRight selects a new date from the focused day');
  save.click();
  check(requests[2]?.get('request')!==first.get('request') && requests[2]?.get('until')?.startsWith('2027-01-03'),
   'The new date sends a new request');
  if(requests.length===3){finishPost({parked:'true'});await flush();}
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_refusal_keeps_focus_on_search(self) -> None:
        self.browser_action_sequence(r"""
 Date.now=()=>Date.parse('2026-12-02T13:00:00Z');
 form.querySelector('[data-later-toggle]').click();
 form.querySelector('[data-later-choose]').click();
 const save=form.querySelector('[value="park"]');
 show('working');
 save.focus();save.click();
 check(requests.length===1 && row.hidden,'Save submits Park and hides the row from Working');
 finishPost({reason:'The fixture refuses Park'});
 await flush();
 const search=document.getElementById('list-search');
 document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]').click();
 search.focus();
 check(document.activeElement===search,'Search receives focus while the row returns');
 for(const animation of document.getAnimations()) animation.finish();
 await flush();
 check(!row.hidden && document.activeElement===search,'A refused Park keeps focus on Search');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reserves_a_lost_park_id_and_updates_the_saved_date_label(self) -> None:
        item = self.add("Change the parking date", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        self.browser_action_sequence('''
 const labels=()=>[...row.querySelectorAll('[data-label="State"] small')].map(note=>note.textContent);
 check(labels().join()==='Parked until Nov 18 13:00 EST','The row starts with one saved time label');
 form.elements.until.value='2026-12-03';
 const park=submit('park');
 await loseParkPost();
 check(requests[1]?.get('request')===park.id,'The automatic Park retry keeps its request ID');
 losePost();await flush();await finishRowMotion();
 check(submit('remove').id!==park.id,'Remove gets a different ID after a lost Park response');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 await finishRowMotion();
 form.elements.until.value='2026-12-04';
 check(submit('park').id!==park.id,'A different Park date gets a different ID');
 finishPost({item_state:'Working',parked:'true',parked_until:'Dec 5 00:00 EST'});await flush();
 check(labels().length===1,'A successful Park keeps one date label');
 check(labels().join()==='Parked until Dec 5 00:00 EST','The label uses the saved date from the response');
''', add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unpark_places_the_overdue_check_after_the_wait(self) -> None:
        item = self.add("Wait for the guard", number=1, next_check=NOW - timedelta(hours=1))
        guard = self.add("Run the guard", number=2)
        _ = the_list.update(MORTY.id, item.id, {
            "marks": frozenset({the_list.ItemMark.BLOCKED}),
            "blocked_by": (the_list.ItemDependency(guard.number, "The guard passes."),),
        }, source="morty")
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        _ = the_list.unpark(MORTY.id, item.id, source="nate")
        saved = json.dumps({**list_page.saved_action_state(MORTY.id, item.id), "unpark_outcome": "cleared"})
        steps = r'''
 show('parked');
 const box=row.querySelector('.list-row [data-label="State"]');
 check(!box.querySelector('[data-list-check]'),'The parked row omits the check.');
 submit('unpark');
 finishPost(SAVED_UNPARK);
 await flush();
 show('all');
 const wait=box.querySelector('[data-state-note="Blocked"]'),checkLine=box.querySelector('[data-list-check]');
 check(wait?.textContent==='Waits for item 2' && checkLine?.textContent.startsWith('Check overdue ') &&
       wait.nextElementSibling===checkLine,'Unpark places the overdue check after the wait line.');
'''
        self.browser_action_sequence(steps.replace("SAVED_UNPARK", saved), reduced_motion=True,
                                     add_item=False, markup=markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unpark_controls_layout_and_focus(self) -> None:
        parked = self.add("Parked item", number=1, next_check=NOW + timedelta(hours=1))
        unparked = self.add("Unparked item", number=2)
        _ = the_list.park(MORTY.id, parked.id, NOW + timedelta(days=2), source="nate")
        _ = staff.set_producer_top_item(MORTY.id, staff.TopItem(unparked.number))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        with patch.object(the_list, "now", return_value=NOW + timedelta(hours=2)):
            _ = the_list.unpark(MORTY.id, parked.id, source="nate")
            saved = json.dumps({**list_page.saved_action_state(MORTY.id, parked.id), "unpark_outcome": "cleared"})
        self.browser_action_sequence(r"""
 show('all');
 const other=document.querySelector('[data-number="2"]');
 const rectangle=element=>element.getBoundingClientRect();
 const near=(a,b)=>Math.abs(a-b)<1;
 for(const item of [row,other]){
  show(item===row ? 'parked' : 'all');
  if(item===other) other.querySelector('.list-toggle').click();
  const pick=selector=>recordDetails(item).querySelector(selector);
  const box=rectangle(pick('[data-feedback-form] textarea'));
  const remove=rectangle(pick('[value=remove]')),park=rectangle(pick('[data-later-toggle]'));
  // List 1088: the text box and the buttons are one box; the buttons sit in its bottom bar.
  const composer=rectangle(pick('.list-composer'));
  check(pick('[data-feedback-form] textarea').rows===4 && remove.top>box.bottom,'four lines above the controls');
  check(near(remove.top,park.top) && remove.left>composer.left && park.right<composer.right && remove.bottom<composer.bottom,
   'one control row inside the box');
  check(pick('[value=unpark]').hidden===(item===other),'Unpark only shows on the parked item');
  check(pick('[data-parked-detail]').hidden===(item===other),'parking line only shows on the parked item');
  const padding=item===row ? '6px' : '12px';
  check(['[value=remove]','[data-later-toggle]'].every(selector=>
   getComputedStyle(pick(selector)).paddingInlineStart===padding),'The row uses its expected control padding.');
  if(item===row){
   const top=pick('[value=top]');
   check(top?.textContent==='Make top priority' && near(rectangle(top).top,remove.top),
    'The parked row shows Make top priority on the control row.');
   check(near(park.left-rectangle(pick('[value=unpark]')).right,6),'parking controls are adjacent');
   check(recordDetails(item).querySelectorAll('[data-parked-detail]:not([hidden])').length===1,
    'The expanded row shows one parking line.');
   pick('[data-later-toggle]').click();
   const menu=rectangle(pick('[data-later-menu]')),later=rectangle(pick('.list-park'));
   check(near(menu.right,later.right) && menu.bottom<=later.top,'picker opens above Park at its right edge');
   pick('[data-later-toggle]').click();
  }
 }
 const unpark=form.querySelector('[value=unpark]');
 show('parked');
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
 check(!row.querySelector('[data-list-check]'),'The parked row omits the future check.');
 unpark.focus();
 const first=submit('unpark');
 losePost();await flush();
 check(!row.hidden && !unpark.hidden,'a lost response leaves Unpark available');
 check(document.activeElement===unpark,'a lost response returns focus to Unpark');
 check(submit('unpark').id===first.id,'an exact Unpark retry keeps its request ID');
 finishPost(SAVED_UNPARK);await flush();
 check(row.hidden && document.activeElement===document.querySelector('#filter-show-parked'),'focus moves to Parked');
 const status=document.querySelector('[data-hidden-action-status][role="status"]');
 check(!status.hidden && status.textContent==='Item #1 unparked.','Parked confirms Unpark.');
 show('all');
 row.querySelector('.list-toggle').click();
 check(status.hidden,'All shows the confirmation in the row');
 const nextCheck=row.querySelector('[data-list-check]');
 check(nextCheck.getClientRects().length>0 &&
  nextCheck.querySelector('.warning')?.textContent==='Check overdue Nov 16 14:00 EST',
  'Unpark shows the current check with the warning style before a refresh.');
 form.elements.words.value='Keep these words.';
 form.elements.until.value='2026-12-03';
 submit('park');
 check(!nextCheck.getClientRects().length,'The row hides the check while Park is pending.');
 finishPost({item_state:'Working',parked:'true',parked_until:'Dec 3 00:00 EST',check_html:''});await flush();
 show('parked');
 check(!recordIsOpen(row) && !row.querySelector('[data-list-check]'),
  'The Park response collapses the row and removes the check before a refresh.');
 document.querySelector('[data-sort="4"]').click();
 row.querySelector('.list-toggle').click();
 unpark.focus();
 submit('unpark');
 show('all');
 finishPost({item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'cleared'});await flush();
 check(!row.hidden && recordIsOpen(row),'Unpark in All keeps the row open');
 check(document.querySelector('[data-list-item]')===row,'Unpark preserves the item order by title');
 check(document.activeElement===document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]'),'Focus stays on a control for the item.');
 check(unpark.hidden && form.querySelector('[data-parked-detail]').hidden,'the parking controls update');
 check(form.elements.until.value==='' && form.elements.words.value==='Keep these words.',
       'Unpark clears the parking draft and keeps the words');
 show('working');
 check(!row.hidden && recordIsOpen(row),'Working shows the expanded unparked row');
""".replace("SAVED_UNPARK", saved), reduced_motion=True, add_item=False, window_size=(1440, 1120), markup=markup)
        self.browser_waiting_parking_refresh(unpark=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_park_collapses_the_active_waiting_row_and_keeps_unsent_words(self) -> None:
        self.browser_waiting_parking_refresh(unpark=False, active_park=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_park_readback_collapses_the_active_waiting_row_and_keeps_unsent_words(self) -> None:
        self.browser_waiting_parking_refresh(unpark=False, active_park=True, lost=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reports_expired_parking_and_keeps_the_parking_draft(self) -> None:
        item = self.add("Parking expires before Unpark", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        self.browser_action_sequence('''
 show('parked');
 form.elements.until.value='2026-12-03';
 submit('unpark');
 finishPost({item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'expired'});
 await flush();
 const status=document.querySelector('[data-hidden-action-status]');
 check(row.hidden && !status.hidden && status.textContent==='Item #1: Parking time already expired.',
       'Parked reports that the parking time already expired.');
 show('all');
 check(form.querySelector('[data-send-status]').textContent==='Parking time already expired',
       'All reports that the parking time already expired.');
 check(form.elements.until.value==='2026-12-03','An expired time leaves the parking draft intact.');
''', reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reports_unpark_replay_with_newer_parking(self) -> None:
        item = self.add("Reparked before the retry", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        self.browser_action_sequence('''
 show('parked');
 const unpark=form.querySelector('[value=unpark]');
 form.elements.until.value='2026-12-03';
 unpark.focus();
 const first=submit('unpark');
 losePost();await flush();
 check(submit('unpark').id===first.id,'The retry sends the original request ID.');
 finishPost({item_state:'Working',parked:'true',parked_until:'Dec 4 00:00 EST',
  unpark_outcome:'cleared_newer_parking_active'});
 await flush();
 const message=form.querySelector('[data-send-status]').textContent;
 check(message==='The original Unpark cleared parking. A newer parking time is active',
       'The replay reports the original result and the newer parking time.');
 check(!row.hidden && !unpark.hidden && document.activeElement===unpark,
       'The reparked row stays in view and Unpark keeps focus.');
 check(form.querySelector('[data-parked-detail]').textContent==='Parked until Dec 4 00:00 EST',
       'The row shows the newer parking time.');
 check(form.elements.until.value==='2026-12-03','The replay preserves the parking draft.');
''', reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reports_unpark_with_no_parking_time(self) -> None:
        item = self.add("Parking cleared by another tab", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        self.browser_action_sequence('''
 show('parked');
 form.elements.until.value='2026-12-03';
 submit('unpark');
 finishPost({item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'no_active_parking'});
 await flush();
 const status=document.querySelector('[data-hidden-action-status]');
 check(row.hidden && !status.hidden && status.textContent==='Item #1: No active parking time to clear.',
       'The result shows that there was no active parking time.');
 check(form.elements.until.value==='2026-12-03','The request preserves the parking draft.');
''', reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_preserves_both_overlapping_unpark_confirmations(self) -> None:
        for number in (1, 2):
            item = self.add(f"Parked item {number}", number=number)
            _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        self.browser_action_sequence('''
 show('parked');
 const second=document.querySelector('[data-number="2"]');
 submit('unpark');
 check(row.hidden && !second.hidden,'The first press removes the first row from Parked.');
 const finishFirst=finishPost;
 second.querySelector('.list-toggle').click();
 submit('unpark',recordDetails(second).querySelector('[data-feedback-form]'));
 check(row.hidden && second.hidden,'The second press removes the second row from Parked.');
 const result={item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'cleared'};
 const status=document.querySelector('[data-hidden-action-status]');
 finishFirst(result);await flush();
 check(row.hidden && second.hidden && !status.hidden && status.textContent==='Item #1 unparked.',
       'The first request shows its result while the second request runs.');
 finishPost(result);await flush();
 check(second.hidden && !status.hidden && status.textContent==='Item #1 unparked. Item #2 unparked.',
       'Both results stay visible after both rows leave Parked.');
 show('all');
 second.querySelector('.list-toggle').click();
 check(!status.hidden && status.textContent==='Item #1 unparked.' &&
       !second.hidden && recordIsOpen(second) &&
       recordDetails(second).querySelector('[data-send-status]').textContent==='Unparked',
       'All shows the first result above the table and the second result in the visible details.');
 show('parked');
 check(!status.hidden && status.textContent==='Item #1 unparked. Item #2 unparked.',
       'Parked shows both results again.');
''', reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_brings_parked_filter_into_view(self) -> None:
        for number in range(1, 25):
            item = self.add(f"Parked item {number}", number=number)
            _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        steps = '''
 document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]').click();
 show('parked');
 const sort=document.querySelector('[data-sort="0"]');
 sort.click();sort.click();
 const filter=document.querySelector('#filter-show-parked');
 if(SHORT_VIEWPORT) check(innerHeight<=260,'The short viewport is at most 260 px tall.');
 const unpark=form.querySelector('[value=unpark]');
 row.querySelector('.list-toggle').scrollIntoView({block:'center',behavior:'instant'});
 row.querySelector('.list-toggle').click();
 unpark.focus({preventScroll:true});
 check(filter.getBoundingClientRect().bottom<0,'The Parked filter scrolls out of view.');
 submit('unpark');
 finishPost({item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'cleared'});
 await flush();
 const withinViewport=element=>{
  const {top,bottom}=element.getBoundingClientRect();
  return !element.hidden && top>=0 && bottom<=innerHeight;
 };
 const status=document.querySelector('[data-hidden-action-status]');
 const bounds=filter.getBoundingClientRect();
 const hit=document.elementFromPoint(bounds.left+bounds.width/2,bounds.top+bounds.height/2);
 const screen=JSON.stringify({innerWidth,innerHeight,scrollY,
  focus:document.activeElement.id,top:bounds.top,
  hit:hit?.outerHTML.slice(0,150),pageStatus:document.querySelector('[data-page-status]').getBoundingClientRect().height});
 check(row.hidden && document.activeElement===filter && withinViewport(filter) && filter.contains(hit),
       'Unpark moves focus and brings the Parked filter into view. '+screen);
 check(withinViewport(status) && status.textContent==='Item #1 unparked.',
       'The Unpark confirmation is visible. '+screen);
'''
        for window_size in ((1440, 900), (500, 260)):
            with self.subTest(window_size=window_size):
                viewport_steps = steps.replace("SHORT_VIEWPORT", "true" if window_size[1] <= 260 else "false")
                self.browser_action_sequence(viewport_steps, reduced_motion=True, add_item=False, window_size=window_size)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_remove_hides_unpark_and_updates_the_state_sort_key(self) -> None:
        active = self.add("Active parked item", number=1)
        closed = self.add("Closed parked item", number=2)
        for item in (active, closed):
            _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        _ = the_list.close(MORTY.id, closed.id, "Removed from the List.", source="nate")
        self.browser_action_sequence('''
 show('all');
 check(!document.querySelector('[data-number="2"]'),'A Closed record with a parking time has no row.');
 show('parked');
 const unpark=form.querySelector('[value=unpark]');
 await finishRowMotion();
 submit('remove');
 check(unpark.hidden,'Remove hides Unpark immediately.');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 check(!unpark.hidden,'A refusal restores Unpark.');
 await finishRowMotion();
 submit('remove');
 finishPost({item_state:'Closed',parked:'true',unread:'false'});await flush();
 check(unpark.hidden && row.dataset.parked==='true','A confirmed Remove leaves Unpark hidden.');
 const sortValues=JSON.parse(row.dataset.sortValues);
 check(sortValues[4]==='active parked item' && sortValues[5]==='closed',
       'Remove keeps the Item key and updates the State key.');
''', add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_refresh_keeps_the_open_row_at_the_same_pixel(self) -> None:
        root = self.root / 'reviews'
        for number in range(7, 28):
            title = 'A row that returns above the open item' if number == 13 else f'List item {number}'
            _ = self.add(title, number=number)
        _ = the_list.close(MORTY.id, 'L13', 'The row returns later.', source='nate')

        def page() -> str:
            return self.render_card_fixture(root, include_counts=False).decode().replace(
                '</head>', '<style>.list-row td { line-height: 22px; }</style></head>')

        initial = page()
        _ = the_list.reopen(MORTY.id, 'L13', source='nate')
        added = page()
        # Item 941: All keeps a Closed row, so only a deleted record leaves the page.
        (the_list.folder(MORTY.id) / 'L12.md').unlink()
        removed_above = page()
        _ = the_list.update(MORTY.id, 'L14', {
            'title': 'The refreshed title above the open row uses enough words to wrap across several lines.',
        }, source='morty')
        _ = the_list.update(MORTY.id, 'L15', {
            'title': 'The refreshed title also changes the open row.',
            'latest_status': 'The fresh List result. ' + 'The producer reports another completed check. ' * 12,
        }, source='morty')
        fresh = page()
        (the_list.folder(MORTY.id) / 'L15.md').unlink()
        removed = page()
        steps = r'''
 const findRow=()=>document.querySelector('[data-number="15"]');
 const toggle=()=>findRow().querySelector('.list-toggle');
 const detail=()=>recordDetails(findRow());
 const refreshList=async markup=>{
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 };
 check(recordIsOpen(findRow()) && detail().contains(form) &&
  detail().closest('[data-detail]').previousElementSibling===findRow().querySelector('.list-row') &&
  !document.querySelector('dialog[open]'),'The row opens its form directly below its summary.');
 toggle().click();
 check(!recordIsOpen(findRow()) && findRow().querySelector('[data-detail]').hidden,'The toggle collapses the detail row.');
 findRow().querySelector('.list-row td:last-child').click();
 check(recordIsOpen(findRow()),'A click on the row opens its detail.');
 const second=document.querySelector('[data-number="16"]');
 const follow=async key=>{
  const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=new URLSearchParams({item:key}).toString();
  await changed;
 };
 await follow(second.dataset.key);
 check(recordIsOpen(second) && !recordIsOpen(findRow()),'The address expands only the linked row.');
 await follow(findRow().dataset.key);
 check(detail().contains(form) && !recordIsOpen(second),'The first link restores its expanded row.');
 const words=form.elements.words;
 words.value='Keep these words.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 form.scrollIntoView({block:'start',behavior:'instant'});
 scrollBy({top:90,behavior:'instant'});
 words.focus({preventScroll:true});words.setSelectionRange(2,5);
 const rowSummary=number=>document.querySelector('[data-number="'+number+'"] .list-row');
 const currentTop=()=>rowSummary(15).getBoundingClientRect().top;
 scrollBy({top:currentTop()-125,behavior:'instant'});
 const top=currentTop(),heightAbove=rowSummary(14).getBoundingClientRect().height;
 const heightOfDetail=detail().getBoundingClientRect().height;
 check(rowSummary(12).getBoundingClientRect().top<top && rowSummary(14).getBoundingClientRect().top<top &&
  top>0 && top<innerHeight && !rowSummary(13),'The open row is below the affected rows.');
 const checkTop=message=>check(recordIsOpen(findRow()) && currentTop()===top,
  message+' Expected '+top+' px. Found '+currentTop()+' px.');
 const beforeAdd=scrollY;
 await refreshList(ADDED_PAGE);
 checkTop('The open row keeps its position after a row appears above it.');
 check(rowSummary(13).getBoundingClientRect().top<top && scrollY>beforeAdd,'The new row appears above it.');
 const beforeRemove=scrollY;
 await refreshList(REMOVED_ABOVE);
 checkTop('The open row keeps its position after a row disappears above it.');
 check(!rowSummary(12) && scrollY<beforeRemove,'The refresh removes the row above it.');
 await refreshList(FRESH_PAGE);
 checkTop('The open row keeps its position after the two rows change height.');
 const refreshedWords=detail().querySelector('[data-feedback-form] textarea');
 check(rowSummary(14).getBoundingClientRect().height>heightAbove,'The row above grows.');
 check(detail().getBoundingClientRect().height!==heightOfDetail && detail().textContent.includes('The fresh List result.'),
  'The open detail displays the new content and changes height.');
 check(refreshedWords.value==='Keep these words.' && document.activeElement===refreshedWords &&
  refreshedWords.selectionStart===2 && refreshedWords.selectionEnd===5,'The draft keeps focus and selection.');
 check(!document.querySelector('[data-show-record-updates]'),'The expanded row has no update control.');
 await refreshList(REMOVED_PAGE);
 check(!findRow() && !document.querySelector('[data-record-inline-view]'),'The refresh closes a removed row.');
'''
        for key, value in (('ADDED_PAGE', added), ('REMOVED_ABOVE', removed_above),
                           ('FRESH_PAGE', fresh), ('REMOVED_PAGE', removed)):
            steps = steps.replace(key, json.dumps(value).replace('</', '<\\/'))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial,
                                     open_number=15, window_size=(1280, 720))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_refresh_keeps_the_open_row_at_the_scroll_limits(self) -> None:
        root = self.root / "reviews"
        for number in range(1, 14):
            _ = self.add(f"List item {number}", number=number)

        def page() -> str:
            return self.render_card_fixture(root, include_counts=False).decode()

        cases = (("top", 2, (1,)), ("bottom", 9, (10, 11, 12, 13)))
        for edge, opened, removed in cases:
            with self.subTest(edge=edge):
                before = page()
                # Item 941: All keeps a closed row, so the rows leave as deleted records.
                for number in removed:
                    (the_list.folder(MORTY.id) / f"L{number}.md").unlink()
                after = page()
                steps = r"""
 const edge=EDGE,scroller=document.scrollingElement;
 const summary=()=>document.querySelector('[data-number="OPEN_NUMBER"] .list-row');
 const bottom=()=>scroller.scrollHeight-scroller.clientHeight;
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 scrollTo({top:edge==='top' ? 0 : bottom(),behavior:'instant'});
 await frame();
 const top=summary().getBoundingClientRect().top;
 check(top>0 && top<innerHeight && scrollY===(edge==='top' ? 0 : bottom()),
  'The open row is visible at the '+edge+' limit. Its top is '+top+' px.');
 refreshMarkup=AFTER_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 await frame();
 const newTop=summary().getBoundingClientRect().top;
 check(recordIsOpen(summary().parentElement) && newTop===top,
  'The open row stays at '+top+' px at the '+edge+' limit. Found '+newTop+' px.');
 check(REMOVED_ROWS.every(number=>!document.querySelector('[data-number="'+number+'"]')),
  'The refresh removes the rows.');
 const main=document.querySelector('main');
 const openHeight=main.getBoundingClientRect().height;
 const detailHeight=summary().nextElementSibling.getBoundingClientRect().height;
 summary().querySelector('.list-toggle').click();
 await frame();
 check(openHeight-main.getBoundingClientRect().height>detailHeight,'Closing the row removes the remaining space.');
"""
                for key, value in (("EDGE", edge), ("AFTER_PAGE", after), ("REMOVED_ROWS", removed)):
                    steps = steps.replace(key, json.dumps(value).replace("</", "<\\/"))
                self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=before,
                                             open_number=opened, window_size=(1280, 1370))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_refresh_preserves_the_open_row_when_the_page_fits(self) -> None:
        root = self.root / "reviews"
        items = [self.add(f"List item {number}", number=number) for number in range(1, 9)]
        before = self.render_card_fixture(root, include_counts=False).decode()
        # Item 941: All keeps a closed row, so the rows leave as deleted records.
        for item in items[1:]:
            (the_list.folder(MORTY.id) / f"{item.id}.md").unlink()
        after = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const scroller=document.scrollingElement;
 const summary=()=>document.querySelector('[data-number="1"] .list-row');
 const bottom=()=>scroller.scrollHeight-scroller.clientHeight;
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 scrollTo({top:bottom(),behavior:'instant'});
 await frame();
 const top=summary().getBoundingClientRect().top;
 check(top>0 && top<innerHeight && scrollY===bottom() && scrollY>0,'The open row is visible at the bottom limit.');
 refreshMarkup=AFTER_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 await frame();
 const list=document.querySelector('[data-list]'),main=list.closest('main');
 const pageHeight=list.getBoundingClientRect().bottom+scrollY+parseFloat(getComputedStyle(main).paddingBottom);
 check(pageHeight<scroller.clientHeight && !document.querySelector('[data-number="2"]'),
  'The shortened page is smaller than the viewport before adding scroll space.');
 const newTop=summary().getBoundingClientRect().top;
 check(recordIsOpen(summary().parentElement) && newTop===top,
  'The open row stays at '+top+' px after the page becomes shorter than the viewport. Found '+newTop+' px.');
 scrollTo({top:0,behavior:'instant'});
 await frame();
 check(scroller.scrollHeight===scroller.clientHeight,'The scroll removes all space below the list.');
"""
        self.browser_action_sequence(steps.replace("AFTER_PAGE", json.dumps(after).replace("</", r"<\/")),
                                     reduced_motion=True, add_item=False, markup=before, window_size=(1280, 1600))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_scroll_input_removes_the_top_space_on_a_short_page(self) -> None:
        root = self.root / "reviews"
        _ = self.add("The row above", number=1)
        _ = self.add("The open row", number=2)
        before = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.close(MORTY.id, "L1", "The work has finished.", source="nate")
        after = self.render_card_fixture(root, include_counts=False).decode()
        steps = r"""
 const scroller=document.scrollingElement,main=document.querySelector('main');
 const summary=()=>document.querySelector('[data-number="2"] .list-row');
 const toggle=()=>summary().querySelector('.list-toggle');
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const refresh=async markup=>{
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
  await frame();
 };
 const intents=[
  new WheelEvent('wheel',{deltaY:60,bubbles:true}),
  new Event('touchmove',{bubbles:true}),
  new KeyboardEvent('keydown',{key:'PageDown',bubbles:true}),
 ];
 for(const [index,intent] of intents.entries()){
  if(index){
   await refresh(BEFORE_PAGE);
   toggle().click();
   await frame();
  }
  const top=summary().getBoundingClientRect().top;
  await refresh(AFTER_PAGE);
  const afterRefresh=summary().getBoundingClientRect().top,withSpace=main.getBoundingClientRect().height;
  check(afterRefresh===top && recordIsOpen(summary().parentElement),
   'The row stays at '+top+' px before '+intent.type+'. Found '+afterRefresh+' px.');
  check(!scrollY && scroller.scrollHeight===scroller.clientHeight,'The open page fits in the viewport.');
  document.body.dispatchEvent(intent);
  check(main.getBoundingClientRect().height<withSpace && summary().getBoundingClientRect().top<top && !scrollY,
   'The first '+intent.type+' removes the top space without a scroll event.');
  toggle().click();
 }
 await refresh(BEFORE_PAGE);
 toggle().click();
 await refresh(AFTER_PAGE);
 main.style.paddingBottom='900px';
 scrollTo({top:160,behavior:'instant'});
 const top=summary().getBoundingClientRect().top,withSpace=main.getBoundingClientRect().height;
 await frame();
 check(main.getBoundingClientRect().height<withSpace && summary().getBoundingClientRect().top===top,
  'When the document can scroll, removing the space keeps the row at the same pixel.');
"""
        for key, markup in (("BEFORE_PAGE", before), ("AFTER_PAGE", after)):
            steps = steps.replace(key, json.dumps(markup).replace("</", r"<\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=before,
                                     open_number=2, window_size=(1280, 1700))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_save_keeps_the_open_row_in_place_during_the_animation(self) -> None:
        steps = r"""
 let height=Infinity;
 for(const fraction of [0,.25,.5,.75]){
  animation.currentTime=duration*fraction;
  await frame();
  const nextHeight=clip.getBoundingClientRect().height;
  check(nextHeight<height,'The row above shrinks at '+fraction+'.');
  height=nextHeight;
  check(currentTop()===top,'The open row stays at '+top+' px at '+fraction+'. Found '+currentTop()+' px.');
 }
 animation.finish();
 await flush();
 await frame();
 check(!document.querySelector('[data-record-motion]') && recordIsOpen(summary().parentElement) && currentTop()===top,
  'The animation ends with the row still open at '+top+' px. Found '+currentTop()+' px.');
"""
        self.browser_list_save_animation((steps,), scroll_start="row")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_scrollbar_drag_releases_the_open_row_during_animation(self) -> None:
        steps = r"""
 animation.currentTime=duration*.5;
 await frame();
 check(currentTop()===top && main.firstElementChild!==firstContent,
  'The animation adds space above the list and keeps the open row at the same pixel.');
 const heightBeforeDrag=clip.getBoundingClientRect().height;
 const space=main.firstElementChild.getBoundingClientRect().height;
 scrollTo({top:240,behavior:'instant'});
 check(scrollY===240,'The scrollbar moves to the requested position.');
 if(FINISH_IMMEDIATELY) animation.finish();
 const draggedTop=currentTop();
 await frame();
 const scrollAfterDrag=scrollY;
 // The new rows can give the space a fraction of a pixel; the page scrolls by whole pixels.
 check(main.firstElementChild===firstContent && Math.abs(scrollAfterDrag-(240-space))<1,
  'The drag removes the top space and keeps the resulting scroll position. Space: '+space+' px, scroll: '+scrollAfterDrag+'.');
 if(!FINISH_IMMEDIATELY){
  check(Math.abs(currentTop()-draggedTop)<1,'Removing the top space keeps the row at the pixel selected by the drag.');
  animation.currentTime=duration*.75;
  await frame();
  check(clip.getBoundingClientRect().height<heightBeforeDrag && currentTop()<draggedTop &&
   scrollY===scrollAfterDrag && main.firstElementChild===firstContent,
   'The animation continues without changing the scroll position or adding space.');
  animation.finish();
 }
 await flush();
 await frame();
 check(scrollY===scrollAfterDrag && recordIsOpen(summary().parentElement) && main.firstElementChild===firstContent,
  'The animation ends without changing the new scroll position.');
"""
        cases = tuple(steps.replace("FINISH_IMMEDIATELY", json.dumps(finish)) for finish in (False, True))
        self.browser_list_save_animation(cases, scroll_start="top")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_animation_keeps_the_open_row_at_the_bottom_limit(self) -> None:
        steps = r"""
 check(startingScroll>0 && startingScroll===startingLimit,'The page starts at its bottom limit.');
 let height=Infinity;
 for(const fraction of [0,.25,.5,.75]){
  animation.currentTime=duration*fraction;
  await frame();
  const nextHeight=clip.getBoundingClientRect().height;
  check(nextHeight<height,'The row above shrinks at '+fraction+'.');
  height=nextHeight;
  check(currentTop()===top,'The open row stays at '+top+' px at '+fraction+'. Found '+currentTop()+' px.');
 }
 animation.finish();
 await flush();
 await frame();
 check(!document.querySelector('[data-record-motion]') && recordIsOpen(summary().parentElement) && currentTop()===top,
  'The row stays at '+top+' px when the animation ends. Found '+currentTop()+' px.');
"""
        self.browser_list_save_animation((steps,), scroll_start="bottom", open_number=17)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_lost_park_reply_keeps_the_other_open_row_at_the_same_pixel(self) -> None:
        root = self.root / "reviews"
        for number in range(1, 17):
            item = self.add(f"List item {number}", number=number)
            if number == 5:
                _ = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
        parked = self.add("The item to park", the_list.ItemState.NEW,
                          marks=frozenset({the_list.ItemMark.BLOCKED}), number=17)
        before = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.park(MORTY.id, parked.id, NOW + timedelta(days=2), source="nate")
        _ = the_list.update(MORTY.id, parked.id, {"state": the_list.ItemState.WORKING, "marks": the_list.NO_ITEM_MARKS}, source="morty")
        recovered = {**list_page.saved_action_state(MORTY.id, parked.id), "park_request_saved": True}
        steps = r"""
 const other=document.querySelector('[data-number="5"]'),summary=item=>item.querySelector('.list-row');
 const topOf=item=>summary(item).getBoundingClientRect().top;
 const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 document.querySelector('[data-sort="5"]').click();
 submit('park-until-delivered');
 other.querySelector('.list-toggle').click();
 scrollBy({top:topOf(other)-140,behavior:'instant'});
 await frame();
 const top=topOf(other);
 check(top>0 && top<innerHeight && topOf(row)<top,'The parked row starts above the open row.');
 readback=(key,request)=>{
  check(key===row.dataset.key && request===requests[0].get('request'),'The read uses the original Park request.');
  return RECOVERED;
 };
 await loseParkPost();
 losePost();
 await flush();
 await frame();
 check(row.dataset.state==='Working' && topOf(row)>topOf(other),'Recovery sorts the parked row below the open row.');
 check(recordIsOpen(other) && topOf(other)===top,
  'Park recovery keeps the other open row at '+top+' px. Found '+topOf(other)+' px.');
"""
        steps = steps.replace("RECOVERED", json.dumps(recovered).replace("</", "<\\/"))
        self.browser_action_sequence(steps, add_item=False, markup=before,
                                     open_number=17, window_size=(1280, 800))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_filter_closes_the_open_row_after_a_refresh(self) -> None:
        root = self.root / "reviews"
        _ = self.add("Open item", owner=OTHER.id, number=1)
        visible = self.add("Original title", number=2)
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, visible.id, {"title": "Updated title"}, source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r'''
 const first=()=>document.querySelector('[data-number="1"]');
 const second=()=>document.querySelector('[data-number="2"]');
 const title=()=>second().querySelector('strong').textContent;
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 check(recordIsOpen(first()) && title()==='Updated title','The refresh applies the new title and keeps the first row open.');
 const owner=document.getElementById('filter-owner-all');
 const filter=owner.parentElement.querySelector('[data-filter-value="staff:'+second().dataset.owner+'"]');
 filter.click();
 await flush();
 check(first().hidden && !recordIsOpen(first()) && first().querySelector('[data-detail]').hidden,
  'The filter closes the hidden row.');
 check(!second().hidden && title()==='Updated title' && pageReads===1,
  'The visible row keeps its updated title after one read.');
 check(!new URLSearchParams(location.hash.slice(1)).has('item'),'The address clears the closed item.');
'''
        steps = steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_refresh_applies_new_data_to_the_open_row_in_place(self) -> None:
        root = self.root / "reviews"
        item = self.add("Original title", number=1)
        initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, item.id, {"title": "Updated title", "latest_status": "The refreshed status.",
                                                "marks": frozenset({the_list.ItemMark.BLOCKED})}, source="morty")
        fresh = self.render_card_fixture(root, include_counts=False).decode()
        steps = r'''
 const input=form.elements.words;
 input.value='Keep these words';input.dispatchEvent(new Event('input'));
 input.focus();input.setSelectionRange(5,10);
 const summary=row.querySelector('.list-row'),revision=row.dataset.detailRevision;
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const current=document.querySelector('[data-number="1"]'),words=recordDetails(current).querySelector('[name="words"]');
 check(current===row && recordIsOpen(row) && pageReads===1,'The refresh keeps the open row node and keeps it open.');
 check(row.querySelector('.list-row')!==summary && row.querySelector('strong').textContent==='Updated title' &&
  [...row.querySelectorAll('.list-row .list-state')].map(pill=>pill.textContent).join()==='Blocked',
  'The open row shows the new summary and mark.');
 check(row.dataset.state==='Working' && row.dataset.detailRevision!==revision,'The open row takes the new data attributes.');
 check(recordDetails(row).textContent.includes('The refreshed status.'),'The open row shows the new detail.');
 check(words?.value==='Keep these words' && document.activeElement===words &&
  words.selectionStart===5 && words.selectionEnd===10,'The draft, its focus and its selection stay.');
'''
        steps = steps.replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_preserves_unpark_focus_during_periodic_refresh(self) -> None:
        item = self.add("Parked item", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=2), source="nate")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "The refreshed status."}, source="morty")
            fresh = self.render_card_fixture(self.root / "reviews").decode()
        markup = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="1"', markup, count=1)
        setup = r'''<script>
window.fetch=async()=>new Response(FRESH);
</script>'''.replace('FRESH', json.dumps(fresh).replace('</', '<\\/'))
        probe = r'''<script>
const original=document.querySelector('[data-list]');
original.querySelector('#filter-show-parked').click();
original.querySelector('.list-toggle').click();
const button=document.querySelector('[data-record-inline-detail] [value=unpark]');
button.focus();
const focusedBefore=document.activeElement===button;
const observer=new MutationObserver(()=>{
 if(original.isConnected) return;
 observer.disconnect();
 const unpark=document.querySelector('[data-record-inline-detail] [value=unpark]');
 const failures=[];
 if(!unpark?.closest('[data-record-inline-detail]').textContent.includes('The refreshed status.'))
  failures.push('The expanded row shows the new status.');
 if(!focusedBefore || document.activeElement!==unpark || !button.id || unpark.id!==button.id)
  failures.push('The refresh restores focus to Unpark with the same ID.');
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
});
observer.observe(original.parentElement,{childList:true});
</script>'''
        self.browser_actions(markup, setup, probe)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_keeps_a_deadline_refresh_due_until_the_menu_closes(self) -> None:
        root = self.root / "reviews"
        item = self.add("Timed park", number=1)
        initial = self.render_card_fixture(root, include_counts=False).decode()
        deadline = NOW + timedelta(minutes=1)
        _ = the_list.park(MORTY.id, item.id, deadline, source="nate")
        timed = self.render_card_fixture(root, include_counts=False).decode()
        with patch.object(time, "time", return_value=deadline.timestamp()):
            expired = self.render_card_fixture(root, include_counts=False).decode()
        initial = re.sub(r'data-refresh-seconds="[^"]+"', 'data-refresh-seconds="0"', initial, count=1)
        setup = r'''<script>
const replies=[];
let clock=1000;
Object.defineProperty(performance,'now',{value:()=>clock});
window.fetch=()=>new Promise(resolve=>replies.push(resolve));
</script>'''
        probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,text)=>{if(!ok) failures.push(text);};
 const [timed,expired]=SNAPSHOTS;
 const nextTask=()=>new Promise(resolve=>setTimeout(resolve,0));
 const reply=(index,markup)=>replies[index]?.({ok:true,text:async()=>markup});
 document.dispatchEvent(new Event('visibilitychange'));
 clock+=61000;
 reply(0,timed);
 await nextTask();await nextTask();
 check(replies.length===2,'A response that arrives after the deadline requests a refresh at once.');
 if(replies.length===2){
  const original=document.querySelector('[data-list]');
  original.querySelector('.list-toggle').click();
  const toggle=original.querySelector('[data-later-toggle]');
  toggle.click();
  check(toggle.getAttribute('aria-expanded')==='true','The Park menu opens during the request.');
  reply(1,expired);
  await nextTask();
  check(original.isConnected && replies.length===2,'The List keeps the row while the menu is open.');
  toggle.click();
  await nextTask();
  check(replies.length===3,'Closing the menu requests the refresh that the List owes.');
  reply(2,expired);
  await nextTask();
  check(document.querySelector('[data-number="1"]').dataset.parked==='false' && replies.length===3,
   'The List applies the expired state after one refresh on close.');
 }
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
})();
</script>'''.replace("SNAPSHOTS", json.dumps((timed, expired)).replace("</", "<\\/"))
        self.browser_actions(initial, setup, probe, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_retries_a_lost_tell_after_a_refused_park(self) -> None:
        self.browser_action_sequence('''
 form.elements.words.value='Tell morty once.';
 const tell=submit('tell');losePost();await flush();
 form.elements.until.value='2026-12-03';
 const park=submit('park');
 check(park.id!==tell.id,'Park uses its own request ID');
 finishPost({reason:'Fixture refuses Park'});await flush();
 await finishRowMotion();
 check(submit('park').id!==park.id,'a refused Park leaves no unconfirmed request');
 finishPost({reason:'Fixture refuses Park again'});await flush();
 await finishRowMotion();
 form.elements.until.value='';
 const retry=submit('tell');
 check(retry.id===tell.id && retry.token===tell.token,'Tell retains its signed ID across refusals');
 finishPost({item_state:'Working',parked:'false'});await flush();
 form.elements.words.value='Tell morty once.';
 check(submit('tell').id!==tell.id,'a confirmed Tell leaves no unconfirmed request');
 finishPost({item_state:'Working',parked:'false'});await flush();
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_retries_two_lost_park_dates_after_a_confirmed_remove(self) -> None:
        root = self.root / "reviews"
        item = self.add("Test List action retries", number=1)
        before = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.", source="nate")
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        reopened = json.dumps(self.render_card_fixture(root, include_counts=False).decode()).replace("</", "<\\/")
        self.browser_action_sequence('''
 const originalParks=[];
 for(const date of ['2026-12-03','2026-12-04']){
  form.elements.until.value=date;
  const original=submit('park');
  originalParks.push(original);
  await loseParkPost();
  const replay=requests.at(-1);
  check(replay.get('request')===original.id && replay.get('token')===original.token &&
   replay.get('until')===date,'Park automatically retries the signed request for '+date);
  losePost();await flush();await finishRowMotion();
 }
 const [first,second]=originalParks;
 check(first.id!==second.id,'Each Park date gets its own request ID');
 const remove=submit('remove');
 check(!originalParks.some(park=>park.id===remove.id),'Remove uses its own request ID');
 finishPost({item_state:'Closed',parked:'true',unread:'false'});await flush();
 await finishRowMotion();
 // Item 941: All keeps the removed row as Closed.
 check(!document.querySelector('[data-record-inline-view]') && !row.hidden && row.dataset.state==='Closed',
  'The confirmed Remove closes the dialog, and All shows the row as Closed.');
 refreshMarkup=REOPENED_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 refreshMarkup=undefined;
 show('all');
 const reopened=document.querySelector('[data-number="1"]');
 check(reopened!==row && !reopened.hidden && reopened.dataset.state==='New',
  'The List refresh shows the item that morty reopened.');
 for(const [date,original] of [['2026-12-03',first],['2026-12-04',second]]){
  reopened.querySelector('.list-toggle').click();
  const retryForm=recordDetails(reopened).querySelector('[data-feedback-form]');
  check(document.querySelector('[data-record-inline-view]') && retryForm!==form,'The retry uses the open dialog after the refresh.');
  retryForm.elements.until.value=date;
  const retry=submit('park',retryForm);
  check(retry.id===original.id && retry.token===original.token,'Park retains the signed ID for '+date);
  finishPost({item_state:'New',parked:'true',unread:'false'});await flush();
  await finishRowMotion();
 }
'''.replace('REOPENED_PAGE', reopened), add_item=False, markup=before)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_shows_a_lost_remove_notice_when_its_details_are_closed(self) -> None:
        self.browser_action_sequence('''
 show('working');
 submit('remove');
 check(row.hidden,'the row leaves Working during Remove');
 check(document.querySelector('[data-record-motion]'),'Remove starts its exit animation');
 await finishRowMotion();
 losePost();await flush();
 await finishRowMotion();
 check(!row.hidden && row.dataset.unread==='true' && row.dataset.unread==='true',
  'a lost Remove restores the row and unread mark');
 row.querySelector('.list-row').click();
 check(!recordIsOpen(row),'the user can close the details after a lost response');
 const hiddenStatus=document.querySelector('[data-hidden-action-status]');
 check(!hiddenStatus.hidden && hiddenStatus.textContent==='Item 1: Save not confirmed: Fixture lost response',
  'the table shows the lost response while the details are closed');
 row.querySelector('.list-toggle').click();
 check(hiddenStatus.hidden && form.querySelector('[data-send-status]').getClientRects().length>0,
  'opening the details shows the inline notice only');
 row.querySelector('.list-toggle').click();
 check(!hiddenStatus.hidden,'closing the details restores the notice above the table');
 row.querySelector('.list-toggle').click();
 submit('remove');finishPost({reason:'Fixture refuses Remove'});await flush();
 check(row.dataset.state==='Working' && row.dataset.unread==='true' && row.dataset.unread==='true',
  'a refused Remove retry restores the last saved unread state');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_switching_rows_moves_a_lost_remove_notice(self) -> None:
        _ = self.add("Test List action retries", number=1)
        _ = self.add("Second List item", number=2)
        self.browser_action_sequence('''
 show('all');
 submit('remove');
 await finishRowMotion();
 losePost();await flush();
 await finishRowMotion();
 const above=document.querySelector('[data-hidden-action-status]');
 const inline=form.querySelector('[data-send-status]');
 const message='Save not confirmed: Fixture lost response';
 const inlineOnly=()=>above.hidden && inline.textContent===message && inline.getClientRects().length>0;
 const aboveOnly=()=>!above.hidden && above.textContent==='Item 1: '+message && !inline.getClientRects().length;
 check(inlineOnly(),'The open row has the notice in its details.');
 document.querySelector('[data-number="2"] .list-toggle').click();
 check(aboveOnly(),'Opening another row moves the notice above the table.');
 row.querySelector('.list-toggle').click();
 check(inlineOnly(),'Opening the first row returns the notice to its details.');
''', add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_shows_only_the_latest_hidden_remove_notice(self) -> None:
        _ = self.add("Test List action retries", number=1)
        _ = self.add("Second List item", number=2)
        self.browser_action_sequence('''
 show('all');
 const second=document.querySelector('[data-number="2"]');
 for(const item of [row,second]){
  if(!recordIsOpen(item)) item.querySelector('.list-toggle').click();
  submit('remove',recordDetails(item).querySelector('[data-feedback-form]'));
  losePost();await flush();
  item.querySelector('.list-row').click();
 }
 const status=document.querySelector('[data-hidden-action-status]');
 const message=number=>'Item '+number+': Save not confirmed: Fixture lost response';
 const shows=number=>!status.hidden && status.textContent.includes(message(number));
 check(!shows(1) && shows(2),'only the latest hidden notice appears above the table');
 row.querySelector('.list-toggle').click();
 check(!shows(1) && shows(2),'opening row one preserves the latest notice');
 check(form.querySelector('[data-send-status]').textContent==='Save not confirmed: Fixture lost response',
  'row one shows its notice inline');
 row.querySelector('.list-toggle').click();
 check(!shows(1) && shows(2),'Closing row one does not restore the older notice.');
 second.querySelector('.list-toggle').click();
 check(status.hidden,'opening the latest failed row hides the notice above the table');
''', add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_keeps_the_question_request_after_a_service_failure(self) -> None:
        self.browser_action_sequence('''
 form.elements.words.value='Which check passed?';
 form.elements.words.dispatchEvent(new Event('input'));
 const attempt=submit('question');
 finishPost({status:503,reason:'Fixture delivery status unavailable'});await flush();
 check(form.querySelector('[data-send-status]').textContent===
  'Save not confirmed: Fixture delivery status unavailable','a service error leaves the save unconfirmed');
 const retry=submit('question');
 check(retry.id===attempt.id && retry.token===attempt.token,'the retry uses the original signature');
 finishPost({item_state:'Working',parked:'false'});await flush();
 check(form.elements.words.value==='','the confirmed reply clears the question');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_ask_uses_its_own_request_and_keeps_the_exact_retry(self) -> None:
        item = self.add("Review a question retry", number=1)
        self.browser_action_sequence('''
 const words=form.elements.words,ask=form.querySelector('[value="question"]');
 check(ask?.disabled,'Ask question starts disabled');
 words.value=' ';words.dispatchEvent(new Event('input'));
 check(ask?.disabled,'spaces keep Ask question disabled');
 words.value='What changed?';words.dispatchEvent(new Event('input'));
 check(!ask?.disabled,'words enable Ask question');
 const question=submit('question');losePost();await flush();
 const feedback=submit('tell');losePost();await flush();
 check(question.id!==feedback.id,'Ask and Tell use different request IDs');
 const retry=submit('question');
 check(retry.id===question.id && retry.token===question.token,'an exact Ask retry keeps its signature');
 finishPost({item_state:'Working',parked:'false'});await flush();
 check(words.value==='' && ask.disabled,'a saved question clears the box');
''', add_item=False)

        root = self.root / "reviews"
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        with patch.object(session_pane, "session_place"):
            before = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.update(MORTY.id, item.id, {"producer": MORTY.id}, source="morty")
        after = json.dumps(self.render_card_fixture(root, include_counts=False).decode()).replace("</", r"<\/")
        steps = r"""
 const original=form.querySelector('[value="question"]');
 const name=original.getAttribute('aria-label').split(', ')[1];
 const words=form.elements.words;
 words.value='Retry the question.';words.dispatchEvent(new Event('input'));
 const first=submit('question');losePost();await flush();
 refreshMarkup=AFTER_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const current=recordDetails(document.querySelector('[data-number="1"]')).querySelector('[data-feedback-form]');
 const ask=current.querySelector('[value="question"]');
 check(current!==form && current.querySelector('[value="tell"]').textContent==='Tell morty',
       'The refreshed form names the new producer for Tell.');
 check(ask.getAttribute('aria-label')==='Ask question, '+name,
       'The exact Ask retry keeps the original receiver on its button.');
 const listFetch=window.fetch;
 window.fetch=(path,options={})=>{
  if(options.method==='POST' && new Headers(options.headers).get('X-Undo-Hold')==='1'){
   requests.push(new URLSearchParams(options.body));
   return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  return listFetch(path,options);
 };
 const toast=await new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   const text=document.querySelector('[data-send-undo] span');
   if(text){observer.disconnect();resolve(text.textContent);}
  });
  observer.observe(document.body,{childList:true,subtree:true});
  const retry=submit('question',current);
  check(retry.id===first.id && retry.token===first.token,'The retry keeps the signed Ask.');
 });
 check(toast==='Saved.','The retry toast confirms the save.');
"""
        self.browser_action_sequence(steps.replace("AFTER_PAGE", after), add_item=False, markup=before,
                                     reduced_motion=True)

    def test_ask_marks_the_seen_update_read_after_it_saves(self) -> None:
        item = self.add("Read the update before asking")
        fields = self.fields(item, "question", words="Which check passed?")
        for _ in range(2):
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertIs(saved.unread_since, the_list.NoTimestamp.UNSET)
        self.assertTrue(any(isinstance(entry.what, the_list.QuestionRequestReceipt) for entry in saved.log))
        self.assertEqual(sum(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log), 1)

    def test_each_page_action_marks_the_shown_update_read(self) -> None:
        root = self.root / "reviews"
        tomorrow = (NOW + timedelta(days=1)).isoformat()
        for action, changes in (("tell", {"words": "Keep this result."}), ("question", {"words": "Which check passed?"}),
                                ("park", {"until": tomorrow}), ("top", {}), ("remove", {}),
                                (list_page.ListTagAction.ADD, {"words": "build"})):
            with self.subTest(action=action):
                item = self.add(f"Read the answer with {action}")
                item = the_list.update(MORTY.id, item.id, {"latest_status": "The answer arrived."}, source="morty")
                self.assertIsInstance(item.unread_at, datetime)
                _, state = list_page.save_action(root, urlencode(self.fields(item, str(action), **changes)),
                                                 include_detail=True, top_priority=list_page.TopPriority.SHOWN)
                saved = the_list.load(MORTY.id, item.id)
                self.assertNotIsInstance(saved.unread_at, datetime)
                self.assertNotIn(the_list.ItemMark.NEW_ANSWER, saved.marks)
                self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["unread"], "false")
                if state is not None:
                    self.assertEqual(state["unread"], "false")

    def test_page_action_keeps_an_update_that_the_page_did_not_show_unread(self) -> None:
        item = self.add("Keep the newer answer unread")
        fields = self.fields(item, "park", until=(NOW + timedelta(days=1)).isoformat())
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer answer arrived."}, source="morty")
        _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, newer.unread_since)
        self.assertFalse(any(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log))

    def test_words_actions_keep_updates_that_arrive_after_render_unread(self) -> None:
        root = self.root / "reviews"
        for action in ("question", "tell"):
            with self.subTest(action=action):
                item = self.add("Keep the update that arrives after render")
                fields = self.fields(item, action, words="Which check passed?")
                newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
                _ = list_page.submit(root, urlencode(fields))
                saved = the_list.load(MORTY.id, item.id)
                self.assertEqual(the_list.unread_update(saved), the_list.unread_update(newer))
                self.assertFalse(any(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log))
                _ = list_page.submit(root, urlencode(self.fields(saved, action, words="Which check is next?")))
                self.assertIs(the_list.load(MORTY.id, item.id).unread_since, the_list.NoTimestamp.UNSET)

    def test_ask_on_a_delivered_item_marks_the_signed_reply_read(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Check the layout", the_list.ItemState.DELIVERED, item_type=the_list.ItemType.ENHANCEMENT)
        first = self.fields(item, "question", words="Does the wide layout fit?")
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            list_page.deliver(list_page.submit(root, urlencode(first), status))
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The wide layout fits."]), 0)
            answered = the_list.load(MORTY.id, item.id)
            self.assertEqual(the_list.unread_answer_ids(answered), {"Q1"})
            followup = self.fields(answered, "question", words="Does it fit on a phone?")
            delivery, row = list_page.save_action(root, urlencode(followup), status, include_detail=True)
            list_page.deliver(delivery)

        saved = the_list.load(MORTY.id, item.id)
        self.assertIs(saved.state, the_list.ItemState.DELIVERED)
        self.assertEqual([question.question_id for question in saved.questions if question.answer is None], ["Q2"])
        self.assertFalse(the_list.unread_answer_ids(saved))
        assert row is not None
        self.assertEqual((row["reply_chip"], row["reply_pill"]), ("answering", "answering"))
        page = without_scripts(self.render_card_fixture(root, include_counts=False, status=status).decode())
        self.assertRegex(page, r'data-filter-value="answering"[^>]*data-filter-count="1"')
        self.assertRegex(page, r'data-filter-value="answered"[^>]*data-filter-count="0"')

    def test_saved_question_and_answer_appear_on_the_item_and_the_answer_is_unread(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Inspect the List", number=106)
        fields = self.fields(item, "question", words="What changed in <List>?")
        asked_at = NOW - timedelta(days=1)
        answered_at = NOW - timedelta(minutes=25)
        answer_logged_at = answered_at + timedelta(minutes=1)
        asked_time = f'<time datetime="{asked_at.isoformat()}">Nov 15 13:00 EST</time>'
        answer_time = f'<time datetime="{answered_at.isoformat()}">Nov 16 12:35 EST</time>'
        question_clock = Mock(wraps=datetime)
        question_clock.configure_mock(**{"now.side_effect": (asked_at, answered_at)})
        with patch.object(page_question, "datetime", question_clock):
            delivery = list_page.submit(root, urlencode(fields), status)
            opened = without_scripts(self.render_card_fixture(root, status=status).decode())
            self.assertIn('data-waiting-for-answer="true"', opened)
            self.assertRegex(opened, r'<p data-waiting-note><span[^>]*data-color-text="role.producer"[^>]*>morty</span> will answer.</p>')
            status_cell = opened.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
            self.assertRegex(status_cell, r'<small data-open-question-note><span[^>]*data-color-text="role.producer"'
                             + r' style="color:#90fe42">Producer</span> answering</small>')
            self.assertIn('<h3>Question — waiting for an answer</h3>' + asked_time, opened)
            self.assertIn("What changed in &lt;List&gt;?", opened)
            self.assertIn('name="action" value="question" disabled>Ask question</button>', opened)
            self.assertNotIn('data-unread="true"', opened)
            with patch.object(change_page, "send_question", return_value=question_outcome()):
                list_page.deliver(delivery)
            with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": MORTY.current_session}),
                  patch.object(question_answers, "datetime", question_clock),
                  patch.object(the_list, "now", return_value=answer_logged_at), redirect_stdout(io.StringIO())):
                self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The <filter> changed."]), 0)
        _ = list_page.submit(root, urlencode(fields))
        answered = without_scripts(self.render_card_fixture(root).decode())
        self.assertIn('data-waiting-for-answer="false"', answered)
        self.assertIn('name="action" value="question"', answered)
        self.assertIn('data-unread="true"', answered)
        self.assertRegex(answered, r'<button\b[^>]*\bdata-suggested\b[^>]*\bvalue="read">Mark read</button>')
        panel, log = answered.split('<ol class="list-log">', 1)
        self.assertIn("Marked read <small>", log)
        self.assertNotIn("to question Q1", log)
        self.assertNotIn('What changed in &lt;List&gt;?', log)
        self.assertNotIn('The &lt;filter&gt; changed.', log)
        self.assertIn('<h3>Question</h3>' + asked_time + '<p>What changed in &lt;List&gt;?</p>', panel)
        # List 2495: an unread answer names who answered.
        self.assertRegex(panel, r'<h3>Answer from <span[^>]*>[^<]+</span> <span class="question-unread">Unread</span></h3>'
                         + re.escape(answer_time + '<p>The &lt;filter&gt; changed.</p>'))

        current = the_list.load(MORTY.id, item.id)
        _ = list_page.submit(root, urlencode(self.fields(current, "read")))
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "A newer update arrived."}, source="morty")
        read = without_scripts(self.render_card_fixture(root).decode())
        self.assertIn('data-unread="true"', read)
        panel, log = read.split('<ol class="list-log">', 1)
        self.assertNotIn('data-question="Q1"', panel)
        self.assertNotIn('class="question-unread"', panel)
        log = re.sub(r'<span class="staff-name"[^>]*>(.*?)</span>', r'\1', log)
        question_row = ('<li class="question" data-log-index="Q1-asked">' + asked_time
                        + '<div><strong>Question</strong> <small>— nate</small>')
        logged_time = f'<time datetime="{answer_logged_at.isoformat()}">Nov 16 12:36 EST</time>'
        answer_row = ('<li class="question" data-log-index="Q1-answered">' + logged_time
                      + '<div><strong>Answer from morty</strong>')
        self.assertIn(question_row + '<p>What changed in &lt;List&gt;?</p></div></li>', log)
        self.assertIn(answer_row + '<p>The &lt;filter&gt; changed.</p></div></li>', log)
        self.assertEqual(log.count(answer_row), 1)
        read_time = f'<time datetime="{NOW.isoformat()}">Nov 16 13:00 EST</time>'
        self.assertIn(read_time + '<div>Marked read <small>', log)
        self.assertNotIn('12:35 EST', log)
        self.assertLess(log.index(answer_row), log.index(question_row))

        saved = the_list.load(MORTY.id, item.id)
        legacy = replace(saved, log=tuple(entry for entry in saved.log
                                         if entry.what != the_list.QuestionAnswered("Q1")))
        legacy_log = list_page.item_log(list_page.ListRecord(MORTY.id, legacy), NOW.astimezone(user_zone()),
                                        staff_names.read(), frozenset()).markup
        self.assertIn('<li class="question" data-log-index="Q1-answered">' + answer_time, legacy_log)
        self.assertEqual(legacy_log.count('12:35 EST'), 1)

    def test_stale_mark_read_keeps_the_newer_answer_in_the_panel(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Read the answer shown by the form")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        already_read = self.fields(the_list.load(MORTY.id, item.id), "read")
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            first = self.fields(the_list.load(MORTY.id, item.id), "question", words="Which check passed?")
            list_page.deliver(list_page.submit(root, urlencode(first), status))
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The first check passed."]), 0)
            current = the_list.load(MORTY.id, item.id)
            stale = self.fields(current, "read")
            second = self.fields(item, "question", words="Did the next check pass?")
            list_page.deliver(list_page.submit(root, urlencode(second), status))
            waiting = list_page.saved_action_state(MORTY.id, item.id, status=status).get("waiting_details_html", "")
            self.assertIn('data-question="Q1"', waiting)
            self.assertIn('value="read">Mark read</button>', waiting)
            fields = {match[1]: html.unescape(match[2]) for match in
                      re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', waiting)}
            _ = list_page.submit(root, urlencode({**stale, **fields}), status)
            self.assertIn('data-log-index="Q1-answered"',
                          list_page.saved_action_state(MORTY.id, item.id, status=status).get("waiting_details_html", ""))
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
                self.assertEqual(the_list.main(["answer", item.id, "--question", "Q2", "--text", "The next check passed."]), 0)

        current = the_list.load(MORTY.id, item.id)
        for fields in (stale, already_read):
            with self.subTest(request=fields["request"]):
                _ = list_page.submit(root, urlencode(fields), status)
                saved = the_list.load(MORTY.id, item.id)
                self.assertEqual(the_list.unread_update(saved), the_list.unread_update(current))
                markup = without_scripts(self.render_card_fixture(root, include_counts=False, status=status).decode())
                panel, log = markup.split('<ol class="list-log">', 1)
                self.assertIn('data-question="Q2"', panel)
                self.assertIn('class="question-unread">Unread</span>', panel)
                self.assertIn('The next check passed.', panel)
                self.assertIn('data-log-index="Q1-answered"', log)
                self.assertNotIn('data-log-index="Q2-answered"', log)

        key = "submission/question/status-after-answer"
        exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which layout fits?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        question = the_list.load(row.keeper, f"L{row.number}")
        with patch.object(staff, "caller_identity", return_value=OWNER.current_session):
            _ = conf.path("the_list").write_text("# whole: 1..\nmax_chars.latest_status=200\n")
            self.assertEqual(the_list.main(["update", "--id", question.id, "--latest-status", "The layout fits."]), 0)
            stale_status = self.rendered_list_read(question, status)
            self.assertEqual(the_list.main(["update", "--id", question.id, "--latest-status", "The labels fit."]), 0)
        current = the_list.load(row.keeper, question.id)
        self.assertEqual(the_list.unread_update(current), the_list.unread_update(question))
        _ = list_page.submit(root, urlencode(stale_status), status)
        saved = the_list.load(row.keeper, question.id)
        self.assertIs(saved.state, the_list.ItemState.CLOSED)
        self.assertFalse(the_list.unread_answer_ids(saved))
        self.assertEqual(saved.latest_status, "The labels fit.")

        with self.subTest(change="owner"):
            question = self.answered_list_question()
            with patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True):
                shown = self.rendered_list_read(question, status)
            with patch.object(staff, "caller_identity", return_value=MORTY.current_session):
                self.assertEqual(the_list.main(["update", "--id", question.id, "--source", "morty",
                                                "--owner", OWNER.id]), 0)
            current = the_list.load(MORTY.id, question.id)
            self.assertEqual(current.owner, OWNER.id)
            self.assertEqual(the_list.unread_update(current), the_list.unread_update(question))
            words = "Please check the narrow layout."
            with self.assertRaisesRegex(the_list.ListError,
                                        r"^The question recipient changed\. Check it again before sending\.$"):
                _ = list_page.submit(root, urlencode({**shown, "words": words}), status)
            refused = the_list.load(MORTY.id, question.id)
            self.assertIs(refused.state, the_list.ItemState.ANSWERED)
            self.assertEqual(the_list.unread_answer_ids(refused), the_list.unread_answer_ids(question))
            self.assertNotIn(shown["request"], the_list.feedback_requests(refused))
            self.assertFalse(the_list.has_mark_read_receipt(refused, shown["request"], words))
            self.assertEqual(refused, current)
            _ = list_page.submit(root, urlencode(shown), status)
            saved = the_list.load(MORTY.id, question.id)
            self.assertIs(saved.state, the_list.ItemState.CLOSED)
            self.assertFalse(the_list.unread_answer_ids(saved))
            self.assertTrue(the_list.has_mark_read_receipt(saved, shown["request"], ""))

    def test_answer_returns_a_parked_item_with_its_current_parking(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        until = NOW + timedelta(days=7)
        for unpark in (False, True):
            with self.subTest(unpark=unpark):
                item = self.add("Check the parked item")
                parked = the_list.park(MORTY.id, item.id, until, source="morty")
                earlier_unpark = self.fields(parked, "unpark")
                with patch.object(change_page, "send_question", return_value=question_outcome()):
                    list_page.deliver(list_page.submit(root, urlencode(
                        self.fields(parked, "question", words="Which check passed?")), status))
                waiting = list_page.saved_action_state(MORTY.id, item.id, status=status)
                self.assertEqual((waiting["waiting_for_answer"], waiting["parked"]), ("true", "true"))
                self.assertEqual(the_list.load(MORTY.id, item.id).parked_until, until)

                if unpark:
                    submission = list_page.submit(root, urlencode(earlier_unpark), status)
                    self.assertIsInstance(submission, list_page.ListUnparkSubmission)
                    assert isinstance(submission, list_page.ListUnparkSubmission)
                    current = list_page.saved_action_state(MORTY.id, item.id, status=status)
                    self.assertIs(submission.response_outcome(current), list_page.UnparkOutcome.CLEARED)
                    self.assertEqual((current["waiting_for_answer"], current["parked"]), ("true", "false"))

                with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
                      redirect_stdout(io.StringIO())):
                    self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1",
                                                    "--text", "The gate passed."]), 0)
                answered = list_page.saved_action_state(MORTY.id, item.id, status=status)
                self.assertEqual(answered["waiting_for_answer"], "false")
                self.assertEqual(answered["unread"], "true")
                self.assertEqual(answered["parked"], "false" if unpark else "true")
                if not unpark:
                    current = the_list.load(MORTY.id, item.id)
                    _, read = list_page.save_action(root, urlencode(self.fields(current, "read")), include_detail=True)
                    assert read is not None
                    self.assertEqual((read.get("unread_answer"), read["parked"]), ("false", "true"))
                    self.assertEqual(the_list.load(MORTY.id, item.id).parked_until, until)

    def test_recovery_creates_a_missing_attempt_lock_for_a_damaged_job_id(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Recover without a lock file")
        asked = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check finished?")), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        path = status.path(delivery.page, delivery.row)
        lock_path = Path(cast(str, delivery.job.lock.name))
        claimed = delivery.job.record
        assert isinstance(claimed.owner, delivery_state.QuestionSendOwner)
        delivery.job.release()
        lock_path.unlink()
        with status.locked():
            change_page.publish_question_attempt(path, replace(
                claimed, state=delivery_state.QuestionSendState.SENDING, owner=replace(claimed.owner, job_id="damaged")))

        def send_while_locked(_recipient: staff.StaffId, _message: str, _message_id: str
                              ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            with file_lock.exclusive(lock_path, wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.BUSY)
            return question_outcome("skipped")

        reopened = change_page.DeliveryStatus(root)
        with patch.object(change_page, "send_question", side_effect=send_while_locked) as send:
            change_page.recover_review_messages(reopened)
        send.assert_called_once_with(MORTY.id, claimed.message, claimed.message_id)
        self.assertFalse(reopened.has_deferred_questions())
        saved = change_page.read_question_attempt(path)
        self.assertIs(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(saved.attempt_id, claimed.attempt_id)

    def test_a_failed_ask_retries_the_same_attempt(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Ask again after a failure")
        words = "Which check passed?"
        fields = self.fields(item, "question", words=words)
        first = list_page.submit(root, urlencode(fields), status)
        assert isinstance(first, list_page.ListQuestionDelivery)
        path = status.path(first.delivery.page, first.delivery.row)
        with (patch.object(change_page, "send_question", return_value=question_outcome("refused", "Producer offline")),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(first)
        failed = change_page.read_question_attempt(path)
        self.assertIs(failed.state, delivery_state.QuestionSendState.UNKNOWN)
        current = the_list.load(MORTY.id, item.id)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            list_page.deliver(list_page.submit(root, urlencode(fields), change_page.DeliveryStatus(root)))
        send.assert_not_called()
        self.assertEqual(change_page.read_question_attempt(path), failed)
        self.assertEqual(the_list.load(MORTY.id, item.id), current)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.recover_deferred_questions(status)
            change_page.recover_deferred_questions(status)
        send.assert_called_once_with(MORTY.id, failed.message, failed.message_id)
        accepted = change_page.read_question_attempt(path)
        self.assertIs(accepted.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(accepted.attempt_id, failed.attempt_id)
        self.assertEqual(the_list.load(MORTY.id, item.id).questions, current.questions)

    def test_recorded_question_failure_takes_priority_when_the_intent_clear_fails(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Keep the failed question available")
        asked = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check passed?")), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        _ = delivery.job.release()
        failure = change_page.FailedDelivery(delivery.attempt, delivery.page.review_list, delivery.row, "Producer offline")
        saved: change_page.StoredReviewMessage = {"saved": True, "source": str(delivery.page.review_list),
            "owner": MORTY.id, "message": delivery.message, "row": delivery.row}
        intent = change_page.DeliveryIntent(delivery.attempt, "verdict", recipients=(MORTY.id,))
        page = change_page.ReviewMessagePage(delivery.page.review_list, delivery.page.production,
                                             delivery.page.rows, "", saved)
        with status.locked():
            status.write_slots(page, delivery.row, change_page.DeliverySlots(change_page.NoDelivery(), intent))
            status.record_result_locked(delivery, failure)
        reopened = change_page.DeliveryStatus(root)
        self.assertEqual(reopened.slots(page, delivery.row).verdict, intent)
        self.assertEqual(reopened.failed_delivery(page, delivery.row), failure)
        markup = without_scripts(self.render_card_fixture(root, include_counts=False).decode())
        self.assertRegex(markup, r'<tbody data-list-item[^>]*data-waiting-for-answer="false"[^>]*">')
        self.assertNotIn("Question not delivered.", markup)
        self.assertNotIn('value="resend-', markup)

    def test_startup_reuses_the_list_question_key_after_a_result_write_failure(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Check the repair")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        with patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")):
            asked = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check passed?")), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        path = status.path(delivery.page, delivery.row)
        transport = FakeQuestionTransport()
        publish = change_page.publish_question_attempt

        def lose_result(path: Path, record: delivery_state.QuestionAttempt) -> None:
            if record.state is delivery_state.QuestionSendState.SENT:
                raise OSError("Cannot save the result.")
            publish(path, record)

        with patch.object(change_page, "send_question", side_effect=transport.send):
            with (patch.object(change_page, "publish_question_attempt", side_effect=lose_result),
                  self.assertRaisesRegex(OSError, "Cannot save the result")):
                list_page.deliver(asked)
            sending = change_page.read_question_attempt(path)
            self.assertEqual(sending.state, delivery_state.QuestionSendState.SENDING)
            self.assertEqual(sending.recipient_id, DWIGHT.id)
            _ = the_list.update(MORTY.id, item.id, {"producer": MORTY.id}, source="morty")
            for _ in range(2):
                change_page.recover_review_messages(change_page.DeliveryStatus(root))
        self.assertEqual(transport.calls, [sending.message_id] * 2)
        self.assertEqual(len(transport.receipts), 1)
        saved = change_page.read_question_attempt(path)
        self.assertEqual(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(saved.attempt_id, sending.attempt_id)

    def test_list_render_reuses_producer_availability_until_expiry_or_session_change(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check a producer's work")
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        _ = write_config_fixture(conf.path("review_links"), "list.producer_availability_seconds=9\n")
        moved = replace(DWIGHT, current_session=staff.StaffId(str(uuid4())))
        with (patch.object(the_list, "monotonic", return_value=100.0) as clock,
              patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")) as place):
            self.assertIn(b'aria-label="Ask question, dwight"', self.render_card_fixture(root, include_counts=False))
            clock.return_value = 108.0
            place.side_effect = OSError("Producer offline")
            self.assertIn(b'aria-label="Ask question, dwight"', self.render_card_fixture(root, include_counts=False))
            place.assert_called_once_with(DWIGHT.current_session)

            clock.return_value = 109.0
            for _ in range(2):
                self.assertIn(b'aria-label="Ask question, morty"', self.render_card_fixture(root, include_counts=False))
            self.assertEqual(place.call_count, 2)

            members = staff.snapshot()
            changed = replace(members, rows=tuple(moved if row.id == DWIGHT.id else row for row in members.rows))
            place.side_effect = None
            with staff.supplied_snapshot(changed):
                self.assertIn(b'aria-label="Ask question, dwight"', self.render_card_fixture(root, include_counts=False))
            self.assertEqual(place.call_count, 3)
            place.assert_called_with(moved.current_session)

    def test_question_start_error_records_a_failure_and_logs_one_line(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Keep the failed question")
        submission = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check passed?")), status)
        assert isinstance(submission, list_page.ListQuestionDelivery)
        with (patch.object(change_page, "_authorize_question_send", side_effect=RuntimeError("Cannot verify\nsource")),
              patch.object(change_page, "send_question") as send, redirect_stderr(io.StringIO()) as output):
            list_page.deliver(submission)
        send.assert_not_called()
        path = status.path(submission.delivery.page, submission.delivery.row)
        record = change_page.read_question_attempt(path)
        self.assertIs(record.state, delivery_state.QuestionSendState.FAILED)
        self.assertIsInstance(record.owner, delivery_state.NoQuestionSendOwner)
        self.assertEqual(output.getvalue().splitlines(), [f"review-links question {submission.delivery.row}: Cannot verify source"])

    def test_a_failed_list_question_alerts_the_item_showrunner(self) -> None:
        root = self.root / "reviews"
        item = self.add("Ask about the repair", owner=OTHER.id)
        asked = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check passed?")))
        refused = question_outcome("refused", "List keeper is offline.")
        with (patch.object(change_page, "send_question", return_value=refused) as send,
              patch.object(change_page, "send_to_staff") as alert,
              patch.object(change_page, "review_alert_showrunners") as fallback,
              patch.object(time, "sleep")):
            list_page.deliver(asked)
        self.assertEqual(send.call_count, conf.read("review_links").whole("delivery_tries"))
        self.assertTrue(all(call.args[0] == MORTY.id for call in send.call_args_list))
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], OTHER.id)
        self.assertIn("Which check passed?", cast(str, alert.call_args.args[2]))
        fallback.assert_not_called()

    def test_question_result_write_failure_keeps_the_saved_question(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        first_jobs: dict[str, the_list.ListItem] = {}
        locks: dict[str, Path] = {}
        for number in (1, 2):
            item = self.add(f"Recovery question {number}", number=number)
            asked = list_page.submit(root, urlencode(self.fields(item, "question", words=f"Which check {number}?")), status)
            assert isinstance(asked, list_page.ListQuestionDelivery)
            delivery = asked.delivery
            assert isinstance(delivery, change_page.PageQuestionSend)
            assert isinstance(delivery.job, change_page.QuestionJob)
            self.assertEqual(item.id, delivery.job.record.source.item_id)
            first_jobs[delivery.job.record.message_id] = item
            locks[delivery.job.record.message_id] = Path(cast(str, delivery.job.lock.name))
            _ = delivery.job.release()
            _ = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
        recovering = change_page.DeliveryStatus(root)
        transport = FakeQuestionTransport()
        publish = change_page.publish_question_attempt
        lost: list[str] = []

        def fail_first_result(path: Path, record: delivery_state.QuestionAttempt) -> None:
            if record.state is delivery_state.QuestionSendState.SENT and not lost:
                lost.append(record.message_id)
                raise OSError("Cannot save the result")
            publish(path, record)

        def send(recipient: staff.StaffId, message: str, message_id: str
                 ) -> tuple[send_result.ConfirmedSendOutcome, str]:
            if lost:
                first = first_jobs[lost[0]]
                self.assertEqual(list_page.saved_action_state(MORTY.id, first.id, status=recovering)["waiting_for_answer"], "false")
                second = first_jobs[message_id]
                self.assertEqual(list_page.saved_action_state(MORTY.id, second.id, status=recovering)["waiting_for_answer"], "true")
                markup = without_scripts(self.render_card_fixture(root, include_counts=False, status=recovering).decode())
                self.assertIn('<h3>Question — waiting for an answer', markup)
                self.assertNotIn("Question not delivered.", markup)
                self.assertEqual(len(list_page.waiting_updates(console.NewsRequest(root))), 2)
            return transport.send(recipient, message, message_id)

        with (patch.object(change_page, "publish_question_attempt", side_effect=fail_first_result),
              patch.object(change_page, "send_question", side_effect=send)):
            change_page.recover_review_messages(recovering)
            with file_lock.exclusive(locks[lost[0]]):
                change_page.recover_review_messages(change_page.DeliveryStatus(root))
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(transport.receipts), 2)

    def test_description_section_shows_the_ask_and_saves_an_edit(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Describe the ask", number=920)
        before = "Show the ask <in detail>.\nIt can be long."
        item = the_list.update(MORTY.id, item.id, {"description": before}, source="morty")

        def section(entry: the_list.ListItem) -> str:
            detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, entry), status=status,
                                                  review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
            found = re.search(r'<section class="list-field-description".*?</section>', detail, re.S)
            assert found is not None
            self.assertLess(detail.index(found[0]), detail.index('data-log-toggle'))
            return found[0]

        shown = section(item)
        self.assertIn(f'data-description="{html.escape(before, quote=True)}"', shown)
        self.assertIn("Show the ask &lt;in detail&gt;.", shown)
        editor = re.search(r'data-request="([0-9a-f]{32})" data-token="([^"]+)"', shown)
        assert editor is not None

        def save(words: list[str]) -> tuple[object, list_page.SavedActionState | None]:
            fields = {"keeper": MORTY.id, "id": item.id, "request": editor[1] + "." + "c" * 32, "token": editor[2],
                      "action": "edit-description", "words": json.dumps(words), "until": ""}
            return list_page.save_action(root, urlencode(fields), status, include_detail=True)

        with self.assertRaisesRegex(the_list.ListError, "The description changed"):
            _ = save(["Older words", "New words"])
        _, state = save([before, "One ask.\n\nTwo parts."])
        assert state is not None
        self.assertEqual(state.get("description"), "One ask.\n\nTwo parts.")
        self.assertIn("Two parts.", state.get("description_html", ""))
        self.assertNotIn("detail_html", state)
        self.assertEqual(the_list.load(MORTY.id, item.id).description, "One ask.\n\nTwo parts.")
        closed = the_list.close(MORTY.id, item.id, "The check passed.", source="morty")
        self.assertNotIn("data-edit-description", section(closed))

    def test_recovery_and_list_reject_a_changed_question_message(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        state = delivery_state.QuestionSendState
        cases = ((state.READY, False), (state.SENT, False), (state.QUEUED, False), (state.READY, True))
        for number, (previous_state, changed_command) in enumerate(cases, 1):
            with self.subTest(state=previous_state, changed_command=changed_command):
                item = self.add("Check the saved question", number=number)
                words = "Which check finished?"
                asked = list_page.submit(root, urlencode(self.fields(item, "question", words=words)), status)
                assert isinstance(asked, list_page.ListQuestionDelivery)
                delivery = asked.delivery
                assert isinstance(delivery, change_page.PageQuestionSend)
                assert isinstance(delivery.job, change_page.QuestionJob)
                claimed = delivery.job.record
                path = status.path(delivery.page, delivery.row)
                receipt: delivery_state.NoQuestionSendReceipt | delivery_state.QuestionSendReceipt
                if previous_state is state.READY:
                    receipt = delivery_state.NoQuestionSendReceipt()
                else:
                    receipt = delivery_state.QuestionSendReceipt("queued" if previous_state is state.QUEUED else "sent", "")
                wrong_message = (claimed.message.replace("--question Q1", "--question Q99") if changed_command
                                 else claimed.message.replace(words, "A different question."))
                with status.locked():
                    change_page.advance_question_attempt(path, claimed, replace(
                        claimed, state=previous_state, message=wrong_message,
                        owner=delivery_state.NoQuestionSendOwner(), receipt=receipt))
                _ = delivery.job.release()

                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    change_page.recover_review_messages(status)
                    send.assert_not_called()
                    self.assertEqual(list_page.saved_action_state(MORTY.id, item.id, status=status)["waiting_for_answer"], "false")
                    body = without_scripts(self.render_card_fixture(root, include_counts=False, status=status).decode())
                    self.assertIn(f'data-key="{MORTY.id}/{item.id}"', body)
                    self.assertNotIn('value="resend-', body)
                    current = the_list.load(MORTY.id, item.id)
                    fields = urlencode(self.fields(current, "question", words=words))
                    list_page.deliver(list_page.submit(root, fields, status))
                    send.assert_not_called()
                self.assertEqual(the_list.load(MORTY.id, item.id).questions, current.questions)

        with self.subTest(retry="prepared question names the replacement picture"):
            old, new = self.register_picture_links("Replace the picture", "Replace the picture")
            directory = images.images_root(root)
            _ = images.replace_older_copies(root, image_store.read_record(directory / new.split("=")[-1]))
            item = self.add("Keep the words of the prepared Ask")
            words = f"Check {new}"
            fields = self.fields(item, "question", words=words)
            target = list_question_delivery.list_question_target(MORTY.id, item, MORTY.id)
            saved = target.saved(question_record.Question("Q1", NOW.isoformat(), words))
            path = status.path(saved.page(), saved.source.row)
            path.mkdir()
            with self.assertRaisesRegex(question_record.AnswerRefused, "cannot read the question delivery record"):
                _ = list_page.submit(root, urlencode(fields), status)
            path.rmdir()
            before = the_list.load(MORTY.id, item.id)
            with self.assertRaisesRegex(the_list.ListError, "this request already has a different action or words"):
                _ = list_page.submit(root, urlencode({**fields, "words": f"Check {old}"}), status)
            self.assertEqual(the_list.load(MORTY.id, item.id), before)

    def test_restart_resends_a_ready_question_from_before_the_keeper_flag(self) -> None:
        root = self.root / "reviews"
        path, attempt, _ = self.save_attempt_before_the_keeper_flag(
            change_page.DeliveryStatus(root), delivery_state.QuestionSendState.READY,
            delivery_state.NoQuestionSendReceipt())
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.recover_review_messages(change_page.DeliveryStatus(root))
        send.assert_called_once_with(MORTY.id, attempt.message, attempt.message_id)
        self.assertEqual(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)

    def test_mixed_question_results_keep_counts_and_unread_in_agreement(self) -> None:
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state")}))
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The item with four questions")
        cases = (("Already answered?", question_outcome()), ("Sent to the owner?", question_outcome()),
                 ("The owner refused?", question_outcome("refused", "The owner is offline.")),
                 ("What happened?", question_outcome("retry", "Another sender owns the key.")))
        for words, outcome in cases:
            current = the_list.load(MORTY.id, item.id)
            delivery = list_page.submit(root, urlencode(self.fields(current, "question", words=words)), status)
            with (patch.object(change_page, "send_question", return_value=outcome),
                  patch.object(change_page, "send_to_staff", return_value=None)):
                list_page.deliver(delivery)
        with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
              redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The check passed."]), 0)
        reopened = change_page.DeliveryStatus(root)
        body = without_scripts(self.render_card_fixture(root, include_counts=False, status=reopened).decode())
        self.assertIn('data-waiting-for-answer="false"', body)
        self.assertIn('data-unread="true"', body)
        self.assertNotIn("Question not delivered.", body)
        self.assertNotIn('value="resend-', body)
        self.assertIn('data-unread-answer="true"', body)
        self.assertRegex(body, r'data-filter-value="answered"[^>]*data-filter-count="1"')
        self.assertEqual(len(list_page.waiting_updates(console.NewsRequest(root))), 1)
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id, status=reopened)["unread"], "true")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        read = without_scripts(self.render_card_fixture(root, include_counts=False, status=reopened).decode())
        self.assertRegex(read, r'data-filter-value="answered"[^>]*data-filter-count="0"')

    def test_list_chip_follows_the_state(self) -> None:
        chips = list_page.ListChip
        self.assertEqual(set(STATE_CHIPS), set(the_list.ItemState) - {the_list.ItemState.CLOSED})
        for state, expected in STATE_CHIPS.items():
            with self.subTest(state=state):
                self.assertIs(list_page.list_chip(state, parked=False), expected)
                self.assertIs(list_page.list_chip(state, parked=True), chips.PARKED)
        self.assertIs(list_page.list_chip(the_list.ItemState.CLOSED, parked=False), chips.CLOSED)
        self.assertIs(list_page.list_chip(the_list.ItemState.CLOSED, parked=False, unread_answer=True,
                                         question=True), chips.ANSWERED)
        for state in (the_list.ItemState.WORKING, the_list.ItemState.DELIVERED):
            with self.subTest(parked_state=state):
                self.assertIs(list_page.list_chip(state, parked=True, unread_answer=True), chips.ANSWERED)
                self.assertIs(list_page.list_chip(state, parked=True, open_ask=True), chips.NEEDS_ME)
        self.assertIs(list_page.list_chip(the_list.ItemState.WORKING, parked=True,
                                         question=True), chips.PARKED)
        self.assertIs(list_page.list_chip(the_list.ItemState.WORKING, parked=False,
                                         marks=frozenset({the_list.ItemMark.PAUSED})), chips.PAUSED)

    def test_a_question_on_a_parked_item_goes_through_the_answer_chips(self) -> None:
        # nate, Review I219 (List 868): a question on a parked item goes into the answer process.
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The parked item with a question")
        _ = the_list.park(MORTY.id, item.id, datetime.now(UTC) + timedelta(days=7), source=the_list.PAGE_SOURCE)

        def counts() -> dict[str, int]:
            page = without_scripts(list_page.render(root, include_counts=False, status=status).decode())
            return {chip: int(match[1]) for chip in ("parked", "answering", "answered")
                    if (match := re.search(rf'data-filter-value="{chip}"[^>]*data-filter-count="(\d+)"', page))}

        self.assertEqual(counts(), {"parked": 1, "answering": 0, "answered": 0})
        current = the_list.load(MORTY.id, item.id)
        delivery = list_page.submit(root, urlencode(self.fields(current, "question", words="Is this ready?")), status)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(delivery)
        self.assertTrue(the_list.parking_active(the_list.load(MORTY.id, item.id).parked_until, datetime.now(UTC)))
        self.assertEqual(counts(), {"parked": 0, "answering": 1, "answered": 0})
        with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
              redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "Not yet."]), 0)
        self.assertEqual(counts(), {"parked": 0, "answering": 0, "answered": 1})
        _ = the_list.mark_read(MORTY.id, item.id, source=the_list.PAGE_SOURCE)
        self.assertEqual(counts(), {"parked": 1, "answering": 0, "answered": 0})

    def test_list_chip_unread_answer_on_an_ordinary_item(self) -> None:
        for state, expected in STATE_CHIPS.items():
            with self.subTest(state=state):
                self.assertIs(list_page.list_chip(state, parked=False, unread_answer=True), list_page.ListChip.ANSWERED)
                self.assertIs(list_page.list_chip(state, parked=False, unread_answer=False), expected)
        marks = frozenset({the_list.ItemMark.NEW_ANSWER})
        self.assertIs(list_page.list_chip(the_list.ItemState.WORKING, parked=False, marks=marks),
                      list_page.ListChip.WORKING)

    def test_a_question_item_has_one_of_three_question_chips(self) -> None:
        # nate, List 1037: Question waits for nate, Answering for the producer, Answered for nate to read.
        chips, states = list_page.ListChip, the_list.ItemState

        def chip(state: the_list.ItemState, *, parked: bool = False, unread_answer: bool = False,
                 open_ask: bool = False,
                 marks: frozenset[the_list.ItemMark] = the_list.NO_ITEM_MARKS) -> list_page.ListChip:
            return list_page.list_chip(state, parked=parked, unread_answer=unread_answer, open_ask=open_ask,
                                       question=True, marks=marks)

        self.assertIs(chip(states.WORKING, marks=frozenset({the_list.ItemMark.NEEDS_ME})), chips.ANSWERING)
        self.assertIs(chip(states.WORKING, open_ask=True), chips.NEEDS_ME)
        self.assertIs(chip(states.WORKING, open_ask=True, unread_answer=True), chips.ANSWERED)
        for state, marks in ((states.NEW, the_list.NO_ITEM_MARKS), (states.WORKING, the_list.NO_ITEM_MARKS),
                             (states.SCHEDULED, the_list.NO_ITEM_MARKS),
                             (states.WORKING, frozenset({the_list.ItemMark.BLOCKED})),
                             (states.WORKING, frozenset({the_list.ItemMark.PAUSED}))):
            with self.subTest(state=state, marks=marks):
                self.assertIs(chip(state, marks=marks), chips.ANSWERING)
                self.assertIs(chip(state, marks=marks, unread_answer=True), chips.ANSWERED)
                self.assertIs(chip(state, marks=marks, parked=True), chips.PARKED)
        for state in (states.ANSWERED, states.DELIVERED):
            with self.subTest(answered_state=state):
                self.assertIs(chip(state), chips.DELIVERED)
        self.assertIs(chip(states.CLOSED), chips.CLOSED)
        self.assertIs(chip(states.CLOSED, unread_answer=True), chips.ANSWERED)

    def test_an_open_ask_puts_a_question_item_that_awaits_a_reply_under_needs_me(self) -> None:
        root = self.root / 'reviews'
        status = change_page.DeliveryStatus(root)
        item = self.add('Check the layout', item_type=the_list.ItemType.QUESTION)
        _ = list_page.submit(root, urlencode(self.fields(item, 'question', words='Does the layout fit?')), status)
        _ = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.APPROVAL, target=OWNER.id,
                             what='Use the layout.', why='The layout needs approval.', config=False,
                             requester=MORTY.id, source='morty')
        saved = the_list.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_question(saved))

        markup = without_scripts(list_page.render(root, include_counts=False, status=status,
                                                  query='type=question&show=needs-me').decode())
        self.assertRegex(markup, r'data-filter-value="question"[^>]*data-filter-count="0"')
        self.assertRegex(markup, r'data-filter-value="needs-me"[^>]*data-filter-count="1"')
        self.assertRegex(markup, r'data-filter-value="answering"[^>]*data-filter-count="0"')
        row = re.search(rf'<tbody data-list-item[^>]+data-number="{item.number}"[^>]*>', markup)
        assert row is not None
        self.assertNotIn(' hidden', row[0])
        self.assertIn('data-reply-chip="needs-me"', row[0])
        self.assertEqual(list_page.action_state(MORTY.id, saved, status=status)['reply_chip'], 'needs-me')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_mark_read_removes_a_delivered_question_from_answered(self) -> None:
        item = self.add('Check the layout', the_list.ItemState.DELIVERED, item_type=the_list.ItemType.QUESTION)
        with self.studio_review_server() as origin:
            root = self.root / 'reviews'
            status = change_page.DeliveryStatus(root)
            _ = list_page.submit(root, urlencode(self.fields(item, 'question', words='Does the layout fit?')), status)
            with patch.object(staff, 'caller_identity', return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
                self.assertEqual(the_list.main(['answer', item.id, '--question', 'Q1', '--text', 'It fits.']), 0)
            self.open_studio_review_fixture(origin, '?type=question&show=answered')
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1),chip=name=>document.querySelector('#filter-show-'+name);
 check(!item.hidden && item.querySelector('[data-new-answer]') && chip('answered').dataset.filterCount==='1',
  'Answered shows the delivered item and the mark.');
 (await openRow(item)).querySelector('[value="read"]').click();
 await until(()=>chip('answered').dataset.filterCount==='0');
 check(item.hidden && !item.querySelector('[data-new-answer]'),'Mark read removes the row and the mark.');
 check(chip('delivered').dataset.filterCount==='1' && !chip('delivered').hidden,'Delivered counts the read item.');
""")
            saved = list_page.saved_action_state(MORTY.id, item.id, status=status)
            self.assertEqual((saved['item_state'], saved['unread_answer']), ('Delivered', 'false'))
            read = without_scripts(list_page.render(root, include_counts=False, status=status, query='show=answered').decode())
            self.assertNotIn('<small data-new-answer>New answer</small>', read)
            self.assertRegex(read, r'data-filter-value="answered"[^>]*data-filter-count="0"')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_answering_state_label_stays_after_one_of_two_questions_gets_a_reply(self) -> None:
        item = self.add('Check the layout')
        root = self.root / 'reviews'
        status = change_page.DeliveryStatus(root)
        for words in ('Does the layout fit?', 'Do the labels fit?'):
            current = the_list.load(MORTY.id, item.id)
            _ = list_page.submit(root, urlencode(self.fields(current, 'question', words=words)), status)

        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, '?q=Answering')
            self.studio_review_check(r"""
 const item=row(1);
 check(!item.hidden && item.querySelector('.list-state').textContent==='Answering' &&
  JSON.parse(item.dataset.sortValues)[5]==='answering','State search and sort start with Answering.');
""")
            with patch.object(staff, 'caller_identity', return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
                self.assertEqual(the_list.main(['answer', item.id, '--question', 'Q1', '--text', 'It fits.']), 0)
            self.open_studio_review_fixture(origin, '?q=Answering')
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1);
 const keepsState=()=>!item.hidden && item.querySelector('.list-state').textContent==='Answering' &&
  JSON.parse(item.dataset.sortValues)[5]==='answering';
 check(keepsState() && item.querySelector('[data-new-answer]'),'An unread reply keeps the Answering label.');
 (await openRow(item)).querySelector('[value="read"]').click();
 await until(()=>item.dataset.unreadAnswer==='false');
 check(keepsState() && !item.querySelector('[data-new-answer]'),'Mark read keeps the Answering label.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_open_approval_keeps_the_new_answer_mark_until_mark_read(self) -> None:
        item = self.add('Check the layout', item_type=the_list.ItemType.QUESTION)
        with self.studio_review_server() as origin:
            root = self.root / 'reviews'
            status = change_page.DeliveryStatus(root)
            _ = list_page.submit(root, urlencode(self.fields(item, 'question', words='Does the layout fit?')), status)
            _ = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.APPROVAL, target=OWNER.id,
                                 what='Use the layout.', why='The layout needs approval.', config=False,
                                 requester=MORTY.id, source='morty')
            with patch.object(staff, 'caller_identity', return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
                self.assertEqual(the_list.main(['answer', item.id, '--question', 'Q1', '--text', 'It fits.']), 0)
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1),chip=name=>document.querySelector('#filter-show-'+name);
 const answer=()=>item.querySelector('.list-row [data-new-answer]');
 check(chip('answered').dataset.filterCount==='1' && chip('needs-me').dataset.filterCount==='0',
  'Only Answered counts the item with an open approval and an unread reply.');
 check(item.dataset.replyPill==='needs-me' && answer()?.textContent==='New answer',
  'The New answer mark shows beside the Needs me pill.');
 chip('answered').click();await paint();
 const detail=await openRow(item);
 detail.querySelector('[value="read"]').click();
 await until(()=>item.hidden && chip('needs-me').dataset.filterCount==='1');
 check(!answer() && item.dataset.replyPill==='needs-me','Mark read clears the mark and keeps the open approval.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_open_approval_and_agent_question_show_under_both_chips(self) -> None:
        item = self.studio_team_question()
        _ = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.APPROVAL, target=OWNER.id,
                             what='Use the layout.', why='The layout needs approval.', config=False,
                             requester=MORTY.id, source='morty')
        root = self.root / 'reviews'
        for selected in ('needs-me', 'question'):
            with self.subTest(selected=selected):
                markup = without_scripts(list_page.render(root, include_counts=False,
                                                           query=f'show={selected}').decode())
                for chip in ('all', 'needs-me', 'question'):
                    self.assertRegex(markup, rf'data-filter-value="{chip}"[^>]*data-filter-count="1"')
                row = re.search(rf'<tbody data-list-item[^>]+data-number="{item.number}"[^>]*>', markup)
                assert row is not None
                self.assertNotIn(' hidden', row[0])
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const chip=name=>document.querySelector('#filter-show-'+name);
 for(const name of ['needs-me','question']){
  chip(name).click();await paint();
  check(!row(1).hidden,'The item shows in '+name+'.');
  check(['all','needs-me','question'].every(name=>chip(name).dataset.filterCount==='1'),
   'Each chip counts the item once.');
  check(document.querySelector('[data-list-count]').textContent.endsWith(' · 1 need you'),
   'The total counts the item once.');
 }
""")

    def test_the_show_row_shows_question_chips_where_a_question_can_be(self) -> None:
        # nate, List 1037: with another Type, the Show row still shows a question chip that holds an item.
        _ = self.studio_team_question()
        _ = self.add("Run the check")
        root = self.root / "reviews"

        def shown(query: str) -> dict[str, str]:
            page = without_scripts(self.render_card_fixture(root, include_counts=False, query=query).decode())
            self.assertIn('<span class="list-state state-needs-me">Question</span>', page)
            controls = page.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
            return {match[2]: match[3] for match in re.finditer(
                r'<button type="button"( hidden)? id="filter-show-[^"]+" data-filter-value="([^"]+)"'
                + r' aria-pressed="[a-z]+" data-filter-count="(\d+)"', controls) if not match[1]}

        self.assertEqual(shown(""), {"all": "2", "new": "0", "working": "1", "needs-me": "0", "question": "1",
                                     "answered": "0", "blocked": "0", "paused": "0", "delivered": "0", "closed": "0",
                                     "parked": "0"})
        self.assertEqual(shown("type=question"), {"all": "1", "question": "1", "answering": "0", "answered": "0",
                                                  "closed": "0", "parked": "0"})

    def test_an_open_question_to_nate_has_one_pill_in_each_open_state_and_mark(self) -> None:
        saved = self.studio_team_question()
        marks = the_list.ItemMark
        for state in STATE_CHIPS:
            for mark in (None, *marks):
                with self.subTest(state=state, mark=mark):
                    item_marks = the_list.NO_ITEM_MARKS if mark is None else frozenset({mark})
                    item = replace(saved, state=state, marks=item_marks)
                    reply = list_page.item_reply(item, parked=False, unread_reply=False, open_question=False,
                                                 open_ask=False, agent_question=True)
                    self.assertIs(reply.chip, list_page.ListChip.QUESTION)
                    pills = list_page.item_state_badges(item, reply.state_pill)
                    label = "Question"
                    if state is not the_list.ItemState.DELIVERED and (mark is marks.BLOCKED or mark is marks.PAUSED):
                        label = mark.value
                    self.assertEqual(re.findall(r'<span class="list-state [^"]+"[^>]*>([^<]+)</span>', pills),
                                     [label])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_answered_agent_question_shows_working_outside_the_answering_filter(self) -> None:
        item = self.studio_team_question()
        prompt, = the_list.question_item_exchanges(item)
        answer = list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ)
        members = staff.snapshot()
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (replace(prompt, answer=answer),), item.title,
                                        linked=investigation.ListDestination(MORTY.id, item.number),
                                        owner=DWIGHT.id, members=members)
        key = "submission/question/first-reply"
        waiting = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "initial",
            list_exchange.Direction.ANSWER_TO_NATE, "Does the layout fit?", NOW, list_exchange.Nate.USER,
            OWNER.id, list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (waiting,), waiting.question, linked=the_list.NextNumber.AVAILABLE,
                                        owner=OWNER.id, members=members)

        markup = self.render_card_fixture(self.root / "reviews", include_counts=False, query="type=question").decode()
        controls = markup.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
        self.assertRegex(controls, r'<button type="button" id="filter-show-answering"[^>]*data-filter-count="1"')
        self.browser_actions(markup, "", r"""<script>
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
const row=number=>document.querySelector('[data-list-item][data-number="'+number+'"]');
const state=item=>item.querySelector('.list-row [data-label="State"] .list-state').textContent;
document.querySelector('#filter-type-question').click();
check(!row(1).hidden && state(row(1))==='Working','The answered agent question shows Working.');
document.querySelector('#filter-show-answering').click();
check(row(1).hidden && !row(2).hidden && state(row(2))==='Answering','Answering shows the question that waits.');
const result=document.createElement('p');
result.id='probe-results';
result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>""")

        _ = the_list.park(MORTY.id, item.id, the_list.ParkUntilDelivered.DELIVERED, source=the_list.PAGE_SOURCE)
        saved = list_page.saved_action_state(MORTY.id, item.id)
        self.assertEqual((saved["reply_chip"], saved["reply_pill"]), ("parked", "parked"))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_type_question_shows_only_the_question_chips(self) -> None:
        # nate, List 1037: the Show row follows the Type choice, and the header counts a question as need you.
        _ = self.studio_team_question()
        _ = self.add("Run the check")
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = r"""<script>
const failures=[];
const shown=()=>[...document.querySelectorAll('[data-filter-row="show"] [data-filter-value]')]
 .filter(button=>!button.hidden).map(button=>button.dataset.filterValue).join();
const total=()=>document.querySelector('[data-list-count]').textContent;
const all='all,new,working,needs-me,question,answered,blocked,paused,delivered,closed,parked';
if(shown()!==all) failures.push('All types: '+shown());
if(!total().endsWith(' · 1 need you')) failures.push('The total counts the question: '+total());
const pills=Array.from(document.querySelectorAll('[data-list-item][data-number="1"] .list-row .list-state'),
 pill=>pill.textContent);
if(pills.join()!=='Question') failures.push('The question row shows one Question pill.');
document.querySelector('#filter-type-question').click();
if(shown()!=='all,question,answering,answered,closed,parked') failures.push('Type Question: '+shown());
document.querySelector('#filter-type-all').click();
if(shown()!==all) failures.push('All types again: '+shown());
const result=document.createElement('p');
result.id='probe-results';
result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>"""
        self.browser_actions(markup, "", probe)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_question_pill_controls_the_open_item_counts_sort_and_search(self) -> None:
        question = self.studio_team_question()
        _ = the_list.update(MORTY.id, question.id, {"needs_me_sentence": "Name the layout."}, source="morty")
        ordinary = self.add("Check the cable", marks=frozenset({the_list.ItemMark.NEEDS_ME}))
        _ = the_list.update(MORTY.id, ordinary.id, {"needs_me_sentence": "Name the cable."}, source="morty")
        _ = self.add("Compare the colors", the_list.ItemState.NEW)
        root = self.root / "reviews"
        for text, expected in (("question", question), ("needs me", ordinary)):
            markup = self.render_card_fixture(root, include_counts=False, query=urlencode({"q": text})).decode()
            self.assertEqual(re.findall(r'<tbody data-list-item[^>]*data-number="(\d+)"[^>]*?(?<! hidden)>', markup),
                             [str(expected.number)])

        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const show=name=>document.querySelector('#filter-show-'+name);
 const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).join();
 check(show('question').dataset.filterCount==='1' && show('needs-me').dataset.filterCount==='1',
  'Question and Needs me each count one item.');
 show('question').click();await paint();
 check(visible()==='1','Question shows only the open question.');
 const question=await openRow(row(1));
 check(!question.querySelector('[data-needs-me]'),'The question has no Needs me box.');
 show('needs-me').click();await paint();
 check(visible()==='2','Needs me shows only the marked work item.');
 const task=await openRow(row(2));
 check(task.querySelector('[data-needs-me]')?.textContent==='You: Name the cable.','The work item shows its sentence.');
 show('all').click();await paint();
 document.querySelector('[data-sort="5"]').click();
 check(visible()==='3,1,2','State sort uses New, Question and Working.');
 const search=document.querySelector('#list-search');
 for(const [text,number] of [['question','1'],['needs me','2']]){
  search.value=text;search.dispatchEvent(new Event('input'));
  await until(()=>visible()===number);
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_list_chip_question_state_matrix(self) -> None:
        base = self.add("Check the question chip")
        question = question_record.Question("Q1", NOW.isoformat(), "Does the check pass?", recipient=MORTY.id)
        answered = replace(question, answer=question_record.Answer("The check passed.", NOW.isoformat()))
        states = [(state, False) for state in STATE_CHIPS]
        states.extend(((the_list.ItemState.WORKING, True), (the_list.ItemState.DELIVERED, True)))
        rows: list[list_page.ListRecord] = []
        expected: dict[list_page.ListChip, list[int]] = {chip: [] for chip in list_page.ListChip}
        pending: list[int] = []
        for state, parked in states:
            item = replace(base, state=state, unread_since=the_list.NoTimestamp.UNSET)
            if state is the_list.ItemState.NEW:
                item = replace(item, item_type=the_list.ItemType.QUESTION, marks=frozenset({the_list.ItemMark.NEEDS_ME}))
            if parked:
                item = replace(item, parked_until=NOW + timedelta(days=1))
            if state is the_list.ItemState.SCHEDULED:
                item = replace(item, schedule=the_list.ScheduledRun(NOW + timedelta(days=1), "Run the check."))
            if state is the_list.ItemState.DELIVERED:
                item = replace(item, report=the_list.ListReport(the_list.ReportKind.BUG, "L999", "The gate failed."))
            if state is the_list.ItemState.ANSWERED:
                item = replace(item, item_type=the_list.ItemType.QUESTION, native_question=the_list.NativeQuestionItem(
                    the_list.QuestionItemKind.FROM_NATE, "submission/question/chip-matrix"))
            before_answer = list_page.ListChip.PARKED if parked else list_page.ListChip.ANSWERING
            after_answer = list_page.ListChip.ANSWERED
            pending.append(len(rows) + 1)
            for saved, chip in ((question, before_answer), (answered, after_answer)):
                number = len(rows) + 1
                row = replace(item, number=number, questions=(saved,))
                if saved.answer is not None:
                    reply = the_list.ItemChange(NOW, the_list.QuestionAnswered(saved.question_id), MORTY.name)
                    row = replace(row, unread_since=NOW, log=(*row.log, reply))
                rows.append(list_page.ListRecord(MORTY.id, row))
                expected[list_page.ListChip.ALL].append(number)
                if chip is not list_page.ListChip.ALL:
                    expected[chip].append(number)
        closed = replace(base, number=len(rows) + 1, state=the_list.ItemState.CLOSED, closed=NOW,
                         closing_words="The work is complete.", questions=(question,))
        rows.append(list_page.ListRecord(MORTY.id, closed))
        expected[list_page.ListChip.ALL].append(closed.number)
        expected[list_page.ListChip.CLOSED].append(closed.number)
        with (patch.object(list_page, "records", return_value=rows),
              patch.object(list_question_delivery, "question_visibility", return_value=list_question_delivery.WaitingForAnswer())):
            markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        controls = markup.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
        for chip, numbers in expected.items():
            self.assertEqual(re.findall(rf'data-filter-value="{chip}"[^>]*data-filter-count="(\d+)"', controls),
                             [str(len(numbers))], chip)
        probe = r'''<script>
const [expected,pending,closedNumber]=MATRIX;
const failures=[];
const chip=name=>document.querySelector('#filter-show-'+name);
for(const [name,numbers] of Object.entries(expected)){
 const button=chip(name);
 // Item 1037: the Show row hides a question chip with no item.
 if(button.hidden){
  if(numbers.length) failures.push(name+' is hidden but has items.');
  continue;
 }
 button.click();
 const visible=[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>Number(row.dataset.number));
 // This fixture never loads the Closed row, but the chips count it.
 const shown=numbers.filter(number=>number!==closedNumber);
 if(visible.sort((a,b)=>a-b).join()!==shown.join() || Number(button.dataset.filterCount)!==numbers.length)
  failures.push(name+' has the wrong rows or count.');
}
chip('all').click();
for(const row of document.querySelectorAll('[data-list-item]')){
 const note=row.querySelector('[data-open-question-note]');
 const shown=note?.getClientRects().length && note.textContent==='Producer answering';
 if(Boolean(shown)!==pending.includes(Number(row.dataset.number)))
  failures.push('Item '+row.dataset.number+' has the wrong question note.');
}
const result=document.createElement('p');
result.id='probe-results';
result.textContent=JSON.stringify(failures);
document.body.append(result);
</script>'''.replace('MATRIX', json.dumps((expected, pending, closed.number)))
        self.browser_actions(markup, "", probe)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_saved_question_keeps_the_state_chip(self) -> None:
        _ = self.add("Only this row matches the search", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=1)
        _ = self.add("Other item", number=2, owner=OTHER.id)
        self.browser_action_sequence(r"""
 const input=document.getElementById('list-search');
 const count=document.querySelector('[data-list-count]');
 const changes=[];
 window.fetch=new Proxy(window.fetch,{apply(fetch,receiver,args){
  changes.push(args[1]?.method || 'GET');return Reflect.apply(fetch,receiver,args);
 }});
 show('all');
 form.elements.words.value='Which check passed?';
 submit('question');
 check(!row.hidden,'The row stays in All until the save succeeds');
 finishPost({item_state:'Working',item_marks:'["Needs me"]',unread:'false',
  waiting_for_answer:'true',open_question:'true'});await flush();
 check(!row.hidden,'The saved row stays in All.');
 const note=row.querySelector('[data-open-question-note]');
 check(note?.getClientRects().length && note.textContent==='Producer answering' &&
  note.firstElementChild?.textContent==='Producer' &&
  note.firstElementChild?.dataset.colorText==='role.producer' &&
  note.firstElementChild?.style.color==='rgb(144, 254, 66)' &&
  row.querySelector('.list-state').textContent==='Working' &&
  row.querySelector('.list-state').nextElementSibling?.textContent==='Needs me',
  'The note appears below the state and mark.');
 check(changes.join()==='POST','The chip changes without a refresh.');
 check(count.textContent==='2 of 2 items shown · 1 need you','All counts the saved row.');
 const needsMe=document.getElementById('filter-show-needs-me');
 const staffChip=(name,id)=>document.querySelector('[data-filter-row="'+name+'"] [data-filter-value="staff:'+id+'"]');
 check(needsMe.dataset.filterCount==='1' && staffChip('owner',row.dataset.owner).dataset.filterCount==='1',
  'Needs me keeps the saved row and Owner includes it.');
 check(staffChip('producer',row.dataset.producer).dataset.filterCount==='2','Producer counts the saved row.');
 for(const view of ['blocked','parked','working']){
  show(view);check(row.hidden,view+' hides the saved row');
 }
 show('needs-me');check(!row.hidden,'The saved row keeps its state chip.');
 location.hash=new URLSearchParams({show:'working',item:row.dataset.key}).toString();
 await flush();
 check(!row.hidden && row.closest('[data-linked-item]:not([hidden])') && recordIsOpen(row) &&
  recordDetails(row).querySelector('[data-waiting-note]').textContent==='morty will answer.' &&
  recordDetails(row).querySelector('[value="question"]'),'A direct link opens the waiting row with Ask.');
 check(count.textContent.startsWith('1 of 2'),'The linked row counts in All and stays outside Working.');
 for(const savedShow of ['waiting-answer','morty-answering']){
  location.hash=new URLSearchParams({show:savedShow,item:row.dataset.key}).toString();
  await flush();
  check(document.getElementById('filter-show-working').getAttribute('aria-pressed')==='true' && !row.hidden,
   savedShow+' selects Working.');
 }
 show('needs-me');
 input.value='Only this row';input.dispatchEvent(new Event('input'));
 await new Promise(resolve=>setTimeout(resolve,150));
 check(!row.hidden && count.textContent.startsWith('1 of 2'),'Search finds the waiting row in Needs me.');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unpark_updates_the_chip_at_once_and_restores_it_on_refusal(self) -> None:
        item = self.add('Check the layout', item_type=the_list.ItemType.QUESTION)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=7), source='morty')
        self.browser_action_sequence(r"""
 show('parked');
 const count=name=>document.querySelector('#filter-show-'+name).dataset.filterCount;
 check(row.dataset.replyChip==='parked' && count('parked')==='1','The question starts in Parked.');
 submit('unpark');
 check(row.hidden && row.dataset.replyChip==='answering' && count('parked')==='0' && count('answering')==='1',
  'Unpark moves the question to Answering at once.');
 finishPost({reason:'Fixture refuses Unpark.'});await flush();
 check(!row.hidden && row.dataset.replyChip==='parked' && count('parked')==='1' && count('answering')==='0',
  'A refusal restores the Parked chip and its count.');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unpark_replay_keeps_the_current_parking(self) -> None:
        item = self.add("Check the parked item", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=7), source="morty")
        with self.subTest(outcome="newer parking remains active"):
            self.browser_action_sequence('''
 show('parked');
 const chip=document.querySelector('[data-filter-row="show"] [data-filter-value="parked"]');
 submit('unpark');
 finishPost({parked:'true',parked_until:'Nov 26 00:00 EST',waiting_for_answer:'true',
  open_question:'true',unpark_outcome:'cleared_newer_parking_active'});
 await flush();
 check(!row.hidden && chip.dataset.filterCount==='1','The newer parking keeps the waiting item in Parked.');
 check(recordDetails(row).querySelector('[data-waiting-note]') && row.dataset.waitingForAnswer==='true',
  'The parked row shows that the producer will answer.');
 check(row.querySelector('[data-parked-note]').textContent==='Parked until Nov 26 00:00 EST',
  'The parked row shows the newer time.');
 show('all');
 check(!row.hidden,'All shows the waiting item with the newer park.');
''', reduced_motion=True, add_item=False)
        steps = '''
 show('parked');
 const chip=document.querySelector('[data-filter-row="show"] [data-filter-value="parked"]');
 const status=document.querySelector('[data-hidden-action-status]');
 const unpark=form.querySelector('[value="unpark"]');
 check(!row.hidden && chip.dataset.filterCount==='1','Parked includes the item before the question.');
 unpark.focus();
 check(!document.hasFocus() && document.activeElement===unpark,
  'The background List retains Unpark as its active element.');
 submit('unpark');
 finishPost({parked:'false',parked_until:'',waiting_for_answer:'true',open_question:'true',unpark_outcome:'cleared'});
 await flush();
 check(row.hidden && chip.dataset.filterCount==='0','The waiting item leaves Parked and its count.');
 check(document.activeElement===chip,'The Parked filter receives focus.');
 check(!document.hasFocus(),'Unpark does not activate the List tab.');
 check(!status.hidden && status.textContent==='Item #1 unparked.','Parked shows the Unpark confirmation.');
 location.hash=new URLSearchParams({show:'parked',item:row.dataset.key}).toString();
 await flush();
 const detail=recordDetails(row);
 check(!row.hidden && recordIsOpen(row) &&
  detail.querySelector('[data-waiting-note]').textContent==='morty will answer.' &&
  detail.querySelector('[value="question"]'),'The direct link shows the waiting line and Ask.');
 check(chip.dataset.filterCount==='0' && status.hidden &&
  detail.querySelector('[data-send-status]').textContent==='Unparked',
  'The direct link leaves the item out of the count and shows the Unpark confirmation on the item.');
 show('working');
 check(!row.hidden && !status.hidden,'Working keeps the Unpark confirmation.');
'''
        browser = self.chrome()
        info = cast(dict[str, str], browser.command("Target.getTargetInfo", {}, browser.session)["targetInfo"])
        other_tab = cast(str, browser.command("Target.createTarget", {
            "url": "about:blank", "browserContextId": info["browserContextId"],
        })["targetId"])
        try:
            _ = browser.command("Target.activateTarget", {"targetId": other_tab})
            self.browser_action_sequence(steps, reduced_motion=True, add_item=False)
        finally:
            if not browser.closed:
                browser.close_tab(other_tab)
                _ = browser.command("Page.bringToFront", {}, browser.session)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unpark_focuses_the_parked_filter_without_window_focus(self) -> None:
        item = self.add("Check the parked item", number=1)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=7), source="morty")
        self.browser_action_sequence('''
 document.hasFocus=()=>false;
 show('parked');
 const chip=document.getElementById('filter-show-parked');
 const unpark=form.querySelector('[value="unpark"]');
 unpark.focus();
 check(parent===window && !document.hasFocus(),'The top-level page reports no window focus.');
 check(!row.hidden && recordIsOpen(row) && document.activeElement===unpark,'Unpark has focus in the open row.');
 submit('unpark');
 finishPost({parked:'false',parked_until:'',waiting_for_answer:'true',open_question:'true',unpark_outcome:'cleared'});
 await flush();
 check(row.hidden && !recordIsOpen(row),'Unpark hides and closes the row.');
 check(document.activeElement===chip,'The Parked filter receives focus.');
''', reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_restores_open_row_and_shows_the_refusal_after_a_lost_remove(self) -> None:
        self.browser_action_sequence('''
 show('working');
 const remove=submit('remove');
 check(row.hidden,'Remove immediately hides the row in Working');
 losePost();await flush();
 check(!row.hidden && row.dataset.state==='Working','the lost response restores the Working row');
 await finishRowMotion();
 check(submit('remove').id===remove.id,'the exact Remove retry uses the same ID');
 show('blocked');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 const hiddenStatus=document.querySelector('[data-hidden-action-status]');
 check(row.hidden && hiddenStatus.getClientRects().length>0 &&
  hiddenStatus.textContent==='Item 1: Not saved: Fixture refuses Remove',
  'the refusal is visible when the Blocked filter hides the restored row');
 show('working');
 check(!row.hidden && row.dataset.state==='Working','the refusal restores the confirmed row to Working');
 const noticeBox=hiddenStatus.getBoundingClientRect();
 check(!recordIsOpen(row) && hiddenStatus.textContent==='Item 1: Not saved: Fixture refuses Remove' &&
  noticeBox.height>0 && noticeBox.top>=0 && noticeBox.bottom<=innerHeight,
  'the Blocked filter closed the row, so the page notice shows the refusal in view');
 row.querySelector('.list-toggle').click();
 const notice=form.querySelector('[data-send-status]');
 check(notice.getClientRects().length>0 && notice.textContent==='Not saved: Fixture refuses Remove',
  'the refusal is visible on the reopened row');
 check(hiddenStatus.hidden,'the page hides the extra notice when the reopened row shows the refusal');
''', window_size=(800, 720))  # Item 941: the nine Show chips need more height than the default window.

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_clears_the_remove_draft_after_a_lost_reply_without_a_notice(self) -> None:
        root = self.root / "reviews"
        item = self.add("Remove the duplicate", number=1)
        words = "Close the duplicate."
        first = self.fields(item, "remove", words=words)
        second = self.fields(item, "remove", words=words)
        with patch.object(list_page, "signed_item_request", return_value=(second["request"], second["token"])):
            initial = self.render_card_fixture(root, include_counts=False).decode()
        _ = list_page.submit(root, urlencode(first))
        delivery = list_page.submit(root, urlencode(second))
        self.assertIsInstance(delivery, change_page.NoMessageDelivery)
        closed = the_list.load(MORTY.id, item.id)
        self.assertNotIn(second["request"], the_list.feedback_requests(closed))
        state = list_page.saved_action_state(MORTY.id, item.id, park_request=second["request"], include_detail=True)
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        reopened = self.render_card_fixture(root, include_counts=False).decode()
        self.browser_action_sequence('''
 show('all');
 form.elements.words.value='Close the duplicate.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 readback=(key,request)=>{
  check(key===row.dataset.key && request===EXPECTED_REQUEST,'Readback asks for the second Remove receipt.');
  return SAVED_STATE;
 };
 submit('remove');losePost();await flush();
 refreshMarkup=REOPENED_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const reopened=document.querySelector('[data-number="1"]');
 check(!reopened.hidden && reopened.dataset.state==='New','Refresh shows the reopened item.');
 reopened.querySelector('.list-toggle').click();
 check(recordDetails(reopened).querySelector('[data-feedback-form]').elements.words.value==='','Readback clears the saved draft.');
'''.replace('EXPECTED_REQUEST', json.dumps(second["request"]))
   .replace('SAVED_STATE', json.dumps(state).replace('</', '<\\/'))
   .replace('REOPENED_PAGE', json.dumps(reopened).replace('</', '<\\/')),
                                     reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reads_the_saved_item_after_a_lost_park_or_remove_response(self) -> None:
        self.browser_action_sequence('''
 show('working');
 let finishReadback,readKey;
 readback=key=>{readKey=key;return new Promise(resolve=>{finishReadback=resolve;});};
 form.elements.until.value='2026-12-03';
 const park=submit('park');
 await loseParkPost();
 check(requests[1]?.get('request')===park.id && readKey===undefined,'Park retries before reading the item.');
 losePost();await flush();
 check(row.hidden && readKey===row.dataset.key,'Park reads the current item after both responses are lost.');
 finishReadback({item_state:'Working',unread:'true',parked:'true',parked_until:'Dec 3 00:00 EST',park_request_saved:true});
 await flush();
 check(row.hidden,'The saved Park stays out of Working.');
 show('parked');
 check(!row.hidden && row.querySelector('[data-parked-note]').textContent==='Parked until Dec 3 00:00 EST',
  'Parked shows the saved parking time.');
 check(requests.length===2 && form.querySelector('[data-send-status]').hidden,
  'A saved receipt confirms Park without another request or failure line.');
 row.querySelector('.list-toggle').click();
 submit('remove');losePost();await flush();
 finishReadback({item_state:'Closed',unread:'false',parked:'true',parked_until:'Dec 3 00:00 EST'});
 await flush();
 // Item 941: Closed holds the removed item, and All shows it.
 show('closed');
 check(!row.hidden && row.dataset.state==='Closed','The saved Remove stays closed after readback.');
''', reduced_motion=True)
        for action in ("park", "park-until-delivered"):
            with self.subTest(action=action, failed_readback=True):
                self.browser_action_sequence('''
 show('working');
 refreshMarkup=listSnapshot();
 const fetchList=window.fetch;
 let finishRefresh;
 window.fetch=async(url,options)=>{
  if(options.method==='POST' || new URL(url,location.href).searchParams.has('item-state'))
   return fetchList(url,options);
  await new Promise(resolve=>{finishRefresh=resolve;});
  return fetchList(url,options);
 };
 form.elements.until.value='2026-12-03';
 let readRequest;
 readback=(key,request)=>{
  readRequest=request;
  throw new Error('The item read failed.');
 };
 const park=submit(PARK_ACTION);
 check(row.hidden,'The pending park hides the row from Working.');
 await loseParkPost();
 losePost();await flush();
 check(readRequest===park.id,'The item read uses the original request ID.');
 const refreshed=document.querySelector('[data-number="1"]');
 check(refreshed===row && !row.hidden && row.dataset.parked==='false' && recordIsOpen(row),
  'The failed readback restores the unparked row without replacing the table.');
 const list=document.querySelector('[data-list]');
 finishRefresh();await flush();
 const latest=document.querySelector('[data-number="1"]');
 check(document.querySelector('[data-list]')!==list && latest===row && !latest.hidden &&
  latest.dataset.parked==='false' && recordIsOpen(latest),
  'The follow-up refresh keeps the open row node, shows it unparked and keeps it open.');
'''.replace('PARK_ACTION', json.dumps(action)), reduced_motion=True, add_item=False)
        item = the_list.load(MORTY.id, "L1")
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="morty")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        for action in ("park", "park-until-delivered"):
            for saved in (False, True):
                with self.subTest(action=action, park_request_saved=saved):
                    self.browser_action_sequence('''
 location.hash=new URLSearchParams({show:'working',reveal:'1',item:row.dataset.key}).toString();
 await flush();
 const linked=document.querySelector('[data-linked-item]');
 const isLinked=()=>!linked.hidden && linked.contains(row) && recordIsOpen(row);
 check(isLinked(),'The parked item starts linked outside Working.');
 const saved=PARK_RECEIPT;
 const action=PARK_ACTION;
 const previous='Nov 17 13:00 EST';
 const until=saved && action==='park-until-delivered' ? 'delivered' : previous;
 let readReceipt;
 readback=(key,request)=>{
  check(key===row.dataset.key && request===park.id,'The read uses the exact Park request ID.');
  return new Promise(resolve=>{readReceipt=()=>resolve({item_state:'Working',unread:'false',parked:'true',
   parked_until:until,park_request_saved:saved});});
 };
 form.elements.until.value='2026-12-03';
 const park=submit(action);
 check(!isLinked(),'Park releases the link at submission.');
 await loseParkPost();
 check(requests[1]?.toString()===requests[0].toString(),'The retry sends the exact Park request.');
 const notice=form.querySelector('[data-send-status]');
 const above=document.querySelector('[data-hidden-action-status]');
 finishPost({status:403,reason:'The fixture refuses the signed request.'});await flush();
 check(readReceipt && notice.hidden && above.hidden,'A refused retry waits for the receipt before showing a failure.');
 readReceipt?.();await flush();
 check(isLinked()===!saved,'Only a missing receipt restores the link.');
 const visible=[recordDetails(row).querySelector('[data-send-status]'),above]
  .filter(status=>status?.getClientRects().length);
 check(saved ? visible.length===0 :
  visible.length===1 && visible[0].textContent.endsWith('Not saved: The fixture refuses the signed request.'),
  'A refused retry shows one failure line only when the receipt is missing.');
 if(!saved){
  check(row.querySelector('[data-parked-note]').textContent==='Parked until '+previous,
   'The restored row shows the previous saved parking time.');
 }
'''.replace('PARK_RECEIPT', json.dumps(saved)).replace('PARK_ACTION', json.dumps(action)),
                                                 reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_unconfirmed_park_or_remove_refreshes_the_open_body(self) -> None:
        steps = r"""
 const text='A newer waiting question from morty.';
 const detail=recordDetails(row),original=detail.querySelector('[data-feedback-form]');
 const markup=detail.innerHTML.replace('</form>','</form><p>'+text+'</p>');
 readback=()=>({item_state:'Working',unread:'true',parked:'false',parked_until:'',
  waiting_for_answer:'true',waiting_details_html:markup,detail_html:markup,
  detail_revision:'new-waiting-revision',park_request_saved:false});
 form.elements.words.value='Keep these unsent words.';
 form.elements.words.dispatchEvent(new Event('input'));
 form.elements.until.value='2026-12-03';
 submit(ACTION);
 if(ACTION==='park') await loseParkPost();
 losePost();await flush();
 check(recordIsOpen(row) && row.dataset.waitingForAnswer==='true' &&
  detail.querySelector('[data-feedback-form]')!==original && detail.textContent.includes(text) &&
  row.dataset.detailRevision==='new-waiting-revision' &&
  detail.querySelector('[name="words"]').value==='Keep these unsent words.',
  'Recovery installs the current body and keeps the open row and draft.');
"""
        for action in ("park", "remove"):
            with self.subTest(action=action):
                self.browser_action_sequence(steps.replace("ACTION", json.dumps(action)), reduced_motion=True,
                                             add_item=action == "park")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_remove_updates_the_unread_key_before_refresh(self) -> None:
        _ = self.add("Test List action retries", number=1)
        with patch.object(the_list, "now", return_value=NOW - timedelta(minutes=1)):
            _ = self.add("An older unread update", number=2)
        self.browser_action_sequence("""
 show('all');
 const updateKey=()=>JSON.parse(row.dataset.sortValues)[7];
 const original=updateKey();
 check(original>0,'the unread item has an unread key');
 submit('remove');
 check(updateKey()===0,'a pending Remove reads as read');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 check(updateKey()===original,'a refusal restores the exact unread key');
 submit('remove');
 finishPost({item_state:'Closed',parked:'false',unread:'false'});await flush();
 check(updateKey()===0,'a confirmed Remove reads as read without a refresh');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_remove_refusal_restores_the_unread_key_during_motion(self) -> None:
        _ = self.add("Test List action retries", number=1)
        with patch.object(the_list, "now", return_value=NOW - timedelta(minutes=1)):
            _ = self.add("An older unread update", number=2)
        self.browser_action_sequence(r"""
 show('working');
 const animation=()=>document.querySelector('[data-record-motion]')?.getAnimations({subtree:true})[0];
 const updateKey=()=>JSON.parse(row.dataset.sortValues)[7];
 const original=updateKey();
 check(original>0,'the unread item has an unread key');
 submit('remove');
 const exit=animation();
 if(!exit) throw new Error('Remove must animate the exit.');
 exit.pause();exit.currentTime=exit.effect.getTiming().duration/2;
 check(row.hidden && updateKey()===0,'Remove clears the unread key during the exit');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 const restore=animation();
 check(!row.hidden && restore && restore!==exit,'the refusal reverses the exit animation');
 check(updateKey()===original,'the refusal restores the unread key');
 restore?.finish();await flush();
 check(!animation() && !row.hidden,'the row stays after the animation');
""", add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_pending_park_and_remove_leave_needs_me_with_undo_off(self) -> None:
        item = self.add("Merge the unit", number=1)
        _ = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.GO, target=OWNER.id, what="Merge to main.",
                             why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        steps = r"""
 const [action,filter,label]=PREVIEW;
 const count=name=>document.querySelector('#filter-show-'+name).dataset.filterCount;
 const stateIs=text=>row.querySelector('.list-state').textContent===text &&
  JSON.parse(row.dataset.sortValues)[5]===text.toLowerCase();
 const search=async text=>{
  const input=document.querySelector('#list-search');
  const changed=new Promise(resolve=>input.addEventListener('filterchange',resolve,{once:true}));
  input.value=text;input.dispatchEvent(new Event('input'));
  await changed;
 };
 show('needs-me');
 check(!row.hidden && count('needs-me')==='1','Needs me shows the open Go ask.');
 form.elements.until.value='2026-12-03';
 submit(action);
 check(row.hidden && count('needs-me')==='0' && count(filter)==='1','The counts update before the reply.');
 check(stateIs(label),'The pill and State sort update before the reply.');
 show('all');
 await search('needs me');
 check(row.hidden,'Search for Needs me excludes the '+label+' row.');
 await search(label);
 check(!row.hidden,'Search finds the '+label+' row before the reply.');
 await search('');
 finishPost({reason:'Fixture refuses the action'});await flush();
 check(!row.hidden && count('needs-me')==='1' && count(filter)==='0','A refusal restores the Needs me count.');
 check(stateIs('Needs me'),'A refusal restores the pill and State sort.');
 await search('needs me');
 check(!row.hidden,'Search finds the restored Needs me row.');
"""
        for preview in (("park", "parked", "Parked"), ("remove", "closed", "Closed")):
            with self.subTest(action=preview[0]):
                self.browser_action_sequence(steps.replace("PREVIEW", json.dumps(preview)),
                                             add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_closed_response_clears_unread_when_the_server_reports_read(self) -> None:
        self.browser_action_sequence(r"""
 show('all');
 const updateKey=()=>JSON.parse(row.dataset.sortValues)[7];
 check(updateKey()>0 && row.dataset.unread==='true','the item starts unread');
 submit('remove');
 finishPost({item_state:'Closed',unread:'false'});await flush();
 check(row.dataset.state==='Closed' && row.dataset.unread==='false','the Closed item is read');
 check(updateKey()===0,'the Closed item has a zero Update key');
 check(row.dataset.unread!=='true' && !form.querySelector('[value="read"]'),
  'the Closed item has no unread controls');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_excludes_a_legacy_closed_item_with_a_waiting_question(self) -> None:
        _ = self.add("Open item", number=1)
        item = self.add("Closed with a waiting question", number=2, owner=OTHER.id)
        closed = the_list.close(MORTY.id, item.id, "The report is retired.", source="nate")
        path = the_list.folder(MORTY.id) / f"{item.id}.md"
        question = question_record.Question("Q1", NOW.isoformat(), "Is this working?")
        stored = path.read_text().replace("\n---\n", "\nquestions: "
                                         + json.dumps(json.dumps([question_record.stored(question)])) + "\n---\n", 1)
        _ = path.write_text(stored)
        self.assertEqual(the_list.load(MORTY.id, item.id), replace(closed, questions=(question,)))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        # The first paint leaves out the Closed row but counts it, with its owner chip.
        self.assertNotIn("<strong>Closed with a waiting question</strong>", markup)
        self.assertIn(f'data-filter-value="staff:{OTHER.id}"', markup)
        closed_rows = list_page.render_closed_rows(self.root / "reviews").decode()
        self.assertIn("<strong>Closed with a waiting question</strong>", closed_rows)
        self.browser_action_sequence(r'''
 const chip=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const selected=()=>document.querySelector('[data-filter-row="show"] [aria-pressed="true"]');
 const count=()=>document.querySelector('[data-list-count]').textContent;
 const closedRow=()=>document.querySelector('[data-list-item][data-number="2"]');
 const navigate=async params=>{
  const changed=new Promise(resolve=>addEventListener('hashchange',resolve,{once:true}));
  location.hash=new URLSearchParams(params);
  await changed;
 };
 check(chip('closed').dataset.filterCount==='1' && chip('all').dataset.filterCount==='2',
  'All and Closed count the closed item before its row loads: '+chip('all').dataset.filterCount);
 check(chip('needs-me').dataset.filterCount==='0','The closed question does not count under Needs me.');
 check(count()==='1 of 2 items shown · 0 need you','The total counts the closed item before its row loads: '+count());
 // Under All the Closed rows load when the reader comes near the end of the open rows.
 document.querySelector('[data-closed-rows-end]').scrollIntoView();
 for(let tries=0;tries<50 && !closedRow();tries++) await new Promise(resolve=>setTimeout(resolve,20));
 check(closedRowReads===1 && closedRow() && !closedRow().hidden,'The closed row loads near the end of the open rows and shows under All.');
 check(count()==='2 of 2 items shown · 0 need you' && chip('closed').dataset.filterCount==='1','The counts stay the same after the load: '+count());
 for(const params of [{show:'closed'},{state:'Closed'},{show:'done'}]){
  await navigate(params);
  check(selected().dataset.filterValue==='closed' && count().startsWith('1 of 2') && !closedRow().hidden,
   'An address with '+JSON.stringify(params)+' selects Closed.');
 }
 await navigate({item:row.dataset.key.replace(/L1$/,'L2')});
 const notice=document.querySelector('[data-missing-item]');
 check(notice.hidden && !closedRow().hidden && closedRow().querySelector('.list-toggle').getAttribute('aria-expanded')==='true',
  'A closed item link opens the closed item.');
''', add_item=False, closed_rows=closed_rows)
        self.assertEqual(path.read_text(), stored)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_reads_the_closed_rows_only_when_one_can_show(self) -> None:
        for number in range(1, 41):
            _ = self.add(f"Open item {number}", number=number)
        item = self.add("A closed item", number=41)
        _ = the_list.close(MORTY.id, item.id, "The work is complete.", source="nate")
        closed_rows = list_page.render_closed_rows(self.root / "reviews").decode()
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        markup = markup.replace("data-page-facts ", 'data-page-facts data-studio-etag="W/&quot;closed&quot;" ', 1)
        steps = r'''
 const closedRow=()=>document.querySelector('[data-list-item][data-number="41"]');
 const count=()=>document.querySelector('[data-list-count]').textContent;
 const settle=async()=>{for(let tries=0;tries<10;tries++) await new Promise(resolve=>setTimeout(resolve,20));};
 await settle();
 check(closedRowReads===0 && !closedRow(),'A load under All reads no Closed rows: '+closedRowReads);
 check(count()==='40 of 41 items shown · 0 need you','The total counts the Closed item: '+count());
 show('working');await settle();
 check(closedRowReads===0,'The Working chip reads no Closed rows.');
 show('all');await settle();
 check(closedRowReads===0,'All reads no Closed rows before the reader reaches the end.');
 const failFirst=FAIL_FIRST;
 if(failFirst){
  refreshMarkup=FIRST_PAGE;
  const initial=document.querySelector('[data-list]');
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  for(let tries=0;tries<50 && initial.isConnected;tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(!initial.isConnected,'The full refresh sets the baseline for the unchanged read.');
 }
 const rows=closedRowsMarkup;
 if(failFirst) closedRowsMarkup=undefined;
 document.querySelector('[data-closed-rows-end]').scrollIntoView();
 if(failFirst){
  for(let tries=0;tries<50 && !closedRowReads;tries++) await new Promise(resolve=>setTimeout(resolve,20));
  await settle();
  check(closedRowReads===1 && !closedRow(),'The first read fails and leaves the Closed row absent.');
  closedRowsMarkup=rows;
  const fetchPage=window.fetch;
  const table=document.querySelector('[data-list]');
  let requested;
  window.fetch=(path,options)=>{
   if(path!==location.pathname) return fetchPage(path,options);
   requested=new Headers(options.headers).get('If-None-Match');
   return Promise.resolve(new Response(null,{status:304,headers:{ETag:'W/"closed"'}}));
  };
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  for(let tries=0;tries<50 && !closedRow();tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(requested==='W/"closed"' && table===document.querySelector('[data-list]'),
   'The unchanged refresh keeps the table and sends its ETag.');
  check(closedRowReads===2 && closedRow() && !closedRow().hidden,'The unchanged refresh retries the Closed row.');
 }else{
  for(let tries=0;tries<50 && !closedRow();tries++) await new Promise(resolve=>setTimeout(resolve,20));
  check(closedRowReads===1 && closedRow() && !closedRow().hidden,'The end of the open rows reads the Closed rows under All.');
 }
 check(count()==='41 of 41 items shown · 0 need you','All shows every item after the read: '+count());
'''
        for fail_first in (False, True):
            with self.subTest(fail_first=fail_first):
                self.browser_action_sequence(steps.replace("FAIL_FIRST", json.dumps(fail_first)).replace(
                    "FIRST_PAGE", json.dumps(markup).replace("</", "<\\/")),
                    add_item=False, markup=markup, closed_rows=closed_rows)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_park_refusal_restores_unread_after_a_lost_remove(self) -> None:
        self.browser_action_sequence("""
 const original=JSON.parse(row.dataset.sortValues)[7];
 submit('remove');await finishRowMotion();
 losePost();await flush();await finishRowMotion();
 check(!row.hidden && row.dataset.unread==='true','a lost Remove restores the unread update.');
 form.elements.until.value='2026-12-03';
 submit('park');
 finishPost({reason:'Fixture refuses Park'});await flush();
 show('all');
 check(!row.hidden && row.dataset.state==='Working','the refusal returns the Working row to All');
 check(row.dataset.unread==='true' && form.querySelector('[value="read"]'),
  'the refusal restores the unread controls');
 check(JSON.parse(row.dataset.sortValues)[7]===original,'the refusal restores the Update sort key');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_remove_collapses_and_refusal_restores_the_row(self) -> None:
        _ = self.add("Test List action retries", number=1)
        _ = self.add("Next item", number=2)
        self.browser_action_sequence(r"""
 document.querySelector('[data-sort="0"]').click();
 const next=document.querySelector('[data-number="2"]');
 show('working');
 const top=element=>element.getBoundingClientRect().top;
 const start=top(next),first=top(row);
 const motion=()=>document.querySelector('[data-record-motion]');
 const halfway=animation=>{animation.pause();animation.currentTime=animation.effect.getTiming().duration/2;};
 submit('remove');
 check(row.hidden && requests.length===1,'Remove starts the POST and hides the record in the same turn');
 const leaving=motion();
 check(leaving?.querySelector('[data-detail]:not([hidden])'),'The expanded row fades with its detail.');
 const exit=leaving?.getAnimations({subtree:true})[0];
 check(exit,'Remove starts the shared animation');
 if(!exit) throw new Error('No exit animation');
 halfway(exit);
 const opacity=Number(getComputedStyle(exit.effect.target).opacity);
 check(opacity>0 && opacity<1,'the row fades before it disappears');
 check(top(next)<start && top(next)>first,'the next row moves up during the fade');
 exit.finish();await flush();
 check(!motion() && Math.abs(top(next)-first)<2,'the next row ends in the removed row position');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 const restored=motion()?.getAnimations({subtree:true})[0];
 check(!row.hidden && restored,'the refusal restores the row with an animation');
 if(!restored) throw new Error('No restore animation');
 halfway(restored);
 check(top(next)<start && top(next)>first,'the next row moves down during restore');
 form.requestSubmit(form.querySelector('[value="remove"]'));
 check(!row.hidden && requests.length===1,'A second Remove during the fade sends no POST.');
 restored.finish();await flush();
 submit('remove');
 await finishRowMotion();
 check(!motion() && Math.abs(top(next)-first)<2,'Remove works after the fade ends.');
 finishPost({item_state:'Closed',unread:'false'});await flush();
 // Item 941: All shows a Closed item.
 show('all');
 check(!row.hidden && !motion(),'a filter change to All shows the Closed item');
""", add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_remove_respects_reduced_motion(self) -> None:
        _ = self.add("Check the motion preference", number=1)
        for reduced_motion in (False, True):
            with self.subTest(reduced_motion=reduced_motion):
                self.browser_action_sequence(r"""
 show('working');
 const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches;
 check(reduced===EXPECTED_REDUCTION,'the browser uses the selected motion preference');
 submit('remove');
 check(row.hidden,'Remove hides the item before the response');
 check(Boolean(document.querySelector('[data-record-motion]'))===!reduced,
  'only the full motion setting animates the exit');
 finishPost({reason:'Fixture refuses Remove'});await flush();
 check(!row.hidden,'the refusal restores the row');
 check(Boolean(document.querySelector('[data-record-motion]'))===!reduced,
  'only the full motion setting animates the restoration');
""".replace('EXPECTED_REDUCTION', json.dumps(reduced_motion)), reduced_motion=reduced_motion, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_mark_read_keeps_the_row_and_retries_after_a_lost_response(self) -> None:
        item = self.add("Check the unread update", number=1)
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "An update is ready."}, source="morty")
        self.browser_action_sequence(r"""
 show('all');
 const read=submit('read');
 check(!row.hidden,'Mark read keeps the row in All before the response');
 losePost();await flush();
 check(!row.hidden && row.dataset.unread==='true','a lost Mark read response keeps the row unread');
 check(form.querySelector('[data-send-status]').textContent==='Save not confirmed: Fixture lost response',
  'the restored item shows the failure reason');
 check(!form.querySelector('[value="read"]').disabled,'the restored item can retry Mark read');
 check(submit('read').id===read.id,'the exact Mark read retry uses the same ID');
 finishPost({unread:'false'});await flush();
 check(!row.hidden && row.dataset.unread==='false' && row.dataset.unread!=='true',
  'the saved Mark read clears the dot and keeps the row in All');
""", add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_explicit_actions_keep_open_rows_in_all(self) -> None:
        _ = self.add("Check the current result", number=1)
        _ = self.add("Keep the next result in view", number=2)
        for actions in (("park", "read"), ("read", "park"), ("read",)):
            with self.subTest(actions=actions):
                self.browser_action_sequence("const actions=" + json.dumps(actions) + r""";
 show('all');
 for(const action of actions){
  if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
  check(!row.hidden && recordIsOpen(row),'The action starts with open details.');
  form.elements.until.value='2026-12-03';
  submit(action);
  check(!row.hidden,'All keeps the row visible during '+action+'.');
  const parked=action==='park' || row.dataset.parked==='true';
  const unread=action==='read' ? 'false' : 'true';
  finishPost({unread,parked:String(parked),parked_until:parked ? 'Dec 3 00:00 EST' : ''});
  await flush();
  for(const animation of document.getAnimations()) animation.finish();
  await flush();
  check(!row.hidden && row.dataset.unread===unread,action+' keeps the row in All with the saved unread state.');
 }
 if(actions.includes('park')){
  check(!row.hidden,'All shows the parked row.');
  for(const view of ['needs-me','working','blocked']){
   show(view);
   check(row.hidden,'The parked row is absent from '+view+'.');
  }
  show('parked');
  const note=!recordIsOpen(row) ?
   row.querySelector('[data-parked-note]') : form.querySelector('[data-parked-detail]');
  check(!row.hidden && note.textContent==='Parked until Dec 3 00:00 EST' && note.getClientRects().length>0,
   'Parked shows the row and its parking note.');
 }
""", add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_ask_clears_the_dot_after_saving(self) -> None:
        self.browser_action_sequence(r"""
 show('all');
 check(!row.hidden && row.dataset.unread==='true','the item starts unread');
 form.elements.words.value='Which check passed?';
 form.elements.words.dispatchEvent(new Event('input'));
 submit('question');
 finishPost({unread:'false',waiting_for_answer:'true',open_question:'true'});await flush();
 check(row.dataset.unread==='false' && row.dataset.unread!=='true' && !form.querySelector('[value="read"]'),
  'The saved question clears the unread controls.');
 show('working');
 check(!row.hidden,'The saved question keeps the row in Working.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_moves_question_focus_only_when_the_submitted_row_had_focus(self) -> None:
        _ = self.add("The question item", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=1)
        _ = self.add("The next item", marks=frozenset({the_list.ItemMark.NEEDS_ME}), number=2, owner=OTHER.id)
        for destination in ("next row", "empty view", "user selection", "same row"):
            with self.subTest(destination=destination):
                self.browser_action_sequence("const destination=" + json.dumps(destination) + r""";
 const search=document.getElementById('list-search');
 const next=document.querySelector('[data-number="2"] .list-toggle');
 const all=document.querySelector('[data-filter-row="show"] [data-filter-value="all"]');
 if(destination!=='same row') show('needs-me');
 if(destination==='empty view'){
  search.value='The question item';
  search.dispatchEvent(new CustomEvent('filterchange',{detail:search.value}));
 }
 const input=form.elements.words;
 input.value='Which check passed?';input.dispatchEvent(new Event('input'));
 form.querySelector('[value="question"]').focus();
 submit('question');
 const close=document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]');
 if(destination==='user selection'){close.click();all.focus();}
 // A concurrent edit clears the Needs me mark.
 finishPost({item_state:'Working',item_marks:'[]',unread:'false',
  waiting_for_answer:'true',open_question:'true'});await flush();
 const expected=destination==='same row' ? close :
  destination==='next row' ? next : destination==='empty view' ? search : all;
 check(document.activeElement===expected,'The browser keeps focus at '+destination);
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_blocker_link_reveals_waiting_item_without_changing_filters(self) -> None:
        first = self.add("Check the current result", number=1)
        target = self.add("Check the later result", the_list.ItemState.DELIVERED, number=2)
        _ = the_list.update(MORTY.id, first.id, {
            "blocked_by": (the_list.ItemDependency(target.number, "The check passes."),)}, source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        delivery = list_question_delivery.ask_question(MORTY.id, target.id, the_list.PageRequest("ask", "question", "What passed?"), status)
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            change_page.deliver(delivery, status)
        self.browser_action_sequence(r"""
 const search=document.getElementById('list-search');
 const target=document.querySelector('[data-number="2"]');
 show('working');
 const staffChip=(name,id)=>document.querySelector('[data-filter-row="'+name+'"] [data-filter-value="staff:'+id+'"]');
 staffChip('owner',row.dataset.owner).click();
 staffChip('producer',row.dataset.producer).click();
 search.value='check';search.dispatchEvent(new CustomEvent('filterchange',{detail:search.value}));
 check(target.hidden,'The waiting item stays out of Working.');
 recordDetails(row).querySelector('a[data-record-jump]').click();
 const place=new URLSearchParams(location.hash.slice(1));
 check(!target.hidden && target.closest('[data-linked-item]:not([hidden])') &&
  recordIsOpen(target),'The blocker link opens the waiting item outside the results.');
 check(place.get('show')==='working' && place.get('owner')===row.dataset.owner && search.value==='check',
  'The blocker link keeps Show, Owner and the search');
 staffChip('producer',row.dataset.producer).click();
 check(!target.hidden && recordIsOpen(target) &&
  target.closest('[data-linked-item]:not([hidden])'),'Clicking the selected Producer keeps the linked item open.');
 check(location.hash==='#'+place,'Clicking the selected Producer keeps the address.');
 const results=document.querySelector('table[aria-label="The List"]');
 check(results.querySelectorAll('[data-list-item]:not([hidden])').length===1 &&
  document.querySelector('[data-list-count]').textContent.startsWith('1 of 2'),
  'The linked waiting row counts in All and stays outside Working.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_retired_unread_link_opens_a_read_item_in_the_results(self) -> None:
        _ = self.add("The unread item", number=1)
        target = self.add("The read item", number=2)
        _ = the_list.mark_read(MORTY.id, target.id, source="nate")
        self.browser_action_sequence(r"""
 const target=document.querySelector('[data-number="2"]');
 const results=document.querySelector('table[aria-label="The List"]');
 const section=document.querySelector('[data-linked-item]');
 const count=document.querySelector('[data-list-count]');
 location.hash=new URLSearchParams({show:'unread',unread:'1',item:target.dataset.key}).toString();
 await flush();
 check(section.hidden && results.contains(target) && !target.hidden && recordIsOpen(target) &&
  count.textContent.startsWith('2 of 2'),'An old Unread only link opens the read item in the results.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_save_keeps_later_edits_and_ignores_a_response_after_reopen(self) -> None:
        self.browser_action_sequence(r'''
 const view=document.querySelector('[data-record-inline-view]');
 const close=document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]');
 const open=()=>row.querySelector('.list-toggle').click();
 const details=()=>recordDetails(row);
 const edit=(field,value)=>{field.value=value;field.dispatchEvent(new Event('input'));};
 const words=form.elements.words;
 edit(words,'Check the logs.');submit('tell');
 edit(words,'Check the logs again.');edit(words,'Check the logs.');
 words.focus();words.setSelectionRange(2,5);
 finishPost({item_state:'Working',unread:'false'});await flush();
 check(words.value==='Check the logs.' && document.activeElement===words &&
  words.selectionStart===2 && words.selectionEnd===5,
  'A saved Tell keeps words edited during the save and keeps their selection.');
 submit('tell');close.click();open();
 const reopened=details().querySelector('[data-feedback-form]');
 edit(reopened.elements.words,'Keep these later words.');
 finishPost({item_state:'Closed',unread:'false'});await flush();
 check(document.querySelector('[data-record-inline-view]') && details().querySelector('[data-feedback-form]')===reopened &&
  reopened.elements.words.value==='Keep these later words.',
  'A response from before Close leaves the reopened item and its draft in place.');
 submit('tell',reopened);
 edit(reopened.elements.words,'Keep the words after Tell.');
 failPostBody();await flush();
 const error=view.querySelector('[data-record-error]');
 check(!error.hidden && error.textContent==='Saved; the item could not refresh.' &&
  reopened.elements.words.value==='Keep the words after Tell.',
  'An unreadable successful response reports a display error and keeps the draft.');
''', reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_undo_keeps_the_words_and_leaves_the_row_unsent(self) -> None:
        self.browser_action_sequence(r'''
 const until=(test,label)=>new Promise((resolve,reject)=>{
  const ready=()=>{
   if(!test()) return;
   observer.disconnect();clearTimeout(timer);resolve();
  };
  const observer=new MutationObserver(ready);
  observer.observe(document,{subtree:true,childList:true,characterData:true});
  const timer=setTimeout(()=>{
   observer.disconnect();reject(new Error(label));
  },HANG_GUARD_MS);
  ready();
 });
 const before={state:row.dataset.state,unread:row.dataset.unread};
 const listFetch=window.fetch;let undos=0;
 window.fetch=async(path,options={})=>{
  if(String(path).endsWith('/undo')){undos++;return Response.json({outcome:'undone'});}
  if(options.method==='POST' && !requests.length){
   requests.push(new URLSearchParams(options.body));
   return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  return listFetch(path,options);
 };
 const words=form.elements.words,notice=form.querySelector('[data-send-status]');
 words.value='Tell morty after Undo.';words.dispatchEvent(new Event('input'));
 submit('tell');
 await until(()=>document.querySelector('[data-send-undo] button'),'The Undo toast did not show.');
 check(document.querySelector('[data-send-undo] span').textContent==='Sent to morty.',
  'The toast names the record keeper.');
 check(!row.getClientRects().length,'The List item leaves when the Undo toast shows.');
 document.querySelector('[data-send-undo] button').click();
 await until(()=>notice.textContent==='Undone. Edit and send again.','The row did not say that the send was undone.');
 check(words.value==='Tell morty after Undo.','After Undo the Tell keeps its words.');
 await until(()=>row.getClientRects().length && document.activeElement===words,'Undo did not show the row and focus the draft.');
 check(row.dataset.state===before.state && row.dataset.unread===before.unread,
  'After Undo the row keeps its state and its unread mark, so it is not marked sent.');
 check(undos===1 && requests.length===1,'Undo posts once and nothing else is sent.');
'''.replace('HANG_GUARD_MS', str(TEST_HANG_GUARD_SECS * 1000)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_ordinary_question_and_answer_move_between_studio_chips(self) -> None:
        states = the_list.ItemState
        repaired = self.file_repaired_report("Check the repaired menu")
        cases = ((states.WORKING, the_list.NO_ITEM_MARKS, "working"),
                 (states.WORKING, frozenset({the_list.ItemMark.NEEDS_ME}), "needs-me"),
                 (states.DELIVERED, the_list.NO_ITEM_MARKS, "delivered"),
                 (states.WORKING, frozenset({the_list.ItemMark.BLOCKED}), "blocked"))
        items = [(chip, self.add(f"Check {chip}", state, marks=marks)) for state, marks, chip in cases]
        items.append(("delivered", repaired))
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              patch.object(change_page, "send_to_staff", return_value=None),
              self.studio_review_server() as origin):
            for chip, item in items:
                state = item.state
                with self.subTest(chip=chip, item=item.number):
                    self.open_studio_review_fixture(origin, "?show=all")
                    row = f'document.querySelector(\'[data-number="{item.number}"]\')'
                    form = f'recordDetails({row}).querySelector("[data-feedback-form]")'
                    self.studio_click(f'{row}.querySelector(".list-toggle")')
                    self.studio_wait(form)
                    _ = self.studio_evaluate(f"""{form}.elements.words.value='Does the check pass?';
 {form}.elements.words.dispatchEvent(new Event('input'));""")
                    self.studio_click(f'{form}.querySelector(\'[value="question"]\')')
                    waiting = f'document.querySelector("#filter-show-{chip}")'
                    self.studio_wait(f'{row}.dataset.waitingForAnswer==="true"')
                    self.studio_click('document.querySelector("#filter-show-answering")')
                    self.assertIs(self.studio_evaluate(f'!{row}.hidden && {row}.dataset.state==={json.dumps(state)}'), True)

                    if chip == "needs-me":
                        _ = the_list.update(MORTY.id, item.id, {"latest_status": "Review the new result."}, source="morty")
                    self.answer_studio_question(item)
                    _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                    answers = 'document.querySelector("#filter-show-answered")'
                    self.studio_wait(f'{row}.dataset.unreadAnswer==="true"')
                    self.studio_click(answers)
                    self.assertIs(self.studio_evaluate(f'!{row}.hidden && {row}.dataset.state==={json.dumps(state)}'), True)
                    if not self.studio_evaluate(f'recordIsOpen({row})'):
                        self.studio_click(f'{row}.querySelector(".list-toggle")')
                    self.studio_wait(form)
                    self.assertIs(self.studio_evaluate(f'{form}.closest(".list-panel").textContent.includes("The check passed.")'), True)
                    self.studio_click(f'{form}.querySelector(\'[value="read"]\')')
                    self.studio_wait(f'{row}.dataset.unreadAnswer==="false"')
                    self.studio_click(waiting)
                    self.assertIs(self.studio_evaluate(f'!{row}.hidden'), True)
                    saved = the_list.load(MORTY.id, item.id)
                    self.assertIs(saved.state, state)
                    self.assertFalse(the_list.unread_answer_ids(saved))
                    if chip == "needs-me":
                        self.assertIs(self.studio_evaluate(f'{row}.dataset.unread==="false"'), True)
        self.assertEqual(send.call_count, len(items))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_held_actions_do_not_return_the_row_to_its_chip(self) -> None:
        """Each held action moves the row out of its chip once; it stays gone while the server delivers (L853/I211)."""
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        park = "form.querySelector('[data-later-toggle]').click();form.querySelector('[data-later-choose]').click();"
        for action, words, before, show in (
            ("not works", "Two choices are still missing.", "", "delivered"),
            ("works", "", "", "delivered"),
            ("works", "The menu works.", "", "working"),
            ("read", "", "", "answered"),
            ("park", "", park, "delivered"),
            ("remove", "", "", "delivered"),
        ):
            with self.subTest(action=action, show=show):
                title = f"The menu hides choices for {action}"
                if action == "read":
                    item = self.answered_item(title)
                elif action == "remove":
                    item = self.file_repaired_report(title, kind=the_list.ReportKind.ENHANCEMENT)
                elif show == "working":
                    item = self.add(title, item_type=the_list.ItemType.BUG)
                else:
                    item = self.file_repaired_report(title)
                self.assertEqual(self.held_action_steps(item, action, words, before, show), [])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_held_question_hides_the_item_and_failure_restores_it(self) -> None:
        item = self.add("Ask about the first item", number=1)
        _ = self.add("Keep the second item visible", number=2)
        steps = r'''
 const loaded=window.fetch;
 window.fetch=(url,options={})=>{
  if(String(url).startsWith('/send-hold/'))
   return Promise.resolve(Response.json({reason:'The question failed.'},{status:400}));
  if(options.method!=='POST') return loaded(url,options);
  requests.push(new URLSearchParams(options.body));
  return Promise.resolve(Response.json({hold:'a'.repeat(24),seconds:30},
   {status:202,headers:{'X-Send-Hold':'held'}}));
 };
 const shown=()=>[...document.querySelectorAll('[data-list-item]')].filter(item=>item.getClientRects().length);
 const all=document.querySelector('[data-filter-row="show"] [data-filter-value="all"]');
 const order=()=>shown().map(item=>item.dataset.key).join();
 const before=order(),words=form.elements.words;
 const notice=form.querySelector('[data-send-status]'),text='Which check passed?';
 const changed=async(test,message)=>{
  const end=performance.now()+4000;
  while(!test()){
   if(performance.now()>end) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 words.value=text;words.dispatchEvent(new Event('input'));
 submit('question');
 const toast=()=>document.querySelector('[data-send-undo]:has(button)');
 await changed(toast,'The Undo toast did not show.');
 const message=toast().querySelector('span').textContent;
 check(message==='Saved.','The toast shows the usual saved message.');
 check(shown().length===1 && !row.getClientRects().length && all.dataset.filterCount==='1',
  'The held question removes its item from the List and the chip count.');
 toast().getAnimations()[0].finish();
 await changed(()=>notice.textContent==='Not saved: The question failed. Your words were not sent.',
  'The row did not report the failure.');
 await changed(()=>row.getClientRects().length,'The failed question did not return.');
 check(order()===before && recordIsOpen(row) && words.value===text && all.dataset.filterCount==='2',
  'Failure restores the open item, its draft, and the chip count.');
'''
        for producer in (MORTY, DWIGHT):
            with self.subTest(producer=producer.name):
                _ = the_list.update(MORTY.id, item.id, {"producer": producer.id}, source="morty")
                with patch.object(session_pane, "session_place"):
                    self.browser_action_sequence(steps, add_item=False, window_size=(500, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_refused_held_ask_shows_unsent_words_and_keeps_the_draft(self) -> None:
        self.browser_action_sequence(r'''
 const notice=form.querySelector('[data-send-status]');
 const failure='the List token does not match this page';
 const draft='Which check passed?';
 const words=form.elements.words;
 const changed=async(test,message)=>{
  const end=performance.now()+4000;
  while(!test()){
   if(performance.now()>end) throw new Error(message);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
 window.fetch=async(url,options={})=>{
  if(String(url).startsWith('/send-hold/')) return Response.json({reason:failure},{status:400});
  if(options.method!=='POST') throw new Error('Fixture refresh refused');
  requests.push(new URLSearchParams(options.body));
  return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
 };
 words.value=draft;words.dispatchEvent(new Event('input'));
 submit('question');
 const toast=()=>document.querySelector('[data-send-undo]:has(button)');
 await changed(toast,'The Undo toast did not show.');
 toast().getAnimations()[0].finish();
 await changed(()=>notice.getClientRects().length && !notice.hidden,'The refusal did not appear.');
 check(notice.getClientRects().length && notice.textContent.includes('Your words were not sent.'),
  'The open card shows that the words were not sent.');
 check(recordIsOpen(row) && words.value===draft,'The open card keeps the words.');
''', window_size=(500, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_ask_shows_saved_and_keeps_the_named_recipient(self) -> None:
        item = self.add("Check the assigned item", number=1)
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        root = self.root / "reviews"
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=1\n")
        script = r"""
(async()=>{
 const row=document.querySelector('[data-number="1"]');
 row.querySelector('.list-toggle').click();
 const form=await STUDIO_FORM(row);
 const ask=form.querySelector('[value="question"]');
 const label=ask.getAttribute('aria-label');
 const toast=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   const text=document.querySelector('[data-send-undo] span');
   if(text){observer.disconnect();resolve(text.textContent);}
  });
  observer.observe(document.body,{childList:true,subtree:true});
 });
 const sent=new Promise(resolve=>{
  const request=window.fetch;
  window.fetch=async(url,options)=>{
   const response=await request(url,options);
   if(String(url).startsWith('/send-hold/') && response.status!==202){
    const result=await response.clone().json();
    resolve(response.ok && !result.send_failure && !result.no_message);
   }
   return response;
  };
 });
 form.elements.words.value='Which check passed?';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 if(ask.disabled) throw new Error('Ask question is disabled.');
 ask.click();
 return [label,await toast,await sent];
})()
""".replace("STUDIO_FORM", AWAIT_STUDIO_FORM)
        with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(serve, "loaded_module_stamps", return_value={}),
              patch.object(list_page, "counts_strip", return_value=""),
              patch.object(session_pane, "session_place"),
              patch.object(unrouted_alert, "message_outcome", return_value=question_outcome()) as send,
              started_review_server(("127.0.0.1", 0), root) as server):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            browser = self.chrome()
            try:
                browser.navigate(f"http://127.0.0.1:{server.server_port}{list_page.PAGE_PATH}")
                result = browser.command("Runtime.evaluate", {"expression": script, "awaitPromise": True,
                                                               "returnByValue": True}, browser.session)
                self.assertNotIn("exceptionDetails", result)
                self.assertEqual(cast(dict[str, object], result["result"])["value"],
                                 [f"Ask question, {DWIGHT.name}", "Saved.", True])
            finally:
                browser.navigate("about:blank")
                server.shutdown()
                thread.join()
        send.assert_called_once()
        assert send.call_args is not None
        self.assertEqual(send.call_args.args[0], f"session:{DWIGHT.current_session}")
        self.assertIn("Which check passed?", cast(str, send.call_args.args[2]))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_tell_undo_toast_names_the_signed_producer(self) -> None:
        item = self.add("Check the assigned item", number=1)
        steps = r"""
 const listFetch=window.fetch;
 window.fetch=(path,options={})=>{
  if(options.method==='POST' && new Headers(options.headers).get('X-Undo-Hold')==='1'){
   requests.push(new URLSearchParams(options.body));
   return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
  }
  return listFetch(path,options);
 };
 const toast=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   const text=document.querySelector('[data-send-undo] span');
   if(text){observer.disconnect();resolve(text.textContent);}
  });
  observer.observe(document.body,{childList:true,subtree:true});
 });
 const words=form.elements.words;
 words.value='Check the result.';words.dispatchEvent(new Event('input'));
 const label=form.querySelector('[value="tell"]').textContent;
 const name=label.replace(/^Tell /,'');
 submit('tell');
 const shown=await toast;
 check(shown==='Sent to '+name+'.','The Tell button and toast name the same receiver.');
 if(DIFFERENT_KEEPER) check(shown==='Sent to dwight.','The Undo toast names the signed producer.');
"""
        for producer in (MORTY, DWIGHT):
            with self.subTest(producer=producer.name):
                _ = the_list.update(MORTY.id, item.id, {"producer": producer.id}, source="morty")
                self.browser_action_sequence(
                    steps.replace('DIFFERENT_KEEPER', json.dumps(producer.id != MORTY.id)), add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_ask_compares_inline_and_deferred_review_links(self) -> None:
        root = self.root / "reviews"
        item = self.add("Keep the linked Review in place", number=1)
        _ = the_list.link(MORTY.id, item.id, ("sdlc/C1",), source="morty")
        change = review_items.ReviewItem("sdlc/C1", "sdlc/C1", review_items.ReviewType.CHANGE,
            OWNER.id, OWNER.id, "Check the change", review_items.ReviewState.OPEN,
            review_items.ReviewTimes(NOW, NOW), (), (), review_items.ProposalLedgerSource(self.root / "review.md"))
        published: list_page.ReviewRecords = {change.key: change}
        initial = self.render_card_fixture(root, include_counts=False, review_records=published).decode()
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "The question was saved."}, source="morty")
        saved = self.render_card_fixture(root, include_counts=False, review_records=published).decode()
        deferred = self.render_card_fixture(root, defer_counts=True, review_records={}).decode()
        updates = list_page.render_review_updates(root, staff.snapshot(), published)
        changed = self.render_card_fixture(root, include_counts=False, review_records={
            change.key: replace(change, state=review_items.ReviewState.DONE)}).decode()
        steps = r'''
 const view=document.querySelector('[data-record-inline-view]');
 const detail=view.querySelector('[data-record-inline-detail]');
 const links=()=>detail.querySelector('[data-list-review-links]');
 const fetchPage=window.fetch;
 let countReads=0,lastPageQuery;
 window.fetch=(url,options)=>{
  const query=new URL(url,location.href).searchParams;
  if(query.has('counts')){countReads++;return Promise.resolve({headers:new Headers(),ok:true,text:async()=>DEFERRED_LINKS});}
  if(options?.method!=='POST') lastPageQuery=query;
  return fetchPage(url,options);
 };
 const refresh=async markup=>{
  refreshMarkup=markup;
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();
 };
 const savedPage=new DOMParser().parseFromString(SAVED_PAGE,'text/html');
 const savedRow=savedPage.querySelector('[data-list-item]');
 form.elements.words.value='Did the review change?';
 form.elements.words.dispatchEvent(new Event('input'));
 submit('question');
 refreshMarkup=DEFERRED_PAGE;deliveryPending=false;
 finishPost({item_state:'Working',unread:savedRow.dataset.unread,unread_sort:JSON.parse(savedRow.dataset.sortValues)[7],
  detail_html:recordDetails(savedRow).innerHTML,
  detail_revision:savedRow.dataset.detailRevision,delivery_pending:true,delivery:'fixture-delivery'});
 await flush();
 check(countReads===1 && lastPageQuery.has('delivery') && links().textContent.includes('1 change for you'),
  'The saved Ask keeps the same links when the page defers them.');
 const shownForm=detail.querySelector('[data-feedback-form]');
 await refresh(SAVED_PAGE);
 check(!lastPageQuery.has('delivery') && detail.querySelector('[data-feedback-form]')===shownForm,
  'Identical inline links keep the same form after delivery ends.');
 await refresh(CHANGED_PAGE);
 check(links().textContent.includes('Reviews done') && detail.querySelector('[data-feedback-form]')===shownForm,
  'The refresh applies the Review status and keeps the form.');
'''
        for key, value in (("SAVED_PAGE", saved), ("DEFERRED_PAGE", deferred),
                           ("DEFERRED_LINKS", updates), ("CHANGED_PAGE", changed)):
            steps = steps.replace(key, json.dumps(value).replace("</", "<\\/"))
        self.browser_action_sequence(steps, reduced_motion=True, add_item=False, markup=initial)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_save_readbacks_time_out_before_headers_and_during_the_body(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "page_request_timeout_seconds=4\n")
        _ = self.add("Keep the List usable after a timeout", number=1)
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        steps = r'''
 const action=ACTION,headerStall=HEADER_STALL;
 const view=document.querySelector('[data-record-inline-view]');
 const error=view.querySelector('[data-record-error]');
 const fetchPage=window.fetch,deadlines=new Map();
 AbortSignal.timeout=milliseconds=>{
  const timer=new AbortController();
  deadlines.set(timer.signal,{timer,milliseconds});
  return timer.signal;
 };
 let stalled,reads=0,followUps=0;
 window.fetch=(url,options)=>{
  if(options?.method==='POST') return fetchPage(url,options);
  if(stalled){followUps++;return fetchPage(url,options);}
  const query=new URL(url,location.href).searchParams;
  const readback=action!=='question';
  check(query.has('item-state')===readback,'The save starts the expected readback request.');
  stalled=options?.signal;
  if(!stalled) throw new Error('The readback has no timeout signal.');
  if(headerStall) return new Promise((resolve,reject)=>{
   stalled.addEventListener('abort',()=>reject(stalled.reason),{once:true});
  });
  const stream=new ReadableStream({start(controller){
   stalled.addEventListener('abort',()=>controller.error(stalled.reason),{once:true});
  }});
  const response=new Response(stream);
  const method=readback ? 'json' : 'text';
  const read=response[method].bind(response);
  response[method]=()=>{reads++;return read();};
  return Promise.resolve(response);
 };
 form.elements.until.value='2026-12-03';
 form.elements.words.value='Did the check pass?';
 form.elements.words.dispatchEvent(new Event('input'));
 submit(action);
 if(action==='question') finishPost({delivery_pending:false,detail_unavailable:true});
 else if(action==='park'){await loseParkPost();losePost();}
 else losePost();
 await flush();
 check(reads===(headerStall ? 0 : 1),'The request stalls at the selected stage.');
 const deadline=deadlines.get(stalled);
 check(deadline?.milliseconds===4000,'The readback uses the configured timeout.');
 deadline.timer.abort(new DOMException('The fixture timed out.','TimeoutError'));
 await flush();
 if(action==='question')
  check(!error.hidden && error.textContent==='Saved; the item could not refresh.',
   'The confirmed save reports a display error.');
 else
  check((form.querySelector('[data-send-status]').textContent+
   document.querySelector('[data-hidden-action-status]').textContent).includes('Save not confirmed: Fixture lost response'),
   'The closing save stays unconfirmed.');
 check(!form.dataset.sending && followUps>0,'The timeout releases the save and lets a List refresh start.');
'''
        for action in ("question", "park", "remove"):
            for header_stall in (True, False):
                with self.subTest(action=action, header_stall=header_stall):
                    script = steps.replace("ACTION", json.dumps(action)).replace("HEADER_STALL", json.dumps(header_stall))
                    self.browser_action_sequence(script, reduced_motion=True, add_item=False, markup=markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_list_closing_action_closes_when_the_saved_detail_is_unavailable(self) -> None:
        _ = self.add("Test List action retries", number=1)
        steps = r'''
 form.elements.until.value='2026-12-03';
 submit(ACTION);
 finishPost({detail_unavailable:true,delivery_pending:true});
 await flush();
 const error=document.querySelector('[data-hidden-action-status]');
 check(!document.querySelector('[data-record-inline-view]') && !error.hidden && error.textContent.includes('Saved; the item could not refresh.'),
  'A confirmed closing action collapses the row and reports the display failure.');
'''
        for action in ("park", "remove"):
            with self.subTest(action=action):
                self.browser_action_sequence(steps.replace("ACTION", json.dumps(action)), reduced_motion=True,
                                             add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_restores_ask_focus_after_a_failed_post(self) -> None:
        self.browser_action_sequence(r"""
 show('working');
 const ask=form.querySelector('[value="question"]'),input=form.elements.words;
 input.value='Which check passed?';input.dispatchEvent(new Event('input'));
 ask.focus();
 submit('question');
 check(!row.hidden && ask.disabled,'The row stays in Working with Ask disabled during the request');
 ask.blur();
 check(document.activeElement===document.body,'The browser has no focused control while Ask is disabled');
 losePost();await flush();
 check(!row.hidden && !ask.disabled && document.activeElement===ask,'The restored Ask button has focus');
 submit('question');
 const search=document.getElementById('list-search');
 document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]').click();
 search.focus();
 finishPost({reason:'The POST was refused'});await flush();
 check(document.activeElement===search,'A failed request preserves the focus the user chose');
""", reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_keeps_row_focus_through_refresh_when_an_older_question_failed(self) -> None:
        _ = self.add_item_with_failed_question()
        self.browser_action_sequence(r"""
 const ask=form.querySelector('[value="question"]'),input=form.elements.words;
 check(!recordDetails(row).querySelector('[data-question-delivery-failed]'),'The older question shows no delivery failure.');
 refreshMarkup=listSnapshot();
 input.value='Which check is next?';input.dispatchEvent(new Event('input'));
 ask.focus();
 submit('question');
 ask.blur();
 finishPost({unread:'false',waiting_for_answer:'false'});await flush();
 const refreshed=document.querySelector('[data-number="1"]');
 check(refreshed===row && !refreshed.hidden,'The refresh keeps the same row visible');
 check(recordIsOpen(refreshed) && document.activeElement===refreshed.querySelector('.list-toggle'),
  'The expanded row keeps focus through refresh');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_restores_the_selected_action_on_another_item_after_refresh(self) -> None:
        _ = self.add_item_with_failed_question()
        _ = self.add("The next open item", number=2)
        self.browser_action_sequence(r"""
 const other=document.querySelector('[data-number="2"]');
 const remove=recordDetails(other).querySelector('button[value="remove"]');
 refreshMarkup=listSnapshot();
 const ask=form.querySelector('[value="question"]'),input=form.elements.words;
 input.value='Which check is next?';input.dispatchEvent(new Event('input'));
 ask.focus();
 submit('question');
 other.querySelector('.list-toggle').click();
 remove.focus();
 check(document.activeElement===remove,'The user selects Remove on the other item during the request');
 finishPost({unread:'false',waiting_for_answer:'false'});await flush();
 const refreshed=document.querySelector('[data-number="2"]');
 check(refreshed===other && !refreshed.hidden,'The refresh leaves the other open row in place');
 check(document.activeElement===recordDetails(refreshed).querySelector('button[value="remove"]'),
  'Remove on the same item keeps focus through refresh');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_restores_the_column_sort_focus_after_refresh(self) -> None:
        _ = self.add_item_with_failed_question()
        self.browser_action_sequence(r"""
 const sort=document.querySelector('[data-sort="4"]');
 refreshMarkup=listSnapshot();
 form.elements.words.value='Which check is next?';form.elements.words.dispatchEvent(new Event('input'));
 form.querySelector('[value="question"]').focus();
 submit('question');
 document.querySelector('[data-list-item] .list-toggle[aria-expanded=true]').click();
 sort.focus();
 finishPost({unread:'false',waiting_for_answer:'false'});await flush();
 const renewed=document.querySelector('[data-sort="4"]');
 check(renewed!==sort,'The List replaces the sort button during refresh');
 check(document.activeElement===renewed,'The selected column sort keeps focus');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_question_response_preserves_focus_in_the_parent_console(self) -> None:
        _ = self.add("The question item", number=1)
        _ = self.add("The next item", number=2, owner=OTHER.id)
        self.browser_action_sequence(r"""
 show('working');
 const ask=form.querySelector('[value="question"]'),input=form.elements.words;
 const nav=parent.document.getElementById('console-nav');
 input.value='Which check passed?';input.dispatchEvent(new Event('input'));
 ask.focus();
 check(document.hasFocus() && document.activeElement===ask,'Ask starts with focus in the List frame');
 submit('question');
 check(!row.hidden,'The question item stays in Working while the request is pending.');
 nav.focus();
 check(!document.hasFocus() && parent.document.activeElement===nav,'The user focuses the console during the request');
 finishPost({unread:'false',waiting_for_answer:'true',open_question:'true'});await flush();
 // Item 941: the producer has the next move, so the asked item stays in Working with its record open.
 check(!row.hidden,'The saved question stays in Working.');
 check(parent.document.activeElement===nav,'The response preserves the console focus');
""", add_item=False, reduced_motion=True, in_frame=True)

    def test_go_box_role_text_log_line_and_hidden_boxes(self) -> None:
        merge = staff.StaffRow(staff.StaffId("6c0c0a8e-3c1f-4d8e-9e43-0d51f0a7c2b1"), "unit", "natemerge",
                               staff.ReportsTo(OWNER.id), current_session=staff.StaffId("1b7f6f43-5d55-4a8e-b0a4-7a3e2b9b6c10"),
                               unit_type=staff.UnitDetails("merge"))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, OWNER, OTHER, merge)]}))
        members = staff.snapshot()
        names = staff_names.StaffNames(members)
        def text(markup: str) -> str:
            return " ".join(re.sub(r"<[^>]+>", " ", markup).split()).replace(" :", ":")
        self.assertEqual(text(list_page.staff_role_html(merge, names)), "the merge director of sdlc")
        self.assertEqual(text(list_page.staff_role_html(MORTY, names)), "the List producer")
        self.assertRegex(list_page.staff_role_html(merge, names),
                         r'data-color-text="role.unit-director" style="color:#ffaf02">merge director</span>')
        self.assertRegex(list_page.staff_role_html(MORTY, names),
                         r'data-color-text="role.producer" style="color:#90fe42">List producer</span>')
        item = self.add("Merge the needsme unit", number=1)
        ask = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.GO, target=merge.id, what="Merge needsme to main.",
                               why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        unknown = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.APPROVAL, target=staff.StaffId("gone-session"),
                                   what="Publish the key.", why="It needs nate.", config=True, requester=MORTY.id, source="morty")
        opened = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.answerable_asks(opened, members), (ask,))
        self.assertNotIn(unknown, the_list.answerable_asks(opened, members))
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertEqual(markup.count("data-ask="), 1)
        self.assertIn("natemerge, the merge director of sdlc", text(without_role_colors(markup)))
        self.assertRegex(markup, r'Pressing Go sends your go to <span[^>]*data-color-text="role.unit-director"[^>]*>natemerge</span>\.')
        sent = "Go sent to natemerge. This log shows when natemerge starts and when it is done."
        # The open Go box holds the line only in its template; the page shows it after the Go.
        self.assertEqual((markup.count("<template data-go-sent>"), markup.count('class="list-go-sent"')), (1, 1))
        _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, "0" * 32, source="nate")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertNotIn("data-ask=", markup)
        self.assertIn("Go — nate: Merge needsme to main. → natemerge", text(without_role_colors(markup)))
        # List 1059: a given Go names where it went until the target starts it; then the log says it runs.
        self.assertEqual(text(without_role_colors(markup)).count(sent), 1)
        _ = the_list.start_go(MORTY.id, item.id, ask.ask_id, "0" * 32, caller=merge.id)
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertNotIn(sent, text(without_role_colors(markup)))
        self.assertIn("Go request A1 is running", text(without_role_colors(markup)))
        closed = self.add("Closed with an open ask", number=2)
        _ = the_list.add_ask(MORTY.id, closed.id, kind=the_list.AskKind.GO, target=merge.id, what="Merge.",
                             why="It needs nate.", config=False, requester=MORTY.id, source="morty")
        closed = the_list.close(MORTY.id, closed.id, "Done.", source="nate")
        self.assertEqual((len(the_list.open_asks(closed)), the_list.answerable_asks(closed, members)), (1, ()))
        entry = next(entry for entry in list_page.records(include_closed=True) if entry.item.id == closed.id)
        self.assertEqual(list_page.ask_boxes(entry, "secret", names), "")

    def test_withdrawn_ask_loses_its_button_and_cannot_grant_a_go(self) -> None:
        item = self.add("Merge the needsme unit", number=1)
        ask = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.GO, target=OWNER.id, what="Merge.",
                               why="The merge needs nate's go.", config=False, requester=MORTY.id, source="morty")
        root = self.root / "reviews"
        # Save the record as a click does before it closes the ask.
        entry = go_ledger.record(root, ask=ask, item=f"{MORTY.id}/{item.id}", recipients=(OWNER.id,),
                                 client="192.0.2.2", page="/console/list.html", moment=the_list.now())
        with patch.object(list_page, "counts_strip", return_value=""):
            self.assertIn('data-ask="A1"', self.render_card_fixture(root).decode())
            the_list.withdraw_ask(MORTY.id, item.id, ask.ask_id, "The merge is complete.", caller=MORTY)
            markup = self.render_card_fixture(root).decode()
        self.assertNotIn('data-ask="A1"', markup)
        self.assertIn("Ask A1 withdrawn", markup)
        self.assertIn("The merge is complete.", markup)
        with self.assertRaisesRegex(the_list.ListError, "This ask is no longer open"):
            _ = the_list.give_go(MORTY.id, item.id, ask.ask_id, entry["go_id"], source="nate")
        self.assertEqual(go_ledger.check(root, entry["go_id"], OWNER.id),
                         {"ok": False, "text": "the List has no closed ask for this Go."})
        self.assertFalse(go_ledger.read(root, entry["go_id"])["used"])

    def test_go_box_displays_the_role_of_a_standalone_session(self) -> None:
        identity = staff.StaffId("6c0c0a8e-3c1f-4d8e-9e43-0d51f0a7c2b1")
        clone = staff.StaffRow(identity, "session", "alpha-copy", staff.StaffRoot(), current_session=identity,
                               launch_folder=staff.SessionLaunchFolder("natedev", self.root),
                               home=staff.SessionHome(self.root / ".claude"))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, OWNER, OTHER, clone)]}))
        item = self.add("Review the clone's work")
        ask = the_list.add_ask(MORTY.id, item.id, kind=the_list.AskKind.GO, target=identity,
                               what="Continue the review.", why="The clone needs nate's go.",
                               config=False, requester=MORTY.id, source="morty")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        self.assertIn(f'data-ask="{ask.ask_id}"', markup)
        self.assertIn("alpha-copy, a standalone session", re.sub(r"<[^>]+>", "", without_role_colors(markup)))

    def test_assigned_producer_receives_and_answers_a_legacy_list_question(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        keeper = staff.StaffId("legacy-keeper")
        for recover in (False, True):
            with self.subTest(recover=recover):
                item = self.add("Check the legacy List item")
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                legacy = the_list.folder(keeper)
                legacy.mkdir(parents=True, exist_ok=True)
                source = legacy / f"{item.id}.md"
                _ = (the_list.folder(MORTY.id) / source.name).rename(source)
                request, token = list_page.signed_item_request(
                    list_page.ListRecord(keeper, item), list_page.form_secret(status.root))
                with patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")):
                    asked = list_page.submit(status.root, urlencode(dict(
                        keeper=keeper, id=item.id, request=request, token=token, action="question",
                        words="Which check passed?", until="")), status)
                assert isinstance(asked, list_page.ListQuestionDelivery)
                delivery = asked.delivery
                assert isinstance(delivery, change_page.PageQuestionSend)
                assert isinstance(delivery.job, change_page.QuestionJob)
                claimed = delivery.job.record
                self.assertEqual(claimed.recipient_id, DWIGHT.id)
                self.assertEqual(claimed.source.path, str(source.resolve()))
                path = status.path(delivery.page, delivery.row)
                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    if recover:
                        with status.locked():
                            change_page.advance_question_attempt(path, claimed, replace(
                                claimed, state=delivery_state.QuestionSendState.READY,
                                owner=delivery_state.NoQuestionSendOwner()))
                        _ = delivery.job.release()
                        change_page.recover_review_messages(status)
                    else:
                        list_page.deliver(asked)
                with self.subTest(check="delivery"):
                    send.assert_called_once_with(DWIGHT.id, claimed.message, claimed.message_id)
                    self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)
                command = claimed.message.split("Answer with this command: ", 1)[1].splitlines()[0]
                arguments = ["The smoke test passed." if word == "<answer>" else word
                             for word in shlex.split(command)[2:]]
                with (patch.object(staff, "caller_identity", return_value=DWIGHT.current_session),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                    result = the_list.main(arguments)
                self.assertEqual(result, 0, errors.getvalue())
                answered = the_list.load(keeper, item.id)
                answer = answered.questions[0].answer
                assert isinstance(answer, question_record.Answer)
                self.assertEqual(answer.text, "The smoke test passed.")
                self.assertEqual(answered.log[-1].source, DWIGHT.name)
                self.assertEqual(answered.unread_since, NOW)

    def test_restart_recovers_an_old_question_through_mortys_list_link(self) -> None:
        status = change_page.DeliveryStatus(self.root / "reviews")
        folder = the_list.folder(MORTY.id)
        linked = the_list.folder(OTHER.id)
        linked.mkdir(parents=True)
        folder.parent.mkdir(parents=True)
        folder.symlink_to(linked, target_is_directory=True)
        item = self.add("Check the linked List folder")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        with patch.object(session_pane, "session_place", return_value=HerdrPlace("native", "w1:p1")):
            asked = list_page.submit(status.root, urlencode(self.fields(
                item, "question", words="Which check passed?")), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        claimed = delivery.job.record
        self.assertEqual(claimed.source.path, str(linked / f"{item.id}.md"))
        self.assertIn(f" --keeper {MORTY.id} ", claimed.message)
        path = status.path(delivery.page, delivery.row)
        with status.locked():
            change_page.advance_question_attempt(path, claimed, replace(
                claimed, source=replace(claimed.source, keeper=delivery_state.NoSavedListKeeper()),
                state=delivery_state.QuestionSendState.READY, owner=delivery_state.NoQuestionSendOwner()))
        _ = delivery.job.release()

        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.recover_review_messages(change_page.DeliveryStatus(status.root))
        send.assert_called_once_with(DWIGHT.id, claimed.message, claimed.message_id)
        self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENT)

    def test_item_action_notices_go_to_the_keeper_when_the_producer_differs(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the notice recipient")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        for action, until in (("park", "2026-12-03"), ("unpark", ""), ("remove", "")):
            with self.subTest(action=action):
                fields = self.fields(item, action, until=until)
                with patch.object(change_page, "send_to_staff") as send:
                    list_page.deliver(list_page.submit(root, urlencode(fields)))
                item = the_list.load(MORTY.id, item.id)
                notice = the_list.feedback_requests(item)[fields["request"]]
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0], MORTY.id)
                self.assertEqual(notice.recipient_id(MORTY.id), MORTY.id)
                self.assertEqual(notice.state, "sent")

    def test_mark_read_adds_words_to_the_producers_message(self) -> None:
        for marks in (frozenset({the_list.ItemMark.NEEDS_ME}), the_list.NO_ITEM_MARKS):
            with self.subTest(marks=marks):
                item = self.add("Read the figures", marks=marks)
                item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                recipient, message = self.page_action_messages(item, "read", words=" Use this.\nKeep both lines.  ")[0]
                self.assertEqual(recipient, DWIGHT.id)
                self.assertTrue(message.endswith("\n\nNate's words:\nUse this.\nKeep both lines."))
                if the_list.ItemMark.NEEDS_ME in marks:
                    self.assertIn("Write its next step:", message)
                else:
                    self.assertEqual(message.splitlines()[0], f"Studio: feedback for item {item.number}.")
                    self.assertEqual(self.page_action_messages(item, "read", words=" \n "), [])

    def test_parking_notices_use_the_producer_at_write(self) -> None:
        for action, writer in (("park", "park"), ("unpark", "unpark"), ("unschedule", "save_page_schedule")):
            with self.subTest(action=action):
                item = self.add("Check the producer at write")
                if action == "unpark":
                    item = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="nate")
                if action == "unschedule":
                    item = the_list.add(MORTY.id, "Clear the schedule", owner=OWNER.id, source="nate", changes={
                        "state": the_list.ItemState.SCHEDULED,
                        "schedule": the_list.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
                    })
                original = cast(Callable[..., object], getattr(the_list, writer))

                def change_producer(*args: object, **kwargs: object) -> object:
                    _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
                    return original(*args, **kwargs)

                with patch.object(the_list, writer, side_effect=change_producer):
                    sent = self.page_action_messages(item, action, words="Check the result.",
                                                     until="delivered" if action == "park" else "")
                self.assertEqual([recipient for recipient, _ in sent],
                                 [DWIGHT.id] if action == "unschedule" else [MORTY.id, DWIGHT.id])

    def test_replaying_top_priority_preserves_the_newer_item(self) -> None:
        root = self.root / "reviews"
        first = self.add("First priority")
        second = self.add("Second priority")
        fields = self.fields(first, "top", words="Check this item.")
        with patch.object(change_page, "send_to_staff", side_effect=OSError("offline")):
            first_send, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
            self.assertIsInstance(list_page.deliver_with_outcome(first_send), change_page.FailedDelivery)
        _ = the_list.make_top_priority(MORTY.id, second.id)
        replay, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        assert isinstance(replay, list_page.PriorityWordsDelivery)
        self.assertFalse(replay.send_pending)
        self.assertEqual(replay.outcome, "saved")
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(the_list, "make_top_priority", side_effect=AssertionError("Priority repeated"))):
            list_page.deliver(replay)
            send.assert_not_called()
            retry = list_page.action_words_request(root, {key: [value] for key, value in fields.items()})
            assert isinstance(retry, list_page.ListFeedbackDelivery)
            self.assertIsInstance(list_page.deliver_with_outcome(retry, retry_words=True), change_page.DeliveryConfirmed)
            list_page.deliver(retry)
        send.assert_called_once()
        producer = staff.snapshot().by_id(MORTY.id)
        assert producer is not None
        assert isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, second.number)

    def test_priority_words_recover_after_the_priority_write_and_preserve_the_newer_item(self) -> None:
        root = self.root / "reviews"
        first = self.add("First priority")
        second = self.add("Second priority")
        fields = self.fields(first, "top", words="Check this item.")
        original = cast(Callable[..., None], getattr(the_list, "_save"))

        def stop_notice(store: object, item: the_list.ListItem, **options: object) -> None:
            if any(feedback.action == "action-words" and feedback.can_deliver()
                   for feedback in the_list.feedback_requests(item).values()):
                raise OSError("The words write stopped.")
            original(store, item, **options)

        with patch.object(the_list, "_save", side_effect=stop_notice):
            with self.assertRaisesRegex(OSError, "The words write stopped"):
                _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        producer = staff.snapshot().by_id(MORTY.id)
        assert producer is not None
        assert isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, first.number)
        prepared = the_list.action_words_notice(the_list.load(MORTY.id, first.id), fields["request"])
        assert isinstance(prepared, the_list.PageFeedback)
        assert isinstance(prepared.priority, the_list.PriorityWordsRequest)
        self.assertIs(prepared.priority.save, the_list.PriorityWordsSave.PREPARED)
        _ = the_list.make_top_priority(MORTY.id, second.id)
        settle = staff.settle_priority_request
        with (patch.object(staff, "settle_priority_request", wraps=settle) as native,
              patch.object(change_page, "send_to_staff", return_value=None) as send):
            list_page.recover_pending(root)
            list_page.recover_pending(root)
        native.assert_called_once()
        self.assertIs(cast(object, native.call_args.args[1]), staff.RefuseUnappliedPriority.REQUEST)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], MORTY.id)
        self.assertTrue(send.call_args.kwargs["key"] == prepared.priority.delivery_key.value)
        self.assertTrue(fields["words"] in send.call_args.args[2])
        producer = staff.snapshot().by_id(MORTY.id)
        assert producer is not None
        assert isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, second.number)

    def test_priority_words_retry_cannot_apply_a_refused_priority_write(self) -> None:
        root = self.root / "reviews"
        first = self.add("First priority")
        second = self.add("Second priority")
        _ = the_list.make_top_priority(MORTY.id, second.id)
        fields = self.fields(first, "top", words="Check this item.")

        class StopBeforePriority(BaseException):
            pass

        with patch.object(staff, "settle_priority_request", side_effect=StopBeforePriority):
            with self.assertRaises(StopBeforePriority):
                _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        notice = the_list.action_words_notice(the_list.load(MORTY.id, first.id), fields["request"])
        assert isinstance(notice, the_list.PageFeedback)
        assert isinstance(notice.priority, the_list.PriorityWordsRequest)
        self.assertIs(notice.priority.save, the_list.PriorityWordsSave.PREPARED)
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.ListFeedbackDelivery(MORTY.id, first.id, notice.request))
            list_page.recover_pending(root)
            list_page.recover_pending(root)
            replay, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
            self.assertIs(replay, list_page.RefusedPriorityWords.NOT_SAVED)
            with self.assertRaisesRegex(the_list.ListError, "different words"):
                _ = list_page.save_action(root, urlencode({**fields, "words": ""}), top_priority=list_page.TopPriority.SHOWN)
            list_page.deliver(replay)
            send.assert_not_called()
        attempted_again = staff.settle_priority_request(notice.priority.delivery_key,
            staff.ApplyPriorityRequest(MORTY.id, staff.TopItem(first.number)))
        self.assertIs(attempted_again, staff.PriorityRequestOutcome.NOT_SAVED)
        retry = list_page.action_words_request(root, {key: [value] for key, value in fields.items()})
        self.assertIsInstance(retry, change_page.NoMessageDelivery)
        producer = staff.snapshot().by_id(MORTY.id)
        assert producer is not None
        assert isinstance(producer.top_item, staff.TopItem)
        self.assertEqual(producer.top_item.number, second.number)

    def test_priority_words_resolve_a_lost_remote_writer_response(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the remote priority result")
        fields = self.fields(item, "top", words="Keep these words.")
        remote_calls: list[str] = []

        def remote_settle(arguments: list[str], *, input_text: str) -> str:
            key = staff.PriorityRequestKey.read(input_text)
            with patch.object(staff, "is_owner", return_value=True):
                if len(arguments) > 1:
                    remote_calls.append("apply")
                    outcome = staff.settle_priority_request(key, staff.ApplyPriorityRequest(MORTY.id, staff.TopItem(item.number)))
                    self.assertIs(outcome, staff.PriorityRequestOutcome.SAVED)
                    raise staff.StaffUnreadable("The remote reply was lost.")
                remote_calls.append("resolve")
                return staff.settle_priority_request(key, staff.RefuseUnappliedPriority.REQUEST).value

        with (patch.object(staff, "is_owner", return_value=False),
              patch.object(staff, "_remote", side_effect=remote_settle)):
            saved, _ = list_page.save_action(root, urlencode(fields), top_priority=list_page.TopPriority.SHOWN)
        self.assertEqual(remote_calls, ["apply", "resolve"])
        assert isinstance(saved, list_page.PriorityWordsDelivery)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            list_page.deliver(saved)
            list_page.recover_pending(root)
        send.assert_called_once()
        feedback = the_list.action_words_notice(the_list.load(MORTY.id, item.id), fields["request"])
        assert isinstance(feedback, the_list.PageFeedback)
        assert isinstance(feedback.priority, the_list.PriorityWordsRequest)
        self.assertTrue(send.call_args.kwargs["key"] == feedback.priority.delivery_key.value)
        self.assertTrue(fields["words"] in send.call_args.args[2])

    def test_pending_park_notice_waits_for_confirmation_and_recovers(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check pending Park delivery")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        request = self.fields(item, "park", until="delivered", words="Keep the full result.")
        submission = list_page.submit(root, urlencode(request))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryUnconfirmed()) as pending:
            outcome = list_page.deliver_with_outcome(submission)
        self.assertIsInstance(outcome, change_page.DeliveryUnconfirmed)
        saved = the_list.load(MORTY.id, item.id)
        notices = the_list.feedback_requests(saved)
        self.assertEqual(notices[request["request"]].state, "sent")
        self.assertEqual(notices[request["request"] + "-words"].state, "pending")
        keeper_send, *words_sends = pending.call_args_list
        self.assertEqual(keeper_send.args[0], MORTY.id)
        self.assertTrue(all(attempt.args[0] == DWIGHT.id for attempt in words_sends))
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(the_list, "park", side_effect=AssertionError("Park repeated"))):
            list_page.recover_pending(root)
            list_page.recover_pending(root)
        send.assert_called_once()
        self.assertEqual(send.call_args, words_sends[-1])
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)[request["request"] + "-words"].state, "sent")

    def test_start_now_uses_only_the_current_press_words(self) -> None:
        item = the_list.add(MORTY.id, "Start the check", owner=OWNER.id, source="nate", changes={
            "producer": DWIGHT.id, "state": the_list.ItemState.SCHEDULED,
            "schedule": the_list.ScheduledRun(NOW + timedelta(days=1), "Keep the saved instruction."),
        })
        self.assertEqual(self.page_action_messages(item, "start-now", words="Old box words."), [])
        item = the_list.load(MORTY.id, item.id)
        self.assertEqual(self.page_action_messages(item, "start-now", words=" \n "), [])
        saved = the_list.load(MORTY.id, item.id).schedule
        self.assertEqual(saved, the_list.ScheduledRun(NOW, "Keep the saved instruction."))
        assert isinstance(saved, the_list.ScheduledRun)
        self.assertEqual(saved.start_feedback, "")

    def test_start_now_adds_words_to_the_saved_instruction_message(self) -> None:
        for words in (" \n ", "Keep both rows.\nCheck the total."):
            with self.subTest(words=words):
                item = the_list.add(MORTY.id, "Start the check", owner=OWNER.id, source="nate", changes={
                    "producer": DWIGHT.id, "state": the_list.ItemState.SCHEDULED,
                    "schedule": the_list.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
                })
                self.assertEqual(self.page_action_messages(item, "start-now", words=words, schedule_words="Draft."), [])
                scheduled = the_list.load(MORTY.id, item.id).schedule
                assert isinstance(scheduled, the_list.ScheduledRun)
                self.assertEqual(scheduled.words, "Check the result.")
                self.assertEqual(scheduled.start.astimezone(UTC), NOW)
                command = cast(Callable[[str, the_list.RunDelivery, the_list.RunNotice], list[str]],
                               getattr(the_list, "_scheduled_notice_command"))
                run = the_list.RunDelivery("0" * 32, scheduled, item.title, OWNER.id, DWIGHT.id, 0,
                                           the_list.AwaitingInstruction.OWNER, ())
                for notice, recipient in ((the_list.RunNotice.OWNER_START, OWNER.id),
                                          (the_list.RunNotice.PRODUCER_START, DWIGHT.id)):
                    argv = command(item.id, run, notice)
                    self.assertEqual(argv[argv.index("--to") + 1], f"staff:{recipient}")
                    message = argv[argv.index("--text") + 1]
                    self.assertIn("\nDo this: Check the result.\n", message)
                    self.assertNotIn("Draft.", message)
                    self.assertEqual(message.partition("\n\nNate's words:\n")[2], words.strip())

    def test_go_and_approved_add_words_to_the_targets_message(self) -> None:
        root = self.root / "reviews"
        for kind in (the_list.AskKind.GO, the_list.AskKind.APPROVAL):
            for words in (" \n ", "Check the figures."):
                with self.subTest(kind=kind, words=words):
                    item = self.add("Check the ask")
                    ask = the_list.add_ask(MORTY.id, item.id, kind=kind, target=OWNER.id, what="Run the check.",
                                           why="The check needs approval.", config=False, requester=MORTY.id, source="morty")
                    token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id,
                                                   go_ledger.token_prefix(ask.ask_id))
                    fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html",
                                  words=words)
                    go_id, _ = list_page.save_go(root, root, urlencode(fields), "192.0.2.2")
                    with patch.object(change_page, "send_to_staff") as send:
                        _ = list_page.deliver_go(root, go_id)
                    message, = [cast(str, call.args[2]) for call in send.call_args_list if call.args[0] == OWNER.id]
                    self.assertIn("What: Run the check.\n", message)
                    self.assertEqual(message.partition("\n\nNate's words:\n")[2], words.strip())

    def test_signed_actions_use_the_keeper_of_each_visible_item(self) -> None:
        root = self.root / "reviews"
        for keeper in (DWIGHT.id, OTHER.id, staff.StaffId("missing-keeper")):
            with self.subTest(keeper=keeper):
                # Only morty's folder allocates numbers, so move the new record into the legacy keeper's folder.
                # A legacy record names its keeper as the producer.
                item = the_list.add(MORTY.id, "Read the legacy List item", owner=keeper, source="nate", changes={})
                legacy = the_list.folder(keeper)
                legacy.mkdir(parents=True, exist_ok=True)
                created = the_list.folder(MORTY.id) / f"{item.id}.md"
                _ = (legacy / f"{item.id}.md").write_text(created.read_text().replace(MORTY.id, keeper))
                created.unlink()
                markup = self.render_card_fixture(root, include_counts=False).decode()
                self.assertIn(f'data-key="{keeper}/{item.id}"', markup)
                member = staff.local_snapshot().by_id(keeper)
                keeper_name = member.name if member is not None else keeper
                self.assertIn(f'Tell {keeper_name}</button>', markup)

                def submit(action: str, *, words: str = "", until: str = "") -> list_page.ListActionSubmission:
                    current = the_list.load(keeper, item.id)
                    request, token = list_page.signed_item_request(
                        list_page.ListRecord(keeper, current), list_page.form_secret(root))
                    return list_page.submit(root, urlencode(dict(
                        keeper=keeper, id=item.id, request=request, token=token, action=action, words=words,
                        until=until)))

                self.assertIsInstance(submit("read"), change_page.NoMessageDelivery)
                self.assertIs(the_list.load(keeper, item.id).unread_since, the_list.NoTimestamp.UNSET)
                told = submit("tell", words="Read this result.")
                assert isinstance(told, list_page.ListFeedbackDelivery)
                self.assertEqual(told.keeper, keeper)
                parked = submit("park", until="2026-12-03")
                assert isinstance(parked, list_page.ListFeedbackDelivery)
                self.assertEqual(parked.keeper, keeper)
                unparked = submit("unpark")
                assert isinstance(unparked, list_page.ListUnparkSubmission)
                self.assertIs(unparked.outcome, list_page.UnparkOutcome.CLEARED)
                asked = submit("question", words="Which check passed?")
                assert isinstance(asked, list_page.ListQuestionDelivery)
                self.assertEqual(asked.delivery.recipients, (keeper,))
                self.assertEqual(the_list.load(keeper, item.id).questions[0].words, "Which check passed?")
                if member is not None and member.kind == "producer":
                    with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                        list_page.deliver(asked)
                    attempt = change_page.read_question_attempt(asked.status.path(asked.delivery.page, asked.delivery.row))
                    send.assert_called_once_with(keeper, attempt.message, attempt.message_id)
                    command = attempt.message.split("Answer with this command: ", 1)[1].splitlines()[0]
                    arguments = ["The smoke test passed." if word == "<answer>" else word
                                 for word in shlex.split(command)[2:]]
                    with (patch.object(staff, "caller_identity", return_value=member.current_session),
                          redirect_stdout(io.StringIO())):
                        self.assertEqual(the_list.main(arguments), 0)
                    answered = the_list.load(keeper, item.id)
                    answer = answered.questions[0].answer
                    assert isinstance(answer, question_record.Answer)
                    self.assertEqual(answer.text, "The smoke test passed.")
                    self.assertEqual(answered.log[-1].source, member.name)
                    self.assertEqual(answered.unread_since, NOW)
                removed = submit("remove")
                assert isinstance(removed, list_page.ListFeedbackDelivery)
                self.assertEqual(removed.keeper, keeper)
                self.assertIs(the_list.load(keeper, item.id).state, the_list.ItemState.CLOSED)

    def test_tell_accepts_a_stored_producer_id_with_a_period(self) -> None:
        root = self.root / "reviews"
        producer = staff.StaffId("producer." + "a" * 32)
        item = self.add("The assigned item")
        _ = self.assign_legacy_producer(item, producer)
        stored = the_list.load(MORTY.id, item.id)
        self.assertEqual(stored.producer, producer)
        fields = self.fields(stored, "tell", words="Keep these words.")
        for suffix in ("", "." + "b" * 32):
            with self.subTest(suffix=suffix):
                request = fields["request"] + suffix
                delivery = list_page.submit(root, urlencode({**fields, "request": request}))
                self.assertEqual(delivery, list_page.ListFeedbackDelivery(MORTY.id, item.id, request))
                saved = the_list.feedback_requests(the_list.load(MORTY.id, item.id))[request]
                self.assertEqual(saved.recipient, producer)

    def test_tell_uses_one_request_for_equivalent_recipient_encodings(self) -> None:
        root = self.root / "reviews"
        producer = staff.StaffId("old.producer")
        item = self.add("The assigned item")
        item = self.assign_legacy_producer(item, producer)
        fields = self.fields(item, "tell", words="Keep these words.")
        request = fields["request"] + "." + "b" * 32
        alternate = request.replace("%2E", "%2e")
        self.assertNotEqual(alternate, request)
        first = list_page.submit(root, urlencode({**fields, "request": alternate}))
        second = list_page.submit(root, urlencode({**fields, "request": request}))
        self.assertEqual(first, list_page.ListFeedbackDelivery(MORTY.id, item.id, request))
        self.assertEqual(first, second)
        feedback = the_list.feedback_requests(the_list.load(MORTY.id, item.id))
        self.assertEqual(list(feedback), [request])
        self.assertEqual(feedback[request].recipient, producer)

    def test_tell_uses_the_signed_recipients_current_session_after_reassignment(self) -> None:
        root = self.root / "reviews"
        item = self.add("The assigned item")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        body = self.render_card_fixture(root, include_counts=False).decode()
        self.assertIn('>Tell dwight</button>', body)
        self.assertIn('placeholder="Your words for dwight about this item"', body)
        fields = self.fields(item, "tell", words="Keep these words.")
        _ = the_list.update(MORTY.id, item.id, {"producer": MORTY.id}, source="morty")
        changed_request = fields["request"].replace(DWIGHT.id, MORTY.id)
        with self.assertRaisesRegex(ValueError, "the List token does not match this page"):
            _ = list_page.submit(root, urlencode({**fields, "request": changed_request}))
        delivery = list_page.submit(root, urlencode(fields))
        moved = replace(DWIGHT, current_session=staff.StaffId("083debfa-b0a3-460e-807a-92b45a8692eb"))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, moved, OWNER, OTHER)]}))
        with patch.object(change_page, "send_message") as send:
            list_page.deliver(delivery)
            send.assert_called_once()
            self.assertEqual(send.call_args.args,
                             (f"session:{moved.current_session}", change_page.SENDER,
                              f"Studio: nate's words for item {item.number}\nKeep these words."))
            self.assertEqual(send.call_args.kwargs["recipient_key"], DWIGHT.id)
        saved = the_list.feedback_requests(the_list.load(MORTY.id, item.id))[fields["request"]]
        self.assertEqual((saved.state, saved.words, saved.recipient), ("sent", "Keep these words.", DWIGHT.id))
        body = without_role_colors(self.render_card_fixture(root, include_counts=False).decode())
        self.assertIn('>Tell morty</button>', body)
        self.assertIn('Feedback sent to dwight', body)
        update = body.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
        self.assertNotIn('data-feedback-notice', update)

    def test_tell_log_keeps_the_recipient_after_reassignment(self) -> None:
        root = self.root / "reviews"
        item = self.add("The assigned item")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        fields = self.fields(item, "tell", words="Keep these words.")
        with patch.object(change_page, "send_to_staff"):
            list_page.deliver(list_page.submit(root, urlencode(fields)))
        _ = the_list.update(MORTY.id, item.id, {"producer": MORTY.id}, source="morty")
        body = without_role_colors(self.render_card_fixture(root, include_counts=False).decode())
        self.assertIn('>Tell morty</button>', body)
        self.assertIn('Feedback sent to dwight', body)
        self.assertNotIn('Feedback sent to morty', body)

    def test_restart_recovers_legacy_tell_to_the_keeper(self) -> None:
        root = self.root / "reviews"
        item = self.add("The assigned item")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        request = uuid4().hex
        _ = the_list.save_feedback(MORTY.id, item.id, the_list.PageFeedback(request, "Recover these words."))
        with patch.object(change_page, "send_to_staff") as send:
            list_page.recover_pending(root)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], MORTY.id)
            self.assertEqual(send.call_args.args[2], f"List page: nate's words for item {item.number}\nRecover these words.")
        feedback = the_list.feedback_requests(the_list.load(MORTY.id, item.id))[request]
        self.assertEqual((feedback.state, feedback.recipient_id(MORTY.id)), ("sent", MORTY.id))
        body = without_role_colors(self.render_card_fixture(root, include_counts=False).decode())
        self.assertIn('Feedback sent to morty', body)

    def test_tell_keeps_words_and_alerts_the_showrunner_if_the_producer_is_missing(self) -> None:
        root = self.root / "reviews"
        item = self.add("The assigned item")
        item = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, OWNER, OTHER)]}))
        fields = self.fields(item, "tell", words="Keep these words.")
        delivery = list_page.submit(root, urlencode(fields))
        with patch.object(change_page, "send_message") as send, redirect_stderr(io.StringIO()):
            list_page.deliver(delivery)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], f"session:{OWNER.current_session}")
            alert = cast(str, send.call_args.args[2])
            self.assertIn("List feedback needs attention", alert)
            self.assertIn("Keep these words.", alert)
        saved = the_list.feedback_requests(the_list.load(MORTY.id, item.id))[fields["request"]]
        self.assertEqual((saved.state, saved.words, saved.alerted_to), ("alerted", "Keep these words.", OWNER.name))

    def test_tell_marks_an_unread_update_read_once_and_saves_feedback(self) -> None:
        item = self.add("Read the update before sending feedback")
        fields = self.fields(item, "tell", words="Keep this result.")
        for _ in range(2):
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertIs(saved.unread_since, the_list.NoTimestamp.UNSET)
        self.assertEqual([(entry.what, entry.source) for entry in saved.log if isinstance(entry.what, the_list.MarkedRead)],
                         [(the_list.MarkedRead(), the_list.PAGE_SOURCE)])
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].words, "Keep this result.")

        root = self.root / "reviews"
        working, delivered = the_list.ItemState.WORKING, the_list.ItemState.DELIVERED
        needs_me, blocked = the_list.ItemMark.NEEDS_ME, the_list.ItemMark.BLOCKED
        for keeper, before, marks, after, retained in (
            (MORTY.id, working, frozenset({needs_me}), working, the_list.NO_ITEM_MARKS),
            (DWIGHT.id, delivered, the_list.NO_ITEM_MARKS, working, the_list.NO_ITEM_MARKS),
            (MORTY.id, working, frozenset({blocked}), working, frozenset({blocked})),
        ):
            with self.subTest(keeper=keeper, state=before, marks=marks):
                item = self.add("Check the Tell state", before, marks=marks)
                if keeper != MORTY.id:
                    legacy = the_list.folder(keeper)
                    legacy.mkdir(parents=True)
                    _ = (the_list.folder(MORTY.id) / f"{item.id}.md").rename(legacy / f"{item.id}.md")
                request, token = list_page.signed_item_request(
                    list_page.ListRecord(keeper, item), list_page.form_secret(root))
                body = urlencode(dict(keeper=keeper, id=item.id, request=request, token=token,
                                      action="tell", words="Keep this state change.", until=""))
                delivery, state = list_page.save_action(root, body, include_detail=True)
                assert state is not None
                saved = the_list.load(keeper, item.id)
                self.assertEqual((saved.state, saved.marks), (after, retained))
                self.assertEqual((state["item_state"], state["unread"]), (after.value, "false"))
                self.assertEqual(saved.questions, ())
                self.assertEqual(delivery, list_page.ListFeedbackDelivery(keeper, item.id, request))
                self.assertEqual(the_list.feedback_requests(saved)[request].words, "Keep this state change.")
                _ = list_page.submit(root, body)
                self.assertEqual(the_list.load(keeper, item.id), saved)

    def test_tell_on_a_read_item_adds_no_read_log_entry(self) -> None:
        item = self.add("An update already read")
        item = the_list.mark_read(MORTY.id, item.id, source="nate")
        before = tuple(entry for entry in item.log if isinstance(entry.what, the_list.MarkedRead))
        fields = self.fields(item, "tell", words="Keep this result.")
        _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(tuple(entry for entry in saved.log if isinstance(entry.what, the_list.MarkedRead)), before)
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].words, "Keep this result.")

    def test_refused_tell_keeps_the_unread_update_and_log(self) -> None:
        item = self.add("Keep the unread update after a refusal")
        for words in ("", " \t\n "):
            with self.subTest(words=words), self.assertRaises(question_record.AnswerRefused):
                _ = list_page.submit(self.root / "reviews", urlencode(self.fields(item, "tell", words=words)))
            self.assertEqual(the_list.load(MORTY.id, item.id), item)

    def test_tell_storage_failure_keeps_the_unread_update_and_log(self) -> None:
        item = self.add("Keep the update when feedback storage fails")
        fields = self.fields(item, "tell", words="Keep this result.")
        with patch.object(the_list, "save_feedback", side_effect=OSError("Fixture storage failure")):
            with self.assertRaises(OSError):
                _ = list_page.submit(self.root / "reviews", urlencode(fields))
        self.assertEqual(the_list.load(MORTY.id, item.id), item)

    def test_tell_read_failure_keeps_feedback_and_reports_the_unread_update(self) -> None:
        item = self.add("Keep feedback when the read write fails")
        root = self.root / "reviews"
        fields = self.fields(item, "tell", words="Keep this result.")
        with patch.object(the_list, "mark_read_after_action", side_effect=OSError("Fixture read failure")):
            delivery = list_page.submit(root, urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, item.unread_since)
        self.assertFalse(any(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log))
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].words, "Keep this result.")
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["unread"], "true")
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(delivery)
        send.assert_called_once()

    def test_repeated_tell_keeps_a_newer_update_unread(self) -> None:
        item = self.add("Read only the original update")
        fields = self.fields(item, "tell", words="Keep this result.")
        root = self.root / "reviews"
        _ = list_page.submit(root, urlencode(fields))
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
        _ = list_page.submit(root, urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved, newer)
        self.assertEqual(len(the_list.feedback_requests(saved)), 1)
        self.assertEqual(sum(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log), 1)

    def test_legacy_tell_without_a_shown_update_reads_nothing(self) -> None:
        root = self.root / "reviews"
        for case in ("saved", "newer", "first_send"):
            with self.subTest(case=case):
                item = self.add("Keep the legacy read target")
                request = uuid4().hex
                words = "Keep this result."
                token = list_page.request_token(root, MORTY.id, item.id, request)
                body = urlencode(self.fields(item, "tell", request=request, token=token, words=words))
                if case != "first_send":
                    feedback = the_list.PageFeedback(request, words, read_update=the_list.unread_update(item))
                    _ = the_list.save_feedback(MORTY.id, item.id, feedback)
                if case == "newer":
                    item = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
                _ = list_page.submit(root, body)
                saved = the_list.load(MORTY.id, item.id)
                self.assertEqual(saved.unread_since, item.unread_since)
                self.assertEqual(len(the_list.feedback_requests(saved)), 1)
                self.assertEqual(sum(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log), 0)

    def test_conflicting_tell_keeps_a_newer_update_unread(self) -> None:
        item = self.add("Refuse new words under the saved request")
        fields = self.fields(item, "tell", words="Keep this result.")
        root = self.root / "reviews"
        _ = list_page.submit(root, urlencode(fields))
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
        with self.assertRaises(the_list.ListError):
            _ = list_page.submit(root, urlencode({**fields, "words": "Different words."}))
        self.assertEqual(the_list.load(MORTY.id, item.id), newer)

    def test_tell_keeps_an_update_that_arrives_after_feedback_storage_unread(self) -> None:
        item = self.add("Keep the update that arrives during Tell")
        fields = self.fields(item, "tell", words="Keep this result.")
        save_feedback = the_list.save_feedback

        def save(keeper: staff.StaffId, identity: str, feedback: the_list.PageFeedback) -> the_list.PageFeedback:
            saved = save_feedback(keeper, identity, feedback)
            _ = the_list.update(keeper, identity, {"latest_status": "A newer result arrived."}, source="morty")
            return saved

        with patch.object(the_list, "save_feedback", side_effect=save):
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, item.unread_since)
        self.assertEqual(saved.latest_status, "A newer result arrived.")
        self.assertFalse(any(isinstance(entry.what, the_list.MarkedRead) for entry in saved.log))
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].words, "Keep this result.")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_read_and_tell_clear_the_unread_controls_without_a_refresh(self) -> None:
        item = self.add("Check the update")
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        setup = '''<script>
window.fetch=async(_path,options={})=>{
 if(options.method!=='POST') throw new Error('Fixture refresh refused');
 return {headers:new Headers(),ok:true,json:async()=>({unread:'UNREAD'})};
};
</script>'''
        probe = '''<script>
(async()=>{
 const row=document.querySelector('[data-list-item]');
 row.querySelector('.list-toggle').click();
 const form=recordDetails(row).querySelector('[data-feedback-form]');
 const before=row.dataset.unread==='true' && row.dataset.unread==='true' && form.querySelector('[value="read"]') && !row.hidden;
 form.elements.words.value='Keep this result.';form.elements.words.dispatchEvent(new Event('input'));
 form.requestSubmit(form.querySelector('[value="ACTION"]'));
 await new Promise(resolve=>setTimeout(resolve,0));
 const cleared=row.dataset.unread==='false' && row.dataset.unread!=='true' && !form.querySelector('[value="read"]') && !row.hidden;
 const retained=row.dataset.unread==='true' && row.dataset.unread==='true' && form.querySelector('[value="read"]') && !row.hidden;
 const after=EXPECTED_UNREAD ? retained : cleared;
 const notice=form.querySelector('[data-send-status]').textContent;
 const result=document.createElement('p');result.id='probe-result';
 result.textContent=before && after && notice==='NOTICE' ? 'PASS' : 'FAIL';document.body.append(result);
})();
</script>'''
        for action, unread, notice in (("read", "false", ""), ("read", "true", ""),
                                      ("tell", "false", ""),
                                      ("tell", "true", "")):
            with self.subTest(action=action, unread=unread):
                page = self.root / f"{action}-{unread}.html"
                _ = page.write_text(markup.replace('<head>', '<head>' + setup.replace('UNREAD', unread), 1).replace('</body>',
                    probe.replace('ACTION', action).replace('EXPECTED_UNREAD', unread).replace('NOTICE', notice) + '</body>'))
                result = self.chrome().dom(page, "probe-result", reduced_motion=False, window_size=None)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue('<p id="probe-result">PASS</p>' in result.stdout,
                                f"The {action} action must show the saved unread state and apply the Unread filter.")

        with self.subTest(action="tell", view="needs-me"):
            item = self.add("Check the waiting result", marks=frozenset({the_list.ItemMark.NEEDS_ME}))
            browser = self.chrome()
            root = self.root / "reviews"
            with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
                  patch.object(change_page, "send_to_staff", return_value=None),
                  serve.ReviewLinksServer(("127.0.0.1", 0), root) as server):
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    browser.navigate(f"http://127.0.0.1:{server.server_port}{studio_page.PAGE_PATH}#show=needs-me")
                    result = browser.command("Runtime.evaluate", {
                        "expression": r"""(async () => {
 const row=document.querySelector('[data-number="ITEM_NUMBER"]');
 const chip=document.getElementById('filter-show-needs-me');
 const before=[row.hidden,Number(chip.dataset.filterCount)];
 row.querySelector('.list-toggle').click();
 const form=await STUDIO_FORM(row);
 const words=form.elements.words;
 words.value='Use the waiting result.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 const finished=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(form.dataset.sending) return;
   observer.disconnect();
   resolve();
  });
  observer.observe(form,{attributes:true,attributeFilter:['data-sending']});
 });
 form.querySelector('[value="tell"]').click();
 if(!form.dataset.sending) throw new Error('Tell did not submit.');
 await finished;
 return {before,after:[row.hidden,Number(chip.dataset.filterCount),row.dataset.state],
  sameRow:row===document.querySelector('[data-number="ITEM_NUMBER"]')};
})()""".replace("STUDIO_FORM", AWAIT_STUDIO_FORM).replace("ITEM_NUMBER", str(item.number)),
                        "awaitPromise": True, "returnByValue": True}, browser.session)
                    self.assertNotIn("exceptionDetails", result)
                    value = cast(dict[str, object], result["result"])
                    self.assertEqual(value.get("value"), {
                        "before": [False, 1], "after": [True, 0, "Working"], "sameRow": True})
                    self.assertIs(the_list.load(MORTY.id, item.id).state, the_list.ItemState.WORKING)
                finally:
                    server.shutdown()
                    thread.join()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_tell_uses_the_producer_in_the_saved_form(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the reassigned item")
        markup = self.render_card_fixture(root, include_counts=False).decode()
        read = self.fields(item, "read")
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        _ = list_page.submit(root, urlencode(read))
        saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        steps = r'''
 const saved=SAVED_STATE;
 const template=document.createElement('template');
 template.innerHTML=saved.detail_html;
 const signed=template.content.querySelector('[data-feedback-form]').elements;
 const listFetch=window.fetch,holds=[];
 window.fetch=(path,options={})=>{
  if(options.method==='POST') holds.push(new Headers(options.headers).get('X-Undo-Hold'));
  return listFetch(path,options);
 };
 check(form.querySelector('[value="tell"]').textContent==='Tell morty',
  'The original form names morty.');
 submit('read');finishPost(saved);await flush();
 const current=recordDetails(row).querySelector('[data-feedback-form]');
 check(current!==form,'Mark read installs the saved form.');
 check(current.querySelector('[value="tell"]').textContent==='Tell dwight',
  'The Tell button names dwight.');
 const words=current.elements.words,label='Your words for dwight about this item';
 check(words.placeholder===label && words.getAttribute('aria-label')===label,
  'The text box names dwight.');
 words.value='Check this result.';words.dispatchEvent(new Event('input'));
 const tell=submit('tell',current);
 check(holds.length===2 && holds[0]===null && holds[1]==='1',
  'With Undo off, Mark read sends directly and Tell requests a hold.');
 check(tell.id===signed.request.value && tell.id.endsWith('~'+RECIPIENT_ID) && tell.token===signed.token.value,
  'Tell uses the request and token for dwight.');
 finishPost({unread:'false'});await flush();
 check(current.querySelector('[data-send-status]').textContent==='',
  'Tell shows no second message beside the fading Undo message.');
'''
        steps = steps.replace("SAVED_STATE", json.dumps(saved)).replace("RECIPIENT_ID", json.dumps(DWIGHT.id))
        self.browser_action_sequence(steps, add_item=False, markup=markup, reduced_motion=True)

        refreshed = self.render_card_fixture(root, include_counts=False).decode()
        retry = r'''
 const words=form.elements.words,tell=form.querySelector('[value="tell"]'),label=tell.textContent;
 words.value='Retry the same words.';words.dispatchEvent(new Event('input'));
 const first=submit('tell');losePost();await flush();
 refreshMarkup=REFRESHED;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const item=document.querySelector('[data-number="1"]');
 const current=recordDetails(item).querySelector('[data-feedback-form]');
 check(current!==form && current.querySelector('[value="tell"]').textContent===label,
       'The refreshed form keeps the server label for the signed Tell retry.');
 const second=submit('tell',current);
 check(second.id===first.id && second.token===first.token,'Tell keeps its original signed route.');
 finishPost({unread:'false'});await flush();
'''
        refresh_markup = json.dumps(refreshed).replace('</', '<\\/')
        self.browser_action_sequence(retry.replace('REFRESHED', refresh_markup), add_item=False,
                                     markup=markup, reduced_motion=True)

    def test_feedback_recovers_after_restart_and_alerts_after_failed_tries(self) -> None:
        root = self.root / "reviews"
        item = self.add("Recover the message")
        _ = list_page.submit(root, urlencode(self.fields(item, "tell", words="Ask sdlc for an ETA.")))
        saved = the_list.load(MORTY.id, item.id)
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(change_review, "lists_directory", return_value=self.root / "lists")):
            list_page.recover_pending(self.root / "reviews")
            send.assert_called_once()
            self.assertIn("Ask sdlc for an ETA.", cast(str, send.call_args.args[2]))
            list_page.recover_pending(self.root / "reviews")
            send.assert_called_once()
        self.assertEqual(the_list.feedback_requests(the_list.load(MORTY.id, item.id)),
                         {key: replace(value, state="sent") for key, value in the_list.feedback_requests(saved).items()})
        delivery = list_page.submit(root, urlencode(self.fields(item, "remove")))
        def fail_message(recipient: staff.StaffId, _sender: str, _message: str, *, key: str, **_options: str) -> None:
            self.assertTrue(key.startswith("review:"))
            if recipient == MORTY.id:
                raise RuntimeError("fixture offline")
        with (patch.object(change_page, "send_to_staff", side_effect=fail_message) as send,
              patch.object(time, "sleep"), redirect_stderr(io.StringIO())):
            list_page.deliver(delivery)
            tries = conf.read("review_links").whole("delivery_tries")
            self.assertEqual(send.call_count, tries + 1)
            self.assertIn("List feedback needs attention", cast(str, send.call_args.args[2]))
            self.assertIn("nate closed item 1", cast(str, send.call_args.args[2]))
            self.assertEqual(send.call_args.args[0], OWNER.id)
            list_page.recover_pending(self.root / "reviews")
            list_page.deliver(delivery)
            self.assertEqual(send.call_count, tries + 1)
            alerted = the_list.load(MORTY.id, item.id)
            latest = tuple(the_list.feedback_requests(alerted).values())[-1]
            self.assertEqual((latest.state, latest.alerted_to), ("alerted", "sdlc"))
            self.assertNotIn("not sent to morty; sdlc told", without_role_colors(self.render_card_fixture(root).decode()))
            self.assertEqual(the_list.mark_read(MORTY.id, item.id, source="morty"), alerted)
            self.assertNotIn("not sent to morty; sdlc told", without_role_colors(self.render_card_fixture(root).decode()))
        self.assertEqual(the_list.load(MORTY.id, item.id).state, the_list.ItemState.CLOSED)

    def test_failed_alert_keeps_feedback_pending_for_post_and_startup_retries(self) -> None:
        root = self.root / "reviews"
        item = self.add("Retry when the alert fails")
        fields = self.fields(item, "tell", words="Keep trying until someone receives this.")
        delivery = list_page.submit(root, urlencode(fields))
        pending = the_list.load(MORTY.id, item.id)
        with (patch.object(change_page, "send_to_staff", side_effect=RuntimeError("all sends fail")) as send,
              patch.object(time, "sleep"), redirect_stderr(io.StringIO())):
            list_page.deliver(delivery)
            tries = conf.read("review_links").whole("delivery_tries")
            self.assertEqual(send.call_count, tries + 1)
            self.assertEqual(the_list.feedback_requests(the_list.load(MORTY.id, item.id))[fields["request"]].state, "pending")
            self.assertNotIn("not sent to morty; sdlc told", without_role_colors(self.render_card_fixture(root).decode()))
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            self.assertEqual(send.call_count, 2 * (tries + 1))
            list_page.recover_pending(self.root / "reviews")
            self.assertEqual(send.call_count, 3 * (tries + 1))
            self.assertEqual(the_list.load(MORTY.id, item.id), pending)
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
            list_page.recover_pending(self.root / "reviews")
            send.assert_called_once()
        saved = the_list.load(MORTY.id, item.id)
        self.assertEqual(the_list.feedback_requests(saved)[fields["request"]].state, "sent")

    def test_feedback_save_failures_leave_recoverable_requests_only(self) -> None:
        root = self.root / "reviews"
        item = self.add("Save before sending")
        for published in (False, True):
            with self.subTest(published=published):
                fields = self.fields(item, "tell", words="Keep these words.")
                original = the_list.save_feedback
                def failed_save(keeper: staff.StaffId, identity: str, feedback: the_list.PageFeedback) -> the_list.PageFeedback:
                    if published:
                        _ = original(keeper, identity, feedback)
                    raise OSError("fixture save failed")
                with patch.object(the_list, "save_feedback", side_effect=failed_save):
                    with self.assertRaisesRegex(OSError, "fixture save failed"):
                        _ = list_page.submit(root, urlencode(fields))
                saved = the_list.load(MORTY.id, item.id)
                self.assertEqual(isinstance(the_list.feedback_notice_time(saved), datetime), published)
                self.assertEqual(fields["request"] in the_list.feedback_requests(saved), published)
                with patch.object(change_page, "send_to_staff") as send:
                    if published:
                        list_page.deliver(list_page.submit(root, urlencode(fields)))
                        send.assert_called_once()
                    list_page.recover_pending(self.root / "reviews")
                    list_page.recover_pending(self.root / "reviews")
                    self.assertEqual(send.call_count, int(published))
                    if published:
                        list_page.deliver(list_page.submit(root, urlencode(fields)))
                        self.assertEqual(send.call_count, 1)
                if published:
                    item = the_list.update(MORTY.id, item.id, {"latest_status": "Recorded"}, source="morty")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_shared_page_status_uses_the_real_list_loader(self) -> None:
        _ = self.add("Check the List loader")
        assert_status_states(self, self.render_card_fixture(self.root / "reviews", include_counts=False).decode(), 15)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_staff_chip_rows_and_owner_names(self) -> None:
        _ = self.add("Item for cargo liner", owner=staff.StaffId("cargo-liner-style-modules"), number=1)
        _ = self.add("Item for a long owner",
                     owner=staff.StaffId("cargo-liner-style-modules-review-links-and-delivery"), number=2)
        _ = self.add("Item for an owner without hyphens", owner=staff.StaffId("longownername" * 6), number=3)
        for number in range(4, 13):
            _ = self.add(f"Item {number}", owner=staff.StaffId(f"delivery-team-{number:02d}"), number=number)
        all_staff = staff.StaffId("all")
        item = self.add("Item for all", owner=all_staff, number=13)
        _ = self.assign_legacy_producer(item, all_staff)
        _ = self.add("Item for builds", owner=OTHER.id, number=14)
        _ = self.add("Item for builds support", owner=staff.StaffId("builds-support"), number=15)
        spacetime = staff.StaffId("10e35465-1777-435a-8bbf-5709e6ab0491")
        _ = self.add("Item for spacetime", owner=spacetime, number=16)
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            member.to_json() for member in (MORTY, DWIGHT, OWNER, replace(OTHER, name="builds-unit"),
                replace(OTHER, id=spacetime, name="spacetimebuilds", current_session=spacetime))]}))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = """<script>
(async()=>{
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
try{
const rows=['owner','producer','show'].map(name=>document.querySelector('[data-filter-row="'+name+'"]'));
const left=row=>row.querySelector('button').getBoundingClientRect().left;
const ownerChips=[...rows[0].querySelectorAll('button')];
check(!rows[0].getClientRects().length,'The filter choice data does not show a second Owner row.');
const filterLine=document.querySelector('.list-filter-line');
const lines=[filterLine,rows[1],rows[2]];
const rowLeft=row=>row.getBoundingClientRect().left;
const ownerPill=filterLine.querySelector('[data-picker="owner"]').getBoundingClientRect().left;
check(lines.every(row=>Math.abs(rowLeft(row)-rowLeft(filterLine))<1) && Math.abs(left(rows[2])-ownerPill)<1
 && Math.abs(left(rows[1])-rowLeft(rows[1]))<1,'The filter rows align and the picture tabs start at the row edge.');
const ownerName=number=>document.querySelector('[data-number="'+number+'"] .list-owner-name');
check(ownerName(16).textContent==='spacetimebuilds','The owner name without hyphens shows in full.');
const parts=name=>[...name.querySelectorAll(':scope > span')];
check(ownerName(1).textContent==='cargo-liner-style-modules','The full cargo-liner-style-modules name shows.');
check(parts(ownerName(2)).slice(0,-1).every(part=>part.textContent.endsWith('-')),
 'The long owner name breaks into parts at hyphens.');
if(innerWidth>960){
 const cells=[...document.querySelectorAll('[data-number="1"] td[data-label]')];
 const width=label=>cells.find(cell=>cell.dataset.label===label).getBoundingClientRect().width;
 // Studio redesign: the Item column is the widest, also with a long owner name.
 check(cells.every(cell=>cell.dataset.label==='Item' || cell.getBoundingClientRect().width<width('Item')) &&
  width('Next step')>width('State'),'The Item column is the widest, and Next step is wider than State. '
  +JSON.stringify(cells.map(cell=>[cell.dataset.label,Math.round(cell.getBoundingClientRect().width)])));
}
const producerBounds=()=>rows[1].getBoundingClientRect();
const wordsBounds=()=>document.getElementById('list-search').getBoundingClientRect();
const producerBox=producerBounds(),words=wordsBounds();
check(innerWidth===VIEWPORT_WIDTH,'The page uses the requested viewport width.');
check(words.bottom<=filterLine.getBoundingClientRect().top,'Search is above the Filter line.');
if(innerWidth>640){
 const side=document.querySelector('.studio-side').getBoundingClientRect();
 const count=document.querySelector('[data-list-count]').getBoundingClientRect();
 check(words.left>=producerBox.right && count.top>=words.bottom &&
  Math.abs(side.top+side.bottom-producerBox.top-producerBox.bottom)<=2,
  'Search and the count under it are centered at the right of the picture tabs.');
}else{
 check(words.top>=producerBox.bottom && Math.abs(words.left-producerBox.left)<=1,
  'Search takes the full width below the picture tabs on a phone.');
}
const allChips=rows.slice(0,2).map(row=>row.querySelector('[data-filter-value="all"]'));
const staffChips=rows.slice(0,2).map(row=>row.querySelector('[data-filter-value="staff:all"]'));
const chipText=chip=>chip?.querySelector('.studio-name') ? chip.querySelector('.studio-name').textContent+' '+chip.querySelector('b').textContent : chip?.textContent;
check(allChips.every(chip=>chipText(chip)==='All 16') && staffChips.every(chip=>chipText(chip)==='all 1'),
 'Each staff row has distinct All and all chips with separate counts.');
check(ownerChips[2].textContent==='builds 1' && ownerChips[3].textContent==='builds-support 1',
 'The owner chips omit the suffix and sort by the displayed name.');
const ownerFilter=document.querySelector('#list-owner-type'),ownerMenu=ownerFilter.nextElementSibling;
ownerFilter.focus();
check(ownerMenu.matches(':popover-open') && ownerMenu.scrollHeight>ownerMenu.clientHeight,
 'The Owner menu scrolls when it has more rows than fit.');
ownerFilter.blur();
const matchesAllStaff=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number).join()==='13';
staffChips.forEach(chip=>chip.click());
const band=document.querySelector('[data-top-band="none"]').getBoundingClientRect();
const search=wordsBounds();
check(band.height>0 && band.top>=search.bottom && band.top>=rows[2].getBoundingClientRect().bottom,
 'The Top priority band sits below Search and Show.');
check(Math.abs(search.right-band.right)<=1,'The words box and the Top priority band align at the right edge.');
const selectedPlace=new URLSearchParams(location.hash.slice(1));
check(matchesAllStaff() && selectedPlace.get('owner')==='all' && selectedPlace.get('producer')==='all',
 'Selecting the staff ID all filters the items and stores the raw IDs.');
allChips.forEach(chip=>chip.click());
const restored=new Promise(done=>addEventListener('hashchange',done,{once:true}));
location.hash='show=all&owner=all&producer=all';
await restored;
check(matchesAllStaff() && staffChips.every(chip=>chip.getAttribute('aria-pressed')==='true'),
 'An existing address with the staff ID all selects both staff chips.');
if(innerWidth===1440){
 const tabs=rows[1].querySelector('div');
 tabs.append(...Array.from({length:16},()=>document.createElement('button')));
 dispatchEvent(new Event('resize'));
 const bounds=producerBounds();
 check([...tabs.children].every(tab=>{
  const box=tab.getBoundingClientRect();
  return box.width===88 && box.left>=bounds.left && box.right<=bounds.right+1;
 }), 'Each tab keeps its full width when many tabs wrap.');
 check(wordsBounds().top>=bounds.bottom && document.documentElement.scrollWidth<=innerWidth,
  'Many tabs keep Search below the picture tabs without horizontal scrolling.');
}
}catch(error){failures.push(String(error));}
const result=document.createElement('p');result.id='probe-results';
result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>"""
        for width in (1700, 1440, 1280, 1024, 390):
            with self.subTest(width=width):
                self.browser_actions(markup, "", probe.replace("VIEWPORT_WIDTH", str(width)), window_size=(width, 900))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_staff_chips_strip_repeated_suffixes_and_keep_empty_name_ids(self) -> None:
        for number, identity in enumerate((OTHER.id, staff.StaffId("-unit")), start=1):
            item = self.add(f"Item {number}", owner=identity, number=number)
            _ = self.assign_legacy_producer(item, identity)
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            member.to_json() for member in (MORTY, OWNER, replace(OTHER, name="builds-unit-unit"))]}))
        markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        probe = """<script>
const failures=[];
for(const [number,label] of [['1','builds'],['2','-unit']]){
 const row=document.querySelector('[data-number="'+number+'"]'),id=row.dataset.owner;
 for(const name of ['owner','producer']){
  const chip=document.querySelector('[data-filter-row="'+name+'"] [data-filter-value="staff:'+id+'"]');
  const tab=chip.querySelector('.studio-name');
  const text=tab ? tab.textContent+' '+chip.querySelector('b').textContent : chip.textContent;
  if(text!==label+' 1') failures.push('The '+name+' chip shows '+label+' and its count.');
  chip.click();
 }
 const place=new URLSearchParams(location.hash.slice(1));
 if(row.hidden || place.get('owner')!==id || place.get('producer')!==id)
  failures.push('Both filters use the original staff ID '+id+'.');
 for(const name of ['owner','producer']) document.getElementById('filter-'+name+'-all').click();
}
const result=document.createElement('p');result.id='probe-results';
result.textContent=JSON.stringify(failures);document.body.append(result);
</script>"""
        self.browser_actions(markup, "", probe)


if __name__ == '__main__':
    _ = unittest.main()
