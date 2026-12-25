"""Test list page schedule."""
from __future__ import annotations
import base64
import html
import io
import json
import os
import re
import shutil
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo
from scripts.review_links.server_test_support import JoiningHTTPServer
from scripts.production import (
    list_destination, list_records, list_settings, change_routing, delivery_state, investigation, list_exchange, record_store,
    repeat_rule, session_pane, session_staff, staff, the_list, unrouted_alert, update_registration, workflow,
)
from scripts.review_links import (
    console_paths, form_nonce, list_question_delivery, question_answers, console, list_page, page_frame, staff_names,
    studio_page, change_page, question_record, studio_cache, review_actions, review_items,
    review_page, send_hold,
)
from scripts.agents.remote import local_machine
from scripts.herdr.place import HerdrPlace
from scripts.lib import conf, file_lock
from scripts.message import send_result
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links.test_page_question import FakeQuestionTransport, question_outcome
from scripts.production.update_registration import QuestionStaff
from scripts.review_links.setting_controls_test_support import assert_shared_switches
from scripts.review_links.test_staff_names import without_role_colors
from scripts.review_links.list_page_test_support import load_tests as load_tests
from scripts.review_links.list_page_test_support import (
    ListPageFixture, MORTY, OWNER, OTHER, DWIGHT, NOW, STATE_CHIPS, without_scripts, closes_idle_firefox,
    complete_studio_detail,
)
from scripts.statusline import counts_row, rebuild_row


class ListPageTests(ListPageFixture):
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
        _ = the_list.park(MORTY.id, item.id, list_records.time_value("2026-11-18T02:00:00+00:00"), source="nate")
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
                path = list_records.folder(MORTY.id) / f"{item.id}.md"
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
 const toggle=recordDetails(row).querySelector('[data-log-toggle]');
 toggle.click();
 toggle.focus({preventScroll:true});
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
 const freshToggle=recordDetails(row).querySelector('[data-log-toggle]');
 check(freshLog.querySelectorAll('[data-log-index]').length>entries,'The refresh adds the new log entry.');
 check(freshToggle.getAttribute('aria-expanded')==='true' &&
  !freshLog.closest('.list-log-fold').hidden,'The refresh keeps the log open.');
 check(document.activeElement===freshToggle,'The refresh keeps focus on the Log button.');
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

    def test_row_state_notes_and_eta_follow_the_item_model(self) -> None:
        working = self.add("Working with a time", number=1)
        _ = self.add("Waits for one item", list_records.ItemState.NEW, number=2)
        blocked = self.add("Waits for two items", marks=frozenset({list_records.ItemMark.BLOCKED}), number=3,
                           next_check=NOW - timedelta(hours=1))
        _ = the_list.update(MORTY.id, blocked.id, {"blocked_by": (
            list_records.ItemDependency(1, "Item 1 is delivered."),
            list_records.ItemDependency(2, "Item 2 is delivered."))}, source="morty")
        closed = self.add("Closed with a next step", number=4)
        _ = the_list.close(MORTY.id, closed.id, "The work is complete.", source="morty")
        needs_me = self.add("Waits for nate", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=5)
        _ = the_list.update(MORTY.id, needs_me.id, {"needs_me_sentence": "Name the tags <you> want"}, source="morty")
        for number, state, mark in ((6, list_records.ItemState.NEW, list_records.ItemMark.BLOCKED),
                                    (7, list_records.ItemState.QUEUED, list_records.ItemMark.PAUSED)):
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
            (list_records.EtaStatus.NOT_ASKED, False, "No ETA yet"),
            (list_records.EtaStatus.PENDING, False, "No ETA yet"),
            (list_records.EtaStatus.DELIVERED, False, "No ETA yet"),
            (NOW + timedelta(days=1), True, "—"),
        ):
            with self.subTest(eta=eta, paused=paused):
                marks = frozenset({list_records.ItemMark.PAUSED}) if paused else list_records.NO_ITEM_MARKS
                item = the_list.update(MORTY.id, working.id, {"eta": eta, "marks": marks}, source="morty")
                markup = self.render_card_fixture(self.root / "reviews", include_counts=False).decode()
                self.assertIn(f'<span class="list-eta-text">{expected}</span>', cell(row(markup, item.number), "ETA"))
                band = list_page.top_item_band(list_page.ListRecord(MORTY.id, item), NOW,
                                               staff_names.StaffNames(staff.snapshot()), definition=workflow.FIXED)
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

        def detail(item: list_records.ListItem) -> str:
            return str(list_page.saved_action_state(MORTY.id, item.id, include_detail=True).get("detail_html", ""))

        self.assertIn('<div class="list-panel list-panel-column"><div><section class="list-needs-me" data-needs-me>'
                      + '<p><strong>You:</strong> Name the tags &lt;you&gt; want</p></section>', detail(needs_me))
        self.assertNotIn('data-needs-me', detail(blocked))
        self.assertEqual(cell(row(closed_rows, 4), "Next step"), "—")
        self.assertEqual(cell(row(closed_rows, 4), "ETA").count(">—<"), 2)

    def test_studio_cache_query_preserves_first_values_and_sorts_keys(self) -> None:
        self.assertEqual(
            list_page.studio_cache_query("show=parked&key=b&key=a&key=b&show=open&delivery=one"),
            list_page.studio_cache_query("key=a&show=parked&key=b&delivery=two"),
        )
        self.assertNotEqual(list_page.studio_cache_query("show=open&show=parked"),
                            list_page.studio_cache_query("show=parked&show=open"))
        self.assertEqual(list_page.studio_cache_query("q=&q=old"), "q=&q=old")

    def test_text_search_skips_pasted_file_paths(self) -> None:
        request = ('Enhancement: "/Users/n/Library/Application Support/CleanShot/media/media_0H5d749vtV/Shot 23.59.png"'
                   " and ~/scratch/run749/log.txt - show the region in the tooltip; use /new_item for each\n"
                   "/Users/n/Library/Application Support/CleanShot/media/media_AcLB/CleanShot 2026-11-24 at 10.34.06@2x.png"
                   " the list page loads slowly\n"
                   "/Users/n/Desktop/Phone shots/IMG 8812.HEIC is the phone view")
        item = the_list.add(MORTY.id, "Region in the tooltip", owner=OWNER.id, number=7, source="nate",
                            changes={"state": list_records.ItemState.WORKING, "latest_status": request})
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
        item = self.add("Check the cable", number=1, marks=frozenset({list_records.ItemMark.PAUSED}),
                        item_type=list_records.ItemType.QUESTION)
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
    def test_new_answer_search_finds_each_row_that_shows_it(self) -> None:
        # List 6010: a reply pill or a reply with no saved mark kept the row out of the search.
        question = question_record.Question("Q1", NOW.isoformat(), "Does the check pass?", recipient=MORTY.id)
        answer = question_record.Answer("The check passed.", NOW.isoformat())
        waiting = question_record.Question("Q2", NOW.isoformat(), "Which cable?", recipient=MORTY.id)
        base = self.add("Check the cable")
        mark = frozenset({list_records.ItemMark.NEW_ANSWER})
        asked = replace(base, item_type=list_records.ItemType.QUESTION, state=list_records.ItemState.NEW)
        answered = (replace(question, answer=answer),)
        items = (("a reply pill and the saved mark", asked, mark, (*answered, waiting)),
                 ("a reply with no saved mark", base, list_records.NO_ITEM_MARKS, answered),
                 ("no reply", base, list_records.NO_ITEM_MARKS, (question,)))
        rows: list[list_page.ListRecord] = []
        for number, (_, item, marks, questions) in enumerate(items, 1):
            row = replace(item, number=number, marks=marks, questions=questions)
            if questions[0].answer is not None:
                reply = list_records.ItemChange(NOW, list_records.QuestionAnswered("Q1"), MORTY.name)
                row = replace(row, unread_since=NOW, log=(*row.log, reply))
            rows.append(list_page.ListRecord(MORTY.id, row))
        with patch.object(list_page, "records", return_value=rows):
            markup = self.render_card_fixture(self.root / "reviews", include_counts=False,
                                              query=urlencode({"q": "New answer"})).decode()
            shown: dict[str, tuple[bool, bool]] = {}
            for number, (name, *_) in enumerate(items, 1):
                body = markup.split(f'data-number="{number}"', 1)[1]
                shown[name] = ("data-new-answer" in body.split("</tr>", 1)[0], not body.split(">", 1)[0].endswith(" hidden"))
            self.assertEqual(shown, {"a reply pill and the saved mark": (True, True),
                                     "a reply with no saved mark": (True, True), "no reply": (False, False)})
            self.browser_row_expansion(r'''
const input=document.querySelector('#list-search');
const changed=new Promise(resolve=>input.addEventListener('filterchange',resolve,{once:true}));
input.value='New answer';input.dispatchEvent(new Event('input'));
await changed;
for(const row of rows) check(row.hidden===!row.querySelector('.list-row [data-new-answer]'),
 'The search shows row '+row.dataset.number+' only with New answer.');
check(rows.filter(row=>!row.hidden).length===2,'The search finds two rows.');
check(rows.some(row=>!row.hidden && row.dataset.replyPill),'One found row has a reply pill.');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_rank_sort_and_a_refused_start(self) -> None:
        for number, owner in ((1, OWNER), (2, OTHER), (3, OWNER), (4, OTHER)):
            _ = self.add(f"Check the page {number}", list_records.ItemState.QUEUED, number=number,
                         owner=owner.id, item_type=list_records.ItemType.BUG)
        _ = self.add("Review the result", list_records.ItemState.NEW, number=5)
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        self.browser_action_sequence(r'''
 const sortBy=label=>[...document.querySelectorAll('[data-sort]')].find(button=>
  button.firstChild.textContent.trim()===label).click();
 const order=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(item=>item.dataset.number);
 const text=selector=>{
  const node=row.querySelector('.list-row '+selector);
  return node?.getClientRects().length ? node.innerText.trim() : '';
 };
 const rank=()=>text('[data-label="Rank"]');
 const note=()=>text('[data-list-readiness]');
 const value=()=>JSON.parse(row.dataset.sortValues).at(-1);
 sortBy('Rank');
 check(order().join()==='2,1,4,3,5','Ascending ranks put builds before sdlc and the empty rank last.');
 sortBy('Rank');
 check(order().join()==='4,3,2,1,5','Descending ranks keep the owner order and the empty rank last.');
 const saved=JSON.stringify(value());
 check(rank()==='1' && note()==='Ready','The first item is ready at rank one.');
 submit('top');
 check(row.dataset.state==='Working' && !rank() && !note() && value()===null,
  'The press clears the rank, readiness and sort value.');
 finishPost({reason:'Start refused'});
 await flush();await finishRowMotion();
 check(row.dataset.state==='Queued' && rank()==='1' && note()==='Ready' && JSON.stringify(value())===saved,
  'A failed start restores the rank, readiness and sort value.');
 for(const marks of [['Paused'],['Blocked'],[]]){
  submit('read');
  finishPost({item_state:'Queued',item_marks:JSON.stringify(marks)});
  await flush();await finishRowMotion();
  check(row.dataset.marks===JSON.stringify(marks),"The row takes the saved marks.");
  check(rank()==='1' && note()===(marks.length ? '' : 'Ready'),'Readiness follows the marks '+marks+'.');
 }
 submit('read');
 check(row.dataset.state==='Queued' && rank()==='1' && note()==='Ready','Read has no start preview.');
 finishPost({item_state:'Working',item_marks:'[]',next_step_html:'Verify the notes',next_step_sort:'verify the notes'});
 await flush();await finishRowMotion();
 check(!rank() && !note() && value()===null,'The saved start clears the rank, readiness and sort value.');
 sortBy('State');
 check(order().at(-1)==='1' && row.dataset.state==='Working','State sorts Working after Queued.');
 sortBy('Next step');
 check(order().at(-1)==='1' && text('[data-label="Next step"]')==='Verify the notes','Next step sorts the new text.');
''', add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_state_sort_uses_paused_before_and_after_a_save(self) -> None:
        _ = self.add("Compare the colors", number=1)
        _ = self.add("Check the cable", number=2, marks=frozenset({list_records.ItemMark.PAUSED}))
        _ = self.add("Read the page", list_records.ItemState.NEW, number=3)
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
        _ = the_list.park(MORTY.id, delivery.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")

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
            "blocked_by": (list_records.ItemDependency(105, "The status page reaches main"),)}, source="morty")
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
                         [("all", "All"), ("new", "New"), ("working", "Working"), ("late", "Late"), ("needs-me", "Needs me"), ("question", "Question"),
                          ("answering", "Answering"), ("answered", "Answered"), ("blocked", "Blocked"), ("paused", "Paused"), ("delivered", "Delivered"),
                          ("closed", "Closed"), ("parked", "Parked"), ("scheduled", "Scheduled")])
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
        self.assertEqual(list_records.load(MORTY.id, items[0].id).evidence, items[0].evidence)
        self.assertEqual(body.count('<form method="post" data-feedback-form'), 5)
        self.assertEqual(body.count('value="read">Mark read</button>'), 5)
        self.assertEqual([entry.item.number for entry in list_page.records()],
                         [item.number for item in sorted(the_list.records(MORTY.id), key=the_list.order)])
        parked = self.add("Check the delivery", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = the_list.park(MORTY.id, parked.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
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
        working = list_records.ItemState.WORKING
        dated = the_list.add(MORTY.id, "Date ETA", owner=OWNER.id, source="nate", changes={"eta": midnight, "state": working})
        timed = the_list.add(MORTY.id, "Time ETA", owner=OWNER.id, source="nate", changes={"eta": timed_eta, "state": working})
        path = list_records.folder(MORTY.id) / f"{dated.id}.md"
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
        report = investigation.write_record(OWNER.id, 'Find the cause', 'Why did it stop?',
                                    waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(OWNER.id, report.id, 'The cause is known.')
        _ = investigation.mark_read(OWNER.id, report.id)
        key = f'investigation/{OWNER.id}/{report.id}'
        item = self.add('Follow up on the investigation')
        item = the_list.link(MORTY.id, item.id, (key,), source='morty')
        entry = list_page.ListRecord(MORTY.id, item)
        status = change_page.DeliveryStatus(root)
        snapshot = review_page.build_snapshot(root)
        with patch.object(form_nonce, 'take', return_value='a' * 32):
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

        turns = list_exchange.ConversationMembership

        def filed(identity: str, kind: review_items.ReviewType, membership: list_exchange.ConversationMembership, *,
                  unread: bool = False, state: review_items.ReviewState = review_items.ReviewState.OPEN,
                  later: bool = False, second_answer: bool = False) -> str:
            """Add a Review whose conversation is on a List item. The second answer is only on the Review."""
            key = change(identity, state, later=later)
            handoff = review_items.FiledReviewExchange(list_destination.ListDestination(MORTY.id, 1), True, frozenset(),
                                                       frozenset(), False, list_turn=review_items.ListTurn(membership, unread))
            reviews[-1] = replace(reviews[-1], type=kind, exchange_handoff=handoff,
                                  answer_time=NOW if second_answer else reviews[-1].answer_time)
            return key

        question = investigation.write_record(OWNER.id, "Find the cause", "Why did it stop?", waiting_why='The owner must complete the investigation.')
        _ = investigation.answer(OWNER.id, question.id, "The cause is known.")
        answer = review_items.investigation_items(staff.snapshot())[0]
        waiting, done = review_items.ReviewState.WAITING, review_items.ReviewState.DONE
        validating = review_items.ReviewState.VALIDATING
        response, decision = review_items.ReviewType.RESPONSE, review_items.ReviewType.CHANGE
        proposal, efficiency = review_items.ReviewType.PROPOSAL, review_items.ReviewType.EFFICIENCY
        reviews_done = "Reviews done — decide: close, keep or park"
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
            # A read answer ends the count. Each other open need stays (List 6448).
            ((filed("C13", response, turns.ANSWERED, unread=True),), "1 review for you"),
            ((filed("C14", response, turns.ANSWERED),), reviews_done),
            ((filed("C15", review_items.ReviewType.QUESTION, turns.ANSWERED),), reviews_done),
            ((filed("C16", review_items.ReviewType.INVESTIGATION, turns.ANSWERED),), reviews_done),
            ((filed("C17", review_items.ReviewType.BUG, turns.ANSWERED),), reviews_done),
            ((filed("C18", response, turns.ANSWERED), change("C19")), "1 change for you"),
            ((filed("C20", decision, turns.ANSWERED),), "1 change for you"),
            ((filed("C21", proposal, turns.ANSWERED),), "1 review for you"),
            ((filed("C22", decision, turns.ANSWERED, state=done),), reviews_done),
            ((filed("C23", response, turns.QUESTIONS),), "1 review for you"),
            ((filed("C24", response, turns.WAITING, state=waiting),), "1 review waiting on others"),
            # Mark read closes the turn. An open decision still needs nate.
            ((filed("C25", decision, turns.CLOSED),), "1 change for you"),
            ((filed("C26", proposal, turns.CLOSED),), "1 review for you"),
            ((filed("C27", efficiency, turns.CLOSED),), "1 review for you"),
            ((filed("C28", response, turns.CLOSED),), reviews_done),
            ((filed("C29", response, turns.ANSWERED, second_answer=True),), "1 review for you"),
            ((filed("C30", response, turns.CLOSED, second_answer=True),), "1 review for you"),
            ((filed("C31", response, turns.ANSWERED, state=waiting),), "1 review waiting on others"),
            ((filed("C32", decision, turns.ANSWERED, state=waiting),), "1 review waiting on others"),
            ((filed("C33", decision, turns.ANSWERED, state=validating),), "1 review waiting on others"),
            ((filed("C34", response, turns.ANSWERED, unread=True, later=True),), "1 review waiting on others"),
        )
        reviews.append(answer)
        by_key = {review.key: review for review in reviews}

        def card_url(key: str) -> str:
            query = urlencode({"body": key, "list-copy": review_page.list_review_copy(by_key[key])})
            return "/console/studio/card?" + query

        items: list[list_records.ListItem] = []
        for index, (identities, _) in enumerate(cases):
            item = self.add(f"Review group {index}")
            items.append(the_list.link(MORTY.id, item.id, identities, source="morty"))
        paths = [list_records.folder(MORTY.id) / f"{item.id}.md" for item in items]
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
                    href = html.escape(card_url(found[0]), quote=True)
                    self.assertIn(f'href="{href}" data-list-review-card="" aria-haspopup="dialog">{expected}</a>', state)
                detail = row.split('<div class="list-panel list-panel-column"><div>', 1)[1]
                self.assertLess(detail.index(expected), detail.index('<form method="post" data-feedback-form'))
                positions: list[int] = []
                for identity in identities:
                    matching = [review for review in reviews if review.key == identity]
                    if matching:
                        href = html.escape(card_url(identity), quote=True)
                        anchor = f'<a href="{href}" data-list-review-card="" aria-haspopup="dialog">'
                        card = f'{anchor}{html.escape(matching[0].id)}</a>'
                    else:
                        card = html.escape(identity)
                        self.assertNotIn(f'>{card}</a>', detail)
                    self.assertIn(card, detail)
                    positions.append(detail.index(card))
                self.assertEqual(positions, sorted(positions))
        for identity, expected in (("C25", "Reviews done"), ("C26", "Reviews done"), ("C27", "Reviews done"),
                                   ("C28", "Reviews done"), ("C30", "1 review for you"), ("C1", "1 change for you")):
            with self.subTest(closed_item=identity):
                summary = list_page.review_keys_summary(("sdlc/" + identity,), by_key, NOW, closed=True)
                self.assertIn(f">{expected}</a>", summary)
        with patch.object(review_page, "read_requested_list_reviews", return_value=[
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
        parked = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source="nate")
        with (patch.object(review_page, "read_requested_list_reviews", return_value=[ready]) as read,
              patch.object(the_list, "_save", side_effect=OSError("The store is read-only.")) as save):
            before = self.render_card_fixture(root, include_counts=False).decode()
            self.assertIn("Parked until delivered", before)
            self.assertFalse(root.exists())
            self.assertEqual(list_page.waiting_updates(console.NewsRequest(root)), frozenset())
            read.assert_called_once()
            save.assert_not_called()
        self.assertEqual(list_records.load(MORTY.id, item.id), parked)

    def test_unlinked_rows_do_not_read_the_review_stores(self) -> None:
        _ = self.add("Work without reviews")
        with patch.object(review_page, "read_requested_list_reviews",
                          side_effect=AssertionError("No review read is needed")) as read:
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
                with (patch.object(review_page, "read_requested_list_reviews",
                                   return_value=[ready, done, proposal, efficiency]) as read,
                      patch.object(list_page, "counts_strip", return_value="")):
                    body = self.render_card_fixture(self.root / "reviews").decode()
                read.assert_called_once()
                row = body.split(f'data-key="{MORTY.id}/{item.id}"', 1)[1].split('</tbody>', 1)[0]
                self.assertIn(expected, row)
                query = urlencode({"body": review.key, "list-copy": review_page.list_review_copy(review)})
                card = "/console/studio/card?" + query
                if review.type in review_page.TYPES:
                    self.assertIn(f'<a href="{html.escape(card, quote=True)}" data-list-review-card="" '
                                  + f'aria-haspopup="dialog">{review.id}</a>', row)
                else:
                    self.assertNotIn(card, row)
                    self.assertIn('<p>' + review.id + '</p>', row)

    def test_unknown_owners_and_unassigned_owners_keep_their_labels(self) -> None:
        missing = staff.StaffId("owner-without-row")
        for owner in (missing, list_records.UnassignedOwner.NATE, list_records.UnassignedOwner.NOT_RECORDED):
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
                                       parking_label="", schedule=list_records.NoSchedule.UNSET, today=NOW,
                                       routing=the_list.ListQuestionRouting(members), unread_answers=frozenset(),
                                       definition=workflow.FIXED)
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
        states, kinds = list_records.ItemState, list_records.ItemType
        bug_actions = ("Works", "Not fixed", "Mark read", "Make top priority", "Park ▾")
        other_actions = ("Close item", "Mark read", "Make top priority", "Park ▾")
        cases = (
            (self.add("Delivered bug", states.DELIVERED, item_type=kinds.BUG), bug_actions, "Works", "Tell morty", ()),
            (self.add("Working bug", states.WORKING, item_type=kinds.BUG), bug_actions, "Mark read", "Tell morty", ()),
            (self.add("Bug: The old menu hides choices", item_type=list_records.NoItemType.ABSENT),
             bug_actions, "Mark read", "Tell morty", ()),
            (self.add("Delivered enhancement", states.DELIVERED, item_type=kinds.ENHANCEMENT),
             other_actions, "Mark read", "Tell morty", ()),
            (self.file_repaired_report("Enhancement with a report", kind=list_records.ReportKind.ENHANCEMENT),
             other_actions, "Works", "Tell dwight", ("Works", "Not fixed")),
        )
        members = staff.snapshot()
        forms = [
            list_page.feedback_form(
                list_page.ListRecord(MORTY.id, item), "fixture-secret", members=members, parking_label="",
                schedule=list_records.NoSchedule.UNSET, today=NOW, routing=the_list.ListQuestionRouting(members),
                unread_answers=frozenset(), mark=list_page.TopPriorityMark.MAKE_TOP, definition=workflow.FIXED)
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
        state = list_records.ItemState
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
        self.assertEqual(list_records.load(MORTY.id, item.id).evidence, text("Evidence"))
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
                progress = list_page.ListProgress("", NOW, f"Check the result.\n\nRun this command:\n\n{source}", "")
                markup = progress.next_step_html()
                self.assertTrue(markup.startswith('<p>Check the result.</p><p>Run this command:</p>'))
                self.assertIn('<pre><code>' + html.escape(command) + '</code></pre>', markup)
                self.assertIn(page_frame.COPY_BUTTON, markup)
        for before, inline, after, below in (
            ("Start Hana on the Mac with mac_run.sh and close it.\n\nRun this command:",
             "grep -Fc 'Image publication failed' /tmp/mac_run_hana.log",
             " It prints 0 after the repair.", "It prints 0 after the repair."),
            ("Run this command:", "pwd", ".", ""),
            ("On the Mac, run this command:", "pwd", "", ""),
            ("(On the Mac, run this command:", "pwd", ".)", ")"),
            ("Check `x`. Run this command:", command, ". Read `x`.", "Read `x`."),
            ("Run this command:", "pwd", ", then open https://example.org/.", ", then open https://example.org/."),
        ):
            source = f"{before} `{inline}`{after}"
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "")
                block = '<div class="list-command">' + page_frame.copy_code_block(inline) + '</div>'
                expected = list_page.item_text_html(before, paragraphs=True) + block
                if below:
                    expected += list_page.item_text_html(below, paragraphs=True)
                self.assertEqual(progress.next_step_html(), expected)
        self.assertEqual(list_page.ListProgress("", NOW, "Run this command:`pwd`", "").next_step_html(),
                         list_page.ListProgress("", NOW, "Run this command: `pwd`", "").next_step_html())
        for source in ("Run this command: `pwd`. Then run this command: `ls`.",
                       "Run this command: `pwd`\n\nRun this command:",
                       "~~~text\nRun this command: `pwd`\n~~~", "```text\nRun this command: `pwd`",
                       "Run this command: `pwd`\n\n```text\nRun this command: `ls`\n```",
                       "If you see `Please run this command:` press `Cancel`.",
                       "If you see `Please run this command:`, press `Cancel`.",
                       "Run this command: ``", "Run this command: `  `",
                       "Run this command: `pwd\nls`", "Rerun this command: `pwd`",
                       "Check the result.\n\nOpen https://example.org/preview.", "Run this command:",
                       "Run this command:\n\n ", "Run this command:\n\nprintf x\n\nRead the result.",
                       "Run this command:\n\nprintf x\n\nRun this command:\n\nprintf y"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "")
                self.assertEqual(progress.next_step_html(),
                                 list_page.item_text_html(source, paragraphs=True))

    def test_next_step_finds_command_labels_and_paragraphs_outside_fences(self) -> None:
        example = "```text\nExample\n\nRun this command:\n\nprintf x\n```"
        command = "printf x\n\nprintf y"
        label = "Run this command:\n\n"
        for source in (example, example.removesuffix("\n```"),
                       label + "```sh\nprintf x\n```\n```sh\nprintf y\n```",
                       label + "```sh\n```\n\n```sh\nprintf x\n```"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "")
                self.assertEqual(progress.next_step_html(),
                                 list_page.item_text_html(source, paragraphs=True))
        for source in (f"{label}```sh\n{command}\n```", f"{example}\n\n{label}~~~sh\n{command}\n~~~"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "")
                block = '<div class="list-command">' + page_frame.copy_code_block(command) + '</div>'
                self.assertTrue(progress.next_step_html().endswith(block))

    def test_next_step_normalizes_carriage_returns_in_a_command(self) -> None:
        label = "Run this command:"
        for source in (label + "\r\n\r\nprintf x\rprintf y", label + "\r\r```sh\r\nprintf x\rprintf y\n```"):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "")
                block = '<div class="list-command">' + page_frame.copy_code_block("printf x\nprintf y") + '</div>'
                self.assertEqual(progress.next_step_html(), f'<p>{label}</p>' + block)

    def test_next_step_keeps_original_prose_line_endings(self) -> None:
        prose = "Check the result.\rRead the log."
        expected = "<p>Check the result.</p><p>Read the log.</p>"
        for source, markup in ((prose, expected),
                               (prose + "\rRun this command:", expected + "<p>Run this command:</p>")):
            with self.subTest(source=source):
                progress = list_page.ListProgress("", NOW, source, "")
                self.assertEqual(progress.next_step_html(), markup)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_studio_copies_the_next_step_command_once_after_refresh(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the command", number=1)
        command = "printf '%s\\n' '<tag> & \"value\"' '" + "x" * 180 + "'"
        updated = command.replace("<tag>", "<new tag>")

        def page(words: str) -> str:
            step = "Read https://example.test/" + "x" * 180 + ".\n\nRun this command:\n\n" + words
            _ = the_list.update(MORTY.id, item.id, {"next_step": step}, source="morty")
            return self.render_card_fixture(root, include_counts=False).decode()

        initial, fresh = page(command), page(updated)
        steps = r'''
 const copied=[];
 Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async text=>{copied.push(text);}}});
 const summary=()=>row.querySelector('[data-label="Next step"]');
 const detail=()=>recordDetails(row).querySelector('.list-field-next_step');
 const copy=field=>field.querySelector('[data-copy-code]');
 check(!detail(),'The open panel has no second command.');
 const oldCopy=copy(summary());
 const code=summary().querySelector('pre code');
 const link=summary().querySelector('a.item-url');
 check(link.getClientRects().length>1 && summary().scrollWidth<=summary().clientWidth,
  'The long link wraps inside the cell.');
 link.addEventListener('click',event=>event.preventDefault(),{once:true});
 link.click();
 check(recordIsOpen(row),'A link click keeps the open row open.');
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
 oldCopy.focus();
 refreshMarkup=FRESH_PAGE;
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await flush();
 const newCopy=copy(summary());
 check(!detail(),'The refreshed panel has no second command.');
 check(pageReads===1 && recordIsOpen(row) && newCopy!==oldCopy,'The refresh replaces the open command block.');
 check(document.activeElement===newCopy,
  'The replacement copy button has focus in the same field.');
 newCopy.click();await flush();
 check(copied.length===3 && copied[2]===UPDATED_COMMAND,'A click after the refresh copies the new command once.');
