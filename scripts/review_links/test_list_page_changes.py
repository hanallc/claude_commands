"""Test list page changes."""
from __future__ import annotations
from scripts.review_links import review_save_bug
import base64
import fcntl
import html
import io
import json
import os
import re
import shutil
import threading
import time
import unittest
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from xml.etree import ElementTree
from scripts.production import (
    change_move, change_reasons, change_review, change_routing, delivery_state, delivery_store, investigation, item_changes, list_destination,
    list_exchange, list_records, list_settings, new_records,
    merge_records, record_store, repeat_rule, staff, the_list, update_registration, waiting_why, workflow,
)
from scripts.review_links import (
    console_paths, go_ledger, list_question_delivery, console, image_store, item_links, list_draft, list_page, picture_links, serve,
    settings_page, staff_names, studio_cache, studio_page, answer_sources, change_browser, change_page, images,
    new_item_dialog, page_frame, page_question, question_answers, question_record, review_actions, review_events, review_items, review_link, review_page,
    moved_saves, review_submissions, save_receipts, send_hold,
)
from scripts.review_links.change_answer_test_support import answer_as_owner
from scripts.for_you.action import FOR_YOU_QUERY
from scripts.lib import conf, file_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links.test_page_question import question_outcome
from scripts.review_links.test_staff_names import without_role_colors
from scripts.review_links.list_page_test_support import load_tests as load_tests
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, without_scripts


class ListPageTests(ListPageFixture):
    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_change_title_and_verdict_fit_the_row(self) -> None:
        _, page, _ = self.linked_change_records()
        earlier = "before Dec 16, no check"
        with patch.object(change_review, '_commit'):
            result = change_review.record_verdict(page.review_list, 'C1', earlier,
                                                  NOW.date(), page.production)
            self.assertIsInstance(result, change_review.VerdictRecorded)
            change_review.record_review_log(page.review_list, "C1", f"closed: {earlier}",
                                            page.production, who=change_review.BACKFILL_CLOSER)
        browser = self.chrome()
        result_html = review_page.section("Validation result", "The filters reset.")
        marker = list_page.new_answer_html(workflow.FIXED)
        with (patch.object(list_page, 'linked_validation_result', return_value=result_html),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            for width in (1440, 641, 390):
                with self.subTest(width=width):
                    _ = browser.command("Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False}, browser.session)
                    self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await ready(()=>change(1)?.getClientRects().length,'the change row');
 const summary=change(1).querySelector('summary');
 if(!summary.querySelector('[data-new-answer]')) summary.insertAdjacentHTML('beforeend',MARKER);
 const arrow=summary.firstElementChild,title=arrow.nextElementSibling;
 const marker=summary.querySelector('[data-new-answer]').getBoundingClientRect();
 const result=change(1).querySelector(':scope>section').getBoundingClientRect();
 check(result.width===change(1).getBoundingClientRect().width,'The check result uses the full row.');
 const verdict=change(1).querySelector('.change-verdicts');
 const text=verdict.querySelector('.change-verdict-text');
 check(text.innerText==='before Dec 16, no check','The verdict has all the words.');
 check(text.clientWidth>0 && text.scrollWidth<=text.clientWidth,'The verdict fits its cell.');
 if(innerWidth===1440){
  const head=change(1).parentElement.querySelector('.link-head>:last-child').getBoundingClientRect();
  check(change(1).getBoundingClientRect().right-head.left===160,'The Verdict column is 160 px wide.');
  const icons=change(2).querySelector('.change-verdicts');
  check(icons.getBoundingClientRect().left===head.left,'The verdict starts below its heading.');
  check(marker.top<title.getBoundingClientRect().bottom && marker.right===summary.getBoundingClientRect().right,
        'New answer stays at the end of the title line.');
 }else if(innerWidth===641){
  const range=document.createRange();
  for(const word of title.textContent.matchAll(/\S+/g)){
   range.setStart(title.firstChild,word.index);
   range.setEnd(title.firstChild,word.index+word[0].length);
   check(range.getClientRects().length===1,'The title keeps '+word[0]+' on one line.');
  }
  check(marker.top>=title.getBoundingClientRect().bottom,'New answer follows the title.');
  check(arrow.getBoundingClientRect().bottom>title.getBoundingClientRect().top,'The arrow stays beside the title.');
 }else{
  const title=summary.getBoundingClientRect();
  check(title.width===change(1).getBoundingClientRect().width,'The title uses the full row width.');
  check(verdict.getBoundingClientRect().top>=title.bottom,'The verdict starts below the title.');
  const page=document.documentElement;
  check(page.scrollWidth<=page.clientWidth,'The page fits the screen.');
 }
""".replace("MARKER", json.dumps(marker)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_phone_list_border_fits_with_the_card_open_and_closed(self) -> None:
        _ = self.add("Check the phone layout")
        browser = self.chrome()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            _ = browser.command("Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 900, "deviceScaleFactor": 1, "mobile": False}, browser.session)
            self.studio_review_check(r"""
 const item=row(1);
 const fits=()=>{
  const page=document.documentElement,box=item.getBoundingClientRect();
  const table=item.closest('.list-table').getBoundingClientRect();
  return box.width>0 && box.right<=table.right && box.left===page.clientWidth-box.right &&
   page.scrollWidth===page.clientWidth && parseFloat(getComputedStyle(item).borderRightWidth)>0;
 };
 check(fits(),'The closed row fits inside the page.');
 const detail=(await openRow(item)).getBoundingClientRect();
 check(detail.width>0 && detail.right<item.getBoundingClientRect().right && fits(),'The open card fits inside the row.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_list_role_contrast_in_light_and_exact_colors_in_dark(self) -> None:
        _ = self.add("Check the names")
        names = staff_names.StaffNames(staff.StaffSnapshot((OWNER,)))
        options: dict[str, str] = {}
        for color in (names.colors["role.showrunner"], "#fffefa", "#00ff00"):
            names.colors["role.showrunner"] = color
            options[color] = change_browser.showrunner_option(OWNER.name, 1, names)
        self.browser_row_expansion(r"""
 const item=rows[0],row=item.querySelector('.list-row');
 const context=document.createElement('canvas').getContext('2d');
 const rgb=color=>{
  context.fillStyle=color;
  context.fillRect(0,0,1,1);
  return [...context.getImageData(0,0,1,1).data].slice(0,3);
 };
 const luminance=color=>{
  const [r,g,b]=rgb(color).map(byte=>byte/255).map(v=>v<=0.04045?v/12.92:((v+0.055)/1.055)**2.4);
  return 0.2126*r+0.7152*g+0.0722*b;
 };
 const background=node=>{
  const color=getComputedStyle(node).backgroundColor;
  return color==='rgba(0, 0, 0, 0)' ? background(node.parentElement) : color;
 };
 const ink=node=>getComputedStyle(node).webkitTextFillColor;
 const checkContrast=(node,label)=>{
  const paper=luminance(background(node)),text=luminance(ink(node));
  const ratio=(Math.max(paper,text)+0.05)/(Math.min(paper,text)+0.05);
  check(ratio>=4.5,label+' contrast='+ratio);
 };
 const heading=item.closest('table').querySelector('th[data-list-producer] button');
 const menu=document.createElement('select');
 document.body.append(menu);
 for(const [color,markup] of Object.entries(__OPTIONS__)){
  menu.innerHTML=markup;
  const option=menu.options[0];
  for(const theme of ['dark','contrast','light']){
   document.documentElement.dataset.theme=theme;
   const actual=getComputedStyle(option).color;
   if(theme==='light'){
    const owner=row.querySelector('[data-label="Owner"] .staff-name'),original=owner.style.color;
    owner.style.color=color;
    check(actual===ink(owner),'The Showrunner menu matches the owner for '+color);
    owner.style.color=original;
    const ratio=1.05/(luminance(actual)+0.05);
    check(ratio>=4.5,'Showrunner '+color+' contrast='+ratio);
   }else check(String(rgb(actual))===String(rgb(color)),theme+' changed the Showrunner color '+color);
  }
 }
 for(const [label,configured] of [['Owner','#a379fd'],['Producer','#7ed341']]){
  const name=row.querySelector('[data-label="'+label+'"] .staff-name');
  for(const color of new Set([name.style.color,configured,'#fffefa','#00ff00'])){
   name.style.color=color;
   if(label==='Producer') heading.style.setProperty('--producer-label-color',color);
   document.documentElement.dataset.theme='dark';
   check(String(rgb(ink(name)))===String(rgb(color)),label+' changed in dark mode');
   if(label==='Producer') check(ink(heading)===ink(name),'The dark heading matches the producer.');
   document.documentElement.dataset.theme='light';
   if(label==='Producer'){
    checkContrast(heading,'Producer heading '+color);
    check(ink(heading)===ink(name),'The light heading matches the producer.');
   }
   for(const open of [false,true]){
    row.classList.toggle('open',open);
    checkContrast(name,label+' '+color+' open='+open);
   }
   row.classList.remove('open');
   row.setAttribute('data-record-highlight','');
   checkContrast(name,label+' '+color+' highlighted');
   row.removeAttribute('data-record-highlight');
  }
 }
""".replace("__OPTIONS__", json.dumps(options)), window_size=(1440, 900))

    def test_a_late_picture_keeps_the_revision_of_the_change_card(self) -> None:
        item, _, status = self.linked_change_records()
        self.save_linked_change_request(item, status, "C1", "question", "Image:")
        key = "sdlc/C1"

        def card() -> tuple[str, change_page.LinkedChange]:
            change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
            target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
            return review_page.linked_change_revision(change, target), target

        before, _ = card()
        label = the_list.question_picture_label(item.id, self.open_work_question(item, "C1").question_id)
        line = f"Picture 1 (gate.png) /old/pasted/{'0' * 20}.png"
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            "picture", f"{label}\n{line}", action="action-words", recipient=OTHER.id))
        after, target = card()
        self.assertEqual(after, before, "The late picture changed the signed revision.")
        self.assertEqual([question.words for question in target.shown_questions], ["Image:\n" + line])

    def test_moved_studio_actions(self) -> None:
        item, page, status = self.linked_change_records()
        original = page.review_list.read_bytes()
        browser = change_page.ReviewBrowser("studio")
        members = staff.snapshot()
        history = change_move.read("sdlc/C1", page.review_list, item, members)
        details = history.changes[0].details
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        before = set(item_changes.index().items)
        for number, outcome in enumerate(("question", "feedback", "validate", "works", "not works"), 1):
            for native in (False, True):
                with self.subTest(outcome=outcome, native=native):
                    key = f"change/{OWNER.id}/{item.id}/abcd000{number}" if native else f"sdlc/C{number}"
                    row = item_changes.save(page.review_list, item.id, f"Check the window {number}",
                                            details.copy(), False, key=key)["#"]
                    change = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
                    self.assertIn(outcome, review_page.linked_change_actions(change))
                    target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
                    card = review_page.linked_change_fields(change, target, browser)
                    words = "Check the filters." if outcome != "works" else ""
                    fields = {name: [value] for name, value in {**card, "outcome": outcome, "feedback": words}.items()}
                    with (patch.object(change_page, "feature_review_id", return_value=""),
                          patch.object(change_review, "end_row_scratch", return_value=[])):
                        action = review_page.submit_linked_change(status.root, browser, fields, status)
                        if isinstance(action.delivery, change_page.MessageDelivery):
                            status.record(action.delivery)
                    saved = list_records.load(MORTY.id, item.id)
                    data = cast(new_records.ChangeDetails, saved.record_details[key])
                    if outcome == "question":
                        # The question belongs to the List item. The change stays open with all its actions.
                        question, = list_question_delivery.work_questions(saved, key)
                        self.assertEqual((question.words, question.answer), (words, None))
                        self.assertIsInstance(status.slots(page, row).question, change_page.NoQuestion)
                        self.assertEqual([pair for pair in saved.filed_exchanges if pair.source_key == key], [])
                        change = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
                        self.assertCountEqual(review_page.linked_change_actions(change),
                                              ("works", "not works", "validate", "feedback", "question"))
                    elif outcome == "feedback":
                        pair, = [pair for pair in saved.filed_exchanges if pair.source_key == key]
                        self.assertEqual(pair.question, words)
                        assert saved.conversation
                        identity = list_exchange.exchange_message_id(pair)
                        self.assertEqual([m.words for m in saved.conversation.messages
                                          if m.id == identity or m.reply_to == identity],
                                         [words])
                        self.assertEqual(data.get("feedback_ids"), [pair.exchange_id.removeprefix("question:")])
                    elif outcome == "validate":
                        validation = data.get("validation")
                        assert validation
                        self.assertEqual(validation.get("feedback"), words)
                        self.assertEqual(validation.get("state"), "sent")
                        self.assertEqual(set(item_changes.index().items), before)
                        reports = [report for report in list_records.item_reports(saved)
                                   if report.evidence_key == key and report.kind is list_records.ReportKind.VALIDATION]
                        self.assertEqual([report.words for report in reports], [words])
                        slots = status.slots(page, row)
                        self.assertTrue(slots.validation_requested)
                        status.write_slots(page, row, replace(slots, validation=delivery_state.NoDelivery()))
                        cleared = list_records.load(MORTY.id, item.id)
                        history_details = cast(new_records.ChangeDetails, cleared.record_details[key])
                        assert isinstance(action.delivery, change_page.MessageDelivery)
                        self.assertEqual(history_details.get("validation"),
                                         {**validation, "completed_validation": action.delivery.attempt})
                        self.assertFalse(status.slots(page, row).validation_requested)
                    else:
                        verdict = change_review.current_verdict(item_changes.cells(saved, key))
                        self.assertEqual(verdict.words, outcome + (": " + words if words else ""))
                    self.assertEqual(page.review_list.read_bytes(), original)

    def test_moved_feedback_sends_again_after_a_failed_send(self) -> None:
        """The form that sends again has a new request. It finds the saved words and saves no second feedback."""
        item, page, status = self.linked_change_records()
        members = staff.snapshot()
        key, words = "sdlc/C1", "Keep the filters."
        change_move.save(MORTY.id, item.id, change_move.read(key, page.review_list, item, members), NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        browser = change_page.ReviewBrowser("studio")
        change = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
        fields = {name: [value] for name, value in {**review_page.linked_change_fields(change, target, browser),
                                                    "outcome": "feedback", "feedback": words}.items()}

        def send(request: str, extra: dict[str, list[str]]) -> review_page.ReviewActionSave:
            token = change_page.studio_request.set(request)
            try:
                return review_page.submit_linked_change(status.root, browser, fields | extra, status)
            finally:
                change_page.studio_request.reset(token)

        first = send("a" * 32, {}).delivery
        assert isinstance(first, change_page.MessageDelivery)
        from scripts.message.send import RELAY_FAILED
        failures = [OSError("Owner unavailable."), change_page.FinalSendFailure(RELAY_FAILED)]
        with (patch.object(change_page, "send_to_staff", side_effect=failures),
              patch.object(status, "send_pending_alerts"), patch.object(change_page, "alert_delivery_failures")):
            failed = change_page.deliver_with_outcome(first, status)
        assert isinstance(failed, change_page.FailedDelivery)
        self.assertEqual(failed.last_error, "Owner unavailable.")
        status.release_owned_claims((first.attempt,))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.eta, first.recipients),
                         (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET, (OTHER.id, MORTY.id)))
        self.assertTrue(first.message.endswith(
            f"Set a finish time on {item.id}. When the repair is on main, the producer sets {item.id} to Delivered. "
            + f"If no repair is necessary, answer nate; the producer then sets {item.id} to Delivered."))
        again = send("b" * 32, {"feedback_retry": ["1"]}).delivery
        assert isinstance(again, change_page.MessageDelivery)
        self.assertEqual((again.attempt, again.message), (first.attempt, first.message))
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)
        status.record(again)
        self.assertIsInstance(send("c" * 32, {"feedback_retry": ["1"]}).delivery, change_page.NoMessageDelivery)
        fields["feedback"] = ["Other words."]
        with self.assertRaisesRegex(question_record.AnswerRefused, "No saved Review words"):
            _ = send("d" * 32, {"feedback_retry": ["1"]})

    def test_moved_handoff_recovers_after_each_write(self) -> None:
        item, page, status = self.linked_change_records()
        members = staff.snapshot()
        keys = ("sdlc/C1", "sdlc/C2")
        for key in keys:
            change_move.save(MORTY.id, item.id, change_move.read(key, page.review_list, item, members), NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        page = replace(page, rows=("C1", "C2"))
        for render in (lambda: list_page.render(status.root, include_counts=False, status=status, review_records={}),
                       lambda: list_page.render_review_updates(status.root, members, {})):
            with patch.object(the_list, "change_item_records", wraps=the_list.change_item_records) as scans:
                _ = render()
                self.assertEqual(scans.call_count, 1)
        before = list_records.load(MORTY.id, item.id)
        for row in page.rows:
            with (patch.object(change_page, "save_change_slots", side_effect=OSError("stop after file")),
                  self.assertRaisesRegex(OSError, "stop after file")):
                if row == "C1":
                    _ = status.begin(page, row, "validation", "Try the filters.", recipients=(OWNER.id,))
                else:
                    _ = status.ask(page, row, "Which filter?", recipients=(OWNER.id,))
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        pending = status.path(page, "C1").read_bytes()
        status = change_page.DeliveryStatus(status.root)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            change_page.recover_pending(status)
            self.assertEqual(send.call_count, 2)
            slots = status.slots(page, "C1")
            self.assertIsInstance(slots.validation, change_page.ValidationRequested)
            unlink = Path.unlink
            delivery = status.path(page, "C1")

            def interrupt(path: Path, missing_ok: bool = False) -> None:
                if path == delivery:
                    raise OSError("stop after item")
                unlink(path, missing_ok=missing_ok)

            with (patch.object(Path, "unlink", interrupt),
                  self.assertRaisesRegex(OSError, "stop after item")):
                status.write_slots(page, "C1", replace(slots, validation=delivery_state.NoDelivery(), waiting_why=""))
            _ = status.path(page, "C1").write_bytes(pending)
            question = status.slots(page, "C2").question
            assert isinstance(question, change_page.OpenQuestion)
            status.path(page, "C2").unlink()
            status = change_page.DeliveryStatus(status.root)
            self.assertEqual(status.slots(page, "C2").question, question)
            with patch.object(change_review, "record_review_log", side_effect=OSError("stop after answer")):
                self.assertTrue(answer_as_owner(keys[1], "The first.", question.question_id, status))
            interrupted = list_records.load(MORTY.id, item.id)
            self.assertNotIn("Answer: The first.", item_changes.cells(interrupted, keys[1])["Review log"])
            status = change_page.DeliveryStatus(status.root)
            self.assertFalse(answer_as_owner(keys[1], "The first.", question.question_id, status))
            saved = list_records.load(MORTY.id, item.id)
            events = review_events.decode(item_changes.cells(saved, keys[1])["Review log"])
            self.assertEqual([event.words for event in events if event.words.startswith("Answer:")], ["Answer: The first."])
            self.assertFalse(answer_as_owner(keys[1], "The first.", question.question_id, status))
            change_page.recover_pending(status)
            self.assertFalse(status.slots(page, "C1").validation_requested)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_moved_verdict_ends_the_question_once(self) -> None:
        item, page, status = self.linked_change_records()
        key = "sdlc/C1"
        row = "C1"
        page = replace(page, rows=(row,))
        change_move.save(MORTY.id, item.id, change_move.read(key, page.review_list, item, staff.snapshot()), NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        first = status.ask(page, row, "Which filter?", recipients=(OWNER.id,))
        assert isinstance(first, change_page.QuestionDelivery)
        self.assertTrue(status.answer_question(page, row, first.question_id, "The first."))
        answered, = list_records.load(MORTY.id, item.id).filed_exchanges
        with status.locked():
            status.write_slots(page, row, replace(status.slots(page, row), question=change_page.NoQuestion()))
        self.assertIsInstance(status.slots(page, row).question, change_page.NoQuestion)
        second = status.ask(page, row, "Which window?", recipients=(OWNER.id,))
        assert isinstance(second, change_page.QuestionDelivery)
        with status.locked():
            last = status.ask_locked(page, row, status.slots(page, row), "Which tab?", (OWNER.id,), "question",
                                     question_id=uuid4().hex)
        pairs = list_records.load(MORTY.id, item.id).filed_exchanges
        self.assertEqual(pairs[0], answered)
        self.assertEqual([(pair.exchange_id, pair.answer) for pair in pairs[1:]],
                         [("question:" + second.question_id, list_exchange.QuestionWithoutAnswer.CLOSED),
                          ("question:" + last.question_id, list_exchange.QuestionWithoutAnswer.OPEN)])
        delivery = status.path(page, row)
        pending = delivery.read_bytes()
        reason = change_page.wait_supersession(change_page.answer_row(page, row), "works", status.slots(page, row))
        cleanup = replace(change_review.PendingVerdictCleanup.for_row(status.root, page.review_list, row),
                          verdict="works", superseded_wait=reason)
        with patch.object(change_review, "end_row_scratch", return_value=[]):
            result = change_review.save_verdict(page.review_list, row, "works", page.production,
                                                cleanup=cleanup, superseded=reason)
        self.assertIsInstance(result, change_review.VerdictSaved)
        change_page.clear_saved_verdict_wait(status, cleanup)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.filed_exchanges,
                         (*pairs[:-1], replace(pairs[-1], answer=list_exchange.QuestionWithoutAnswer.CLOSED)))
        status = change_page.DeliveryStatus(status.root)
        self.assertIsInstance(status.slots(page, row).question, change_page.NoQuestion)
        with patch.object(status, "write_slots", wraps=status.write_slots) as writes:
            change_page.clear_saved_verdict_wait(status, cleanup)
            writes.assert_not_called()
        _ = delivery.write_bytes(pending)
        self.assertIsInstance(status.slots(page, row).question, change_page.NoQuestion)
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def move_linked_changes(self, item: list_records.ListItem, page: change_page.ReviewPage) -> None:
        for number in range(1, 6):
            history = change_move.read(f"sdlc/C{number}", page.review_list, item, staff.snapshot())
            change_move.save(MORTY.id, item.id, history, NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})

    def press_change(self, item: list_records.ListItem, status: change_page.DeliveryStatus,
                     number: int, outcome: str, words: str) -> review_page.ReviewActionSave:
        browser, key = change_page.ReviewBrowser("studio"), f"sdlc/C{number}"
        change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
        card = review_page.linked_change_fields(change, target, browser)
        fields = {name: [value] for name, value in {**card, "outcome": outcome, "feedback": words}.items()}
        with (patch.object(change_page, "feature_review_id", return_value=""),
              patch.object(change_review, "end_row_scratch", return_value=[])):
            return review_page.submit_linked_change(status.root, browser, fields, status)

    def test_moved_change_keeps_its_state_and_buttons(self) -> None:
        item, page, status = self.linked_change_records()
        sent, replied = change_page.OpenFeedback, change_page.CompletedFeedback
        no_question, no_delivery = change_page.NoQuestion(), change_page.NoDelivery()
        cases = (("works", no_question), ("not works: The window closes.", replied("feedback2", "Keep it open.", "It stays open.")),
                 ("The filter is slow.", no_question), ("not works: Park this.", sent("feedback4", "Park this.", no_delivery)),
                 ("The menu is small.", sent("feedback5", "Make it larger.", no_delivery)))
        with patch.object(change_review, "_commit"):
            for number, (verdict, feedback) in enumerate(cases, 1):
                with status.locked():
                    status.write_slots(page, f"C{number}", replace(status.slots(page, f"C{number}"), question=feedback),
                                       new_handoff=True, answered_at=NOW, answered_by=OWNER.id)
                _ = change_review.record_verdict(page.review_list, f"C{number}", verdict, NOW.date(), page.production)

        def shown(number: int) -> tuple[review_items.ReviewState, object, tuple[str, ...], bool]:
            key = f"sdlc/C{number}"
            change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
            return (review_page.linked_change_state(change), review_page.linked_verdict_action(change),
                    review_page.linked_change_actions(change), any(event.words.startswith("feedback: ") for event in change.log))

        before = [shown(number) for number in range(1, 6)]
        waiting, done = review_items.ReviewState.WAITING, review_items.ReviewState.DONE
        self.assertEqual([state for state, *_ in before], [done, *[review_items.ReviewState.OPEN] * 2, waiting, waiting])
        self.move_linked_changes(item, page)
        self.assertEqual([shown(number) for number in range(1, 6)], before)

        self.assertIs(shown(3)[1], review_page.NoMatchingVerdictAction.ABSENT)
        the_list.apply_linked_change_fault(MORTY.id, item.id, "sdlc/C3", "list-" + uuid4().hex, "It is slow again.")
        self.assertIs(shown(3)[1], page_frame.VerdictAction.NOT_FIXED)

        def assert_feedback_closed(number: int) -> None:
            saved = list_records.load(MORTY.id, item.id)
            pair, = (pair for pair in saved.filed_exchanges if pair.exchange_id == f"question:feedback{number}")
            self.assertIs(pair.answer, list_exchange.QuestionWithoutAnswer.CLOSED)
            assert saved.conversation is not None
            self.assertIs(saved.conversation.turn, list_exchange.ConversationTurn.CLOSED)
            reply = list_page.item_reply(saved, parked=False, unread_reply=False, open_question=the_list.has_open_question(saved),
                                         open_ask=False, agent_question=the_list.question_needs_nate(saved))
            self.assertEqual(reply, list_page.ListReply(the_list.OrdinaryStateChip.FROM_ITEM_STATE, None))

        # A verdict does not open the closed feedback again.
        assert_feedback_closed(4)
        _ = self.press_change(item, status, 4, "not works", "It is still open.")
        assert_feedback_closed(4)
        # A Works verdict ends the wait of a moved feedback.
        _ = self.press_change(item, status, 5, "works", "")
        self.assertIs(shown(5)[0], done)
        assert_feedback_closed(5)

        # A send opens the closed feedback, and its receipt keeps it open.
        for delivery in (delivery_state.DeliveryIntent("feedback4", "question", "", (OWNER.id,)), no_delivery):
            with status.locked():
                status.write_slots(page, "C4", replace(status.slots(page, "C4"), question=sent("feedback4", "Park this.", delivery)))
            pair, = (pair for pair in list_records.load(MORTY.id, item.id).filed_exchanges
                     if pair.exchange_id == "question:feedback4")
            self.assertIs(pair.answer, list_exchange.QuestionWithoutAnswer.OPEN)

    def test_a_restart_opens_a_moved_change_without_a_full_read(self) -> None:
        item, page, status = self.linked_change_records()
        other = self.add("Check no change")
        self.move_linked_changes(item, page)
        item = list_records.load(MORTY.id, item.id)
        pages: dict[str, Callable[[], str]] = {
            "Keep the List filters and scroll position": lambda: list_page.render_item_detail(
                status.root, list_page.ListRecord(MORTY.id, item), status=status, review_records={}).decode(),
            "Open the console and check the window.": lambda: list_page.linked_change_card(
                status.root, f"{MORTY.id}/{item.id}", "sdlc/C1")}
        # Each render makes new request IDs and tokens.
        token = re.compile(r"\b[0-9a-f]{32,}\b")
        for words, render in pages.items():
            with self.subTest(words=words):
                _ = item_changes.index()
                expected = token.sub("", render())
                self.assertIn(words, expected)
                self.clear_list_memory()
                with patch.object(list_records, "read_item", wraps=list_records.read_item) as reads:
                    self.assertEqual(token.sub("", render()), expected)
                self.assertNotIn(other.id, [cast(str, call.args[1]) for call in reads.call_args_list])

    def test_linked_change_sets_the_next_step_once_per_press(self) -> None:
        item, page, status = self.linked_change_records()
        self.move_linked_changes(item, page)
        for number, outcome in enumerate(("feedback", "not works", "feedback", "not works"), 1):
            with self.subTest(number=number, outcome=outcome):
                state = list_records.ItemState.DELIVERED if number <= 2 else list_records.ItemState.WORKING
                before = the_list.update(MORTY.id, item.id, {"state": state, "next_step": "Nothing is open."},
                                         source=OTHER.name)
                words = "Keep the filter."
                token = change_page.studio_request.set(uuid4().hex)
                try:
                    delivery = self.press_change(item, status, number, outcome, words).delivery
                finally:
                    change_page.studio_request.reset(token)
                assert isinstance(delivery, change_page.MessageDelivery)
                status.record(delivery)
                saved = list_records.load(MORTY.id, item.id)
                step = "The team answers your feedback." if outcome == "feedback" else "The team repairs the change."
                self.assertEqual((saved.state, saved.next_step), (list_records.ItemState.WORKING, step))
                self.assertEqual([event.fields["next_step"] for entry in saved.log[len(before.log):]
                                  if isinstance(event := entry.what, list_records.FieldChange) and "next_step" in event.fields],
                                 [step])
                row = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
                self.assertEqual(row.get("next_step_html"), f"<p>{step}</p>")
                later = the_list.update(MORTY.id, item.id, {"next_step": "Check the filter."}, source=OTHER.name)
                key = f"sdlc/C{number}"
                if outcome == "feedback":
                    with the_list.locked_item(MORTY.id, item.id) as current:
                        the_list.save_change_feedback(MORTY.id, current, key, delivery.attempt, words, NOW)
                else:
                    the_list.apply_linked_change_fault(MORTY.id, item.id, key, delivery.attempt, words)
                self.assertEqual(list_records.load(MORTY.id, item.id), later)

    def test_feedback_recovery_checks_the_item_write(self) -> None:
        item, page, status = self.linked_change_records()
        self.move_linked_changes(item, page)
        words = "Keep the label."
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            for step in ("_publish_item", "_record_handoffs"):
                token = change_page.studio_request.set(uuid4().hex)
                try:
                    with patch.object(the_list, step, side_effect=OSError(step)), self.assertRaisesRegex(OSError, step):
                        _ = self.press_change(item, status, 1, "feedback", words)
                finally:
                    change_page.studio_request.reset(token)
                status = change_page.DeliveryStatus(status.root)
                change_page.recover_pending(status)
                if step == "_publish_item":
                    send.assert_not_called()
            change_page.recover_pending(status)
            self.assertCountEqual([call.args[0] for call in send.call_args_list], [OTHER.id, MORTY.id])
            for call in send.call_args_list:
                self.assertIn(words, cast(str, call.args[2]))

    def test_moved_feedback_recovers_before_the_delivery_receipt(self) -> None:
        item, page, status = self.linked_change_records()
        members = staff.snapshot()
        key = "sdlc/C1"
        change_move.save(MORTY.id, item.id, change_move.read(key, page.review_list, item, members), NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        snapshot = review_page.build_snapshot(status.root)
        change = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
        card = review_page.linked_change_fields(change, target, snapshot.browser)
        fields = {name: [value] for name, value in {**card, "outcome": "feedback", "feedback": "Keep both."}.items()}
        request = uuid4().hex
        with (patch.object(status, "mark_review_saved", side_effect=OSError("stop before receipt")),
              self.assertRaisesRegex(OSError, "stop before receipt")):
            _ = review_page.submit_snapshot(status.root, snapshot, fields, status, request=request)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual([(pair.exchange_id, pair.question) for pair in saved.filed_exchanges],
                         [("question:" + request, "Keep both.")])
        status = change_page.DeliveryStatus(status.root)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            change_page.recover_pending(status)
            repeated = review_page.submit_snapshot(status.root, snapshot, fields, status, request=request)
            self.assertIsInstance(repeated.delivery, change_page.NoMessageDelivery)
            with self.assertRaises(review_actions.ReviewActionChanged):
                _ = review_page.submit_snapshot(status.root, snapshot, fields, status, request=uuid4().hex)
            self.assertEqual(send.call_count, 2)
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_change_feedback_sends_once_to_the_new_owner_who_also_produces(self) -> None:
        item, page, status = self.linked_change_records()
        key, words = "sdlc/C1", "Keep the label visible."
        self.move_linked_changes(item, page)
        snapshot = review_page.build_snapshot(status.root)
        change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
        card = review_page.linked_change_fields(change, target, snapshot.browser)
        fields = {name: [value] for name, value in {**card, "outcome": "feedback", "feedback": words,
                                                    "receiver": "builds and morty"}.items()}
        request = uuid4().hex
        store = list_records.item_store(MORTY.id)
        the_list.save_item(store, replace(list_records.load(MORTY.id, item.id), owner=MORTY.id))
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            first = review_page.submit_snapshot(status.root, snapshot, fields, status, request=request)
            assert isinstance(first.delivery, change_page.MessageDelivery)
            _ = change_page.deliver_with_outcome(first.delivery, status)
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual((saved.state, saved.eta), (list_records.ItemState.WORKING, list_records.EtaStatus.NO_ETA_YET))
            repeated = review_page.submit_snapshot(status.root, snapshot, fields, status, request=request)
            self.assertIsInstance(repeated.delivery, change_page.NoMessageDelivery)
            self.assertEqual([call.args[0] for call in send.call_args_list], [MORTY.id])
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)
        row = item_changes.cells(saved, key)
        self.assertEqual([event.words for event in review_events.decode(row["Review log"])], ["feedback: " + words])

    def test_linked_change_refusals_name_the_action(self) -> None:
        linked, _, status = self.linked_change_records()
        with self.assertRaises(question_record.AnswerRefused) as empty:
            _ = self.press_change(linked, status, 1, "feedback", " ")
        self.assertEqual(str(empty.exception), "Enter feedback.")
        item = the_list.add(MORTY.id, "Check the filters", owner=OWNER.id, source="nate", changes={
            "state": list_records.ItemState.SCHEDULED,
            "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
        })
        target = change_page.LinkedChange(MORTY.id, item.id, OWNER.id, MORTY.id)
        unassigned = replace(target, owner=staff.StaffId(""))
        for feedback, assign, start in (
            (True, "Assign an owner before sending feedback.", "Send feedback after the item starts."),
            (False, "Assign an owner before saving Does not work.", "Save Does not work after the item starts."),
        ):
            for change, text in ((unassigned, assign), (target, start)):
                with self.assertRaises(question_record.AnswerRefused) as error:
                    review_actions.require_linked_fault_target(change, feedback=feedback)
                self.assertEqual(str(error.exception), text)

    def test_feedback_orders_end_with_the_first_finish_time(self) -> None:
        item, page, status = self.linked_change_records()
        with patch.object(change_review, "_commit"):
            _ = change_review.record_verdict(page.review_list, "C3", "works", NOW.date(), page.production)
            change_review.record_review_log(page.review_list, "C1", "feedback: Old words.", page.production,
                                            feedback_request_id="old", event_time=NOW)
        self.move_linked_changes(item, page)
        store = list_records.item_store(MORTY.id)
        members = staff.snapshot()
        first, second = the_list.question_wait_minutes()

        def team_line() -> bool:
            detail = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            row = detail.get("detail_html", "").split('data-studio-change="sdlc/C3"', 1)[1].split("</summary>", 1)[0]
            return "Your feedback is with the team." in row

        words = "Keep the filters."
        orders: list[tuple[staff.StaffId, str, bool]] = []

        def record(recipient: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
            self.assertTrue(once_key)
            orders.append((recipient.id, text, urgent))

        def run(moment: datetime) -> None:
            with patch.object(the_list, "now", return_value=moment), patch.object(the_list, "_send_assignment_notice", record):
                the_list.remind_unanswered_questions(store, members)

        _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.WORKING}, source=OTHER.name)
        run(NOW + timedelta(days=1))
        self.assertEqual(orders, [])
        for number, message in ((2, "Earlier words."), (3, words), (4, "Set the width.")):
            if number == 4:
                retired = list_records.RetiredEta(list_records.LegacyEtaWord.NO_TIME_YET, "text")
                with store.locked():
                    the_list.save_item(store, replace(list_records.load(MORTY.id, item.id), retired_eta=retired))
                self.assertEqual(list_records.load(MORTY.id, item.id).retired_eta, retired)
            action = self.press_change(item, status, number, "feedback", message)
            assert isinstance(action.delivery, change_page.MessageDelivery)
            status.record(action.delivery)
            saved = list_records.load(MORTY.id, item.id)
            assert isinstance(saved.updated, datetime)
            due = saved.updated + timedelta(minutes=first)
            if number == 2:
                continue
            text = f"nate sent feedback on a change of {item.id} and the item has no finish time. Set one now.\n{message}"
            if number == 3:
                self.assertTrue(team_line())
                # The page offers no question on Works. Exercise the reopen and question writes directly.
                change_review.reopen_linked_fault(page.review_list, item_changes.cells(saved, "sdlc/C3"), page.production)
                page = replace(page, rows=("C3",))
                question = status.ask(page, "C3", "Which filter?", recipients=(OWNER.id,))
                assert isinstance(question, change_page.QuestionDelivery)
                self.assertTrue(status.answer_question(page, "C3", question.question_id, "Both filters."))
                self.assertTrue(team_line())
            if number == 4:
                _ = the_list.queue_item(MORTY.id, item.id, top=False, source="nate")
            run(due - timedelta(seconds=1))
            self.assertEqual(orders, [])
            run(due)
            self.assertEqual(orders, [(OTHER.id, text, True)])
            if number == 4:
                _ = the_list.update(MORTY.id, item.id, {"eta": due + timedelta(hours=1)}, source=OTHER.name)
                _ = the_list.update(MORTY.id, item.id, {"eta": list_records.EtaStatus.NO_ETA_YET}, source=OTHER.name)
            run(due + timedelta(minutes=second))
            run(due + timedelta(days=1))
            expected = [(OTHER.id, text, True)]
            if number == 3:
                expected.append((MORTY.id, text, True))
            self.assertEqual(orders, expected)
            orders.clear()
            if number == 3:
                _ = self.press_change(item, status, number, "not works", "The filters reset.")
                self.assertFalse(team_line())
                run(due + timedelta(days=1))
                self.assertEqual(orders, [(OTHER.id, text.replace(words, "Earlier words."), True)])
                orders.clear()

    def test_moved_feedback_uses_the_item_kind_and_answer(self) -> None:
        item, page, status = self.linked_change_records()
        page = replace(page, rows=("C1",))
        original = page.review_list.read_bytes()
        key = "sdlc/C1"
        history = change_move.read(key, page.review_list, item, staff.snapshot())
        change_move.save(MORTY.id, item.id, history, NOW)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        request = status.ask(page, "C1", "Keep both filters.", recipients=(OWNER.id,), kind="feedback")
        assert isinstance(request, change_page.QuestionDelivery)
        path = status.path(page, "C1")
        transport = delivery_state.read_fields(path)
        del cast(dict[str, object], transport["question"])["kind"]
        _ = path.write_text(json.dumps(transport))
        self.assertIsInstance(status.slots(page, "C1").question, change_page.OpenFeedback)
        self.assertTrue(status.answer_question(page, "C1", request.question_id, "Both filters stay."))
        _ = path.write_text(json.dumps(transport))
        self.assertFalse(status.answer_question(page, "C1", request.question_id, "Both filters stay."))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(cast(new_records.ChangeDetails, saved.record_details[key]).get("feedback_ids"), [request.question_id])
        pair, = saved.filed_exchanges
        assert isinstance(pair.answer, list_exchange.ExchangeAnswer)
        self.assertEqual(pair.answer.text, "Both filters stay.")
        change = review_page.read_linked_changes(status.root, {key}, staff.snapshot(), zone=user_zone())[key]
        assert isinstance(change.source, review_items.ChangeSource)
        self.assertIsInstance(change.source.slots.question, change_page.CompletedFeedback)
        self.assertEqual(review_page.linked_change_answers(change.source, change.log), [])
        self.assertEqual(page.review_list.read_bytes(), original)

    def test_moved_reports_keep_the_change_key_and_validation_result(self) -> None:
        item, page, status = self.linked_change_records()
        original = page.review_list.read_bytes()
        members = staff.snapshot()
        history = change_move.read("sdlc/C1", page.review_list, item, members)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        key = f"change/{OWNER.id}/{item.id}/abcd1234"
        _ = item_changes.save(page.review_list, item.id, "Keep both filters", history.changes[0].details, False, key=key)
        browser = change_page.ReviewBrowser("studio")
        prepared = change_browser.prepare(browser, status)
        self.assertEqual([entry.key for entry in prepared.changes], [key])
        change = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
        target = review_actions.read_linked_change_target(f"{MORTY.id}/{item.id}", change)
        card = review_page.linked_change_fields(change, target, browser)
        fields = {name: [value] for name, value in {**card, "outcome": "validate", "feedback": "Test both filters."}.items()}
        action = review_page.submit_linked_change(status.root, browser, fields, status)
        assert isinstance(action.delivery, change_page.MessageDelivery)
        status.record(action.delivery)
        outcome = change_review.save_verdict(page.review_list, key, "not works: Filters reset.", page.production,
                                             validation_id=action.delivery.attempt)
        self.assertIsInstance(outcome, change_review.VerdictSaved)
        saved = list_records.load(MORTY.id, item.id)
        changes = review_page.read_linked_changes(status.root, set(saved.reviews), members, zone=user_zone())
        section = list_page.item_changes(list_page.ListRecord(MORTY.id, saved), changes)
        self.assertEqual([entry.key for entry, _ in section.items], [key])
        self.assertEqual(list_page.linked_validation_result(saved, changes[key]),
                         "<section><h3>Validation result</h3><p>not works: Filters reset.</p></section>")
        self.assertEqual(page.review_list.read_bytes(), original)

        key = "sdlc/C1"
        change_move.save(MORTY.id, item.id, history, NOW)
        holder = list_records.load(MORTY.id, item.id)
        store = list_records.item_store(MORTY.id)
        the_list.save_item(store, replace(holder, state=list_records.ItemState.CLOSED, closed=NOW,
                                          closed_by="nate", closing_words="Done."))
        change = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
        assert isinstance(change.source, review_items.ChangeSource)
        assigned = change_page.AssignedReviewPage(page.review_list, page.production, ("C1",), page.token,
                                                   change.source.assignment.owner)
        body = urlencode({"row": "C1", "token": page.token, "outcome": "validate", "feedback": "Check the window."})
        with change_page.file_change_actions(review_actions.file_change_work):
            delivery = change_page.submit(assigned, body, status)
        assert isinstance(delivery, change_page.MessageDelivery)
        status.record(delivery)
        request, = the_list.records(MORTY.id)
        self.assertEqual(request.title, 'Check the change "Keep the List filters and scroll position"')
        for closed in (False, True):
            with self.subTest(closed=closed):
                if closed:
                    the_list.save_item(store, replace(request, state=list_records.ItemState.CLOSED, closed=NOW,
                                                      closed_by="nate", closing_words="Checked."))
                current = review_page.read_linked_changes(status.root, {key}, members, zone=user_zone())[key]
                card_item, = answer_sources.apply_review_handoffs([current], user_zone(), members=members)
                self.assertEqual(card_item.moved_report, list_destination.ListDestination(MORTY.id, request.number))

    def test_moved_reports_from_one_request_link_to_their_own_items(self) -> None:
        first, page, _ = self.linked_change_records()
        second = self.add("Keep the color", list_records.ItemState.DELIVERED, owner=OTHER.id)
        history = change_move.read("sdlc/C1", page.review_list, first, staff.snapshot())
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        rows: list[list_records.ScannedListRow] = []
        for key, item in (("hana/A1", first), ("hana/D1", second)):
            report = list_records.ListReport(list_records.ReportKind.CHANGE, key, item.title, "same-request")
            saved = replace(list_records.with_report(item, report), reviews=(), record_details={key: history.changes[0].details})
            rows.append(list_records.ScannedListRow(MORTY.id, saved))
        targets = item_links.old_item_targets(rows)
        self.assertEqual(targets["hana/A1"].item.id, first.id)
        self.assertEqual(targets["hana/D1"].item.id, second.id)

    def register_picture_links(self, *titles: str) -> tuple[str, ...]:
        from scripts.review_links.test_review_submissions import PNG

        shot = self.root / "picture.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        directory = images.images_root(self.root / "reviews")
        return tuple(f"{images.PAGE_PATH}#image={image_store.register_file(shot, directory, title)['id']}"
                     for title in titles)

    def register_linked_picture(self, item: list_records.ListItem, title: str, *, pair: bool = False,
                                keeper: staff.StaffId = MORTY.id) -> image_store.ImageRecord:
        """Register a picture that names the item only in its record."""
        from scripts.review_links.test_review_submissions import PNG

        shot = self.root / "picture.png"
        _ = shot.write_bytes(base64.b64decode(PNG))
        return image_store.register_file(shot, images.images_root(self.root / "reviews"), title,
                                         before=shot if pair else None, list_item=item.id, list_keeper=keeper)

    def picture_rows(self, item: list_records.ListItem) -> dict[str, str]:
        """Give the Links box row of each picture in the item detail."""
        root = self.root / "reviews"
        detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item), status=change_page.DeliveryStatus(root),
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        rows = cast(list[tuple[str, str]], re.findall(r'<li data-list-picture="([^"]+)">(.*?)</li>', detail, re.DOTALL))
        self.assertEqual(len(rows), len(dict(rows)), "The box must show each picture one time.")
        return dict(rows)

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
 const item=()=>dialog.querySelector('[data-list-item]');
 const title=()=>item().querySelector('[data-label="Item"] strong').textContent;
 const form=()=>item().querySelector('[data-title-editor]');
 const kept=()=>item().querySelector('.unapplied-save')?.textContent ?? '';
 let reads=0;
 const fetchItem=window.fetch.bind(window);
 window.fetch=(url,options)=>{
  if(new URL(url,location.href).searchParams.has('item-state')) reads++;
  return fetchItem(url,options);
 };
 const save=()=>form().querySelector('button[type="submit"]').click();
 save();
 await ready(()=>kept() && form().hidden,'the kept title edit');
 check(kept().includes('Your Edit title at') && kept().includes('The title changed.'),
       'The item says that the title edit was not applied, and why.');
 check(kept().includes('Keep my title draft'),'The item keeps the words of the title edit.');
 check(dialog.open,'The dialog stays open after the editor closes.');
 check(document.activeElement===dialog.querySelector('[data-edit-title]'),'Focus returns to Edit title.');
 check(reads===1 && title()==='Read the new title' && dialog.querySelector('h2').textContent.endsWith(title()),
       'One refresh applies the current title to the row and dialog.');