'''
        steps = (steps.replace("ORIGINAL_COMMAND", json.dumps(command)).replace("UPDATED_COMMAND", json.dumps(updated))
                 .replace("FRESH_PAGE", json.dumps(fresh).replace("</", "<\\/")))
        for width in (1440, 390):
            with self.subTest(width=width):
                probe = steps.replace("VIEWPORT_WIDTH", str(width))
                self.browser_action_sequence(probe, markup=initial,
                                             add_item=False, reduced_motion=True, window_size=(width, 900))

    def test_bad_records_leave_valid_rows_and_nav_news(self) -> None:
        good = self.add("Valid item")
        bad = self.add("Invalid item")
        path = list_records.folder(MORTY.id) / f"{bad.id}.md"
        valid_record = path.read_text()
        _ = path.write_text(valid_record.replace('state: "Working"', 'state: "bad"'))
        errors = io.StringIO()
        with redirect_stderr(errors):
            the_list.publish_list_replacements((path,))
            body = self.render_card_fixture(self.root / "reviews").decode()
            news = list_page.waiting_updates(console.NewsRequest(self.root))
        self.assertIn('<strong>Valid item</strong>', body)
        self.assertNotIn('<strong>Invalid item</strong>', body)
        self.assertEqual(news, frozenset({f"{MORTY.id}/{good.id}/{NOW.isoformat()}"}))
        self.assertEqual(len(errors.getvalue().splitlines()), 2)

        with self.subTest(finding="F002", action="acknowledge a delivery during a partial read"):
            root = self.root / "reviews"
            seen = self.add("Seen delivery", list_records.ItemState.DELIVERED)
            unseen = self.add("Unseen delivery", list_records.ItemState.DELIVERED)
            seen_key, unseen_key = (f"{MORTY.id}/{entry.id}/{NOW.isoformat()}" for entry in (seen, unseen))
            list_page.mark_delivered_seen(root, frozenset({seen_key}))
            self.assertTrue(console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, frozenset({unseen_key})))
            seen_path = list_records.folder(MORTY.id) / f"{seen.id}.md"
            original = seen_path.read_text()
            _ = seen_path.write_text(original.replace('state: "Delivered"', 'state: "bad"', 1))
            try:
                with redirect_stderr(io.StringIO()):
                    list_page.mark_delivered_seen(root, frozenset({unseen_key}))
            finally:
                _ = seen_path.write_text(original)
            self.assertFalse(console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, frozenset({unseen_key})))

        with self.subTest(finding="F006", action="refuse a save when a shown delivery cannot be read"):
            root = self.root / "reviews"
            _ = path.write_text(valid_record)
            delivery = self.add("Delivery with a read error", list_records.ItemState.DELIVERED)
            shown = frozenset({f"{MORTY.id}/{delivery.id}/{NOW.isoformat()}"})
            delivery_path = list_records.folder(MORTY.id) / f"{delivery.id}.md"
            read_text = record_store.NumberedRecords.text

            def read_record(store: record_store.NumberedRecords, identity: str, *,
                            sources: list[Path] | None = None, path: Path | None = None) -> str:
                if path == delivery_path:
                    raise PermissionError(f"Cannot read {delivery_path}.")
                return read_text(store, identity, sources=sources, path=path)

            with (patch.object(record_store.NumberedRecords, "text", read_record), redirect_stderr(io.StringIO()),
                  self.assertRaisesRegex(OSError, "Some displayed deliveries could not be read.")):
                list_page.mark_delivered_seen(root, shown)
            self.assertEqual(console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, shown), shown)
            list_page.mark_delivered_seen(root, shown)
            self.assertFalse(console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, shown))

    def test_mark_delivered_seen_prunes_keys_that_leave_delivered(self) -> None:
        root = self.root / "reviews"
        returning = self.add("Delivery that returns", list_records.ItemState.DELIVERED)
        kept = self.add("Delivery that stays", list_records.ItemState.DELIVERED)
        added = self.add("Delivery seen at the next save", list_records.ItemState.DELIVERED)
        returning_key, kept_key, added_key = (list_page.ListRecord(MORTY.id, item).delivery_key
                                              for item in (returning, kept, added))
        seen = change_page.console_folder(root) / console.SEEN_NAME
        scope = list_page.DELIVERED_NEWS_SCOPE
        list_page.mark_delivered_seen(root, frozenset({returning_key, kept_key}))
        self.assertEqual(json.loads(seen.read_text()), {scope: sorted([returning_key, kept_key])})

        _ = the_list.update(MORTY.id, returning.id, {"state": list_records.ItemState.WORKING}, source="morty")
        list_page.mark_delivered_seen(root, frozenset({returning_key, added_key}))
        self.assertEqual(json.loads(seen.read_text()), {scope: sorted([kept_key, added_key])})

        redelivered = the_list.update(MORTY.id, returning.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
        self.assertEqual(list_page.ListRecord(MORTY.id, redelivered).delivery_key, returning_key)
        self.assertEqual(list_page.delivered_seen(root), frozenset({kept_key, added_key}))

    def test_delivered_seen_first_read_saves_the_current_deliveries(self) -> None:
        root = self.root / "reviews"
        earlier = self.add("Delivery before the first read", list_records.ItemState.DELIVERED)
        earlier_key = list_page.ListRecord(MORTY.id, earlier).delivery_key
        seen = change_page.console_folder(root) / console.SEEN_NAME
        scope = list_page.DELIVERED_NEWS_SCOPE
        self.assertEqual(list_page.delivered_seen(root), frozenset({earlier_key}))
        self.assertEqual(json.loads(seen.read_text()), {scope: [earlier_key]})
        later = self.add("Delivery after the first read", list_records.ItemState.DELIVERED)
        later_key = list_page.ListRecord(MORTY.id, later).delivery_key
        self.assertEqual(list_page.delivered_seen(root), frozenset({earlier_key}))
        self.assertEqual(console.item_news(root, scope, frozenset({earlier_key, later_key})), frozenset({later_key}))
        with self.subTest(case="an invalid record shows each delivery as new"):
            _ = seen.write_text("{")
            self.assertEqual(list_page.delivered_seen(root), frozenset())
            self.assertEqual(seen.read_text(), "{")

    def test_delivered_seen_skips_unrelated_files_on_the_first_scan(self) -> None:
        delivery = self.add("Current delivery", the_list.ItemState.DELIVERED)
        _ = (the_list.folder(MORTY.id) / "Lnotes.md").write_text("Notes")
        key = list_page.ListRecord(MORTY.id, delivery).delivery_key
        self.assertEqual(list_page.delivered_seen(self.root / "reviews"), frozenset({key}))

    def test_delivered_seen_defers_the_baseline_until_all_deliveries_are_readable(self) -> None:
        root = self.root / "reviews"
        first = self.add("Readable delivery", list_records.ItemState.DELIVERED)
        damaged = self.add("Unreadable delivery", list_records.ItemState.DELIVERED)
        path = list_records.folder(MORTY.id) / f"{damaged.id}.md"
        original = path.read_bytes()
        _ = path.write_bytes(b"missing frontmatter")
        scope = list_page.DELIVERED_NEWS_SCOPE
        seen = change_page.console_folder(root) / console.SEEN_NAME
        previous = json.dumps({"other": ["kept"]})
        _ = seen.write_text(previous)

        try:
            with self.assertRaisesRegex(OSError, damaged.id):
                _ = list_page.delivered_seen(root)
        finally:
            self.assertEqual(seen.read_text(), previous)

        _ = path.write_bytes(original)
        keys = frozenset(list_page.ListRecord(MORTY.id, item).delivery_key for item in (first, damaged))
        self.assertEqual(list_page.delivered_seen(root), keys)
        self.assertEqual(json.loads(seen.read_text()), {"other": ["kept"], scope: sorted(keys)})

    def test_studio_render_reads_no_seen_record(self) -> None:
        root = self.root / "reviews"
        delivery = self.add("Delivery beside the cached page", list_records.ItemState.DELIVERED)
        list_page.mark_delivered_seen(root, frozenset({list_page.ListRecord(MORTY.id, delivery).delivery_key}))
        with studio_cache.recorded_reads() as stamps:
            _ = self.render_card_fixture(root)
        self.assertEqual([path for path in stamps if path.name == console.SEEN_NAME], [])

    def test_a_decoded_list_row_opens_no_file_and_stays_a_studio_source(self) -> None:
        item = self.add("Read this row once")
        _ = the_list.refresh_list_projections()
        first = the_list.list_folder_projections(MORTY.id)
        entry = list_records.list_folder_identity(MORTY.id).with_name(".list-projection") / f"{item.id}.json.z"
        with (studio_cache.recorded_reads() as stamps,
              patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened):
            second = the_list.list_folder_projections(MORTY.id)
        self.assertEqual(second.rows, first.rows)
        self.assertEqual([row.summary.number for row in second.rows], [item.number])
        self.assertIn(entry, stamps)
        self.assertNotIn(entry, [cast(Path, call.args[0]) for call in opened.call_args_list])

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

    def test_browser_delivered_mark_tracks_saves_and_live_deliveries(self) -> None:
        if not shutil.which("google-chrome"):
            self.skipTest("Chrome is required for the Delivered pill checks")
        item = self.add("First item to deliver")
        later = self.add("Another item to deliver")
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            button = "document.getElementById('filter-show-delivered')"
            mark = f"{button}?.querySelector('.new-mark')"
            self.assertIs(self.studio_evaluate(f"Boolean({mark})"), False)

            def deliver_on_open_page(entry: list_records.ListItem, minute: int) -> None:
                with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=minute)):
                    _ = the_list.update(MORTY.id, entry.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
                _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")

            cases = (
                ("new delivery", lambda: deliver_on_open_page(item, 2), True, "1"),
                ("click", lambda: self.studio_click(button), False, "1"),
                ("reload", lambda: self.open_studio_review_fixture(origin), False, "1"),
                ("later delivery", lambda: deliver_on_open_page(later, 3), True, "2"),
            )
            for action, change, marked, count in cases:
                with self.subTest(action=action):
                    change()
                    self.studio_wait(f"{'!!' if marked else '!'}{mark} && {button}.dataset.filterCount==='{count}'")
                    if action == "click":
                        self.assertEqual(self.studio_evaluate(f"{button}.getAttribute('aria-pressed')"), "true")

            def click_during_save(entry: list_records.ListItem) -> None:
                _ = self.studio_evaluate(r"""(()=>{
 const fetchPage=window.fetch.bind(window);
 window.fetch=async (path,options)=>{
  if(options?.method!=='POST' || !String(path).includes('delivered-seen=1')) return fetchPage(path,options);
  window.fetch=fetchPage;
  const response=await fetchPage(path,options);
  await new Promise(resolve=>{window.releaseDeliveredReceipt=resolve;});
  return response;
 };
})()""")
                self.studio_click(button)
                self.studio_wait("typeof window.releaseDeliveredReceipt==='function'")
                try:
                    deliver_on_open_page(entry, 4)
                    self.studio_wait(f"!!{mark} && {button}.dataset.filterCount==='3'")
                    self.studio_click(button)
                finally:
                    _ = self.studio_evaluate("window.releaseDeliveredReceipt()")
                self.studio_wait(f"!{mark}")
                self.open_studio_review_fixture(origin)
                self.studio_wait(f"!{mark} && {button}.dataset.filterCount==='3'")

            def click_the_icon(entry: list_records.ListItem) -> None:
                _ = self.studio_evaluate("document.getElementById('filter-show-all').click()")
                deliver_on_open_page(entry, 5)
                self.studio_wait(f"!!{mark} && {button}.getAttribute('aria-pressed')==='false'")
                self.studio_click(mark + ".querySelector('svg')")
                self.studio_wait(f"!{mark} && {button}.getAttribute('aria-pressed')==='true'")

            def retry_refused_save(entry: list_records.ListItem, *, omit_record: bool = False) -> None:
                deliver_on_open_page(entry, 6)
                notice = "document.getElementById('delivered-seen-failure')"
                self.studio_wait(f"!!{mark}")
                seen = change_page.console_folder(self.root / "reviews") / console.SEEN_NAME
                original = seen.read_bytes()
                seen.unlink()
                seen.mkdir()
                # A short wait makes the browser repeat the save.
                waits = patch.object(send_hold, "result_wait", return_value=0.1)
                _ = waits.start()
                try:
                    self.studio_click(button)
                    self.studio_wait("[...window.saveOutbox.active.values()].some(entry=>"
                                     + f"entry.path.includes('delivered-seen=1')) && {mark}?.hidden"
                                     + f" && {notice}.hidden && !{notice}.textContent")
                    if omit_record:
                        path = list_records.folder(MORTY.id) / f"{entry.id}.md"
                        record = path.read_bytes()
                        row = f'document.querySelector(\'[data-list-item][data-number="{entry.number}"]\')'
                        path.unlink()
                        try:
                            _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                            self.studio_wait(f"!{row} && !{mark} && {notice}.hidden")
                        finally:
                            _ = path.write_bytes(record)
                        _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                        self.studio_wait(f"!!{row} && {notice}.hidden && !{notice}.textContent")
                finally:
                    seen.rmdir()
                    _ = seen.write_bytes(original)
                    waits.stop()
                _ = self.studio_evaluate("window.dispatchEvent(new Event('online'))")
                # The next case blocks the record again. This save must end first.
                self.studio_wait("![...window.saveOutbox.active.values()].some(entry=>entry.path.includes('delivered-seen=1'))"
                                 + f" && !{mark} && {notice}.hidden && !{notice}.textContent")

            def refresh_after_late_save(entry: list_records.ListItem) -> None:
                deliver_on_open_page(entry, 7)
                notice = "document.getElementById('delivered-seen-failure')"
                self.studio_wait(f"!!{mark}")
                _ = self.studio_evaluate(r"""(()=>{
 const fetchPage=window.fetch.bind(window);
 window.fetch=async (path,options)=>{
  if(options?.method!=='POST' || !String(path).includes('delivered-seen=1')) return fetchPage(path,options);
  window.completeDeliveredSave=async()=>{
   window.fetch=fetchPage;
   return (await fetchPage(path,{...options,signal:undefined})).ok;
  };
  throw new DOMException('The save timed out.','TimeoutError');
 };
})()""")
                self.studio_click(button)
                self.studio_wait(f"!!window.completeDeliveredSave && {mark}?.hidden && {notice}.hidden && !{notice}.textContent")
                self.assertIs(self.studio_evaluate("window.completeDeliveredSave()"), True)
                _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                self.studio_wait(f"!{mark} && {notice}.hidden && !{notice}.textContent")

            def recover_stored_save(entry: list_records.ListItem) -> None:
                deliver_on_open_page(entry, 8)
                notice = "document.getElementById('delivered-seen-failure')"
                self.studio_wait(f"!!{mark}")
                _ = self.studio_evaluate(r"""(()=>{
 const fetchPage=window.fetch.bind(window);
 window.deliveryPosts=0;
 window.fetch=async (path,options)=>{
  if(options?.method==='POST' && String(path).includes('delivered-seen=1')) deliveryPosts++;
  const response=await fetchPage(path,options);
  if(response.headers.get('X-Send-Hold')==='pending') window.deliveryPending=response.url;
  if(response.url===window.deliveryPending && response.status===200) window.deliverySaved=true;
  return response;
 };
})()""")
                seen = change_page.console_folder(self.root / "reviews") / console.SEEN_NAME
                original = seen.read_bytes()
                seen.unlink()
                seen.mkdir()
                try:
                    with patch.object(send_hold, "result_wait", return_value=0.1):
                        self.studio_click(button)
                        self.studio_wait("window.deliveryPending")
                        self.assertTrue(self.studio_evaluate(f"(!{mark} || {mark}.hidden) && {notice}.hidden"))
                finally:
                    seen.rmdir()
                    _ = seen.write_bytes(original)
                self.studio_wait(f"window.deliverySaved && !{mark} && {notice}.hidden && !{notice}.textContent")
                self.assertEqual(self.studio_evaluate("window.deliveryPosts"), 1)
                self.assertIn(list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, entry.id)).delivery_key,
                              list_page.delivered_seen(self.root / "reviews"))

            repairs: tuple[tuple[str, Callable[[list_records.ListItem], None]], ...] = (
                ("click during a save", click_during_save),
                ("click the New icon", click_the_icon),
                ("retry a refused save", retry_refused_save),
                ("refresh after a timed-out save succeeds", refresh_after_late_save),
                ("retry after a refresh omits the delivery", lambda entry: retry_refused_save(entry, omit_record=True)),
                ("recover a stored save after a disk failure", recover_stored_save),
            )
            for action, check in repairs:
                with self.subTest(action=action):
                    check(self.add(action))

    def save_no_seen_deliveries(self) -> None:
        """Save a Delivered seen record with no keys, so the deliveries that exist at the first read show as new."""
        seen = change_page.console_folder(self.root / "reviews") / console.SEEN_NAME
        _ = seen.write_text(json.dumps({list_page.DELIVERED_NEWS_SCOPE: []}))

    def test_browser_delivered_mark_starts_after_the_first_read(self) -> None:
        if not shutil.which("google-chrome"):
            self.skipTest("Chrome is required for the Delivered pill checks")
        first = self.add("Delivered before the first Studio read", list_records.ItemState.DELIVERED)
        later = self.add("Delivered after the first Studio read")
        first_key = list_page.ListRecord(MORTY.id, first).delivery_key
        button = "document.getElementById('filter-show-delivered')"
        mark = f"{button}.querySelector('.new-mark')"
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_wait(f"{button}.dataset.filterCount==='1'")
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                later = the_list.update(MORTY.id, later.id, {"state": list_records.ItemState.DELIVERED}, source="morty")
            _ = self.studio_evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            self.studio_wait(f"!!{mark} && {button}.dataset.filterCount==='2'")
            posted = self.studio_evaluate("""(()=>{
 const fetchPage=window.fetch.bind(window);
 let keys;
 window.fetch=(path,options)=>{
  if(options?.method==='POST' && String(path).includes('delivered-seen=1')) keys=JSON.parse(options.body).keys;
  return fetchPage(path,options);
 };
 document.getElementById('filter-show-delivered').click();
 return keys;
})()""")
            later_key = list_page.ListRecord(MORTY.id, later).delivery_key
            self.assertEqual(posted, [later_key])
            self.studio_wait(f"!{mark}")
        seen = change_page.console_folder(self.root / "reviews") / console.SEEN_NAME
        self.assertEqual(json.loads(seen.read_text()), {list_page.DELIVERED_NEWS_SCOPE: sorted([first_key, later_key])})

    def test_browser_delivered_mark_follows_the_active_filters(self) -> None:
        if not shutil.which("google-chrome"):
            self.skipTest("Chrome is required for the Delivered pill checks")
        bob_id = staff.StaffId("952ff96e-88c7-4662-bad4-b46b1ffce3c2")
        bob = replace(MORTY, id=bob_id, name="bob", current_session=bob_id, duties=())
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 1, "rows": [
            row.to_json() for row in (MORTY, DWIGHT, OWNER, OTHER, bob)]}))
        question = self.add("Bob's delivered question with an unread reply", list_records.ItemState.DELIVERED,
                            item_type=list_records.ItemType.QUESTION)
        ask = self.add("Bob's delivery with an open ask", list_records.ItemState.DELIVERED)
        delivery = self.add("Dwight's delivered task", list_records.ItemState.DELIVERED)
        for entry, producer in ((question, bob), (ask, bob), (delivery, DWIGHT)):
            _ = the_list.update(MORTY.id, entry.id, {"producer": producer.id}, source="morty")
        _ = the_list.add_ask(MORTY.id, ask.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Check the result.",
                             why="The result needs Nate's approval.", config=False, requester=MORTY.id, source="morty")
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        _ = list_page.submit(root, urlencode(self.fields(question, "question", words="Does the result fit?")), status)
        with patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
            self.assertEqual(the_list.main(["answer", question.id, "--question", "Q1", "--text", "It fits."]), 0)
        delivered = frozenset(f"{MORTY.id}/{item.id}/{NOW.isoformat()}" for item in (question, ask, delivery))
        dwight_key = f"{MORTY.id}/{delivery.id}/{NOW.isoformat()}"
        self.save_no_seen_deliveries()
        button = "document.getElementById('filter-show-delivered')"
        mark = f"{button}.querySelector('.new-mark')"
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?" + urlencode({"producer": bob.id}))
            self.assertEqual(self.studio_evaluate(f"[{button}.dataset.filterCount, Boolean({mark})]"), ["0", False])
            self.studio_click(button)
            self.studio_wait(f"{button}.getAttribute('aria-pressed')==='true'")
            self.assertEqual(console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, delivered), delivered)
            _ = self.studio_evaluate("window.listFilterProbe=true")
            tab = f'[data-filter-row="producer"] [data-filter-value="staff:{DWIGHT.id}"]'
            self.studio_click(f"document.querySelector({json.dumps(tab)})")
            self.studio_wait(f"!!{mark} && {button}.dataset.filterCount==='1'")
            self.assertIs(self.studio_evaluate("window.listFilterProbe"), True)
            self.studio_click(button)
            self.studio_wait(f"!{mark} && {button}.getAttribute('aria-pressed')==='true'")
            numbers = "[...document.querySelectorAll('[data-list-item]:not([hidden])')].map(row=>row.dataset.number)"
            self.assertEqual(self.studio_evaluate(numbers), [str(delivery.number)])
            self.assertEqual(console.item_news(root, list_page.DELIVERED_NEWS_SCOPE, delivered), delivered - {dwight_key})

    def test_browser_delivered_click_applies_the_pending_search(self) -> None:
        if not shutil.which("google-chrome"):
            self.skipTest("Chrome is required for the Delivered pill checks")
        harbor = self.add("Harbor delivery", list_records.ItemState.DELIVERED)
        orchard = self.add("Orchard delivery", list_records.ItemState.DELIVERED)
        harbor_key, orchard_key = (f"{MORTY.id}/{item.id}/{NOW.isoformat()}" for item in (harbor, orchard))
        self.save_no_seen_deliveries()
        button = "document.getElementById('filter-show-delivered')"
        mark = f"{button}.querySelector('.new-mark')"
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=delivered")
            self.studio_wait(f"!!{mark} && {button}.dataset.filterCount==='2'")
            self.assertEqual(self.studio_evaluate(f"{button}.getAttribute('aria-pressed')"), "true")
            posted = self.studio_evaluate("""(()=>{
 const fetchPage=window.fetch.bind(window);
 let keys;
 window.fetch=(path,options)=>{
  if(options?.method==='POST' && String(path).includes('delivered-seen=1')) keys=JSON.parse(options.body).keys;
  return fetchPage(path,options);
 };
 const search=document.getElementById('list-search');
 search.value='Harbor';
 search.dispatchEvent(new Event('input'));
 document.getElementById('filter-show-delivered').click();
 return keys;
})()""")
            self.assertEqual(posted, [harbor_key])
            self.studio_wait(f"!{mark} && {button}.dataset.filterCount==='1'")
            self.open_studio_review_fixture(origin, "?show=delivered&q=Orchard")
            self.studio_wait(f"!!{mark} && {button}.dataset.filterCount==='1'")
        keys = frozenset({harbor_key, orchard_key})
        self.assertEqual(console.item_news(self.root / "reviews", list_page.DELIVERED_NEWS_SCOPE, keys),
                         frozenset({orchard_key}))

    def test_browser_delivered_mark_recovers_an_invalid_seen_record(self) -> None:
        if not shutil.which("google-chrome"):
            self.skipTest("Chrome is required for the Delivered pill checks")
        delivery = self.add("Delivered while the seen record is invalid", list_records.ItemState.DELIVERED)
        seen = change_page.console_folder(self.root / "reviews") / console.SEEN_NAME
        button = "document.getElementById('filter-show-delivered')"
        mark = f"{button}?.querySelector('.new-mark')"
        for case, invalid in (("incomplete object", "{"), ("deeply nested array", "[" * 100_000)):
            with self.subTest(case=case):
                _ = seen.write_text(invalid)
                with self.studio_review_server() as origin:
                    port = urlsplit(origin).port
                    with closing(HTTPConnection("127.0.0.1", port, timeout=TEST_HANG_GUARD_SECS)) as request:
                        request.request("GET", studio_page.PAGE_PATH)
                        response = request.getresponse()
                        self.assertEqual(response.status, 200, response.reason)
                    self.open_studio_review_fixture(origin)
                    self.studio_wait(f"!!{mark}")
                    self.studio_click(button)
                    self.studio_wait(f"!{mark}")
                self.assertEqual(json.loads(seen.read_text()), {
                    list_page.DELIVERED_NEWS_SCOPE: [f"{MORTY.id}/{delivery.id}/{NOW.isoformat()}"]})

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

        with self.subTest(finding="F005", action="run the navigation test without Chrome"):
            nav_result = unittest.TestResult()
            with patch.dict(os.environ, {"PATH": ""}):
                case = type(self)("test_nav_marks_new_update_times_and_keeps_read_operations_out_of_the_page")
                _ = case.run(nav_result)
                browser_result = unittest.TestResult()
                browser_case = type(self)("test_browser_delivered_mark_tracks_saves_and_live_deliveries")
                _ = browser_case.run(browser_result)
            self.assertTrue(nav_result.wasSuccessful(), nav_result)
            self.assertEqual(nav_result.skipped, [])
            self.assertTrue(browser_result.wasSuccessful(), browser_result)
            self.assertEqual(browser_result.skipped, [(browser_case, "Chrome is required for the Delivered pill checks")])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unread_excludes_legacy_closed_records(self) -> None:
        open_item = self.add("Open with an unread update", number=1)
        closed = self.add("Closed with a stored unread time", number=2)
        _ = the_list.close(MORTY.id, closed.id, "The report is retired.", source="nate")
        _ = the_list.mark_read(MORTY.id, closed.id, source="nate")
        path = list_records.folder(MORTY.id) / f"{closed.id}.md"
        field = f'unread_since: {json.dumps(NOW.isoformat())}\n'
        stored = path.read_text().replace('unread_since: ""\n', field, 1)
        self.assertIn(field, stored)
        _ = path.write_text(stored)
        the_list.publish_list_replacements((path,))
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
        states, marks = list_records.ItemState, list_records.ItemMark
        cases = ((1, states.NEW, list_records.NO_ITEM_MARKS), (2, states.WORKING, list_records.NO_ITEM_MARKS),
                 (3, states.WORKING, frozenset({marks.BLOCKED})),
                 (4, states.WORKING, frozenset({marks.NEEDS_ME})), (5, states.DELIVERED, list_records.NO_ITEM_MARKS),
                 (7, states.WORKING, frozenset({marks.PAUSED})), (8, states.CLOSED, list_records.NO_ITEM_MARKS))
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
        for number, state in ((17, list_records.ItemState.DELIVERED), (18, list_records.ItemState.WORKING),
                              (19, list_records.ItemState.WORKING), (20, list_records.ItemState.WORKING)):
            item = self.add("Check the question result", state, number=number,
                            marks=frozenset({marks.BLOCKED}) if number == 20 else list_records.NO_ITEM_MARKS)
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
                self.assertEqual(send.call_args.args[0], f"staff:{moved.id}")
                self.assertEqual(list_records.load(MORTY.id, item.id).questions[0].recipient, DWIGHT.id)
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
        answered = list_records.load(MORTY.id, parked_answer.id)
        _ = list_page.submit(root, urlencode(self.fields(answered, "park", until=(NOW + timedelta(days=1)).isoformat())))
        for number in (22, 23):
            _ = the_list.add(MORTY.id, f"Check scheduled item {number}", owner=OWNER.id, source="nate",
                             number=number, changes={
                                 "state": list_records.ItemState.SCHEDULED,
                                 "schedule": list_records.ScheduledRun(NOW + timedelta(days=1), "Check the result."),
                             })
        _ = the_list.mark_read(MORTY.id, "L23", source="nate")
        markup = self.render_card_fixture(root, status=status, include_counts=False).decode()
        controls = markup.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
        # A park at or after the answer reads the answer and puts item 21 in Parked.
        self.assertEqual(re.findall(r'data-filter-count="(\d+)"', controls), ["21", "1", "1", "0", "1", "0", "3", "1", "1", "1", "1", "2", "7", "2"])
        probe = '''<script>
const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
// List 1037: the Question and Answering chips hide while they hold no item.
const chips=[...document.querySelectorAll('[data-filter-row="show"] button:not([hidden])')];
const chip=name=>chips.find(button=>button.dataset.filterValue===name);
const total=document.querySelector('[data-list-count]');
// The static page cannot read the Closed rows, so All and Closed count items 8 and 16 and show no row for them.
const entries=[
 ['all',[1,2,3,4,5,7,9,10,11,12,13,15,17,18,19,20,21,22,23],21],
 ['new',[1],1],['working',[2],1],['late',[],0],['needs-me',[4],1],['answering',[17,18,19],3],['answered',[20],1],
 ['blocked',[3],1],['paused',[7],1],['delivered',[5],1],['closed',[],2],['parked',[9,10,11,12,13,15,21],7],
 ['scheduled',[22,23],2],
];
const count=button=>Number(button.dataset.filterCount);
const visible=()=>[...document.querySelectorAll('[data-list-item]:not([hidden])')]
 .map(row=>Number(row.dataset.number)).sort((a,b)=>a-b);
check(count(chips[0])===chips.slice(1).reduce((sum,button)=>sum+count(button),0),
 'The status counts sum to All.');
check(total.textContent.endsWith(' · '+count(chip('needs-me'))+' need you'),
 'The total excludes answers that only need reading.');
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
        parking = (NOW + timedelta(days=7), list_records.ParkUntilDelivered.DELIVERED)
        items = [the_list.park(MORTY.id, self.add("Check the parked item", number=number, item_type=list_records.ItemType.QUESTION).id,
                               until, source="nate") for number, until in enumerate(parking, start=1)]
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
                             ["2", "0", "0", "0", "0", "0", str(answering), str(answered), "0", "0", "0", "0", str(parked), "0"])

        check_counts(initial, 0, 2, 0)
        answered = self.render_card_fixture(root, include_counts=False).decode()
        check_counts(answered, 2, 0, 0)
        self.assertEqual(without_scripts(answered).count('<small data-new-answer>New answer</small>'), 2)
        news = list_page.waiting_updates(console.NewsRequest(root))
        self.assertEqual({key.rsplit('/', 1)[0] for key in news}, {f'{MORTY.id}/{item.id}' for item in items})
        read_responses: list[list_page.SavedActionState] = []
        for item, until in zip(items, parking, strict=True):
            current = list_records.load(MORTY.id, item.id)
            self.assertEqual(current.parked_until, until)
            _, state = list_page.save_action(root, urlencode(self.fields(current, "read")), include_detail=True)
            assert state is not None
            read_responses.append(state)
            self.assertEqual((state.get("unread_answer"), state["parked"]), ("false", "true"))
            self.assertEqual((state["reply_chip"], state["reply_pill"]), ("parked", "parked"))
            self.assertEqual(list_records.load(MORTY.id, item.id).parked_until, until)
        self.assertFalse(list_page.waiting_updates(console.NewsRequest(root)))
        check_counts(self.render_card_fixture(root, include_counts=False).decode(), 0, 0, 2)

        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const count=chip=>document.getElementById('filter-show-'+chip).dataset.filterCount;
 const receipts=READ_RESPONSES;
 const pill=number=>item(number).querySelector('.list-state')?.textContent;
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
  check(pill(number)==='Answered','The unread answer has the Answered pill.');
  submit('read',detail.querySelector('[data-feedback-form]'));
  finishPost(receipts[number-1]);
  await flush();
  check(item(number).hidden && count('answered')===String(2-number) && count('parked')===String(number),
   'Mark read returns the item to the Parked count.');
  check(parkNote(number)===parks[number-1],'Mark read keeps the original parking condition.');
  check(!item(number).querySelector('[data-new-answer]'),'Mark read removes the mark from the row.');
  check(pill(number)==='Parked','Mark read changes the pill to Parked with no reload.');
 }
 show('parked');
 check(!item(1).hidden && !item(2).hidden,'Both items appear in Parked after Mark read.');