""")
            self.assertEqual(list_records.load(MORTY.id, target.id).title, 'Read the new title')
            self.check_studio_linked_changes(r"""
 const item=()=>dialog.querySelector('[data-list-item]');
 const form=()=>item().querySelector('[data-title-editor]');
 item().querySelector('[data-edit-title]').click();
 form().elements.title.value='Keep my title draft';
 form().querySelector('button[type="submit"]').click();
 await ready(()=>form().hidden && item().querySelector('[data-label="Item"] strong').textContent==='Keep my title draft',
             'the saved title');
""")
        self.assertEqual(list_records.load(MORTY.id, target.id).title, 'Keep my title draft')

        with self.subTest(title="a newer title names a different picture"):
            first, second = self.register_picture_links("First picture", "Second picture")
            item = self.add(f"Check {first}")
            fields = self.fields(item, "edit-title", words=json.dumps([item.title, "Keep my draft"]))
            current = the_list.update(MORTY.id, item.id, {"title": f"Check {second}"}, source="morty")
            with self.assertRaisesRegex(list_records.ListError, "The title changed"):
                _ = list_page.save_action(self.root / "reviews", urlencode(fields))
            self.assertEqual(list_records.load(MORTY.id, item.id), current)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_after_a_refused_mark_read(self) -> None:
        target = self.answered_list_question()
        source = self.add("Check the linked Question")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, page, status, _deliveries):
            self.seed_linked_change_question(page, status)
            self.check_studio_linked_changes("await openRow(row(1)); await openChange(1);")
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
 const kept=()=>overlay()?.querySelector('.unapplied-save')?.textContent ?? '';
 read().focus();read().click();
 await ready(()=>kept().includes('A new answer arrived'),'the reason of the kept read');
 check(dialog.open && overlay().dataset.state==='Answered','The first press leaves the Question open.');
 await ready(()=>overlay()?.querySelector('[data-change-exchange]')?.textContent.includes('The window stays open.'),
             'the new answer in the same dialog');
 check(kept().includes('Your Mark read at') && kept().includes('A new answer arrived'),
       'The refreshed dialog keeps the reason.');
 check(document.activeElement===read(),'Focus returns to Mark read.');
 read().click();
 await ready(()=>!dialog.open,'the closed Question');
""")
            self.assertIs(list_records.load(MORTY.id, target.id).state, list_records.ItemState.CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_refreshes_after_a_refused_verdict(self) -> None:
        target = self.add("Check the change form")
        source = self.add("Check the linked item")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (target.number,)}, source="morty")
        with self.studio_linked_changes_fixture(target) as (_, _page, _status, _deliveries):
            self.ask_first_linked_change_question()
            self.check_studio_linked_changes(r"""
 row(1).querySelector('.list-toggle').click();
 await openRow(row(2));
 await openLinked(2);
 const card=dialog.querySelector('[data-studio-change="sdlc/C1"]');
 if(!card.querySelector('details').open) card.querySelector('summary').click();
 await ready(()=>card.querySelector('[data-change-exchange]'),'the question in the dialog');
""")
            self.reply_to_work_question(target, 'C1', 'The window stays open.')
            self.check_studio_linked_changes(r"""
 const card=dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const words=card.querySelector('[data-review-form]').elements.feedback;
 words.value='The desktop layout fits.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
 card.querySelector('[data-change-verdict="works"]').focus();
""")
            self.title_key(self.chrome(), "Enter")
            self.check_studio_linked_changes(r"""
 const card=()=>dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const works=()=>card().querySelector('[data-change-verdict="works"]');
 const kept=()=>dialog.querySelector('[data-list-item] .unapplied-save')?.textContent ?? '';
 await ready(()=>kept().includes('This change changed'),'the kept verdict');
 await ready(()=>card().querySelector('[data-change-exchange]')?.textContent.includes('The window stays open.'),
             'the refreshed answer');
 check(dialog.open && card().querySelector('details').open,'The dialog and change stay open.');
 check(kept().includes('Your Works at') && kept().includes('The desktop layout fits.'),
       'The item names the verdict that was not applied and keeps its words.');
 check(works().getAttribute('aria-pressed')!=='true','The verdict of the old form is not applied.');
 check(document.activeElement===works(),'The refreshed change keeps focus on Works.');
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
    def test_check_request_gives_the_other_open_change_its_new_recipients(self) -> None:
        """The page shows the new recipients after the save, with no reload. The first "Does not work" press is then saved."""
        with self.studio_linked_changes_fixture() as (item, _page, _status, _deliveries):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(1);
 await openChange(2);
 const receivers=()=>[thumb(2,'not works'),button(2,'not works')].map(control=>control?.dataset.sendReceiver);
 const words=()=>button(2,'feedback').form.elements.feedback;
 const [before]=receivers();
 words().value='Keep the recipients visible.';
 words().dispatchEvent(new Event('input',{bubbles:true}));
 press(1,'validate','Check the filters.');
 await ready(()=>receivers().every(name=>name && name!==before),'the new recipients of C2');
 check(words().value==='Keep the recipients visible.','The refreshed form keeps the typed words.');
 thumb(2,'not works').click();
 await ready(()=>thumb(2,'not works').getAttribute('aria-pressed')==='true' && !thumb(2,'not works').disabled,'the saved fault');
 check(!document.querySelector('.unapplied-save'),'The first press is applied.');
""")
            self.assertEqual(list_records.load(MORTY.id, item.id).owner, OWNER.id)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_linked_item_dialog_updates_row_and_detail_after_a_fault(self) -> None:
        target = self.add("Check the saved state", list_records.ItemState.DELIVERED, owner=OTHER.id)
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
            self.reply_to_work_question(target, 'C1', 'The window stays open.')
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
        target = self.add("Check the change answers", list_records.ItemState.NEW)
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
            _ = the_list.update(MORTY.id, target.id, {'state': list_records.ItemState.WORKING}, source='morty')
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
        delivered = threading.Event()
        with self.studio_linked_changes_fixture(target, delivery_finished=delivered) as (_, page, status, _deliveries):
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
            self.assertTrue(delivered.wait(TEST_HANG_GUARD_SECS), 'The validation request did not finish delivery.')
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

            saved = list_records.load(MORTY.id, item.id)
            self.assertIs(saved.state, list_records.ItemState.WORKING)
            self.assertEqual([(event.evidence_key, event.words) for entry in saved.log
                              if isinstance(event := entry.what, list_records.ChangeVerdict)], [(key, words)])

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
                    _ = the_list.update(MORTY.id, item.id, {'state': list_records.ItemState.DELIVERED}, source=OTHER.name)
                fields = form()
                result = review_page.submit_linked_change(status.root, browser, fields, status)
                delivery = result.delivery
                assert isinstance(delivery, (change_page.MessageDelivery, change_page.NoMessageDelivery))
                _ = change_page.deliver_with_outcome(change_page.finish_verdict_cleanup(delivery, status), status)
                self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)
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

    def investigation_detail(self, *titles: str, closed: bool = True, other_link: str = "",
                             missing: bool = False, answer: str = "") -> str:
        reports = [investigation.write_record(OWNER.id, title, "What happened?" if index == 0 else "Which worker ran?",
                                              waiting_why="Work continues.")
                   for index, title in enumerate(titles)]
        if answer:
            _ = investigation.answer(OWNER.id, reports[0].id, answer)
        keys = [review_items.investigation_record_key(report) for report in reports]
        if missing:
            keys.append(f"investigation/{OWNER.id}/I999")
        urls = ["/console/review.html?show=all#show=open&" + urlencode({"jump": key}) for key in keys]
        item = self.add("Check the result", evidence=" ".join([*urls, other_link]).strip())
        item = the_list.link(MORTY.id, item.id, keys, source="morty")
        if closed:
            item = the_list.close(MORTY.id, item.id, "The work is complete.", source="nate")
        root = self.root / "reviews"
        detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                              status=change_page.DeliveryStatus(root),
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        return detail

    def test_closed_investigation_shows_saved_text_without_review_numbers(self) -> None:
        detail = self.investigation_detail("Check the queue")
        box = detail.split('<section class="list-investigations">', 1)[1].split('</section>', 1)[0]
        self.assertIn("<h3>Investigation</h3>", box)
        self.assertIn("<details><summary>", box)
        self.assertIn("Check the queue", box)
        self.assertIn(">Open</span>", box)
        self.assertIn("What happened?", box)
        self.assertNotIn("<form", box)
        self.assertNotIn("<h3>Links</h3>", detail)
        # The template keeps the controls for unsent words. The page does not show it.
        shown = detail.split("<template data-draft-controls>", 1)[0]
        self.assertNotRegex(re.sub("<[^>]+>", "", shown), r"[ICPQE]\d+")
        self.assertIn("This item is closed.", detail)

    def test_two_closed_investigations_share_one_box(self) -> None:
        detail = self.investigation_detail("First question", "Second question", answer="The queue stopped.")
        self.assertIn("The queue stopped.", detail)
        self.assertIn(">Answer ready</span>", detail)
        self.assertIn(">Open</span>", detail)
        self.assertEqual(detail.count("<h3>Investigation</h3>"), 1)
        self.assertEqual(detail.count('class="investigation-state"'), 2)
        self.assertLess(detail.index("First question"), detail.index("Second question"))
        first, second = detail.split('<section class="list-investigations">')[1].split("</section>")[0].split("</li>")[:2]
        self.assertIn("The queue stopped.", first)
        self.assertNotIn("Which worker ran?", first)
        self.assertIn("Which worker ran?", second)
        self.assertNotIn("The queue stopped.", second)

    def test_closed_investigation_keeps_other_links(self) -> None:
        detail = self.investigation_detail("Check the queue", other_link="https://example.invalid/report")
        links = detail.split("<h3>Links</h3>", 1)[1].split("</section>", 1)[0]
        self.assertIn("https://example.invalid/report", links)
        self.assertNotIn("Review item", links)

    def test_missing_investigation_keeps_the_plain_link(self) -> None:
        detail = self.investigation_detail(missing=True)
        self.assertNotIn("<h3>Investigation</h3>", detail)
        self.assertIn("Review item", detail)
        self.assertIn("%2FI999", detail)

    def test_open_item_keeps_the_investigation_link(self) -> None:
        detail = self.investigation_detail("Check the queue", closed=False)
        self.assertNotIn("<h3>Investigation</h3>", detail)
        self.assertIn("<h3>Links</h3>", detail)
        self.assertIn("Review item", detail)

    def closed_item_with_changes(self) -> tuple[list_records.ListItem, change_page.ReviewPage, change_page.DeliveryStatus]:
        item, page, status = self.linked_change_records()
        self.move_linked_changes(item, page)
        # Older items can still have open changes after the item closes.
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, state=list_records.ItemState.CLOSED, closed=NOW, closing_words="The work is complete.", closed_by="nate"))
        return list_records.load(MORTY.id, item.id), page, status

    def test_a_closed_item_shows_its_changes_with_the_verdict_buttons(self) -> None:
        closed, _, status = self.closed_item_with_changes()
        entry = list_page.ListRecord(MORTY.id, closed)
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 0 of 5 closed', detail)
        markup = detail.split('data-studio-change="sdlc/C1"', 1)[1].split('</li>', 1)[0]
        self.assertIn('data-change-verdict', markup)
        card = list_page.linked_change_card(status.root, f"{MORTY.id}/{closed.id}", "sdlc/C1")
        self.assertIn("Open the console and check the window.", card)
        for label in ("Works", "Does not work", "Ask showrunner to check", "Send feedback", "Ask question"):
            self.assertIn(label, card)

    def test_works_keeps_the_item_closed(self) -> None:
        item, _, status = self.closed_item_with_changes()
        _ = self.press_change(item, status, 1, "works", "")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(change_review.current_verdict(item_changes.cells(saved, "sdlc/C1")).words, "works")
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual((saved.closed, saved.closing_words, saved.closed_by), (item.closed, item.closing_words, item.closed_by))

    def test_fault_returns_the_closed_item_to_working(self) -> None:
        item, _, status = self.closed_item_with_changes()
        before = set(the_list.change_item_records())
        words = "The filters reset."
        delivery = self.press_change(item, status, 1, "not works", words).delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
            change_page.deliver(delivery, status)
        self.assertCountEqual([call.args[0] for call in send.call_args_list], [item.owner, item.producer])
        for call in send.call_args_list:
            self.assertIn(words, cast(str, call.args[2]))
        self.assertEqual(set(the_list.change_item_records()), before)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertEqual((saved.closed, saved.closing_words, saved.closed_by), (list_records.NoTimestamp.UNSET, "", ""))
        self.assertEqual(change_review.current_verdict(item_changes.cells(saved, "sdlc/C1")).words, "not works: " + words)
        self.assertEqual([(event.evidence_key, event.words) for entry in saved.log
                          if isinstance(event := entry.what, list_records.ChangeVerdict)], [("sdlc/C1", words)])

    def test_verdict_after_a_check_on_a_closed_item(self) -> None:
        item, page, status = self.closed_item_with_changes()
        for number, outcome in ((3, "validate"), (1, "works"), (2, "not works")):
            with self.subTest(outcome=outcome):
                row = f"C{number}"
                feedback = "" if outcome == "validate" else "Check the filters."
                self.save_linked_change_request(item, status, row, "validate", feedback)
                validation = status.slots(page, row).validation
                assert isinstance(validation, change_page.ValidationRequested)
                result = change_review.save_verdict(page.review_list, row, "not works: The filters reset.",
                                                    page.production, validation_id=validation.attempt)
                self.assertIsInstance(result, change_review.VerdictSaved)
                self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)
                if outcome == "validate":
                    request, = the_list.records(MORTY.id)
                    assert isinstance(request.report, list_records.ListReport)
                    self.assertEqual(request.report.words, "Explain why a recipient is selected")
                    words = "Check the filters again."
                    delivery = self.press_change(item, status, number, outcome, words).delivery
                    assert isinstance(delivery, change_page.MessageDelivery)
                    self.assertNotEqual(delivery.attempt, validation.attempt)
                    with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as send:
                        change_page.deliver(delivery, status)
                    self.assertEqual([call.args[0] for call in send.call_args_list], [OWNER.id])
                    self.assertIn(words, cast(str, send.call_args.args[2]))
                    items = the_list.records(MORTY.id, include_closed=True)
                    self.assertCountEqual([entry.id for entry in items], [item.id, request.id])
                    updated, = the_list.records(MORTY.id)
                    self.assertEqual(updated.id, request.id)
                    assert isinstance(updated.report, list_records.ListReport)
                    self.assertEqual(updated.report.words, words)
                    continue
                _ = self.press_change(item, status, number, outcome, "")
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(change_review.current_verdict(item_changes.cells(saved, "sdlc/" + row)).words, outcome)

    def test_interrupted_fault_keeps_a_later_next_step(self) -> None:
        item, page, status = self.linked_change_records()
        self.move_linked_changes(item, page)
        with patch.object(the_list, "apply_linked_change_fault"):
            delivery = self.press_change(item, status, 1, "not works", "The filter resets.").delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        cleanup = delivery.scratch_cleanup
        assert isinstance(cleanup, change_review.PendingVerdictCleanup)
        step = "Check the filter on both pages."
        _ = the_list.update(MORTY.id, item.id, {"next_step": step}, source=OTHER.name)
        change_page.apply_saved_linked_verdict(change_review.PendingVerdictCleanup.load(cleanup.intent), status)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.next_step), (list_records.ItemState.WORKING, step))

    def test_feedback_preserves_the_reason_for_the_blocked_mark(self) -> None:
        first = self.add("Prepare the filters")
        marks = frozenset({list_records.ItemMark.NEEDS_ME, list_records.ItemMark.BLOCKED})
        target = self.add("Check the filters", marks=marks, owner=OTHER.id)
        link = list_records.ItemDependency(first.number, list_records.AFTER_CONDITION)
        item = the_list.update(MORTY.id, target.id, {"blocked_by": (link,)}, source="nate")
        _, page, status = self.linked_change_records(item)
        self.move_linked_changes(item, page)
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        _ = self.press_change(item, status, 1, "feedback", "Keep both filters.")
        self.assertEqual(list_records.load(MORTY.id, item.id).marks, {list_records.ItemMark.BLOCKED})
        with patch.object(the_list, "deliver_start_notice"):
            _ = the_list.close(MORTY.id, first.id, "The filters are ready.", source="nate")
        self.assertNotIn(list_records.ItemMark.BLOCKED, list_records.load(MORTY.id, item.id).marks)

    def test_interrupted_fault_keeps_a_later_close(self) -> None:
        item, page, status = self.linked_change_records()
        self.move_linked_changes(item, page)
        with patch.object(the_list, "apply_linked_change_fault"):
            delivery = self.press_change(item, status, 1, "not works", "The filter resets.").delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        cleanup = delivery.scratch_cleanup
        assert isinstance(cleanup, change_review.PendingVerdictCleanup)
        with patch.object(change_review, "finish_close_verdicts"):
            closed = the_list.close(MORTY.id, item.id, "I no longer need this filter.", source="nate")
        recovered = change_review.PendingVerdictCleanup.load(cleanup.intent)
        change_page.apply_saved_linked_verdict(recovered, status)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual((saved.closed, saved.closing_words, saved.closed_by), (closed.closed, closed.closing_words, closed.closed_by))
        self.assertIn("change-verdict:" + delivery.attempt, [e.what.request for e in saved.log
                                                           if isinstance(e.what, list_records.PageRequest)])
        change_page.apply_saved_linked_verdict(recovered, status)
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_interrupted_table_verdict_keeps_a_later_close(self) -> None:
        item, _, status = self.linked_change_records()
        self.assertFalse(item_changes.moved())
        with patch.object(change_review, "_commit"), patch.object(the_list, "apply_linked_change_fault"):
            delivery = self.press_change(item, status, 1, "not works", "The filter resets.").delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        cleanup = delivery.scratch_cleanup
        assert isinstance(cleanup, change_review.PendingVerdictCleanup)
        with (patch.object(the_list, "now", return_value=datetime.now(UTC) + timedelta(minutes=1)),
              patch.object(change_review, "finish_close_verdicts")):
            closed = the_list.close(MORTY.id, item.id, "Keep this closed.", source="nate")
        change_page.apply_saved_linked_verdict(change_review.PendingVerdictCleanup.load(cleanup.intent), status)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual(saved.closing_words, closed.closing_words)
        self.assertIn("change-verdict:" + delivery.attempt, [e.what.request for e in saved.log
                                                           if isinstance(e.what, list_records.PageRequest)])

    def backfill_change(self, page: change_page.ReviewPage, row: str) -> None:
        earlier = merge_records.EARLIER_VERDICT
        with patch.object(change_review, "_commit"):
            _ = change_review.record_verdict(page.review_list, row, earlier, NOW.date(), page.production)
            change_review.record_review_log(page.review_list, row, f"closed: {earlier}", page.production,
                                            who=change_review.BACKFILL_CLOSER)

    def closed_backfill(self, prompt: list_records.ListItem | None = None
                        ) -> tuple[list_records.ListItem, change_page.ReviewPage, change_page.DeliveryStatus]:
        item, page, status = self.linked_change_records(prompt)
        self.backfill_change(page, "C1")
        self.move_linked_changes(item, page)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, state=list_records.ItemState.CLOSED, closed=NOW - timedelta(minutes=1),
            closing_words="Finished.", closed_by="nate"))
        return list_records.load(MORTY.id, item.id), page, status

    def ask_about_backfill(self, item: list_records.ListItem, status: change_page.DeliveryStatus) -> list_records.ListItem:
        delivery = self.press_change(item, status, 1, "question", "Which filter?").delivery
        assert isinstance(delivery, change_page.MessageDelivery)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.deliver(delivery, status)
        send.assert_called_once()
        return list_records.load(MORTY.id, item.id)

    def closed_filter_report(self) -> tuple[list_records.ListItem, change_page.DeliveryStatus, datetime]:
        item, page, status = self.closed_backfill(self.file_repaired_report("Fix the filter"))
        closed = NOW - timedelta(hours=1)
        event = list_records.ItemChange(closed, list_records.FieldChange("Closed", {"closing_words": "Finished."}), "nate")
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, closed=closed, log=(*current.log, event)))
        return list_records.load(MORTY.id, item.id), status, closed

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_closed_report_follows_another_window(self) -> None:
        item, status, _ = self.closed_filter_report()
        source = self.add("Check the linked report")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
        script = list_page.SCRIPT.replace("restorePictureDeletes();",
            "restorePictureDeletes(); window.fixtureRefreshList=()=>pageRefresh.refresh(true);", 1)
        with (patch.object(list_page, "SCRIPT", script), self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all")
            self.check_studio_linked_changes(r"""
 await ready(()=>row(1) && row(2),'both rows');
 await openRow(row(2));
 const overlay=await openLinked(2);
 check(overlay.querySelector('[data-closed-note]').textContent.startsWith('This item is closed.'),'Initial Closed note');
 await openChange(2);
 const words=change(2).querySelector('[data-review-form]').elements.feedback;
 words.value='Keep this draft.';
 words.dispatchEvent(new Event('input',{bubbles:true}));
""")
            asked = self.ask_about_backfill(item, status)
            self.check_studio_linked_changes(r"""
 const overlay=await readyLinkedItem();
 await refreshList();
 check(overlay.querySelector('[data-closed-note]').textContent.startsWith('This item was closed and has an open question.'),
       'The remote question changes the note.');
 const stamp=item=>item.querySelector('[data-list-state-time] time')?.dateTime;
 check(stamp(overlay)==='2026-11-16T18:00:00+00:00' && stamp(row(1))===stamp(overlay),'Question time');
 check(change(2).querySelector('[data-review-form]').elements.feedback.value==='Keep this draft.','The draft stays.');
""")
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                self.reply_to_work_question(asked, "C1", "Use blue.")
            self.check_studio_linked_changes(r"""
 const overlay=await readyLinkedItem();
 await refreshList();
 const stamp=item=>item.querySelector('[data-list-state-time] time')?.dateTime;
 check(overlay.dataset.replyChip==='answered','The answer arrives.');
 check(stamp(overlay)==='2026-11-16T18:02:00+00:00' && stamp(row(1))===stamp(overlay),'Answer time');
 overlay.querySelector('[data-feedback-form] [value="read"]').click();
 await ready(()=>stamp(overlay)==='2026-11-16T17:00:00+00:00' && stamp(row(1))===stamp(overlay),'original close time');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_closed_report_shows_the_saved_question_time(self) -> None:
        item, _, _ = self.closed_filter_report()
        source = self.add("Check the linked report")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (item.number,)}, source="morty")
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all")
            self.check_studio_linked_changes(r"""
 await ready(()=>row(1) && row(2),'both rows');
 await openRow(row(2));
 const overlay=await openLinked(2);
 await openChange(1);
 press(1,'question','Which width?');
 await ready(()=>overlay.dataset.replyChip==='answering','the saved question');
 const stamp=item=>item.querySelector('[data-list-state-time] time')?.dateTime;
 check(stamp(overlay)==='2026-11-16T18:00:00+00:00' && stamp(row(1))===stamp(overlay),'Saved question time');
""")

            self.reply_to_work_question(item, "C1", "Use the wide column.")
            self.check_studio_linked_changes(r"""
 const overlay=await readyLinkedItem();
 turn();
 await ready(()=>overlay.dataset.replyChip==='answered','the answer in the same dialog');
 check(recordDetails(overlay).querySelector('[data-closed-note]').textContent.startsWith('This item was closed and has a new answer.'),
       'The dialog shows the new answer note.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refused_question_keeps_the_unread_answer_note(self) -> None:
        item, _, status = self.closed_backfill()
        asked = self.ask_about_backfill(item, status)
        self.reply_to_work_question(asked, "C1", "Use blue.")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.check_studio_linked_changes(r"""
 const detail=await openRow(row(1));
 await openChange(2);
 const note=()=>detail.querySelector('[data-closed-note]').textContent;
 const before=note();
 check(before.startsWith('This item was closed and has a new answer.'),'The answer starts unread.');
 const post=window.fetch;
 window.fetch=(url,options)=>url==='/console/studio/card' && options?.method==='POST'
  ? Promise.resolve(Response.json({reason:'The change changed.'},{status:400})) : post(url,options);
 try{
  press(2,'question','Which width?');
  check(note().startsWith('This item was closed and has an open question.'),'The press changes the note.');
  await ready(()=>change(2).querySelector('[data-change-notice]').textContent==='The change changed.','the refusal');
  check(row(1).dataset.replyChip==='answered' && note()===before,'The refusal restores the unread answer note.');
 }finally{window.fetch=post;}
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_linked_report_keeps_the_time_of_its_state(self) -> None:
        report = self.file_repaired_report("Fix the filter")
        working = the_list.check_report(MORTY.id, report.id, list_records.ReportVerdict.NOT_FIXED, "The filter resets.",
                                        request="not-fixed", revision=report.repair_revision)
        source = self.add("Check the linked report")
        _ = the_list.update(MORTY.id, source.id, {"related_to": (report.number,)}, source="morty")
        with self.studio_linked_changes_fixture(working):
            self.check_studio_linked_changes(r"""
 await openRow(row(2));
 const overlay=await openLinked(2);
 check(overlay.dataset.state==='Working','The report starts in Working.');
""")
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=10)):
                _ = the_list.update(MORTY.id, report.id, {"state": list_records.ItemState.DELIVERED,
                                    "next_step": report.next_step}, source="dwight")
            self.check_studio_linked_changes(r"""
 const overlay=await readyLinkedItem();
 const stamp=item=>item.querySelector('[data-list-state-time] time').dateTime;
 const before=stamp(overlay);
 await refreshList();
 for(const item of [overlay,row(1)]){
  check(item.dataset.state==='Working' ? stamp(item)===before :
        item.dataset.state==='Delivered' && stamp(item)==='2026-11-16T18:10:00+00:00','Since matches the state.');
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_closed_note_follows_the_change(self) -> None:
        item, _, _ = self.closed_backfill()
        with (patch.object(settings_page, "studio_shows_closed", return_value=True),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all")
            self.check_studio_linked_changes(r"""
 await ready(()=>row(1),'the Closed row');
 await openRow(row(1));
 await openChange(1);
 press(1,'question','Which filters reset?');
 const note=()=>recordDetails(row(1)).querySelector('[data-closed-note]')?.textContent;
 check(note()?.startsWith('This item was closed and has an open question.'),'The press changes the note.');
 const later=[];
 const watch=new MutationObserver(()=>later.push(note()));
 watch.observe(row(1),{subtree:true,childList:true,characterData:true});
 await ready(()=>row(1).dataset.replyChip==='answering','the waiting row');
 watch.disconnect();
 check(!later.some(text=>text?.startsWith('This item is closed.')),'The save keeps the note until the row arrives.');
 check(note()?.startsWith('This item was closed and has an open question.'),'The saved question keeps the note.');
""")
            self.reply_to_work_question(item, "C1", "The blue filter.")
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>row(1).dataset.replyChip==='answered','the new answer');
 const note=()=>recordDetails(row(1)).querySelector('[data-closed-note]')?.textContent;
 await ready(()=>note()?.startsWith('This item was closed and has a new answer.'),'the answer note');
 itemRead().click();
 await ready(()=>note()?.startsWith('This item is closed.'),'the original note');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_closed_change_waits_until_read(self) -> None:
        item, _, status = self.closed_backfill()
        _ = self.ask_about_backfill(item, status)
        with patch.object(settings_page, "studio_shows_closed", return_value=False), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 check(!document.querySelector('#filter-show-closed'),'Show Closed is off.');
 check(!row(1).hidden && row(1).dataset.replyChip==='answering','The waiting row is visible.');
 check(document.querySelector('#filter-show-answering')?.dataset.filterCount==='1','The waiting chip counts the row.');
""")
            self.reply_to_work_question(item, "C1", "Use the blue filter.")
            self.reload_studio()
            self.check_studio_linked_changes(r"""
 check(!row(1).hidden && row(1).dataset.replyChip==='answered','The answer is visible.');
 const detail=await openRow(row(1));
 check(detail.textContent.includes('Use the blue filter.'),'The detail shows the answer.');
 itemRead().click();
 await ready(()=>!row(1) || row(1).dataset.unreadAnswer==='false','Mark read');
""")
            self.reload_studio()
            self.studio_review_check("check(!row(1) || row(1).hidden,'The read row is hidden.');")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertFalse(list_records.unread_answer_ids(saved))

    def test_closed_question_with_an_earlier_answer_shows_the_new_answer(self) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/checked.md",
            "initial", list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW - timedelta(hours=2),
            OWNER.id, list_exchange.Nate.USER, list_exchange.ExchangeAnswer(
                "Use 800 pixels.", NOW - timedelta(hours=1), list_exchange.AnswerRead.NOT_TRACKED))
        item, page, status = self.closed_backfill(self.file_filter_prompt(prompt))
        first = list_exchange.Message("initial", OWNER.id, prompt.question, prompt.asked_at)
        reply = list_exchange.Message("reply", list_exchange.Nate.USER, "Use 800 pixels.", NOW - timedelta(hours=1),
                                      first.id, action=list_exchange.ConversationAction.REPLY)
        thread = list_exchange.Conversation(list_exchange.ConversationOrigin.TO_NATE, first.id,
                                            list_exchange.ConversationTurn.CLOSED, (first, reply))
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, conversation=thread))
        _ = self.ask_about_backfill(item, status)
        self.reply_to_work_question(item, "C1", "Use the blue filter.")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertTrue(list_records.unread_answer_ids(saved))
        state = list_page.action_state(MORTY.id, saved, status=status, include_detail=True, read_closed_detail=True)
        self.assertEqual(state["reply_chip"], "answered")
        self.assertIn("Use the blue filter.", state.get("detail_html", ""))

        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        self.check_fault_state_word(saved, status, 1, "Working")
        reopened = list_records.load(MORTY.id, item.id)
        self.assertFalse(the_list.needs_nate(reopened, staff.snapshot(), parked=False, asked_after_park=False))

    def test_refusal_after_a_cancelled_prompt_needs_nate(self) -> None:
        prompt, item, page, _ = self.closed_filter_prompt()
        assert item.conversation is not None
        thread = replace(item.conversation, turn=list_exchange.ConversationTurn.NATE)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, state=list_records.ItemState.WORKING, conversation=thread, closed=list_records.NoTimestamp.UNSET,
            closing_words="", closed_by=""))
        current = replace(prompt, exchange_id=update_registration.staff_question_episode_id("second"),
                          question="Which file?", answer=list_exchange.QuestionWithoutAnswer.OPEN)
        saved = the_list.project_question_migration(list_records.load(MORTY.id, item.id),
            (list_exchange.FiledExchange.from_exchange(current),), model=list_settings.Model.NEW)
        self.assertIn(list_records.ItemMark.NEEDS_ME, saved.marks)
        self.assertTrue(the_list.has_open_question_to_nate(saved))
        self.assertTrue(the_list.needs_nate(saved, staff.snapshot(), parked=False, asked_after_park=False))

    def test_closed_change_preserves_an_answer_without_a_sender(self) -> None:
        item, page, status = self.closed_backfill()
        old = question_record.Question("Q1", (NOW - timedelta(hours=2)).isoformat(), "Old question?",
            answer=question_record.Answer("The old answer.", (NOW - timedelta(hours=1)).isoformat()))
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, questions=(old,), conversation=None))
        saved = self.ask_about_backfill(item, status)
        self.assertEqual(saved.questions[0], old)
        self.assertEqual(the_list.open_question_ids(saved), {"Q2"})
        assert saved.conversation is not None
        self.assertEqual([message.id for message in saved.conversation.messages], ["Q2"])

    def test_feedback_keeps_the_other_change_waiting(self) -> None:
        item, _, status = self.closed_backfill()
        asked = self.ask_about_backfill(item, status)
        before = list_page.question_answering_note(list_page.ListRecord(MORTY.id, asked), staff_names.read())
        self.assertIn(OWNER.name, before)
        _ = self.press_change(item, status, 2, "feedback", "Keep the filter.")
        row = next(row for row in the_list.list_projections().rows if row.studio.display.id == item.id)
        self.assertTrue(the_list.has_open_question(row.studio.display))
        markup = list_page.render(status.root, status=status, rows_from=list_page.StudioRows.PUBLISHED).decode()
        self.assertIn('data-reply-chip="answering"', markup)
        self.assertIn(before, markup)

    def test_closed_change_keeps_the_answer_after_a_clock_correction(self) -> None:
        item, page, status = self.closed_backfill()
        close = list_records.ItemChange(NOW, list_records.FieldChange("Closed", {"closing_words": "Finished."}), "nate")
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, closed=NOW, log=(*current.log, close)))
        with patch.object(the_list, "now", return_value=NOW - timedelta(seconds=2)):
            first = self.ask_about_backfill(item, status)
        supplied = NOW - timedelta(seconds=1)
        with patch.object(the_list, "now", return_value=supplied), patch.object(question_answers, "datetime", Mock(now=Mock(return_value=supplied))):
            self.reply_to_work_question(first, "C1", "Use blue.")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.questions[0].answer, question_record.Answer("Use blue.", supplied.isoformat()))
        self.assertIn("Q1", list_records.unread_answer_ids(saved))
        self.assertGreaterEqual(saved.log[-1].time, datetime.fromisoformat(first.questions[0].asked_at))

    def save_owner_answer(self, identity: str, question: str) -> None:
        with patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", identity, "--keeper", MORTY.id,
                                            "--question", question, "--text", "The old answer."]), 0)

    def test_works_keeps_a_late_answer_on_a_delivered_enhancement(self) -> None:
        report = self.file_repaired_report("Keep the filter", kind=list_records.ReportKind.ENHANCEMENT)
        item, page, status = self.linked_change_records(report)
        self.move_linked_changes(item, page)
        asked = self.ask_about_backfill(item, status)
        closed = the_list.check_report(MORTY.id, item.id, list_records.ReportVerdict.WORKS, "",
                                       request="works", revision=asked.repair_revision)
        self.answer_old_question(closed, "Q1", status)

    def test_reopened_enhancement_saves_the_late_answer_of_an_old_question(self) -> None:
        report = self.file_repaired_report("Keep the filter", kind=list_records.ReportKind.ENHANCEMENT)
        item, page, status = self.linked_change_records(report)
        self.move_linked_changes(item, page)
        old = question_record.Question("Q1", (NOW - timedelta(hours=1)).isoformat(), "Old question?", recipient=OWNER.id)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, questions=(old,), conversation=None))
        delivered = list_records.load(MORTY.id, item.id)
        _ = the_list.check_report(MORTY.id, item.id, list_records.ReportVerdict.WORKS, "",
                                  request="works", revision=delivered.repair_revision)
        self.assertFalse(the_list.has_open_question(list_records.load(MORTY.id, item.id)))
        reopened = the_list.reopen(MORTY.id, item.id, source="nate")
        self.save_owner_answer(item.id, "Q1")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, reopened.state)
        self.assertIn("Q1", list_records.unread_answer_ids(saved))
        self.assertFalse(the_list.open_question_ids(saved))
        _ = list_question_delivery.ask_work(MORTY.id, item.id, "sdlc/C9", OWNER.id, "Which width?", status)
        self.assertEqual(the_list.open_question_ids(list_records.load(MORTY.id, item.id)), {"Q2"})

    def test_reopened_item_saves_the_late_answer_of_a_question_outside_the_conversation(self) -> None:
        report = self.file_repaired_report("Keep the filter", kind=list_records.ReportKind.ENHANCEMENT)
        item, page, status = self.linked_change_records(report)
        self.move_linked_changes(item, page)
        _ = self.ask_about_backfill(item, status)
        old = question_record.Question("Q9", (NOW - timedelta(hours=1)).isoformat(), "Old question?", recipient=OWNER.id)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, questions=(*current.questions, old)))
        delivered = list_records.load(MORTY.id, item.id)
        closed = the_list.check_report(MORTY.id, item.id, list_records.ReportVerdict.WORKS, "",
                                       request="works", revision=delivered.repair_revision)
        self.assertFalse(the_list.has_open_question(closed))
        _ = the_list.reopen(MORTY.id, item.id, source="nate")
        self.save_owner_answer(item.id, "Q9")
        self.assertIn("Q9", list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    def test_reopened_bug_saves_a_new_question_after_a_late_answer(self) -> None:
        report = self.file_repaired_report("Keep the filter", kind=list_records.ReportKind.BUG)
        item, page, status = self.linked_change_records(report)
        self.move_linked_changes(item, page)
        old = question_record.Question("Q1", (NOW - timedelta(hours=1)).isoformat(), "Old question?", recipient=OWNER.id)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, questions=(old,), conversation=None))
        delivered = list_records.load(MORTY.id, item.id)
        _ = the_list.check_report(MORTY.id, item.id, list_records.ReportVerdict.WORKS, "",
                                  request="works", revision=delivered.repair_revision)
        self.save_owner_answer(item.id, "Q1")
        self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)
        _ = the_list.reopen(MORTY.id, item.id, source="nate")
        _ = list_question_delivery.ask_work(MORTY.id, item.id, "sdlc/C9", OWNER.id, "Which width?", status)
        self.assertEqual(the_list.open_question_ids(list_records.load(MORTY.id, item.id)), {"Q2"})

    def test_closed_native_reply_moves_to_answered(self) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/width", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.OPEN)
        item, page, _ = self.closed_backfill(self.file_filter_prompt(prompt))
        ask = list_exchange.Message(list_exchange.exchange_message_id(prompt), list_exchange.Nate.USER,
                                    prompt.question, NOW, recipient=OWNER.id)
        thread = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, ask.id,
                                            list_exchange.ConversationTurn.CLOSED, (ask,))
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, conversation=thread))
        saved = the_list.save_message(MORTY.id, item.id, sender=OWNER.id, action=list_exchange.ConversationAction.REPLY,
                                      words="Use 800 pixels.", request="native", reply_to=ask.id)
        assert saved is not None
        self.assertIs(saved.item.state, list_records.ItemState.ANSWERED)

    def test_registered_closed_question_waits_for_the_owner_before_the_list(self) -> None:
        self.check_question_waits_for_the_owner(2)

    def test_question_that_reopens_a_checked_change_waits_for_the_owner_before_the_list(self) -> None:
        self.check_question_waits_for_the_owner(1)

    def check_question_waits_for_the_owner(self, number: int) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/width", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which width?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.QuestionWithoutAnswer.CLOSED)
        item, page, status = self.closed_backfill(self.file_filter_prompt(prompt))
        ask = list_exchange.Message(list_exchange.exchange_message_id(prompt), list_exchange.Nate.USER,
                                    prompt.question, NOW, recipient=OWNER.id)
        thread = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, ask.id,
                                            list_exchange.ConversationTurn.CLOSED, (ask,), frozenset({ask.id}))
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, conversation=thread))
        store = list_records.item_store(MORTY.id)
        record = update_registration.QuestionRecord(store.path(item.id), OWNER.id, OTHER.id,
            {"since": NOW.strftime("%Y-%m-%dT%H:%M"), "text": prompt.question}, "open")
        fields, body = store.read(item.id)
        fields["question_registration"] = update_registration.question_metadata(record)
        store.write(item.id, fields, body)
        path = update_registration.outstanding_path_for_owner(record.owner).with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        flock = fcntl.flock
        with path.open("a") as holder:
            flock(holder, fcntl.LOCK_EX)

            def release_on_wait(stream: io.IOBase | int, flags: int) -> None:
                fd = stream if isinstance(stream, int) else stream.fileno()
                if os.path.samestat(os.fstat(fd), path.stat()) and flags == fcntl.LOCK_EX:
                    self.assertFalse(record_store.holds_list_lock())
                    flock(holder, fcntl.LOCK_UN)
                flock(fd, flags)

            with (patch.object(fcntl, "flock", side_effect=release_on_wait),
                  patch.object(change_review, "_caller_name", return_value="nate")):
                delivery = self.press_change(item, status, number, "question", "Which filter?").delivery
            assert isinstance(delivery, change_page.PageQuestionSend)
            assert isinstance(delivery.job, change_page.QuestionJob)
            delivery.job.release()
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual(self.open_work_question(saved, f"C{number}").words, "Which filter?")

    def test_ended_question_requires_its_answerer(self) -> None:
        prompt, item, page, _ = self.closed_filter_prompt()
        path = list_records.item_store(MORTY.id).path(item.id)
        record = update_registration.QuestionRecord(path, OTHER.id, OWNER.id,
            {"since": NOW.strftime("%Y-%m-%dT%H:%M"), "text": prompt.question}, "open")
        old = question_record.Question("Q1", NOW.isoformat(), "Which width?", recipient=OWNER.id)
        ask = list_exchange.Message("Q1", list_exchange.Nate.USER, old.words, NOW, local_question="Q1", recipient=OWNER.id)
        assert item.conversation is not None
        thread = replace(item.conversation, messages=(*item.conversation.messages, ask),
                         cancelled=item.conversation.cancelled | {ask.id})
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, conversation=thread, questions=(old,)))
        store = list_records.item_store(MORTY.id)
        fields, body = store.read(item.id)
        fields["question_registration"] = update_registration.question_metadata(record)
        store.write(item.id, fields, body)
        origin = item.native_question
        assert isinstance(origin, list_records.NativeQuestionItem)
        with self.subTest(path="registered"), self.assertRaises(question_record.AnswerRefused):
            _ = the_list.save_registered_reply(record, origin, "Use blue.", old.words, ask.id, OTHER.id)
        with self.subTest(path="direct"), self.assertRaises(question_record.AnswerRefused):
            _ = the_list.save_message(MORTY.id, item.id, sender=OTHER.id, action=list_exchange.ConversationAction.REPLY,
                                      words="Use blue.", request="late", reply_to=ask.id)

    def test_closed_report_since_and_note_follow_the_answer(self) -> None:
        item, status, closed = self.closed_filter_report()

        def check(saved: list_records.ListItem, chip: str, text: str, since: datetime) -> None:
            self.assertEqual((saved.state, saved.closed, saved.closed_by, saved.closing_words),
                             (list_records.ItemState.CLOSED, closed, "nate", "Finished."))
            state = list_page.action_state(MORTY.id, saved, status=status, include_detail=True, read_closed_detail=True)
            self.assertEqual(state["reply_chip"], chip)
            detail = state.get("detail_html", "")
            self.assertIn(f"<p data-closed-note>{text} nate closed it on Nov 16 at 12:00 EST.</p>", detail)
            self.assertIn("Finished.", detail)
            self.assertIn(since.isoformat(), state.get("state_time_html", ""))
            row = next(row for row in the_list.list_projections().rows if row.studio.display.id == item.id)
            self.assertEqual(row.studio.facts["state_entered"], since.isoformat())
            markup = (list_page.render_closed_rows(status.root) if chip == "closed" else
                      list_page.render(status.root, status=status, rows_from=list_page.StudioRows.PUBLISHED))
            self.assertIn(f'data-list-state-time>Since <time datetime="{since.isoformat()}"', markup.decode())

        asked = self.ask_about_backfill(item, status)
        with self.subTest(stage="waiting"):
            check(asked, "answering", "This item was closed and has an open question.", NOW)
        answered_at = NOW + timedelta(minutes=2)
        with patch.object(the_list, "now", return_value=answered_at):
            self.reply_to_work_question(item, "C1", "Use blue.")
        with self.subTest(stage="answer"):
            check(list_records.load(MORTY.id, item.id), "answered", "This item was closed and has a new answer.", answered_at)
        with patch.object(the_list, "now", return_value=answered_at + timedelta(minutes=1)):
            read = the_list.mark_read(MORTY.id, item.id, source="nate")
        check(read, "closed", "This item is closed.", closed)

    def test_closed_change_ignores_questions_before_close(self) -> None:
        item, page, status = self.closed_backfill()
        asked = NOW - timedelta(hours=1)
        old = list_exchange.Message("Q1", list_exchange.Nate.USER, "Old request?", asked,
            request=list_question_delivery.work_request("sdlc/C2", "old"), local_question="Q1", recipient=OWNER.id)
        thread = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, old.id,
                                            list_exchange.ConversationTurn.CLOSED, (old,))
        legacy = question_record.Question("Q2", asked.isoformat(), "Legacy question?", recipient=OWNER.id)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, questions=(legacy,), conversation=thread))
        store = list_records.item_store(MORTY.id)
        before = list_records.load(MORTY.id, item.id)
        with self.subTest(stage="before"):
            self.assertFalse(the_list.has_open_question(before))
        with self.subTest(stage="reminder"):
            self.assertFalse(the_list.due_question_reminders(store, NOW + timedelta(days=1)))
        saved = self.ask_about_backfill(before, status)
        state = list_page.action_state(MORTY.id, saved, status=status, include_detail=True)
        with self.subTest(stage="new"):
            self.assertEqual(state["waiting_for_answer"], "true")
            self.assertEqual(state.get("detail_html", "").count("waiting for an answer"), 1)
            due = the_list.due_question_reminders(store, NOW + timedelta(days=1))
            self.assertEqual([q.words for _, q, _ in due], ["Which filter?"])
        self.reply_to_work_question(item, "C1", "Use the blue filter.")
        answered = list_records.load(MORTY.id, item.id)
        self.assertFalse(the_list.has_open_question(answered))
        shown = list_page.action_state(MORTY.id, answered, status=status, include_detail=True, read_closed_detail=True)
        self.assertNotIn("waiting for an answer", shown.get("detail_html", ""))
        self.assertNotIn('data-waiting-for-answer="true"', list_page.render(
            status.root, status=status, rows_from=list_page.StudioRows.PUBLISHED).decode())

        self.answer_old_question(answered, "Q1", status)

    def answer_old_question(self, item: list_records.ListItem, identity: str, status: change_page.DeliveryStatus) -> None:
        with patch.object(staff, "caller_identity", return_value=OWNER.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", item.id, "--keeper", MORTY.id,
                                            "--question", identity, "--text", "The old answer."]), 0)
        saved = list_records.load(MORTY.id, item.id)
        assert saved.conversation is not None
        self.assertNotIn(identity, saved.conversation.cancelled)
        self.assertIn(identity, list_records.unread_answer_ids(saved))
        shown = list_page.action_state(MORTY.id, saved, status=status, include_detail=True, read_closed_detail=True)
        self.assertEqual(shown["reply_chip"], "answered")
        self.assertIn("The old answer.", shown.get("detail_html", ""))

    def test_closed_change_keeps_a_legacy_question_over(self) -> None:
        item, page, status = self.closed_backfill()
        legacy = question_record.Question("Q1", (NOW - timedelta(hours=1)).isoformat(), "Old question?", recipient=OWNER.id)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, questions=(legacy,), conversation=None))
        before = list_records.load(MORTY.id, item.id)
        self.assertFalse(the_list.has_open_question(before))
        saved = self.ask_about_backfill(before, status)
        state = list_page.action_state(MORTY.id, saved, status=status, include_detail=True)
        self.assertEqual(state.get("detail_html", "").count("waiting for an answer"), 1)
        self.reply_to_work_question(item, "C1", "Use the blue filter.")
        answered = list_records.load(MORTY.id, item.id)
        assert answered.conversation is not None
        self.assertFalse(answered.conversation.waiting())
        self.assertNotIn('data-waiting-for-answer="true"', list_page.render(
            status.root, status=status, rows_from=list_page.StudioRows.PUBLISHED).decode())

        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(
            current, questions=(legacy, *current.questions)))
        _ = self.press_change(answered, status, 1, "not works", "The filter resets.")
        reopened = list_records.load(MORTY.id, item.id)
        self.assertIs(reopened.state, list_records.ItemState.WORKING)
        self.assertIn(legacy, reopened.questions)
        assert reopened.conversation is not None
        self.assertIn("Q1", reopened.conversation.cancelled)
        self.assertFalse(the_list.open_question_ids(reopened))
        self.assertFalse(the_list.has_open_question(reopened))
        self.assertFalse(the_list.due_question_reminders(list_records.item_store(MORTY.id), NOW + timedelta(days=1)))
        row = next(row for row in the_list.list_projections().rows if row.studio.display.id == item.id)
        self.assertFalse(row.studio.display.questions)
        self.assertFalse(the_list.has_open_question(row.studio.display))
        path = the_list._projection_path(list_records.folder(MORTY.id), item.id)  # pyright: ignore[reportPrivateUsage]
        data = cast(dict[str, object], json.loads(zlib.decompress(path.read_bytes())))
        data["version"] = 19
        fields = cast(dict[str, str], data["studio_fields"])
        fields["questions"] = json.dumps([question_record.stored(legacy)])
        fields["nate_waits_for_team"] = "true"
        _ = path.write_bytes(zlib.compress(json.dumps(data).encode()))
        the_list._decoded_projections.clear()  # pyright: ignore[reportPrivateUsage]
        rebuilt = next(row for row in the_list.list_projections().rows if row.studio.display.id == item.id)
        self.assertFalse(rebuilt.studio.display.questions)

    def check_busy_question(self, item: list_records.ListItem, status: change_page.DeliveryStatus) -> None:
        path = question_record.lock_path(list_records.item_store(MORTY.id).path(item.id), "Q1")
        with file_lock.exclusive(path), patch.object(the_list, "exclusive", side_effect=self.no_question_wait(path)):
            second = self.ask_about_backfill(item, status)
        self.assertEqual(the_list.open_question_ids(second), {"Q2"})
        self.assertEqual(second.questions[-1].words, "Which filter?")

    @staticmethod
    def no_question_wait(busy: Path) -> Callable[..., object]:
        def acquire(path: Path, *, wait: bool = True) -> object:
            if path == busy:
                raise AssertionError("The new question tried to lock Q1.")
            return file_lock.exclusive(path, wait=wait)
        return acquire

    def test_busy_legacy_question_allows_a_new_question(self) -> None:
        item, page, status = self.closed_backfill()
        old = question_record.Question("Q1", NOW.isoformat(), "Old question?", recipient=OWNER.id)
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, questions=(old,)))
        self.check_busy_question(item, status)

    def test_busy_question_before_close_allows_a_new_question(self) -> None:
        item, page, status = self.closed_backfill()
        old = list_exchange.Message("Q1", list_exchange.Nate.USER, "Old question?", NOW - timedelta(hours=1),
            request=list_question_delivery.work_request("sdlc/C2", "old"), local_question="Q1", recipient=OWNER.id)
        thread = list_exchange.Conversation(list_exchange.ConversationOrigin.FROM_NATE, old.id,
                                            list_exchange.ConversationTurn.CLOSED, (old,))
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, conversation=thread))
        self.check_busy_question(item, status)

    def test_busy_question_that_arrives_before_the_list_lock_allows_a_new_question(self) -> None:
        item, _, status = self.closed_backfill()
        acquire = the_list.lock_work_questions

        def insert(keeper: staff.StaffId, identity: str, ids: frozenset[str]) -> object:
            _ = the_list.save_message(keeper, identity, sender=list_exchange.Nate.USER,
                action=list_exchange.ConversationAction.ASK, words="Old question?", recipient=OWNER.id,
                request=list_question_delivery.work_request("sdlc/C2", "old"))
            return acquire(keeper, identity, ids)

        with patch.object(the_list, "lock_work_questions", side_effect=insert):
            self.check_busy_question(item, status)

    def test_question_delivery_finishes_after_the_next_question(self) -> None:
        item, _, status = self.closed_backfill()
        first = self.press_change(item, status, 1, "question", "Which filter?").delivery
        assert isinstance(first, change_page.PageQuestionSend)
        path = status.path(first.page, first.row)
        busy = question_record.lock_path(list_records.item_store(MORTY.id).path(item.id), "Q1")

        def send(*_args: object, **_kwargs: object) -> object:
            self.assertIs(change_page.read_question_attempt(path).state, delivery_state.QuestionSendState.SENDING)
            with patch.object(the_list, "exclusive", side_effect=self.no_question_wait(busy)):
                second = self.press_change(item, status, 2, "question", "Which width?").delivery
            assert isinstance(second, change_page.PageQuestionSend)
            assert isinstance(second.job, change_page.QuestionJob)
            second.job.release()
            return question_outcome()

        with (patch.object(change_page, "send_question", side_effect=send),
              patch.object(change_page, "_alert_question_failure", return_value="Test send failed.")):
            change_page.deliver(first, status)
        attempt = change_page.read_question_attempt(path)
        self.assertIs(attempt.state, delivery_state.QuestionSendState.SENT, attempt.error)
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(the_list.open_question_ids(saved), {"Q2"})
        self.assertEqual(self.open_work_question(saved, "C2").words, "Which width?")
        self.assertTrue(any(isinstance(event.what, list_records.QuestionClosed)
                            and event.what.question.question_id == "Q1" for event in saved.log))

    def test_late_reply_keeps_the_new_change_question_waiting(self) -> None:
        item, _, status = self.closed_backfill()
        with patch.object(the_list, "now", return_value=item.closed):
            first = self.ask_about_backfill(item, status)
        old, = first.questions
        store = list_records.item_store(MORTY.id)
        due = the_list.due_question_reminders(store, NOW + timedelta(days=1))
        self.assertEqual([q.question_id for _, q, _ in due], ["Q1"])

        def check_send(*_args: object, **_kwargs: object) -> None:
            with file_lock.exclusive(question_record.lock_path(store.path(item.id), "Q1"), wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)

        with (patch.object(the_list, "due_question_reminders", return_value=due),
              patch.object(the_list, "_send_assignment_notice", side_effect=check_send) as sent):
            the_list.remind_unanswered_questions(store, staff.snapshot())
        sent.assert_called_once()
        delivery = self.press_change(first, status, 1, "question", "Which width?").delivery
        with patch.object(the_list, "due_question_reminders", return_value=due), patch.object(the_list, "_send_assignment_notice") as send:
            the_list.remind_unanswered_questions(store, staff.snapshot())
        with self.subTest(stage="reminder"):
            send.assert_not_called()
        assert isinstance(delivery, change_page.MessageDelivery)
        with patch.object(change_page, "send_question", return_value=question_outcome()):
            change_page.deliver(delivery, status)
        second = list_records.load(MORTY.id, item.id)
        assert second.conversation is not None
        self.assertIn(old.question_id, second.conversation.cancelled)
        with self.subTest(stage="history"):
            log = list_page.item_log(list_page.ListRecord(MORTY.id, second), NOW, staff_names.read(), frozenset()).markup
            self.assertIn("<strong>Question</strong> ended", log)
        with file_lock.exclusive(question_record.lock_path(store.path(item.id), "Q2")):
            self.answer_old_question(second, old.question_id, status)
            saved = the_list.mark_read(MORTY.id, item.id, source="nate")
        self.assertEqual(the_list.open_question_ids(saved), {"Q2"})
        self.assertEqual(self.open_work_question(saved, "C1").words, "Which width?")

    def test_closed_change_question_waits_and_sends_once(self) -> None:
        item, page, status = self.closed_backfill()
        request = send_hold.new_hold_id()
        token = change_page.studio_request.set(request)
        try:
            delivery = self.press_change(item, status, 1, "question", "Which filter?").delivery
        finally:
            change_page.studio_request.reset(token)
        assert isinstance(delivery, change_page.MessageDelivery)
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual((saved.closed, saved.closing_words, saved.closed_by), (item.closed, item.closing_words, item.closed_by))
        holder = list_records.ScannedListRow(MORTY.id, saved)

        def receipt() -> send_hold.Receipt:
            return save_receipts.change_receipt(status.root, holder, page.review_list, "sdlc/C1", request, {"outcome": "question"})

        self.assertIsInstance(receipt(), send_hold.Partly)
        assert isinstance(delivery, change_page.PageQuestionSend)
        assert isinstance(delivery.job, change_page.QuestionJob)
        delivery.job.release()
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            with patch.object(moved_saves, "destination", return_value=holder):
                moved_saves.resume_original(status, "sdlc/C1", "", moved_saves.deliver_direct, request=request)
            list_page.recover_pending(status.root)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], OWNER.id)
        self.assertIn("Which filter?", cast(str, send.call_args.args[1]))
        self.assertIn(f"the_list.py answer {item.id} --keeper {MORTY.id} --question Q1", cast(str, send.call_args.args[1]))
        self.assertIsInstance(receipt(), send_hold.Done)
        token = change_page.studio_request.set(request)
        try:
            _ = self.press_change(saved, status, 1, "question", "Which filter?")
        finally:
            change_page.studio_request.reset(token)
        self.assertEqual(list_records.load(MORTY.id, item.id).questions, saved.questions)
        self.assertEqual(len(saved.questions), 1)
        due = the_list.due_question_reminders(list_records.item_store(MORTY.id), NOW + timedelta(days=1))
        self.assertEqual([question.words for _, question, _ in due], ["Which filter?"])
        state = list_page.action_state(MORTY.id, saved, status=status, include_detail=True)
        self.assertEqual(state["waiting_for_answer"], "true")
        self.assertIn("Which filter?", state.get("detail_html", ""))
        self.assertIn("waiting for an answer", state.get("detail_html", ""))
        self.assertIn('data-waiting-for-answer="true"', list_page.render(
            status.root, status=status, rows_from=list_page.StudioRows.PUBLISHED).decode())
        self.assertNotIn(f'data-key="{MORTY.id}/{item.id}"', list_page.render_closed_rows(status.root).decode())

    def test_linked_question_preserves_a_stopped_start(self) -> None:
        from scripts.production.test_list_questions import WORK

        item, page, status = self.linked_change_records()
        self.backfill_change(page, "C2")
        self.backfill_change(page, "C3")
        self.move_linked_changes(item, page)
        key = MORTY.id, item.id
        folder = list_records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        start = list_records.FoundWorkAnswer.START

        def withdraw(ready: threading.Event) -> None:
            with file_lock.wait_limit(5), record_store.list_destination_lock():
                ready.set()
                with change_review.review_delivery_lock(status.root):
                    pass

        for number, case in enumerate(("delivered", "closed", "reopened"), 1):
            with self.subTest(case=case):
                if case == "reopened":
                    _ = the_list.reopen(*key, source="nate")
                question = the_list.found_work(*key, OTHER, WORK, request=f"ask-{case}")
                claim = folder / f".found-work-{item.id}-{question.question_id}"
                # A close finishes open answers. Only the cleanup can still be pending.
                if case == "closed":
                    unlink = Path.unlink

                    def stop_cleanup(path: Path, missing_ok: bool = False) -> None:
                        if path == claim:
                            raise OSError("Stopped Start")
                        unlink(path, missing_ok=missing_ok)

                    stop = patch.object(Path, "unlink", stop_cleanup)
                else:
                    stop = patch.object(record_store.NumberedRecords, "write", side_effect=OSError("Stopped Start"))
                with stop, self.assertRaisesRegex(OSError, "Stopped Start"):
                    _ = the_list.answer_question(*key, question.question_id, start, "Use Studio.", f"start-{case}")
                if case == "closed":
                    with patch.object(change_review, "finish_close_verdicts"):
                        _ = the_list.close(*key, "Finished.", source="nate")
                pending = claim.read_bytes()
                before = list_records.load(*key)
                self.assertEqual(before.state is list_records.ItemState.CLOSED, case == "closed")
                with ThreadPoolExecutor(max_workers=1) as pool, file_lock.wait_limit(2):
                    with change_review.review_delivery_lock(status.root):
                        # A checked change needs the destination lock to reopen its verdict.
                        ready = threading.Event()
                        withdrawal = pool.submit(withdraw, ready) if case == "delivered" else None
                        if withdrawal is not None:
                            self.assertTrue(ready.wait(5))
                        delivery = self.press_change(before, status, number, "question", "Which filter?").delivery
                        assert isinstance(delivery, change_page.PageQuestionSend)
                        assert isinstance(delivery.job, change_page.QuestionJob)
                        delivery.job.release()
                        self.assertEqual(claim.read_bytes(), pending)
                        self.assertEqual(self.open_work_question(before, f"C{number}").words, "Which filter?")
                    if withdrawal is not None:
                        withdrawal.result(timeout=5)
                the_list.recover_found_answers()
                self.assertFalse(claim.exists())
                saved = list_records.load(*key)
                self.assertIs(saved.state, before.state)
                answer = saved.agent_questions[-1].status
                assert isinstance(answer, list_records.AgentQuestionAnswer)
                self.assertEqual((answer.answer, answer.words), (start, "Use Studio."))
                child = list_records.load(MORTY.id, f"L{answer.number}")
                self.assertEqual((child.title, child.state), (WORK.title, list_records.ItemState.WORKING))
                self.assertEqual(self.open_work_question(saved, f"C{number}").words, "Which filter?")

    def test_change_answer_on_delivered_and_closed_items(self) -> None:
        item, page, status = self.linked_change_records()
        self.backfill_change(page, "C2")
        self.move_linked_changes(item, page)
        for number, state in enumerate((list_records.ItemState.DELIVERED, list_records.ItemState.CLOSED), 1):
            with self.subTest(state=state):
                row = f"C{number}"
                if state is list_records.ItemState.CLOSED:
                    item_changes.edit_change(page.review_list, row, lambda current, _: replace(
                        current, state=state, closed=NOW - timedelta(minutes=1), closing_words="Finished.", closed_by="nate"))
                before = list_records.load(MORTY.id, item.id)
                delivery = self.press_change(before, status, number, "question", "Which filter?").delivery
                assert isinstance(delivery, change_page.MessageDelivery)
                with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
                    change_page.deliver(delivery, status)
                send.assert_called_once()
                question = self.open_work_question(before, row)
                answer = f"Use filter {number}."
                self.reply_to_work_question(before, row, answer)
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, state)
                self.assertEqual((saved.closed, saved.closing_words, saved.closed_by),
                                 (before.closed, before.closing_words, before.closed_by))
                self.assertIn(question.question_id, list_records.unread_answer_ids(saved))
                shown = list_page.action_state(MORTY.id, saved, status=status, include_detail=True, read_closed_detail=True)
                self.assertEqual(shown["reply_chip"], "answered")
                self.assertIn(answer, shown.get("detail_html", ""))

    def file_filter_prompt(self, *prompts: list_exchange.Exchange) -> list_records.ListItem:
        with the_list.lock_exchange_source(prompts[0].source_key) as source:
            row = the_list.file_exchanges(source, prompts, prompts[0].question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        return list_records.load(row.keeper, f"L{row.number}")

    def closed_filter_prompt(self) -> tuple[list_exchange.Exchange, list_records.ListItem, change_page.ReviewPage,
                                            change_page.DeliveryStatus]:
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/filters.md", "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which filter?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.CLOSED)
        item = self.file_filter_prompt(prompt)
        self.assertIs(item.state, list_records.ItemState.CLOSED)
        _, page, status = self.linked_change_records(item)
        self.move_linked_changes(item, page)
        first = list_exchange.Message("initial", OWNER.id, prompt.question, NOW)
        thread = list_exchange.Conversation(list_exchange.ConversationOrigin.TO_NATE, first.id,
                                            list_exchange.ConversationTurn.CLOSED, (first,), frozenset({first.id}))
        item_changes.edit_change(page.review_list, "C1", lambda current, _: replace(current, conversation=thread))
        return prompt, list_records.load(MORTY.id, item.id), page, status

    def test_fault_reopens_a_closed_question_through_filing(self) -> None:
        prompt, item, _, status = self.closed_filter_prompt()
        store = list_records.item_store(MORTY.id)
        thread = item.conversation
        assert thread is not None
        answer = list_exchange.ExchangeAnswer("The blue filter.", NOW, list_exchange.AnswerRead.NOT_TRACKED)
        reply = list_exchange.Message("reply", list_exchange.Nate.USER, answer.text, NOW, thread.first,
                                      action=list_exchange.ConversationAction.REPLY)
        answered = replace(item, conversation=replace(thread, messages=(*thread.messages, reply), cancelled=frozenset()),
                           filed_exchanges=tuple(replace(e, answer=answer) if e.source_key == prompt.source_key else e
                                                 for e in item.filed_exchanges))
        for number, closed in enumerate((item, answered), 1):
            with self.subTest(answered=number == 2):
                with store.locked():
                    the_list.save_item(store, closed)
                _ = self.press_change(closed, status, number, "not works", "The filter resets.")
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, list_records.ItemState.WORKING)
                assert saved.conversation is not None
                self.assertIs(saved.conversation.turn, list_exchange.ConversationTurn.CLOSED)
                events = [e.what for e in saved.log]
                self.assertEqual(events[events.index(list_records.Reopened()) + 1], list_records.FieldChange(
                    "Updated", {"state": list_records.ItemState.WORKING, "next_step": "The team repairs the change."}))
                if closed is item:
                    self.assertIs(self.file_filter_prompt(prompt).state, list_records.ItemState.WORKING)
                state = list_page.action_state(MORTY.id, saved, status=status, include_detail=True)
                self.assertIn(">Working<", state.get("sequence_state_html", ""))
                self.assertEqual(state["reply_pill"], "")
                self.assertFalse(the_list.needs_nate(saved, staff.snapshot(), parked=False, asked_after_park=False))

        # A prompt without a conversation keeps the existing display word.
        with store.locked():
            the_list.save_item(store, replace(item, conversation=None))
        self.check_fault_state_word(item, status, 3, "Answering")

    def check_fault_state_word(self, item: list_records.ListItem, status: change_page.DeliveryStatus,
                               number: int, expected: str) -> None:
        _ = self.press_change(item, status, number, "not works", "The filter resets.")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        page = list_page.action_state(MORTY.id, saved, status=status, include_detail=True)
        word = list_page.ListChip(page["reply_pill"]).label if page["reply_pill"] else page["item_state"]
        self.assertEqual(word, expected)
        markup = list_page.render(status.root, status=status, rows_from=list_page.StudioRows.PUBLISHED).decode()
        row = markup.split(f'data-number="{item.number}"', 1)[1].split("</tbody>", 1)[0]
        badge = re.search(r'<span class="list-state [^"]+">([^<]+)</span>', row)
        assert badge is not None
        self.assertEqual(badge[1], word)

    def test_fault_after_nate_answers_shows_working_in_the_published_row(self) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/filters.md", "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which filter?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN, binding=list_exchange.ExchangeBinding(
                list_exchange.QuestionRecord("initial"), list_exchange.ReplyWithoutEvent.NO_ANSWER))
        item = self.file_filter_prompt(prompt)
        answer = the_list.save_message(MORTY.id, item.id, sender=list_exchange.Nate.USER,
            action=list_exchange.ConversationAction.ANSWER, words="The blue filter.", request="answer/" + item.id,
            reply_to=list_exchange.exchange_message_id(prompt))
        assert answer is not None
        self.assertIs(answer.item.state, list_records.ItemState.CLOSED)
        _, page, status = self.linked_change_records(answer.item)
        self.move_linked_changes(answer.item, page)
        self.check_fault_state_word(answer.item, status, 1, "Working")

    def test_item_counts_works_and_backfill_closures_and_shows_saved_verdicts(self) -> None:
        item, page, status = self.linked_change_records()
        earlier = merge_records.EARLIER_VERDICT
        works = 'works: Keep <this> & that.'
        fault = 'not works: The filter resets.'
        merge = '1234567890'
        fixture = page.review_list.read_text()
        first = f'{(NOW - timedelta(days=6)).date()} | Open the console and check the window.'
        _ = page.review_list.write_text(fixture.replace(first, f'{merge} | {delivery_store.HIDDEN_CHECK}', 1))
        with patch.object(change_review, '_commit'):
            closed = change_review.close_backfilled_entries({(item.id, merge[:change_review.SHORT])}, earlier,
                                                            page.production, NOW.date())
            self.assertEqual(closed, ['sdlc/C1'])
            for row, words in (('C2', works), ('C3', fault), ('C4', earlier)):
                result = change_review.record_verdict(page.review_list, row, words, NOW.date(), page.production)
                self.assertIsInstance(result, change_review.VerdictRecorded)

        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 2 of 5 closed', detail)
        cases = (('C1', True), ('C2', True), ('C3', False), ('C4', False), ('C5', False))
        for row, counted in cases:
            with self.subTest(row=row):
                markup = detail.split(f'data-studio-change="sdlc/{row}"', 1)[1].split('</li>', 1)[0]
                self.assertEqual('class="change-closed"' in markup, counted)
                if row == 'C1':
                    text = html.escape(earlier)
                    self.assertIn(f'<span class="change-verdict-text" title="{text}">{text}</span>', markup)
                    self.assertNotIn('aria-pressed="true"', markup)
                else:
                    self.assertNotIn('class="change-verdict-text"', markup)

        with patch.object(change_review, '_commit'):
            self.assertTrue(change_review.withdraw_row(page.review_list, 'C1', 'The change is obsolete.', NOW,
                                                       page.production))
        withdrawn = list_page.render_item_detail(status.root, entry, status=status,
                                                 review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 1 of 4 closed', withdrawn)

    def test_a_withdrawn_change_has_no_row_and_stays_in_the_item_log(self) -> None:
        item, page, status = self.linked_change_records()
        self.move_linked_changes(item, page)
        members = staff.snapshot()
        reason = 'The change is obsolete.'

        def changes() -> list_page.ItemChangesSection:
            records = review_page.read_linked_changes(status.root, {f'sdlc/C{number}' for number in range(1, 6)},
                                                      members, zone=user_zone())
            return list_page.item_changes(list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id)), records)

        def detail() -> str:
            entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
            return list_page.render_item_detail(status.root, entry, status=status,
                                                review_records=list_page.LinkedReviewRead.FROM_DISK).decode()

        def revision(markup: str) -> str:
            return markup.split('data-changes-revision="', 1)[1].split('"', 1)[0]

        def withdraw(row: str) -> None:
            self.assertTrue(change_review.withdraw_row(page.review_list, row, reason, NOW, page.production))

        keys = {f'sdlc/C{number}' for number in range(1, 6)}
        with (patch.object(change_review, '_commit'), patch.object(change_review, 'end_row_scratch', return_value=[]),
              patch.object(change_review, '_caller_name', return_value='sdlc')):
            before = detail()
            self.assertIn('Changes · 0 of 5 closed', before)
            withdraw('C2')
            section = changes()
            self.assertEqual({change.key for change, _ in section.items}, keys - {'sdlc/C2'})
            self.assertEqual(section.keys, keys)
            after = detail()
            self.assertIn('Changes · 0 of 4 closed', after)
            self.assertNotIn('data-studio-change="sdlc/C2"', after)
            self.assertNotEqual(revision(after), revision(before))
            saved = list_records.load(MORTY.id, item.id)
            log = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW, staff_names.read(), frozenset()).markup
            # The page has no plain review link to the change.
            self.assertEqual(after.count('sdlc/C2'), log.count('sdlc/C2'))
            self.assertIn('Linked: 5 changes', log)
            self.assertIn(change_review.WITHDRAWAL_PREFIX + reason, html.unescape(log))
            self.assertEqual(dict(saved.log[-1].extra_keys).get('change'), 'sdlc/C2')

            change_review.reopen_row(page.review_list, 'C2', 'The change is necessary.', NOW, page.production)
            again = detail()
            self.assertIn('Changes · 0 of 5 closed', again)
            self.assertIn('data-studio-change="sdlc/C2"', again)

            for number in range(1, 6):
                withdraw(f'C{number}')
            empty = detail()
            self.assertIn('<h3>Changes</h3>', empty)
            self.assertIn('<p class="change-empty">Each change was withdrawn.</p>', empty)
            self.assertNotIn('data-studio-change="', empty)
            _ = the_list.link(MORTY.id, item.id, ('sdlc/C9',), source='test')
            # The page cannot read C9, so it does not say that each change was withdrawn.
            unknown = detail()
            self.assertIn('<p class="change-empty">', unknown)
            self.assertNotIn(change_reasons.ALL_WITHDRAWN, unknown)

    def test_an_unread_answer_of_a_moved_change_stays_after_its_withdrawal(self) -> None:
        item, page, status = self.linked_change_records()
        news = f'{MORTY.id}/{item.id}/sdlc/C1/'
        block = 'data-change-replies="sdlc/C1"'

        def told() -> bool:
            return any(entry.startswith(news) for entry in list_page.waiting_updates(console.NewsRequest(status.root)))

        def state() -> list_page.SavedActionState:
            return list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)

        def closed_row() -> bool:
            return f'data-key="{MORTY.id}/{item.id}"' in list_page.render_closed_rows(status.root).decode()

        with (patch.object(change_review, '_commit'), patch.object(change_review, 'end_row_scratch', return_value=[]),
              patch.object(change_review, '_caller_name', return_value='sdlc')):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.seed_old_change_ask(page, status, 'C2', 'Do the labels fit?')
            self.move_linked_changes(item, page)
            self.answer_linked_change(page, status, 'C2', 'The labels fit.')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            # The page that nate has open before the withdrawal.
            fields = self.rendered_list_read(item, status)
            answered = state()
            self.assertTrue(change_review.withdraw_row(page.review_list, 'C1', 'The change is obsolete.', NOW, page.production))
            shown = state()
            self.assertNotIn('data-studio-change="sdlc/C1"', shown.get('detail_html', ''))
            self.assertIn('The window stays open.', shown.get('detail_html', '').split(block, 1)[1])
            self.assertIn('value="read">Mark read</button>', shown.get('detail_html', ''))
            self.assertGreater(answered['change_answer_time'], 0)
            self.assertEqual(shown['change_answer_time'], answered['change_answer_time'])
            self.assertTrue(told())
            _ = the_list.close(MORTY.id, item.id, 'Finished.', source='sdlc')
            # A Closed item with an unread answer stays with the open rows.
            self.assertFalse(closed_row())
            _, _ = list_page.save_action(status.root, urlencode(fields), status)
            read = state()
            self.assertEqual(read['change_answer_time'], 0)
            self.assertNotIn('data-change-replies=', read.get('detail_html', ''))
            self.assertNotIn('value="read">Mark read</button>', read.get('detail_html', ''))
            self.assertFalse(told())
            self.assertTrue(closed_row())

    def test_an_unread_answer_on_a_withdrawn_change_leaves_with_mark_read(self) -> None:
        item, page, status = self.linked_change_records()
        with patch.object(change_review, '_commit'), patch.object(change_review, '_caller_name', return_value='sdlc'):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.assertTrue(change_review.withdraw_row(page.review_list, 'C1', 'The change is obsolete.', NOW, page.production))
            fields = self.rendered_list_read(item, status)
            before = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            shown = before.get('detail_html', '')
            self.assertNotIn('data-studio-change="sdlc/C1"', shown)
            self.assertIn('The window stays open.', shown.split('data-change-replies="sdlc/C1"', 1)[1])
            self.assertNotIn('data-filed-answer=', shown)
            self.assertGreater(before['change_answer_time'], 0)
            _, _ = list_page.save_action(status.root, urlencode(fields), status)
            after = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            self.assertEqual(after['change_answer_time'], 0)
            self.assertNotEqual(after.get('unread_answer'), 'true')
            self.assertNotIn('data-filed-answer=', after.get('detail_html', ''))
            self.assertNotIn('data-change-replies=', after.get('detail_html', ''))

    def test_a_closed_change_names_only_the_one_who_closed_it(self) -> None:
        item, page, status = self.linked_change_records()
        reason, earlier = 'The change is obsolete.', merge_records.EARLIER_VERDICT
        by_agent = 'Closed by sdlc. The change is obsolete.'
        with patch.object(change_review, '_commit'), patch.object(change_review, 'append_row_review_log'):
            # An old verdict has only the Verdict cell.
            for row, verdict in (('C1', 'works'), ('C3', change_review.WITHDRAWN), ('C4', earlier), ('C5', by_agent)):
                result = change_review.record_verdict(page.review_list, row, verdict, NOW.date(), page.production)
                self.assertIsInstance(result, change_review.VerdictRecorded)
        with patch.object(change_review, '_commit'), patch.object(change_review, '_caller_name', return_value='sdlc'):
            self.assertTrue(change_review.withdraw_row(page.review_list, 'C2', reason, NOW, page.production))
            change_review.record_review_log(page.review_list, 'C4', f'closed: {earlier}', page.production,
                                            who=change_review.BACKFILL_CLOSER)
            change_review.record_review_log(page.review_list, 'C5', 'Marked read', page.production)

        changes = review_page.read_linked_changes(status.root, {f'sdlc/C{number}' for number in range(1, 6)},
                                                  staff.snapshot(), zone=user_zone())
        self.assertEqual({key: [(event.who, event.words) for event in change.log[1:]] for key, change in changes.items()}, {
            'sdlc/C1': [('', 'works')],
            'sdlc/C2': [('sdlc', f'Withdrawn: {reason}')],
            'sdlc/C3': [('', change_review.WITHDRAWN)],
            'sdlc/C4': [(change_review.BACKFILL_CLOSER, f'closed: {earlier}')],
            'sdlc/C5': [('', by_agent), ('nate', 'Marked read')],
        })
        for row, words in (('C1', 'works'), ('C3', 'withdrawn'), ('C5', by_agent)):
            card = list_page.linked_change_card(status.root, f'{MORTY.id}/{item.id}', f'sdlc/{row}')
            self.assertIn(f'<span>{words}</span></li>', card)

        with patch.object(change_review, '_commit'):
            # The log keeps the white space of the form.
            change_review.record_review_log(page.review_list, 'C1', 'works \n', page.production)
        logged = review_page.read_linked_changes(status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())
        self.assertEqual([(event.who, event.words) for event in logged['sdlc/C1'].log[1:]], [('nate', 'works \n')])
        card = list_page.linked_change_card(status.root, f'{MORTY.id}/{item.id}', 'sdlc/C1')
        self.assertRegex(card, r'<span>works\s+<small>— (<span[^>]*>)?nate<')

    def test_linked_change_badge_shows_done_for_backfill_and_open_for_fault(self) -> None:
        item, page, status = self.linked_change_records()
        earlier = merge_records.EARLIER_VERDICT
        with patch.object(change_review, '_commit'):
            for row, verdict in (('C1', earlier), ('C2', 'not works: The filter resets.')):
                result = change_review.record_verdict(page.review_list, row, verdict, NOW.date(), page.production)
                self.assertIsInstance(result, change_review.VerdictRecorded)
            change_review.record_review_log(page.review_list, 'C1', f'closed: {earlier}', page.production,
                                            who=change_review.BACKFILL_CLOSER)

        for row, classes, label in (('C1', 'list-state', 'Done'), ('C2', 'list-state change-open', 'Open')):
            with self.subTest(row=row):
                card = list_page.linked_change_card(status.root, f'{MORTY.id}/{item.id}', f'sdlc/{row}')
                self.assertEqual(re.findall(r'class="(list-state[^"]*)">([^<]+)', card), [(classes, label)])

    def test_item_keeps_a_logged_fault_open_in_both_backfill_orders(self) -> None:
        item, page, status = self.linked_change_records()
        earlier = merge_records.EARLIER_VERDICT
        fault = 'not works: The filter resets <again> & loses its value.'
        with patch.object(change_review, '_commit'):
            for row, fault_first in (('C1', True), ('C2', False)):
                result = change_review.record_verdict(page.review_list, row, earlier, NOW.date(), page.production)
                self.assertIsInstance(result, change_review.VerdictRecorded)
                events = [
                    ('nate', fault, change_review.LIST_VERDICT_MARK + row),
                    (change_review.BACKFILL_CLOSER, f'closed: {earlier}', ''),
                ]
                for who, words, marker in (events if fault_first else reversed(events)):
                    change_review.record_review_log(
                        page.review_list, row, words, page.production, who=who, feedback_request_id=marker,
                    )

        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 0 of 5 closed', detail)
        for row in ('C1', 'C2'):
            with self.subTest(row=row):
                markup = detail.split(f'data-studio-change="sdlc/{row}"', 1)[1].split('</li>', 1)[0]
                self.assertNotIn('class="change-closed"', markup)
                self.assertNotIn('class="change-verdict-text"', markup)

    def test_item_uses_later_works_after_backfill_and_a_fault(self) -> None:
        item, page, status = self.linked_change_records()
        earlier = merge_records.EARLIER_VERDICT
        works = 'works: Keep <this> & that.'
        with patch.object(change_review, '_commit'):
            for row in ('C1', 'C2'):
                change_review.record_review_log(page.review_list, row, f'closed: {earlier}', page.production,
                                                who=change_review.BACKFILL_CLOSER)
                if row == 'C1':
                    change_review.record_review_log(page.review_list, row, works, page.production,
                                                    feedback_request_id=change_review.LIST_VERDICT_MARK + 'old-works')
                change_review.record_review_log(
                    page.review_list, row, 'not works: The filter resets.', page.production,
                    feedback_request_id=change_review.LIST_VERDICT_MARK + row,
                )
            result = change_review.record_verdict(page.review_list, 'C1', works, NOW.date(), page.production)
            self.assertIsInstance(result, change_review.VerdictRecorded)
            # Older standalone verdicts have only a Verdict cell.
            with patch.object(change_review, 'append_row_review_log'):
                result = change_review.record_verdict(page.review_list, 'C2', works, NOW.date(), page.production)
            self.assertIsInstance(result, change_review.VerdictRecorded)

        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 2 of 5 closed', detail)
        for row in ('C1', 'C2'):
            with self.subTest(row=row):
                markup = detail.split(f'data-studio-change="sdlc/{row}"', 1)[1].split('</li>', 1)[0]
                self.assertIn('class="change-closed"', markup)
                self.assertRegex(markup, r'data-change-verdict="works"[^>]*aria-pressed="true"')
                self.assertNotIn('class="change-verdict-text"', markup)

    def test_item_keeps_nates_fault_button_after_a_check_fault(self) -> None:
        item, page, status = self.linked_change_records()
        with patch.object(change_review, '_commit'):
            change_review.record_review_log(
                page.review_list, 'C1', 'not works: The window closes.', page.production,
                feedback_request_id=change_review.LIST_VERDICT_MARK + 'fault',
            )
            change_review.record_review_log(
                page.review_list, 'C1', 'Check found a problem: The filter moves when the window closes.',
                page.production, who='sdlc',
            )
        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 0 of 5 closed', detail)
        markup = detail.split('data-studio-change="sdlc/C1"', 1)[1].split('</li>', 1)[0]
        self.assertRegex(markup, r'data-change-verdict="not works"[^>]*aria-pressed="true"')
        self.assertNotIn('class="change-verdict-text"', markup)

    def test_item_excludes_works_during_an_old_check(self) -> None:
        item, page, status = self.linked_change_records()
        with patch.object(change_review, '_commit'):
            change_review.record_review_log(
                page.review_list, 'C1', 'works: The window stays open.', page.production,
                feedback_request_id=change_review.LIST_VERDICT_MARK + 'works',
            )
        with status.locked():
            status.write_slots(page, 'C1', replace(
                status.slots(page, 'C1'), validation=change_page.ValidationRequested('old-check', 'Check the window.'),
            ))
        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 0 of 5 closed', detail)
        markup = detail.split('data-studio-change="sdlc/C1"', 1)[1].split('</li>', 1)[0]
        self.assertRegex(markup, r'data-change-open="validate"[^>]*aria-pressed="true"')
        self.assertNotIn('class="change-closed"', markup)
        self.assertNotIn('class="change-verdict-text"', markup)

    def test_item_reopens_a_backfill_closure_for_a_question(self) -> None:
        item, page, status = self.linked_change_records()
        earlier = merge_records.EARLIER_VERDICT
        question = 'Does the window stay open on phones?'
        with patch.object(change_review, '_commit'):
            result = change_review.record_verdict(page.review_list, 'C1', earlier, NOW.date(), page.production)
            self.assertIsInstance(result, change_review.VerdictRecorded)
            change_review.record_review_log(page.review_list, 'C1', f'closed: {earlier}', page.production,
                                            who=change_review.BACKFILL_CLOSER)
            self.save_linked_change_request(item, status, 'C1', 'question', question)
        self.assertEqual(self.open_work_question(item, 'C1').words, question)
        reopened = next(row for row in change_review.pending(page.review_list) if row['#'] == 'C1')
        self.assertFalse(reopened.get('Verdict'))
        self.assertIn(change_review.BACKFILL_CLOSER, reopened['Review log'])
        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, item.id))
        detail = list_page.render_item_detail(status.root, entry, status=status,
                                              review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
        self.assertIn('Changes · 0 of 5 closed', detail)
        self.assertNotIn('class="change-verdict-text"', detail)

        def saved_detail() -> str:
            return list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True).get('detail_html', '')

        with patch.object(change_review, '_commit'), patch.object(change_review, '_caller_name', return_value='sdlc'):
            for row in ('C2', 'C3'):
                _ = change_review.record_verdict(page.review_list, row, earlier, NOW.date(), page.production)
                change_review.record_review_log(page.review_list, row, f'closed: {earlier}', page.production,
                                                who=change_review.BACKFILL_CLOSER)
            self.move_linked_changes(item, page)
            self.assertIn('Changes · 2 of 5 closed', saved_detail())
            self.save_linked_change_request(item, status, 'C2', 'question', question)
            self.save_linked_change_request(item, status, 'C3', 'validate', 'Check the window.')
        self.assertEqual(self.open_work_question(item, 'C2').words, question)
        self.assertTrue(status.slots(page, 'C3').validation_requested)
        moved = saved_detail()
        self.assertIn('Changes · 0 of 5 closed', moved)
        markup = moved.split('data-studio-change="sdlc/C3"', 1)[1].split('</li>', 1)[0]
        self.assertRegex(markup, r'data-change-open="validate"[^>]*aria-pressed="true"')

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
            report = list_records.load(MORTY.id, item.id).report
            assert isinstance(report, list_records.ListReport)
            self.assertIs(report.kind, list_records.ReportKind.VALIDATION)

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
                        self.assertEqual(output.getvalue().splitlines()[0], f'List {item.number} — Keep the List filters and scroll position')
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

            report = list_records.load(MORTY.id, item.id).report
            self.assertEqual(report, list_records.ListReport(list_records.ReportKind.CHANGE, key, 'The filters reset.'))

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
            self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)
            self.reply_to_work_question(item, 'C1', 'The owner filter resets.')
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
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
        item = list_records.load(MORTY.id, item.id)
        answer, = list_records.unread_answer_ids(item)
        assert isinstance(answer, list_records.ReturnedAnswerId)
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

    def item_with_open_agent_question(self) -> list_records.ListItem:
        item = self.add('Check the window')
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f'question/{OWNER.id}/window.md',
            'initial', list_exchange.Direction.QUESTION_TO_NATE, 'Which width?', NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (prompt,), prompt.question,
                linked=list_destination.ListDestination(MORTY.id, item.number), owner=OWNER.id, members=staff.snapshot())
        return list_records.load(MORTY.id, item.id)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_open_agent_question_with_an_unread_reply_counts_only_in_questions(self) -> None:
        # List 2425. Item 2900 had an unread reply and still needed an answer from nate.
        item = self.item_with_open_agent_question()
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'), self.studio_review_server() as origin:
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            markup = without_scripts(list_page.render(status.root, include_counts=False, status=status,
                                                      query='show=question').decode())
            self.open_studio_review_fixture(origin, '?show=question')
            self.studio_review_check(r"""
 const item=row(1),data=item.dataset;
 check(data.agentQuestion==='true' && data.replyChip==='answered' && !data.conversationChip,'Item 2900 has both replies pending.');
 check(!item.hidden && document.querySelector('#filter-show-question').dataset.filterCount==='1','Questions shows the item once.');
 const answered=document.querySelector('#filter-show-answered');
 answered.click();await paint();
 check(item.hidden && answered.dataset.filterCount==='0','Answered excludes the item.');
""")
            self.assertRegex(markup, r'data-filter-value="question"[^>]*data-filter-count="1"')
            self.assertRegex(markup, r'data-filter-value="answered"[^>]*data-filter-count="0"')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_item_with_an_open_agent_question_counts_only_in_answered(self) -> None:
        item = self.item_with_open_agent_question()
        _, page, status = self.linked_change_records(item)
        with (patch.object(change_review, '_commit'),
              patch.object(settings_page, 'studio_shows_closed', return_value=False),
              self.studio_review_server() as origin):
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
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
        destination = list_destination.ListDestination(MORTY.id, item.number)
        for index, words in enumerate(('Use the wide layout.', 'Keep the height.'), start=1):
            reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, f'submission/question/closed-{index}',
                'followup:1', list_exchange.Direction.ANSWER_TO_NATE, f'Question {index}', NOW,
                list_exchange.Nate.USER, OWNER.id, list_exchange.ExchangeAnswer(
                    words, closed_update + timedelta(minutes=index), list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(reply.source_key) as source:
                _ = the_list.file_exchanges(source, (reply,), reply.question, linked=destination,
                                            owner=OWNER.id, members=staff.snapshot())
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual(len(list_records.unread_answer_ids(saved)), 2)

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
 // The count changes at the press. The saved row has no unread reply.
 await until(()=>document.querySelector('#filter-show-answered').dataset.filterCount==='0' &&
  (!item.isConnected || item.dataset.replyChip!=='answered'));
""")
        self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_refresh_keeps_the_status_of_a_removed_proposal(self) -> None:
        removed = f"proposal/{self.root / 'removed proposal.md'}"
        path = record_store.default_question_folder(MORTY.id) / f"question-{DWIGHT.id}-width.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        parts = update_registration.QuestionParts(ask="Which width fits?", context="The card has two widths.",
                                                  items=[], choices=[], recommend="")
        record = update_registration.QuestionRecord(path, MORTY.id, DWIGHT.id, update_registration.OutstandingItem(
            since=NOW.strftime("%Y-%m-%dT%H:%M"), text=parts["ask"], question=update_registration.question_text(parts),
            asked_by=DWIGHT.id, parts=parts), "open")
        update_registration.write_question_record(record)
        item = self.add("Open work with two reviews")
        _ = the_list.link(MORTY.id, item.id, (removed, review_items.question_record_key(record)), source="morty")
        replied = self.add("Closed work with an unread reply")
        _ = the_list.link(MORTY.id, replied.id, (f"proposal/{self.root / 'another removed proposal.md'}",), source="morty")
        closed = the_list.close(MORTY.id, replied.id, "The check is complete.", source="morty")
        assert isinstance(closed.updated, datetime)
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/closed-review",
            "followup:1", list_exchange.Direction.ANSWER_TO_NATE, "Which height?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Keep the height.", closed.updated + timedelta(minutes=1),
                                         list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(reply.source_key) as source:
            _ = the_list.file_exchanges(source, (reply,), reply.question,
                                        linked=list_destination.ListDestination(MORTY.id, replied.number),
                                        owner=OWNER.id, members=staff.snapshot())
        steps = r"""
 const status=number=>row(number).querySelector('[data-list-review-summary]').textContent;
 const late=()=>new Promise(resolve=>setTimeout(()=>resolve('The status is '+status(1)+' and '+status(2)),8000));
 let release=()=>{};
 if(window.statusRow){
  const fetchPage=window.fetch,held=new Promise(resolve=>{release=resolve;});
  window.closedReads=0;
  window.fetch=async(url,options)=>{
   if(new URL(url,location.href).searchParams.has('closed-reviews')){window.closedReads++;await held;}
   return fetchPage(url,options);
  };
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 }
 await until(()=>row(1)!==window.statusRow && status(1)===EXPECTED && status(2)==='Reviews done',late());
 check(window.closedReads!==0,'The read of the open rows ends while the read of the Closed rows runs.');
 release();
 window.statusRow=row(1);
 check(row(2).dataset.state==='Closed' && !row(2).dataset.listReviewVersion && row(2).dataset.closedReviewVersion,
  'The Closed row takes its status from the read of the Closed rows.');
"""
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(steps.replace("EXPECTED", json.dumps("1 review for you")))
            update_registration.write_question_record(replace(record, status="closed"))
            _ = the_list.update(MORTY.id, item.id, {"title": "Open work with two complete reviews"}, source="morty")
            self.studio_review_check(steps.replace("EXPECTED", json.dumps("Reviews done — decide: close, keep or park")))

    def test_closed_question_keeps_mark_read_for_a_linked_change_answer(self) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f'question/{OWNER.id}/checked.md',
            'initial', list_exchange.Direction.QUESTION_TO_NATE, 'Which width?', NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer('Use 800 pixels.', NOW, list_exchange.AnswerRead.NOT_TRACKED))
        with the_list.lock_exchange_source(prompt.source_key) as source:
            row = the_list.file_exchanges(source, (prompt,), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        item = list_records.load(row.keeper, f'L{row.number}')
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'):
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            closed = the_list.close(row.keeper, item.id, 'The width works.', source=OWNER.name,
                                    assigned_to=the_list.ListCloseCaller(OWNER, False))
            answer, = list_records.unread_answer_ids(closed)
            assert isinstance(answer, list_records.ReturnedAnswerId)
            self.assertEqual(answer.source_key, 'sdlc/C1')

            entry = list_page.ListRecord(row.keeper, closed)
            detail = list_page.render_item_detail(status.root, entry, status=status, review_records={}).decode()
            self.assertIn('value="read">Mark read</button>', detail)
            fields = self.rendered_list_read(closed, status)
            self.assertIn('change_read', fields)
            _, saved = list_page.save_action(status.root, urlencode(fields), status, include_detail=True)

        read = list_records.load(row.keeper, item.id)
        self.assertEqual(read.state, list_records.ItemState.CLOSED)
        self.assertFalse(list_records.unread_answer_ids(read))
        assert saved is not None
        self.assertEqual(saved.get('change_answer_time'), 0)
        self.assertEqual(saved['reply_chip'], 'closed')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_closed_question_type_shows_each_linked_change_answer_before_mark_read(self) -> None:
        item = self.add('Check the layout', item_type=list_records.ItemType.QUESTION)
        _, page, status = self.linked_change_records(item)
        with (patch.object(change_review, '_commit'),
              patch.object(review_actions, 'file_linked_change_reply'),
              patch.object(settings_page, 'studio_shows_closed', return_value=False),
              self.studio_review_server() as origin):
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.seed_old_change_ask(page, status, 'C1', 'Does the dialog stay open?')
            self.answer_linked_change(page, status, 'C1', 'The dialog stays open.')
            self.seed_old_change_ask(page, status, 'C2', 'Do the labels fit?')
            self.answer_linked_change(page, status, 'C2', 'The labels fit.')
            closed = the_list.close(MORTY.id, item.id, 'The width works.', source='morty')
            self.assertIs(closed.question_kind, list_records.NoQuestionItem.ORDINARY)
            self.assertFalse(list_records.unread_answer_ids(closed))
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
 // The count changes at the press. The saved row has no unread reply.
 await until(()=>answered.dataset.filterCount==='0' && (!item.isConnected || item.dataset.replyChip!=='answered'));
 check(item.hidden || !item.isConnected,'The closed Question leaves Answered after Mark read.');
""")
            saved = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            self.assertEqual((saved['item_state'], saved['reply_chip'], saved['change_answer_time']), ('Closed', 'closed', 0))
            assert 'detail_html' in saved, 'The poll response must include detail_html.'
            self.assertNotIn('value="read"', saved['detail_html'])

    def test_mark_read_of_a_linked_change_answer_keeps_a_waiting_item(self) -> None:
        item = self.add('Read the change answer', marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            before = list_records.load(MORTY.id, item.id)
            answer, = list_records.unread_answer_ids(before)
            assert isinstance(answer, list_records.ReturnedAnswerId)
            self.assertEqual(answer.source_key, 'sdlc/C1')
            fields = self.rendered_list_read(before, status)
            self.assertIn('change_read', fields)

            delivery, state = list_page.save_action(status.root, urlencode(fields), status, include_detail=True)

            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual((saved.state, saved.marks), (item.state, {list_records.ItemMark.NEEDS_ME}))
            self.assertFalse(list_records.unread_answer_ids(saved))
            self.assertIsInstance(delivery, change_page.NoMessageDelivery)
            self.assertEqual(the_list.feedback_requests(saved), the_list.feedback_requests(before))
            assert state is not None
            self.assertEqual(state.get('change_answer_time'), 0)
            change = review_page.read_linked_changes(status.root, {'sdlc/C1'}, staff.snapshot(), zone=user_zone())['sdlc/C1']
            self.assertIsNone(review_page.linked_change_answer(change))

    def test_go_words_field_of_a_waiting_question_follows_a_linked_answer(self) -> None:
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f'question/{OWNER.id}/width.md', 'initial',
            list_exchange.Direction.QUESTION_TO_NATE, 'Which width fits?', NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            row = the_list.file_exchanges(source, (prompt,), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=staff.snapshot())
        self.assertEqual(row.keeper, MORTY.id)
        identity = f'L{row.number}'
        path = list_records.folder(MORTY.id) / f'{identity}.md'
        # While the question is open, only a Working item gets a words field from an unread answer.
        _ = path.write_text(re.sub(r'^state: ".*"$', 'state: "Working"', path.read_text(), count=1, flags=re.MULTILINE))
        _, page, status = self.linked_change_records(list_records.load(MORTY.id, identity))
        token = list_page.signed_token(list_page.form_secret(status.root), MORTY.id, identity, go_ledger.token_prefix('A1'))
        signed = urlencode({'keeper': MORTY.id, 'id': identity, 'ask': 'A1', 'token': token, 'page': list_page.PAGE_PATH})
        for answered in (False, True):
            with self.subTest(answered=answered):
                if answered:
                    with patch.object(change_review, '_commit'):
                        change_review.record_review_log(page.review_list, 'C1', 'Answer: The window stays open.',
                                                        page.production, OWNER.id, event_time=NOW)
                item = list_records.load(MORTY.id, identity)
                self.assertIn(list_records.ItemMark.NEEDS_ME, item.marks)
                self.assertFalse(list_records.unread_answer_ids(item))
                card = list_page.render_item_detail(status.root, list_page.ListRecord(MORTY.id, item), status=status,
                                                    review_records=list_page.LinkedReviewRead.FROM_DISK).decode()
                form = card.partition('data-feedback-form')[2].split('</form>', 1)[0]
                shown = re.search(r'<textarea[^>]*name="words"', form) is not None
                self.assertEqual((list_page.go_words_fields(status.root, [signed]), shown), ([answered], answered))
        with patch.object(review_page, 'read_linked_changes',
                          side_effect=change_review.ChangeReviewError('The change list has no table.')):
            self.assertEqual(list_page.go_words_fields(status.root, [signed]), [True], 'A failed read keeps the words with nate.')

    def test_mark_read_clears_replies_through_the_detail_cutoff(self) -> None:
        item = self.add('Check the layout')
        _, page, status = self.linked_change_records(item)
        destination = list_destination.ListDestination(MORTY.id, item.number)

        def file_reply(number: int, words: str, stamp: datetime) -> list_records.ReturnedAnswerId:
            key = f'submission/question/layout-{number}'
            exchange = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, 'followup:1',
                list_exchange.Direction.ANSWER_TO_NATE, 'Which layout fits?', NOW, list_exchange.Nate.USER,
                OWNER.id, list_exchange.ExchangeAnswer(words, stamp, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                _ = the_list.file_exchanges(source, (exchange,), exchange.question, linked=destination,
                                            owner=OWNER.id, members=staff.snapshot())
            return list_records.ReturnedAnswerId(key, exchange.exchange_id)

        with patch.object(change_review, '_commit'):
            _ = file_reply(1, 'Keep the width.', NOW)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: The window stays open.',
                                            page.production, OWNER.id, event_time=NOW)
            before = list_records.load(MORTY.id, item.id)
            fields = self.rendered_list_read(before, status)
            self.assertEqual(datetime.fromisoformat(fields['change_read'].split(',', 1)[0]), NOW)
            later_time = NOW + timedelta(minutes=1)
            later = file_reply(2, 'Keep the height.', later_time)
            change_review.record_review_log(page.review_list, 'C1', 'Answer: The labels fit.',
                                            page.production, OWNER.id, event_time=later_time)
            _, saved = list_page.save_action(status.root, urlencode(fields), status, include_detail=True)

        current = list_records.load(MORTY.id, item.id)
        self.assertEqual(list_records.unread_answer_ids(current), {later})
        receipt, = (entry for entry in current.log if isinstance(entry.what, list_records.MarkedRead))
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
                linked=list_destination.ListDestination(MORTY.id, item.number), owner=OWNER.id, members=staff.snapshot())
        identity = list_records.ReturnedAnswerId(key, reply.exchange_id)
        before = list_records.load(MORTY.id, item.id)
        self.assertEqual(list_records.unread_reply_times(before), {identity: stamp})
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
              patch.object(change_page, 'send_once', return_value=[])):
            result = images.submit(root, urlencode({'image': selected, 'action': 'approved',
                'token': images.request_token(images.console_token(root), selected),
                'feedback_round': images.feedback_round({'Q1'})}), status)
        self.assertIsInstance(result, images.ImageAnswerSent)
        self.assertIn('feedback_at', image_store.read_record(directory / selected))
        self.assertNotIn('feedback_at', image_store.read_record(directory / other))

        after = list_records.load(MORTY.id, item.id)
        self.assertEqual(list_records.unread_reply_times(after), {identity: stamp})
        poll = list_page.saved_action_state(MORTY.id, item.id, status=status)
        self.assertEqual((poll.get('reply_chip'), poll.get('unread_answer')), ('answered', 'true'))
        _, _ = list_page.save_action(root, urlencode(shown_read), status)
        read = list_records.load(MORTY.id, item.id)
        self.assertFalse(list_records.unread_reply_times(read))
        receipt, = (entry for entry in read.log if isinstance(entry.what, list_records.MarkedRead))
        # The read logs its own time and keeps the last reply time that the page showed.
        self.assertEqual((receipt.time, receipt.what), (NOW, list_records.MarkedRead(stamp)))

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
            before = list_records.load(MORTY.id, item.id)
            fields = self.rendered_list_read(before, status)
            linked = the_list.link(MORTY.id, item.id, ('sdlc/C2',), source='test')

            with self.assertRaisesRegex(list_page.LinkedAnswerChanged, 'A new answer arrived'):
                _ = list_page.save_action(status.root, urlencode(fields), status)

            self.assertEqual(list_records.load(MORTY.id, item.id), linked)
            saved = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
            assert 'detail_html' in saved, 'The poll response must include detail_html.'
            block = saved['detail_html'].split('data-unread-replies>', 1)[1].split('</div>', 1)[0]
            self.assertIn('The window stays open.', block)
            self.assertIn('The labels fit.', block)
            _, read = list_page.save_action(status.root, urlencode(self.rendered_list_read(linked, status)), status,
                                            include_detail=True)
            assert read is not None
            self.assertEqual(read['change_answer_time'], 0)

    def test_mark_read_clears_an_answer_of_a_moved_change(self) -> None:
        item, page, status = self.linked_change_records()
        # The limit makes a second wait for the List write lock fail. Without it, the test would not end.
        with (patch.object(change_review, '_commit'), patch.object(change_review, '_caller_name', return_value='sdlc'),
              file_lock.wait_limit(5)):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            for number in range(1, 6):
                history = change_move.read(f'sdlc/C{number}', page.review_list, item, staff.snapshot())
                change_move.save(MORTY.id, item.id, history, NOW)
            list_settings.write_routes(list_records.folder(MORTY.id),
                                       {list_settings.Family.CHANGES: list_settings.Route.MOVED})
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            answered, = (entry.time for entry in list_records.load(MORTY.id, item.id).log
                         if entry.what == 'Answer: The window stays open.')
            before = list_page.saved_action_state(MORTY.id, item.id, status=status)
            self.assertEqual(before['change_answer_time'], answered.timestamp())
            fields = urlencode(self.rendered_list_read(item, status))
            for press in ('first', 'same press again'):
                with self.subTest(press=press):
                    _, _ = list_page.save_action(status.root, fields, status)
                    after = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
                    self.assertEqual(after['change_answer_time'], 0)
                    self.assertNotIn('data-change-replies=', after.get('detail_html', ''))
                    # The receipt has the time of the newest answer that the page showed.
                    self.assertEqual([(entry.time, entry.source, dict(entry.extra_keys)['change'])
                                      for entry in list_records.load(MORTY.id, item.id).log if entry.what == 'Marked read'],
                                     [(answered, 'nate', 'sdlc/C1')])

    def test_an_action_reads_an_answer_of_a_moved_change(self) -> None:
        item, page, status = self.linked_change_records()
        # The limit makes a second wait for the List write lock fail. Without it, the test would not end.
        with (patch.object(change_review, '_commit'), patch.object(change_review, '_caller_name', return_value='sdlc'),
              file_lock.wait_limit(5)):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            for number in range(1, 6):
                history = change_move.read(f'sdlc/C{number}', page.review_list, item, staff.snapshot())
                change_move.save(MORTY.id, item.id, history, NOW)
            list_settings.write_routes(list_records.folder(MORTY.id),
                                       {list_settings.Family.CHANGES: list_settings.Route.MOVED})
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            answered, = (entry.time for entry in list_records.load(MORTY.id, item.id).log
                         if entry.what == 'Answer: The window stays open.')
            signed = list_page.signed_tag_request(status.root, MORTY.id, item.id)
            self.assertTrue(signed['change_read'])
            _, _ = list_page.save_action(status.root, urlencode({**signed, 'keeper': MORTY.id, 'id': item.id, 'action': 'add-tag',
                                                                 'words': 'menu', 'until': ''}), status)
            after = list_page.saved_action_state(MORTY.id, item.id, status=status, include_detail=True)
        self.assertEqual(after['change_answer_time'], 0)
        self.assertNotIn('data-change-replies=', after.get('detail_html', ''))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual([tag.text for tag in saved.tags], ['menu'])
        self.assertEqual([(entry.time, entry.source, dict(entry.extra_keys)['change'])
                          for entry in saved.log if entry.what == 'Marked read'], [(answered, 'nate', 'sdlc/C1')])

    def test_an_action_reads_a_later_answer_after_the_receipt_of_an_earlier_one(self) -> None:
        for route in (None, list_settings.Route.MOVED):
            with (self.subTest(route=route), patch.object(change_review, '_commit'),
                  patch.object(change_review, '_caller_name', return_value='sdlc'), file_lock.wait_limit(5)):
                item, page, status = self.linked_change_records()
                _ = the_list.mark_read(MORTY.id, item.id, source='nate')
                if route is not None:
                    for number in range(1, 6):
                        history = change_move.read(f'sdlc/C{number}', page.review_list, item, staff.snapshot())
                        change_move.save(MORTY.id, item.id, history, NOW)
                    list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: route})
                first, second = NOW + timedelta(minutes=1), NOW + timedelta(minutes=2)
                for time, words in ((first, 'The window stays open.'), (second, 'The menu stays open.')):
                    change_review.record_review_log(page.review_list, 'C1', 'Answer: ' + words, page.production, OWNER.id,
                                                    event_time=time)
                # Both answers came before the receipt of the first one, so that receipt is the last event.
                change_review.record_review_log(page.review_list, 'C1', 'Marked read', page.production, event_time=first)

                def receipts() -> list[datetime]:
                    row, = (row for row in change_review.review_rows(page.review_list) if row['#'] == 'C1')
                    return [event.time for event in review_events.decode(row['Review log']) if event.words == 'Marked read']

                before = list_page.saved_action_state(MORTY.id, item.id, status=status)
                self.assertEqual(before['change_answer_time'], second.timestamp())
                self.assertEqual(before['reply_chip'], 'answered')
                self.assertEqual(receipts(), [first])
                signed = list_page.signed_tag_request(status.root, MORTY.id, item.id)
                _, _ = list_page.save_action(status.root, urlencode({**signed, 'keeper': MORTY.id, 'id': item.id, 'action': 'add-tag',
                                                                     'words': 'menu', 'until': ''}), status)
                after = list_page.saved_action_state(MORTY.id, item.id, status=status)
                self.assertEqual(after['change_answer_time'], 0)
                self.assertNotEqual(after['reply_chip'], 'answered')
                self.assertEqual(receipts(), [first, second])
                change_review.record_review_log(page.review_list, 'C1', 'Marked read', page.production, event_time=second)
                self.assertEqual(receipts(), [first, second], 'A retry of the same receipt saves one event.')
        with self.subTest('an older receipt has no zone'):
            older = review_events.ReviewLog(NOW.astimezone(user_zone()).replace(tzinfo=None), 'nate', 'Marked read')
            for time, count in ((NOW, 1), (NOW + timedelta(minutes=1), 2)):
                self.assertEqual(len(review_events.append((older,), replace(older, time=time))), count)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_read_reply_keeps_the_row_of_an_open_agent_question(self) -> None:
        item = self.item_with_open_agent_question()
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, '_commit'), self.studio_review_server() as origin:
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', 'The window stays open.')
            self.open_studio_review_fixture(origin, '?show=question')
            self.studio_review_check(r"""
 const count=name=>document.querySelector('#filter-show-'+name).dataset.filterCount;
 const facts=()=>[row(1).hidden,count('question'),count('answered')].join(',');
 check(facts()==='false,1,0','The item starts in Questions: '+facts());
 await openRow(row(1));
 const input=row(1).querySelector('[data-open-tag-editor] input');
 input.focus();input.value='menu';
 input.dispatchEvent(new Event('input',{bubbles:true}));
 const seen=new Set(),watch=new MutationObserver(()=>seen.add(facts()));
 watch.observe(document.body,{subtree:true,childList:true,attributes:true});
 input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));
 seen.add(facts());
 // Only the new list changes the reply of the row.
 await until(()=>row(1).dataset.replyChip!=='answered');
 await new Promise(resolve=>setTimeout(resolve,500));
 watch.disconnect();
 seen.add(facts());
 check([...seen].join('|')==='false,1,0','The row and the count stay: '+[...seen].join('|')+' '+row(1).dataset.replyChip);
""")

    def test_mark_read_retry_shows_the_list_copy_after_the_change_receipt_saves(self) -> None:
        item = self.answered_list_question()
        _, page, status = self.linked_change_records(item)
        words = 'The window stays open.'
        with patch.object(change_review, '_commit'):
            self.seed_old_change_ask(page, status, 'C1', 'Does the window stay open?')
            self.answer_linked_change(page, status, 'C1', words)
            before = list_records.load(MORTY.id, item.id)
            self.assertTrue(any(isinstance(reply, list_records.ReturnedAnswerId) and reply.source_key == 'sdlc/C1'
                                for reply in list_records.unread_answer_ids(before)))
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
            retry = self.rendered_list_read(list_records.load(MORTY.id, item.id), status)
            _ = list_page.save_action(status.root, urlencode(retry), status)

        read = list_records.load(MORTY.id, item.id)
        self.assertIs(read.state, list_records.ItemState.CLOSED)
        self.assertFalse(list_records.unread_answer_ids(read))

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
        with self.studio_linked_changes_fixture() as (item, _page, _status, _deliveries):
            self.ask_first_linked_change_question()
            self.reply_to_work_question(item, 'C1', 'The window stays open.')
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
        with self.studio_linked_changes_fixture() as (item, _page, status, _deliveries):
            _ = the_list.mark_read(MORTY.id, item.id, source='nate')
            self.ask_first_linked_change_question()
            pages = (console.ConsolePage('studio', 'Studio', 'clapperboard', 'Studio',
                                        console.AvailablePage(studio_page.PAGE_PATH), list_page.waiting_updates),)
            self.assertEqual(console.news(status.root, pages, 'studio'), ())
            self.assertEqual(console.news(status.root, pages, 'review'), ())

            self.reply_to_work_question(item, 'C1', 'The window stays open.')
            self.assertEqual(console.news(status.root, pages, 'review'), ('studio',))

            fields = self.rendered_list_read(list_records.load(MORTY.id, item.id), status)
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
        with (self.studio_linked_changes_fixture() as (item, page, _status, deliveries),
              self.delay_change_delivery_until_report(('C3', 'C4'))):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 const itemWords=()=>recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 itemWords().value='The window closes too soon.';
 itemWords().dispatchEvent(new Event('input',{bubbles:true}));
 thumb(1,'not works').dataset.sendReceiver='sdlc and morty';
 thumb(1,'not works').click();
 await ready(()=>thumb(1,'not works').getAttribute('aria-pressed')==='true','the verdict');
 check([...document.querySelectorAll('[data-report-receipt] span')].some(text=>text.textContent==='Sent to builds and morty.'),
       'The receipt names the current owner and producer.');
 check(sendReceiver(thumb(1,'not works'))==='builds and morty','The quick button names the current recipients.');
 await openChange(1);
 check(sendReceiver(button(1,'not works'))==='builds and morty','The card names the current recipients.');
 check(!change(1).querySelector('.change-verdict-text'),'The Verdict cell shows only the buttons.');
 check(heading()==='Changes · 0 of 5 closed','The saved fault leaves the count at zero.');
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
  let releaseReceipt,receiveReceipt,confirmReceipt,sawPending=false;
  const delayReceipt=new Promise(resolve=>{releaseReceipt=resolve;});
  const receiptReady=new Promise(resolve=>{receiveReceipt=resolve;});
  const receiptApplied=new Promise(resolve=>{confirmReceipt=resolve;});
  const form=itemWords().form,capture=form.captureWords;
  form.captureWords=()=>{
   const draft=capture();
   return {...draft,clear:()=>{draft.clear();confirmReceipt();}};
  };
  const changeRow='sdlc/C'+number,notice=()=>change(number)?.querySelector('[data-change-notice]')?.textContent;
  window.fetch=async(url,options)=>{
   if(url===reviewSaveFailurePath && new URLSearchParams(options.body).get('row')===changeRow){
    const response=await fetchPage(url,{...options,headers:[...options.headers,['X-Fixture-Change','C'+number]]});
    const receipt=await response.clone().json();
    if(receipt?.outcome==='pending') sawPending=true;
    if(['saved','refused','missing','undone'].includes(receipt?.outcome)){
     receiveReceipt(receipt);
     await delayReceipt;
    }
    return response;
   }
   const response=await fetchPage(url,options);
   if(url==='/console/studio/card' && options?.method==='POST' && new URLSearchParams(options.body).get('row')===changeRow && response.ok &&
      (await response.clone().json()).words_saved===true){
    return Response.json(null);
   }
   return response;
  };
  try{
   thumb(number,'not works').click();
   await ready(()=>notice()==='The server did not confirm the save.','the reason that the save is not confirmed',null);
   check(itemWords().value===sent,'Keep the item words until the receipt arrives.');
   if(newer) edit(itemWords(),newer);
   const receipt=await receiptReady;
   check(sawPending,'The first report found delivery pending.');
   check(receipt?.outcome==='saved' && receipt.words_saved,'The server saved the submitted words.');
   releaseReceipt();
   if(receipt?.outcome==='saved' && receipt.words_saved) await receiptApplied;
  }finally{
   releaseReceipt();
   form.captureWords=capture;
   window.fetch=fetchPage;
  }
  await ready(()=>notice()==='','no reason after the check found the save',null);
  await refreshList();
  await ready(()=>thumb(number,'not works').getAttribute('aria-pressed')==='true','the saved verdict');
  await openChange(number);
  check(changeDraft()!==previousDraft,'The saved verdict refreshes the change card.');
  check(itemWords().value===newer,'The late receipt clears only the sent item words for C'+number+'.');
  check(changeDraft().value==='Keep the words in the change card.','The late receipt preserves the change draft for C'+number+'.');
 }
""")
            self.assertEqual([change_review.current_verdict(change_page.answer_row(replace(page, rows=(row,)), row)).words
                              for row in ('C1', 'C2')], ['not works: The window closes too soon.', 'not works'])
            fault, = [delivery for delivery in deliveries if 'The window closes too soon.' in delivery.message]
            self.assertEqual(fault.recipients, (OTHER.id, MORTY.id))
            self.assertEqual([change_review.current_verdict(change_page.answer_row(replace(page, rows=(row,)), row)).words
                              for row in ('C3', 'C4')],
                             ['not works: The first label overlaps.', 'not works: The second label overlaps.'])
            self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_reload_follows_the_item_words_of_a_thumb_down(self) -> None:
        started, release = threading.Event(), threading.Event()
        save_review = serve.ReviewLinksHandler.save_review

        def save(handler: serve.ReviewLinksHandler, body: str, fields: dict[str, list[str]], attempt: str) -> None:
            started.set()
            _ = release.wait(TEST_HANG_GUARD_SECS)
            save_review(handler, body, fields, attempt)

        words = "The window closes too soon."
        with (self.studio_linked_changes_fixture() as (_item, page, _status, _deliveries),
              patch.object(serve.ReviewLinksHandler, "save_review", save)):
            try:
                self.check_studio_linked_changes("""
 await openRow(row(1));
 const itemWords=recordDetails(row(1)).querySelector('[data-feedback-form]').elements.words;
 itemWords.value=WORDS;itemWords.dispatchEvent(new Event('input',{bubbles:true}));
 thumb(1,'not works').click();
""".replace("WORDS", json.dumps(words)))
                self.assertTrue(started.wait(TEST_HANG_GUARD_SECS))
                self.reload_studio()
                empty = """
 const detail=await openRow(row(1));
 check(detail.querySelector('[data-feedback-form]').elements.words.value==='','The box shows no sent words after the reload.');
"""
                self.check_studio_linked_changes(empty)
                release.set()
                self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                self.check_studio_linked_changes(empty)
            finally:
                release.set()
            verdict = change_review.current_verdict(change_page.answer_row(replace(page, rows=("C1",)), "C1"))
            self.assertEqual(verdict.words, "not works: " + words)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_verdict_reads_the_shown_answer_if_the_page_closes(self) -> None:
        words = "The window closes too soon."
        self.check_verdicts_read_after_the_page_closes(None, (
            (1, "works", ""), (2, "not works", ""), (3, "not works", words), (4, "validate", words), (5, "feedback", words)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_a_verdict_on_a_moved_change_reads_the_shown_answer_if_the_page_closes(self) -> None:
        words = "The window closes too soon."
        self.check_verdicts_read_after_the_page_closes(list_settings.Route.MOVED, (
            (1, "works", ""), (2, "not works", ""), (3, "not works", words), (4, "validate", words), (5, "feedback", words)))

    def check_verdicts_read_after_the_page_closes(self, route: list_settings.Route | None,
                                                  presses: tuple[tuple[int, str, str], ...]) -> None:
        saved = threading.Event()
        save_review = serve.ReviewLinksHandler.save_review

        def save(handler: serve.ReviewLinksHandler, body: str, fields: dict[str, list[str]], attempt: str) -> None:
            try:
                save_review(handler, body, fields, attempt)
            finally:
                # A closed connection raises an error after the save.
                saved.set()

        item = self.add("Check the window")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        with (self.studio_linked_changes_fixture(item) as (_item, page, status, _deliveries),
              patch.object(serve.ReviewLinksHandler, "save_review", save)):
            if route is not None:
                for number in range(1, 6):
                    history = change_move.read(f"sdlc/C{number}", page.review_list, item, staff.snapshot())
                    change_move.save(MORTY.id, item.id, history, NOW)
                list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: route})
            self.check_verdict_reads_after_the_page_closes(item, page, status, presses, saved, route)

    def check_verdict_reads_after_the_page_closes(self, item: list_records.ListItem, page: change_page.ReviewPage,
                                                  status: change_page.DeliveryStatus,
                                                  presses: tuple[tuple[int, str, str], ...], saved: threading.Event,
                                                  route: list_settings.Route | None) -> None:
        row = f"document.querySelector('[data-list-item][data-number=\"{item.number}\"]')"
        origin = cast(str, self.studio_evaluate("location.origin"))
        for number, action, text in presses:
            verdict_press = action in ("works", "not works")
            press = "thumb(NUMBER,ACTION).click();" if verdict_press else "await openChange(NUMBER);\n press(NUMBER,ACTION,WORDS);"
            with self.subTest(route=route, action=action, words=text):
                change = f"C{number}"
                saved.clear()
                if route is None:
                    self.seed_old_change_ask(page, status, change, "Does the window stay open?")
                    self.answer_linked_change(page, status, change, "The window stays open.")
                else:
                    change_review.record_review_log(page.review_list, change, "Answer: The window stays open.", page.production,
                                                    OWNER.id, event_time=NOW + timedelta(minutes=number))
                self.open_studio_review_fixture(origin, "?show=answered")
                self.studio_wait(f"{row}.checkVisibility() && {row}.dataset.unreadChange==='true'")
                # The page gets no result of the save before it closes.
                self.check_studio_linked_changes("""
 await openRow(row(ITEM));
 const fetchPage=window.fetch.bind(window);
 window.fetch=async(url,options)=>{
  const response=await fetchPage(url,options);
  if(url==='/console/studio/card' && options?.method==='POST') await new Promise(()=>{});
  return response;
 };
 const field=recordDetails(row(ITEM)).querySelector('[data-feedback-form]').elements.words;
 field.value=ITEM_WORDS;field.dispatchEvent(new Event('input',{bubbles:true}));
 PRESS
""".replace("PRESS", press).replace("row(ITEM)", f"row({item.number})").replace("ITEM_WORDS", json.dumps(text if verdict_press else "")).replace("WORDS", json.dumps(text)).replace("NUMBER", str(number)).replace("ACTION", json.dumps(action)))
                self.assertTrue(saved.wait(TEST_HANG_GUARD_SECS))
                if verdict_press:
                    verdict = change_review.current_verdict(change_page.answer_row(replace(page, rows=(change,)), change))
                    self.assertEqual(verdict.words, f"{action}: {text}" if text else action)
                self.chrome().navigate("about:blank")
                self.open_studio_review_fixture(origin, "?show=answered")
                self.studio_wait("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                self.studio_wait(f"{row}.hidden && {row}.dataset.unreadChange!=='true'")
                state = list_page.saved_action_state(MORTY.id, item.id, status=status)
                self.assertEqual(state["change_answer_time"], 0)
                if verdict_press:
                    self.assertEqual(state["unread"], "false")

    def script_with_open_copy(self) -> str:
        setup = "window.openCopy=key=>showListCard(key,'Item',{key,restore:()=>{}});"
        return list_page.SCRIPT.replace('const savedStudioTop=', setup + 'const savedStudioTop=', 1)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_closed_question_undo_restores_both_copies(self) -> None:
        _ = self.closed_backfill()
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        with (patch.object(list_page, "SCRIPT", self.script_with_open_copy()),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=all")
            self.check_studio_linked_changes(r"""
 await ready(()=>row(1),'the Closed row');
 await openRow(row(1));
 await openChange(1);
 const note=item=>recordDetails(item).querySelector('[data-closed-note]').textContent;
 const before=note(row(1));
 press(1,'question','Which width?');
 const undo=()=>document.querySelector('[data-send-undo] button');
 await ready(undo,'Undo',null);
 await window.openCopy(row(1).dataset.key);
 const copy=await readyLinkedItem();
 for(const item of [row(1),copy])
  check(note(item).startsWith('This item was closed and has an open question.'),'The pending question appears in each copy.');
 undo().click();
 for(const item of [row(1),copy]) check(note(item)===before,'Undo restores the note in each copy.');
 await ready(()=>!thumb(1,'works').disabled,'the cancelled question',null);
 close();
 const step=()=>recordDetails(row(1)).querySelector('.list-field-next_step');
 check(step()?.getClientRects().length,'The closed item shows its next step.');
 press(1,'feedback','Keep the filters.');
 await ready(undo,'Undo for feedback on the closed item',null);
 check(!step()?.getClientRects().length,'Feedback hides the previous next step.');
 undo().click();
 check(step()?.getClientRects().length,'Undo restores the previous next step.');
 await ready(()=>!thumb(1,'works').disabled,'the cancelled feedback',null);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_change_verdict_stays_in_place_during_the_save(self) -> None:
        # List 5921: a pressed change went away until its slow save ended.
        with (patch.object(list_page, 'SCRIPT', self.script_with_open_copy()),
              self.studio_linked_changes_fixture() as (_item, page, _status, _deliveries)):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 const shown=(number,action)=>Boolean(change(number)?.getClientRects().length) &&
  thumb(number,action).getAttribute('aria-pressed')==='true';
 const fetchPage=window.fetch.bind(window);
 const badge=number=>change(number).querySelector('.review-box-meta .list-state');
 const isOpen=badge=>badge?.textContent==='Open' && badge.classList.contains('change-open');
 const isDone=number=>badge(number)?.textContent==='Done' && !badge(number).classList.contains('change-open');
 const delayed=async(number,action,reply,duringSave)=>{
  const release=Promise.withResolvers();
  window.fetch=async(url,options)=>{
   if(url==='/console/studio/card' && options?.method==='POST') await release.promise;
   else return fetchPage(url,options);
   return reply ? reply() : fetchPage(url,options);
  };
  try{
   thumb(number,action).click();
   const pending=window.fixturePendingChange;
   const finished=new Promise(resolve=>pending.addEventListener('fixture-change-finished',resolve,{once:true}));
   await paint();
   check(shown(number,action),'C'+number+' shows '+action+' in its place at the press.');
   check(thumb(number,action).disabled,'C'+number+' accepts no second verdict during the save.');
   await duringSave?.();
   release.resolve();
   await finished;
  }finally{release.resolve();window.fetch=fetchPage;}
 };
 await delayed(1,'works',null,async()=>{
  check(heading()==='Changes · 1 of 5 closed','The count changes at the press.');
  const toggle=()=>row(1).querySelector('.list-toggle').click();
  toggle();await paint();toggle();
  await ready(()=>change(1)?.getClientRects().length,'the item after a close and an open',null);
  await openChange(1);
  check(isDone(1),'A card that opens during the save shows Done.');
  check(shown(1,'works') && heading()==='Changes · 1 of 5 closed','The opened item keeps the verdict of the active save.');
 });
 await readyAll({'the pressed mark':()=>shown(1,'works'),'the count':()=>heading()==='Changes · 1 of 5 closed',
                 'the enabled button':()=>!thumb(1,'works').disabled},'the saved Works verdict',null);
 for(const [number,action] of [[2,'works'],[4,'not works']]){
  await openChange(number);
  const originalBadge=badge(number);
  await delayed(number,action,()=>Response.json({reason:'The verdict could not save.'},{status:400}),()=>{
   check(action==='works' ? isDone(number) : isOpen(originalBadge),'The badge changes at the press.');
  });
  check(isOpen(originalBadge),'A failed save restores Open.');
  await ready(()=>!shown(number,action) && !thumb(number,action).disabled,'the change before the refused verdict',null);
  check(change(number).getClientRects().length && heading()==='Changes · 1 of 5 closed',
        'The refused verdict restores C'+number+' and the count.');
  const notice=change(number).querySelector('[data-change-notice]');
  check(!notice.hidden && notice.textContent==='The verdict could not save.','C'+number+' shows its failed save.');
 }
""")
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
            self.check_studio_linked_changes(r"""
 await openChange(1);
 const original=change(1);
 const copy=()=>dialog.querySelector('[data-studio-change="sdlc/C1"]');
 const down=card=>card.querySelector('[data-change-verdict="not works"]');
 const badge=card=>card.querySelector('.review-box-meta .list-state');
 const undo=()=>document.querySelector('[data-send-undo] button');
 const locked=card=>down(card).disabled && card.querySelector('[data-change-verdict="works"]').disabled;
 for(const fromDialog of [false,true,false]){
  const card=fromDialog ? copy() : original;
  down(card).click();
  const pending=window.fixturePendingChange;
  check(!!pending,'Each copy accepts a verdict after Undo.');
  if(!pending) break;
  await ready(undo,'the Undo button',null);
  if(!dialog.open) await window.openCopy(row(1).dataset.key);
  for(const shown of [original,copy()]){
   check(badge(shown).textContent==='Open' && badge(shown).classList.contains('change-open'),'Does not work shows Open.');
   check(locked(shown),'Neither copy accepts another verdict during the save.');
  }
  undo().click();
  for(const shown of [original,copy()]){
   check(locked(shown),'Both copies stay disabled until the server confirms Undo.');
   check(badge(shown).textContent==='Done' && !badge(shown).classList.contains('change-open'),'Undo restores Done.');
   check(shown.querySelector('.change-closed') && shown.querySelector('[data-change-verdict="works"][aria-pressed=true]'),
         'Undo restores the title and the Works verdict on both copies.');
  }
  await ready(()=>!down(original).disabled && !down(copy()).disabled,'the cancelled verdict',pending);
 }
 // The server refuses Undo before it returns the result of the send.
 const post=window.fetch,hold='a'.repeat(24),result=Promise.withResolvers();
 window.fetch=async(url,options)=>{
  if(url==='/console/studio/card' && options?.method==='POST')
   return Response.json({hold,seconds:10},{status:202,headers:{'X-Send-Hold':'held'}});
  if(url==='/send-hold/'+hold+'/undo') return Response.json({},{status:409});
  if(url==='/send-hold/'+hold) return result.promise;
  if(url==='/send-hold/'+hold+'/confirm') return Response.json({});
  return post(url,options);
 };
 try{
  down(original).click();
  const pending=window.fixturePendingChange;
  await ready(undo,'Undo for the late request',null);
  undo().click();
  for(const shown of [original,copy()])
   check(locked(shown) && badge(shown).textContent==='Done','Undo keeps the restored verdict locked before a late reply.');
  await ready(()=>down(original).getAttribute('aria-pressed')==='true','the repeated verdict',null);
  for(const shown of [original,copy()])
   check(locked(shown) && badge(shown).textContent==='Open' && down(shown).getAttribute('aria-pressed')==='true',
         'A failed Undo restores the pending verdict and keeps both copies disabled.');
  result.resolve(Response.json({reason:'The send failed.'},{status:400,headers:{'X-Send-Hold-Outcome':'result'}}));
  await ready(()=>!down(original).disabled && !down(copy()).disabled,'the end of the failed send',pending);
 }finally{window.fetch=post;}
 const third=dialog.querySelector('[data-studio-change="sdlc/C3"]');
 third.querySelector('summary').click();
 await ready(()=>third.querySelector('[data-review-form]'),'the open form before refusal',null);
""")
            self.assertEqual([change_review.current_verdict(change_page.answer_row(replace(page, rows=(row,)), row)).words
                              for row in ('C1', 'C2', 'C4')], ['works', '', ''])
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
            result = change_review.record_verdict(page.review_list, 'C3', 'works', NOW.date(), page.production)
            self.assertIsInstance(result, change_review.VerdictRecorded)
            self.check_studio_linked_changes(r"""
 const copy=number=>dialog.querySelector('[data-studio-change="sdlc/C'+number+'"]');
 const works=card=>card.querySelector('[data-change-verdict="works"]');
 const revision=card=>JSON.parse(card.querySelector('[data-change-quick]').dataset.changeQuick).revision;
 const stale=copy(3);
 const post=window.fetch;
 const form=stale.querySelector('[data-review-form]');
 let checkedRefresh=false;
 window.fetch=(url,options)=>{
  if(url==='/console/studio/card' && options?.method==='POST')
   return Promise.resolve(Response.json({reason:'The verdict changed.'},{status:400}));
  if(new URL(url,location.href).searchParams.has('item-state')){
   checkedRefresh=true;
   check(!form.elements.feedback.value,'The form has no words.');
   for(const action of ['feedback','question'])
    check(form.querySelector('[value="'+action+'"]').disabled,action+' stays disabled during the refusal refresh.');
  }
  return post(url,options);
 };
 try{
  stale.querySelector('[data-change-verdict="not works"]').click();
  await ready(()=>copy(3)!==stale && copy(3)?.querySelector('[data-change-notice]').textContent==='The verdict changed.',
              'the refreshed dialog after refusal');
 }finally{window.fetch=post;}
 check(checkedRefresh,'The dialog requested the item after the refusal.');
 check(works(copy(3)).getAttribute('aria-pressed')==='true','The refreshed dialog shows the server verdict.');
 check(dialog.querySelector('.list-changes>h3').textContent==='Changes · 2 of 5 closed','The count includes the server verdict.');
 const oldRow=change(5),oldRevision=revision(oldRow);
 works(copy(5)).click();
 await ready(()=>revision(copy(5))!==oldRevision,'the saved revision in the dialog');
 check(oldRow.isConnected && works(oldRow).disabled,'The old List row stays disabled until the refresh.');
 const savedRevision=revision(copy(5));
 close();
 await ready(()=>change(5) && change(5)!==oldRow && revision(change(5))===savedRevision,'the saved List revision',null);
 thumb(5,'not works').click();
 await ready(()=>thumb(5,'not works').getAttribute('aria-pressed')==='true' && !thumb(5,'not works').disabled,
             'the new verdict from the refreshed List row');
""")
            row = change_page.answer_row(replace(page, rows=('C5',)), 'C5')
            self.assertEqual(change_review.current_verdict(row).words, 'not works')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_change_takes_a_new_verdict_after_the_list_changes_during_the_read(self) -> None:
        # List 6159: the read after the save failed, so the buttons stayed disabled until the periodic read.
        render = serve.ReviewLinksServer.studio_document
        saved = threading.Event()
        changed: set[int] = set()

        def change_during_first_read(server: serve.ReviewLinksServer, query: str) -> bytes:
            reader = threading.get_ident()
            if saved.is_set() and reader not in changed:
                changed.add(reader)
                raise record_store.ReviewSourceRevisionChanged("The Change Review list changed during indexing")
            return render(server, query)

        def mark_saved(cache: studio_cache.StudioPageCache) -> None:
            before_reply(cache)
            saved.set()

        before_reply = studio_cache.StudioPageCache.before_save_reply
        with (patch.object(serve.ReviewLinksServer, "studio_document", change_during_first_read),
              patch.object(studio_cache.StudioPageCache, "before_save_reply", mark_saved),
              self.studio_linked_changes_fixture()):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 thumb(1,'works').click();
 await readyAll({'the pressed mark':()=>thumb(1,'works').getAttribute('aria-pressed')==='true',
                 'the count':()=>heading()==='Changes · 1 of 5 closed',
                 'the enabled button':()=>!thumb(1,'works').disabled},'the saved Works verdict',null);
""")
            self.assertTrue(changed)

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
 // The icon shows the check at the press. The new card makes the icon unavailable.
 await ready(()=>icon(2,'Showrunner checks').getAttribute('aria-disabled')==='true','the showrunner check',null);
 check(heading()==='Changes · 1 of 4 closed','The count includes only the Works verdict of a change that is not withdrawn.');
 check(!change(3),'A withdrawn change has no row.');
 const details=change(2).querySelector('details');
 if(details.open) details.querySelector('summary').click();
 const fetchPage=window.fetch.bind(window),posts=[];
 window.fetch=(url,options)=>{
  if(url===reviewPagePath && options?.method==='POST') posts.push(new URLSearchParams(options.body).get('outcome'));
  return fetchPage(url,options);
 };
 try{
  for(const [number,label] of [[2,'Showrunner checks']]){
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
    def test_browser_change_notice_after_save_proof_and_undo(self) -> None:
        script = self.script_with_open_copy().replace(
            "const savedStudioTop=", "window.listRefresh=()=>pageRefresh;const savedStudioTop=", 1)
        with patch.object(list_page, "SCRIPT", script), self.studio_linked_changes_fixture():
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
            self.check_studio_linked_changes(r"""
 await window.openCopy(row(1).dataset.key);
 const copy=await readyLinkedItem();
 const card=copy.querySelector('[data-studio-change="sdlc/C5"]');
 card.querySelector('summary').click();
 const send=()=>card.querySelector('button[value="feedback"]');
 await ready(send,'the feedback form');
 const box=send().form.elements.feedback;
 box.value='Keep the width.';
 box.dispatchEvent(new Event('input',{bubbles:true}));
 send().click();
 const undo=()=>document.querySelector('[data-send-undo] button');
 await ready(undo,'Undo for C5');
 undo().click();
 await ready(()=>card.querySelector('[data-change-notice]').textContent==='Undone. Edit and send again.' &&
             !card.dataset.changeSaving,'the Undo notice');
 close();
 await openRow(row(1));
 await openChange(4);
 const notice=n=>change(n).querySelector('[data-change-notice]');
 const post=window.fetch,proof=Promise.withResolvers(),page=window.listRefresh(),refresh=page.refresh;
 let refreshed;
 window.fetch=async(url,options)=>{
  if(url===reviewSaveFailurePath) return proof.promise;
  if(url!=='/console/studio/card' || options?.method!=='POST') return post(url,options);
  const headers=new Headers(options.headers);
  headers.delete('X-Undo-Hold');
  headers.delete('X-Undo-Request');
  const response=await post(url,{...options,headers});
  check(response.ok && (await response.json()).answer,'The server saved the verdict.');
  return Response.json(null);
 };
 try{
  thumb(4,'works').click();
  await ready(()=>notice(4).textContent==='The server did not confirm the save.','the unconfirmed verdict');
  page.refresh=force=>refreshed=refresh(force);
  proof.resolve(Response.json({outcome:'saved',words_saved:true}));
  await ready(()=>notice(4).hidden,'the cleared notice',null);
  check(refreshed,'The proof starts a List refresh.');
  await refreshed;
  if(refreshed) await ready(()=>change(4)?.querySelector('.studio-change-card'),'the refreshed change',null);
  check(thumb(4,'works').getAttribute('aria-pressed')==='true','The item shows the saved verdict.');
  check(notice(5).hidden,'The refreshed item has no Undo notice.');
 }finally{window.fetch=post;page.refresh=refresh;}
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_change_refresh_error_ends_at_the_next_refresh(self) -> None:
        with (patch.object(list_page, "SCRIPT", self.script_with_open_copy()),
              self.studio_linked_changes_fixture()):
            self.check_studio_linked_changes(r"""
 await window.openCopy(row(1).dataset.key);
 const copy=await readyLinkedItem();
 const card=n=>copy.querySelector('[data-studio-change="sdlc/C'+n+'"]');
 const notice=n=>card(n).querySelector('[data-change-notice]');
 const pressWorks=n=>card(n).querySelector('[data-change-verdict="works"]').click();
 const post=window.fetch,original=card(3),reason='The verdict changed.';
 let failRefresh=true;
 window.fetch=(url,options)=>{
  if(failRefresh && String(url).includes('?item-state=')) return Promise.resolve(new Response(null,{status:503}));
  if(url!=='/console/studio/card' || options?.method!=='POST') return post(url,options);
  const refused=new URLSearchParams(options.body).get('row')==='sdlc/C4';
  return Promise.resolve(refused ? Response.json({reason},{status:400}) :
   Response.json({answer:'works',words_saved:true}));
 };
 try{
  pressWorks(3);
  await ready(()=>notice(3).textContent==='Saved; the change could not refresh.','the refresh error after a save');
  pressWorks(4);
  await ready(()=>notice(4).textContent===reason+' The item could not refresh.','the refresh error after a refusal');
  failRefresh=false;
  pressWorks(5);
  await ready(()=>card(3) && card(3)!==original,'the refreshed item');
  check(notice(3).hidden && !notice(3).textContent,'The refresh clears the error after a save.');
  check(!notice(4).hidden && notice(4).textContent===reason,'The refresh keeps only the refusal.');
 }finally{window.fetch=post;close();}
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_change_saves_new_feedback_after_retry(self) -> None:
        self.check_change_feedback_after_retry(collapsed=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_collapsed_change_saves_new_feedback_after_retry(self) -> None:
        self.check_change_feedback_after_retry(collapsed=True)

    def check_change_feedback_after_retry(self, *, collapsed: bool) -> None:
        from scripts.message.send import RELAY_FAILED
        deliver = change_page.deliver_with_outcome
        finish = "answer.finish(result,saved || result?.words_saved===true);"
        script = self.script_with_open_copy().replace(finish, finish + "window.changeFinished(result);", 1)
        with (patch.object(list_page, "SCRIPT", script),
              self.studio_linked_changes_fixture() as (_, page, _status, deliveries)):
            confirm = change_page.deliver_with_outcome
            first_delivery = True

            def fail_first(message: change_page.MessageDelivery | change_page.NoMessageDelivery,
                           status: change_page.DeliveryStatus) -> change_page.DeliveryOutcome:
                nonlocal first_delivery
                if not first_delivery:
                    return confirm(message, status)
                first_delivery = False
                failures = [OSError("Owner unavailable."), change_page.FinalSendFailure(RELAY_FAILED)]
                with (patch.object(change_page, "send_to_staff", side_effect=failures),
                      patch.object(status, "send_pending_alerts"), patch.object(change_page, "alert_delivery_failures")):
                    return deliver(message, status)

            with patch.object(change_page, "deliver_with_outcome", side_effect=fail_first):
                self.check_studio_linked_changes(r"""
 const collapsed=__COLLAPSED__;
 if(collapsed) await openRow(row(1));
 await window.openCopy(row(1).dataset.key);
 const copy=await readyLinkedItem();
 const card=()=>dialog.open ? copy.querySelector('[data-studio-change="sdlc/C4"]') : change(4);
 const form=()=>card().querySelector('[data-review-form]');
 const notice=()=>card().querySelector('[data-change-notice]').textContent;
 const edit=text=>{
  form().elements.feedback.value=text;
  form().elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 };
 const post=window.fetch;
 window.fetch=(url,options)=>{
  if(url!=='/console/studio/card' || options?.method!=='POST') return post(url,options);
  const headers=new Headers(options.headers);
  headers.delete('X-Undo-Hold');
  headers.delete('X-Undo-Request');
  headers.set('X-Review-Delivery-Result','1');
  return post(url,{...options,headers});
 };
 try{
  const submitChange=async button=>{
   if(card().dataset.changeSaving) throw new Error('The card still blocks the next press.');
   if(!button || button.disabled) throw new Error('The action is unavailable. '+notice());
   const done=Promise.withResolvers();
   window.changeFinished=done.resolve;
   button.click();
   const result=await done.promise;
   delete window.changeFinished;
   if(dialog.open) await ready(form,'the current feedback form',null);
   return result;
  };
  const send=()=>submitChange(form().querySelector('button[value="feedback"]'));
  card().querySelector('summary').click();
  await ready(form,'the feedback form');
  const first='Keep the width.',newer='Change the height.';
  edit(first);
  const failed=await send();
  check(failed.send_failure==='Delivery failed: Owner unavailable.','The first delivery failed. '+notice());
  if(collapsed){
   close();
   await refreshList();
   check(!card().querySelector('details').open && !form(),'The List change has no loaded form.');
  }else edit(newer);
  const original=card();
  const retried=await submitChange(card().querySelector('[data-review-feedback-retry]'));
  check(retried.words_saved,'Retry sent the first words. '+notice());
  if(collapsed){
   await refreshList();
   check(card()===original,'The List keeps the card with the same revision.');
   await openChange(4);
   edit(newer);
  }else{
   check(notice()==='Sent the original words. Your new words are in the box.','The window shows the Retry result.');
   check(form().elements.feedback.value===newer,'The box keeps the newer words.');
  }
  const saved=await send();
  if(collapsed){
   await refreshList();
   await openChange(4);
  }
  check(saved?.answer==='feedback sent' && !notice() && card().querySelector('.studio-change-card').textContent.includes(newer),
        'The server accepts the newer feedback. '+notice()+' '+saved?.reason);
 }finally{window.fetch=post;if(dialog.open) close();}
""".replace("__COLLAPSED__", json.dumps(collapsed)))
            self.assertEqual(len(deliveries), 2)
            row = next(row for row in change_review.review_rows(page.review_list) if row["#"] == "C4")
            self.assertEqual([event.words for event in review_events.decode(row["Review log"])],
                             ["feedback: Keep the width.", "feedback: Change the height."])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_change_retry_keeps_newer_words_from_the_window(self) -> None:
        target = self.add("Check the window", list_records.ItemState.DELIVERED, owner=OTHER.id)
        _ = self.add("Cover the editor")
        finish = "answer.finish(result,saved || result?.words_saved===true);"
        script = self.script_with_open_copy().replace(
            finish, finish + "if(data.has('feedback_retry')) window.retryFinished();", 1)
        with patch.object(list_page, "SCRIPT", script), self.studio_linked_changes_fixture(target):
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 await openChange(4);
 const first='Keep the width.',newer='Change the height.',reason='Delivery failed: No recipient.';
 const card=item=>item.querySelector('[data-studio-change="sdlc/C4"]');
 const notice=item=>card(item).querySelector('[data-change-notice]');
 const box=item=>card(item).querySelector('[data-review-form]').elements.feedback;
 const retry=item=>card(item).querySelector('[data-review-feedback-retry]');
 const edit=(item,text)=>{
  box(item).value=text;
  box(item).dispatchEvent(new Event('input',{bubbles:true}));
 };
 const openCopy=async()=>{
  await window.openCopy(row(1).dataset.key);
  const item=await readyLinkedItem();
  const details=card(item).querySelector('details');
  if(!details.open) details.querySelector('summary').click();
  await ready(()=>card(item).querySelector('[data-review-form]'),'the window form',null);
  return item;
 };
 const post=window.fetch,delivery=Promise.withResolvers(),other=Promise.withResolvers(),done=Promise.withResolvers();
 const retries=[];
 window.retryFinished=done.resolve;
 window.fetch=(url,options)=>{
  if(url!=='/console/studio/card' || options?.method!=='POST') return post(url,options);
  const data=new URLSearchParams(options.body);
  if(data.get('row')==='sdlc/C5') return other.promise.then(()=>post(url,options));
  if(!data.has('feedback_retry')) return delivery.promise;
  retries.push(data.get('feedback'));
  return Promise.resolve(Response.json({answer:'feedback sent',words_saved:true,action_feedback:true}));
 };
 try{
  const copy=await openCopy();
  thumb(5,'works').click();
  const finished=ready(()=>true,'the save of C5');
  edit(copy,first);
  card(copy).querySelector('button[value="feedback"]').click();
  copy.querySelector('[data-edit-description]').click();
  await window.openCopy(row(2).dataset.key);
  check(!copy.isConnected,'The second item covers the editor.');
  delivery.resolve(Response.json({action_feedback:true,words_saved:true,send_failure:reason}));
  await ready(()=>retry(row(1)) && !change(4).dataset.changeSaving,'Retry in the List',null);
  close();
  check(copy.isConnected && notice(copy).textContent===reason && retry(copy) && !card(copy).dataset.changeSaving,
        'The restored editor shows the failure and lets the user retry.');
  edit(copy,newer);
  close();
  retry(row(1)).click();
  await done.promise;
  check(retries.length===1 && retries[0]===first,'Retry sends the original words once.');
  check(box(row(1)).value===newer,'The List box shows the newer words before the refresh.');
  check(notice(row(1)).textContent==='Sent the original words. Your new words are in the box.',
        'The List shows the result of Retry.');
  other.resolve();
  await finished;
  await openChange(4);
  check(box(row(1)).value===newer,'The refreshed List box shows the newer words.');
  const reopened=await openCopy();
  check(box(reopened).value===newer,'The draft keeps the newer words.');
  check(notice(reopened).hidden && !retry(reopened),'The new card has no Retry result.');
  close();
 }finally{window.fetch=post;delete window.retryFinished;}
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_change_failure_survives_another_verdict(self) -> None:
        with (patch.object(list_page, "SCRIPT", self.script_with_open_copy()),
              self.studio_linked_changes_fixture()):
            for action, first, refused in (
                ("not works", "A", False),
                ("not works", "B", False),
                ("not works", "A", True),
                ("feedback", "A", False),
                ("feedback", "B", False),
                ("feedback", "A", True),
            ):
                with self.subTest(action=action, first=first, refused=refused):
                    self.reload_studio()
                    self.check_studio_linked_changes(r"""
 const [action,first,refused]=__CASE__,retry=action==='feedback';
 await window.openCopy(row(1).dataset.key);
 const copy=await readyLinkedItem();
 const card=n=>copy.querySelector('[data-studio-change="sdlc/C'+n+'"]');
 const original=card(4),words='Keep the width.',reason='Delivery failed: No recipient.';
 const quick=()=>card(4).querySelector('[data-change-verdict="not works"]');
 const feedback=()=>card(4).querySelector('button[value="feedback"]');
 if(action==='feedback'){
  original.querySelector('summary').click();
  await ready(feedback,'the feedback form');
 }else check(!original.querySelector('[data-review-form]'),'C4 starts closed without a form.');
 const field=action==='feedback' ? feedback().form.elements.feedback :
  recordDetails(copy).querySelector('[data-feedback-form]').elements.words;
 field.value=words;
 field.dispatchEvent(new Event('input',{bubbles:true}));
 const post=window.fetch,A=Promise.withResolvers(),B=Promise.withResolvers(),again=Promise.withResolvers();
 const requests=[];
 window.fetch=(url,options)=>{
  if(url!=='/console/studio/card' || options?.method!=='POST') return post(url,options);
  const body=new URLSearchParams(options.body);
  if(body.get('row')==='sdlc/C5') return B.promise;
  requests.push(body);
  return requests.length===1 ? A.promise : again.promise;
 };
 try{
  (action==='feedback' ? feedback() : quick()).click();
  card(5).querySelector('[data-change-verdict="works"]').click();
  const fail=async()=>{
   const result={answer:action,words_saved:true,delivery_pending:false,send_failure:reason};
   if(retry) Object.assign(result,{answer:'feedback sent',action_feedback:true,words_receipt:true,words_delivery:'failed'});
   A.resolve(Response.json(result));
   await ready(()=>!card(4).dataset.changeSaving,'the failure of C4',null);
  };
  const refresh=async()=>{
   B.resolve(refused ? Response.json({reason:'The verdict changed.'},{status:400}) :
    Response.json({answer:'works',words_saved:true}));
   await ready(()=>card(4) && card(4)!==original,'the new C4 card');
  };
  if(first==='A'){await fail();await refresh();}
  else{await refresh();await fail();}
  const notice=()=>card(4).querySelector('[data-change-notice]');
  const buttons=()=>card(4).querySelectorAll('[data-review-feedback-retry]');
  check(notice().textContent===reason && notice().getClientRects().length,'C4 shows the delivery failure.');
  if(retry) check(buttons().length===1 && buttons()[0].getClientRects().length,'C4 shows one Retry button.');
  else check(!buttons().length,'Does not work has no Retry button.');
  (retry ? buttons()[0] : quick()).click();
  check(notice().hidden && !buttons().length,'The next press clears the failure and Retry.');
  again.resolve(Response.json({answer:action,words_saved:true}));
  await ready(()=>!card(4).dataset.changeSaving,'the next save of C4');
  check(requests.length===2 && requests[1].has('feedback_retry')===retry,'C4 sends one more request.');
  if(retry) check(requests[1].get('feedback')===words && requests[1].get('outcome')===action,
                 'Retry sends the original words and action.');
  check(notice().hidden && !buttons().length,'The failure stays clear after the save.');
 }finally{window.fetch=post;close();}
""".replace("__CASE__", json.dumps([action, first, refused])))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_feedback_undo_keeps_the_repair_and_delivery_failure(self) -> None:
        with (patch.object(list_page, "SCRIPT", self.script_with_open_copy()),
              self.studio_linked_changes_fixture() as (item, _page, _status, _deliveries)):
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
            for number, case in ((4, "window"), (3, "table")):
                if case == "table":
                    _ = the_list.update(MORTY.id, item.id, {"state": list_records.ItemState.DELIVERED,
                                        "next_step": item.next_step}, source=OTHER.name)
                self.check_studio_linked_changes(r"""
 const scenario='__CASE__',number=__NUMBER__,overlay=scenario!=='table';
 await refreshList();
 await openRow(row(1));
 if(overlay) await window.openCopy(row(1).dataset.key);
 const copy=overlay ? await readyLinkedItem() : null;
 const shown=()=>copy || row(1);
 const card=n=>shown().querySelector('[data-studio-change="sdlc/C'+n+'"]');
 const step=()=>shown().querySelector('[data-label="Next step"]').textContent;
 const undo=()=>document.querySelector('[data-send-undo] button');
 const feedback=async()=>{
  const details=card(5).querySelector('details');
  if(!details.open) details.querySelector('summary').click();
  const button=()=>card(5).querySelector('button[value="feedback"]');
  await ready(button,'the feedback form',null);
  const box=button().form.elements.feedback;
  box.value='Keep the width.';
  box.dispatchEvent(new Event('input',{bubbles:true}));
  button().click();
  await ready(undo,'Undo for C5',null);
 };
 const notice=()=>card(5)?.querySelector('[data-change-notice]')?.textContent;
 if(overlay){
  const panel=()=>recordDetails(shown()).querySelector('.list-field-next_step')?.textContent;
  const before=step(),section=panel(),old=card(5);
  await feedback();
  undo().click();
  await ready(()=>!card(5)?.dataset.changeSaving && notice()==='Undone. Edit and send again.','the Undo notice',null);
  check(card(5)===old && shown().dataset.state==='Delivered' && step()===before && panel()===section,
        'Undo alone restores the original item and panel.');
 }
 const repairForm=()=>card(number).querySelector('[data-review-form]');
 if(overlay){
  card(number).querySelector('summary').click();
  await ready(repairForm,'the form for C4',null);
 }
 const post=window.fetch,release=Promise.withResolvers();
 window.fetch=async(url,options)=>{
  if(url==='/console/studio/card' && new URLSearchParams(options?.body).get('outcome')==='not works'){
   const headers=new Headers(options.headers);
   headers.delete('X-Undo-Hold');
   headers.delete('X-Undo-Request');
   const response=await post(url,{...options,headers});
   await release.promise;
   if(!response.ok) return response;
   return Response.json({...await response.json(),words_saved:false,send_failure:'Delivery failed.'});
  }
  return post(url,options);
 };
 try{
  card(number).querySelector('[data-change-verdict="not works"]').click();
  const finished=ready(()=>true,'the saved verdict');
  await feedback();
  release.resolve();
  await finished;
  const failure=()=>card(number).querySelector('[data-change-notice]').textContent;
  check(failure()==='Delivery failed.',scenario+' shows the delivery failure.');
  const old=card(5),form=repairForm();
  undo().click();
  check(shown().dataset.state!=='Delivered',scenario+' keeps the repair at Undo.');
  await ready(()=>overlay ? !card(5)?.dataset.changeSaving && notice()==='Undone. Edit and send again.' :
              card(5) && card(5)!==old,'the result of Undo in '+scenario,null);
  if(overlay){
   check(form && repairForm()===form,'Undo of C5 keeps the C4 form.');
   check(failure()==='Delivery failed.','Undo of C5 keeps the C4 delivery failure.');
  }
  check(shown().dataset.state==='Working',scenario+' keeps the saved state.');
  check(!JSON.parse(shown().dataset.marks).includes('Needs me'),scenario+' clears Needs me.');
  check(step()==='The team repairs the change.',scenario+' keeps the repair step.');
 }finally{window.fetch=post;if(overlay) close();}
""".replace("__CASE__", case).replace("__NUMBER__", str(number)))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(saved.state, list_records.ItemState.WORKING)
                self.assertEqual(saved.next_step, "The team repairs the change.")
                self.assertNotIn(list_records.ItemMark.NEEDS_ME, saved.marks)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_feedback_returns_the_item_to_working(self) -> None:
        with (patch.object(list_page, "SCRIPT", self.script_with_open_copy()),
              self.studio_linked_changes_fixture() as (item, _page, _status, deliveries)):
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
            self.check_studio_linked_changes(r"""
 await openRow(row(1));
 const undos=()=>[...document.querySelectorAll('[data-send-undo] button')];
 const teamLine=n=>change(n).querySelector('summary .change-feedback')?.textContent==='Your feedback is with the team.';
 const step=item=>item.querySelector('[data-label="Next step"]').textContent;
 const previousStep=step(row(1));
 for(const [first,last] of [[2,3],[3,2]]){
  const controls={};
  for(const n of [2,3]){
   await openChange(n);
   const before=undos();
   press(n,'feedback','Keep the label on C'+n);
   await ready(()=>undos().some(button=>!before.includes(button)),'Undo for C'+n);
   controls[n]=undos().find(button=>!before.includes(button));
   check(teamLine(n),'C'+n+' shows the line before the save.');
   check(step(row(1))==='The team answers your feedback.','The row shows the next step at the press.');
  }
  await window.openCopy(row(1).dataset.key);
  const copy=await readyLinkedItem();
  controls[first].click();
  check(state()==='Working' && row(1).dataset.feedbackPending==='true','One press still holds Working.');
  check(!teamLine(first) && teamLine(last),'Only the active change keeps the line.');
  controls[last].click();
  check(state()==='Delivered' && !row(1).dataset.feedbackPending,'The last Undo restores Delivered.');
  check(!teamLine(last),'The last Undo restores the title.');
  check(copy.dataset.state==='Delivered' && !copy.dataset.feedbackPending,'Undo restores the new copy.');
  check([row(1),copy].every(item=>step(item)===previousStep),'Undo restores the next step in both copies.');
  close();
  await ready(()=>[2,3].every(n=>!change(n).dataset.changeSaving) && !undos().length,'both confirmed Undo presses');
 }
 await window.openCopy(row(1).dataset.key);
 const copy=await readyLinkedItem();
 const card=n=>copy.querySelector('[data-studio-change="sdlc/C'+n+'"]');
 const send=async n=>{
  const details=card(n).querySelector('details');
  if(!details.open) details.querySelector('summary').click();
  const control=()=>card(n).querySelector('button[value="feedback"]');
  await ready(control,'the feedback form in the copy');
  const box=control().form.elements.feedback;
  box.value='Keep C'+n;
  box.dispatchEvent(new Event('input',{bubbles:true}));
  control().click();
 };
 const post=window.fetch;
 try{
  for(const saved of [false,true]){
   const result=Promise.withResolvers();
   window.fetch=(url,options)=>url==='/console/studio/card' && options?.method==='POST' &&
    new URLSearchParams(options.body).get('row')==='sdlc/C4' ? result.promise : post(url,options);
   await send(4);
   await send(5);
   await ready(()=>undos().length===1,'Undo for C5');
   const reason=saved ? 'Delivery failed.' : 'The change could not save.';
   const original=card(4);
   result.resolve(saved ? Response.json({action_feedback:true,words_saved:true,send_failure:reason}) :
    Response.json({reason},{status:400}));
   await ready(()=>card(4) && (saved || card(4)!==original) &&
    card(4).querySelector('[data-change-notice]')?.textContent.includes(reason),'the feedback result');
   check(copy.dataset.state==='Working' && state()==='Working','C5 keeps both copies Working after the reply.');
   if(saved){
    check(card(4).querySelector('[data-review-feedback-retry]'),'The page offers Retry.');
    check(card(4).querySelector('[data-review-form]').elements.feedback.value==='Keep C4','The box keeps the words.');
   }
   undos()[0].click();
   const expected=saved ? 'Working' : 'Delivered';
   check(copy.dataset.state===expected && state()===expected,'Undo after the reply restores '+expected+'.');
   check(teamLine(4)===saved,'The line follows the save result.');
   await ready(()=>!card(5)?.dataset.changeSaving && !undos().length,'the confirmed Undo for C5');
  }
 }finally{window.fetch=post;close();}
 await refreshList();
 document.querySelector('[data-filter-row="show"] [data-filter-value="delivered"]').click();
 await openRow(row(1));
 await openChange(1);
 check(sendReceiver(button(1,'feedback'))==='builds and morty','Feedback names both recipients.');
 press(1,'feedback','Keep the window open.');
 const undo=()=>document.querySelector('[data-send-undo] button');
 await ready(undo,'Undo for feedback');
 check(state()==='Working','The item shows Working before the save.');
 check(!row(1).getClientRects().length,'Feedback hides the item before the save.');
 undo().click();
 await ready(()=>state()==='Delivered' && row(1).getClientRects().length,'Delivered after Undo');
 await ready(()=>!undos().length && !change(1).dataset.changeSaving,'the confirmed Undo for C1');
 for(const [number,order] of [[4,'repair first'],[3,'Undo first'],[2,'repair fails']]){
  await openRow(row(1));
  await openChange(5);
  const repair=Promise.withResolvers();
  const failed=order==='repair fails';
  window.fetch=(url,options)=>{
   if(url==='/console/studio/card' && options?.method==='POST'){
    const key=new URLSearchParams(options.body).get('row');
    if(key==='sdlc/C'+number) return repair.promise;
    if(failed && key==='sdlc/C5') return Promise.resolve(Response.json({answer:'feedback sent',words_saved:true}));
   }
   return post(url,options);
  };
  try{
   thumb(number,'not works').click();
   const pending=window.fixturePendingChange;
   press(5,'feedback','Keep the width.');
   if(!failed) await ready(undo,'Undo while the repair saves',null);
   await window.openCopy(row(1).dataset.key);
   const opened=await readyLinkedItem();
   if(failed) await ready(()=>!row(1).dataset.feedbackPending && teamLine(5),'the saved feedback',null);
   if(order==='Undo first'){
    undo().click();
    await ready(()=>!undos().length && !change(5)?.dataset.changeSaving,'Undo before the repair',null);
   }
   const finished=ready(()=>true,'the repair reply',pending);
   repair.resolve(failed ? Response.json({reason:'The repair failed.'},{status:400}) :
    Response.json({answer:'not works',words_saved:true}));
   await finished;
   if(order==='repair first'){
    check(step(row(1))==='The team answers your feedback.','Pending feedback keeps its step.');
    undo().click();
    check(state()==='Working','Undo keeps the saved repair in Working.');
   }
   const expected=failed ? 'The team answers your feedback.' : 'The team repairs the change.';
   for(const shown of [row(1),opened]){
    check(shown.dataset.state==='Working',order+' keeps Working.');
    check(step(shown)===expected,order+' shows '+expected);
    check(JSON.parse(shown.dataset.sortValues)[6]===expected.toLowerCase(),order+' sorts by the saved step.');
   }
   if(!failed) await ready(()=>!undos().length && !change(5)?.dataset.changeSaving,'the confirmed Undo after the repair');
  }finally{window.fetch=post;close();}
  await refreshList();
 }
""")
            _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
            self.check_studio_linked_changes(r"""
 document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
 await openRow(row(1));
 await openChange(1);
 await ready(()=>!button(1,'feedback').form.elements.feedback.readOnly && !change(1).dataset.changeSaving,'the restored form');
 press(1,'feedback','Keep the window open.');
 await ready(()=>[...document.querySelectorAll('[data-report-receipt] span')].some(text=>
   text.textContent==='Sent to builds and morty. The change comes back to you with their answer.'),'the team receipt');
 await ready(()=>change(1)?.querySelector('summary')?.textContent.includes('Your feedback is with the team.'),'the team line');
 check(!change(1).querySelector('[aria-pressed=true]'),'Feedback selects no thumb.');
""")
            self.assertEqual(len(deliveries), 1)
            for state in (list_records.ItemState.DELIVERED, list_records.ItemState.WORKING):
                _ = the_list.update(MORTY.id, item.id, {"state": state}, source=OTHER.name)
                self.check_studio_linked_changes(r"""
 await refreshList();
 await openRow(row(1));
 await ready(()=>change(1)?.querySelector('summary'),'the change row');
 check(!change(1).textContent.includes('Your feedback is with the team.'),'Delivery ends the team line.');
""")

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
 check(state()==='Working' && heading()==='Changes · 1 of 5 closed' && !!button(5,'question') &&
       change(5).querySelector('summary').textContent.includes('Your feedback is with the team.'),
       'Feedback gives the team the item and leaves the change open.');
 press(5,'question','Does New item also work from the Images page?');
 await ready(()=>change(5).querySelector('[data-change-exchange]'),'the saved question');
""")
            self.reply_to_work_question(item, 'C5', 'Yes. The Images page keeps the button above the dialog.')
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
 document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();await paint();
 await openChange(5);
 press(5,'question','Does the button remain at the top?');
 await ready(()=>change(5).querySelector('[data-change-exchange]')?.textContent.includes('Does the button remain at the top?'),
             'the second question');
 check(!change(5).querySelector('summary [data-new-answer]'),'A second question reads the first answer.');
 check(change(5).querySelector('[data-change-exchange]').textContent.includes('The Images page keeps the button'),
       'The first answer stays visible.');
 check(document.getElementById('filter-show-answered').dataset.filterCount==='0' &&
       document.getElementById('filter-show-answering').dataset.filterCount==='1',
       'Only Answering includes the open follow-up.');
""")
            self.reply_to_work_question(item, 'C5', 'Yes. The button remains at the top.')
            self.check_studio_linked_changes(r"""
 turn();
 await ready(()=>change(5).querySelector('summary [data-new-answer]'),'the second answer');
 const fetchPage=window.fetch;
 let readRequest;
 window.fetch=(path,options)=>{
  const response=fetchPage(path,options);
  if(options?.method==='POST' && new URLSearchParams(options.body).get('action')==='read')
   readRequest=response;
  return response;
 };
 try{itemRead().click();}finally{window.fetch=fetchPage;}
 if(!(await readRequest)?.ok) throw new Error('Mark read did not save.');
 await ready(()=>!row(1).hidden && !change(5).querySelector('summary [data-new-answer]'),'the item Mark read');
 await ready(()=>change(1).getClientRects().length,'the open item');
 // A verdict reads the answers of the item, so it comes after the Mark read check.
 thumb(3,'not works').click();
 await ready(()=>thumb(3,'not works').getAttribute('aria-pressed')==='true','a verdict after the check');
 thumb(1,'not works').click();
 await ready(()=>heading()==='Changes · 0 of 5 closed','changing a Works verdict');
 check(thumb(1,'not works').getAttribute('aria-pressed')==='true','A second verdict changes the selected thumb.');
""")
        fault, = [delivery for delivery in deliveries if 'The recipient picker still closes.' in delivery.message]
        self.assertEqual(fault.recipients, (OTHER.id, MORTY.id))
        self.assertEqual(list_records.load(MORTY.id, item.id).state, list_records.ItemState.WORKING)
        self.assertEqual({row['#'] for row in change_review.review_snapshot(page.review_list).pending},
                         {f'C{number}' for number in range(1, 6)})

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_review_window_clears_frozen_controls(self) -> None:
        review = investigation.write_record(OWNER.id, "Check the result", "Read the review.", waiting_why="Work continues.")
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
        _ = the_list.update(MORTY.id, list_records.load(MORTY.id, 'L3').id, {'related_to': (1,)}, source='morty')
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
 const frame=linkedIcon.closest('.sequence-scroll'), savedHeight=frame.style.maxHeight;
 const tipIsVisible=()=>{
  const bounds=linkedIcon.getBoundingClientRect(), tip=getComputedStyle(linkedIcon,'::after');
  // The tooltip uses border-box, so its height and width include the padding and the border.
  const height=parseFloat(tip.height), width=parseFloat(tip.width);
  const x=bounds.left+parseFloat(tip.left), y=bounds.bottom-parseFloat(tip.bottom)-height;
  return tip.boxSizing==='border-box' && [x+5,x+width-5].every(left=>
   [y+5,y+height-5].every(top=>document.elementFromPoint(left,top)===linkedIcon));
 };
 try{
  scrollBy({top:linkedIcon.getBoundingClientRect().top-header.getBoundingClientRect().bottom-8,behavior:'instant'});
  await paint();
  const bounds=linkedIcon.getBoundingClientRect(), gap=bounds.top-header.getBoundingClientRect().bottom;
  check(gap>=6 && gap<=10,'The icon sits just below the sticky header.');
  check(tipIsVisible(),'The full tooltip is visible beside the sticky header.');
  scrollBy({top:-200,behavior:'instant'});
  await paint();
  check(tipIsVisible(),'The full tooltip is visible after a page scroll.');
  frame.style.maxHeight='150px';
  frame.scrollBy({top:linkedIcon.getBoundingClientRect().top-frame.getBoundingClientRect().top-8,behavior:'instant'});
  await paint();
  const inset=linkedIcon.getBoundingClientRect().top-frame.getBoundingClientRect().top;
  check(inset>=6 && inset<=10,'The icon sits just below the top of the frame.');
  check(tipIsVisible(),'The full tooltip is visible at the top of the frame.');
 }finally{
  hitTest.remove();
  frame.style.maxHeight=savedHeight;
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
  check(new URLSearchParams(options.body).get('words')==='I will use that width.','Mark read sends the words beside it.');
  if(++posts===1) return Promise.resolve(Response.json({state:'read'}));
  return Promise.resolve(Response.json({words_saved:true,item_state:'Closed',unread:'false',detail_closed:true,
   reply_chip:'closed',reply_pill:'closed'}));
 };
 words.value='I will use that width.';words.dispatchEvent(new Event('input',{bubbles:true}));
 check(!ask.disabled,'Words enable Ask a follow-up.');
 submit.click();
 await until(()=>posts===1 && !form.dataset.sending && !submit.disabled);
 const notice=form.querySelector('[data-send-status]');
 check(notice.hidden && !notice.textContent,'An unconfirmed save shows no error.');
 check(words.value==='I will use that width.','An unconfirmed save keeps the draft.');
 submit.click();
 await until(()=>item.dataset.state==='Closed');
 check(words.value==='' && posts===2,'A confirmed save clears the submitted words.');
""")

        for dismiss in (False, True):
            with self.subTest(change="Go ask after the read form opens", dismiss=dismiss):
                news = console.NewsRequest(self.root / "reviews")
                previous = list_page.waiting_updates(news)
                exchange = replace(answered, source_key=f"submission/question/read-close-{dismiss}")
                with the_list.lock_exchange_source(exchange.source_key) as source:
                    destination = the_list.file_exchanges(source, (exchange,), exchange.question,
                        linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
                item = list_records.load(destination.keeper, f"L{destination.number}")
                with (patch.object(settings_page, "studio_shows_closed", return_value=True),
                      self.studio_review_server() as origin):
                    self.open_studio_review_fixture(origin, "#show=answered")
                    self.studio_review_check(f"await openRow(row({item.number}));")
                    _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.GO, target=OWNER.id,
                                         what="Run the gate.", why="The layout fits.", config=False,
                                         requester=MORTY.id, source=MORTY.name)
                    self.studio_review_check(r"""
 const item=()=>row(ITEM_NUMBER);
 const detail=()=>recordDetails(item());
 const fetchPage=window.fetch.bind(window);
 let releaseRead,releaseRefresh,holdRead,holdRefresh;
 const readHeld=new Promise(held=>{holdRead=held;});
 const refreshHeld=new Promise(held=>{holdRefresh=held;});
 document.querySelector('[data-list]').dataset.undoEnabled='false';
 window.fetch=(url,options)=>{
  if(url!==location.pathname) return fetchPage(url,options);
  if(options?.method!=='POST')
   return new Promise(resolve=>{releaseRefresh=()=>resolve(fetchPage(url,options));holdRefresh();});
  const read=fetchPage(url,options);
  return DISMISS ? read.then(response=>new Promise(resolve=>{
   releaseRead=()=>resolve(response);holdRead();
  })) : read;
 };
 try{
  detail().querySelector('[value="read"]').click();
  if(DISMISS){
   await readHeld;
   check(!item().getClientRects().length,'The row and its card leave at the press, before the save response.');
   releaseRead();
  }
  await until(()=>item()?.dataset.state==='Closed');
  await refreshHeld;
  check(item().hidden && item().dataset.unread==='false','The read Question leaves Answered.');
  document.querySelector('#filter-show-closed').click();
  await paint();
  item().querySelector('.list-toggle').click();
  // A Closed answered Question keeps only its "Make it a work item" menu (List 1677).
  check(recordIsOpen(item()) && detail().querySelector('[data-closed-note]') &&
        !detail().querySelector('[data-feedback-form]:not([data-closed-actions]), [data-closed-actions] [value="read"], '
                                + '[data-kept-question-updates], [data-go-form]'),
        'The saved Closed card opens before the page refresh.');
 }finally{
  window.fetch=fetchPage;
  releaseRefresh?.();
 }
""".replace("ITEM_NUMBER", str(item.number)).replace("DISMISS", json.dumps(dismiss)))
                saved = list_records.load(MORTY.id, item.id)
                self.assertIs(saved.state, list_records.ItemState.CLOSED)
                self.assertIs(saved.unread_at, list_records.NoTimestamp.UNSET)
                self.assertFalse(any(isinstance(change.what, list_records.MarkedReadKeepingUpdates) for change in saved.log))
                self.assertEqual(list_page.waiting_updates(news), previous)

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
 check(total.textContent.endsWith(' · 1 need you'),'Only the open question needs an answer.');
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
 check(status(inDialog).hidden && !status(inDialog).textContent && inDialog.elements.words.value==="Table words.",'Keep the newer report when it moves to the dialog.');
 missing(reports[0].reply);
 await until(()=>status(inDialog).textContent);
 check(status(inDialog).textContent==='The save was missing.','Show the newer failure in the dialog.');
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
 check(status(final).hidden && final.elements.words.value==='','Keep the saved result when the older failure reports.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_mark_read_with_an_unconfirmed_reply_shows_one_alert(self) -> None:
        self.file_answered_studio_question()
        _ = staff.move_duty(staff.Duty.SAVE_FAULTS, MORTY.id)
        _ = write_config_fixture(conf.path('accounts'))
        # Keep both mocks until the server joins the request threads that finish delivery after the reply.
        with (patch.object(change_page, "send_to_staff", return_value="sent"),
              patch.object(review_save_bug, "_send", return_value="sent to morty") as send_alert,
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const item=row(1);
 const form=(await openRow(item)).querySelector('[data-question-read]');
 const words=form.elements.words,status=form.querySelector('[data-send-status]');
 const realFetch=window.fetch.bind(window);
 let report,sendToServer=false;
 window.fetch=(url,options)=>{
  if(url===reviewSaveFailurePath) report=new URLSearchParams(options.body);
  if(url===location.pathname && options?.method==='POST' && new URLSearchParams(options.body).get('action')==='read'){
   const incomplete=()=>Response.json({state:'read'});
   return sendToServer ? realFetch(url,options).then(incomplete) : Promise.resolve(incomplete());
  }
  return realFetch(url,options);
 };
 words.value='I will use that width.';words.dispatchEvent(new Event('input',{bubbles:true}));
 form.querySelector('[value="read"]').click();
 await until(()=>status.textContent==='The server response is unreadable.');
 check(words.value==='I will use that width.','Keep the draft when the save is absent.');
 check(item.dataset.state==='Answered','Keep the question Answered.');
 const repeated=await realFetch(reviewSaveFailurePath,{method:'POST',body:report});
 const alert=(await repeated.json()).save_fault;
 check(alert.startsWith('Save failed at ') && alert.endsWith('; sent to morty'),'The report names the duty holder.');
 sendToServer=true;
 form.querySelector('[value="read"]').click();
 // Item 941: All keeps the closed row, and the refresh marks it as a Closed row.
 await until(()=>!row(1) || row(1).dataset.state==='Closed' || row(1).hasAttribute('data-closed-row'));
 check(words.value==='','The saved receipt clears the submitted words.');
""")
        question, = the_list.records(MORTY.id, include_closed=True)
        self.assertEqual(question.state, list_records.ItemState.CLOSED)
        self.assertEqual(investigation.records(MORTY.id, include_read=True), [])
        first, clear = (cast(str, call.args[0]) for call in send_alert.call_args_list)
        self.assertIn("Page: Studio.", first)
        self.assertNotIn("I will use that width.", first)
        self.assertIn("Studio saves work again since", clear)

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
                delivery = list_question_delivery.ask_question(row.keeper, identity, list_records.PageRequest(request, "question", words),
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

    def test_open_followup_on_a_question_to_nate_shows_only_under_answering(self) -> None:
        item = self.studio_team_question()
        prompt, = the_list.question_item_exchanges(item)
        answer = list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.UNREAD)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (replace(prompt, answer=answer),), item.title,
                                        linked=list_destination.ListDestination(MORTY.id, item.number),
                                        owner=DWIGHT.id, members=staff.snapshot())
        answered = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertIn("Answered by", answered.get("detail_html", ""))
        status = change_page.DeliveryStatus(self.root / "reviews")
        with (patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True),
              patch.object(change_page, "send_question", return_value=question_outcome()),
              redirect_stdout(io.StringIO())):
            request = list_records.PageRequest("followup", "question", "Will it fit a phone?")
            change_page.deliver(list_question_delivery.ask_question(MORTY.id, item.id, request, status), status)
        pending = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_followup(pending))
        self.assertEqual(list_records.unread_answer_ids(pending), frozenset())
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
                                        linked=list_destination.ListDestination(MORTY.id, item.number),
                                        owner=DWIGHT.id, members=staff.snapshot())
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        _ = path.write_text(re.sub(r'^state: ".+"$', 'state: "Answered"', path.read_text(), count=1,
                                   flags=re.MULTILINE))
        self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.ANSWERED)
        # List 2495: a follow-up of nate that waits for its answer keeps the item open.
        self.assertIs(the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE).state,
                      list_records.ItemState.WORKING)

    def test_mark_read_of_the_last_answer_to_nate_closes_without_a_tooltip(self) -> None:
        item = self.studio_team_question()
        prompt, = the_list.question_item_exchanges(item)
        answer = list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ)
        answered_prompt = replace(prompt, answer=answer)
        destination = list_destination.ListDestination(MORTY.id, item.number)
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
        store = list_draft.list_records(MORTY.id, list_records.ListError)
        fields, body = store.read(item.id)
        for marks in (fields.get("marks", "[]"), '["Needs me"]'):
            with self.subTest(marks=marks):
                store.write(item.id, {**fields, "marks": marks}, body)
                with self.assertRaisesRegex(list_records.ListError, r"Close a question only from New or Working state\."):
                    _ = the_list.close(MORTY.id, item.id, "Close the question.", source=DWIGHT.name, assigned_to=caller)
        store.write(item.id, fields, body)
        detail = saved.get("detail_html", "")
        self.assertIn('value="read">Mark read</button>', detail)
        self.assertNotIn('aria-description="Mark read closes this question."', detail)
        # List 2495: nothing stays open, so Mark read closes the question.
        self.assertIs(the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE).state,
                      list_records.ItemState.CLOSED)
        read = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertIn('data-work-item-menu', read.get("detail_html", ""))

        key = "question/read-field-updates"
        exchange = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which layout fits?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (exchange,), exchange.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=members)
        identity = f"L{row.number}"
        path = list_records.folder(row.keeper) / f"{identity}.md"
        working = re.sub(r'^eta: .+$', 'eta: "Waiting for nate"', path.read_text(), count=1, flags=re.MULTILINE)
        _ = write_config_fixture(conf.path("the_list"), "max_chars.latest_status=200\n")
        status = change_page.DeliveryStatus(self.root / "reviews")
        news = console.NewsRequest(status.root)
        updates = (
            (OWNER, "--latest-status", "The layout fits.", ()),
            (MORTY, "--latest-status", "The labels fit.", ("--source", "morty")),
            (MORTY, "--owner", OTHER.id, ("--source", "morty")),
        )
        for state in (list_records.ItemState.WORKING, list_records.ItemState.ANSWERED):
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
                    if state is list_records.ItemState.WORKING:
                        self.assertNotIn('value="read">Mark read</button>', detail)
                    else:
                        current = list_records.load(row.keeper, identity)
                        _ = list_page.submit(status.root, urlencode(self.rendered_list_read(current, status)), status)
                        self.assertIs(list_records.load(row.keeper, identity).state, list_records.ItemState.CLOSED)

        for set_type in (False, True):
            with self.subTest(change="park after a read Answered form opens", set_type=set_type):
                _ = path.write_text(working.replace('state: "Working"\n', 'state: "Answered"\n', 1))
                if set_type:
                    _ = the_list.update(row.keeper, identity, {"item_type": list_records.ItemType.QUESTION}, source="nate")
                else:
                    the_list.publish_list_replacements((path,))
                current = list_records.load(row.keeper, identity)
                self.assertFalse(list_page.waiting_updates(news))
                shown = self.rendered_list_read(current, status)
                _ = the_list.park(row.keeper, identity, list_records.ParkUntilDelivered.DELIVERED, source=MORTY.name)
                _ = list_page.submit(status.root, urlencode(shown), status)
                read = list_records.load(row.keeper, identity)
                self.assertIs(read.state, list_records.ItemState.WORKING)
                self.assertIs(read.parked_until, list_records.ParkUntilDelivered.DELIVERED)
                self.assertEqual(list_page.waiting_updates(news), {f"{row.keeper}/{identity}/{NOW.isoformat()}"})

        with self.subTest(change="the read receipt keeps a newer park and the shown reply time"):
            _ = path.write_text(working.replace('state: "Working"\n', 'state: "Answered"\n', 1))
            seen = the_list.unread_update(list_records.load(row.keeper, identity))
            shown_time = NOW - timedelta(minutes=1)
            _ = the_list.park(row.keeper, identity, list_records.ParkUntilDelivered.DELIVERED, source=MORTY.name)
            _ = the_list.mark_read_edit(row.keeper, identity, source=list_records.PAGE_SOURCE, update=seen,
                                        page_request=the_list.NoPageRequest.ABSENT,
                                        prepare_reply_read=lambda _: the_list.PreparedReplyRead(
                                            shown_time, shown=True, later=False, save_changes=lambda: None))
            read = list_records.load(row.keeper, identity)
            receipt, = (entry for entry in read.log if isinstance(entry.what, list_records.MarkedReadKeepingUpdates))
            assert isinstance(receipt.what, list_records.MarkedReadKeepingUpdates)
            self.assertEqual((receipt.time, receipt.what.through), (NOW, shown_time))
            self.assertEqual(read.unread_at, NOW)
            log = list_page.item_log(list_page.ListRecord(row.keeper, read), NOW, staff_names.read(), frozenset()).markup
            unread_lines = [match.group(0) for match in re.finditer(r'<li class="log-unread".*?</li>', log)]
            self.assertEqual(len(unread_lines), 1)
            self.assertIn("Parked", unread_lines[0])
            self.assertIn('<span class="list-state state-needs-me log-unread-tag">Unread</span>', unread_lines[0])

        with self.subTest(change="park after Go clears the retained ask"):
            _ = path.write_text(working.replace('state: "Working"\n', 'state: "Answered"\n', 1))
            shown = self.rendered_list_read(list_records.load(row.keeper, identity), status)
            ask = the_list.add_ask(row.keeper, identity, kind=list_records.AskKind.GO, target=OWNER.id,
                                   what="Run the gate.", why="The layout fits.", config=False,
                                   requester=row.keeper, source=MORTY.name)
            _ = list_page.submit(status.root, urlencode(shown), status)
            read = list_records.load(row.keeper, identity)
            self.assertIs(read.state, list_records.ItemState.WORKING)
            self.assertTrue(the_list.question_read_kept_updates(read))
            log = list_page.item_log(list_page.ListRecord(row.keeper, read), NOW, staff_names.read(), frozenset()).markup
            unread_line, = [match.group(0) for match in re.finditer(r'<li class="log-unread".*?</li>', log)]
            self.assertIn("Asked nate for a go", unread_line)
            granted = the_list.give_go(row.keeper, identity, ask.ask_id, "0" * 32, source="nate")
            self.assertIs(granted.item.unread_at, list_records.NoTimestamp.UNSET)
            parked = the_list.park(row.keeper, identity, list_records.ParkUntilDelivered.DELIVERED, source=MORTY.name)
            self.assertFalse(the_list.question_read_kept_updates(parked))
            self.assertFalse(list_page.waiting_updates(news))

        _ = path.write_text(working)
        the_list.publish_list_replacements((path,))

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
            path = list_records.folder(row.keeper) / f"{identity}.md"
            _ = path.write_text(path.read_text().replace('state: "Working"\n', 'state: "Answered"\n', 1))
            the_list.publish_list_replacements((path,))
            current = list_records.load(row.keeper, identity)
            self.assertIs(current.state, list_records.ItemState.ANSWERED)
            self.assertFalse(list_page.waiting_updates(news))
            _ = list_page.submit(status.root, urlencode(self.rendered_list_read(current, status)), status)
            self.assertIs(list_records.load(row.keeper, identity).state, list_records.ItemState.CLOSED)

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
                    _ = the_list.add_ask(row.keeper, identity, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                         what="Approve the labels.", why="The labels changed.", config=False,
                                         requester=row.keeper, source="morty")
                else:
                    _ = the_list.park(row.keeper, identity, NOW + timedelta(days=1), source=list_records.PAGE_SOURCE)
                current = list_records.load(row.keeper, identity)
                saved = list_page.saved_action_state(row.keeper, identity, status=status, include_detail=True)
                self.assertEqual((saved["item_state"], saved["unread"], saved.get("unread_answer")),
                                 (state, "true", "false"))
                self.assertNotIn('value="read">Mark read</button>', saved.get("detail_html", ""))
                with self.assertRaises(list_records.ListError):
                    _ = list_page.submit(status.root, urlencode(self.fields(current, "read")), status)
                self.assertEqual(list_records.load(row.keeper, identity), current)

    def test_mark_read_preserves_an_approval_ask_opened_after_rendering(self) -> None:
        answered = self.answered_team_question()
        self.assertTrue(list_records.unread_answer_ids(answered))
        status = change_page.DeliveryStatus(self.root / "reviews")
        shown = self.rendered_list_read(answered, status)
        news = console.NewsRequest(status.root)
        previous = {update for update in list_page.waiting_updates(news)
                    if not update.startswith(f"{MORTY.id}/{answered.id}/")}
        asked_at = NOW + timedelta(minutes=1)
        with patch.object(the_list, "now", return_value=asked_at):
            ask = the_list.add_ask(MORTY.id, answered.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                   what="Approve the layout.", why="The labels changed.", config=False,
                                   requester=MORTY.id, source=MORTY.name)
        words = "Please check the narrow layout."
        _ = list_page.submit(status.root, urlencode({**shown, "words": words}), status)
        read = list_records.load(MORTY.id, answered.id)
        self.assertIs(read.state, list_records.ItemState.WORKING)
        self.assertFalse(list_records.unread_answer_ids(read))
        self.assertEqual(the_list.open_asks(read), (ask,))
        self.assertEqual(the_list.feedback_requests(read)[shown["request"]].words, words)
        self.assertEqual(list_page.waiting_updates(news) - previous,
                         {f"{MORTY.id}/{answered.id}/{asked_at.isoformat()}"})
        self.assertEqual(list_page.saved_action_state(MORTY.id, answered.id, status=status)["unread"], "true")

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
    def test_filed_words_name_their_author(self) -> None:
        # List 5767: an agent's words never show as Nate's words.
        agent = new_item_dialog.CommandFiling(new_item_dialog.SessionFiler("fixture-session"),
                                              new_item_dialog.FilingWords.FILER)
        self.assertEqual(new_item_dialog.append_feedback("Notice.", "Fix it.",
                                                         author=new_item_dialog.filing_author(agent)),
                         "Notice.\n\nsession fixture-session's words:\nFix it.")
        for nate in (replace(agent, words=new_item_dialog.FilingWords.NATE), new_item_dialog.NoCommandFiling.RECORDED):
            self.assertEqual(new_item_dialog.append_feedback("Notice.", "Fix it.",
                                                             author=new_item_dialog.filing_author(nate)),
                             "Notice.\n\nNate's words:\nFix it.")

    def test_browser_make_it_a_work_item_menu_sets_the_kind(self) -> None:
        owner = replace(OWNER, doc=staff.LiveDoc("natedev", self.root / "sdlc.md"))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, owner, OTHER)]}))
        self.file_answered_studio_question()
        members = staff.snapshot()
        exchange = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/width.md", "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which width fits?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use 800 pixels.", NOW, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(exchange.source_key) as source:
            waiting = the_list.file_exchanges(source, (exchange,), exchange.question,
                linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
        _ = the_list.update(waiting.keeper, f"L{waiting.number}", {"marks": frozenset({list_records.ItemMark.NEEDS_ME})},
                            source="fixture")
        delivered = replace(exchange, source_key=f"question/{OWNER.id}/delivered.md")
        with the_list.lock_exchange_source(delivered.source_key) as source:
            destination = the_list.file_exchanges(source, (delivered,), "Question: " + delivered.question,
                linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
        path = list_records.folder(destination.keeper) / f"L{destination.number}.md"
        _ = path.write_text(path.read_text().replace('state: "Working"', 'state: "Delivered"', 1))
        prompt = replace(exchange, source_key=f"question/{OWNER.id}/working.md")
        with the_list.lock_exchange_source(prompt.source_key) as source:
            working = the_list.file_exchanges(source, (prompt,), "Question: Which layout fits?",
                linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
        reply = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, prompt.source_key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Does it fit a phone?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Yes.", NOW, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (prompt, reply), prompt.question, linked=working,
                                        owner=OWNER.id, members=members)
        # List 2495: Mark read on the last answer closes a question, so the fixture writes the Working state.
        working_path = list_records.folder(working.keeper) / f"L{working.number}.md"
        _ = working_path.write_text(re.sub(r'^state: ".*"$', 'state: "Working"', working_path.read_text(),
                                           count=1, flags=re.MULTILINE))
        pending = replace(exchange, source_key=f"question/{OWNER.id}/waits.md", answer=list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(pending.source_key) as source:
            unready = the_list.file_exchanges(source, (pending,), pending.question,
                linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id, members=members)
        foreign = replace(reply, source=list_exchange.Source.LIST, source_key="list/foreign")
        with the_list.lock_exchange_source(foreign.source_key) as source:
            _ = the_list.file_exchanges(source, (foreign,), foreign.question, linked=unready,
                                        owner=OWNER.id, members=members)
        _ = the_list.update(unready.keeper, f"L{unready.number}", {"related_to": (destination.number,)}, source="fixture")
        _ = the_list.add_tag(destination.keeper, "L3", list_records.Tag("layout"), source="fixture")
        task = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, "submission/question/margin", "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Which margin fits?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("Use 16 pixels.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(task.source_key) as source:
            _ = the_list.file_exchanges(source, (task,), task.question, linked=the_list.NextNumber.AVAILABLE,
                                        owner=OWNER.id, members=members)
        read = replace(task, source_key="submission/question/height", question="Which height fits?",
                       answer=list_exchange.ExchangeAnswer("Use 600 pixels.", NOW, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(read.source_key) as source:
            closed = the_list.file_exchanges(source, (read,), read.question, linked=the_list.NextNumber.AVAILABLE,
                                             owner=OWNER.id, members=members)
        self.assertIs(list_records.load(closed.keeper, f"L{closed.number}").state, list_records.ItemState.CLOSED)
        with patch.object(change_page, "send_once", return_value=[]) as send, self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1);
 const menu=(await openRow(item)).querySelector('[data-work-item-menu]');
 const toggle=menu.querySelector('[data-work-item-toggle]'),choices=menu.querySelector('[role=menu]');
 check(choices.hidden && toggle.textContent==='Make it a work item ▾','The menu starts closed.');
 toggle.click();await paint();
 check(!choices.hidden && toggle.getAttribute('aria-expanded')==='true','The button opens the menu.');
 check([...choices.querySelectorAll('[role=menuitem] b')].map(kind=>kind.textContent).join()===
  'Bug,Enhancement,Investigation,Proposal,Efficiency,Task','The menu lists the six kinds.');
 check(choices.querySelector('p').textContent==='Item 1 keeps its number and your words.','The menu names the item.');
 toggle.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));await paint();
 check(choices.hidden && toggle.getAttribute('aria-expanded')==='false' && !recordDetails(item).hidden,
  'Escape closes the menu and keeps the card open.');
 toggle.click();await paint();
 menu.closest('form').elements.words.click();await paint();
 check(choices.hidden,'A click outside closes the menu.');
 toggle.focus();
 toggle.click();
 check(choices.matches(':popover-open'),'The menu opens before the search receives focus.');
 const search=document.querySelector('#list-search');
 search.focus();
 search.value='width';
 search.dispatchEvent(new Event('input',{bubbles:true}));
 search.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 if(search.value!=='' || document.activeElement!==search)
  throw new Error('Escape did not clear the search and keep its focus.');
 menu.closest('form').querySelector('[value="read"]').click();
 await until(()=>row(1)?.dataset.state==='Closed' && !recordIsOpen(row(1)));
 check(row(4).dataset.state==='Working','The Working fixture starts in Working.');

 const cases=[
  ['Closed',1,'[data-work-item-toggle]','investigation','investigation','Which width?',['investigation']],
  ['Closed',7,'[data-work-item-toggle]','bug','bug','Bug: Which height fits?',[]],
  ['Needs me',2,'[data-work-item-toggle]','proposal','proposal','Which width fits?',['proposal']],
  ['Working',4,'[data-work-item-toggle]','bug','bug','Bug: Which layout fits?',[]],
  ['Answered',6,'[data-work-item-toggle]','task','task','Which margin fits?',[]],
  ['Delivered',3,'[data-work-item-toggle]','efficiency','proposal','Which width fits?',['layout','efficiency']]
 ];
 for(const [view,number,selector,choice,type,title,tags] of cases){
  const linked=view==='Delivered';
  if(linked){
   const detail=await openRow(row(5));
   check(!detail.querySelector('[data-work-item-menu]'),'An unrelated answer does not enable conversion.');
   const link=detail.querySelector('[data-list-linked-card][href$="L3"]');
   link.click();
   check(dialog.open,'The linked item opens in the dialog.');
   const linkedDetail=await readyDetail(dialog.querySelector('[data-list-item]'));
   const toggle=linkedDetail.querySelector(selector);
   const menu=toggle.nextElementSibling;
   toggle.focus();
   toggle.click();
   const escape=()=>toggle.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
   check(menu.matches(':popover-open'),'The linked conversion menu opens.');
   escape();
   check(!menu.matches(':popover-open') && dialog.open && document.activeElement===toggle,
    'The first Escape closes the menu and keeps the linked card open.');
   escape();
   check(!dialog.open,'The second Escape closes the linked card.');
   link.click();
  }
  const current=()=>linked ? dialog.querySelector('[data-list-item]') : row(number);
  const detail=await (linked ? readyDetail(current()) : openRow(current()));
  if(view!=='Needs me') check(current().dataset.state===view,view+' is the current state.');
  const button=detail.querySelector(selector);
  if(view==='Closed' && [...button.form.querySelectorAll('button')].some(control=>
   control.disabled!==!control.closest('[data-work-item-menu]')))
   throw new Error('Closed item '+number+' does not enable only its menu.');
  button.scrollIntoView({block:'center',behavior:'instant'});
  await paint();
  button.click();
  const options=[...button.nextElementSibling.querySelectorAll('[role=menuitem]')];
  const {clientWidth:width,clientHeight:height}=document.documentElement;
  for(const option of options){
   const box=option.getBoundingClientRect();
   const visible=box.width>0 && box.height>0 && box.left>=0 && box.right<=width &&
    box.top>=0 && box.bottom<=height;
   const corners=[[box.left+4,box.top+4],[box.right-4,box.bottom-4]];
   check(visible && corners.every(([x,y])=>option.contains(document.elementFromPoint(x,y))),
    view+' shows '+option.querySelector('b').textContent+' in full.');
  }
  let repeatTask;
  if(choice==='task'){
   const panel=button.nextElementSibling;
   panel.querySelector('[data-task-choice]').click();
   const change=panel.querySelector('[data-route-change]');
   const who=()=>panel.querySelector('[data-route-assignee]').textContent;
   check(who()==='sdlc' && panel.querySelector('[data-route-assigned]').textContent==='does it' &&
    current().dataset.itemType==='question','Task starts with the question owner and keeps the question.');
   change.click();
   document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
   check(panel.matches(':popover-open') && document.activeElement===change && panel.querySelector('[data-assignees]').hidden,
    'Escape closes only the assignee choices.');
   change.click();
   panel.querySelector('[data-other-assignees]').click();
   [...panel.querySelectorAll('[data-assignee-personnel] button')].find(chip=>chip.textContent==='dwight').click();
   check(who()==='dwight','Change selects the Task assignee.');
   const send=panel.querySelector('[value="work-item-task"]');
   const fetch=window.fetch;
   let refuse;
   window.fetch=(path,options)=>new URLSearchParams(options?.body).get('action')==='work-item-task'
    ? new Promise(resolve=>{refuse=()=>resolve(new Response(JSON.stringify({reason:'Disk full.'}),{status:400}));})
    : fetch(path,options);
   send.click();
   check(!panel.matches(':popover-open') && !current().getClientRects().length,'The question leaves before the reply.');
   window.fetch=fetch;
   refuse();
   await until(()=>current().getClientRects().length && current().textContent.includes('Disk full.'));
   check(current().dataset.itemType==='question' && current().dataset.state==='Answered' &&
    current().querySelector('[data-label="Item"] [data-item-type]').dataset.itemType==='question',
    'The question returns after the failed save.');
   button.click();
   panel.querySelector('[data-task-choice]').click();
   check(who()==='dwight','The retry keeps the assignee.');
   window.fetch=(path,options)=>{
    if(new URLSearchParams(options?.body).get('action')==='work-item-task'){
     window.fetch=fetch;
     const body=new URLSearchParams(options.body);
     repeatTask=()=>fetch(path,{method:'POST',body});
    }
    return fetch(path,options);
   };
  }
  button.nextElementSibling.querySelector('[value="work-item-'+choice+'"]').click();
  await until(()=>current()?.dataset.state==='Working' && current().dataset.itemType===type);
  if(choice==='task'){
   check(current().querySelector('[data-label="Owner"]').textContent==='dwight','The row shows the assignee.');
   check(current().querySelector('[data-label="Producer"]').textContent==='morty','The row keeps its producer.');
   const repeated=await repeatTask();
   check(repeated.status===400 && (await repeated.json()).reason==='Only a question item can become a work item.',
    'The same request cannot convert the Task again.');
  }
  const rowTitle=current().querySelector('[data-label="Item"]');
  check(rowTitle.querySelector('[data-item-type]')?.dataset.itemType===type,view+' shows the new type icon.');
  check(rowTitle.querySelector('strong').textContent===title,view+' shows the new title.');
  const shownTags=JSON.parse(current().dataset.tags||'[]');
  check(shownTags.sort().join()===tags.sort().join(),view+' shows the saved tags: '+shownTags.join());
  const saved=linked ? await readyDetail(current()) : await openRow(current());
  await until(()=>!recordDetails(current())?.querySelector('[data-work-item-menu]'));
  check(saved && (!linked || dialog.open),view+' keeps the saved detail available.');
 }
""")
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], (DWIGHT.id,))
        # List 5767: the answer names the agent that wrote it, and only Nate's own words say Nate.
        self.assertEqual(send.call_args.args[2], new_item_dialog.append_feedback(new_item_dialog.append_feedback(
            "New Task List item 6. You are the assignee.", "Which margin fits?"), "Use 16 pixels.", author=OWNER.name))
        for identity, kind, title, tags in (
            ("L1", list_records.ItemType.INVESTIGATION, "Which width?", {"investigation"}),
            ("L2", list_records.ItemType.PROPOSAL, "Which width fits?", {"proposal"}),
            ("L3", list_records.ItemType.PROPOSAL, "Which width fits?", {"layout", "efficiency"}),
            ("L4", list_records.ItemType.BUG, "Bug: Which layout fits?", set[str]()),
            ("L6", list_records.ItemType.TASK, "Which margin fits?", set[str]()),
            ("L7", list_records.ItemType.BUG, "Bug: Which height fits?", set[str]()),
        ):
            with self.subTest(item=identity):
                saved = list_records.load(MORTY.id, identity)
                self.assertIs(saved.state, list_records.ItemState.WORKING)
                self.assertIs(saved.item_type, kind)
                if kind is list_records.ItemType.TASK:
                    self.assertEqual((saved.owner, saved.producer, saved.unit), (DWIGHT.id, MORTY.id, ""))
                    notice, = the_list.feedback_requests(saved).values()
                    self.assertEqual(notice.recipient, DWIGHT.id)
                self.assertEqual(saved.title, title)
                self.assertEqual({tag.text for tag in saved.tags}, tags)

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

        with self.subTest(change="updated title"):
            item = self.read_answered_list_question()
            with self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin, "#show=all")
                self.studio_review_check(f"await openRow(row({item.number}));")
                _ = the_list.update(MORTY.id, item.id, {"title": "Check the narrow layout"}, source="nate")
                self.studio_review_check(r"""
 const detail=()=>recordDetails(row(ITEM_NUMBER));
 const read=()=>detail().querySelector('[value="read"]');
 const show=()=>detail().querySelector('[data-studio-question-update] button');
 read().click();
 await until(()=>detail().querySelector('.unapplied-save')?.textContent.includes(
  'The question changed. Read it, then press Mark read again.'));
 await until(()=>row(ITEM_NUMBER).textContent.includes('Check the narrow layout'));
 check(row(ITEM_NUMBER).dataset.state==='Answered','The refused read keeps the Question open.');
 check(!read()?.disabled && !show(),'The item shows the update and enables Mark read.');
""".replace("ITEM_NUMBER", str(item.number)))
                _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source=MORTY.name)
                self.studio_review_check(r"""
 const detail=()=>recordDetails(row(ITEM_NUMBER));
 const read=()=>detail().querySelector('[value="read"]');
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>detail().querySelector('[data-studio-question-update]'));
 check(!read()?.disabled,'A park update keeps Mark read enabled.');
 if(read()?.disabled) return failures;
 read().click();
 await until(()=>row(ITEM_NUMBER)?.dataset.state==='Closed');
 check(row(ITEM_NUMBER)?.dataset.unread==='false','Closing the Question reads the park.');
""".replace("ITEM_NUMBER", str(item.number)))

        with self.subTest(change="producer status and then a park"):
            item = self.answered_list_question()
            with self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin, "#show=answered")
                self.studio_review_check(f"await openRow(row({item.number}));")
                _ = the_list.update(MORTY.id, item.id, {"latest_status": "The narrow layout fits."}, source=MORTY.name)
                _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source=MORTY.name)
                self.studio_review_check(r"""
 const item=()=>row(ITEM_NUMBER);
 const detail=()=>recordDetails(item());
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>detail().querySelector('[data-studio-question-update]'));
 const read=detail().querySelector('[value="read"]');
 check(!read.disabled,'The producer status and park keep Mark read enabled.');
 if(read.disabled) return failures;
 read.click();
 await until(()=>item()?.dataset.state==='Closed');
 check(item().dataset.unread==='false','Mark read closes the Question and reads the park.');
""".replace("ITEM_NUMBER", str(item.number)))

        with self.subTest(change="another reply on a Closed Question"):
            key = "question/closed-form"
            prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
                list_exchange.Direction.QUESTION_TO_NATE, "Which width fits?", NOW, OWNER.id, list_exchange.Nate.USER,
                list_exchange.ExchangeAnswer("Use the wide layout.", NOW, list_exchange.AnswerRead.READ))
            members = staff.snapshot()
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (prompt,), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                              owner=OWNER.id, members=members)
            identity = f"L{row.number}"
            _ = the_list.close(row.keeper, identity, "The width fits.", source=OWNER.name,
                               assigned_to=the_list.ListCloseCaller(OWNER, False))
            key = "submission/question/closed-form"
            first = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
                list_exchange.Direction.ANSWER_TO_NATE, "Will it fit a phone?", NOW, list_exchange.Nate.USER, OWNER.id,
                list_exchange.ExchangeAnswer("It fits a phone.", NOW, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                _ = the_list.file_exchanges(source, (first,), first.question, linked=row, owner=OWNER.id, members=members)
            with self.studio_review_server() as origin:
                self.open_studio_review_fixture(origin, "#show=answered")
                self.studio_review_check(f"await openRow(row({row.number}));")
                second = replace(first, exchange_id="followup:2", question="Will it fit a tablet?",
                    answer=list_exchange.ExchangeAnswer("It fits a tablet.", NOW, list_exchange.AnswerRead.UNREAD))
                with the_list.lock_exchange_source(key) as source:
                    _ = the_list.file_exchanges(source, (first, second), first.question, linked=row, owner=OWNER.id,
                                                members=members)
                self.studio_review_check(r"""
 const item=()=>row(ITEM_NUMBER);
 const detail=()=>recordDetails(item());
 const read=()=>detail().querySelector('[value="read"]');
 const show=()=>detail().querySelector('[data-studio-question-update] button');
 read().click();
 await until(()=>detail()?.querySelector('.unapplied-save')?.textContent.includes('A new answer arrived'));
 check(item().dataset.state==='Closed','The refused read keeps the Closed state.');
 check(detail().textContent.includes('It fits a tablet.') && !read()?.disabled && !show(),
  'The item shows the new answer and enables Mark read.');
 read().click();
 await until(()=>item()?.dataset.unreadAnswer==='false');
""".replace("ITEM_NUMBER", str(row.number)))
            self.assertFalse(list_records.unread_answer_ids(list_records.load(row.keeper, identity)))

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
            self.browser_studio_repeats_a_lost_followup(item)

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
    def test_browser_conversation_has_one_membership(self) -> None:
        item = self.add("Which layout fits?", list_records.ItemState.WORKING)
        saved = the_list.save_message(
            MORTY.id, item.id, sender=list_exchange.Nate.USER, action=list_exchange.ConversationAction.ASK,
            words="Does the layout fit?", request="browser-ask", recipient=DWIGHT.id)
        assert saved is not None
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const show=value=>document.querySelector('[data-filter-row="show"] [data-filter-value="'+value+'"]');
 const waiting=show('answering');
 const item=row(1);
 check(waiting.dataset.filterCount==='1','The waiting count includes the item once.');
 check(show('answered').dataset.filterCount==='0','Answered excludes the waiting item.');
 waiting.click();
 await paint();
 check(!item.hidden,'The Answering filter shows the item.');
 show('answered').click();
 await paint();
 check(item.hidden,'The Answered filter hides the item.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_answered_lead_card_replaces_latest_status(self) -> None:
        pending = self.studio_team_question()
        self.file_answered_studio_question()
        _ = the_list.update(MORTY.id, pending.id, {"latest_status": "The team is waiting for a layout choice."},
                            source="morty")
        _ = the_list.update(MORTY.id, "L2", {"latest_status": "The answer specifies 800 pixels."}, source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const answered=await openRow(row(2));
 const card=answered.querySelector('.list-lead-cards [data-filed-answer]');
 check(card?.textContent.includes('Which width?') && card.textContent.includes('Use 800 pixels.'),
  'The lead card shows the question and its answer.');
 check(!answered.querySelector('.list-field-latest_status'),'The answered lead card replaces Latest status.');
 const unanswered=await openRow(row(1));
 check(unanswered.querySelector('.list-field-latest_status')?.textContent.includes(
  'The team is waiting for a layout choice.'),'The unanswered question keeps Latest status.');
""")

    def test_answered_question_keeps_a_status_with_new_facts(self) -> None:
        self.file_answered_studio_question()
        for status, shown in (("The answer specifies 800 pixels.", False),
                              ("nate chose 800 pixels.", False),
                              ("The 800 pixel layout is on main.", True),
                              ("zelda answered the question. The 800 pixel layout is on main.", True),
                              ("zelda has not answered the question.", True),
                              ("zelda says the width is 900 pixels.", True),
                              ("The answer never specified the width.", True),
                              ("Nobody chose the width.", True),
                              ("Answered by L908.", True)):
            with self.subTest(status=status):
                self.assertEqual(self.answered_question_shows(status), shown)

    def test_answered_question_hides_a_report_of_any_answerer(self) -> None:
        self.file_answered_studio_question()
        for status in ("zelda answered the question.",
                       "The unit director answered the question.",
                       "linus/style replied on Dec 9 at 16:40 EST.",
                       "bob gave the answer on Nov 29 at about 16:40 EST.",
                       "Answered by zelda.",
                       "The answer from zelda specifies 800 pixels.",
                       "zelda put the answer on the item: use 800 pixels."):
            with self.subTest(status=status):
                self.assertFalse(self.answered_question_shows(status), f"The status only reports the answer: {status}")

    def answered_question_shows(self, status: str) -> bool:
        """Save the status on the answered question and say if its panel shows the Latest status section."""
        _ = the_list.update(MORTY.id, "L1", {"latest_status": status}, source="morty")
        detail = list_page.saved_action_state(MORTY.id, "L1", include_detail=True).get("detail_html", "")
        self.assertIn("Use 800 pixels.", detail)
        # The status text stays in the item log, so the section class is checked.
        return 'class="list-field-latest_status' in detail

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_followup_with_an_open_approval_shows_only_under_answering(self) -> None:
        self.file_answered_studio_question()
        item, = the_list.records(MORTY.id)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              self.studio_review_server() as origin):
            status = change_page.DeliveryStatus(self.root / "reviews")
            request = list_records.PageRequest("followup", "question", "What fits on a phone?")
            change_page.deliver(list_question_delivery.ask_question(MORTY.id, item.id, request, status), status)
            _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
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
            saved = list_records.load(MORTY.id, item.id)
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
 check(!form.querySelector('[data-later-toggle]'),'The question card has no Later (List 2412).');
 form.elements.feedback.value='';
 form.elements.feedback.dispatchEvent(new Event('input',{bubbles:true}));
 choices[1].click();
 check(choices[1].checked && form.elements.feedback.value==='','The checked choice leaves Your words blank.');
 show('question').click();await paint();
 form.querySelector('[value="answer"]').click();
 await until(()=>item.hidden);
 check(!dialog.open,'Answer leaves Questions without opening a window.');
 // The refresh after the save replaces the row.
 await until(()=>!item.isConnected);
""")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.CLOSED)
        exchange, = the_list.displayed_exchanges(saved)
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
 const failure='The fixture refuses Answer.';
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
 check(notice.textContent==='The fixture refuses Answer.' && !notice.hidden,
  'The rebound form shows the refusal.');
 check(form().elements.feedback.value==='Use the wide layout for the first page.' &&
  card().querySelectorAll('input[name=choice]')[1].checked,'The rebound form keeps the words and choice.');
""")
        save.assert_called_once()
        call = save.call_args
        assert call is not None
        self.assertEqual(parse_qs(cast(str, call.args[0]))["feedback"], ["Use the wide layout for the first page."])
        exchange, = list_records.load(MORTY.id, item.id).filed_exchanges
        self.assertIs(exchange.answer, list_exchange.QuestionWithoutAnswer.OPEN)

    def two_question_item(self) -> list_records.ListItem:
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
                linked=list_destination.ListDestination(MORTY.id, item.number), owner=OTHER.id, members=staff.snapshot())

        return item

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the question dialog.")
    def test_two_question_dialog(self) -> None:
        _ = self.two_question_item()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_review_check(r"""
 const item=row(1),buttons=item.querySelectorAll('[data-wait-answer]');
 const fetchPage=window.fetch;
 let release;
 const loading=new Promise(resolve=>{release=resolve;});
 window.fetch=async(url,options)=>{
  if(new URL(url,location.href).searchParams.has('body')) await loading;
  return fetchPage(url,options);
 };
 await openRow(item);
 const cards=node=>[...node.querySelectorAll('[data-studio-question-card]')];
 const ready=node=>cards(node).filter(c=>c.dataset.loaded==='ready').length===2;
 const deadline=()=>new Promise(resolve=>setTimeout(()=>resolve('Question load failed.'),5000));
 buttons[1].click();
 release();
 await until(()=>ready(recordDetails(item)),deadline());
 await until(()=>ready(dialog),deadline());
 check(document.activeElement.closest('[data-studio-question-card]')?.dataset.studioQuestionCard===buttons[1].dataset.waitAnswer,
       'Focus the selected question in the dialog.');
 close();
 const posts=[];
 window.fetch=(url,options)=>{
  if(options?.method!=='POST') return fetchPage(url,options);
  if(String(url).endsWith('/confirm')) return Promise.resolve(Response.json({}));
  posts.push(new URLSearchParams(options.body).get('feedback'));
  return Promise.resolve(new Response(JSON.stringify({reason:"Retry this answer."}),{status:400}));
 };
 for(const [index,button] of buttons.entries()){
  button.click();
  const card=cards(dialog).find(c=>c.dataset.studioQuestionCard===button.dataset.waitAnswer);
  const field=card.querySelector('textarea');
  field.value='Answer '+index;field.dispatchEvent(new Event('input',{bubbles:true}));
  card.querySelector('[value="answer"]').click();await paint();
  await until(()=>!item.hidden,deadline());
  check(posts[index]==="Answer "+index,'Send the loaded question '+index);
  close();
 }
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks a saved dialog answer.")
    def test_dialog_answer_hides_the_wait_at_the_press(self) -> None:
        item = self.studio_team_question()
        with (patch.object(serve.ReviewLinksHandler, "deliver_review", return_value=change_page.DeliveryConfirmed()),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "#show=needs-me")
            self.studio_review_check(r"""
 const item=row(1);
 item.querySelector('[data-wait-answer]').click();
 const choice=()=>dialog.querySelectorAll('input[name=choice]')[1];
 await until(choice);
 const send=()=>dialog.querySelector('button[value=answer]').click();
 choice().click();
 const fetchPage=window.fetch;
 let refuse=true;
 window.fetch=(url,options)=>{
  if(options?.method==='POST' && refuse){
   refuse=false;
   return Promise.resolve(new Response(JSON.stringify({reason:'Check the choice.'}),{status:400}));
  }
  return fetchPage(url,options);
 };
 send();
 check(item.hidden,'Hide the source row before a refusal.');
 await until(()=>!item.hidden && dialog.innerText.includes('Check the choice.'),
  new Promise(resolve=>setTimeout(()=>resolve('Restore the refusal. '+dialog.innerText),5000)));
 await until(()=>dialog.querySelector('button[value=answer]:enabled') && choice(),
  new Promise(resolve=>setTimeout(()=>resolve('Restore the form.'),5000)));
 if(!choice().checked) choice().click();
 send();
 check(item.hidden,'Hide the source row before the save.');
 await until(()=>!dialog.open,new Promise(resolve=>setTimeout(()=>resolve('The dialog stayed open.'),5000)));
""")
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.state, list_records.ItemState.CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_question_refusals_stay_on_their_own_cards(self) -> None:
        item = self.two_question_item()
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
 const second='Keep the second answer.';
 send(1,'Use the short label.');
 await until(()=>notice(1)?.textContent===second && !forms()[1]?.dataset.sending);
 check(notice(0).hidden && !notice(1).hidden,'The refusal appears only on the second card.');
 send(0,'Use the wide layout.');
 await until(()=>notice(0)?.textContent==='Keep the first answer.' && !forms()[0]?.dataset.sending);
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
 check(messages.join('|')==='Keep the first answer.|Keep the second answer.',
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

        def file(exchange: list_exchange.Exchange, linked: list_destination.ListDestination | the_list.NextNumber
                 ) -> list_destination.ListDestination:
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
        self.assertEqual(len(list_records.unread_answer_ids(parked)), 1)
        _ = file(replace(reply, source_key="submission/question/reply-before-close"), closing)
        closed = the_list.close(closing.keeper, f"L{closing.number}", "The width works.", source=OWNER.name,
                                assigned_to=the_list.ListCloseCaller(OWNER, False))
        self.assertEqual(len(list_records.unread_answer_ids(closed)), 1)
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
            updated = list_records.load(waiting.keeper, f"L{waiting.number}")
            self.assertIs(updated.state, list_records.ItemState.WORKING)
            self.assertEqual(len(list_records.unread_answer_ids(updated)), 1)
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
  (await readyDetail(item)).querySelector('[value="read"]').click();
  await until(()=>item.dataset.unreadAnswer==='false');
  check(item.hidden || !item.isConnected,'Mark read removes the item from Answered.');
  check(item.dataset.state===state,'Mark read keeps the '+state+' state.');
 }
 check(chip('answered').dataset.filterCount==='0','Answered counts no items after Mark read.');
""")
        for destination in (waiting, closing):
            item = list_records.load(destination.keeper, f"L{destination.number}")
            self.assertFalse(list_records.unread_answer_ids(item))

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
        closed = list_records.load(row.keeper, identity)
        self.assertIs(closed.state, list_records.ItemState.CLOSED)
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
        _ = the_list.mark_read(row.keeper, identity, source=list_records.PAGE_SOURCE)
        self.assertFalse(list_page.waiting_updates(request))

    def test_mark_read_on_a_closed_question_reads_a_newer_withdrawal(self) -> None:
        members = staff.snapshot()
        key = "question/closed-withdrawal"
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW, OWNER.id, list_exchange.Nate.USER,
            list_exchange.ExchangeAnswer("Use 800 pixels.", NOW, list_exchange.AnswerRead.READ))
        with the_list.lock_exchange_source(key) as source:
            row = the_list.file_exchanges(source, (prompt,), prompt.question, linked=the_list.NextNumber.AVAILABLE,
                                          owner=OWNER.id, members=members)
        identity = f"L{row.number}"
        ask = the_list.add_ask(row.keeper, identity, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                               what="Use the wide layout.", why="The labels fit.", config=False,
                               requester=MORTY.id, source=MORTY.name)
        _ = the_list.close(row.keeper, identity, "The width works.", source=OWNER.name,
                           assigned_to=the_list.ListCloseCaller(OWNER, False))
        key = "submission/question/closed-withdrawal"
        reply = list_exchange.Exchange(list_exchange.Source.SCOPED_REPLY, key, "followup:1",
            list_exchange.Direction.ANSWER_TO_NATE, "Will it fit a phone?", NOW, list_exchange.Nate.USER, OWNER.id,
            list_exchange.ExchangeAnswer("It fits a phone.", NOW, list_exchange.AnswerRead.UNREAD))
        with the_list.lock_exchange_source(key) as source:
            _ = the_list.file_exchanges(source, (reply,), reply.question, linked=row, owner=OWNER.id, members=members)
        status = change_page.DeliveryStatus(self.root / "reviews")
        news = console.NewsRequest(status.root)
        self.assertTrue(list_page.waiting_updates(news))
        shown = self.rendered_list_read(list_records.load(row.keeper, identity), status)
        the_list.withdraw_ask(row.keeper, identity, ask.ask_id, "The width is set.", caller=MORTY)
        _ = list_page.submit(status.root, urlencode(shown), status)
        saved = list_records.load(row.keeper, identity)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertIs(saved.unread_at, list_records.NoTimestamp.UNSET)
        read, = (change.what for change in saved.log if isinstance(change.what, list_records.MarkedRead))
        self.assertIs(type(read), list_records.MarkedRead)
        self.assertFalse(list_page.waiting_updates(news))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_evidence_opens_only_reviews_linked_to_the_item(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        key = review_items.investigation_record_key(review)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(waiting_why.main(['--root', str(self.root / 'reviews'), 'set', '--item', key,
                                               '--text', 'The owner must check the log.']), 0)
        self.assertEqual(output.getvalue(), '')
        with self.studio_review_server() as origin:
            linked = review_page.PAGE_PATH + "?show=all#show=open&" + urlencode({"jump": key})
            wrapped = "/console/" + console_paths.console_place_query("review", linked)
            unrelated = review_page.PAGE_PATH + "?" + urlencode({"item": "unrelated/I1"})
            foreign = "https://example.invalid" + linked
            item = self.add("Check the evidence", number=1, evidence="\n".join(
                (origin + linked, origin + wrapped, origin + unrelated, foreign)))
            _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
            path = list_records.folder(MORTY.id) / f"{item.id}.md"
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
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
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
    def test_browser_studio_reads_a_cut_review_card_again(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        key = review_items.investigation_record_key(review)
        item = self.add("Open the linked Review", list_records.ItemState.NEW, number=1)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        _ = self.add("Keep Working available", list_records.ItemState.WORKING, number=2)
        respond = serve.ReviewLinksHandler.send_encoded_response

        def cut_card(handler: serve.ReviewLinksHandler, status: int, body: bytes, media: str,
                     headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
            if urlsplit(handler.path).path == list_page.STUDIO_CARD_PATH and status == 200:
                body = body[:-1]
            respond(handler, status, body, media, headers, prepared, cache_gzip=cache_gzip)

        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            for name, hide_source in (("source shown", ""), ("source hidden", r"""
 document.querySelector('[data-filter-row="show"] [data-filter-value="working"]').click();
 check(row(1).hidden,'The filter hides the source.');
""")):
                with self.subTest(name):
                    with patch.object(serve.ReviewLinksHandler, "send_encoded_response", cut_card):
                        self.studio_review_check(r"""
 const link=()=>row(1)?.querySelector('a[data-list-review-card]');
 await until(link);
 const opening=open(link());
""" + hide_source + r"""
 await opening;
 await paint();
 const frame=dialog.querySelector('iframe');
 check(dialog.open && frame && getComputedStyle(frame).visibility==='hidden','A cut Review card stays hidden.');
 check(!document.querySelector('[data-record-link-notice]:not([hidden])') &&
   document.querySelector('[data-review-refresh-error]').hidden,'The page does not ask the user to open the card again.');
""")
                    self.studio_review_check(r"""
 const frame=dialog.querySelector('iframe');
 await until(()=>getComputedStyle(frame).visibility==='visible');
 check(frame.contentDocument.querySelector('.review-box')?.dataset.key===KEY,'The complete Review card opens by itself.');
 close();
 document.querySelector('[data-filter-row="show"] [data-filter-value="all"]').click();
""".replace("KEY", json.dumps(key)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_review_frame_keeps_a_complete_change_page(self) -> None:
        item = self.add("Open a published change", number=1)
        _, page, status = self.linked_change_records(item)
        with patch.object(change_review, "_commit"):
            _ = change_review.set_row_kind(page.review_list, "C1", "See in action", page.production)
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the published change.", waiting_why="Work continues.")
        _ = the_list.link(MORTY.id, item.id, (review_items.investigation_record_key(review),), source="morty")
        published = status.root / "change"
        published.mkdir(parents=True)
        _ = (published / change_page.MANIFEST).write_text(json.dumps({
            "review_list": str(page.review_list), "production": str(page.production),
            "rows": ["C1"], "token": "fixture",
        }))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const link=()=>row(1)?.querySelector('a[data-list-review-card]');
 await until(link);
 const card=await open(link());
 check(card.querySelector('.review-box'),'The Studio Review card opens.');
 const frame=dialog.querySelector('iframe');
 const loaded=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 frame.contentWindow.location.href='/change/changes.html';
 await loaded;
 const change=frame.contentDocument?.querySelector('#C1[data-change-card] h1');
 check(dialog.open && frame.isConnected && getComputedStyle(frame).visibility==='visible' &&
   change?.textContent==='Keep the List filters and scroll position' && change.getClientRects().length,
   'The published change remains visible in the Review frame.');
 check(row(1).querySelector('[data-record-link-notice]').hidden &&
   document.querySelector('[data-review-refresh-error]').hidden,
   'Studio shows no load failure for the published change.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_review_frame_keeps_a_static_snapshot(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the snapshot.", waiting_why="Work continues.")
        item = self.add("Open the linked Review", number=1)
        _ = the_list.link(MORTY.id, item.id, (review_items.investigation_record_key(review),), source="morty")
        with self.studio_review_server() as origin:
            _ = (self.root / "reviews" / "snapshot.html").write_bytes(
                b'<!doctype html><title>Review snapshot</title>')
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const link=()=>row(1)?.querySelector('a[data-list-review-card]');
 await until(link);
 await open(link());
 const frame=dialog.querySelector('iframe');
 const loaded=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 frame.contentWindow.location.href='/snapshot.html';
 await loaded;
 const doc=frame.contentDocument;
 check(dialog.open && frame.isConnected && getComputedStyle(frame).visibility==='visible' &&
   doc?.title==='Review snapshot' && doc.body?.lastElementChild?.matches('meta[data-studio-detail-complete]'),
   'The static snapshot stays visible in the Review frame.');
 check(row(1).querySelector('[data-record-link-notice]').hidden &&
   document.querySelector('[data-review-refresh-error]').hidden,
   'Studio shows no load failure for the static snapshot.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_shows_the_missing_review_card(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        item = self.add("Open the linked Review", number=1)
        _ = the_list.link(MORTY.id, item.id, (review_items.investigation_record_key(review),), source="morty")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            for message in ("This item is no longer on the list.", "This item is not in the current snapshot."):
                with (self.subTest(message=message),
                      patch.object(review_page.ReviewSnapshot, "linked_card", side_effect=LookupError(message))):
                    self.studio_review_check(r"""
 const link=()=>row(1)?.querySelector('a[data-list-review-card]');
 await until(link);
 const doc=await open(link());
 const error=doc.querySelector('#review-card-failure');
 check(dialog.open && error?.textContent===MESSAGE && error.getClientRects().length &&
   getComputedStyle(dialog.querySelector('iframe')).visibility==='visible' &&
   document.querySelector('[data-review-refresh-error]').hidden,
   'A complete 404 shows the server message.');
 close();
""".replace("MESSAGE", json.dumps(message)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_studio_shows_the_review_card_while_its_image_loads(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        item = self.add("Open the linked Review", number=1)
        _ = the_list.link(MORTY.id, item.id, (review_items.investigation_record_key(review),), source="morty")
        release_image = threading.Event()
        respond = serve.ReviewLinksHandler.send_encoded_response
        get = serve.ReviewLinksHandler.do_GET

        def add_image(handler: serve.ReviewLinksHandler, status: int, body: bytes, media: str,
                      headers: dict[str, str], prepared: bytes, *, cache_gzip: bool = False) -> None:
            if urlsplit(handler.path).path == list_page.STUDIO_CARD_PATH and status == 200:
                body = body.replace(b'</body>', b'<img src="/slow-proof.png" alt="Proof"></body>', 1)
            respond(handler, status, body, media, headers, prepared, cache_gzip=cache_gzip)

        def serve_image(handler: serve.ReviewLinksHandler) -> None:
            if handler.path == '/slow-proof.png':
                _ = release_image.wait(TEST_HANG_GUARD_SECS)
                handler.send_response(204)
                handler.end_headers()
            else:
                get(handler)

        with (patch.object(serve.ReviewLinksHandler, "send_encoded_response", add_image),
              patch.object(serve.ReviewLinksHandler, "do_GET", serve_image),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin)
            try:
                self.studio_review_check(r"""
 const link=()=>row(1)?.querySelector('a[data-list-review-card]');
 await until(link);
 link().click();
 const frame=dialog.querySelector('iframe');
 let loaded=false;
 frame.addEventListener('load',()=>{loaded=true;});
 await until(()=>getComputedStyle(frame).visibility==='visible');
 const doc=frame.contentDocument;
 check(doc.querySelector('.review-box') && !doc.querySelector('img[alt="Proof"]').complete && !loaded,
  'The card is visible before the image and iframe finish loading.');
""")
            finally:
                release_image.set()

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_refresh_reads_the_current_linked_review(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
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
 const copy=new URL(link().href).searchParams.get('list-copy');
 const doc=await open(link());
 check(copy && new URL(doc.URL).searchParams.get('list-copy')===copy,'The dialog requests the copy from the link.');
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
    def test_browser_studio_keeps_the_copy_on_a_pasted_review_link(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        item = self.add("Open the pasted Review link", number=1)
        key = review_items.investigation_record_key(review)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        with self.studio_review_server() as origin:
            snapshot = review_page.build_snapshot(self.root / "reviews")
            copy = review_page.list_review_copy(snapshot.list_detail_records[key])
            url = origin + review_page.card_url(key) + '&' + urlencode({'list-copy': copy})
            _ = the_list.update(MORTY.id, item.id, {"latest_status": f"Read {url}"}, source="morty")
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 await until(()=>row(1));
 const details=await openRow(row(1));
 const link=details.querySelector('.list-field-latest_status a.item-url');
 check(link && !link.hasAttribute('data-list-review-card'),'The link comes from pasted text.');
 const place=new URL(link.href).searchParams.get('at.studio');
 const copy=new URL(place,link.href).searchParams.get('list-copy');
 const doc=await open(link);
 check(copy===EXPECTED_COPY && new URL(doc.URL).searchParams.get('list-copy')===copy,'The pasted link keeps its copy.');
""".replace('EXPECTED_COPY', json.dumps(copy)))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_studio_resolves_a_pasted_review_key_for_its_list_item(self) -> None:
        folder = record_store.default_question_folder(MORTY.id)
        question = update_registration.OutstandingItem(
            since="2026-11-12T12:00", text="Current question copy", question="Which copy is open?", asked_by=DWIGHT.id)
        current = update_registration.QuestionRecord(folder / f"question-{DWIGHT.id}-copy.md",
                                                     MORTY.id, DWIGHT.id, question, "open")
        folder.mkdir(parents=True, exist_ok=True)
        update_registration.write_question_record(current)
        archive = folder / "archive" / current.path.name
        archive.parent.mkdir()
        update_registration.write_question_record(replace(
            current, path=archive, status="closed",
            item={**question, "since": "2026-11-13T12:00", "text": "Archived question copy"}))
        key = review_items.question_record_key(current)
        item = self.add("Open an older Review link", number=1)
        _ = the_list.link(MORTY.id, item.id, (key,), source="morty")
        with self.studio_review_server() as origin:
            snapshot = review_page.build_snapshot(self.root / "reviews")
            self.assertEqual(review_items.source_path(snapshot.records[key]), current.path)
            self.assertEqual(review_items.source_path(snapshot.list_detail_records[key]), current.path)
            url = origin + review_page.PAGE_PATH + "?" + urlencode({"jump": key})
            _ = the_list.update(MORTY.id, item.id, {"latest_status": f"Read {url}"}, source="morty")
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 await until(()=>row(1));
 const details=await openRow(row(1));
 const link=details.querySelector('.list-field-latest_status a.item-url');
 check(link && !new URL(link.href).searchParams.has('list-copy'),'The pasted URL has no copy selector.');
 const doc=await open(link);
 check(doc.body.textContent.includes('Current question copy'),'The pasted key opens the List copy.');
 check(doc.querySelector('[data-review-form]'),'The open copy has Review actions.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_review_mark_read_updates_the_item_behind_the_window(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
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

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_review_window_reads_the_shown_answer_of_the_item(self) -> None:
        review = investigation.write_record(OWNER.id, "Find the cause", "Read the failed check.", waiting_why="Work continues.")
        item = self.answered_item("Read the linked answer")
        _ = the_list.link(MORTY.id, item.id, (review_items.investigation_record_key(review),), source="morty")
        with patch("scripts.review_links.answer_sources.file_saved_investigation"):
            _ = investigation.answer(review.owner, review.id, "The timeout was too short.")
        self.assertTrue(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const link=()=>row(NUMBER)?.querySelector('a[data-list-review-card]');
 await until(link);
 check(row(NUMBER).dataset.unreadAnswer==='true','The item has an unread answer.');
 const card=await open(link());
 const button=card.querySelector('[data-review-form] button[value="read"]');
 button.form.requestSubmit(button);
 await until(()=>!dialog.open && row(NUMBER)?.dataset.unreadAnswer!=='true');
""".replace("NUMBER", str(item.number)))
        self.assertFalse(list_records.unread_answer_ids(list_records.load(MORTY.id, item.id)))

    def test_list_item_title_omits_the_stored_unit(self) -> None:
        item = self.add("Legacy unit")
        _ = the_list.update(MORTY.id, item.id, {"unit": "old-unit"}, source="test")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        stored = path.read_text().replace('unit: "old-unit"\n', f'unit: "{OWNER.id}"\n', 1)
        _ = path.write_text(stored)
        self.assertEqual(list_records.load(MORTY.id, item.id).unit, OWNER.id)
        body = self.render_card_fixture(self.root / "reviews").decode()
        title_cell = body.split('<td data-label="Item">', 1)[1].split('</td>', 1)[0]
        self.assertIn('<strong>Legacy unit</strong><div data-tag-editor>', title_cell)
        self.assertEqual(path.read_text(), stored)

        names = staff_names.StaffNames(staff.StaffSnapshot((), retired_producers=(DWIGHT,)))
        self.assertEqual(list_page.field_html("unit", DWIGHT.id, NOW, names, definition=workflow.FIXED), DWIGHT.name)
        self.assertEqual(list_page.field_html("unit", "old-unit", NOW, names, definition=workflow.FIXED), "old-unit")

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

    def test_item_text_routes_action_cards_and_keeps_change_cards(self) -> None:
        origin = "https://console.test"
        for key in (f"action/{uuid4()}", "rebuild/mac", "action/C1", "rebuild/C1"):
            expected = (console_paths.console_place_url("studio", review_actions.studio_card_url(key))
                        if key.endswith("/C1") else "/console/" + FOR_YOU_QUERY)
            for field in ("body", "item", "jump"):
                with self.subTest(key=key, field=field):
                    url = origin + review_page.PAGE_PATH + "?" + urlencode({field: key, "view": "card"})
                    self.assertIn(f'href="{html.escape(origin + expected)}"', list_page.item_text_html(url))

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
        hidden_event = list_records.ItemChange(NOW, list_records.FieldChange("Updated", {"description": hidden}), "nate")
        question = list_records.NativeQuestionItem(list_records.QuestionItemKind.TO_NATE, "")
        item = replace(item, native_question=question, item_type=list_records.ItemType.QUESTION, log=(hidden_event,))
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

    def test_links_box_shows_a_picture_linked_only_in_its_record(self) -> None:
        item, other = self.add("Check the pictures", evidence=""), self.add("Another item", evidence="")
        single = self.register_linked_picture(item, "Overview")
        single["registered_at"] = "2026-11-01T00:00:00+00:00"
        image_store.write_record(images.images_root(self.root / "reviews") / single["id"], single)
        pair = self.register_linked_picture(item, "Details", pair=True)
        foreign = self.register_linked_picture(item, "Another List", keeper=OTHER.id)
        rows = self.picture_rows(item)
        self.assertNotIn(foreign["id"], rows, "The item shows a picture of an item in another List folder.")
        self.assertEqual(list(rows), [single["id"], pair["id"]], "The linked picture has no thumbnail in the Links box.")
        for record, files in ((single, ("image.png",)), (pair, ("before.png", "after.png"))):
            row = rows[record["id"]]
            self.assertEqual(re.findall(r'<img src="([^"]+)"', row), [images.image_path(record, file) for file in files])
            self.assertEqual(row.count("data-delete-picture"), 1)
            self.assertIn(f'href="{html.escape(picture_links.console_link("", record["id"]))}"', row)
        self.assertEqual(self.picture_rows(other), {})

    def test_a_linked_picture_with_an_address_shows_one_time(self) -> None:
        item = self.add("Check the pictures", evidence="")
        linked = self.register_linked_picture(item, "In the record")
        linked["registered_at"] = "2026-11-01T00:00:00+00:00"
        image_store.write_record(images.images_root(self.root / "reviews") / linked["id"], linked)
        named = self.register_linked_picture(item, "In the text")
        item = the_list.update(MORTY.id, item.id, {"evidence": f"{images.PAGE_PATH}#image={named['id']}"}, source="morty")
        rows = self.picture_rows(item)
        self.assertEqual(list(rows), [named["id"], linked["id"]], "The box must show the picture in the text and the linked picture.")
        self.assertIn('<span class="item-link-field">Evidence</span>', rows[named["id"]])

    def test_a_replaced_picture_shows_one_time(self) -> None:
        root = self.root / "reviews"
        entry = list_page.ListRecord(MORTY.id, self.add("Check the pictures", evidence=""))
        _, newer = (self.register_linked_picture(entry.item, "Overview") for _ in range(2))
        store = list_page.PictureLinkStore(root)
        # The render reads the folder before the older copy goes.
        self.assertEqual(len(list(store.linked_to(MORTY.id, entry.item.id))), 2)
        self.assertEqual(len(images.replace_older_copies(root, newer)), 1)
        log = list_page.item_log(entry, NOW, staff_names.read(), frozenset())
        rows = [row.picture for row in list_page.item_link_rows(entry, log, "", store)]
        self.assertEqual(rows, [newer], "The box must show the new copy one time.")

    def test_delete_accepts_a_picture_linked_only_in_its_record(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the pictures", evidence="")
        deleted, kept = (self.register_linked_picture(item, title)["id"] for title in ("Delete this", "Keep this"))
        try:
            list_page.delete_list_picture(root, list_page.ListRecord(MORTY.id, item), deleted)
        except question_record.AnswerRefused as error:
            self.fail(f"The item refused to delete its linked picture: {error}")
        self.assertTrue(image_store.is_removed(images.images_root(root) / deleted))
        self.assertEqual(list(self.picture_rows(item)), [kept])

    def test_a_linked_picture_changes_the_card_version(self) -> None:
        root = self.root / "reviews"
        working = self.add("An open item", evidence="")
        closed = the_list.close(MORTY.id, self.add("A closed item", evidence="").id, "Checked.", source="nate")

        def version(item: list_records.ListItem) -> str:
            closed_item = item.state is list_records.ItemState.CLOSED
            page = (list_page.render_closed_rows(root) if closed_item else list_page.render(root, include_counts=False)).decode()
            return page.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split('data-list-card-version="', 1)[1].split('"', 1)[0]

        def closed_rows() -> str:
            return list_page.render(root, include_counts=False).decode().split('data-closed-version="', 1)[1].split('"', 1)[0]

        for item in (working, closed):
            with self.subTest(state=item.state.value):
                first, first_rows = version(item), closed_rows()
                self.assertEqual(version(item), first)
                picture = self.register_linked_picture(item, "New picture")
                self.assertNotEqual(version(item), first, "The new picture did not change the card version.")
                if item is closed:
                    self.assertNotEqual(closed_rows(), first_rows, "The new picture did not change the version of the Closed rows.")
                images.delete(root, picture["id"])
                self.assertEqual(version(item), first, "The deleted picture stays in the card version.")

    def test_studio_reads_the_images_folder_one_time(self) -> None:
        root = self.root / "reviews"
        items = [self.add(title, evidence="") for title in ("First", "Second", "Third")]
        for item in items[:2]:
            _ = self.register_linked_picture(item, "A picture")
        closed = the_list.close(MORTY.id, items[0].id, "Checked.", source="nate")

        def folder_reads(render: Callable[[], object]) -> int:
            with patch.object(os, "scandir", wraps=os.scandir) as scan:
                _ = render()
            return sum(call.args == (images.images_root(root),) for call in scan.call_args_list)

        self.assertEqual(folder_reads(lambda: list_page.render(root, include_counts=False)), 1,
                         "Studio must read the images folder one time.")
        self.assertEqual(folder_reads(lambda: self.picture_rows(closed)), 1,
                         "The detail of a Closed item must read the images folder one time.")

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
        run = list_records.ScheduledRun(NOW + timedelta(days=1), ",".join(urls))
        item = the_list.add(MORTY.id, "Check the schedule", owner=OWNER.id, source="nate",
                            changes={"state": list_records.ItemState.SCHEDULED, "schedule": run})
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
        first = list_records.ScheduledRun(NOW + timedelta(days=1), ",".join(urls))
        second_urls = ["https://three.test/check", "https://four.test/check"]
        second = list_records.ScheduledRun(first.start + timedelta(days=1), ",".join(second_urls))
        series = list_records.ScheduledSeries(
            first, repeat_rule.parse("FREQ=DAILY;COUNT=2"), list_records.series_run_limit(),
            exceptions=(list_records.RunException(2, second),))
        item = the_list.add(MORTY.id, "Check the schedule log", owner=OWNER.id, source="nate",
                            changes={"state": list_records.ItemState.SCHEDULED, "schedule": series})
        log = list_page.item_log(list_page.ListRecord(MORTY.id, item), NOW, staff_names.read(), frozenset())
        anchors = ElementTree.fromstring(f"<ol>{log.markup}</ol>").findall(".//a")
        self.assertEqual([(anchor.get("href"), anchor.tail) for anchor in anchors],
                         [(urls[0], ","), (urls[1], None), (second_urls[0], ","), (second_urls[1], None)])

    def test_blocking_condition_links_keep_asterisks_and_apostrophes_inside_paths(self) -> None:
        _ = self.add("Blocking item", number=210)
        wildcard = "https://example.test/build/*/linux"
        apostrophe = "https://example.test/build/o'brien"
        item = the_list.add(MORTY.id, "Inspect the links", owner=OWNER.id, source="nate", changes={
            "blocked_by": (list_records.ItemDependency(210, f"See {wildcard},{apostrophe}'*?!."),),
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
            ("/console/" + console_paths.console_place_query("studio", list_place), "List item 210"),
            (list_place, "List item 210"),
            (list_page.PAGE_PATH + list_page.item_link(MORTY.id, 210), "List item 210"),
            ("/console/" + console_paths.console_place_query("list", list_page.PAGE_PATH + list_page.item_link(MORTY.id, 210)),
             "List item 210"),
            ("/console/" + console_paths.console_place_query("review", review_place), "Review item"),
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
        note = list_records.ItemChange(NOW + timedelta(hours=3), f"Also read {external}.", "morty")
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
        questions = list_page.panel_questions(entry, entry.item.questions, NOW, frozenset({"Q1"}), names,
                                              answer_links=list_page.AnswerLinks(MORTY.id, list_page.ListLinks.empty(MORTY.id), 0))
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
                "blocked_by": (list_records.ItemDependency(210, f"Check {shared} and {condition}."),),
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

    def test_collapsed_list_row_links_only_the_next_step_url(self) -> None:
        url = "https://console.test/check"
        item = the_list.add(MORTY.id, f"See {url}", owner=OWNER.id, source="nate", changes={
            "next_step": f"Read **this** {url}.",
            "next_check": list_records.CheckCondition(url),
            "eta": list_records.EtaDescription(url),
        })
        body = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
        row = body.split('<tr class="list-row">', 1)[1].split("</tr>", 1)[0]
        self.assertIn(f"<strong>See {url}</strong>", row)
        step = f'<p>Read <strong>this</strong> <a class="item-url" href="{url}" target="_blank" rel="noopener">{url}</a>.</p>'
        self.assertIn(f'<td data-label="Next step">{step}</td>', row)
        self.assertEqual(row.count("<a "), 1)
        band = list_page.top_item_band(list_page.ListRecord(MORTY.id, item), NOW, staff_names.read(),
                                       links=lambda: list_page.ListLinks.empty(MORTY.id), definition=workflow.FIXED)
        self.assertIn(f'<div class="list-top-next">{step}</div>', band)
        saved = list_page.saved_action_state(MORTY.id, item.id, include_detail=True)
        self.assertEqual(saved.get("next_step_html"), step)
        self.assertNotIn("list-field-next_step", saved.get("detail_html", ""))
        detail = body.split('<div class="list-panel list-panel-column">', 1)[1].split('<script', 1)[0]
        self.assertIn(f'href="{url}" target="_blank" rel="noopener"', detail)

    def test_blocking_condition_links_the_url_once_in_the_links_section(self) -> None:
        _ = self.add("First blocking item", number=210)
        _ = self.add("Second blocking item", number=211)
        url = "https://example.test/check"
        item = the_list.add(MORTY.id, "Inspect the check", owner=OWNER.id, source="nate", changes={
            "latest_status": f"Read {url}.",
            "blocked_by": (list_records.ItemDependency(210, f"Check <proof> at {url}!"),
                           list_records.ItemDependency(211, f"Confirm {url}.")),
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
        history = tuple(list_records.ItemChange(NOW, f"Note {index}.", "morty") for index in range(32))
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
        self.assertNotIn(late, list_page.item_state_badges(item, definition=workflow.FIXED))
        receipts = list_records.folder(MORTY.id) / ".question-reminders"
        receipts.mkdir()
        _ = (receipts / f"{item.id}-Q1-owner").write_text(NOW.isoformat())
        self.assertFalse(the_list.question_late(item, MORTY.id))
        _ = (receipts / f"{item.id}-Q1-producer").write_text(NOW.isoformat())
        self.assertTrue(the_list.question_late(item, MORTY.id))
        self.assertIn(late, list_page.item_state_badges(item, question_late=True, definition=workflow.FIXED))
        answered = replace(question, answer=question_record.Answer("It ran out of disk.", NOW.isoformat()))
        self.assertFalse(the_list.question_late(replace(item, questions=(answered,)), MORTY.id))

    def test_answer_state_names_the_newest_answer_and_its_time(self) -> None:
        """List 2495 (List 2397): the status names who gave the newest answer."""
        item = self.add("Show the newest answer")
        answered_at = NOW + timedelta(days=2)
        question = question_record.Question("Q1", NOW.isoformat(), "Did it arrive?",
                                            question_record.Answer("It arrived.", answered_at.isoformat()))
        item = replace(item, questions=(question,),
                       log=(*item.log, list_records.ItemChange(answered_at, list_records.QuestionAnswered("Q1"), MORTY.id)))
        self.assertEqual(list_page.answer_state_text(item, staff_names.read(), MORTY.id),
                         "Answered by morty.")
        self.assertEqual(list_page.answer_state_text(replace(item, questions=()), staff_names.read(), MORTY.id), "")

    def test_a_question_uses_the_answer_of_its_conversation(self) -> None:
        """List 6335: the filed copy can still wait for an answer that the conversation has."""
        to_nate, from_nate = list_exchange.ConversationOrigin.TO_NATE, list_exchange.ConversationOrigin.FROM_NATE
        shown = self.add("Set the width")
        for origin, asker, answerer in ((to_nate, OWNER.id, list_exchange.Nate.USER),
                                        (from_nate, list_exchange.Nate.USER, DWIGHT.id)):
            with self.subTest(origin=origin):
                asks_nate = origin is to_nate
                key = f"question/{OWNER.id}/copy.md" if asks_nate else "submission/question/copy"
                filed = list_exchange.FiledExchange(
                    list_exchange.Source.STAFF_QUESTION if asks_nate else list_exchange.Source.SCOPED_REPLY,
                    key, "initial" if asks_nate else "followup:1",
                    list_exchange.Direction.QUESTION_TO_NATE if asks_nate else list_exchange.Direction.ANSWER_TO_NATE,
                    "Which width fits?", NOW, asker, answerer, list_exchange.QuestionWithoutAnswer.OPEN)
                ask = list_exchange.Message(list_exchange.exchange_message_id(filed), asker, filed.question, NOW,
                                            recipient=None if asks_nate else DWIGHT.id)
                reply = list_exchange.Message("reply", answerer, "Use the width of item 77.", NOW, reply_to=ask.id,
                                              request="answer", action=list_exchange.ConversationAction.REPLY)
                kind = list_records.QuestionItemKind.TO_NATE if asks_nate else list_records.QuestionItemKind.FROM_NATE
                waiting = replace(shown, filed_exchanges=(filed,),
                                  native_question=list_records.NativeQuestionItem(kind, key),
                                  conversation=list_exchange.Conversation(origin, ask.id, list_exchange.ConversationTurn.NATE, (ask,)))
                assert waiting.conversation is not None
                answered = replace(waiting, conversation=replace(waiting.conversation, messages=(ask, reply)))
                for item, numbers in ((waiting, []), (answered, [77])):
                    entry = list_page.ListRecord(MORTY.id, item)
                    self.assertEqual(list_page.prose_references(entry, list_page.facts_log(entry))[0], numbers)

    def test_log_marks_historical_question_events_with_bold_labels_and_the_question_class(self) -> None:
        item = self.add("Show historical questions")
        question = question_record.Question("Q2", NOW.isoformat(), "Which check failed?")
        item = replace(item, log=(*item.log,
            list_records.ItemChange(NOW, list_records.QuestionAnswered("Q1"), "morty"),
            list_records.ItemChange(NOW, list_records.QuestionClosed(question), "nate")))
        log = list_page.item_log(list_page.ListRecord(MORTY.id, item), NOW.astimezone(user_zone()),
                                 staff_names.read(), frozenset()).markup
        self.assertIn('<li class="question" data-log-index="1">', log)
        self.assertIn('<div><strong>Answer from morty</strong>',
                      re.sub(r'<span class="staff-name"[^>]*>(.*?)</span>', r'\1', log))
        self.assertIn('<li class="question" data-log-index="2">', log)
        self.assertIn('<div><strong>Question</strong> closed with the item', log)
        self.assertNotIn('Q1', log)
        self.assertNotIn('Q2', log)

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
 const tip=getComputedStyle(number,'::after');
 check(parseFloat(tip.height)>=parseFloat(tip.lineHeight),'The tooltip frame holds its line of text.');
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
        assert isinstance(item.report, list_records.ListReport)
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

    def test_report_only_review_changes_the_studio_row_version(self) -> None:
        root = self.root / "reviews"
        request = new_item_dialog.NewItemRequest(
            f"r1-{uuid4().hex}-bug-{MORTY.id}", new_item_dialog.SubmissionKind.BUG, MORTY.id,
            "The menu hides choices.", new_item_dialog.NoEvidence())
        saved = review_submissions.submit(request)
        native = saved.record
        assert isinstance(native, investigation.Investigation)
        key = review_items.investigation_record_key(native)
        report = list_records.ListReport(list_records.ReportKind.BUG, key, request.words, native.submission_scope)
        destination = the_list.file_report(MORTY.id, report, native.title, owner=OWNER.id, producer=DWIGHT.id,
                                           unit="", source="nate")
        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, f"L{destination.number}"))
        self.assertNotIn(key, entry.item.reviews)
        snapshot = review_page.build_snapshot(root)
        scope = review_page.ListReportReview(key, native.submission_scope)
        review = snapshot.list_detail_records[scope]
        source = review.source
        assert isinstance(source, review_items.InvestigationSource)
        submission = source.record.submission
        assert isinstance(submission, new_item_dialog.ReviewSubmission)
        answer = replace(source.record, answer="The menu has a new answer.")
        image = new_item_dialog.ImageReference("a123456789ab", "changed.png")
        attachment = replace(answer, submission=replace(submission, images=(image,)))
        versions: list[bytes] = []
        for record in (source.record, answer, attachment):
            reviews = {scope: replace(review, source=replace(source, record=record))}
            published = replace(snapshot, list_detail_records=reviews)
            body = list_page.render(root, defer_counts=True, review_records=published.records)
            row = body.split(f'data-key="{entry.key}"'.encode(), 1)[1].split(b">", 1)[0]
            self.assertNotIn(b'data-list-review-keys', row)
            version = row.split(b'data-list-card-version="', 1)[1].split(b'"', 1)[0]
            versions.append(version)
        self.assertEqual(len(set(versions)), 3)
        # A published change can be the first report. The answer to the filed report keeps its links correct.
        named = self.add("The named item")
        change = list_records.ListReport(list_records.ReportKind.CHANGE, "runner/C15", "The switch is blue.")
        item = replace(entry.item, report=change, later_reports=(report,), record_details={change.evidence_key: {}})
        store = list_records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, item)
        answer = replace(source.record, answer=f"See item {named.number}.")
        # The page shows the answer only when the publication holds each review of the item.
        change_source = review_items.ChangeSource(
            self.root / "changes.md", {"#": "C15"},
            change_routing.ChangeAssignment(change_routing.ShowrunnerOwnChange(OWNER.id, OWNER.name), self.root / "sdlc.md"),
            delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery()))
        change_review_item = review_items.ReviewItem(
            change.evidence_key, "C15", review_items.ReviewType.CHANGE, OWNER.id, OWNER.id, change.words,
            review_items.ReviewState.OPEN, review_items.ReviewTimes(NOW, NOW), (), (), change_source)
        published = replace(snapshot, list_detail_records={
            scope: replace(review, source=replace(source, record=answer)), change.evidence_key: change_review_item})

        def answer_link() -> tuple[str, str]:
            body = list_page.render(root, defer_counts=True, review_records=published.records).decode()
            row = body.split(f'data-key="{entry.key}"', 1)[1].split(">", 1)[0]
            detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item), status=change_page.DeliveryStatus(root),
                                                  review_records=published.records).decode()
            link = re.search(rf'See item <a [^>]*href="([^"]+)"[^>]*>{named.number}</a>', detail)
            assert link is not None
            return row.split('data-list-prose-version="', 1)[1].split('"', 1)[0], link[1]

        opened = item_links.ItemLinkTarget(MORTY.id, named.number, named.title, closed=False)
        before, href = answer_link()
        self.assertNotEqual(before, "")
        self.assertEqual(href, html.escape(opened.fragment()))
        _ = the_list.close(MORTY.id, named.id, "Done.", source="morty")
        after, href = answer_link()
        self.assertNotEqual(after, before)
        self.assertEqual(href, html.escape(replace(opened, closed=True).fragment()))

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
        report = list_records.ListReport(list_records.ReportKind.BUG, review_items.investigation_record_key(native), words,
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
        item = self.add("Ask about the review", item_type=list_records.ItemType.QUESTION)
        _ = self.add("First related item", number=750)
        _ = self.add("Second related item", number=916)
        _ = the_list.link(MORTY.id, item.id, ("question/morty/Q748",), source="morty")
        _ = the_list.update(MORTY.id, item.id, {"related_to": (916, 750)}, source="morty")
        saved = list_records.load(MORTY.id, item.id)
        question = replace(saved, native_question=list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, "submission/question/item-numbers"))
        self.assertEqual(list_page.linked_review_keys(question), ())
        self.assertEqual(list_page.review_summary(question, {}, NOW), "")
        self.assertEqual(list_page.review_links(question, {}, NOW, list_page.AnswerLinks(MORTY.id, list_page.ListLinks.empty(MORTY.id), 0)),
                         "<div data-list-review-links></div>")
        log = list_page.item_log(list_page.ListRecord(MORTY.id, question), NOW, staff_names.read(), frozenset()).markup
        self.assertNotIn("Linked", log)
        self.assertNotIn("morty/Q748", log)
        links = [html.escape(list_page.item_link(MORTY.id, number), quote=True) for number in (916, 750)]
        self.assertIn("Related to</dt><dd>" + ", ".join(
            f'<a data-list-linked-card aria-haspopup="dialog" href="{href}">#{number}</a>'
            for href, number in zip(links, (916, 750), strict=True)) + "</dd>", log)
        ordinary = list_page.item_log(list_page.ListRecord(MORTY.id, saved), NOW, staff_names.read(), frozenset()).markup
        self.assertIn("Linked: a question", ordinary)
        self.assertNotIn("morty/Q748", ordinary)
        self.assertEqual(list_page.linked_review_keys(saved), ("question/morty/Q748",))

    def test_question_item_log_shows_no_field_that_repeats_the_question(self) -> None:
        """List 1029: the log of a question item does not repeat the words of the question."""
        words = "Why is the memory chart empty for the active build?"
        item = self.add("Why is the memory chart empty", item_type=list_records.ItemType.QUESTION)
        item = the_list.update(MORTY.id, item.id, {"description": words, "next_step": "Read the chart."}, source="morty")
        question = replace(item, native_question=list_records.NativeQuestionItem(
            list_records.QuestionItemKind.FROM_NATE, "submission/question/repeat"))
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
        marks = frozenset({list_records.ItemMark.PAUSED})
        item = self.add("Show the state once", list_records.ItemState.WORKING, marks=marks)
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
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual((saved.state, saved.marks), (list_records.ItemState.WORKING, marks))

    def test_legacy_log_text_renders_with_a_new_field_change(self) -> None:
        item = self.add("Keep the original log")
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        base, _, _ = path.read_text().partition("## Log\n\n")
        _ = path.write_text(base + "## Log\n\n- 2026-11-16 17:30:00+00:00 Recorded <old words> — nate\n"
            + '- {"time": "2026-11-16T17:35:00+00:00", "source": "the List", '
            + '"action": "Unparked", "delivered_change": "sdlc/C1"}\n')
        original = list_records.load(MORTY.id, item.id)
        _ = the_list.update(MORTY.id, item.id, {"eta": NOW + timedelta(hours=3),
            "evidence": 'Source checkins.json item:\n\n{"owner": "sdlc"}\n'}, source="morty")
        _ = the_list.clean_evidence(MORTY.id, source="morty")
        _ = the_list.link(MORTY.id, item.id, ("review<key>",), source="morty")
        _ = the_list.unlink(MORTY.id, item.id, ("review<key>",), source="morty")
        _ = the_list.close(MORTY.id, item.id, "Keep this record.", source="morty")
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        self.assertEqual(list_records.load(MORTY.id, item.id).log[0], original.log[0])
        body = self.render_card_fixture(self.root / "reviews").decode()
        log = body.split('<ol class="list-log">', 1)[1].split("</ol>", 1)[0]
        self.assertIn("Recorded &lt;old words&gt;", log)
        self.assertIn("Unparked because a linked change is ready.", log)
        self.assertIn("ETA</dt><dd>16:00 EST</dd>", log)
        self.assertIn("Linked: an old item", log)
        self.assertIn("Unlinked: an old item", log)
        self.assertNotIn("review&lt;key&gt;", log)
        self.assertNotIn("review<key>", log)
        self.assertIn("Reopened <small>", log)
        self.assertIn("Removed the migration copy of checkins.json from Evidence", log)

    def test_old_added_log_uses_the_field_renderer(self) -> None:
        fields = {"title": "Keep the original log", "owner": OWNER.id, "producer": MORTY.id,
                  "state": "Working", "eta": repr(list_records.EtaRange(NOW + timedelta(hours=1), NOW + timedelta(hours=2))),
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
                                 source=list_records.PAGE_SOURCE, notice=notice)
        with patch.object(change_page, "send_to_staff") as send:
            delivery = list_page.submit(root, urlencode(fields))
            self.assertEqual(list_records.load(MORTY.id, item.id), closed)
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
                               source=list_records.PAGE_SOURCE, notice=notice)
            sweep()
            saved = list_records.load(MORTY.id, item.id)
            _ = list_page.submit(root, urlencode(fields))
            self.assertEqual(list_records.load(MORTY.id, item.id), saved)
            with self.assertRaisesRegex(list_records.ListError, "this request already has a different action or words"):
                _ = list_page.submit(root, urlencode({**fields, "words": "Check a different report."}))

            empty = images.images_root(root) / words.split("=")[-1]
            empty.mkdir()
            try:
                with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}),
                      self.assertRaisesRegex(picture_links.PictureWordsUnavailable, "Cannot check the picture links")):
                    _ = list_page.submit(root, urlencode(fields))
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)
            finally:
                empty.rmdir()

        with self.subTest(retry="literal picture words and a live picture link"):
            link, = self.register_picture_links("Keep this picture")
            item = self.add("Remove the picture report")
            fields = self.fields(item, "remove", words=f"  Check {link}  ")
            notice = the_list.PageItemNotice(fields["request"], "Removed.", "remove", "Check (picture link)")
            closed = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                    source=list_records.PAGE_SOURCE, notice=notice)
            with self.assertRaisesRegex(list_records.ListError, "this request already has a different action or words"):
                _ = list_page.submit(root, urlencode(fields))
            self.assertEqual(list_records.load(MORTY.id, item.id), closed)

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
                                   source=list_records.PAGE_SOURCE, notice=notice)
                shutil.rmtree(directory / second_id)
                sweep()
                if separator:
                    shutil.rmtree(directory / first_id)
                saved = list_records.load(MORTY.id, item.id)
                receipt = the_list.remove_receipt(saved, fields["request"])
                assert isinstance(receipt, list_records.PageFeedback)
                self.assertEqual(receipt.form_words, f"Check {first}{separator}(picture deleted)")
                _ = list_page.submit(root, urlencode(fields))
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)

        with self.subTest(retry="the saved link names an intermediate replacement"):
            original, intermediate = self.register_picture_links("Picture", "Picture")
            intermediate_id = intermediate.split("=")[-1]
            item = self.add("Remove the replaced picture report")
            words = f"Check {original}"
            fields = self.fields(item, "remove", words=f"  {words}  ")
            notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
            _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                               source=list_records.PAGE_SOURCE, notice=notice)
            record = image_store.read_record(directory / intermediate_id)
            self.assertEqual(images.replace_older_copies(root, record), (original.split("=")[-1],))
            sweep()
            newest, = self.register_picture_links("Picture")
            # Record the next replacement after the sweep.
            answers = image_store.new_answers(record)
            answers["replaced_by"] = newest.split("=")[-1]
            image_store.write_answers(directory, answers)
            shutil.rmtree(directory / intermediate_id)
            saved = list_records.load(MORTY.id, item.id)
            receipt = the_list.remove_receipt(saved, fields["request"])
            assert isinstance(receipt, list_records.PageFeedback)
            self.assertEqual(receipt.form_words, f"Check {intermediate}")
            _ = list_page.submit(root, urlencode(fields))
            self.assertEqual(list_records.load(MORTY.id, item.id), saved)

        for layout in ("nested array", "object keys"):
            with self.subTest(retry="JSON words after picture cleanup", layout=layout):
                first, second = self.register_picture_links("First JSON picture", "Second JSON picture")
                words = (json.dumps(["Check", [first, [second]]]) if layout == "nested array"
                         else json.dumps([{first: "First region", second: "Second region"}]))
                item = self.add("Remove the JSON picture report")
                fields = self.fields(item, "remove", words=words)
                notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
                _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                   source=list_records.PAGE_SOURCE, notice=notice)
                for link in (first, second):
                    shutil.rmtree(directory / link.split("=")[-1])
                sweep()
                saved = list_records.load(MORTY.id, item.id)
                receipt = the_list.remove_receipt(saved, fields["request"])
                assert isinstance(receipt, list_records.PageFeedback)
                self.assertEqual(receipt.form_words, words.replace(first, "(picture deleted)").replace(
                    second, "(picture deleted)"))
                _ = list_page.submit(root, urlencode(fields))
                if layout == "object keys":
                    changed = words.replace("First region", "Different region")
                    with self.assertRaisesRegex(list_records.ListError, "this request already has a different action or words"):
                        _ = list_page.submit(root, urlencode({**fields, "words": changed}))
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)

        for chain in ("invalid chain", "live replacement with unreadable answers"):
            with self.subTest(retry=chain):
                original, replacement = self.register_picture_links(chain, chain)
                old_id, new_id = (link.split("=")[-1] for link in (original, replacement))
                item = self.add("Remove the picture report")
                words = f"Check {original}"
                fields = self.fields(item, "remove", words=words)
                notice = the_list.PageItemNotice(fields["request"], words, "remove", words)
                _ = the_list.close(MORTY.id, item.id, "Removed by nate on the List page.",
                                   source=list_records.PAGE_SOURCE, notice=notice)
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
                saved = list_records.load(MORTY.id, item.id)
                receipt = the_list.remove_receipt(saved, fields["request"])
                assert isinstance(receipt, list_records.PageFeedback)
                self.assertEqual(receipt.form_words, expected)
                _ = list_page.submit(root, urlencode(fields))
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)

        for mismatch in ('form words', 'later JSON token'):
            with self.subTest(retry='different text with unreadable picture answers', mismatch=mismatch):
                link, = self.register_picture_links('Picture to delete')
                identity = link.split('=')[-1]
                item = self.add('Remove the picture report')
                fields = self.fields(item, 'remove')
                words = json.dumps([f'Check {link}', 'Keep the first report.'])
                notice = the_list.PageItemNotice(fields['request'], words, 'remove', 'Keep the first report.')
                closing_words = 'Removed by nate on the List page.'
                _ = the_list.close(MORTY.id, item.id, closing_words, source=list_records.PAGE_SOURCE, notice=notice)
                picture_folder = directory / identity
                record = image_store.read_record(picture_folder)
                image_store.write_answers(directory, image_store.new_answers(record))
                shutil.rmtree(picture_folder)
                sweep()
                saved = list_records.load(MORTY.id, item.id)
                answers, = directory.glob(f'*{identity}.json')
                answers.unlink()
                answers.mkdir()
                changed = (replace(notice, form_words='Keep a different report.') if mismatch == 'form words'
                           else replace(notice, words=words.replace('first report', 'different report')))
                with self.assertRaisesRegex(list_records.ListError, 'this request already has a different action or words'):
                    _ = the_list.close(MORTY.id, item.id, closing_words, source=list_records.PAGE_SOURCE, notice=changed)
                self.assertEqual(list_records.load(MORTY.id, item.id), saved)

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
                    current = list_records.load(MORTY.id, item.id)
                    fields = urlencode(self.fields(current, "question", words=words))
                    list_page.deliver(list_page.submit(root, fields, status))
                    send.assert_not_called()
                self.assertEqual(list_records.load(MORTY.id, item.id).questions, current.questions)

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
            before = list_records.load(MORTY.id, item.id)
            with self.assertRaisesRegex(list_records.ListError, "this request already has a different action or words"):
                _ = list_page.submit(root, urlencode({**fields, "words": f"Check {old}"}), status)
            self.assertEqual(list_records.load(MORTY.id, item.id), before)


if __name__ == '__main__':
    _ = unittest.main()