'''.replace('READ_RESPONSES', json.dumps(read_responses).replace('<', r'\u003c')).replace(
            'ANSWERED_PAGE', json.dumps(answered).replace('<', r'\u003c'))
        self.browser_action_sequence(steps, add_item=False, markup=initial, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_parking_clears_existing_answers_and_keeps_newer_answers(self) -> None:
        root = self.root / "reviews"
        items = [self.add("Check the answer", item_type=list_records.ItemType.QUESTION) for _ in range(2)]
        choices = ("delivered", "2026-12-03")

        def answer(question: str) -> None:
            for item in items:
                current = list_records.load(MORTY.id, item.id)
                list_page.deliver(list_page.submit(root, urlencode(self.fields(current, "question", words="Is it ready?"))))
                self.assertEqual(the_list.main(["answer", item.id, "--question", question, "--text", "Yes."]), 0)

        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            answer("Q1")
            initial = self.render_card_fixture(root, include_counts=False).decode()
            requests = [urlencode(self.fields(list_records.load(MORTY.id, item.id), "park", until=choice))
                        for item, choice in zip(items, choices, strict=True)]
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=1)):
                states = [list_page.save_action(root, fields, include_detail=True)[1] for fields in requests]
            for state in states:
                assert state is not None
                self.assertEqual((state["parked"], state.get("unread_answer")), ("true", "false"))
                self.assertEqual((state["reply_chip"], state["reply_pill"]), ("parked", "parked"))
            parked = without_scripts(self.render_card_fixture(root, include_counts=False).decode())
            controls = parked.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
            self.assertEqual(re.findall(r'data-filter-count="(\d+)"', controls), ["2", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "2", "0"])
            self.assertNotIn('<small data-new-answer>New answer</small>', parked)
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=2)):
                answer("Q2")
            answered = self.render_card_fixture(root, include_counts=False).decode()

        for item, fields, choice in zip(items, requests, choices, strict=True):
            _ = list_page.submit(root, fields)
            saved = list_records.load(MORTY.id, item.id)
            self.assertEqual(list_records.unread_answer_ids(saved), {"Q2"})
            with patch.object(the_list, "now", return_value=NOW + timedelta(minutes=3)):
                _ = list_page.submit(root, urlencode(self.fields(saved, "park", until=choice)))
            parked_again = list_records.load(MORTY.id, item.id)
            self.assertEqual(parked_again.parked_until, saved.parked_until)
            self.assertEqual(list_records.unread_answer_ids(parked_again), set())

        steps = r'''
 const item=number=>document.querySelector('[data-number="'+number+'"]');
 const count=chip=>document.getElementById('filter-show-'+chip).dataset.filterCount;
 const states=PARK_STATES,choices=PARK_CHOICES;
 const pill=number=>item(number).querySelector('.list-state')?.textContent;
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
  check(pill(number)==='Parked','Park reads the answer, so the pill is Parked.');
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
 check(pill(1)==='Answered' && pill(2)==='Answered','A second unread answer has the Answered pill.');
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
                response = complete_studio_detail(response)
                markup = self.render_card_fixture(self.root / "reviews", defer_counts=True, review_records=lookup).decode()
                self.assertIn("Show this row first", markup)
                self.assertEqual("Checking linked reviews…" in markup, bool(expected))
                setup = """<script>
let countRequests=[],sendCounts;
window.fetch=async (url,options)=>{
 if(url==='/console/for-you.html') return new Promise(()=>{});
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
let countRequests=0,countMarkup='<aside class="list-counts">2 changes</aside>',countStatus=200,cutCounts=false;
window.fetch=async url=>{
 if(new URL(url,location.href).searchParams.has('counts')){
  countRequests++;
  return {ok:countStatus===200,text:async()=>cutCounts ? countMarkup : countMarkup+DETAIL_END};
 }
 return {ok:true,text:async()=>snapshot};
};
</script>'''.replace('DETAIL_END', json.dumps(list_page.STUDIO_DETAIL_END)).replace(
            'SNAPSHOT', json.dumps(markup).replace('<', r'\u003c'))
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
  cutCounts=true;
  countMarkup='<aside class="list-counts">Partial counts</aside>';
  await refresh();
  check(counts()==='' && countRequests===8,'A cut counts-only response leaves the footer alone.');
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');result.id='probe-results';result.textContent=JSON.stringify(failures);
 document.body.append(result);
})();
</script>'''
        self.browser_actions(markup, setup, probe, reduced_motion=True)

    @staticmethod
    def linked_review_update(item: list_records.ListItem, label: str) -> str:
        """Render the answer of a linked Review read for one item."""
        return (f'<template data-list-review-key="{MORTY.id}/{item.id}"'
                + f' data-list-review-version="{list_page.review_version(item)}">'
                + f'<span data-list-review-summary>{label}</span></template>')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_rows_that_come_during_a_read_take_its_answer(self) -> None:
        def add_linked(number: int) -> list_records.ListItem:
            item = self.add(f"Show linked item {number}")
            return the_list.link(MORTY.id, item.id, (f"sdlc/C{number}",), source="morty")

        def render() -> str:
            return self.render_card_fixture(self.root / "reviews", defer_counts=True,
                                            review_records=list_page.LinkedReviewRead.AFTER_RENDER).decode()

        def answer(*items: list_records.ListItem) -> str:
            return complete_studio_detail("".join(self.linked_review_update(item, f"Status {item.number}") for item in items))

        first = add_linked(1)
        markup = render()
        same, absent = add_linked(2), add_linked(3)
        before = add_linked(4)
        changed = the_list.link(MORTY.id, before.id, ("sdlc/C40",), source="morty")
        self.assertNotEqual(list_page.review_version(before), list_page.review_version(changed))
        saved = add_linked(5)
        later = complete_studio_detail(self.linked_review_update(first, "New status")
                                       + self.linked_review_update(absent, "Status 3")
                                       + self.linked_review_update(saved, "Status 5"))
        answers = [answer(first, same, before), answer(absent, changed, saved), later]
        setup = """<script>
const reads=[];
window.fetch=url=>String(url).includes('?counts=') ?
 new Promise(resolve=>reads.push(markup=>resolve({headers:new Headers(),ok:true,text:async()=>markup}))) :
 new Promise(()=>{});
</script>"""
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,message)=>{if(!ok) failures.push(message);};
 const row=number=>document.querySelector('[data-list-item][data-number="'+number+'"]');
 const status=number=>row(number).querySelector('[data-list-review-summary]').textContent;
 const waits=number=>status(number)==='Checking linked reviews…' && row(number).hasAttribute('data-list-review-version');
 const done=number=>status(number)==='Status '+number && !row(number).hasAttribute('data-list-review-version');
 const later=new DOMParser().parseFromString(FULL_PAGE,'text/html');
 const arrive=number=>row(1).after(later.querySelector('[data-list-item][data-number="'+number+'"]'));
 const answer=async markup=>{
  reads.at(-1)(markup);
  for(let turn=0;turn<10;turn++) await new Promise(resolve=>setTimeout(resolve,0));
 };
 try{
  check(reads.length===1,'The first read starts with one row.');
  arrive(2);arrive(3);arrive(4);
  await answer(ANSWERS[0]);
  check(done(1) && done(2),'A row that comes during the read takes its answer.');
  check(waits(3),'A row that the answer does not have waits.');
  check(waits(4),'A row with a different version waits.');
  check(reads.length===2,'The waiting rows start the next read.');
  arrive(5);
  document.dispatchEvent(new Event('review-item-saved'));
  await answer(ANSWERS[1]);
  check(done(3) && done(4),'The rows of the read take its answer.');
  check(waits(5),'A row that comes during the read waits after a save.');
  check(reads.length===3,'The waiting row starts the next read.');
  const status3=row(3).querySelector('[data-list-review-summary]').firstChild;
  await answer(ANSWERS[2]);
  check(done(5) && reads.length===3,'The read after the save completes the row.');
  check(status(1)==='New status' && !row(1).hasAttribute('data-list-review-version'),'A later answer replaces the status.');
  check(done(3) && status3===row(3).querySelector('[data-list-review-summary]').firstChild,'The same status keeps its content.');
  check(done(2),'A row that the later answer does not have keeps its status.');
 }catch(error){failures.push(String(error));}
 const result=document.createElement('p');
 result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>""".replace("FULL_PAGE", json.dumps(render()).replace("</", "<\\/")).replace(
            "ANSWERS", json.dumps(answers).replace("</", "<\\/"))
        self.browser_actions(markup, setup, probe)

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

        unchanged = self.linked_review_update(stable, "Unchanged review status")
        first_updates = self.linked_review_update(changed, "Old review status") + unchanged
        current_updates = self.linked_review_update(renewed, "Current review status") + unchanged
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
  const request={url,signal:options.signal,continuation:options.headers['X-Studio-Refresh'],
   wait:header=>resolve(new Response(null,{status:202,headers:{'X-Studio-Refresh':header}})),
   finish:markup=>resolve({headers:new Headers(),ok:true,text:()=>Promise.resolve(markup)})};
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
 check(footer().textContent==='' && summary(2).textContent==='Unchanged review status',
  'The old response fills an unchanged linked row and leaves the footer.');
 check(document.querySelector('[data-number="2"]').hasAttribute('data-list-review-version'),
  'The row still waits for the status of the newer snapshot.');
 check(summary(1).textContent==='Checking linked reviews…',
  'The old response skips the changed row.');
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
 counts.finish('<aside>Counts from the old snapshot</aside>'+DETAIL_END);
 await new Promise(resolve=>setTimeout(resolve,0));
 check(footer().textContent==='New counts','The newer snapshot skips the old counts when the rows did not change.');
 check(requests.length===5 && requests[4].url.endsWith('?counts=1'),
  'The newer snapshot requests its own counts when the rows did not change.');
 page=UPDATED_PAGE;
 await refresh();
 check(summary(2).textContent==='Checking linked reviews…','The new linked row waits for current status.');
 requests[4].finish('<aside>Counts before linked status</aside>'+DETAIL_END);
 await new Promise(resolve=>setTimeout(resolve,0));
 check(footer().textContent==='New counts' && requests.length===6 &&
  requests[5].url.endsWith('?counts=1&linked-reviews=1'),'The latest snapshot requests counts and linked status.');
 requests[5].wait('server:7');
 for(let turn=0;turn<10;turn++) await new Promise(resolve=>setTimeout(resolve,0));
 check(requests.length===7 && requests[5].continuation==='new' && requests[6].continuation==='server:7' &&
  requests[6].url===requests[5].url && summary(2).textContent==='Checking linked reviews…',
  'A slow read continues with the header of the server.');
 const links=requests[6];
 if(links){
  const statusLoaded=changed(summary(2));
  links.finish('<aside>Final counts</aside>'+CURRENT_UPDATES);
  await statusLoaded;
  check(summary(2).textContent==='Unchanged review status' && footer().textContent==='Final counts',
   'The follow-up fills the new row and the footer.');
 }
 check(!document.querySelector('[data-number="2"]').hasAttribute('data-list-review-version'),
  'The latest status completes the row.');
 check(requests.length===7 && [...deadlines.values()].every(deadline=>deadline.milliseconds===4000),
  'Each request uses the configured time limit.');
 const result=document.createElement('p');
 result.id='probe-results';result.textContent=JSON.stringify(failures);document.body.append(result);
})();
</script>""".replace("DETAIL_END", json.dumps(list_page.STUDIO_DETAIL_END)).replace(
            "UPDATED_PAGE", json.dumps(refreshed).replace("</", "<\\/")).replace(
            "COUNTS_ONLY_PAGE", json.dumps(counts_only).replace("</", "<\\/")).replace(
            "FIRST_UPDATES", json.dumps(complete_studio_detail(first_updates)).replace("</", "<\\/")).replace(
            "CURRENT_UPDATES", json.dumps(complete_studio_detail(current_updates)).replace("</", "<\\/"))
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
                link = '/console/' + console_paths.console_place_query("rebuilds", "/console/rebuilds.html")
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
        _ = the_list.unpark(MORTY.id, item.id, source=list_records.PAGE_SOURCE, notice=notice)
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
                                         "marks": frozenset({list_records.ItemMark.PAUSED})}, source="morty")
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
                with patch.object(change_page, "send_once", return_value=[]) as send:
                    list_page.deliver(submission)
                    list_page.deliver(list_page.submit(root, request))
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1], (item.producer,))
                saved = list_records.load(MORTY.id, item.id)
                [notice] = the_list.feedback_requests(saved).values()
                self.assertEqual(notice.state, "sent")
                self.assertEqual((saved.eta, saved.marks), (list_records.EtaStatus.NO_ETA_YET, set()))
                self.assertNotIsInstance(saved.unread_since, datetime)
                self.assertEqual(sum(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log)
                                 - sum(isinstance(entry.what, list_records.MarkedRead) for entry in paused.log), int(unread))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_unpause_sends_the_box_words_to_the_producer(self) -> None:
        item = self.add("Resume the work", number=1, marks=frozenset({list_records.ItemMark.PAUSED}))
        _ = staff.set_producer_top_item(item.producer, staff.TopItem(item.number))
        with (patch.object(change_page, "send_once", return_value=[]) as send,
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
        saved = list_records.load(MORTY.id, item.id)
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
        quiet = self.add("No pending feedback")
        with (patch.object(change_page, "send_to_staff") as send,
              patch.object(the_list, "_load", wraps=the_list._load) as read):  # pyright: ignore[reportPrivateUsage]
            list_page.recover_pending(self.root / "reviews")
        read_ids = {call.args[1] for call in read.call_args_list}
        self.assertIn(item.id, read_ids)
        self.assertNotIn(quiet.id, read_ids)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], DWIGHT.id)

    def test_mark_read_alert_leaves_out_the_producer_and_keeps_morty(self) -> None:
        item, fields = self.waiting_dwight_item()
        delivery = list_page.submit(self.root / "reviews", urlencode(fields))
        with (patch.object(change_page, "send_once",
                           return_value=[change_page.DeliveryFailure(DWIGHT.id, "offline")]),
              patch.object(change_page, "staff_showrunner", return_value=(DWIGHT, MORTY)),
              patch.object(change_page, "send_to_staff", return_value=None) as alert):
            list_page.deliver(delivery)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], MORTY.id)
        feedback = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[fields["request"]]
        self.assertEqual((feedback.state, feedback.alerted_to), ("alerted", "morty"))
        markup = without_role_colors(self.render_card_fixture(self.root / "reviews", include_counts=False).decode())
        self.assertIn("Feedback could not reach dwight", markup)
        with patch.object(change_page, "send_to_staff", return_value=None) as send:
            list_page.recover_pending(self.root / "reviews")
            list_page.recover_pending(self.root / "reviews")
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], DWIGHT.id)
        saved = list_records.load(MORTY.id, item.id)
        notice = the_list.feedback_requests(saved)[fields["request"]]
        self.assertEqual((notice.state, notice.failed_recipients), ("sent", ()))

    def test_unassigned_studio_notice_alerts_the_saved_recipients_team(self) -> None:
        item = self.add("Read the unassigned item", owner=list_records.UnassignedOwner.NATE)
        request = uuid4().hex
        _ = the_list.save_feedback(MORTY.id, item.id, list_records.PageFeedback(
            request, "Keep this result.", action="read", recipient=DWIGHT.id))
        status = change_page.DeliveryStatus(self.root / "reviews")
        notice = review_actions.StudioNoticeDelivery(MORTY.id, item.id, request, status)
        members = staff.StaffSnapshot((MORTY, OWNER, replace(DWIGHT, parent=staff.ReportsTo(OWNER.id))))
        with (patch.object(staff, "snapshot", return_value=members),
              patch.object(change_page, "send_to_staff", side_effect=[RuntimeError("Offline"), None]) as send):
            list_page.deliver(notice)
        failed, alert = send.call_args_list
        self.assertEqual(failed.args[0], DWIGHT.id)
        self.assertEqual(alert.args[0], OWNER.id)
        self.assertIn("Keep this result.", cast(str, alert.args[2]))
        saved = the_list.feedback_requests(list_records.load(MORTY.id, item.id))[request]
        self.assertEqual((saved.state, saved.alerted_to), ("alerted", OWNER.name))

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_browser_mark_read_moves_a_waiting_row_out_of_needs_me_in_place(self) -> None:
        root = self.root / "reviews"
        items = [self.add(f"Waiting result {number}", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=number)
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

    def test_list_adds_the_next_number_after_a_page_remove(self) -> None:
        first = self.add("Keep the first item", number=206)
        removed = self.add("Remove the highest item", number=207)
        root = self.root / "reviews"
        _ = list_page.submit(root, urlencode(self.fields(removed, "remove")))
        saved = list_records.load(MORTY.id, removed.id)
        self.assertEqual(saved.state, list_records.ItemState.CLOSED)
        self.assertEqual(saved.log[:-2], removed.log)
        self.assertEqual([entry.item.id for entry in list_page.records()], [first.id])
        self.assertEqual(list_records.load(MORTY.id, removed.id), saved)
        # The counter keeps the removed number used even when its file is gone.
        (list_records.folder(MORTY.id) / f"{removed.id}.md").unlink()
        self.assertEqual([self.add(f"Add item {number}").number for number in (208, 209)], [208, 209])

    def test_refused_remove_and_notice_write_failure_keep_the_item(self) -> None:
        item = self.add("Keep this item when Remove fails")
        root = self.root / "reviews"
        with patch.object(the_list, "close", side_effect=list_records.ListError("The fixture refuses this close.")):
            with self.assertRaisesRegex(list_records.ListError, "refuses this close"):
                _ = list_page.submit(root, urlencode(self.fields(item, "remove")))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)
        with patch.object(the_list, "_save", side_effect=OSError("The fixture refuses this write.")):
            with self.assertRaises(OSError):
                _ = list_page.submit(root, urlencode(self.fields(item, "remove")))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    def test_read_rejects_a_saved_park_request_and_its_retry_preserves_newer_updates(self) -> None:
        item = self.add("Keep each request with its action")
        root = self.root / "reviews"
        park = self.fields(item, "park", until="2026-12-03")
        _ = list_page.submit(root, urlencode(park))
        parked = list_records.load(MORTY.id, item.id)
        with self.assertRaisesRegex(list_records.ListError, "different action or words"):
            _ = list_page.submit(root, urlencode({**park, "action": "read"}))
        self.assertEqual(list_records.load(MORTY.id, item.id), parked)

        read = self.fields(parked, "read")
        _ = list_page.submit(root, urlencode(read))
        self.assertIs(list_records.load(MORTY.id, item.id).unread_since, list_records.NoTimestamp.UNSET)
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "Keep this newer update unread."}, source="morty")
        _ = list_page.submit(root, urlencode(read))
        self.assertEqual(list_records.load(MORTY.id, item.id), newer)
        for changed in ({"action": "remove"}, {"words": "Different words."}):
            with self.subTest(changed=changed), self.assertRaisesRegex(list_records.ListError, "different action or words"):
                _ = list_page.submit(root, urlencode({**read, **changed}))
        self.assertEqual(list_records.load(MORTY.id, item.id), newer)

    def test_park_retry_succeeds_after_the_date_arrives(self) -> None:
        item = self.add("Retry this Park after midnight")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-03")
        with patch.object(change_page, "send_to_staff") as send:
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            saved = list_records.load(MORTY.id, item.id)
            with patch.object(the_list, "now", return_value=datetime(2026, 12, 3, 5, tzinfo=UTC)):
                list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_park_saves_the_picked_instant_in_the_user_zone(self) -> None:
        item = self.add("Park until a time")
        root = self.root / "reviews"
        until = "2026-12-04T00:30:00.000Z"
        _ = list_page.submit(root, urlencode(self.fields(item, "park", until=until)))
        saved = list_records.load(MORTY.id, item.id)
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
            saved = list_records.load(MORTY.id, item.id)
            with self.assertRaisesRegex(list_records.ListError, "different parking time"):
                _ = list_page.submit(root, urlencode({**fields, "until": "2026-12-04T00:30:55Z"}))
            same_time = {**fields, "until": "2026-12-03T19:30:05-05:00"}
            list_page.deliver(list_page.submit(root, urlencode(same_time)))
            send.assert_called_once()
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_park_retry_accepts_a_legacy_date_only_record(self) -> None:
        item = self.add("Retry a Park saved by the old page")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-03")
        request_fields = the_list.request_fields

        def legacy_fields(request: list_records.PageRequest) -> dict[str, str]:
            return {key: value for key, value in request_fields(request).items() if key != "parked_until"}

        with (patch.object(the_list, "request_fields", side_effect=legacy_fields),
              patch.object(change_page, "send_to_staff") as send):
            list_page.deliver(list_page.submit(root, urlencode(fields)))
            later = datetime(2026, 12, 6, 5, tzinfo=UTC)
            saved = the_list.park(MORTY.id, item.id, later, source="morty")
            with patch.object(the_list, "now", return_value=datetime(2026, 12, 3, 5, tzinfo=UTC)):
                list_page.deliver(list_page.submit(root, urlencode(fields)))
            send.assert_called_once()
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_park_retry_refuses_an_earlier_park_when_its_own_event_is_missing(self) -> None:
        item = self.add("Retry a Park with missing evidence")
        root = self.root / "reviews"
        earlier = self.fields(item, "park", until="2026-12-03")
        original = {**earlier, "request": earlier["request"] + "." + "a" * 32, "until": "2026-12-04"}
        request_fields = the_list.request_fields

        def legacy_fields(request: list_records.PageRequest) -> dict[str, str]:
            return {key: value for key, value in request_fields(request).items() if key != "parked_until"}

        with patch.object(the_list, "request_fields", side_effect=legacy_fields):
            _ = list_page.submit(root, urlencode(earlier))
            _ = list_page.submit(root, urlencode(original))
        path = list_records.folder(MORTY.id) / f"{item.id}.md"
        body, marker, log = path.read_text().partition("## Log\n\n")
        lines = log.splitlines()
        self.assertIn('"action": "Parked"', lines[-2])
        del lines[-2]
        _ = path.write_text(body + marker + "\n".join(lines) + "\n")
        saved = list_records.load(MORTY.id, item.id)
        with self.assertRaisesRegex(list_records.ListError, "different parking time"):
            _ = list_page.submit(root, urlencode({**original, "until": earlier["until"]}))
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)

    def test_new_park_checks_the_date_at_the_locked_write(self) -> None:
        item = self.add("Refuse a Park that reaches the writer at midnight")
        root = self.root / "reviews"
        fields = self.fields(item, "park", until="2026-12-03")
        midnight = datetime(2026, 12, 3, 5, tzinfo=UTC)
        with self.list_clock_after_lock(midnight):
            with self.assertRaisesRegex(ValueError, "Choose a future parking date"):
                _ = list_page.submit(root, urlencode(fields))
        self.assertEqual(list_records.load(MORTY.id, item.id), item)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_item_actions_unread_sync_and_words_fields(self) -> None:
        _ = self.fixture_items()
        request = the_list.add(MORTY.id, "Report the result", owner=OWNER.id, number=107, source="nate",
                               changes={"marks": frozenset({list_records.ItemMark.BLOCKED}),
                                        "latest_status": 'Please Tell Morty & confirm the "release result".'})
        _ = the_list.update(MORTY.id, request.id, {"latest_status": "The result is ready."}, source="morty")
        with patch.object(list_page, "counts_strip", return_value=""):
            markup = self.render_card_fixture(self.root / "reviews").decode()
        setup = '''<script>
const requests=[];let finishPost;
window.fetch=async(_path,options={})=>{
 if(String(_path).endsWith('/confirm')) return Response.json({});
 if(options.method!=='POST') throw new Error('Fixture refresh refused');
 requests.push(new URLSearchParams(options.body));
 return new Promise(resolve=>finishPost=result=>resolve(Response.json({unread:'false',...result},
  {status:result.ok===false ? 400 : 200})));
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
  finishPost({item_state:'Closed',parked:'false'});while(removed.dataset.sending) await flush();
  check(row('106').hidden,'Remove stays outside Working after success');
  await choose('all','106');check(visible()==='106','Remove keeps the item in All as Closed');
  check(row('106').querySelector('.list-state').textContent==='Closed','Remove updates the state text');
  await choose('working','105');row('105').querySelector('.list-toggle').click();
  const refused=submit('105','remove');check(row('105').hidden,'a refused Remove hides the row while pending');
  finishPost({headers:new Headers(),ok:false,reason:'The fixture refuses this close.'});while(refused.dataset.sending) await flush();
  check(!row('105').hidden && row('105').dataset.state==='Working','a refused Remove restores the row');
  check(row('105').dataset.unread==='true' && row('105').dataset.unread==='true' &&
   refused.querySelector('[value="read"]'),'a refused Remove restores the unread controls');
  check(refused.querySelector('[data-send-status]').textContent==='The fixture refuses this close.','a refused Remove shows its reason');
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
  finishPost({item_state:'Working',parked:'true'});while(parked.dataset.sending) await flush();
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
  submit('58','tell');finishPost({item_state:'Working',parked:'false',unread:'true'});while(form.dataset.sending) await flush();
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
   submit('58','read');finishPost({item_state:'Working',parked:'false',unread:'false'});while(form.dataset.sending) await flush();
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
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.SCHEDULED)
        self.assertIs(saved.parked_until, list_records.NoTimestamp.UNSET)
        schedule = saved.schedule
        assert isinstance(schedule, list_records.ScheduledSeries)
        self.assertEqual((schedule.first.start, schedule.first.words), (first, create["schedule_words"]))
        _ = list_page.submit(root, urlencode(create))
        self.assertEqual(list_records.load(MORTY.id, item.id), saved)
        self.assertTrue(list_page.saved_action_state(MORTY.id, item.id, park_request=create["request"]).get("park_request_saved"))

        second = first + timedelta(days=7)
        saved = self.finish_next_scheduled_run(item.id)
        with patch.object(the_list, "now", return_value=first + timedelta(days=1)):
            revision = list_records.schedule_revision(saved.schedule)
            for action, scope, run, reason in (
                ("park", "this", "2", "to park a repeated item"),
                ("schedule", "this", "1", "The next run changed"),
            ):
                with self.subTest(action=action, run=run):
                    fields = self.fields(saved, action, scope=scope, run=run, until=second.isoformat(),
                                         schedule_words="Check the second run.", schedule_revision=revision)
                    with self.assertRaisesRegex(ValueError, reason):
                        _ = list_page.submit(root, urlencode(fields))
                    self.assertEqual(list_records.load(MORTY.id, item.id), saved)
            change = self.fields(saved, "schedule", scope="this", run="2", schedule_words="Check the second run.")
            _ = list_page.submit(root, urlencode(change))
            next_run = list_records.load(MORTY.id, item.id).schedule
            assert isinstance(next_run, list_records.ScheduledSeries)
            self.assertEqual(next_run.exceptions[0].run, list_records.ScheduledRun(second, change["schedule_words"]))
            self.assertEqual(next_run.first.words, create["schedule_words"])
            current = list_records.load(MORTY.id, item.id)
            for action, scope in (("schedule", "all"), ("unschedule", "all"), ("remove", "this"), ("park", "following")):
                with self.subTest(action=action, scope=scope):
                    until = second.isoformat() if action == "park" else ""
                    fields = self.fields(saved, action, scope=scope, run="2", schedule_words="Use the old schedule.",
                                         schedule_revision=revision, until=until)
                    with self.assertRaisesRegex(the_list.ScheduleSelectionChanged, "The schedule changed"):
                        _ = list_page.submit(root, urlencode(fields))
                    self.assertEqual(list_records.load(MORTY.id, item.id), current)
            change = self.fields(saved, "schedule", scope="following", run="2",
                                 schedule_words="Check the remaining runs.")
            _ = list_page.submit(root, urlencode(change))
            remaining = list_records.load(MORTY.id, item.id).schedule
            assert isinstance(remaining, list_records.ScheduledSeries)
            self.assertEqual((remaining.first.start, remaining.first.words, remaining.rule.rrule),
                             (second, change["schedule_words"], "FREQ=WEEKLY;BYDAY=MO;COUNT=4"))
            remove = self.fields(saved, "remove", scope="this", run="2",
                                 schedule_revision=list_records.schedule_revision(remaining))
            _ = list_page.submit(root, urlencode(remove))
            _ = list_page.submit(root, urlencode(remove))
            skipped = list_records.load(MORTY.id, item.id).schedule
            assert isinstance(skipped, list_records.ScheduledSeries)
            self.assertEqual(skipped.exceptions, (list_records.RunException(
                2, list_records.SkippedRun("Closed by nate on the Studio.")),))
            other = self.fields(saved, "remove", scope="this", run="3")["request"]
            for request, expected in ((remove["request"], True), (create["request"], False), (other, False)):
                with self.subTest(request=request):
                    state = list_page.saved_action_state(MORTY.id, item.id, park_request=request)
                    self.assertEqual(state.get("remove_request_saved"), expected)
            _ = list_page.submit(root, urlencode(self.fields(saved, "remove", scope="all", run="3")))
        self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

        exhausted = the_list.add(
            MORTY.id, "Review a finished series", owner=OWNER.id, source="nate",
            changes={"state": list_records.ItemState.SCHEDULED, "schedule": list_records.ScheduledSeries(
                list_records.ScheduledRun(first, "Review the result."), repeat_rule.parse("FREQ=DAILY;COUNT=1"),
                list_records.series_run_limit())},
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
        start = list_records.ScheduledRun(datetime(2026, 11, 30, 14, tzinfo=UTC), "Compare the account predictions.")
        one_time = list_records.ScheduledRun(datetime(2026, 11, 27, 21, tzinfo=UTC), "Set the time zone to Eastern time.")
        limit = list_records.series_run_limit()
        sequence = list_records.ScheduledSeries(start, repeat_rule.parse("FREQ=WEEKLY;BYDAY=MO"), limit,
                                             run_number_offset=1, runs_used=1, finished_runs=frozenset({1}))
        _ = the_list.add(MORTY.id, "Check the account predictions", owner=OWNER.id, source="nate",
                         changes={"state": list_records.ItemState.SCHEDULED, "schedule": sequence})
        _ = the_list.add(MORTY.id, "Set the time zone to Eastern time", owner=OTHER.id, source="nate",
                         changes={"state": list_records.ItemState.SCHEDULED, "schedule": one_time})
        _ = the_list.update(MORTY.id, "L1", {"related_to": (2,)}, source="morty")
        first = list_records.ScheduledSeries(start, repeat_rule.parse("FREQ=DAILY"), limit)
        _ = the_list.add(MORTY.id, "Check the first run", owner=OWNER.id, source="nate",
                         changes={"state": list_records.ItemState.SCHEDULED, "schedule": first})
        _ = self.add("Give the result", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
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
        with JoiningHTTPServer(("127.0.0.1", 0), FixtureList) as server:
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
  const time=picker.querySelector('[data-later-time]');
  time.focus();time.click();
  const times=picker.querySelector('[data-later-times]');
  check(times.matches(':popover-open'),'The time list opens.');
  time.click();
  words.value='';
  check(time.getAttribute('aria-label')==='Start time','The compact time has the name Start time.');
  words.dispatchEvent(new Event('input',{bubbles:true}));
  check(!time.hasAttribute('aria-label') && time.labels[0].textContent==='Time','Parking names the field Time.');
  check(!times.style.left && !times.style.top && !times.style.maxHeight,'Parking clears the compact position.');
  picker.querySelector('[value=park]').click();
  const dialog=document.querySelector('.schedule-dialog[open]');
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
 show('scheduled');
 check(!row(1).hidden && !row(2).hidden && !row(3).hidden && row(4).hidden,'Scheduled lists the scheduled items before their start.');
 check(document.getElementById('filter-show-scheduled').dataset.filterCount===
  String(document.querySelectorAll('[data-list-item]:not([hidden])').length),'The Scheduled chip counts its rows.');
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
 window.date=form.querySelector('[data-schedule-date]');
 window.calendarOpen=()=>form.querySelector('[data-calendar]').matches(':popover-open');
 date.scrollIntoView({block:'center',behavior:'instant'});
})();
""")
                answer = browser.command("Runtime.evaluate", {"returnByValue": True, "expression": """
(() => {const box=date.getBoundingClientRect();return [box.x+box.width/2,box.y+box.height/2];})()"""}, session)
                point = cast(list[float], cast(dict[str, object], answer["result"])["value"])
                for open_calendar in ("true", "false", "true", "false"):
                    self.title_mouse(browser, "mousePressed", point)
                    self.title_mouse(browser, "mouseReleased", point)
                    evaluate(f"check(calendarOpen()==={open_calendar},'A click on the date switches the calendar.');")
                evaluate(r"""
(async () => {
 const form=recordDetails(row(1)).querySelector('[data-feedback-form]');
 form.querySelector('[data-later-toggle]').click();
 recordDetails(row(1)).querySelector('[data-sequence-number="2"] [data-list-linked-card]').click();
 const overlay=document.querySelector('[data-list-linked-overlay]');
 const card=overlay.closest('dialog');
 overlay.querySelector('[data-later-toggle]').click();
 const date=overlay.querySelector('[data-schedule-date]');
 const escape=()=>document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 date.click();
 escape();
 check(card.open && document.activeElement===date && !overlay.querySelector(':popover-open'),
       'Escape closes the calendar and returns focus to the date.');
 escape();
 check(!card.open,'The second Escape closes the card.');
 form.querySelector('[data-later-toggle]').click();
 const select=form.querySelector('[data-repeat]');
 check(select.value==='weekly','The saved weekly rule selects the weekly preset.');
 select.value='custom';select.dispatchEvent(new Event('change'));
 const dialog=document.querySelector('.schedule-dialog[open]');
 check(dialog?.getAttribute('aria-label')==='Custom recurrence','Custom opens the editor.');
 check(parseFloat(getComputedStyle(dialog).width)===26*parseFloat(getComputedStyle(document.documentElement).fontSize) &&
  dialog.querySelector('input[value=date]').closest('label').textContent.trim()==='On a date',
  'The List window keeps its width and its end date label.');
 check(form.querySelector('[data-repeat-field]').checkVisibility() && select.labels[0].textContent==='Repeat',
  'The List shows the Repeat label.');
 dialog.querySelector('[data-repeat-interval]').value='2';
 dialog.querySelector('[data-weekday="TH"]').click();
})();
""")
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                                    {"width": 1024, "height": 1024, "deviceScaleFactor": 1, "mobile": False}, session)
                evaluate(r"""
(async () => {
 const dialog=document.querySelector('.schedule-dialog[open]');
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
  const calendar=picker.querySelector('[data-schedule-date]');
  const size=getComputedStyle(calendar).fontSize;
  check(['[data-later-time]','[data-repeat]'].every(selector=>getComputedStyle(picker.querySelector(selector)).fontSize===size),
   'The List date, time and repeat controls use the same font size.');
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
                    capture_proof(".schedule-dialog[open]", Path(scope_proof))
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
 let dialog=document.querySelector('.schedule-dialog[open]');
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
 dialog=document.querySelector('.schedule-dialog[open]');
 check([...dialog.querySelectorAll('label:not([hidden])')].map(label=>label.textContent.trim()).join(',')===
  'This run,This and following runs,All runs','A later run offers all three scopes.');
 const cancelled=new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
 dialog.querySelector('[data-cancel]').click();
 await cancelled;
 openItem(3).querySelector('[value=remove]').click();
 dialog=document.querySelector('.schedule-dialog[open]');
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
                                     changes={"state": list_records.ItemState.SCHEDULED, "schedule": one_time})
                tokyo = list_records.ScheduledRun(datetime(2026, 12, 1, 0, 30, tzinfo=ZoneInfo("Asia/Tokyo")),
                                              "Review the weekly figures.")
                tokyo_item = the_list.add(MORTY.id, "Review the Tokyo schedule", owner=OWNER.id, source="nate",
                                          changes={"state": list_records.ItemState.SCHEDULED, "schedule": tokyo})
                tokyo_series = replace(sequence, first=tokyo, rule=repeat_rule.parse("FREQ=WEEKLY;BYDAY=TU"))
                for number in range(17, 21):
                    _ = the_list.add(MORTY.id, f"Edit the Tokyo series for item {number}", owner=OWNER.id, source="nate",
                                     changes={"state": list_records.ItemState.SCHEDULED, "schedule": tokyo_series})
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
                                     changes={"state": list_records.ItemState.SCHEDULED, "schedule": series})
                evaluate(r"""
window.scheduleChecks=(async function*(){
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
  const calendar=form.querySelector('[data-calendar]');
  if(!calendar.matches(':popover-open')) form.querySelector('[data-schedule-date]').click();
  const click=selector=>{
   const button=calendar.querySelector(selector);
   check(button.checkVisibility() && !button.disabled,'The calendar must show an active button for '+selector);
   button.click();
  };
  click('[data-later-month-step="1"]');
  click('[data-date="'+date+'"]');
 };
 const waitForSave=async(form,save,scope,{lost=false,date,instruction,rule,repeatZone,refusal,
                                        advanceRun=false,reason,laterWords}={})=>{
  let posted;
  let sentPost=false;
  let posts=0;
  const send=window.fetch;
  const response=new Promise(resolve=>{
   window.fetch=async(...args)=>{
    if(String(args[0]).endsWith('/confirm')) return send(...args);
    if(args[1]?.method==='POST'){
     sentPost=true;
     if(advanceRun) args[1]={...args[1],headers:[...args[1].headers,['X-Test-Advance-Run','1']]};
     if(laterWords){form.elements.words.value=laterWords;edit(form.elements.words);}
    }
    const reply=await send(...args);
    if(args[1]?.method==='POST'){
     posted=new URLSearchParams(args[1].body);
     posts++;
     resolve(await reply.clone().json());
     if(lost && posts===1) throw new Error('Response lost.');
    }
    return reply;
   };
  });
  save.click();
  if(scope){
   const dialog=document.querySelector('.schedule-dialog[open]');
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
  if(!advanceRun) check(!result.reason,result.reason+' '+posted);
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
  if(lost) check(posts===2 && !recordIsOpen(row(1)),
   'The repeat of the lost removal confirms the save and closes the detail.');
 };
 for(const [number,task,repeat,newStart] of cases){
  const form=openItem(number);
  form.querySelector('[data-later-toggle]').click();
  if(form.querySelector('[data-later-custom]').hidden) form.querySelector('[data-later-choose]').click();
  form.elements.until.value='2026-11-30T09:00';edit(form.elements.until);
  words(form).value=task;edit(words(form));
  if(number===6){
   const time=form.querySelector('[data-later-time]');
   const date=form.querySelector('[data-schedule-date]');
   const move=step=>form.querySelector('[data-later-month-step="'+step+'"]').click();
   date.click();
   for(let month=0;month<4;month++) move(1);
   form.querySelector('[data-date="2027-03-14"]').click();
   time.value='02:30';edit(time);
   check(form.querySelector('[value=park]').disabled &&
    form.querySelector('[data-schedule-status]').textContent==='This time does not exist on this date.',
    'The List editor must refuse the skipped hour.');
   const zone=form.querySelector('[data-schedule-zone]'),summary=form.querySelector('[data-later-summary]');
   date.click();
   for(let month=0;month<8;month++) move(1);
   form.querySelector('[data-date="2027-11-07"]').click();
   time.value='01:30';edit(time);
   check(!form.querySelector('[value=park]').disabled &&
    zone.textContent==='GMT-04 (this time occurs twice; the first is used)','A repeated time names the instant that it uses.');
   date.click();
   for(let month=0;month<12;month++) move(-1);
   form.querySelector('[data-date="2026-11-16"]').click();
   time.value='09:00';edit(time);
   check(form.querySelector('[value=park]').disabled && summary.textContent==='Select a time in the future.' &&
    zone.textContent==='GMT-05','The List editor gives the reason for a past time.');
   time.value='1';edit(time);
   check(form.querySelector('[value=park]').disabled && summary.textContent==='Type a 24-hour time, for example 09:00.',
    'The List editor gives the reason for an incomplete time.');
   date.click();
   form.querySelector('[data-date="2026-11-30"]').click();
   time.value='09:00';edit(time);
  }
  if(task){
   const select=form.querySelector('[data-repeat]');
   check([...select.options].map(option=>option.textContent).join('|')===
    'Does not repeat|Daily|Weekly on Monday|Monthly on the last Monday|Annually on November 30|Every weekday (Monday to Friday)|Custom…',
    'The repeat options follow the picked date.');
   select.value=repeat;select.dispatchEvent(new Event('change'));
   if(repeat==='custom'){
    const dialog=document.querySelector('.schedule-dialog[open]');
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
  yield;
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
   if(options.savedLabel){
    check(select.selectedOptions[0].textContent===options.savedLabel,'Repeat shows the saved rule.');
    const custom=form.querySelector('[data-edit-custom]');
    check(custom.checkVisibility()===options.savedLabel.startsWith('Custom') &&
     custom.textContent==='Edit custom repeat','A custom rule shows its edit button.');
   }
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
     const dialog=document.querySelector('.schedule-dialog[open]');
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
  yield;
 }
})();
""")
                # Give each schedule case its own browser command deadline.
                advance_schedule = "scheduleChecks.next().then(step=>step.done)"
                while (finished := self.studio_evaluate(advance_schedule)) is False:
                    pass
                self.assertIs(finished, True)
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
                    changed = list_records.ScheduledRun(one_time.start + timedelta(days=3), "Use the current schedule.")
                    _ = the_list.update(MORTY.id, f"L{number}", {"schedule": changed}, source="nate")
                evaluate(r"""
(async () => {
 await refreshSchedules();
 for(const [number,instruction] of [[15,'Use this draft.'],[14,'Use the current schedule.']]){
  const form=recordIsOpen(row(number)) ? recordDetails(row(number)).querySelector('[data-feedback-form]') : openItem(number);
  form.querySelector('[data-later-toggle]').click();
  check(form.elements.until.value==='2026-11-30T16:00' &&
   form.querySelector('[data-schedule-words]').value===instruction,
   'Refresh uses the new start and keeps only unsent words for item '+number+'.');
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

        parked, single = (list_records.load(MORTY.id, f"L{number}") for number in (5, 6))
        self.assertEqual(parked.parked_until, start.start)
        self.assertIs(parked.state, list_records.ItemState.WORKING)
        self.assertEqual(single.schedule, list_records.ScheduledRun(start.start, "Start once"))
        saved_tokyo = list_records.load(MORTY.id, tokyo_item.id).schedule
        assert isinstance(saved_tokyo, list_records.ScheduledSeries)
        self.assertEqual(saved_tokyo.first.start, tokyo.start)
        self.assertEqual(saved_tokyo.first.start.tzinfo, ZoneInfo("America/New_York"))
        for number, rule in enumerate(("FREQ=DAILY", "FREQ=WEEKLY;BYDAY=MO", "FREQ=MONTHLY;BYDAY=-1MO",
                                       "FREQ=YEARLY", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
                                       "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH;COUNT=5",
                                       "FREQ=WEEKLY;INTERVAL=2;BYDAY=TH;COUNT=5"), 7):
            with self.subTest(number=number):
                schedule = list_records.load(MORTY.id, f"L{number}").schedule
                assert isinstance(schedule, list_records.ScheduledSeries)
                self.assertEqual(schedule.rule.rrule, rule)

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
 check(current().elements.words.value==='','The saved words leave the box.');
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
 losePost();
 lostHold=null; // The server still has the hold.
 await waitForAction(()=>requests.length===2);
 const replay=requests[1];
 check(notice.hidden && !form.querySelector('[value="retry-park"]'),
  'The pending retry shows no failure line or Retry Park button');
 check(replay?.toString()===first.toString() && replay.get('words')==='Original words' && words.value==='Edited words',
  'The automatic retry sends the original request and keeps the edited draft');
 finishPost({parked:'true',parked_until:'Nov 23 09:00 EST'});
 await waitForAction(()=>!form.dataset.sending);
 await finishRowMotion();
 const above=document.querySelector('[data-hidden-action-status]');
 check(requests.length===2 && notice.hidden && above.hidden && words.value==='Edited words',
  'The confirmed retry keeps the later words and shows no error.');
 if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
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
 await waitForAction(()=>requests.length===2);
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
        item = list_records.load(row.keeper, f"L{row.number}")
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
        self.assertEqual(list_records.load(row.keeper, item.id), item)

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
            "marks": frozenset({list_records.ItemMark.BLOCKED}),
            "blocked_by": (list_records.ItemDependency(guard.number, "The guard passes."),),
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
 check(!row.hidden && !recordIsOpen(row) && document.activeElement===document.querySelector('#filter-show-parked'),'focus moves to Parked');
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
 check(!row.hidden && !status.hidden && status.textContent==='Item #1: Parking time already expired.',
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
 check(!row.hidden && !status.hidden && status.textContent==='Item #1: No active parking time to clear.',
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
 const visible=()=>[row,second].every(item=>item.getClientRects().length);
 check(visible() && row.dataset.parked==='false' && second.dataset.parked==='true','Only the first row changes.');
 const finishFirst=finishPost;
 second.querySelector('.list-toggle').click();
 submit('unpark',recordDetails(second).querySelector('[data-feedback-form]'));
 check(visible() && second.dataset.parked==='false','Both rows now show their unparked state.');
 const result={item_state:'Working',parked:'false',parked_until:'',unpark_outcome:'cleared'};
 const status=document.querySelector('[data-hidden-action-status]');
 finishFirst(result);await flush();
 check(visible() && !status.hidden && status.textContent==='Item #1 unparked.',
       'The first request shows its result while the second request runs.');
 finishPost(result);await flush();
 check(visible() && !status.hidden && status.textContent==='Item #1 unparked. Item #2 unparked.',
       'Both results stay visible after both saves.');
 show('all');
 second.querySelector('.list-toggle').click();
 check(!status.hidden && status.textContent==='Item #1 unparked.' &&
       !second.hidden && recordIsOpen(second) &&
       recordDetails(second).querySelector('[data-send-status]').textContent==='Unparked',
       'All shows the first result above the table and the second result in the visible details.');
 second.querySelector('.list-toggle').click();
 show('parked');
 check(visible() && !status.hidden && status.textContent==='Item #1 unparked. Item #2 unparked.',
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
 check(!row.hidden && document.activeElement===filter && withinViewport(filter) && filter.contains(hit),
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
        (list_records.folder(MORTY.id) / 'L12.md').unlink()
        removed_above = page()
        _ = the_list.update(MORTY.id, 'L14', {
            'title': 'The refreshed title above the open row uses enough words to wrap across several lines.',
        }, source='morty')
        _ = the_list.update(MORTY.id, 'L15', {
            'title': 'The refreshed title also changes the open row.',
            'latest_status': 'The fresh List result. ' + 'The producer reports another completed check. ' * 12,
        }, source='morty')
        fresh = page()
        (list_records.folder(MORTY.id) / 'L15.md').unlink()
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
 // A row with unsent words stays, so the words leave first.
 refreshedWords.value='';refreshedWords.dispatchEvent(new Event('input',{bubbles:true}));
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
                    (list_records.folder(MORTY.id) / f"L{number}.md").unlink()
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
            (list_records.folder(MORTY.id) / f"{item.id}.md").unlink()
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
        parked = self.add("The item to park", list_records.ItemState.NEW,
                          marks=frozenset({list_records.ItemMark.BLOCKED}), number=17)
        before = self.render_card_fixture(root, include_counts=False).decode()
        _ = the_list.park(MORTY.id, parked.id, NOW + timedelta(days=2), source="nate")
        _ = the_list.update(MORTY.id, parked.id, {"state": list_records.ItemState.WORKING, "marks": list_records.NO_ITEM_MARKS}, source="morty")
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
                                                "marks": frozenset({list_records.ItemMark.BLOCKED})}, source="morty")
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
window.fetch=url=>new Promise(resolve=>{if(url!=='/console/for-you.html') replies.push(resolve);});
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
    def test_browser_shows_a_remove_refusal_when_its_details_are_closed(self) -> None:
        self.browser_action_sequence('''
 show('working');
 submit('remove');
 check(row.hidden,'the row leaves Working during Remove');
 check(document.querySelector('[data-record-motion]'),'Remove starts its exit animation');
 await finishRowMotion();
 finishPost({reason:'Fixture refuses Remove'});await waitForAction(()=>!form.dataset.sending);
 await finishRowMotion();
 check(!row.hidden && row.dataset.unread==='true',
  'a refused Remove restores the row and unread mark');
 row.querySelector('.list-row').click();
 check(!recordIsOpen(row),'the user can close the details after a refusal');
 const hiddenStatus=document.querySelector('[data-hidden-action-status]');
 check(!hiddenStatus.hidden && hiddenStatus.textContent==='Item 1: Fixture refuses Remove',
  'the table shows the refusal while the details are closed');
 row.querySelector('.list-toggle').click();
 check(hiddenStatus.hidden && form.querySelector('[data-send-status]').getClientRects().length>0,
  'opening the details shows the inline notice only');
 row.querySelector('.list-toggle').click();
 check(!hiddenStatus.hidden,'closing the details restores the notice above the table');
 row.querySelector('.list-toggle').click();
 submit('remove');finishPost({reason:'Fixture refuses Remove'});await flush();
 check(row.dataset.state==='Working' && row.dataset.unread==='true',
  'a refused Remove retry restores the last saved unread state');
''')

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_switching_rows_moves_a_remove_refusal(self) -> None:
        _ = self.add("Test List action retries", number=1)
        _ = self.add("Second List item", number=2)
        self.browser_action_sequence('''
 show('all');
 submit('remove');
 await finishRowMotion();
 finishPost({reason:'Fixture refuses Remove'});await waitForAction(()=>!form.dataset.sending);
 await finishRowMotion();
 const above=document.querySelector('[data-hidden-action-status]');
 const inline=form.querySelector('[data-send-status]');
 const message='Fixture refuses Remove';
 const inlineOnly=()=>above.hidden && inline.textContent===message && inline.getClientRects().length>0;
 const aboveOnly=()=>!above.hidden && above.textContent==='Item 1: '+message && !inline.getClientRects().length;
 check(inlineOnly(),'The open row has the notice in its details.');
 document.querySelector('[data-number="2"] .list-toggle').click();
 check(aboveOnly(),'Opening another row moves the notice above the table.');
 row.querySelector('.list-toggle').click();
 check(inlineOnly(),'Opening the first row returns the notice to its details.');
''', add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_shows_each_hidden_remove_notice(self) -> None:
        _ = self.add("Test List action retries", number=1)
        _ = self.add("Second List item", number=2)
        self.browser_action_sequence('''
 show('all');
 const second=document.querySelector('[data-number="2"]');
 for(const item of [row,second]){
  if(!recordIsOpen(item)) item.querySelector('.list-toggle').click();
  submit('remove',recordDetails(item).querySelector('[data-feedback-form]'));
  finishPost({reason:'Fixture refuses Remove'});await waitForAction(()=>!recordDetails(item).querySelector('[data-feedback-form]').dataset.sending);
  item.querySelector('.list-row').click();
 }
 const status=document.querySelector('[data-hidden-action-status]');
 const message=number=>'Item '+number+': Fixture refuses Remove';
 const shows=number=>!status.hidden && status.textContent.includes(message(number));
 check(shows(1) && shows(2),'Each hidden notice appears above the table.');
 row.querySelector('.list-toggle').click();
 check(!shows(1) && shows(2),'Opening row one hides only its notice.');
 check(form.querySelector('[data-send-status]').textContent==='Fixture refuses Remove',
  'row one shows its notice inline');
 row.querySelector('.list-toggle').click();
 check(shows(1) && shows(2),'Closing row one shows its notice again.');
 second.querySelector('.list-toggle').click();
 check(shows(1) && !shows(2),'Opening row two hides only its notice.');
''', add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_keeps_the_question_request_after_a_service_failure(self) -> None:
        self.browser_action_sequence('''
 const unreadBefore=row.dataset.unread;
 form.elements.words.value='Which check passed?';
 form.elements.words.dispatchEvent(new Event('input'));
 const attempt=submit('question');
 finishPost({status:503,reason:'Fixture delivery status unavailable'});
 await waitForAction(()=>requests.length===2);
 const retry=requests[1];
 check(!row.hidden,'The row stays during the retry. Its hidden value is '+row.hidden);
 // The server has not saved the question, so the update is unread again.
 check(row.dataset.unread==='true','The update is unread during the retry. It is '+row.dataset.unread+
  '. Before the question it was '+unreadBefore);
 check(form.dataset.sending,'The question stays in progress. The sending value is '+form.dataset.sending);
 const sendStatus=form.querySelector('[data-send-status]');
 check(sendStatus.hidden,'The item shows no error. It says '+sendStatus.textContent);
 const waiting=document.querySelector('[data-hidden-action-status]');
 check(!waiting.hidden && waiting.textContent==='Item 1: Your answer is not saved yet. The page tries again.',
  'The reason shows above the rows during the retry. It says '+waiting.textContent);
 check(retry.get('request')===attempt.id && retry.get('token')===attempt.token &&
  retry.get('words')==='Which check passed?' && retry.toString()===requests[0].toString(),
  'The automatic retry keeps the original signature and words.');
 finishPost({item_state:'Working',parked:'false',unread:'false'});await waitForAction(()=>!form.dataset.sending);
 check(requests.length===2 && form.elements.words.value==='','The confirmed retry clears the question.');
 await waitForAction(()=>waiting.hidden && !waiting.textContent);
 check(row.dataset.unread==='false','The confirmed retry reads the update. It is '+row.dataset.unread);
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
 await openItem();
 const feedback=submit('tell');losePost();await flush();
 check(question.id!==feedback.id,'Ask and Tell use different request IDs');
 const retry=submit('question');
 check(retry.id===question.id && retry.token===question.token,'an exact Ask retry keeps its signature');
 finishPost({item_state:'Working',parked:'false'});await flush();
 await openItem();
 check(form.elements.words.value==='' && form.querySelector('[value="question"]').disabled,'a saved question clears the box');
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
 const sent=form,current=await openItem();
 const ask=current.querySelector('[value="question"]');
 check(current!==sent && current.querySelector('[value="tell"]').textContent==='Tell morty',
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
 check(toast==='Sending.','The retry toast shows that the question goes.');
"""
        self.browser_action_sequence(steps.replace("AFTER_PAGE", after), add_item=False, markup=before,
                                     reduced_motion=True)

    def test_ask_marks_the_seen_update_read_after_it_saves(self) -> None:
        item = self.add("Read the update before asking")
        fields = self.fields(item, "question", words="Which check passed?")
        for _ in range(2):
            _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.unread_since, list_records.NoTimestamp.UNSET)
        self.assertTrue(any(isinstance(entry.what, list_records.QuestionRequestReceipt) for entry in saved.log))
        self.assertEqual(sum(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log), 1)

    def test_each_page_action_marks_the_shown_update_read(self) -> None:
        root = self.root / "reviews"
        tomorrow = (NOW + timedelta(days=1)).isoformat()
        for action, changes in (("tell", {"words": "Keep this result."}), ("question", {"words": "Which check passed?"}),
                                ("park", {"until": tomorrow}), ("top", {}), ("remove", {}),
                                (list_page.ListTagAction.ADD, {"words": "build", "change_read": ""})):
            with self.subTest(action=action):
                item = self.add(f"Read the answer with {action}")
                item = the_list.update(MORTY.id, item.id, {"latest_status": "The answer arrived."}, source="morty")
                self.assertIsInstance(item.unread_at, datetime)
                _, state = list_page.save_action(root, urlencode(self.fields(item, str(action), **changes)),
                                                 include_detail=True, top_priority=list_page.TopPriority.SHOWN)
                saved = list_records.load(MORTY.id, item.id)
                self.assertNotIsInstance(saved.unread_at, datetime)
                self.assertNotIn(list_records.ItemMark.NEW_ANSWER, saved.marks)
                self.assertEqual(list_page.saved_action_state(MORTY.id, item.id)["unread"], "false")
                if state is not None:
                    self.assertEqual(state["unread"], "false")

    def test_page_action_keeps_an_update_that_the_page_did_not_show_unread(self) -> None:
        item = self.add("Keep the newer answer unread")
        fields = self.fields(item, "park", until=(NOW + timedelta(days=1)).isoformat())
        newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer answer arrived."}, source="morty")
        _ = list_page.submit(self.root / "reviews", urlencode(fields))
        saved = list_records.load(MORTY.id, item.id)
        self.assertEqual(saved.unread_since, newer.unread_since)
        self.assertFalse(any(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log))

    def test_words_actions_keep_updates_that_arrive_after_render_unread(self) -> None:
        root = self.root / "reviews"
        for action in ("question", "tell"):
            with self.subTest(action=action):
                item = self.add("Keep the update that arrives after render")
                fields = self.fields(item, action, words="Which check passed?")
                newer = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
                _ = list_page.submit(root, urlencode(fields))
                saved = list_records.load(MORTY.id, item.id)
                self.assertEqual(the_list.unread_update(saved), the_list.unread_update(newer))
                self.assertFalse(any(isinstance(entry.what, list_records.MarkedRead) for entry in saved.log))
                _ = list_page.submit(root, urlencode(self.fields(saved, action, words="Which check is next?")))
                self.assertIs(list_records.load(MORTY.id, item.id).unread_since, list_records.NoTimestamp.UNSET)

    def test_ask_on_a_delivered_item_marks_the_signed_reply_read(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Check the layout", list_records.ItemState.DELIVERED, item_type=list_records.ItemType.ENHANCEMENT)
        first = self.fields(item, "question", words="Does the wide layout fit?")
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            list_page.deliver(list_page.submit(root, urlencode(first), status))
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The wide layout fits."]), 0)
            answered = list_records.load(MORTY.id, item.id)
            self.assertEqual(list_records.unread_answer_ids(answered), {"Q1"})
            followup = self.fields(answered, "question", words="Does it fit on a phone?")
            delivery, row = list_page.save_action(root, urlencode(followup), status, include_detail=True)
            list_page.deliver(delivery)

        saved = list_records.load(MORTY.id, item.id)
        self.assertIs(saved.state, list_records.ItemState.DELIVERED)
        self.assertEqual([question.question_id for question in saved.questions if question.answer is None], ["Q2"])
        self.assertFalse(list_records.unread_answer_ids(saved))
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
        question_clock.configure_mock(**{"now.side_effect": (answered_at,)})
        with patch.object(the_list, "now", return_value=asked_at):
            delivery = list_page.submit(root, urlencode(fields), status)
            opened = without_scripts(self.render_card_fixture(root, status=status).decode())
            self.assertIn('data-waiting-for-answer="true"', opened)
            self.assertRegex(opened, r'<p data-waiting-note><span[^>]*data-color-text="role.producer"[^>]*>morty</span> will answer.</p>')
            status_cell = opened.split('<td data-label="State">', 1)[1].split('</td>', 1)[0]
            self.assertRegex(status_cell, r'<small data-open-question-note><span[^>]*data-color-text="role.producer"'
                             + r' style="color:#90fe42">morty</span> answering</small>')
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
        self.assertLess(panel.index('data-question="Q1"'), panel.index('<h3>Latest status'))

        current = list_records.load(MORTY.id, item.id)
        _ = list_page.submit(root, urlencode(self.fields(current, "read")))
        _ = the_list.update(MORTY.id, item.id, {"latest_status": "A newer update arrived."}, source="morty")
        read = without_scripts(self.render_card_fixture(root).decode())
        self.assertIn('data-unread="true"', read)
        panel, log = read.split('<ol class="list-log">', 1)
        self.assertEqual(panel.count('data-question="Q1"'), 1)
        self.assertLess(panel.index('data-question="Q1"'), panel.index('<h3>Latest status'))
        self.assertRegex(panel, r'<h3>Answer from <span[^>]*>morty</span></h3>'
                         + re.escape(answer_time + '<p>The &lt;filter&gt; changed.</p>'))
        self.assertNotIn('What changed in &lt;List&gt;?', panel)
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

        saved = list_records.load(MORTY.id, item.id)
        legacy = replace(saved, log=tuple(entry for entry in saved.log
                                         if entry.what != list_records.QuestionAnswered("Q1")))
        legacy_log = list_page.item_log(list_page.ListRecord(MORTY.id, legacy), NOW.astimezone(user_zone()),
                                        staff_names.read(), frozenset()).markup
        self.assertIn('<li class="question" data-log-index="Q1-answered">' + answer_time, legacy_log)
        self.assertEqual(legacy_log.count('12:35 EST'), 1)

    def test_open_item_shows_the_latest_read_answer_above_status(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check the saved answers")
        first = question_record.Question("Q1", (NOW - timedelta(days=3)).isoformat(), "Did the full gate pass?",
                                         question_record.Answer("The full gate passed.", (NOW - timedelta(hours=1)).isoformat()))
        second = question_record.Question("Q2", (NOW - timedelta(days=2)).isoformat(), "Did the focused test pass?",
                                          question_record.Answer("The focused test passed.", (NOW - timedelta(days=1)).isoformat()))
        item = replace(item, questions=(first, second))
        self.assertFalse(list_records.unread_answer_ids(item))
        detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                              status=change_page.DeliveryStatus(root), review_records={}).decode()
        panel, log = detail.split('<ol class="list-log">', 1)
        self.assertLess(panel.index('data-question="Q1"'), panel.index('<h3>Latest status'))
        self.assertIn('The full gate passed.', panel)
        self.assertNotIn('The focused test passed.', panel)
        self.assertIn('The full gate passed.', log)
        self.assertIn('The focused test passed.', log)

    def test_stale_mark_read_keeps_the_newer_answer_in_the_panel(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Read the answer shown by the form")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        already_read = self.fields(list_records.load(MORTY.id, item.id), "read")
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(staff, "caller_identity", return_value=MORTY.current_session), redirect_stdout(io.StringIO())):
            first = self.fields(list_records.load(MORTY.id, item.id), "question", words="Which check passed?")
            list_page.deliver(list_page.submit(root, urlencode(first), status))
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "The first check passed."]), 0)
            current = list_records.load(MORTY.id, item.id)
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

        current = list_records.load(MORTY.id, item.id)
        for fields in (stale, already_read):
            with self.subTest(request=fields["request"]):
                _ = list_page.submit(root, urlencode(fields), status)
                saved = list_records.load(MORTY.id, item.id)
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
        question = list_records.load(row.keeper, f"L{row.number}")
        with patch.object(staff, "caller_identity", return_value=OWNER.current_session):
            _ = write_config_fixture(conf.path("the_list"), "max_chars.latest_status=200\n")
            self.assertEqual(the_list.main(["update", "--id", question.id, "--latest-status", "The layout fits."]), 0)
            stale_status = self.rendered_list_read(question, status)
            self.assertEqual(the_list.main(["update", "--id", question.id, "--latest-status", "The labels fit."]), 0)
        current = list_records.load(row.keeper, question.id)
        self.assertEqual(the_list.unread_update(current), the_list.unread_update(question))
        _ = list_page.submit(root, urlencode(stale_status), status)
        saved = list_records.load(row.keeper, question.id)
        self.assertIs(saved.state, list_records.ItemState.CLOSED)
        self.assertFalse(list_records.unread_answer_ids(saved))
        self.assertEqual(saved.latest_status, "The labels fit.")

        with self.subTest(change="owner"):
            question = self.answered_list_question()
            with patch.object(the_list.ListQuestionRouting, "_owner_available", return_value=True):
                shown = self.rendered_list_read(question, status)
            with patch.object(staff, "caller_identity", return_value=MORTY.current_session):
                self.assertEqual(the_list.main(["update", "--id", question.id, "--source", "morty",
                                                "--owner", OWNER.id]), 0)
            current = list_records.load(MORTY.id, question.id)
            self.assertEqual(current.owner, OWNER.id)
            self.assertEqual(the_list.unread_update(current), the_list.unread_update(question))
            words = "Please check the narrow layout."
            with self.assertRaisesRegex(list_records.ListError,
                                        r"^The question recipient changed\. Check it again before sending\.$"):
                _ = list_page.submit(root, urlencode({**shown, "words": words}), status)
            refused = list_records.load(MORTY.id, question.id)
            self.assertIs(refused.state, list_records.ItemState.ANSWERED)
            self.assertEqual(list_records.unread_answer_ids(refused), list_records.unread_answer_ids(question))
            self.assertNotIn(shown["request"], the_list.feedback_requests(refused))
            self.assertFalse(the_list.has_mark_read_receipt(refused, shown["request"], words))
            self.assertEqual(refused, current)
            _ = list_page.submit(root, urlencode(shown), status)
            saved = list_records.load(MORTY.id, question.id)
            self.assertIs(saved.state, list_records.ItemState.CLOSED)
            self.assertFalse(list_records.unread_answer_ids(saved))
            self.assertTrue(the_list.has_mark_read_receipt(saved, shown["request"], ""))

        with self.subTest(change="reply and then a park"):
            news = console.NewsRequest(root)
            previous = list_page.waiting_updates(news)
            question = self.studio_question_with_followup()
            shown = self.rendered_list_read(question, status)
            self.answer_studio_followup(question)
            current = list_records.load(MORTY.id, question.id)
            words = "Please check the narrow layout."
            with self.assertRaisesRegex(list_records.ListError,
                                        r"^A new answer arrived\. Read it, then press Mark read again\.$"):
                _ = list_page.submit(root, urlencode({**shown, "words": words}), status)
            self.assertEqual(list_records.load(MORTY.id, question.id), current)

            fresh = self.rendered_list_read(current, status)
            parked_at = NOW + timedelta(minutes=1)
            with patch.object(the_list, "now", return_value=parked_at):
                _ = the_list.park(MORTY.id, question.id, NOW + timedelta(days=1), source=MORTY.name)
            parked = list_records.load(MORTY.id, question.id)
            with self.assertRaisesRegex(list_records.ListError,
                                        r"^A new answer arrived\. Read it, then press Mark read again\.$"):
                _ = list_page.submit(root, urlencode({**shown, "words": words}), status)
            self.assertEqual(list_records.load(MORTY.id, question.id), parked)
            _ = list_page.submit(root, urlencode({**fresh, "words": words}), status)
            read = list_records.load(MORTY.id, question.id)
            self.assertIs(read.state, list_records.ItemState.CLOSED)
            self.assertFalse(list_records.unread_answer_ids(read))
            self.assertEqual(the_list.feedback_requests(read)[fresh["request"]].words, words)
            self.assertEqual(list_page.waiting_updates(news), previous)
            self.assertEqual(list_page.saved_action_state(MORTY.id, question.id, status=status)["unread"], "false")

        with self.subTest(change="unattributed update"):
            question = self.read_answered_list_question()
            shown = self.rendered_list_read(question, status)
            current = the_list.update(MORTY.id, question.id, {"title": "Check the narrow layout"}, source="nate")
            with self.assertRaisesRegex(list_records.ListError,
                                        r"^The question changed\. Read it, then press Mark read again\.$"):
                _ = list_page.submit(root, urlencode({**shown, "words": "Please check both layouts."}), status)
            self.assertEqual(list_records.load(MORTY.id, question.id), current)

        with self.subTest(change="title with one shown reply"):
            key = "submission/question/title-after-answer"
            reply = replace(exchange, source_key=key)
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (reply,), reply.question, linked=the_list.NextNumber.AVAILABLE,
                                              owner=OWNER.id, members=staff.snapshot())
            question = list_records.load(row.keeper, f"L{row.number}")
            self.assertEqual(len(list_records.unread_answer_ids(question)), 1)
            shown = self.rendered_list_read(question, status)
            current = the_list.update(row.keeper, question.id, {"title": "Check the narrow layout"}, source="nate")
            with self.assertRaises(list_records.ListError) as refusal:
                _ = list_page.submit(root, urlencode(shown), status)
            self.assertEqual(str(refusal.exception), the_list.QUESTION_CHANGED_REFUSAL)
            self.assertEqual(list_records.load(row.keeper, question.id), current)

        with self.subTest(change="another tab reads the first reply"):
            key = "submission/question/read-in-another-tab"
            first = replace(exchange, source_key=key)
            with the_list.lock_exchange_source(key) as source:
                row = the_list.file_exchanges(source, (first,), first.question, linked=the_list.NextNumber.AVAILABLE,
                                              owner=OWNER.id, members=staff.snapshot())
            question = list_records.load(row.keeper, f"L{row.number}")
            shown = self.rendered_list_read(question, status)
            other_tab = self.rendered_list_read(question, status)
            _ = list_page.submit(root, urlencode(other_tab), status)
            second = replace(first, exchange_id="followup:2", question="Will it fit a tablet?",
                answer=list_exchange.ExchangeAnswer("The labels fit on a tablet.", NOW, list_exchange.AnswerRead.UNREAD))
            with the_list.lock_exchange_source(key) as source:
                _ = the_list.file_exchanges(source, (first, second), first.question, linked=row,
                                            owner=OWNER.id, members=staff.snapshot())
            current = list_records.load(row.keeper, question.id)
            with self.assertRaisesRegex(list_records.ListError,
                                        r"^A new answer arrived\. Read it, then press Mark read again\.$"):
                _ = list_page.submit(root, urlencode({**shown, "words": "Please check both layouts."}), status)
            self.assertEqual(list_records.load(row.keeper, question.id), current)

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
                self.assertEqual(list_records.load(MORTY.id, item.id).parked_until, until)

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
                    current = list_records.load(MORTY.id, item.id)
                    _, read = list_page.save_action(root, urlencode(self.fields(current, "read")), include_detail=True)
                    assert read is not None
                    self.assertEqual((read.get("unread_answer"), read["parked"]), ("false", "true"))
                    self.assertEqual(list_records.load(MORTY.id, item.id).parked_until, until)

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
                claimed, owner=replace(claimed.owner, job_id="damaged")))

        def send_while_locked(*_args: object) -> tuple[send_result.ConfirmedSendOutcome, str]:
            with file_lock.exclusive(lock_path, wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.BUSY)
            return question_outcome()

        reopened = change_page.DeliveryStatus(root)
        with patch.object(change_page, "send_question", side_effect=send_while_locked) as send:
            change_page.recover_review_messages(reopened)
        send.assert_called_once_with(claimed.recipient_id, claimed.message, claimed.message_id)
        self.assertFalse(reopened.has_deferred_studio_notices())
        saved = change_page.read_question_attempt(path)
        self.assertIs(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(saved.attempt_id, claimed.attempt_id)

    def test_a_failed_ask_stays_failed_after_recovery(self) -> None:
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
        self.assertIs(failed.state, delivery_state.QuestionSendState.FAILED)
        current = list_records.load(MORTY.id, item.id)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            list_page.deliver(list_page.submit(root, urlencode(fields), change_page.DeliveryStatus(root)))
        send.assert_not_called()
        self.assertEqual(change_page.read_question_attempt(path), failed)
        self.assertEqual(list_records.load(MORTY.id, item.id), current)
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.recover_deferred_studio_notices(status)
            change_page.recover_deferred_studio_notices(status)
        send.assert_not_called()
        self.assertEqual(change_page.read_question_attempt(path), failed)
        self.assertEqual(list_records.load(MORTY.id, item.id).questions, current.questions)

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

    def test_startup_sends_a_list_question_again_after_a_result_write_failure(self) -> None:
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
        self.assertEqual((saved.state, saved.recipient_id), (delivery_state.QuestionSendState.SENT, DWIGHT.id))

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

    def test_a_slow_producer_check_does_not_hold_the_list_page(self) -> None:
        root = self.root / "reviews"
        item = self.add("Check a producer's work")
        _ = the_list.update(MORTY.id, item.id, {"producer": DWIGHT.id}, source="morty")
        release, checked = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow_place(_session: staff.StaffId) -> HerdrPlace:
            _ = release.wait(TEST_HANG_GUARD_SECS)
            checked.set()
            raise OSError("Producer offline")

        with (patch.object(the_list, "_list_producer_check_wait_seconds", return_value=0.01),
              patch.object(session_pane, "session_place", side_effect=slow_place) as place):
            for _ in range(2):
                self.assertIn(b'aria-label="Ask question, dwight"', self.render_card_fixture(root, include_counts=False))
            self.assertFalse(checked.is_set(), "the page waited for the producer check")
            place.assert_called_once_with(DWIGHT.current_session)
            release.set()
            self.assertTrue(checked.wait(TEST_HANG_GUARD_SECS))
            with patch.object(the_list, "_list_producer_check_wait_seconds", return_value=TEST_HANG_GUARD_SECS):
                self.assertIn(b'aria-label="Ask question, morty"', self.render_card_fixture(root, include_counts=False))
            place.assert_called_once_with(DWIGHT.current_session)

    def test_question_start_error_records_a_failure_and_logs_one_line(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Keep the failed question")
        submission = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check passed?")), status)
        assert isinstance(submission, list_page.ListQuestionDelivery)
        with (patch.object(change_page, "_lock_open_question_source", side_effect=RuntimeError("Cannot verify\nsource")),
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
        refused = question_outcome("refused", "List producer is offline.")
        with (patch.object(change_page, "send_question", return_value=refused) as send,
              patch.object(change_page, "send_to_staff") as alert,
              patch.object(change_page, "review_alert_showrunners") as fallback,
              patch.object(time, "sleep")):
            list_page.deliver(asked)
        send.assert_called_once()
        self.assertTrue(all(call.args[0] == MORTY.id for call in send.call_args_list))
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], OTHER.id)
        self.assertIn("Which check passed?", cast(str, alert.call_args.args[2]))
        fallback.assert_not_called()

    def test_question_result_write_failure_keeps_the_saved_question(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Keep the question after a result write failure")
        asked = list_page.submit(root, urlencode(self.fields(item, "question", words="Which check finished?")), status)
        assert isinstance(asked, list_page.ListQuestionDelivery)
        delivery = asked.delivery
        path = status.path(delivery.page, delivery.row)
        current = the_list.update(MORTY.id, item.id, {"latest_status": "A newer result arrived."}, source="morty")
        transport = FakeQuestionTransport()
        publish = change_page.publish_question_attempt

        def fail_result(target: Path, record: delivery_state.QuestionAttempt) -> None:
            if record.state is delivery_state.QuestionSendState.SENT:
                raise OSError("Cannot save the result")
            publish(target, record)

        with patch.object(change_page, "send_question", side_effect=transport.send):
            with (patch.object(change_page, "publish_question_attempt", side_effect=fail_result),
                  self.assertRaisesRegex(OSError, "Cannot save the result")):
                change_page.deliver(delivery, status)
            change_page.recover_review_messages(change_page.DeliveryStatus(root))
        saved = change_page.read_question_attempt(path)
        self.assertEqual(transport.calls, [saved.message_id] * 2)
        self.assertEqual(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(len(transport.receipts), 1)
        self.assertEqual(list_records.load(MORTY.id, item.id).questions, current.questions)
        self.assertNotIn("Question not delivered.", without_scripts(self.render_card_fixture(root).decode()))

    def test_description_section_shows_the_ask_and_saves_an_edit(self) -> None:
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("Describe the ask", number=920)
        before = "Show the ask <in detail>.\nIt can be long."
        item = the_list.update(MORTY.id, item.id, {"description": before}, source="morty")

        def section(entry: list_records.ListItem) -> str:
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

        with self.assertRaisesRegex(list_records.ListError, "The description changed"):
            _ = save(["Older words", "New words"])
        _, state = save([before, "One ask.\n\nTwo parts."])
        assert state is not None
        self.assertEqual(state.get("description"), "One ask.\n\nTwo parts.")
        self.assertIn("Two parts.", state.get("description_html", ""))
        self.assertNotIn("detail_html", state)
        self.assertEqual(list_records.load(MORTY.id, item.id).description, "One ask.\n\nTwo parts.")
        closed = the_list.close(MORTY.id, item.id, "The check passed.", source="morty")
        self.assertNotIn("data-edit-description", section(closed))

    def test_a_question_goes_again_after_a_record_write_fails_at_startup(self) -> None:
        root = self.root / "reviews"
        path, attempt, _ = self.save_attempt_before_the_keeper_flag(
            change_page.DeliveryStatus(root), delivery_state.QuestionSendState.READY,
            delivery_state.NoQuestionSendReceipt())
        status = change_page.DeliveryStatus(root)
        with (patch.object(change_page, "send_question", return_value=question_outcome()) as send,
              redirect_stderr(io.StringIO()) as errors):
            with patch.object(change_page, "publish_question_attempt", side_effect=OSError("Cannot save the result")):
                change_page.recover_review_messages(status)
            send.assert_not_called()
            for _ in range(2):
                change_page.resend_questions(status)
        lines = errors.getvalue().splitlines()
        self.assertIn("Cannot save the result", lines[0])
        self.assertEqual(len(lines), 1)
        send.assert_called_once_with(attempt.recipient_id, attempt.message, attempt.message_id)
        saved = change_page.read_question_attempt(path)
        self.assertEqual((saved.state, saved.attempt_id), (delivery_state.QuestionSendState.SENT, attempt.attempt_id))

    def test_restart_sends_a_ready_question_from_before_the_keeper_flag(self) -> None:
        root = self.root / "reviews"
        path, attempt, _ = self.save_attempt_before_the_keeper_flag(
            change_page.DeliveryStatus(root), delivery_state.QuestionSendState.READY,
            delivery_state.NoQuestionSendReceipt())
        with patch.object(change_page, "send_question", return_value=question_outcome()) as send:
            change_page.recover_review_messages(change_page.DeliveryStatus(root))
            change_page.recover_review_messages(change_page.DeliveryStatus(root))
        send.assert_called_once_with(attempt.recipient_id, attempt.message, attempt.message_id)
        saved = change_page.read_question_attempt(path)
        self.assertEqual(saved.state, delivery_state.QuestionSendState.SENT)
        self.assertEqual(saved.message, attempt.message)

    def test_mixed_question_results_keep_counts_and_unread_in_agreement(self) -> None:
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state")}))
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The item with four questions")
        cases = (("Already answered?", question_outcome()), ("Sent to the owner?", question_outcome()),
                 ("The owner refused?", question_outcome("refused", "The owner is offline.")),
                 ("What happened?", question_outcome("retry", "Another sender owns the key.")))
        for words, outcome in cases:
            current = list_records.load(MORTY.id, item.id)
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
        self.assertRegex(body, r'data-filter-value="answering"[^>]*data-filter-count="1"')
        self.assertEqual(len(list_page.waiting_updates(console.NewsRequest(root))), 1)
        self.assertEqual(list_page.saved_action_state(MORTY.id, item.id, status=reopened)["unread"], "true")
        _ = the_list.mark_read(MORTY.id, item.id, source="nate")
        read = without_scripts(self.render_card_fixture(root, include_counts=False, status=reopened).decode())
        self.assertRegex(read, r'data-filter-value="answered"[^>]*data-filter-count="0"')

    def test_list_chip_follows_the_state(self) -> None:
        chips = list_page.ListChip
        self.assertEqual(set(STATE_CHIPS), set(list_records.ItemState) - {list_records.ItemState.CLOSED})
        for state, expected in STATE_CHIPS.items():
            with self.subTest(state=state):
                self.assertIs(list_page.list_chip(state, parked=False), expected)
                self.assertIs(list_page.list_chip(state, parked=True), chips.PARKED)
        self.assertIs(list_page.list_chip(list_records.ItemState.CLOSED, parked=False), chips.CLOSED)
        self.assertIs(list_page.list_chip(list_records.ItemState.CLOSED, parked=False, unread_answer=True,
                                         question=True), chips.ANSWERED)
        for state in (list_records.ItemState.WORKING, list_records.ItemState.DELIVERED):
            with self.subTest(parked_state=state):
                self.assertIs(list_page.list_chip(state, parked=True, unread_answer=True), chips.ANSWERED)
                self.assertIs(list_page.list_chip(state, parked=True, open_ask=True), chips.NEEDS_ME)
        self.assertIs(list_page.list_chip(list_records.ItemState.WORKING, parked=True,
                                         question=True), chips.PARKED)
        self.assertIs(list_page.list_chip(list_records.ItemState.WORKING, parked=False,
                                         marks=frozenset({list_records.ItemMark.PAUSED})), chips.PAUSED)

    def test_a_question_on_a_parked_item_goes_through_the_answer_chips(self) -> None:
        # nate, Review I219 (List 868): a question on a parked item goes into the answer process.
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        item = self.add("The parked item with a question")
        _ = the_list.park(MORTY.id, item.id, datetime.now(UTC) + timedelta(days=7), source=list_records.PAGE_SOURCE)

        def counts() -> dict[str, int]:
            page = without_scripts(list_page.render(root, include_counts=False, status=status).decode())
            return {chip: int(match[1]) for chip in ("parked", "answering", "answered")
                    if (match := re.search(rf'data-filter-value="{chip}"[^>]*data-filter-count="(\d+)"', page))}

        self.assertEqual(counts(), {"parked": 1, "answering": 0, "answered": 0})
        current = list_records.load(MORTY.id, item.id)
        delivery = list_page.submit(root, urlencode(self.fields(current, "question", words="Is this ready?")), status)
        with (patch.object(change_page, "send_question", return_value=question_outcome()),
              patch.object(change_page, "send_to_staff", return_value=None)):
            list_page.deliver(delivery)
        self.assertTrue(the_list.parking_active(list_records.load(MORTY.id, item.id).parked_until, datetime.now(UTC)))
        self.assertEqual(counts(), {"parked": 0, "answering": 1, "answered": 0})
        with (patch.object(staff, "caller_identity", return_value=MORTY.current_session),
              redirect_stdout(io.StringIO())):
            self.assertEqual(the_list.main(["answer", item.id, "--question", "Q1", "--text", "Not yet."]), 0)
        self.assertEqual(counts(), {"parked": 0, "answering": 0, "answered": 1})
        _ = the_list.mark_read(MORTY.id, item.id, source=list_records.PAGE_SOURCE)
        self.assertEqual(counts(), {"parked": 1, "answering": 0, "answered": 0})

    def test_list_chip_unread_answer_on_an_ordinary_item(self) -> None:
        for state, expected in STATE_CHIPS.items():
            with self.subTest(state=state):
                self.assertIs(list_page.list_chip(state, parked=False, unread_answer=True), list_page.ListChip.ANSWERED)
                self.assertIs(list_page.list_chip(state, parked=False, unread_answer=False), expected)
        marks = frozenset({list_records.ItemMark.NEW_ANSWER})
        self.assertIs(list_page.list_chip(list_records.ItemState.WORKING, parked=False, marks=marks),
                      list_page.ListChip.WORKING)

    def test_a_question_item_has_one_of_three_question_chips(self) -> None:
        # nate, List 1037: Question waits for nate, Answering for the producer, Answered for nate to read.
        chips, states = list_page.ListChip, list_records.ItemState

        def chip(state: list_records.ItemState, *, parked: bool = False, unread_answer: bool = False,
                 open_ask: bool = False,
                 marks: frozenset[list_records.ItemMark] = list_records.NO_ITEM_MARKS) -> list_page.ListChip:
            return list_page.list_chip(state, parked=parked, unread_answer=unread_answer, open_ask=open_ask,
                                       question=True, marks=marks)

        self.assertIs(chip(states.WORKING, marks=frozenset({list_records.ItemMark.NEEDS_ME})), chips.ANSWERING)
        self.assertIs(chip(states.WORKING, open_ask=True), chips.NEEDS_ME)
        self.assertIs(chip(states.WORKING, open_ask=True, unread_answer=True), chips.ANSWERED)
        for state, marks in ((states.NEW, list_records.NO_ITEM_MARKS), (states.WORKING, list_records.NO_ITEM_MARKS),
                             (states.SCHEDULED, list_records.NO_ITEM_MARKS),
                             (states.WORKING, frozenset({list_records.ItemMark.BLOCKED})),
                             (states.WORKING, frozenset({list_records.ItemMark.PAUSED}))):
            with self.subTest(state=state, marks=marks):
                self.assertIs(chip(state, marks=marks), chips.ANSWERING)
                self.assertIs(chip(state, marks=marks, unread_answer=True), chips.ANSWERED)
                self.assertIs(chip(state, marks=marks, parked=True), chips.PARKED)
        for state in (states.ANSWERED, states.DELIVERED):
            with self.subTest(answered_state=state):
                self.assertIs(chip(state), chips.DELIVERED)
        self.assertIs(chip(states.CLOSED), chips.CLOSED)
        self.assertIs(chip(states.CLOSED, unread_answer=True), chips.ANSWERED)
        # List 6448: a parked item shows no Answered pill after nate reads the answer.
        base = self.add("Which layout fits?", item_type=list_records.ItemType.QUESTION)
        answered = list_exchange.Conversation(
            list_exchange.ConversationOrigin.FROM_NATE, "first", list_exchange.ConversationTurn.NATE,
            (list_exchange.Message("first", list_exchange.Nate.USER, "Which layout fits?", NOW, recipient=DWIGHT.id),
             list_exchange.Message("reply", DWIGHT.id, "The wide layout.", NOW, reply_to="first",
                                   action=list_exchange.ConversationAction.REPLY)))
        # An open ask keeps the Needs me pill. The chip of a saved conversation stays Parked.
        for conversation, ask_chip in ((None, chips.NEEDS_ME), (answered, chips.PARKED)):
            for state in (states.WORKING, states.ANSWERED, states.DELIVERED):
                item = replace(base, state=state, conversation=conversation)
                for unread, open_ask, reply_chip, pill in (
                        (False, False, chips.PARKED, chips.PARKED), (True, False, chips.ANSWERED, chips.ANSWERED),
                        (False, True, ask_chip, chips.NEEDS_ME)):
                    with self.subTest("parked", saved=conversation is not None, state=state, unread=unread, open_ask=open_ask):
                        reply = list_page.item_reply(item, parked=True, unread_reply=unread, open_question=False,
                                                     open_ask=open_ask, agent_question=False)
                        self.assertEqual(reply, list_page.ListReply(reply_chip, pill))

    def test_an_open_approval_keeps_the_owner_turn_under_answering(self) -> None:
        root = self.root / 'reviews'
        status = change_page.DeliveryStatus(root)
        item = self.add('Check the layout', item_type=list_records.ItemType.QUESTION)
        _ = list_page.submit(root, urlencode(self.fields(item, 'question', words='Does the layout fit?')), status)
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what='Use the layout.', why='The layout needs approval.', config=False,
                             requester=MORTY.id, source='morty')
        saved = list_records.load(MORTY.id, item.id)
        self.assertTrue(the_list.has_open_question(saved))

        markup = without_scripts(list_page.render(root, include_counts=False, status=status,
                                                  query='type=question&show=answering').decode())
        self.assertRegex(markup, r'data-filter-value="question"[^>]*data-filter-count="0"')
        self.assertRegex(markup, r'data-filter-value="needs-me"[^>]*data-filter-count="1"')
        self.assertRegex(markup, r'data-filter-value="answering"[^>]*data-filter-count="1"')
        row = re.search(rf'<tbody data-list-item[^>]+data-number="{item.number}"[^>]*>', markup)
        assert row is not None
        self.assertNotIn(' hidden', row[0])
        self.assertIn('data-reply-chip="answering"', row[0])
        self.assertEqual(list_page.action_state(MORTY.id, saved, status=status)['reply_chip'], 'answering')

    def test_legacy_page_allows_mark_read(self) -> None:
        self.file_answered_studio_question()
        item, = the_list.records(MORTY.id)
        self.assertIsNone(item.conversation)
        _ = list_page.submit(self.root / "reviews", urlencode(self.fields(item, "read")))
        self.assertIs(list_records.load(MORTY.id, item.id).state, list_records.ItemState.CLOSED)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_mark_read_removes_a_delivered_question_from_answered(self) -> None:
        item = self.add('Check the layout', list_records.ItemState.DELIVERED, item_type=list_records.ItemType.QUESTION)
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
 // The count changes at the press. The mark goes when the save ends.
 await until(()=>chip('answered').dataset.filterCount==='0' && item.dataset.unreadAnswer==='false');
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
            current = list_records.load(MORTY.id, item.id)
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
        item = self.add('Check the layout', item_type=list_records.ItemType.QUESTION)
        with self.studio_review_server() as origin:
            root = self.root / 'reviews'
            status = change_page.DeliveryStatus(root)
            _ = list_page.submit(root, urlencode(self.fields(item, 'question', words='Does the layout fit?')), status)
            _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                 what='Use the layout.', why='The layout needs approval.', config=False,
                                 requester=MORTY.id, source='morty')
            with patch.object(staff, 'caller_identity', return_value=MORTY.current_session), redirect_stdout(io.StringIO()):
                self.assertEqual(the_list.main(['answer', item.id, '--question', 'Q1', '--text', 'It fits.']), 0)
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 document.querySelector('[data-list]').dataset.undoSeconds='0';
 const item=row(1),chip=name=>document.querySelector('#filter-show-'+name);
 const answer=()=>item.querySelector('.list-row [data-new-answer]');
 check(chip('answered').dataset.filterCount==='1' && chip('needs-me').dataset.filterCount==='1',
  'Answered counts the reply. Needs me counts the open approval.');
 check(item.dataset.replyPill==='needs-me' && answer()?.textContent==='New answer',
  'The New answer mark shows beside the Needs me pill.');
 chip('answered').click();await paint();
 const detail=await openRow(item);
 detail.querySelector('[value="read"]').click();
 // The row leaves at the press. The mark goes when the save ends.
 await until(()=>item.hidden && chip('needs-me').dataset.filterCount==='1' && item.dataset.unreadAnswer==='false');
 check(!answer() && item.dataset.replyPill==='needs-me','Mark read clears the mark and keeps the open approval.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approval_does_not_duplicate_a_returned_team_question(self) -> None:
        item = self.studio_team_question()
        ask = the_list.save_message(MORTY.id, item.id, sender=list_exchange.Nate.USER,
                                    action=list_exchange.ConversationAction.ASK, request="approval-ask",
                                    words="Will it fit?", recipient=DWIGHT.id)
        assert ask is not None
        reply = the_list.save_message(MORTY.id, item.id, sender=DWIGHT.id,
                                      action=list_exchange.ConversationAction.REPLY, request="approval-reply",
                                      words="Yes.", reply_to=ask.message.id)
        assert reply is not None
        self.assertTrue(list_records.unread_answer_ids(reply.item))
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what="Use the layout.", why="Check the layout.", config=False,
                             requester=MORTY.id, source="morty")
        body = without_scripts(list_page.render(self.root / "reviews", include_counts=False).decode())
        for chip, count in (("question", 1), ("answered", 0), ("needs-me", 1)):
            self.assertRegex(body, rf'data-filter-value="{chip}"[^>]*data-filter-count="{count}"')
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
 const item=row(1),chip=name=>document.querySelector('#filter-show-'+name);
 check(chip('question').dataset.filterCount==='1' && chip('answered').dataset.filterCount==='0',
  'Only Questions counts the reply.');
 chip('question').click();await paint();
 check(!item.hidden,'Questions shows the item.');
 chip('answered').click();await paint();
 check(item.hidden,'Answered excludes the item.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_open_approval_and_agent_question_show_under_both_chips(self) -> None:
        item = self.studio_team_question()
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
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
  check(document.querySelector('[data-list-count]').textContent.endsWith(name==='needs-me' ? '1 thing needs you' : ' · 1 need you'),
   'The total counts the item once.');
 }
""")

        approval = list_records.load(MORTY.id, item.id)
        ask = the_list.save_message(MORTY.id, item.id, sender=list_exchange.Nate.USER,
                                    action=list_exchange.ConversationAction.ASK, request="size",
                                    words="Will it fit?", recipient=DWIGHT.id)
        assert ask is not None
        reply = the_list.save_message(MORTY.id, item.id, sender=DWIGHT.id,
                                      action=list_exchange.ConversationAction.REPLY, request="fit",
                                      words="Yes.", reply_to=ask.message.id)
        assert reply is not None
        returned = the_list.park(MORTY.id, item.id, NOW + timedelta(days=1), source="nate")
        self.assertTrue(list_records.unread_answer_ids(returned))
        store = list_records.item_store(MORTY.id)
        model = list_settings.Model
        list_settings.write_model(store.folder(), model.NEW)
        work = self.add("Check the colors")
        _ = the_list.ask_question(MORTY.id, work.id, OWNER, "Which color?", waits=True, request="color")
        work = list_records.load(MORTY.id, work.id)
        native = replace(item, conversation=None)
        conversation = the_list.message_conversation(item, MORTY.id)
        assert conversation is not None
        cases: tuple[tuple[str, list_settings.Model, list_records.ListItem, bool], ...] = (
            ("work", model.NEW, work, True),
            ("old work", model.OLD, work, False),
            ("native", model.NEW, native, True),
            ("parked native", model.NEW, replace(native, parked_until=returned.parked_until), False),
            ("closed native", model.NEW, replace(native, state=list_records.ItemState.CLOSED, closed=NOW,
                                                 closing_words="The team no longer needs a layout decision."), False),
            ("parked approval", model.NEW, replace(approval, parked_until=returned.parked_until), True),
            ("conversation", model.NEW, replace(item, conversation=conversation), True),
            ("parked unread reply", model.NEW, returned, True),
        )
        for case, setting, record, expected in cases:
            with self.subTest(case=case):
                list_settings.write_model(store.folder(), setting)
                with store.locked():
                    the_list.save_item(store, record)
                entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, record.id))
                markup = list_page.render(root, include_counts=False, query="show=question").decode()
                row = re.search(rf'<tbody data-list-item[^>]+data-number="{record.number}"[^>]*>', without_scripts(markup))
                visible = row is not None and " hidden" not in row[0]
                self.assertEqual(visible, expected)
                attributes: dict[str, str] = {
                    match[1]: match[2] for match in re.finditer(r'data-([\w-]+)="([^"]*)"', row[0] if row else "")
                }
                chip = list_page.ListChip(attributes.get("reply-chip", "closed") or attributes["state"].lower())
                self.assertEqual(list_page.has_question_to_me(
                    entry, parked=attributes.get("parked") == "true", chip=chip,
                    open_ask=attributes.get("open-ask") == "true"), visible)
                self.browser_actions(markup, "", """
<script>
document.querySelector('#filter-show-all').click();
document.querySelector('#filter-show-question').click();
const target=document.querySelector('[data-list-item][data-number="NUMBER"]');
const result=document.createElement('p');
result.id='probe-results';
result.textContent=JSON.stringify(Boolean(target && !target.hidden)===EXPECTED ? [] : ['Questions to me']);
document.body.append(result);
</script>""".replace("NUMBER", str(record.number)).replace("EXPECTED", json.dumps(visible)), reduced_motion=True)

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

        self.assertEqual(shown(""), {"all": "2", "new": "0", "working": "1", "late": "0", "needs-me": "1", "question": "1",
                                     "answered": "0", "blocked": "0", "paused": "0", "delivered": "0", "closed": "0",
                                     "parked": "0", "scheduled": "0"})
        self.assertEqual(shown("type=question"), {"all": "1", "needs-me": "1", "question": "1", "answering": "0", "answered": "0",
                                                  "closed": "0", "parked": "0"})

    def test_a_scheduled_item_shows_under_the_last_show_chip(self) -> None:
        # nate, List 2519: Scheduled is rare, so its chip comes last, after Parked.
        run = list_records.ScheduledRun(NOW + timedelta(days=1), "Check the chart.")
        scheduled = the_list.add(MORTY.id, "Check the chart", owner=OWNER.id, source="nate",
                                 changes={"state": list_records.ItemState.SCHEDULED, "schedule": run})
        page = without_scripts(self.render_card_fixture(self.root / "reviews", include_counts=False).decode())
        controls = page.split(' data-filter-row="show">', 1)[1].split('</div>', 1)[0]
        chips = [(match[2], match[3]) for match in re.finditer(
            r'<button type="button"( hidden)? id="filter-show-[^"]+" data-filter-value="([^"]+)"'
            + r' aria-pressed="[a-z]+" data-filter-count="(\d+)"', controls) if not match[1]]
        self.assertEqual(chips[-2:], [("parked", "0"), ("scheduled", "1")])
        self.assertIn(("new", "0"), chips)
        self.assertIs(list_page.list_chip(scheduled.state, parked=False), list_page.ListChip.SCHEDULED)

    def test_an_open_question_to_nate_has_one_pill_in_each_open_state_and_mark(self) -> None:
        saved = self.studio_team_question()
        marks = list_records.ItemMark
        for state in STATE_CHIPS:
            for mark in (None, *marks):
                with self.subTest(state=state, mark=mark):
                    item_marks = list_records.NO_ITEM_MARKS if mark is None else frozenset({mark})
                    item = replace(saved, state=state, marks=item_marks)
                    reply = list_page.item_reply(item, parked=False, unread_reply=False, open_question=False,
                                                 open_ask=False, agent_question=True)
                    self.assertIs(reply.chip, list_page.ListChip.QUESTION)
                    pills = list_page.item_state_badges(item, reply.state_pill, definition=workflow.FIXED)
                    label = "Question"
                    if state is not list_records.ItemState.DELIVERED and (mark is marks.BLOCKED or mark is marks.PAUSED):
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
                                        linked=list_destination.ListDestination(MORTY.id, item.number),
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

        _ = the_list.park(MORTY.id, item.id, list_records.ParkUntilDelivered.DELIVERED, source=list_records.PAGE_SOURCE)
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
const all='all,new,working,late,needs-me,question,answered,blocked,paused,delivered,closed,parked,scheduled';
if(shown()!==all) failures.push('All types: '+shown());
if(!total().endsWith(' · 1 need you')) failures.push('The total counts the question: '+total());
const pills=Array.from(document.querySelectorAll('[data-list-item][data-number="1"] .list-row .list-state'),
 pill=>pill.textContent);
if(pills.join()!=='Question') failures.push('The question row shows one Question pill.');
document.querySelector('#filter-type-question').click();
if(shown()!=='all,needs-me,question,answering,answered,closed,parked') failures.push('Type Question: '+shown());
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
        ordinary = self.add("Check the cable", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = the_list.update(MORTY.id, ordinary.id, {"needs_me_sentence": "Name the cable."}, source="morty")
        _ = self.add("Compare the colors", list_records.ItemState.NEW)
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
 check(show('question').dataset.filterCount==='1' && show('needs-me').dataset.filterCount==='2',
  'Needs me counts the question and the marked item.');
 show('question').click();await paint();
 check(visible()==='1','Question shows only the open question.');
 const question=await openRow(row(1));
 check(!question.querySelector('[data-needs-me]'),'The question has no Needs me box.');
 show('needs-me').click();await paint();
 check(visible()==='2,1','Needs me shows the marked item and the question in order: '+visible());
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
        states.extend(((list_records.ItemState.WORKING, True), (list_records.ItemState.DELIVERED, True)))
        rows: list[list_page.ListRecord] = []
        expected: dict[list_page.ListChip, list[int]] = {chip: [] for chip in list_page.ListChip}
        pending: list[int] = []
        for state, parked in states:
            item = replace(base, state=state, unread_since=list_records.NoTimestamp.UNSET)
            if state is list_records.ItemState.NEW:
                item = replace(item, item_type=list_records.ItemType.QUESTION, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
            if parked:
                item = replace(item, parked_until=NOW + timedelta(days=1))
            if state is list_records.ItemState.SCHEDULED:
                item = replace(item, schedule=list_records.ScheduledRun(NOW + timedelta(days=1), "Run the check."))
            if state is list_records.ItemState.DELIVERED:
                item = replace(item, report=list_records.ListReport(list_records.ReportKind.BUG, "L999", "The gate failed."))
            if state is list_records.ItemState.ANSWERED:
                item = replace(item, item_type=list_records.ItemType.QUESTION, native_question=list_records.NativeQuestionItem(
                    list_records.QuestionItemKind.FROM_NATE, "submission/question/chip-matrix"))
            before_answer = list_page.ListChip.PARKED if parked else list_page.ListChip.ANSWERING
            after_answer = list_page.ListChip.ANSWERED
            pending.append(len(rows) + 1)
            for saved, chip in ((question, before_answer), (answered, after_answer)):
                number = len(rows) + 1
                row = replace(item, number=number, questions=(saved,))
                if saved.answer is not None:
                    reply = list_records.ItemChange(NOW, list_records.QuestionAnswered(saved.question_id), MORTY.name)
                    row = replace(row, unread_since=NOW, log=(*row.log, reply))
                rows.append(list_page.ListRecord(MORTY.id, row))
                expected[list_page.ListChip.ALL].append(number)
                if state is list_records.ItemState.NEW:
                    expected[list_page.ListChip.NEEDS_ME].append(number)
                if chip is not list_page.ListChip.ALL:
                    expected[chip].append(number)
        closed = replace(base, number=len(rows) + 1, state=list_records.ItemState.CLOSED, closed=NOW,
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
        _ = self.add("Only this row matches the search", marks=frozenset({list_records.ItemMark.NEEDS_ME}), number=1)
        _ = self.add("Other item", number=2, owner=OTHER.id)
        self.browser_action_sequence(r"""
 const input=document.getElementById('list-search');
 const count=document.querySelector('[data-list-count]');
 const changes=[];
 window.fetch=new Proxy(window.fetch,{apply(fetch,receiver,args){
  if(!String(args[0]).endsWith('/confirm')) changes.push(args[1]?.method || 'GET');
  return Reflect.apply(fetch,receiver,args);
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
 check(changes.join()==='POST,GET','The List reads its rows one time after the save.');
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
 location.hash=new URLSearchParams({show:'waiting-answer',item:row.dataset.key}).toString();
 await flush();
 check(document.getElementById('filter-show-working').getAttribute('aria-pressed')==='true' && !row.hidden,
  'waiting-answer selects Working.');
 show('needs-me');
 input.value='Only this row';input.dispatchEvent(new Event('input'));
 await new Promise(resolve=>setTimeout(resolve,150));
 const searchRows=document.querySelectorAll('[data-list-item]');
 check(searchRows.length===2 && [...searchRows].filter(item=>!item.hidden).length===1 && !row.hidden &&
  count.textContent==='1 thing needs you','Search finds the waiting row in Needs me.');
""", reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_unpark_updates_the_chip_at_once_and_restores_it_on_refusal(self) -> None:
        item = self.add('Check the layout', item_type=list_records.ItemType.QUESTION)
        _ = the_list.park(MORTY.id, item.id, NOW + timedelta(days=7), source='morty')
        self.browser_action_sequence(r"""
 show('parked');
 const count=name=>document.querySelector('#filter-show-'+name).dataset.filterCount;
 check(row.dataset.replyChip==='parked' && count('parked')==='1','The question starts in Parked.');
 submit('unpark');
 check(!row.hidden && row.dataset.replyChip==='answering' && count('parked')==='0' && count('answering')==='1',
  'Unpark moves the question to Answering at once.');
 finishPost({reason:'Fixture refuses Unpark.'});await flush();
 check(!row.hidden && row.dataset.replyChip==='parked' && count('parked')==='1' && count('answering')==='0',
  'A refusal restores the Parked chip and its count.');
""", reduced_motion=True, add_item=False)

        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                             what="Use this layout.", why="Check the layout.", config=False, requester=MORTY.id, source="morty")
        self.browser_action_sequence(r"""
 show('parked');
 const count=()=>document.getElementById('filter-show-needs-me').dataset.filterCount;
 check(count()==='0','The parked approval does not count.');
 submit('unpark');
 check(count()==='1','The preview counts the approval immediately.');
 finishPost({reason:'Fixture refuses Unpark.'});await flush();
 check(count()==='0','The refusal restores the parked count.');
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
 check(!row.hidden && chip.dataset.filterCount==='0','The waiting item stays visible outside the Parked count.');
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
 check(!row.hidden && !recordIsOpen(row),'Unpark closes the details and keeps the row visible.');
 check(document.activeElement===chip,'The Parked filter receives focus.');
''', reduced_motion=True, add_item=False)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_browser_restores_open_row_and_shows_the_refusal_after_a_lost_remove(self) -> None:
        self.browser_action_sequence('''
 show('working');
 const remove=submit('remove');
 check(row.hidden,'Remove immediately hides the row in Working');
 losePost();
 while(form.dataset.sending) await flush();
 check(!row.hidden && row.dataset.state==='Working','the lost response restores the Working row');
 await finishRowMotion();
 check(submit('remove').id===remove.id,'the exact Remove retry uses the same ID');
 show('blocked');
 finishPost({reason:'Fixture refuses Remove'});
 while(form.dataset.sending) await flush();
 const hiddenStatus=document.querySelector('[data-hidden-action-status]');
 check(row.hidden && hiddenStatus.getClientRects().length>0 &&
  hiddenStatus.textContent==='Item 1: Fixture refuses Remove',
  'the refusal is visible when the Blocked filter hides the restored row');
 show('working');
 check(!row.hidden && row.dataset.state==='Working','the refusal restores the confirmed row to Working');
 const noticeBox=hiddenStatus.getBoundingClientRect();
 check(!recordIsOpen(row) && hiddenStatus.textContent==='Item 1: Fixture refuses Remove' &&
  noticeBox.height>0 && noticeBox.top>=0 && noticeBox.bottom<=innerHeight,
  'the Blocked filter closed the row, so the page notice shows the refusal in view');
 row.querySelector('.list-toggle').click();
 const notice=form.querySelector('[data-send-status]');
 check(notice.getClientRects().length>0 && notice.textContent==='Fixture refuses Remove',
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
        closed = list_records.load(MORTY.id, item.id)
        self.assertNotIn(second["request"], the_list.feedback_requests(closed))
        state = list_page.saved_action_state(MORTY.id, item.id, park_request=second["request"], include_detail=True)
        _ = the_list.reopen(MORTY.id, item.id, source="morty")
        reopened = self.render_card_fixture(root, include_counts=False).decode()
        self.browser_action_sequence('''
 show('all');
 form.elements.words.value='Close the duplicate.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 readback=(key,request)=>{
  check(key===row.dataset.key && request.startsWith(EXPECTED_REQUEST+'.'),'Readback asks for the second Remove receipt.');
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
 losePost();
 await waitForAction(()=>finishReadback);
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
 finishReadback=undefined;
 submit('remove');losePost();
 await waitForAction(()=>finishReadback);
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
 losePost();
 await waitForAction(()=>finishRefresh);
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
        item = list_records.load(MORTY.id, "L1")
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
 finishPost({status:403,reason:'The fixture refuses the signed request.'});
 await waitForAction(()=>readReceipt || !form.dataset.sending);
 check(readReceipt && notice.hidden && above.hidden,'A refused retry waits for the receipt before showing a failure.');
 readReceipt?.();await flush();
 check(isLinked()===!saved,'Only a missing receipt restores the link.');
 const visible=[recordDetails(row).querySelector('[data-send-status]'),above]
  .filter(status=>status?.getClientRects().length);
 check(saved ? visible.length===0 :
  visible.length===1 && visible[0].textContent.endsWith('The fixture refuses the signed request.'),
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
        _ = the_list.add_ask(MORTY.id, item.id, kind=list_records.AskKind.APPROVAL, target=OWNER.id, what="Merge to main.",
                             why="The merge needs nate's approval.", config=False, requester=MORTY.id, source="morty")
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
 check(!row.hidden && count('needs-me')==='1','Needs me shows the open approval ask.');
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


if __name__ == '__main__':
    _ = unittest.main()
